"""Build the submission manifest: one non-secret record of a submission's files and checks.

The manifest links what was submitted (file names, sizes, hashes), how it was checked (counts
only, never the full reports), and where it was published (the Zenodo record). It holds no
tokens and no frequency data. Its format is ``schemas/submission-manifest.schema.json``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .release_formats import assert_valid_release_document
from .submission_identity import validate_submission_identity

FORMAT = "hfx-submission-manifest"
FORMAT_VERSION = 1
_FILE_KEYS = ("name", "size", "sha256", "md5", "role")
_ZENODO_KEYS = (
    "target", "record_id", "doi", "concept_doi", "record_url", "community",
    "community_complete", "version", "license",
)  # fmt: skip


def build_submission_manifest(
    release_id: str,
    files: Sequence[Mapping[str, Any]],
    *,
    submission_id: str | None = None,
    submitter: Mapping[str, Any] | None = None,
    validation: Mapping[str, Any] | None = None,
    qc: Mapping[str, Any] | None = None,
    release_manifest: Mapping[str, Any] | None = None,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """Assemble and validate a submission manifest.

    Args:
        release_id: Release identifier (letters, digits, ``.``, ``_``, ``-``).
        files: Dicts with ``name``, ``size``, ``sha256`` and optionally ``md5`` and ``role``.
        submission_id: The caller's own identifier for the submission.
        submitter: Identity as accepted by ``validate_submission_identity``.
        validation: A ``ValidationReport.to_dict()`` (or any mapping with ``ok``/``summary``).
        qc: The result of ``qc_release`` (its ``summary`` is recorded, not the report).
        release_manifest: The ``hfx-zenodo manifest`` output of the published record.
        created_at: Timestamp; defaults to now in UTC.

    Raises:
        ValueError: the assembled manifest does not match the schema.
    """
    stamp = (created_at or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z")
    doc: dict[str, Any] = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "release_id": release_id,
        "created_at": stamp,
        "hfx_tools_version": __version__,
        "files": [{k: f[k] for k in _FILE_KEYS if f.get(k) is not None} for f in files],
    }
    if submission_id:
        doc["submission_id"] = submission_id
    if submitter:
        doc["submitter"] = validate_submission_identity(submitter)
    if validation is not None:
        counts = validation["summary"]
        doc["validation"] = {
            "ok": bool(validation["ok"]),
            "errors": int(counts["errors"]),
            "warnings": int(counts["warnings"]),
        }
    if qc is not None:
        s = qc["summary"]
        doc["qc"] = {k: int(s[k]) for k in ("files", "populations", "errors", "warnings")}
    if release_manifest is not None:
        doc["zenodo"] = {k: release_manifest[k] for k in _ZENODO_KEYS if k in release_manifest}
    assert_valid_release_document("submission-manifest", doc)
    return doc
