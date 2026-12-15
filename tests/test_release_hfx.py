"""Building and verifying lightweight HFX files for a published release (no network)."""

from __future__ import annotations

import copy
import csv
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

from hfx_tools.io import iter_hfx_archive_rows
from hfx_tools.pack import pack_hfx
from hfx_tools.release_hfx import (
    ReleaseHfxError,
    build_release_hfx,
    verify_hfx_file,
    verify_release_dir,
)
from hfx_tools.remote import FetchOptions, fetch_remote
from hfx_tools.schema import validate_document

BASE = "https://zenodo.test/api/records/123/files"
DATA = {
    "AAA": gzip.compress(
        b"Haplo,Freq\r\nA*01:01~B*08:01,0.25\r\nA*02:01~B*07:02,0.75\r\n", mtime=0
    ),
    "BBB": gzip.compress(b"Haplo,Freq\r\nA*01:01~B*08:01,1.0\r\n", mtime=0),
}


def digest(data: bytes) -> dict[str, Any]:
    return {
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "md5": hashlib.md5(data).hexdigest(),
    }


@pytest.fixture
def cfg() -> dict[str, Any]:
    return {
        "producer": "test",
        "release": "rel-v1.0.0",
        "name_pattern": "{producer}.{release}.{population}.{loci}",
        "hfx_id_pattern": "urn:hfx:{producer}:{release}:{population}:{loci}",
        "loci_label": "A-B",
        "file_pattern": r"^(?P<population>[A-Za-z0-9]+)\.freqs\.gz$",
        "populations_csv": "populations.csv",
        "fixed": {
            "outputResolution": [
                {"locus": "A", "resolution": "g"},
                {"locus": "B", "resolution": "g"},
            ],
            "hfeMethod": {"method": "EM", "parameters": []},
            "nomenclatureUsed": {"database": "IPD-IMGT/HLA", "version": "3.57.0"},
            "producer": {
                "name": "Ada Lovelace",
                "organisation": "Institute",
                "email": "ada@example.org",
                "publication": {"doi": "10.1016/paper", "year": "2026"},
            },
            "license": {"name": "CC BY-NC-ND 4.0", "identifier": "CC-BY-NC-ND-4.0"},
            "frequencyFileHeader": {"Haplo": "haplotype", "Freq": "frequency"},
        },
        "cohort": {
            "species": "Homo sapiens",
            "geoLocation": {"ISO3166": "US"},
            "dataSource": "Registry",
            "description": (
                "{level} population '{name}' ({code}); broad group {broad_name} ({broad_code})."
            ),
            "broad_description": "Broad group '{name}' ({code}).",
        },
        "sidecar": {"trimmed": False},
    }


@pytest.fixture
def pops() -> dict[str, dict[str, str]]:
    def row(code, name, broad, level, size):
        return {
            "population_code": code,
            "population_name": name,
            "broad_population_code": broad,
            "population_level": level,
            "cohort_size": str(size),
            "country": "US",
        }

    return {
        "AAA": row("AAA", "Alpha", "GG", "detailed", 100),
        "BBB": row("BBB", "Beta", "GG", "detailed", 50),
        "GG": row("GG", "Group", "GG", "broad", 150),
    }


@pytest.fixture
def manifest() -> dict[str, Any]:
    files = [
        {
            "name": f"{code}.freqs.gz",
            **digest(data),
            "download_url": f"{BASE}/{code}.freqs.gz/content",
            "matches_local": True,
        }
        for code, data in DATA.items()
    ]
    files.append(
        {
            "name": "README.md",
            **digest(b"readme"),
            "download_url": f"{BASE}/README.md/content",
            "matches_local": True,
        }
    )
    return {
        "release_id": "rel",
        "record_id": 123,
        "doi": "10.5281/zenodo.123",
        "concept_doi": "10.5281/zenodo.122",
        "record_url": "https://zenodo.test/records/123",
        "title": "Test release",
        "version": "1.0.0",
        "license": "cc-by-nc-nd-4.0",
        "publication_date": "2026-12-14",
        "community": "sip",
        "community_complete": True,
        "files": files,
    }


@pytest.fixture
def qc(manifest) -> dict[str, Any]:
    names = {f["name"]: f for f in manifest["files"]}
    stats = {
        "records": 2, "distinct_haplotypes": 2, "frequency_sum": 1.0, "max_frequency": 0.75,
        "min_positive_frequency": 0.25, "shannon_entropy_nats": 0.56,
        "effective_number_of_haplotypes": 1.75, "top_k_cumulative_frequency": {"10": 1.0},
    }  # fmt: skip
    return {
        "files": [{"file": n, "sha256": names[n]["sha256"]} for n in names if n.endswith(".gz")],
        "populations": [
            {"population": "AAA", **stats},
            {"population": "BBB", **{**stats, "records": 1}},
        ],
    }


def build(tmp_path, cfg, manifest, qc, pops, name="out"):
    out = tmp_path / name
    return out, build_release_hfx(cfg, manifest, qc, pops, out)


def read_zip(path: Path) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    with zipfile.ZipFile(path) as z:
        return (
            json.loads(z.read("metadata.json")),
            json.loads(z.read("MANIFEST.json")),
            z.namelist(),
        )


def opener_for(**served: bytes) -> FakeOpener:
    return FakeOpener(*served.values())


# ---- building ------------------------------------------------------------------------


def test_one_valid_lightweight_hfx_per_data_file(tmp_path, cfg, manifest, qc, pops):
    out, sidecar = build(tmp_path, cfg, manifest, qc, pops)
    names = sorted(p.name for p in out.glob("*.hfx"))
    assert names == [
        "test.rel-v1.0.0.AAA.A-B.hfx",
        "test.rel-v1.0.0.BBB.A-B.hfx",
    ]  # README not matched

    doc, man, members = read_zip(out / names[0])
    assert members == ["metadata.json", "MANIFEST.json"] or set(members) == {
        "metadata.json",
        "MANIFEST.json",
    }
    assert validate_document(doc) == []
    md = doc["metadata"]
    assert md["frequencyLocation"] == f"{BASE}/AAA.freqs.gz/content"
    assert md["hfxID"] == "urn:hfx:test:rel-v1.0.0:AAA:A-B"
    assert md["frequencyFileHeader"] == {"Haplo": "haplotype", "Freq": "frequency"}
    pop = md["cohortDescription"]["population"][0]
    assert pop["populationSize"] == 100 and md["cohortDescription"]["cohortSize"] == 100
    assert "broad group Group (GG)" in pop["populationDescription"]
    assert md["creationDateTime"] == "2026-12-14T00:00:00Z"
    remote = [f for f in man["files"] if f.get("remote")]
    assert remote[0]["url"] == md["frequencyLocation"]
    assert remote[0]["path"] == "AAA.freqs.gz"  # the data file's name, not "content"
    assert remote[0]["sha256"] == digest(DATA["AAA"])["sha256"]


def test_identifiers_are_kept_apart(tmp_path, cfg, manifest, qc, pops):
    out, sidecar = build(tmp_path, cfg, manifest, qc, pops)
    doc, _, _ = read_zip(out / "test.rel-v1.0.0.AAA.A-B.hfx")
    text = json.dumps(doc)
    assert "10.5281/zenodo" not in text  # the data DOI is not in the HFX document
    assert doc["metadata"]["producer"]["publication"]["doi"] == "10.1016/paper"
    entry = sidecar["entries"]["urn:hfx:test:rel-v1.0.0:AAA:A-B"]
    assert sidecar["release"]["zenodo"]["doi"] == "10.5281/zenodo.123"
    assert sidecar["release"]["zenodo"]["community"] == "sip"
    assert entry["trimmed"] is False and entry["haplotypes"] == 2
    assert entry["data_file"] == "AAA.freqs.gz" and entry["bytes"] == len(DATA["AAA"])
    assert entry["qc"]["frequency_sum"] == 1.0 and entry["population_level"] == "detailed"
    # two HFX files share one data DOI
    assert len({sidecar["release"]["zenodo"]["doi"]}) == 1 and len(sidecar["entries"]) == 2


def test_build_is_reproducible(tmp_path, cfg, manifest, qc, pops):
    a, _ = build(tmp_path, cfg, manifest, qc, pops, "a")
    b, _ = build(tmp_path, cfg, manifest, qc, pops, "b")
    for p in a.glob("*.hfx"):
        assert p.read_bytes() == (b / p.name).read_bytes()


def test_broad_populations_use_the_broad_description(tmp_path, cfg, manifest, qc, pops):
    manifest["files"].append(
        {
            "name": "GG.freqs.gz",
            **digest(b"x"),
            "download_url": f"{BASE}/GG.freqs.gz/content",
            "matches_local": True,
        }
    )
    qc["files"].append({"file": "GG.freqs.gz", "sha256": digest(b"x")["sha256"]})
    qc["populations"].append({**qc["populations"][0], "population": "GG"})
    out, _ = build(tmp_path, cfg, manifest, qc, pops)
    doc, _, _ = read_zip(out / "test.rel-v1.0.0.GG.A-B.hfx")
    assert (
        doc["metadata"]["cohortDescription"]["population"][0]["populationDescription"]
        == "Broad group 'Group' (GG)."
    )


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda c, m, q, p: m.update(community_complete=False), "not complete"),
        (lambda c, m, q, p: q["files"][0].update(sha256="0" * 64), "QC checksum"),
        (lambda c, m, q, p: p.pop("AAA"), "population table"),
        (lambda c, m, q, p: q["populations"].pop(0), "no QC results"),
        (lambda c, m, q, p: m["files"][0].update(matches_local=False), "verified download URL"),
        (lambda c, m, q, p: c.update(file_pattern=r"^nothing$"), "No data files"),
        (lambda c, m, q, p: c.update(name_pattern="{producer}.{release}.{loci}"), "Duplicate"),
        (lambda c, m, q, p: c.update(name_pattern="{producer}/{population}"), "Unsafe"),
        (lambda c, m, q, p: c.update(hfx_id_pattern="no scheme {population}"), "URI"),
        (lambda c, m, q, p: c.update(hfx_id_pattern="urn:{nope}"), "placeholder"),
    ],
)
def test_inconsistent_inputs_are_rejected(tmp_path, cfg, manifest, qc, pops, mutate, message):
    mutate(cfg, manifest, qc, pops)
    with pytest.raises(ReleaseHfxError, match=message):
        build(tmp_path, cfg, manifest, qc, pops)


def test_schema_violations_are_reported(tmp_path, cfg, manifest, qc, pops):
    cfg["fixed"]["unsupported"] = "x"
    with pytest.raises(ReleaseHfxError, match="unsupported"):
        build(tmp_path, cfg, manifest, qc, pops)


# ---- verifying -----------------------------------------------------------------------


def options(tmp_path, *bodies: bytes, **kw) -> FetchOptions:
    return FetchOptions(opener=FakeOpener(*bodies), cache_dir=tmp_path / "cache", backoff=0.0, **kw)


def test_verify_passes_and_uses_the_archived_checksum(tmp_path, cfg, manifest, qc, pops):
    out, sidecar = build(tmp_path, cfg, manifest, qc, pops)
    path = out / "test.rel-v1.0.0.AAA.A-B.hfx"
    assert verify_hfx_file(path, options(tmp_path, DATA["AAA"]), sidecar) == []


def test_verify_detects_wrong_data_and_unreachable_files(tmp_path, cfg, manifest, qc, pops):
    out, sidecar = build(tmp_path, cfg, manifest, qc, pops)
    path = out / "test.rel-v1.0.0.AAA.A-B.hfx"
    problems = verify_hfx_file(path, options(tmp_path, b"tampered"), sidecar)
    assert problems and "archived checksum" in problems[0]
    gone = verify_hfx_file(path, options(tmp_path / "x", OSError("down")), sidecar)  # type: ignore[arg-type]
    assert gone  # not accessible


def test_verify_offline_without_cache_reports_not_accessible(tmp_path, cfg, manifest, qc, pops):
    out, _ = build(tmp_path, cfg, manifest, qc, pops)
    problems = verify_hfx_file(
        out / "test.rel-v1.0.0.AAA.A-B.hfx", options(tmp_path, DATA["AAA"], offline=True)
    )
    assert problems and "not accessible" in problems[0]


def test_verify_flags_a_bundled_data_file_and_bad_locations(tmp_path, cfg, manifest, qc, pops):
    out, _ = build(tmp_path, cfg, manifest, qc, pops)
    src = out / "test.rel-v1.0.0.AAA.A-B.hfx"
    bundled = tmp_path / "bundled.hfx"
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(bundled, "w") as zout:
        for n in zin.namelist():
            zout.writestr(n, zin.read(n))
        zout.writestr("AAA.csv", b"x")
    assert any(
        "unexpected files" in p for p in verify_hfx_file(bundled, options(tmp_path, DATA["AAA"]))
    )

    doc, man, _ = read_zip(src)
    doc["metadata"]["frequencyLocation"] = "http://insecure.example/f.gz"
    plain = tmp_path / "plain.hfx"
    with zipfile.ZipFile(plain, "w") as z:
        z.writestr("metadata.json", json.dumps(doc))
        z.writestr("MANIFEST.json", json.dumps(man))
    assert any("https" in p for p in verify_hfx_file(plain, options(tmp_path, DATA["AAA"])))

    junk = tmp_path / "junk.hfx"
    junk.write_bytes(b"not a zip")
    assert verify_hfx_file(junk, options(tmp_path, b""))[0].startswith("cannot read archive")


def test_verify_detects_schema_problems(tmp_path, cfg, manifest, qc, pops):
    out, _ = build(tmp_path, cfg, manifest, qc, pops)
    doc, man, _ = read_zip(out / "test.rel-v1.0.0.AAA.A-B.hfx")
    doc["metadata"]["surprise"] = 1
    bad = tmp_path / "bad.hfx"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("metadata.json", json.dumps(doc))
        z.writestr("MANIFEST.json", json.dumps(man))
    assert any(
        p.startswith("schema:") and "surprise" in p
        for p in verify_hfx_file(bad, options(tmp_path, DATA["AAA"]))
    )


def test_verify_directory_checks_sidecar_and_duplicate_ids(tmp_path, cfg, manifest, qc, pops):
    out, sidecar = build(tmp_path, cfg, manifest, qc, pops)
    opts = FetchOptions(opener=FakeOpener(DATA["AAA"]), cache_dir=tmp_path / "cache", backoff=0.0)

    # serve the right body per URL
    def serve(request, timeout=None):
        code = request.full_url.split("/files/")[1].split(".")[0]
        return FakeOpener(DATA[code])(request, timeout)

    opts = FetchOptions(opener=serve, cache_dir=tmp_path / "cache", backoff=0.0)
    assert all(not p for p in verify_release_dir(out, opts, sidecar).values())

    dup = out / "copy.hfx"
    dup.write_bytes((out / "test.rel-v1.0.0.AAA.A-B.hfx").read_bytes())
    results = verify_release_dir(out, opts, sidecar)
    assert any(
        "duplicate hfxID" in p for p in results["test.rel-v1.0.0.AAA.A-B.hfx"] + results["copy.hfx"]
    )

    broken = copy.deepcopy(sidecar)
    broken["entries"]["urn:hfx:test:rel-v1.0.0:ZZZ:A-B"] = {"hfx_file": "missing.hfx"}
    dup.unlink()
    assert verify_release_dir(out, opts, broken)["missing.hfx"]
    subset = verify_release_dir(out, opts, broken, only_present=True)
    assert "missing.hfx" not in subset and all(not p for p in subset.values())


def test_deep_verification_counts_records(tmp_path, cfg, manifest, qc, pops):
    out, sidecar = build(tmp_path, cfg, manifest, qc, pops)
    path = out / "test.rel-v1.0.0.AAA.A-B.hfx"
    assert verify_hfx_file(path, options(tmp_path, DATA["AAA"]), sidecar, deep=True) == []
    sidecar["entries"]["urn:hfx:test:rel-v1.0.0:AAA:A-B"]["haplotypes"] = 99
    problems = verify_hfx_file(path, options(tmp_path / "again", DATA["AAA"]), sidecar, deep=True)
    assert any("parsed 2 records" in p for p in problems)


# ---- loading from an archive ---------------------------------------------------------


def test_rows_stream_from_a_remote_hfx(tmp_path, cfg, manifest, qc, pops):
    out, _ = build(tmp_path, cfg, manifest, qc, pops)
    rows = iter_hfx_archive_rows(
        out / "test.rel-v1.0.0.AAA.A-B.hfx", options(tmp_path, DATA["AAA"])
    )
    assert list(rows) == [("A*01:01~B*08:01", 0.25), ("A*02:01~B*07:02", 0.75)]


def test_rows_from_inline_and_bundled_archives(tmp_path):
    base = {
        "version": "0.1.1",
        "metadata": {
            "outputResolution": [{"locus": "A", "resolution": "g"}],
            "hfeMethod": {"method": "EM", "parameters": []},
            "cohortDescription": {"species": "Homo sapiens", "cohortSize": 2, "population": []},
            "nomenclatureUsed": {"database": "IPD-IMGT/HLA", "version": "3.57.0"},
            "frequencyLocation": "inline",
        },
        "frequencyData": [
            {"haplotype": "A*01:01", "frequency": 0.4},
            {"haplotype": "A*02:01", "frequency": 0.6},
        ],
    }
    (tmp_path / "m.json").write_text(json.dumps(base))
    pack_hfx(tmp_path / "m.json", tmp_path / "inline.hfx")
    assert [r[1] for r in iter_hfx_archive_rows(tmp_path / "inline.hfx")] == [0.4, 0.6]

    base.pop("frequencyData")
    base["metadata"]["frequencyLocation"] = "file://f.csv"
    (tmp_path / "f.csv").write_text("haplotype,frequency\nA*01:01,0.5\nA*02:01,0.5\n")
    (tmp_path / "m2.json").write_text(json.dumps(base))
    pack_hfx(tmp_path / "m2.json", tmp_path / "bundled.hfx")
    assert [r[1] for r in iter_hfx_archive_rows(tmp_path / "bundled.hfx")] == [0.5, 0.5]


def test_reproducible_pack_gives_identical_bytes(tmp_path, cfg, manifest, qc, pops):
    a, _ = build(tmp_path, cfg, manifest, qc, pops, "r1")
    meta = read_zip(a / "test.rel-v1.0.0.AAA.A-B.hfx")[0]
    (tmp_path / "m.json").write_text(json.dumps(meta))
    pack_hfx(tmp_path / "m.json", tmp_path / "x1.hfx", write_manifest=True, reproducible=True)
    pack_hfx(tmp_path / "m.json", tmp_path / "x2.hfx", write_manifest=True, reproducible=True)
    assert (tmp_path / "x1.hfx").read_bytes() == (tmp_path / "x2.hfx").read_bytes()
    with zipfile.ZipFile(tmp_path / "x1.hfx") as z:
        assert {i.date_time for i in z.infolist()} == {(1980, 1, 1, 0, 0, 0)}


# ---- command line ----------------------------------------------------------------------


def test_cli_build_then_verify_offline_from_cache(tmp_path, cfg, manifest, qc, pops):
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    (cfgdir / "build.json").write_text(json.dumps(cfg))
    with (cfgdir / "populations.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(pops["AAA"]), lineterminator="\n")
        w.writeheader()
        w.writerows(pops.values())
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "qc.json").write_text(json.dumps(qc))
    out = tmp_path / "out"

    def run(*a: str) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, "-m", "hfx_tools.cli", *a]
        return subprocess.run(cmd, capture_output=True, text=True)

    built = run(
        "build-release",
        str(cfgdir / "build.json"),
        "--manifest",
        str(tmp_path / "manifest.json"),
        "--qc",
        str(tmp_path / "qc.json"),
        "-o",
        str(out),
    )
    assert built.returncode == 0, built.stderr
    assert (out / "sidecar.json").exists() and "Wrote 2 HFX files" in built.stdout

    cache = tmp_path / "cache"
    for code in DATA:  # fill the cache the way a first online run would
        fetch_remote(
            f"{BASE}/{code}.freqs.gz/content",
            FetchOptions(opener=FakeOpener(DATA[code]), cache_dir=cache),
        )
    ok = run(
        "verify-release",
        str(out),
        "--sidecar",
        str(out / "sidecar.json"),
        "--cache-dir",
        str(cache),
        "--offline",
        "--deep",
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "2 of 2 verified" in ok.stdout

    (out / "test.rel-v1.0.0.AAA.A-B.hfx").rename(tmp_path / "keep.hfx")
    partial = ["--sidecar", str(out / "sidecar.json"), "--cache-dir", str(cache), "--offline"]
    default = run("verify-release", str(out), *partial)
    assert default.returncode == 1 and "listed in the sidecar but not found" in default.stdout
    subset = run("verify-release", str(out), *partial, "--deep", "--only-present")
    assert subset.returncode == 0, subset.stdout + subset.stderr
    assert "1 of 1 verified" in subset.stdout
    (tmp_path / "keep.hfx").rename(out / "test.rel-v1.0.0.AAA.A-B.hfx")

    empty = run("verify-release", str(out), "--cache-dir", str(tmp_path / "nocache"), "--offline")
    assert empty.returncode == 1 and "FAIL" in empty.stdout


def test_remote_names_come_from_the_file_not_the_content_suffix(tmp_path):
    from hfx_tools.remote import cached_path, remote_basename

    zenodo = "https://zenodo.org/api/records/1/files/AAFA.freqs.gz/content"
    assert remote_basename(zenodo) == "AAFA.freqs.gz"
    assert remote_basename("https://example.org/a/b.csv?download=1") == "b.csv"
    assert remote_basename("https://example.org/files/my%20file.csv.gz") == "my file.csv.gz"
    assert remote_basename("https://example.org/") == "remote"
    assert remote_basename("https://example.org/content") == "content"
    assert cached_path(zenodo, FetchOptions(cache_dir=tmp_path)).name == "AAFA.freqs.gz"
