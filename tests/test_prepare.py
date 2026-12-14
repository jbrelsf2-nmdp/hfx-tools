"""Release preparation: dropping columns safely, QC of the result, and generated documentation."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
from pathlib import Path

import pytest

from hfx_tools.prepare import PrepareError, detect_line_terminator, drop_columns, prepare_release

HEADER = "Haplo,Count,Freq"


def rows(n: int = 4) -> list[tuple[str, str, str]]:
    out = []
    for i in range(n):
        out.append(
            (f"A*01:{i + 1:02d}~B*08:01~DRB3*01:01~DRB1*03:01", f"{10 + i}.123456789", repr(1 / n))
        )
    return out


def write_source(path: Path, eol: str = "\r\n", extra_header: str = HEADER) -> Path:
    text = extra_header + eol + "".join(f"{h},{c},{f}{eol}" for h, c, f in rows())
    path.write_bytes(gzip.compress(text.encode(), mtime=0))
    return path


def read_rows(path: Path) -> list[list[str]]:
    with gzip.open(path, "rt", newline="") as f:
        return list(csv.reader(f))


def test_drop_columns_keeps_text_order_and_line_endings(tmp_path: Path):
    src = (
        write_source(tmp_path / "src" / "POP.freqs.gz")
        if (tmp_path / "src").mkdir() is None
        else None
    )
    dst = tmp_path / "out" / "POP.freqs.gz"
    rec = drop_columns(src, dst, ["Count"])

    out = read_rows(dst)
    assert out[0] == ["Haplo", "Freq"]
    assert out[1:] == [[h, f] for h, _, f in rows()]  # same strings, same order, no rounding
    assert gzip.decompress(dst.read_bytes()).startswith(b"Haplo,Freq\r\n")  # CRLF kept
    assert rec["records"] == 4 and rec["verified"] and rec["line_terminator"] == "CRLF"
    assert rec["source_sha256"] == hashlib.sha256(src.read_bytes()).hexdigest()
    assert rec["sha256"] == hashlib.sha256(dst.read_bytes()).hexdigest()


def test_lf_files_stay_lf(tmp_path: Path):
    src = write_source(tmp_path / "POP.freqs.gz", eol="\n")
    assert detect_line_terminator(src) == "\n"
    drop_columns(src, tmp_path / "o" / "POP.freqs.gz", ["Count"])
    assert b"\r" not in gzip.decompress((tmp_path / "o" / "POP.freqs.gz").read_bytes())


def test_output_is_deterministic_and_source_untouched(tmp_path: Path):
    src = write_source(tmp_path / "POP.freqs.gz")
    before = (src.read_bytes(), src.stat().st_mtime_ns)
    drop_columns(src, tmp_path / "a" / "POP.freqs.gz", ["Count"])
    drop_columns(src, tmp_path / "b" / "POP.freqs.gz", ["Count"])
    assert (tmp_path / "a" / "POP.freqs.gz").read_bytes() == (
        tmp_path / "b" / "POP.freqs.gz"
    ).read_bytes()
    assert (src.read_bytes(), src.stat().st_mtime_ns) == before


def test_refuses_missing_column_and_overwriting_source(tmp_path: Path):
    src = write_source(tmp_path / "POP.freqs.gz")
    with pytest.raises(PrepareError, match="not found"):
        drop_columns(src, tmp_path / "o" / "POP.freqs.gz", ["Nope"])
    assert not (tmp_path / "o" / "POP.freqs.gz").exists()
    with pytest.raises(PrepareError, match="overwrite"):
        drop_columns(src, src, ["Count"])
    with pytest.raises(PrepareError, match="no columns"):
        drop_columns(src, tmp_path / "o2" / "x.gz", ["Haplo", "Count", "Freq"])


def test_failed_verification_leaves_no_output(tmp_path: Path, monkeypatch):
    src = write_source(tmp_path / "POP.freqs.gz")
    monkeypatch.setattr(
        "hfx_tools.prepare._verify_derived",
        lambda *a, **k: (_ for _ in ()).throw(PrepareError("boom")),
    )
    dst = tmp_path / "o" / "POP.freqs.gz"
    with pytest.raises(PrepareError):
        drop_columns(src, dst, ["Count"])
    assert not dst.exists() and not list(dst.parent.glob("*.part"))


def test_verification_catches_a_changed_value(tmp_path: Path):
    from hfx_tools.prepare import _verify_derived

    src = write_source(tmp_path / "POP.freqs.gz")
    bad = tmp_path / "bad.gz"
    text = "Haplo,Freq\r\n" + "".join(
        f"{h},{f if i else '0.5'}\r\n" for i, (h, _, f) in enumerate(rows())
    )
    bad.write_bytes(gzip.compress(text.encode()))
    with pytest.raises(PrepareError, match="differs"):
        _verify_derived(src, bad, [0, 2], 4)
    short = tmp_path / "short.gz"
    short.write_bytes(
        gzip.compress(("Haplo,Freq\r\n" + f"{rows()[0][0]},{rows()[0][2]}\r\n").encode())
    )
    with pytest.raises(PrepareError, match="count"):
        _verify_derived(src, short, [0, 2], 4)


SPEC = {
    "release_id": "synthetic",
    "source_glob": "*.freqs.gz",
    "drop_columns": ["Count"],
    "populations_csv": "populations.csv",
    "qc": {
        "columns": {"haplotype": "Haplo", "frequency": "Freq"},
        "loci": ["A", "B", ["DRB3", "DRB4", "DRB5"], "DRB1"],
        "expected_fields": 2,
    },
    "document": {
        "title": "Synthetic release",
        "summary": "Synthetic data.",
        "sections": [{"heading": "Method", "text": "Made up."}],
        "columns": {"Haplo": "Haplotype.", "Freq": "Frequency."},
        "haplotype_format": "Alleles joined by `~`.",
        "allele_notes": ["Two-field names."],
        "facts": {"License": "CC BY 4.0"},
    },
}


def make_release(tmp_path: Path):
    src = tmp_path / "src"
    src.mkdir()
    for code in ("P1", "P2"):
        write_source(src / f"{code}.freqs.gz")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    with (cfg / "populations.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "population_code",
                "population_name",
                "broad_population_code",
                "population_level",
                "cohort_size",
                "country",
                "source_table",
            ]
        )
        w.writerow(["P1", "One", "G1", "detailed", "100", "US", "1"])
        w.writerow(["P2", "Two", "G1", "detailed", "200", "US", "1"])
    return src, cfg


def test_prepare_release_end_to_end(tmp_path: Path):
    src, cfg = make_release(tmp_path)
    before = {p.name: p.read_bytes() for p in src.iterdir()}
    out = prepare_release(SPEC, src, tmp_path / "out", tmp_path / "work", cfg)

    assert out["result"]["summary"]["errors"] == 0
    names = {p.name for p in (tmp_path / "out").iterdir()}
    assert names == {
        "P1.freqs.gz", "P2.freqs.gz", "README.md", "data-dictionary.md", "inventory.csv",
        "inventory.json", "qc-summary.csv", "provenance.csv", "SHA256SUMS",
    }  # fmt: skip
    assert {p.name: p.read_bytes() for p in src.iterdir()} == before  # sources untouched
    # QC reports that are not part of the record stay in the work directory.
    assert {"qc.json", "qc-report.md"} <= {p.name for p in (tmp_path / "work").iterdir()}
    assert "qc.json" not in names

    # Released data have no Count column and the checksums agree everywhere.
    for code in ("P1", "P2"):
        assert read_rows(tmp_path / "out" / f"{code}.freqs.gz")[0] == ["Haplo", "Freq"]
    sums = (tmp_path / "out" / "SHA256SUMS").read_text().splitlines()
    assert sums[0].split("  ")[1] == "P1.freqs.gz"
    assert (
        sums[0].split("  ")[0]
        == hashlib.sha256((tmp_path / "out" / "P1.freqs.gz").read_bytes()).hexdigest()
    )
    prov = list(csv.DictReader((tmp_path / "out" / "provenance.csv").open()))
    assert prov[0]["dropped"] == "Count" and prov[0]["verified"] == "True"
    assert prov[0]["source_sha256"] == hashlib.sha256(before["P1.freqs.gz"]).hexdigest()


def test_documents_are_generated_without_local_paths(tmp_path: Path):
    src, cfg = make_release(tmp_path)
    prepare_release(SPEC, src, tmp_path / "out", tmp_path / "work", cfg)
    readme = (tmp_path / "out" / "README.md").read_text()
    dictionary = (tmp_path / "out" / "data-dictionary.md").read_text()

    assert readme.startswith("# Synthetic release")
    assert "## Method" in readme and "Made up." in readme
    assert "| P1 | One | G1 | detailed | 100 | P1.freqs.gz | 4 |" in readme
    assert "removed for this release" in readme and "Count" in readme
    assert "Nothing was trimmed" in readme and "sha256sum -c SHA256SUMS" in readme
    assert "| `Haplo` | Haplotype. |" in dictionary and "| 3 | DRB3 or DRB4 or DRB5 |" in dictionary
    assert "| P2 | Two | G1 | detailed | 200 | US |" in dictionary
    assert "`Count`" not in dictionary  # the dictionary describes the released files only
    for path in (tmp_path / "out").iterdir():
        if path.suffix in {".md", ".csv", ".json"} or path.name == "SHA256SUMS":
            assert str(tmp_path) not in path.read_text() and "/Users/" not in path.read_text()


def test_prepare_release_rejects_unsafe_layouts(tmp_path: Path):
    src, cfg = make_release(tmp_path)
    with pytest.raises(PrepareError, match="differ"):
        prepare_release(SPEC, src, src, tmp_path / "work", cfg)
    with pytest.raises(PrepareError, match="No source files"):
        prepare_release(
            {**SPEC, "source_glob": "*.nothing"}, src, tmp_path / "o", tmp_path / "w", cfg
        )


def test_prepare_release_cli(tmp_path: Path):
    import subprocess
    import sys

    src, cfg = make_release(tmp_path)
    (cfg / "prep.json").write_text(json.dumps(SPEC))
    proc = subprocess.run(
        [sys.executable, "-m", "hfx_tools.cli", "prepare-release", str(cfg / "prep.json"), str(src),
         "-o", str(tmp_path / "out"), "--work-dir", str(tmp_path / "work")],
        capture_output=True, text=True,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert "0 errors" in proc.stdout and (tmp_path / "out" / "README.md").exists()


def test_docs_only_refresh_uses_new_text_and_checks_the_data(tmp_path: Path):
    from hfx_tools.prepare import refresh_documents

    src, cfg = make_release(tmp_path)
    prepare_release(SPEC, src, tmp_path / "out", tmp_path / "work", cfg)
    data_before = {p.name: p.read_bytes() for p in (tmp_path / "out").glob("*.gz")}

    changed = json.loads(json.dumps(SPEC))
    changed["document"]["summary"] = "A new summary."
    refresh_documents(changed, tmp_path / "out", tmp_path / "work", cfg)
    assert "A new summary." in (tmp_path / "out" / "README.md").read_text()
    assert {p.name: p.read_bytes() for p in (tmp_path / "out").glob("*.gz")} == data_before

    (tmp_path / "out" / "P1.freqs.gz").write_bytes(b"tampered")
    with pytest.raises(PrepareError, match="changed since"):
        refresh_documents(changed, tmp_path / "out", tmp_path / "work", cfg)
    with pytest.raises(PrepareError, match="No earlier run"):
        refresh_documents(changed, tmp_path / "out", tmp_path / "empty", cfg)
