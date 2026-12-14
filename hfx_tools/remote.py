"""Fetching remote frequency files (HTTP/HTTPS) into a local cache.

Fetching is deliberately separate from parsing: :func:`fetch_remote` returns a
local path, and the readers in :mod:`hfx_tools.io` parse that path. Callers can
therefore reuse a cached download without touching the network again.

Only the standard library is used. Downloads are streamed to a ``.part`` file in
fixed-size chunks (the file is never held in memory), verified, and then moved
into place atomically, so an interrupted transfer never leaves a file in the
cache that looks complete.
"""

from __future__ import annotations

import hashlib
import http.client
import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024
CACHE_ENV_VAR = "HFX_TOOLS_CACHE"
OFFLINE_ENV_VAR = "HFX_TOOLS_OFFLINE"
USER_AGENT = "hfx-tools"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MD5_RE = re.compile(r"^[0-9a-f]{32}$")

Opener = Callable[..., Any]


class FetchError(Exception):
    """A remote frequency file could not be retrieved."""


class OfflineError(FetchError):
    """A download was needed but offline mode is enabled."""


class ChecksumError(FetchError):
    """A downloaded or cached file did not match its expected checksum or size."""


@dataclass(frozen=True)
class FetchOptions:
    """Settings for :func:`fetch_remote`.

    Attributes:
        cache_dir: Directory for downloaded files. Defaults to
            ``$HFX_TOOLS_CACHE`` or ``~/.cache/hfx-tools``.
        offline: Never touch the network. A file that is not already cached
            raises :class:`OfflineError`. ``$HFX_TOOLS_OFFLINE=1`` enables this
            when ``offline`` is not set explicitly.
        timeout: Socket timeout in seconds for each request.
        retries: Total attempts per file (at least 1). Network errors, timeouts,
            truncated transfers, and HTTP 5xx/408/429 are retried. Other HTTP
            errors are not.
        backoff: Seconds to wait before the first retry, doubling each time.
        expected_sha256: Expected SHA-256 hex digest of the downloaded bytes.
        expected_md5: Expected MD5 hex digest of the downloaded bytes.
        expected_bytes: Expected size of the downloaded file in bytes.
        opener: Callable with the signature of :func:`urllib.request.urlopen`.
            Tests inject a fake here so no network access is needed.
    """

    cache_dir: Path | None = None
    offline: bool | None = None
    timeout: float = 30.0
    retries: int = 3
    backoff: float = 1.0
    expected_sha256: str | None = None
    expected_md5: str | None = None
    expected_bytes: int | None = None
    opener: Opener | None = None


@lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext:
    """TLS context that verifies certificates, using the ``certifi`` CA bundle when installed.

    Python builds that do not find the operating system's certificates (for example
    uv-managed interpreters on macOS) fail with ``CERTIFICATE_VERIFY_FAILED`` otherwise.
    """
    try:
        import certifi
    except ImportError:  # pragma: no cover - certifi is a declared dependency
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def urlopen(request: urllib.request.Request, timeout: float | None = None) -> Any:
    """``urllib.request.urlopen`` with certificate verification set up by :func:`ssl_context`."""
    return urllib.request.urlopen(request, timeout=timeout, context=ssl_context())


def validate_remote_url(url: str) -> str:
    """Return ``url`` if it is a usable http(s) location, else raise ``ValueError``.

    URLs that embed credentials (``user:pass@host``) are rejected so that secrets
    are never written into HFX metadata.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Only http(s) frequency locations can be fetched, got: {url!r}")
    if not parsed.hostname:
        raise ValueError(f"Remote frequency location has no host: {url!r}")
    if parsed.username or parsed.password:
        raise ValueError("Remote frequency location must not contain credentials")
    return url


def remote_basename(url: str) -> str:
    """Return the file name a URL refers to (query string ignored), or ``"remote"``.

    Zenodo file URLs end in ``/<name>/content``. For those the name is the segment before
    ``content``.
    """
    parts = [unquote(p) for p in urlparse(url).path.split("/") if p]
    if len(parts) >= 2 and parts[-1] == "content":
        return parts[-2]
    return parts[-1] if parts else "remote"


def default_cache_dir() -> Path:
    env = os.environ.get(CACHE_ENV_VAR)
    if env:
        return Path(env).expanduser()
    return Path.home() / ".cache" / "hfx-tools"


def is_offline(options: FetchOptions | None = None) -> bool:
    if options is not None and options.offline is not None:
        return options.offline
    return os.environ.get(OFFLINE_ENV_VAR, "").strip().lower() in ("1", "true", "yes")


def cached_path(url: str, options: FetchOptions | None = None) -> Path:
    """Return the cache location for ``url`` (the file may not exist yet)."""
    cache_dir = options.cache_dir if options and options.cache_dir else default_cache_dir()
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", remote_basename(url))[:120]
    return Path(cache_dir) / digest / safe_name


def _normalise_digest(value: str | None, pattern: re.Pattern[str], label: str) -> str | None:
    if value is None:
        return None
    candidate = value.strip().lower()
    if not pattern.fullmatch(candidate):
        raise ValueError(f"Invalid {label} digest: {value!r}")
    return candidate


def file_digests(path: Path) -> tuple[int, str, str]:
    """Return ``(size_in_bytes, sha256_hex, md5_hex)`` for a file, streaming it."""
    sha = hashlib.sha256()
    md5 = hashlib.md5()  # noqa: S324 - integrity listing only, not security
    size = 0
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
            sha.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    return size, sha.hexdigest(), md5.hexdigest()


def verify_file(path: Path, options: FetchOptions | None) -> None:
    """Check ``path`` against any expected size/checksums in ``options``.

    Raises:
        ChecksumError: if any expected value does not match.
    """
    if options is None:
        return
    want_sha = _normalise_digest(options.expected_sha256, _SHA256_RE, "SHA-256")
    want_md5 = _normalise_digest(options.expected_md5, _MD5_RE, "MD5")
    if want_sha is None and want_md5 is None and options.expected_bytes is None:
        return
    size, sha, md5 = file_digests(path)
    if options.expected_bytes is not None and size != options.expected_bytes:
        raise ChecksumError(
            f"Size mismatch for {path.name}: expected {options.expected_bytes}, got {size}"
        )
    if want_sha is not None and sha != want_sha:
        raise ChecksumError(f"SHA-256 mismatch for {path.name}: expected {want_sha}, got {sha}")
    if want_md5 is not None and md5 != want_md5:
        raise ChecksumError(f"MD5 mismatch for {path.name}: expected {want_md5}, got {md5}")


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code in (408, 429)
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.HTTPException,
            _Truncated,
        ),
    )


class _Truncated(Exception):
    """The server closed the connection before sending Content-Length bytes."""


def _download_once(url: str, part: Path, options: FetchOptions) -> None:
    opener = options.opener or urlopen
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    written = 0
    with opener(request, timeout=options.timeout) as response, part.open("wb") as out:
        expected = response.headers.get("Content-Length") if response.headers else None
        for chunk in iter(lambda: response.read(CHUNK_SIZE), b""):
            out.write(chunk)
            written += len(chunk)
    if expected is not None and expected.isdigit() and written != int(expected):
        raise _Truncated(f"received {written} of {expected} bytes")


def fetch_remote(url: str, options: FetchOptions | None = None) -> Path:
    """Return a local path holding the contents of ``url``, downloading if needed.

    A cached copy is reused. When an expected checksum or size is configured the
    cached copy must match it, otherwise it is discarded and downloaded again
    (or, offline, :class:`ChecksumError` is raised).

    Raises:
        ValueError: ``url`` is not a valid http(s) location.
        OfflineError: the file is not cached and offline mode is enabled.
        ChecksumError: the file does not match its expected checksum or size.
        FetchError: the transfer failed after all retries.
    """
    options = options or FetchOptions()
    validate_remote_url(url)
    # Fail fast on malformed digests before spending any bandwidth.
    _normalise_digest(options.expected_sha256, _SHA256_RE, "SHA-256")
    _normalise_digest(options.expected_md5, _MD5_RE, "MD5")

    dest = cached_path(url, options)
    offline = is_offline(options)

    if dest.exists():
        try:
            verify_file(dest, options)
            logger.info("Using cached %s", dest)
            return dest
        except ChecksumError:
            if offline:
                raise
            logger.warning("Cached copy of %s failed verification; downloading again", url)
            dest.unlink()

    if offline:
        raise OfflineError(f"{url} is not cached and offline mode is enabled")

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    attempts = max(1, options.retries)
    delay = options.backoff
    last_error: BaseException | None = None

    for attempt in range(1, attempts + 1):
        try:
            _download_once(url, part, options)
            verify_file(part, options)
            os.replace(part, dest)
            logger.info("Downloaded %s to %s", url, dest)
            return dest
        except ChecksumError:
            part.unlink(missing_ok=True)
            raise
        except Exception as exc:  # noqa: BLE001 - classified below
            part.unlink(missing_ok=True)
            if not _is_retryable(exc):
                raise FetchError(f"Failed to fetch {url}: {exc}") from exc
            last_error = exc
            logger.warning("Attempt %d/%d for %s failed: %s", attempt, attempts, url, exc)
            if attempt < attempts:
                time.sleep(delay)
                delay *= 2

    raise FetchError(
        f"Failed to fetch {url} after {attempts} attempts: {last_error}"
    ) from last_error
