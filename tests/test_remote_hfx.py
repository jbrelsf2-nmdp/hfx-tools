"""Remote HFX archives, schema validation, streaming loaders, and CLI behaviour."""

from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeOpener

from hfx_tools.build import build_hfx_from_folder
from hfx_tools.io import iter_frequency_rows, load_frequency_rows, read_hfx_bundle
from hfx_tools.pack import pack_hfx
from hfx_tools.qc import qc_hfx, qc_report_path
from hfx_tools.schema import assert_valid_document, validate_document

URL = "https://zenodo.org/records/123/files/AAFA.freqs.gz"
CSV = b"Haplo,Count,Freq\nA*01:01,10,0.25\nA*02:01,30,0.75\n"
HEADER = {"Haplo": "haplotype", "Freq": "frequency"}


@pytest.fixture
def remote_doc(valid_doc: dict[str, Any]) -> dict[str, Any]:
    valid_doc.pop("frequencyData")
    valid_doc["metadata"]["frequencyLocation"] = URL
    valid_doc["metadata"]["frequencyFileHeader"] = dict(HEADER)
    return valid_doc


def write_json(path: Path, obj: dict[str, Any]) -> Path:
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any real urlopen call in these tests is a bug."""

    def boom(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr("urllib.request.urlopen", boom)


# ---- remote archives -------------------------------------------------------------


def test_pack_remote_creates_lightweight_archive_without_network(tmp_path, remote_doc):
    meta = write_json(tmp_path / "metadata.json", remote_doc)
    out = tmp_path / "remote.hfx"

    pack_hfx(meta, out, write_manifest=True, hash_alg="sha256")

    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
        bundled = json.loads(z.read("metadata.json"))
        manifest = json.loads(z.read("MANIFEST.json"))
    assert names == {"metadata.json", "MANIFEST.json"}  # no data file, no empty checksum list
    assert bundled["metadata"]["frequencyLocation"] == URL
    assert bundled["metadata"]["frequencyFileHeader"] == HEADER
    assert_valid_document(bundled)
    remote = [f for f in manifest["files"] if f.get("remote")]
    assert remote == [{"path": "AAFA.freqs.gz", "url": URL, "remote": True}]


def test_pack_remote_records_supplied_checksums(tmp_path, remote_doc):
    meta = write_json(tmp_path / "metadata.json", remote_doc)
    out = tmp_path / "remote.hfx"
    sha = hashlib.sha256(CSV).hexdigest()

    pack_hfx(
        meta,
        out,
        write_manifest=True,
        remote_checksums={
            "bytes": len(CSV),
            "sha256": sha.upper(),
            "md5": hashlib.md5(CSV).hexdigest(),
        },
    )

    with zipfile.ZipFile(out) as z:
        entry = json.loads(z.read("MANIFEST.json"))["files"][-1]
    assert entry["bytes"] == len(CSV)
    assert entry["sha256"] == sha  # normalised to lower case
    assert entry["remote"] is True


@pytest.mark.parametrize(
    "checksums",
    [{"sha256": "abc"}, {"md5": "z" * 32}, {"bytes": -1}, {"bytes": True}, {"crc32": "1"}],
)
def test_pack_remote_rejects_bad_checksums(tmp_path, remote_doc, checksums):
    meta = write_json(tmp_path / "metadata.json", remote_doc)
    with pytest.raises(ValueError):
        pack_hfx(meta, tmp_path / "x.hfx", remote_checksums=checksums)


def test_remote_checksums_require_remote_location(tmp_path, valid_doc):
    meta = write_json(tmp_path / "metadata.json", valid_doc)
    with pytest.raises(ValueError, match="http"):
        pack_hfx(meta, tmp_path / "x.hfx", remote_checksums={"bytes": 1})


@pytest.mark.parametrize(
    "location", ["https://user:pw@example.org/f.csv", "http:///f.csv", "ftp://example.org/f.csv"]
)
def test_pack_rejects_unusable_remote_locations(tmp_path, remote_doc, location):
    remote_doc["metadata"]["frequencyLocation"] = location
    meta = write_json(tmp_path / "metadata.json", remote_doc)
    with pytest.raises(ValueError):
        pack_hfx(meta, tmp_path / "x.hfx")


def test_pack_leaves_source_metadata_untouched(tmp_path, remote_doc):
    meta = write_json(tmp_path / "metadata.json", remote_doc)
    before = meta.read_text(encoding="utf-8")
    pack_hfx(meta, tmp_path / "x.hfx")
    assert meta.read_text(encoding="utf-8") == before


# ---- build -----------------------------------------------------------------------


def test_build_remote_folder_keeps_remote_location_and_ignores_local_data(tmp_path, remote_doc):
    folder = tmp_path / "in"
    folder.mkdir()
    write_json(folder / "metadata.json", remote_doc)
    (folder / "AAFA.csv").write_bytes(b"haplotype,frequency\nA*01:01,1\n")  # must not replace URL

    result = build_hfx_from_folder(folder, "out", output_dir=tmp_path / "out")

    assert result["success"], result
    with zipfile.ZipFile(result["output_path"]) as z:
        assert z.namelist().count("AAFA.csv") == 0
        assert json.loads(z.read("metadata.json"))["metadata"]["frequencyLocation"] == URL


def test_build_without_auto_update_does_not_rewrite_source(tmp_path, remote_doc):
    folder = tmp_path / "in"
    folder.mkdir()
    meta = write_json(folder / "metadata.json", remote_doc)
    before = meta.read_text(encoding="utf-8")

    result = build_hfx_from_folder(
        folder, "out", output_dir=tmp_path / "out", auto_update_frequency_location=False
    )

    assert result["success"], result
    assert meta.read_text(encoding="utf-8") == before


def test_build_reports_schema_violations(tmp_path, remote_doc):
    remote_doc["metadata"]["unexpected"] = "not allowed"
    folder = tmp_path / "in"
    folder.mkdir()
    write_json(folder / "metadata.json", remote_doc)

    result = build_hfx_from_folder(folder, "out", output_dir=tmp_path / "out")

    assert result["success"] is False
    messages = [r.message for r in result["validation_results"] if not r.passed]
    assert any("unexpected" in m for m in messages)


def test_hfx_build_cli_with_remote_data(tmp_path, remote_doc):
    folder = tmp_path / "in"
    folder.mkdir()
    write_json(folder / "metadata.json", remote_doc)
    sha = hashlib.sha256(CSV).hexdigest()

    proc = subprocess.run(
        [
            sys.executable, "-m", "hfx_tools.cli", "build", str(folder), "-n", "remote",
            "-o", str(tmp_path / "out"), "--no-auto-update-location",
            "--remote-sha256", sha, "--remote-bytes", str(len(CSV)),
        ],
        capture_output=True,
        text=True,
    )  # fmt: skip

    assert proc.returncode == 0, proc.stderr
    with zipfile.ZipFile(tmp_path / "out" / "remote.hfx") as z:
        entry = json.loads(z.read("MANIFEST.json"))["files"][-1]
    assert entry["sha256"] == sha


def test_hfx_pack_cli_rejects_malformed_remote_checksum(tmp_path, remote_doc):
    meta = write_json(tmp_path / "metadata.json", remote_doc)
    proc = subprocess.run(
        [sys.executable, "-m", "hfx_tools.cli", "pack", str(meta), "-o", str(tmp_path / "x.hfx"),
         "--remote-sha256", "nope"],
        capture_output=True,
        text=True,
    )  # fmt: skip
    assert proc.returncode != 0
    assert "sha256" in proc.stderr


# ---- schema validation -----------------------------------------------------------


def test_valid_document_has_no_issues(valid_doc):
    assert validate_document(valid_doc) == []


def test_schema_rejects_additional_properties_with_paths(valid_doc):
    valid_doc["metadata"]["submissionIdentity"] = {"name": "x"}
    valid_doc["qc"] = {"nHaplotypes": 2}
    paths = {i.path for i in validate_document(valid_doc)}
    assert paths == {"", "metadata"}  # reported at the object that contains the extra key


def test_schema_reports_nested_type_errors(valid_doc):
    valid_doc["metadata"]["producer"] = "just a string"
    valid_doc["metadata"]["cohortDescription"]["cohortSize"] = "two"
    issues = {i.path for i in validate_document(valid_doc)}
    assert "metadata.producer" in issues


@pytest.mark.parametrize("version", [None, 1, "9.9.9"])
def test_schema_unknown_version(valid_doc, version):
    valid_doc["version"] = version
    issues = validate_document(valid_doc)
    assert issues and issues[0].path == "version"


def test_assert_valid_document_lists_problems(valid_doc):
    del valid_doc["metadata"]["hfeMethod"]
    with pytest.raises(ValueError, match="hfeMethod"):
        assert_valid_document(valid_doc)


def test_pack_refuses_schema_invalid_document_unless_skipped(tmp_path, valid_doc):
    del valid_doc["metadata"]["hfeMethod"]
    meta = write_json(tmp_path / "metadata.json", valid_doc)
    with pytest.raises(ValueError, match="schema"):
        pack_hfx(meta, tmp_path / "x.hfx")
    pack_hfx(meta, tmp_path / "x.hfx", validate_schema=False)
    assert (tmp_path / "x.hfx").exists()


# ---- loading ---------------------------------------------------------------------


def test_load_rows_from_remote_gzip_uses_cache(tmp_path, remote_doc, fetch_options):
    opener = FakeOpener(gzip.compress(CSV))
    options = fetch_options(opener)
    meta = write_json(tmp_path / "metadata.json", remote_doc)

    first = load_frequency_rows(meta, remote_doc, options)
    second = list(iter_frequency_rows(meta, remote_doc, options))

    assert first == second == [("A*01:01", 0.25), ("A*02:01", 0.75)]
    assert opener.calls == 1


def test_load_rows_offline_without_cache_fails(tmp_path, remote_doc, fetch_options):
    from hfx_tools.remote import OfflineError

    meta = write_json(tmp_path / "metadata.json", remote_doc)
    with pytest.raises(OfflineError):
        load_frequency_rows(meta, remote_doc, fetch_options(FakeOpener(CSV), offline=True))


def test_load_rows_verifies_checksum(tmp_path, remote_doc, fetch_options):
    from hfx_tools.remote import ChecksumError

    meta = write_json(tmp_path / "metadata.json", remote_doc)
    options = fetch_options(FakeOpener(CSV), expected_sha256="0" * 64)
    with pytest.raises(ChecksumError):
        load_frequency_rows(meta, remote_doc, options)


def test_local_gzipped_csv_is_supported_and_streamed(tmp_path, valid_doc):
    (tmp_path / "AAFA.freqs.gz").write_bytes(gzip.compress(CSV))
    valid_doc.pop("frequencyData")
    valid_doc["metadata"]["frequencyLocation"] = "file://AAFA.freqs.gz"
    valid_doc["metadata"]["frequencyFileHeader"] = dict(HEADER)
    meta = write_json(tmp_path / "metadata.json", valid_doc)

    rows = iter_frequency_rows(meta, valid_doc)

    assert next(rows) == ("A*01:01", 0.25)  # a generator: rows are produced one at a time
    assert list(rows) == [("A*02:01", 0.75)]


def test_local_gzipped_csv_can_be_packed(tmp_path, valid_doc):
    (tmp_path / "AAFA.csv.gz").write_bytes(gzip.compress(CSV))
    valid_doc.pop("frequencyData")
    valid_doc["metadata"]["frequencyLocation"] = "file://AAFA.csv.gz"
    valid_doc["metadata"]["frequencyFileHeader"] = dict(HEADER)
    meta = write_json(tmp_path / "metadata.json", valid_doc)

    pack_hfx(meta, tmp_path / "x.hfx", write_manifest=True, hash_alg="sha256")

    with zipfile.ZipFile(tmp_path / "x.hfx") as z:
        assert z.read("AAFA.csv.gz") == gzip.compress(CSV)  # stored byte-for-byte


def test_unsupported_local_file_type_rejected(tmp_path, valid_doc):
    (tmp_path / "data.xlsx").write_bytes(b"x")
    valid_doc.pop("frequencyData")
    valid_doc["metadata"]["frequencyLocation"] = "file://data.xlsx"
    meta = write_json(tmp_path / "metadata.json", valid_doc)
    with pytest.raises(ValueError, match="Unsupported"):
        load_frequency_rows(meta, valid_doc)


def test_malformed_csv_header_reports_columns(tmp_path, valid_doc):
    (tmp_path / "bad.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    valid_doc.pop("frequencyData")
    valid_doc["metadata"]["frequencyLocation"] = "file://bad.csv"
    meta = write_json(tmp_path / "metadata.json", valid_doc)
    with pytest.raises(ValueError, match="columns"):
        load_frequency_rows(meta, valid_doc)


def test_malformed_frequency_value_raises(tmp_path, valid_doc):
    (tmp_path / "bad.csv").write_text("haplotype,frequency\nA*01:01,abc\n", encoding="utf-8")
    valid_doc.pop("frequencyData")
    valid_doc["metadata"]["frequencyLocation"] = "file://bad.csv"
    meta = write_json(tmp_path / "metadata.json", valid_doc)
    with pytest.raises(ValueError):
        load_frequency_rows(meta, valid_doc)


def test_transforming_remote_bundle_gives_clear_error(tmp_path, remote_doc):
    meta = write_json(tmp_path / "metadata.json", remote_doc)
    pack_hfx(meta, tmp_path / "r.hfx")
    with pytest.raises(ValueError, match="remote"):
        read_hfx_bundle(tmp_path / "r.hfx")
    with pytest.raises(ValueError, match="remote"):
        read_hfx_bundle(meta)


# ---- QC report location ----------------------------------------------------------


def test_qc_writes_sidecar_and_never_modifies_document(tmp_path, valid_doc, capsys):
    meta = write_json(tmp_path / "metadata.json", valid_doc)
    before = meta.read_text(encoding="utf-8")

    qc_hfx(meta, write_metadata=True, index_row=False, topk=[1])

    assert meta.read_text(encoding="utf-8") == before
    report = json.loads(qc_report_path(meta).read_text(encoding="utf-8"))
    assert report["nHaplotypes"] == 2
    assert "qc" not in json.loads(before)
    capsys.readouterr()


def test_qc_runs_on_remote_data_via_cache(tmp_path, remote_doc, fetch_options, capsys):
    meta = write_json(tmp_path / "metadata.json", remote_doc)
    qc_hfx(meta, False, False, [1], fetch_options(FakeOpener(CSV)))
    assert json.loads(capsys.readouterr().out)["nHaplotypes"] == 2
