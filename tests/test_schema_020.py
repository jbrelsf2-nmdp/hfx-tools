"""HFX 0.2.0 schema selection, with 0.1.x still working (synthetic documents only)."""

from __future__ import annotations

import json
from pathlib import Path

from hfx_tools import api


def doc_020(valid_doc: dict) -> dict:
    valid_doc["version"] = "0.2.0"
    valid_doc["metadata"]["metadataLicense"] = {"identifier": "CC0-1.0"}
    valid_doc["metadata"]["accessRights"] = {"condition": "open"}
    valid_doc["metadata"]["attribution"] = {"requiredCitation": "Synthetic et al."}
    valid_doc["metadata"]["derivedFrom"] = [{"identifier": "10.5281/zenodo.1"}]
    return valid_doc


def test_020_document_is_valid(valid_doc):
    assert api.validate_hfx_document(doc_020(valid_doc)) == []


def test_020_new_fields_rejected_in_011(valid_doc):
    doc = doc_020(valid_doc)
    doc["version"] = "0.1.1"
    assert api.validate_hfx_document(doc) != []


def test_020_bad_access_condition(valid_doc):
    doc = doc_020(valid_doc)
    doc["metadata"]["accessRights"] = {"condition": "secret"}
    issues = api.validate_hfx_document(doc)
    assert any(i.path == "metadata.accessRights.condition" for i in issues)


def test_010_and_011_still_validate(valid_doc):
    assert api.validate_hfx_document(valid_doc) == []
    # The 0.1.0 schema's frequencyLocation oneOf rejects the word "inline" (an upstream quirk).
    valid_doc["version"] = "0.1.0"
    valid_doc["metadata"]["frequencyLocation"] = "file://data.csv"
    del valid_doc["frequencyData"]
    assert api.validate_hfx_document(valid_doc) == []


def test_unknown_version_reported(valid_doc):
    valid_doc["version"] = "0.3.0"
    (issue,) = api.validate_hfx_document(valid_doc)
    assert issue.path == "version"


def test_validate_hfx_accepts_020_file(valid_doc, tmp_path: Path):
    path = tmp_path / "m.json"
    path.write_text(json.dumps(doc_020(valid_doc)))
    report = api.validate_hfx(path)
    assert not [i for i in report.errors if i.validator in ("schema_version", "json_schema")]
