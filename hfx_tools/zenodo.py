"""Publish frequency data files as a Zenodo dataset record.

This module is generic. It has no built-in account, community, or credentials: the target
(sandbox, production, or a custom API base), the token variable, and the community are all
configuration. Contributors use their own Zenodo account and token.

Safety rules built into the workflow:

* The target must be named explicitly, so production is never reached by default.
* The token is read from an environment variable and is only ever placed in the
  ``Authorization`` header of requests to the configured API host. It is never put in a URL,
  log message, error message, or state file. Redirects to another host drop the header.
* ``plan`` runs entirely offline.
* Zenodo's deposit API publishes immediately: the record becomes public and a DOI is minted
  as soon as the draft is published, even when a community still has to accept it.
  Publishing therefore needs ``--approve <fingerprint>``. The fingerprint covers the target,
  the metadata, the community, and every file's SHA-256, so approval only applies to exactly
  what was reviewed.
* Accepting a record into a community is a separate step with its own explicit approval.
* Requests that create or change things (POST) are never retried automatically, so a flaky
  network cannot create a second deposit or publish twice. Reads and uploads are retried.
* Local state (default ``.hfx-zenodo/<release>.<target>.json``) holds only non-secret
  identifiers and checksums, so an interrupted run resumes without creating duplicates.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from .remote import file_digests, ssl_context
from .submission_identity import normalize_orcid

TARGETS: dict[str, tuple[str, str]] = {
    "sandbox": ("https://sandbox.zenodo.org/api", "ZENODO_SANDBOX_TOKEN"),
    "production": ("https://zenodo.org/api", "ZENODO_TOKEN"),
}
DEFAULT_LIMITS = {"max_files": 100, "max_bytes": 50 * 10**9}
RELATIONS = {
    "isCitedBy", "cites", "isSupplementTo", "isSupplementedBy", "isContinuedBy", "continues",
    "isDescribedBy", "describes", "hasMetadata", "isMetadataFor", "isNewVersionOf",
    "isPreviousVersionOf", "isPartOf", "hasPart", "isReferencedBy", "references",
    "isDocumentedBy", "documents", "isCompiledBy", "compiles", "isVariantFormOf",
    "isOriginalFormOf", "isIdenticalTo", "isAlternateIdentifier", "isReviewedBy", "reviews",
    "isDerivedFrom", "isSourceOf", "requires", "isRequiredBy", "isObsoletedBy", "obsoletes",
}  # fmt: skip
OPTIONAL_METADATA_KEYS = ("language", "notes", "references", "contributors", "method", "subjects")
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
STATE_SCHEMA = 1


class ZenodoError(Exception):
    """A Zenodo API call failed, or the workflow cannot safely continue."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class ConfigError(ValueError):
    """The release configuration is invalid."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class ReleaseSpec:
    """A validated Zenodo release description."""

    release_id: str
    metadata: dict[str, Any]
    community: str | None
    files: list[str]
    limits: dict[str, int]
    state_file: str | None = None


def _require_str(obj: Mapping[str, Any], key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: '{key}' is required")
    return value.strip()


def load_spec(path: Path) -> ReleaseSpec:
    """Load and validate a release JSON file. Raises :class:`ConfigError`."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Cannot read release config: {exc}") from exc
    return parse_spec(raw)


def parse_spec(raw: Mapping[str, Any]) -> ReleaseSpec:
    release_id = _require_str(raw, "release_id", "release")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", release_id):
        raise ConfigError("release_id may only contain letters, digits, '.', '_' and '-'")
    meta_in = raw.get("metadata")
    if not isinstance(meta_in, dict):
        raise ConfigError("release: 'metadata' object is required")

    meta: dict[str, Any] = {
        "upload_type": meta_in.get("upload_type", "dataset"),
        "title": _require_str(meta_in, "title", "metadata"),
        "description": _require_str(meta_in, "description", "metadata"),
        "version": _require_str(meta_in, "version", "metadata"),
        "license": _require_str(meta_in, "license", "metadata"),
        "access_right": meta_in.get("access_right", "open"),
    }
    if meta["upload_type"] != "dataset":
        raise ConfigError("metadata.upload_type must be 'dataset'")
    if meta["access_right"] != "open":
        raise ConfigError("metadata.access_right must be 'open' for a public frequency release")

    creators = meta_in.get("creators")
    if not isinstance(creators, list) or not creators:
        raise ConfigError("metadata.creators must be a non-empty list")
    meta["creators"] = [_clean_creator(c, i) for i, c in enumerate(creators)]

    keywords = meta_in.get("keywords", [])
    if not isinstance(keywords, list) or not all(isinstance(k, str) and k for k in keywords):
        raise ConfigError("metadata.keywords must be a list of non-empty strings")
    if keywords:
        meta["keywords"] = keywords

    related = meta_in.get("related_identifiers", [])
    if not isinstance(related, list):
        raise ConfigError("metadata.related_identifiers must be a list")
    if related:
        meta["related_identifiers"] = [_clean_related(r, i) for i, r in enumerate(related)]

    for key in OPTIONAL_METADATA_KEYS:
        if key in meta_in:
            meta[key] = meta_in[key]

    community = raw.get("community")
    if community is not None:
        if not isinstance(community, str) or not SLUG_RE.fullmatch(community):
            raise ConfigError("community must be a Zenodo community slug (or omitted)")
        meta["communities"] = [{"identifier": community}]

    files = raw.get("files")
    if not isinstance(files, list) or not files or not all(isinstance(f, str) for f in files):
        raise ConfigError("'files' must be a non-empty list of file names")
    names = [Path(f).name for f in files]
    if len(set(names)) != len(names):
        raise ConfigError("file names must be unique")
    for f in files:
        p = Path(f)
        if p.is_absolute() or ".." in p.parts:
            raise ConfigError(
                f"file paths must be relative and stay inside the data directory: {f}"
            )

    limits = {**DEFAULT_LIMITS, **{k: int(v) for k, v in (raw.get("limits") or {}).items()}}
    return ReleaseSpec(release_id, meta, community, list(files), limits, raw.get("state_file"))


def _clean_creator(c: Any, i: int) -> dict[str, str]:
    if not isinstance(c, dict):
        raise ConfigError(f"metadata.creators[{i}] must be an object")
    out = {"name": _require_str(c, "name", f"metadata.creators[{i}]")}
    if c.get("affiliation"):
        out["affiliation"] = str(c["affiliation"])
    if c.get("orcid"):
        try:
            out["orcid"] = normalize_orcid(str(c["orcid"]))
        except ValueError as exc:
            raise ConfigError(f"metadata.creators[{i}].orcid: {exc}") from exc
    return out


def _clean_related(r: Any, i: int) -> dict[str, str]:
    where = f"metadata.related_identifiers[{i}]"
    if not isinstance(r, dict):
        raise ConfigError(f"{where} must be an object")
    out = {
        "identifier": _require_str(r, "identifier", where),
        "relation": _require_str(r, "relation", where),
    }
    if out["relation"] not in RELATIONS:
        raise ConfigError(f"{where}.relation is not a DataCite relation: {out['relation']}")
    for key in ("scheme", "resource_type"):
        if r.get(key):
            out[key] = str(r[key])
    return out


def resolve_target(
    target: str | None, api_base: str | None = None, token_env: str | None = None
) -> tuple[str, str, str]:
    """Return ``(label, api_base, token_env_name)``. The target must be given explicitly."""
    if api_base:
        parsed = urlparse(api_base)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ConfigError("--api-base must be an https URL without credentials")
        if not token_env:
            raise ConfigError("--token-env is required with --api-base")
        return (target or parsed.hostname, api_base.rstrip("/"), token_env)
    if target not in TARGETS:
        raise ConfigError("Choose --target sandbox or --target production (no default)")
    base, default_env = TARGETS[target]
    return (target, base, token_env or default_env)


# ---------------------------------------------------------------------------
# Local inventory and approval fingerprint
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LocalFile:
    name: str
    path: Path
    size: int
    sha256: str
    md5: str


def inventory_files(spec: ReleaseSpec, files_dir: Path) -> list[LocalFile]:
    """Hash the configured files. Raises :class:`ConfigError` if any is missing or limits break."""
    out: list[LocalFile] = []
    for rel in spec.files:
        path = Path(files_dir) / rel
        if not path.is_file():
            raise ConfigError(f"File not found in the data directory: {rel}")
        size, sha, md5 = file_digests(path)
        out.append(LocalFile(Path(rel).name, path, size, sha, md5))
    total = sum(f.size for f in out)
    if len(out) > spec.limits["max_files"]:
        raise ConfigError(f"{len(out)} files exceeds the limit of {spec.limits['max_files']}")
    if total > spec.limits["max_bytes"]:
        raise ConfigError(f"{total} bytes exceeds the limit of {spec.limits['max_bytes']}")
    return out


def fingerprint(api_base: str, spec: ReleaseSpec, files: Sequence[LocalFile]) -> str:
    """SHA-256 over everything an approver reviews: target, metadata, community, files."""
    doc = {
        "api_base": api_base,
        "metadata": spec.metadata,
        "files": sorted(
            ({"name": f.name, "size": f.size, "sha256": f.sha256} for f in files),
            key=lambda x: x["name"],
        ),
    }
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def state_path(spec: ReleaseSpec, label: str, base_dir: Path) -> Path:
    if spec.state_file:
        return Path(base_dir) / spec.state_file
    return Path(base_dir) / ".hfx-zenodo" / f"{spec.release_id}.{label}.json"


def load_state(path: Path, api_base: str, release_id: str) -> dict[str, Any]:
    if not path.exists():
        return {"schema": STATE_SCHEMA, "release_id": release_id, "api_base": api_base}
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("api_base") != api_base or state.get("release_id") != release_id:
        raise ZenodoError(f"State file {path.name} belongs to a different release or target")
    return state


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------

Opener = Callable[..., Any]


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never forward the Authorization header to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlparse(newurl).netloc != urlparse(req.full_url).netloc:
            new.remove_header("Authorization")
        return new


def _default_opener(request: urllib.request.Request, timeout: float | None = None) -> Any:
    opener = urllib.request.build_opener(
        _SameOriginRedirects, urllib.request.HTTPSHandler(context=ssl_context())
    )
    return opener.open(request, timeout=timeout)


class ZenodoClient:
    """Small Zenodo REST client. The token is held privately and only sent to ``api_base``."""

    def __init__(
        self,
        api_base: str,
        token: str,
        opener: Opener | None = None,
        timeout: float = 60.0,
        retries: int = 3,
        backoff: float = 1.0,
        upload_min_rate: int = 250_000,
    ):
        if not token or any(c.isspace() for c in token):
            raise ConfigError("The Zenodo token is empty or contains whitespace")
        self.api_base = api_base.rstrip("/")
        self._token = token
        self._open = opener or _default_opener
        self.timeout = timeout
        self.retries = max(1, retries)
        self.backoff = backoff
        self.upload_min_rate = upload_min_rate  # bytes/s assumed when sizing upload timeouts
        self._host = urlparse(self.api_base).netloc

    def _url(self, path: str) -> str:
        if path.startswith("http"):
            if urlparse(path).netloc != self._host:
                raise ZenodoError(
                    f"Refusing to send credentials to another host: {urlparse(path).netloc}"
                )
            return path
        return self.api_base + path

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        body_file: Path | None = None,
    ) -> tuple[int, Any]:
        """Send a request and return ``(status, parsed JSON or None)``.

        Only GET, PUT and DELETE are retried. POST is sent at most once.
        """
        url = self._url(path)
        retryable = method in ("GET", "PUT", "DELETE")
        attempts = self.retries if retryable else 1
        delay = self.backoff
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            headers = {
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
                "User-Agent": "hfx-tools-zenodo",
            }
            data: Any = None
            handle = None
            if body_file is not None:
                handle = body_file.open("rb")
                data = handle
                headers["Content-Type"] = "application/octet-stream"
                headers["Content-Length"] = str(body_file.stat().st_size)
            elif json_body is not None:
                data = json.dumps(json_body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            elif method == "POST":
                data = b"{}"
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                timeout = self.timeout
                if body_file is not None:
                    # Zenodo checksums the whole file before it answers, so the wait for the
                    # reply grows with the file size.
                    timeout = max(timeout, 120 + body_file.stat().st_size / self.upload_min_rate)
                with self._open(req, timeout=timeout) as resp:
                    raw = resp.read()
                    status = getattr(resp, "status", 200)
                return status, (json.loads(raw) if raw else None)
            except urllib.error.HTTPError as exc:
                if retryable and (exc.code >= 500 or exc.code == 429) and attempt < attempts:
                    last = exc
                else:
                    raise self._error(method, path, exc) from None
            except (
                urllib.error.URLError,
                TimeoutError,
                ConnectionError,
                http.client.HTTPException,
            ) as exc:
                if attempt >= attempts:
                    raise ZenodoError(
                        f"{method} {self._safe(path)} failed: {type(exc).__name__}"
                    ) from None
                last = exc
            finally:
                if handle is not None:
                    handle.close()
            time.sleep(delay)
            delay *= 2
        raise ZenodoError(f"{method} {self._safe(path)} failed after {attempts} attempts") from last

    @staticmethod
    def _safe(path: str) -> str:
        return urlparse(path).path or path

    def _error(self, method: str, path: str, exc: urllib.error.HTTPError) -> ZenodoError:
        message = ""
        try:
            payload = json.loads(exc.read() or b"{}")
            if isinstance(payload, dict):
                message = str(payload.get("message", ""))
                errors = payload.get("errors")
                if errors:
                    message += " " + json.dumps(errors)[:500]
        except (ValueError, OSError):
            pass
        return ZenodoError(
            f"Zenodo API {exc.code} for {method} {self._safe(path)}: {message.strip() or 'error'}",
            status=exc.code,
        )


def token_from_env(env_name: str, environ: Mapping[str, str] | None = None) -> str:
    value = (environ if environ is not None else os.environ).get(env_name, "")
    if not value:
        raise ConfigError(f"Environment variable {env_name} is not set")
    return value.strip()


# ---------------------------------------------------------------------------
# Workflow
# ---------------------------------------------------------------------------


def _md5_of(checksum: str | None) -> str | None:
    if not checksum:
        return None
    return checksum.split(":", 1)[1] if checksum.startswith("md5:") else checksum


def _list_depositions(client: ZenodoClient, limit_pages: int = 20) -> Iterator[dict[str, Any]]:
    for page in range(1, limit_pages + 1):
        _, body = client.request("GET", f"/deposit/depositions?size=100&page={page}")
        if not body:
            return
        yield from body
        if len(body) < 100:
            return


def ensure_draft(
    client: ZenodoClient,
    spec: ReleaseSpec,
    state: dict[str, Any],
    adopt_id: int | None = None,
    allow_duplicate_title: bool = False,
) -> dict[str, Any]:
    """Create the draft (or reuse the one in ``state``) and set its metadata. Idempotent."""
    dep: dict[str, Any] | None = None
    if state.get("deposition_id"):
        try:
            _, dep = client.request("GET", f"/deposit/depositions/{state['deposition_id']}")
        except ZenodoError as exc:
            if exc.status == 404:
                raise ZenodoError(
                    "The deposition in the state file no longer exists on Zenodo. "
                    "Delete the state file to start again, or adopt a deposition with --adopt."
                ) from None
            raise
    elif adopt_id is not None:
        _, dep = client.request("GET", f"/deposit/depositions/{adopt_id}")
    else:
        same = [d for d in _list_depositions(client) if d.get("title") == spec.metadata["title"]]
        if same and not allow_duplicate_title:
            listing = ", ".join(f"{d['id']} ({d.get('state')})" for d in same)
            raise ZenodoError(
                f"Depositions with this title already exist: {listing}. Use --adopt ID to "
                "continue with one of them, or --allow-duplicate-title to create another."
            )
        _, dep = client.request("POST", "/deposit/depositions", json_body={})
    assert dep is not None

    if dep.get("submitted") or dep.get("state") == "done":
        state.update(deposition_id=dep["id"], published=True)
        raise ZenodoError(
            f"Deposition {dep['id']} is already published. Use new-version to publish changes."
        )
    state["deposition_id"] = dep["id"]
    _, dep = client.request(
        "PUT", f"/deposit/depositions/{dep['id']}", json_body={"metadata": spec.metadata}
    )
    prereserved = (dep.get("metadata") or {}).get("prereserve_doi") or {}
    if prereserved.get("doi"):
        state["reserved_doi"] = prereserved["doi"]
    state["metadata_set"] = True
    return dep


def remote_files(client: ZenodoClient, deposition_id: int) -> dict[str, dict[str, Any]]:
    _, files = client.request("GET", f"/deposit/depositions/{deposition_id}/files")
    return {f["filename"]: f for f in files or []}


def upload_files(
    client: ZenodoClient,
    state: dict[str, Any],
    local: Sequence[LocalFile],
    prune: bool = False,
    report: Callable[[str], None] = lambda _: None,
) -> None:
    """Upload files that are missing or differ on Zenodo. Safe to re-run after an interruption."""
    dep_id = state["deposition_id"]
    _, dep = client.request("GET", f"/deposit/depositions/{dep_id}")
    bucket = dep["links"]["bucket"]
    existing = remote_files(client, dep_id)
    wanted = {f.name for f in local}
    extra = sorted(set(existing) - wanted)
    if extra and not prune:
        raise ZenodoError(
            f"Files on the draft are not in the release config: {extra}. Use --prune."
        )
    for name in extra:
        client.request("DELETE", f"/deposit/depositions/{dep_id}/files/{existing[name]['id']}")
        report(f"removed {name}")

    for f in local:
        remote = existing.get(f.name)
        if remote and _md5_of(remote.get("checksum")) == f.md5:
            report(f"unchanged {f.name}")
        else:
            if remote:
                client.request("DELETE", f"/deposit/depositions/{dep_id}/files/{remote['id']}")
            _, info = client.request("PUT", f"{bucket}/{quote(f.name)}", body_file=f.path)
            if _md5_of((info or {}).get("checksum")) != f.md5:
                # Remove the bad copy so a re-run uploads it again, then stop.
                bad = remote_files(client, dep_id).get(f.name)
                if bad:
                    client.request("DELETE", f"/deposit/depositions/{dep_id}/files/{bad['id']}")
                raise ZenodoError(f"Zenodo checksum for {f.name} does not match the local file")
            report(f"uploaded {f.name}")
        state.setdefault("files", {})[f.name] = {"size": f.size, "sha256": f.sha256, "md5": f.md5}


def verify_draft(
    client: ZenodoClient, state: dict[str, Any], local: Sequence[LocalFile]
) -> list[str]:
    """Compare the draft's files with the local files. Returns a list of problems (empty if OK)."""
    remote = remote_files(client, state["deposition_id"])
    problems = []
    for f in local:
        r = remote.get(f.name)
        if r is None:
            problems.append(f"missing on Zenodo: {f.name}")
        elif _md5_of(r.get("checksum")) != f.md5:
            problems.append(f"checksum differs: {f.name}")
        elif int(r.get("filesize", -1)) != f.size:
            problems.append(f"size differs: {f.name}")
    for name in sorted(set(remote) - {f.name for f in local}):
        problems.append(f"unexpected file on Zenodo: {name}")
    return problems


def check_draft_metadata(
    client: ZenodoClient, state: dict[str, Any], spec: ReleaseSpec
) -> list[str]:
    _, dep = client.request("GET", f"/deposit/depositions/{state['deposition_id']}")
    remote = dep.get("metadata") or {}
    problems = []
    for key, want in spec.metadata.items():
        if key == "communities":
            got = [c.get("identifier") or c.get("id") for c in remote.get("communities", [])]
            if got != [c["identifier"] for c in want]:
                problems.append(f"community on the draft is {got}")
        elif key in ("creators", "related_identifiers", "keywords"):
            continue  # Zenodo normalises these; title/version/license are compared instead
        elif remote.get(key) != want:
            problems.append(f"metadata '{key}' on the draft differs from the release config")
    return problems


def publish(
    client: ZenodoClient,
    spec: ReleaseSpec,
    state: dict[str, Any],
    local: Sequence[LocalFile],
    approval: str | None,
) -> dict[str, Any]:
    """Publish the draft. Requires the approval fingerprint of exactly what was reviewed."""
    expected = fingerprint(client.api_base, spec, local)
    if approval != expected:
        raise ZenodoError(
            "Approval does not match what is about to be published. Run 'review', check the "
            "output, then pass its fingerprint with --approve."
        )
    dep_id = state.get("deposition_id")
    if not dep_id:
        raise ZenodoError("No draft exists. Run 'draft' first.")
    _, dep = client.request("GET", f"/deposit/depositions/{dep_id}")
    if dep.get("submitted"):
        state["published"] = True  # already published; never publish twice
        return dep
    problems = verify_draft(client, state, local) + check_draft_metadata(client, state, spec)
    if problems:
        raise ZenodoError("Draft is not ready to publish: " + "; ".join(problems))
    client.request("POST", f"/deposit/depositions/{dep_id}/actions/publish")
    _, dep = client.request("GET", f"/deposit/depositions/{dep_id}")
    if not dep.get("submitted"):
        raise ZenodoError("Publish was requested but the deposition is not published; check Zenodo")
    state.update(published=True, doi=dep.get("doi"), record_id=dep.get("record_id") or dep["id"])
    # The DOI reserved at draft time is expected to equal the minted one. The sandbox uses a
    # different test prefix, so a mismatch there is normal. On production it needs a look.
    state["doi_matches_reserved"] = state.get("reserved_doi") == state["doi"]
    _, rec = client.request("GET", f"/records/{state['record_id']}")
    state["concept_doi"] = rec.get("conceptdoi")
    state["concept_id"] = rec.get("conceptrecid")
    return dep


def find_inclusion_request(client: ZenodoClient, record_id: int | str) -> dict[str, Any] | None:
    _, body = client.request("GET", "/requests?size=50&sort=newest&q=type:community-inclusion")
    for hit in (body or {}).get("hits", {}).get("hits", []):
        if str((hit.get("topic") or {}).get("record")) == str(record_id):
            return hit
    return None


def community_status(
    client: ZenodoClient, spec: ReleaseSpec, state: dict[str, Any]
) -> dict[str, Any]:
    """Report community review. A release is complete only once the record is in the community."""
    if not spec.community:
        return {"community": None, "complete": bool(state.get("published"))}
    if not state.get("published"):
        return {"community": spec.community, "complete": False, "request": None}
    req = find_inclusion_request(client, state["record_id"])
    if req is None:
        # An accepted request may no longer appear among open ones; check the record itself.
        _, rec = client.request("GET", f"/records/{state['record_id']}")
        member = spec.community in [
            c.get("id") for c in (rec.get("metadata") or {}).get("communities", [])
        ]
        return {
            "community": spec.community,
            "complete": member,
            "request": None,
            "in_community": member,
        }
    state["request_id"] = req["id"]
    _, rec = client.request("GET", f"/records/{state['record_id']}")
    member = spec.community in [
        c.get("id") for c in (rec.get("metadata") or {}).get("communities", [])
    ]
    accepted = req.get("status") == "accepted"
    return {
        "community": spec.community,
        "request": req["id"],
        "request_status": req.get("status"),
        "in_community": member,
        "complete": accepted and member,
    }


def accept_community_request(
    client: ZenodoClient, state: dict[str, Any], request_id: str, approval: str | None
) -> dict[str, Any]:
    """Accept the inclusion request. ``approval`` must equal the request id being accepted."""
    if approval != request_id:
        raise ZenodoError("Pass --approve-accept with the id of the request you are accepting")
    if state.get("request_id") and state["request_id"] != request_id:
        raise ZenodoError("That request does not belong to this release's record")
    _, body = client.request("GET", f"/requests/{request_id}")
    if str((body.get("topic") or {}).get("record")) != str(state.get("record_id")):
        raise ZenodoError("That request is not for this release's record")
    if body.get("status") == "accepted":
        return body
    _, body = client.request("POST", f"/requests/{request_id}/actions/accept")
    return body


def build_manifest(
    client: ZenodoClient, spec: ReleaseSpec, state: dict[str, Any], label: str
) -> dict[str, Any]:
    """Authoritative release manifest taken from the published record."""
    if not state.get("published"):
        raise ZenodoError("The release is not published yet")
    _, rec = client.request("GET", f"/records/{state['record_id']}")
    local = state.get("files", {})
    files = []
    for f in sorted(rec.get("files", []), key=lambda x: x["key"]):
        md5 = _md5_of(f.get("checksum"))
        known = local.get(f["key"], {})
        files.append(
            {
                "name": f["key"],
                "size": f["size"],
                "md5": md5,
                "sha256": known.get("sha256"),
                "download_url": (f.get("links") or {}).get("self"),
                "matches_local": bool(known) and known.get("md5") == md5,
            }
        )
    meta = rec.get("metadata") or {}
    return {
        "release_id": spec.release_id,
        "target": label,
        "record_id": rec.get("id"),
        "doi": rec.get("doi"),
        "concept_doi": rec.get("conceptdoi"),
        "record_url": (rec.get("links") or {}).get("self_html"),
        "title": meta.get("title"),
        "version": meta.get("version"),
        "license": (meta.get("license") or {}).get("id"),
        "publication_date": meta.get("publication_date"),
        "community": spec.community,
        "community_complete": community_status(client, spec, state).get("complete"),
        "files": files,
    }


def new_version(client: ZenodoClient, state: dict[str, Any]) -> dict[str, Any]:
    """Create a new-version draft of the published record. Explicit; never done implicitly."""
    if not state.get("published"):
        raise ZenodoError("Nothing is published yet; use 'draft'")
    _, body = client.request(
        "POST", f"/deposit/depositions/{state['deposition_id']}/actions/newversion"
    )
    draft_id = int(str(body["links"]["latest_draft"]).rstrip("/").rsplit("/", 1)[1])
    state.setdefault("history", []).append(
        {k: state.get(k) for k in ("deposition_id", "record_id", "doi")}
    )
    for k in ("published", "doi", "record_id", "request_id", "metadata_set", "files"):
        state.pop(k, None)
    state["deposition_id"] = draft_id
    return body
