"""Schemas for the release configuration and manifest formats."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from hfx_tools.release_formats import (
    FORMAT_KINDS,
    assert_valid_release_document,
    load_format_schema,
    validate_release_document,
    validate_release_file,
)

REPO = Path(__file__).resolve().parent.parent
QC_CONFIG = {
    "release_id": "r1",
    "glob": "*.freqs.gz",
    "columns": {"haplotype": "Haplo", "frequency": "Freq", "count": "Count"},
    "loci": ["A", "B", ["DRB3", "DRB4", "DRB5"], "DRB1"],
    "expected_fields": 2,
    "null_alleles": ["DRBX*NNNN"],
}
ZENODO = json.loads((REPO / "examples/zenodo/release.example.json").read_text())
RELEASE_MANIFEST = {
    "release_id": "r1",
    "target": "sandbox",
    "record_id": 1001,
    "doi": "10.5072/zenodo.1001",
    "concept_doi": None,
    "community": None,
    "community_complete": True,
    "files": [{"name": "a.gz", "size": 3, "md5": "0" * 32, "sha256": "1" * 64,
               "download_url": "https://x/a.gz", "matches_local": True}],
}  # fmt: skip


@pytest.mark.parametrize("kind", sorted(FORMAT_KINDS))
def test_every_schema_is_itself_valid(kind):
    from jsonschema.validators import validator_for

    schema = load_format_schema(kind)
    validator_for(schema).check_schema(schema)


def test_unknown_kind():
    with pytest.raises(ValueError, match="Unknown format"):
        validate_release_document("nope", {})


@pytest.mark.parametrize(
    "kind,doc",
    [("release-qc-config", QC_CONFIG), ("zenodo-release", ZENODO),
     ("release-manifest", RELEASE_MANIFEST)],
)  # fmt: skip
def test_valid_documents(kind, doc):
    assert validate_release_document(kind, doc) == []


def test_shipped_example_passes_code_validation_too():
    assert validate_release_document("zenodo-release", ZENODO) == []


def test_qc_config_rejects_typos_and_bad_types():
    bad = {**QC_CONFIG, "expected_field": 2, "loci": [3]}
    paths = {i.path for i in validate_release_document("release-qc-config", bad)}
    assert "" in paths and "loci[0]" in paths


def test_zenodo_release_schema_errors_are_located():
    doc = copy.deepcopy(ZENODO)
    del doc["metadata"]["title"]
    doc["files"] = []
    issues = validate_release_document("zenodo-release", doc)
    assert {i.path for i in issues} >= {"metadata", "files"}


def test_zenodo_release_code_level_checks_are_included():
    doc = copy.deepcopy(ZENODO)
    doc["metadata"]["creators"][0]["orcid"] = "0000-0002-1825-0098"  # bad check digit
    issues = validate_release_document("zenodo-release", doc)
    assert len(issues) == 1 and "orcid" in issues[0].message.lower()
    doc = copy.deepcopy(ZENODO)
    doc["files"] = ["../secret"]
    assert validate_release_document("zenodo-release", doc)


def test_release_manifest_checks_hash_shapes():
    doc = copy.deepcopy(RELEASE_MANIFEST)
    doc["files"][0]["md5"] = "xyz"
    assert [i.path for i in validate_release_document("release-manifest", doc)] == [
        "files[0].md5"
    ]


def test_validate_file_reports_unreadable_and_bad_json(tmp_path):
    assert "cannot read" in validate_release_file("zenodo-release", tmp_path / "no.json")[0].message
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    assert "cannot read" in validate_release_file("zenodo-release", bad)[0].message


def test_assert_valid_lists_problems():
    with pytest.raises(ValueError, match="Invalid release-qc-config"):
        assert_valid_release_document("release-qc-config", {"glob": 1})


# Trimmed copies of the NMDP nine-locus release files (file lists cut to a few entries; no
# frequency data, no tokens). They must stay valid: the schemas reject unknown keys, so this
# catches a schema that is stricter than a real release.
NMDP = REPO / "tests/data/nmdp-9loc"


@pytest.mark.parametrize(
    "kind,name",
    [
        ("release-qc-config", "release-qc-config.json"),
        ("zenodo-release", "zenodo-release.json"),
        ("release-manifest", "release-manifest.json"),
    ],
)
def test_real_nmdp_release_files_are_valid(kind, name):
    assert validate_release_file(kind, NMDP / name) == []
