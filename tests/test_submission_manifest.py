"""Submission manifest builder."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from hfx_tools import __version__
from hfx_tools.release_formats import validate_release_document
from hfx_tools.submission_manifest import build_submission_manifest

FILES = [{"name": "POP1.freqs.gz", "size": 10, "sha256": "a" * 64, "md5": "b" * 32, "role": "data",
          "extra": "dropped"}]  # fmt: skip
WHEN = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def test_minimal_manifest():
    doc = build_submission_manifest("r1", FILES, created_at=WHEN)
    assert doc["created_at"] == "2026-12-14T12:00:00Z"
    assert doc["hfx_tools_version"] == __version__
    assert doc["files"] == [{k: v for k, v in FILES[0].items() if k != "extra"}]
    assert validate_release_document("submission-manifest", doc) == []


def test_full_manifest_records_counts_not_reports():
    doc = build_submission_manifest(
        "r1",
        FILES,
        submission_id="sub-7",
        submitter={"name": "Ada", "affiliation": "Inst", "github": "ada",
                   "orcid": "https://orcid.org/0000-0002-1825-0097"},
        validation={"ok": True, "summary": {"errors": 0, "warnings": 2}, "issues": ["x"]},
        qc={"summary": {"files": 1, "populations": 1, "errors": 0, "warnings": 3}, "files": []},
        release_manifest={"target": "sandbox", "record_id": 5, "doi": "10.5072/z.5",
                          "files": [], "token": "leak?"},
    )  # fmt: skip
    assert doc["submitter"]["orcid"] == "0000-0002-1825-0097"
    assert doc["validation"] == {"ok": True, "errors": 0, "warnings": 2}
    assert doc["qc"] == {"files": 1, "populations": 1, "errors": 0, "warnings": 3}
    assert doc["zenodo"] == {"target": "sandbox", "record_id": 5, "doi": "10.5072/z.5"}
    assert "issues" not in str(doc["validation"])


def test_invalid_input_is_rejected():
    with pytest.raises(ValueError):
        build_submission_manifest("bad id", FILES)
    with pytest.raises(ValueError):
        build_submission_manifest("r1", [{"name": "a", "size": 1, "sha256": "short"}])
    with pytest.raises(ValueError):
        build_submission_manifest("r1", [])
    with pytest.raises(ValueError, match="GitHub"):
        build_submission_manifest("r1", FILES, submitter={"name": "A", "affiliation": "B",
                                                          "github": "-x"})  # fmt: skip
