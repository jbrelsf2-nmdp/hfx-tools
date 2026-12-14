from __future__ import annotations

import json
import shutil
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .io import parse_frequency_location, read_hfx_json
from .remote import remote_basename, validate_remote_url
from .schema import assert_valid_document
from .submission_identity import validate_submission_identity
from .util import file_hash

IDENTITY_ARCNAME = "submission-identity.json"
_FIXED_TIME = (1980, 1, 1, 0, 0, 0)
_REMOTE_CHECKSUM_KEYS = ("bytes", "sha256", "md5")


def pack_hfx(
    metadata_json: Path,
    out_path: Path,
    write_manifest: bool = False,
    hash_alg: str | None = None,
    submission_identity: Mapping[str, Any] | None = None,
    remote_checksums: Mapping[str, Any] | None = None,
    validate_schema: bool = True,
    reproducible: bool = False,
    remote_name: str | None = None,
) -> None:
    """Pack a metadata JSON (and any local frequency file) into a ``.hfx`` archive.

    The archive always contains ``metadata.json``. For a local ``file://`` location the
    data file is added too. For an ``http(s)://`` location nothing is downloaded and
    the data file is not included; the location stays in ``metadata.frequencyLocation``.

    Args:
        metadata_json: Source metadata JSON. It is never modified.
        out_path: Output ``.hfx`` path.
        write_manifest: Add ``MANIFEST.json``.
        hash_alg: ``"md5"`` or ``"sha256"``; adds checksums for bundled files.
        submission_identity: Contributor identity. It is stored in the separate archive
            member ``submission-identity.json`` because the HFX schema does not allow
            extra properties in ``metadata.json``.
        remote_checksums: Known ``bytes``, ``sha256`` and/or ``md5`` of the remote file,
            recorded in ``MANIFEST.json``. They are supplied by the caller; this function
            makes no network requests.
        validate_schema: Validate the document against the HFX JSON Schema before
            writing. Disable only for debugging.
        remote_name: File name to record for a remote data file in ``MANIFEST.json`` (default:
            taken from the URL).
        reproducible: Use fixed timestamps and permissions inside the archive, so the same
            input always gives the same archive bytes.

    Raises:
        ValueError: invalid document, remote location, checksums, or identity.
        FileNotFoundError: a referenced local frequency file does not exist.
    """
    hfx = read_hfx_json(metadata_json)
    # Ensure top-level version per schema
    if "version" not in hfx:
        hfx["version"] = "0.1.1"
    md = hfx.get("metadata", {})
    if "frequencyLocation" not in md:
        raise ValueError("metadata.frequencyLocation is required")
    identity = validate_submission_identity(submission_identity) if submission_identity else None

    freq_loc = md["frequencyLocation"]
    kind, rel = parse_frequency_location(freq_loc)

    if remote_checksums and kind != "http":
        raise ValueError("remote_checksums can only be used with an http(s) frequencyLocation")

    files_to_add: list[tuple[Path, str]] = []

    # Always include metadata.json (submission JSON)
    # We write it into the archive as "metadata.json"
    # (even if the input file was called something else)
    metadata_arcname = "metadata.json"

    freq_file_path: Path | None = None
    freq_arcname: str | None = None
    remote_record: dict[str, Any] | None = None

    if kind == "inline":
        pass
    elif kind == "file" and rel is not None:
        freq_file_path = (metadata_json.parent / rel).resolve()
        if not freq_file_path.exists():
            raise FileNotFoundError(f"Referenced frequency file not found: {freq_file_path}")

        freq_arcname = freq_file_path.name  # store at top level in archive
        md["frequencyLocation"] = f"file://{freq_arcname}"
        hfx["metadata"] = md
        files_to_add.append((freq_file_path, freq_arcname))
    elif kind == "http":
        validate_remote_url(freq_loc)
        remote_record = {
            "path": remote_name or remote_basename(freq_loc),
            "url": freq_loc,
            "remote": True,
        }
        remote_record.update(_clean_remote_checksums(remote_checksums))
    else:  # pragma: no cover - parse_frequency_location only returns the kinds above
        raise ValueError(f"Unsupported frequencyLocation: {freq_loc}")

    if validate_schema:
        assert_valid_document(hfx)

    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Build MANIFEST entries as we add files
    manifest_files: list[dict[str, Any]] = []

    def _manifest_add(arcname: str, data_bytes: int, digest: str | None):
        rec = {"path": arcname, "bytes": int(data_bytes)}
        if digest is not None and hash_alg is not None:
            rec[hash_alg] = digest
        manifest_files.append(rec)

    def put(z: zipfile.ZipFile, name: str, data: bytes) -> None:
        if reproducible:
            z.writestr(_info(name), data)
        else:
            z.writestr(name, data)

    with zipfile.ZipFile(out_path, mode="w", compression=zipfile.ZIP_DEFLATED) as z:
        # Write metadata.json from in-memory JSON to ensure normalized formatting & updated pointer
        meta_bytes = json.dumps(hfx, indent=2).encode("utf-8") + b"\n"
        put(z, metadata_arcname, meta_bytes)
        _manifest_add(metadata_arcname, len(meta_bytes), None)

        if identity is not None:
            identity_bytes = json.dumps(identity, indent=2).encode("utf-8") + b"\n"
            put(z, IDENTITY_ARCNAME, identity_bytes)
            _manifest_add(IDENTITY_ARCNAME, len(identity_bytes), None)

        for src_path, arcname in files_to_add:
            if reproducible:
                with src_path.open("rb") as fin:
                    big = src_path.stat().st_size > 2**31
                    with z.open(_info(arcname), "w", force_zip64=big) as fout:
                        shutil.copyfileobj(fin, fout, 1 << 20)
            else:
                z.write(src_path, arcname)
            digest = file_hash(src_path, hash_alg) if hash_alg else None
            _manifest_add(arcname, src_path.stat().st_size, digest)

        if write_manifest:
            man_files = [*manifest_files, *([remote_record] if remote_record else [])]
            man = {
                "format": "hfx-bundle-manifest-v1",
                "files": man_files,
            }
            man_bytes = json.dumps(man, indent=2).encode("utf-8") + b"\n"
            put(z, "MANIFEST.json", man_bytes)

        # Optional classic checksum listing (bundled files only, so `sha256sum -c` works)
        if hash_alg:
            lines = []
            for rec in manifest_files:
                if hash_alg in rec:
                    lines.append(f"{rec[hash_alg]}  {rec['path']}")
            if lines:
                put(z, f"{hash_alg.upper()}SUMS", ("\n".join(lines) + "\n").encode("utf-8"))


def _info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    return info


def _clean_remote_checksums(values: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalise caller-supplied remote file size and digests."""
    if not values:
        return {}
    unknown = set(values) - set(_REMOTE_CHECKSUM_KEYS)
    if unknown:
        raise ValueError(f"Unknown remote checksum keys: {sorted(unknown)}")
    out: dict[str, Any] = {}
    if values.get("bytes") is not None:
        size = values["bytes"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError("remote 'bytes' must be a non-negative integer")
        out["bytes"] = size
    for key, length in (("sha256", 64), ("md5", 32)):
        if values.get(key) is not None:
            digest = str(values[key]).strip().lower()
            if len(digest) != length or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError(f"remote '{key}' must be {length} hexadecimal characters")
            out[key] = digest
    return out
