"""Remote fetching: all HTTP traffic is faked, so these tests need no network."""

from __future__ import annotations

import gzip
import hashlib
import urllib.error

import pytest
from conftest import FakeOpener, Short

from hfx_tools.io import iter_csv
from hfx_tools.remote import (
    ChecksumError,
    FetchError,
    OfflineError,
    cached_path,
    fetch_remote,
    validate_remote_url,
)

URL = "https://zenodo.org/records/1/files/POP.freqs.gz?download=1"
CSV = b"Haplo,Count,Freq\nA*01:01~B*08:01,10.5,0.25\nA*02:01~B*07:02,31.5,0.75\n"


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(URL, code, "err", {}, None)  # type: ignore[arg-type]


def test_download_streams_to_cache_and_is_reused(fetch_options):
    opener = FakeOpener(CSV)
    options = fetch_options(opener)

    first = fetch_remote(URL, options)
    second = fetch_remote(URL, options)

    assert first == second
    assert first.read_bytes() == CSV
    assert opener.calls == 1  # second call came from the cache
    assert not list(first.parent.glob("*.part"))


def test_cache_path_ignores_query_string_in_name(fetch_options):
    path = cached_path(URL, fetch_options(FakeOpener(CSV)))
    assert path.name == "POP.freqs.gz"


def test_gzip_csv_is_read_by_content_not_name(fetch_options):
    path = fetch_remote(URL, fetch_options(FakeOpener(gzip.compress(CSV))))
    rows = list(iter_csv(path, {"Haplo": "haplotype", "Freq": "frequency"}))
    assert rows == [("A*01:01~B*08:01", 0.25), ("A*02:01~B*07:02", 0.75)]


def test_expected_checksums_accepted(fetch_options):
    options = fetch_options(
        FakeOpener(CSV),
        expected_sha256=hashlib.sha256(CSV).hexdigest(),
        expected_md5=hashlib.md5(CSV).hexdigest(),
        expected_bytes=len(CSV),
    )
    assert fetch_remote(URL, options).read_bytes() == CSV


@pytest.mark.parametrize(
    "kwargs",
    [
        {"expected_sha256": "0" * 64},
        {"expected_md5": "0" * 32},
        {"expected_bytes": 1},
    ],
)
def test_checksum_failure_raises_and_leaves_nothing_cached(fetch_options, kwargs):
    options = fetch_options(FakeOpener(CSV), **kwargs)
    with pytest.raises(ChecksumError):
        fetch_remote(URL, options)
    assert not cached_path(URL, options).exists()
    assert not list(cached_path(URL, options).parent.glob("*"))


def test_corrupt_cached_copy_is_downloaded_again(fetch_options):
    sha = hashlib.sha256(CSV).hexdigest()
    options = fetch_options(FakeOpener(CSV), expected_sha256=sha)
    dest = cached_path(URL, options)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"corrupt")

    assert fetch_remote(URL, options).read_bytes() == CSV


def test_interrupted_transfer_is_retried(fetch_options):
    truncated = Short(CSV[:10], len(CSV))
    opener = FakeOpener(truncated, CSV)
    path = fetch_remote(URL, fetch_options(opener, retries=3))
    assert path.read_bytes() == CSV
    assert opener.calls == 2


def test_persistent_interruption_fails_without_partial_file(fetch_options):
    options = fetch_options(FakeOpener(Short(CSV[:10], len(CSV))), retries=2)
    with pytest.raises(FetchError, match="after 2 attempts"):
        fetch_remote(URL, options)
    assert not list(cached_path(URL, options).parent.glob("*"))


def test_server_errors_are_retried_but_not_found_is_not(fetch_options, tmp_path):
    opener = FakeOpener(http_error(503), CSV)
    assert fetch_remote(URL, fetch_options(opener, retries=3)).read_bytes() == CSV
    assert opener.calls == 2

    missing = FakeOpener(http_error(404))
    with pytest.raises(FetchError):
        fetch_remote(URL, fetch_options(missing, retries=3, cache_dir=tmp_path / "other"))
    assert missing.calls == 1


def test_network_errors_and_timeouts_are_retried(fetch_options):
    opener = FakeOpener(urllib.error.URLError("down"), TimeoutError("slow"), CSV)
    assert fetch_remote(URL, fetch_options(opener, retries=3)).read_bytes() == CSV
    assert opener.calls == 3


def test_offline_uncached_raises_and_never_calls_network(fetch_options):
    opener = FakeOpener(CSV)
    with pytest.raises(OfflineError):
        fetch_remote(URL, fetch_options(opener, offline=True))
    assert opener.calls == 0


def test_offline_uses_cache(fetch_options):
    online = fetch_options(FakeOpener(CSV))
    fetch_remote(URL, online)
    opener = FakeOpener(RuntimeError("must not be called"))
    assert fetch_remote(URL, fetch_options(opener, offline=True)).read_bytes() == CSV
    assert opener.calls == 0


def test_offline_environment_variable(fetch_options, monkeypatch):
    monkeypatch.setenv("HFX_TOOLS_OFFLINE", "1")
    with pytest.raises(OfflineError):
        fetch_remote(URL, fetch_options(FakeOpener(CSV)))


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.org/f.csv",
        "file:///etc/passwd",
        "https:///nohost.csv",
        "https://user:secret@example.org/f.csv",
        "not a url",
    ],
)
def test_invalid_urls_rejected_before_any_request(fetch_options, url):
    opener = FakeOpener(CSV)
    with pytest.raises(ValueError):
        fetch_remote(url, fetch_options(opener))
    assert opener.calls == 0
    with pytest.raises(ValueError):
        validate_remote_url(url)


def test_malformed_expected_digest_rejected_before_any_request(fetch_options):
    opener = FakeOpener(CSV)
    with pytest.raises(ValueError, match="SHA-256"):
        fetch_remote(URL, fetch_options(opener, expected_sha256="xyz"))
    assert opener.calls == 0


def test_tls_context_verifies_certificates_and_uses_certifi():
    import ssl

    from hfx_tools.remote import ssl_context

    ctx = ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True
    assert ctx.cert_store_stats()["x509_ca"] > 0  # the certifi bundle was loaded
    assert ssl_context() is ctx  # built once
