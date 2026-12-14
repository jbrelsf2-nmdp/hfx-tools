"""Inventory and QC of original frequency files, using small synthetic data."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hfx_tools.release_qc import (
    Neumaier,
    ReleaseConfig,
    population_for,
    qc_file,
    run_release,
    write_outputs,
)

LOCI = ["A", "B", ["DRB3", "DRB4", "DRB5"], "DRB1"]
CONFIG = ReleaseConfig.from_dict(
    {
        "release_id": "test-release",
        "glob": "*.freqs.gz",
        "columns": {"haplotype": "Haplo", "frequency": "Freq", "count": "Count"},
        "loci": LOCI,
        "expected_fields": 2,
    }
)
HEADER = "Haplo,Count,Freq\n"


def write_gz(path: Path, text: str) -> Path:
    path.write_bytes(gzip.compress(text.encode("utf-8"), mtime=0))
    return path


def hap(a: str, b: str, drbx: str = "DRB3*01:01", drb1: str = "DRB1*03:01") -> str:
    return f"A*{a}~B*{b}~{drbx}~{drb1}"


@pytest.fixture
def good_file(tmp_path: Path) -> Path:
    rows = [
        (hap("01:01", "08:01"), 50.0, 0.5),
        (hap("02:01", "07:02", "DRB5*01:01"), 25.0, 0.25),
        (hap("03:01", "07:02", "DRB4*01:01"), 25.0, 0.25),
    ]
    text = HEADER + "".join(f"{h},{c},{f}\n" for h, c, f in rows)
    return write_gz(tmp_path / "POP1.freqs.gz", text)


def test_basic_statistics(good_file: Path):
    result = qc_file(good_file, CONFIG, top_k=(1, 2, 10))
    pop = result["populations"]["POP1"]

    assert result["issues"] == []
    assert pop["records"] == 3
    assert pop["distinct_haplotypes"] == 3
    assert pop["duplicate_records"] == 0
    assert pop["frequency_sum"] == 1.0
    assert pop["max_frequency"] == 0.5
    assert pop["min_positive_frequency"] == 0.25
    assert pop["top_k_cumulative_frequency"] == {"1": 0.5, "2": 0.75, "10": 1.0}
    expected_entropy = -(0.5 * math.log(0.5) + 2 * 0.25 * math.log(0.25))
    assert pop["shannon_entropy_nats"] == pytest.approx(expected_entropy)
    assert pop["effective_number_of_haplotypes"] == pytest.approx(math.exp(expected_entropy))
    assert pop["count_column_sum"] == 100.0
    assert set(pop["observed_locus_combinations"]) == {
        "A~B~DRB3~DRB1",
        "A~B~DRB5~DRB1",
        "A~B~DRB4~DRB1",
    }
    assert pop["allele_fields_per_position"][0] == {"2": 3}


def test_file_checksums_cover_compressed_bytes(good_file: Path):
    info = qc_file(good_file, CONFIG)["file"]
    raw = good_file.read_bytes()
    assert info["bytes"] == len(raw)
    assert info["sha256"] == hashlib.sha256(raw).hexdigest()
    assert info["md5"] == hashlib.md5(raw).hexdigest()
    assert info["header"] == ["Haplo", "Count", "Freq"]


def test_plain_csv_is_supported(tmp_path: Path):
    path = tmp_path / "PLAIN.freqs.gz"  # name says gz but content is plain text
    path.write_text(HEADER + f"{hap('01:01', '08:01')},1,1.0\n", encoding="utf-8")
    result = qc_file(path, CONFIG)
    assert result["issues"] == []
    assert result["populations"]["PLAIN"]["records"] == 1
    assert result["file"]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_problem_values_are_flagged_not_corrected(tmp_path: Path):
    rows = [
        f"{hap('01:01', '08:01')},1,0.5",
        f"{hap('02:01', '07:02')},1,",  # missing
        f"{hap('03:01', '07:02')},1,abc",  # unparseable
        f"{hap('04:01', '07:02')},1,nan",  # nonfinite
        f"{hap('05:01', '07:02')},1,inf",  # nonfinite
        f"{hap('06:01', '07:02')},1,-0.1",  # negative
        f"{hap('07:01', '07:02')},1,0",  # zero
    ]
    path = write_gz(tmp_path / "BAD.freqs.gz", HEADER + "\n".join(rows) + "\n")

    result = qc_file(path, CONFIG)
    pop = result["populations"]["BAD"]
    codes = {(i["level"], i["code"]) for i in result["issues"]}

    assert pop["missing_frequency"] == 1
    assert pop["unparseable_frequency"] == 1
    assert pop["nonfinite_frequency"] == 2
    assert pop["negative_frequency"] == 1
    assert pop["zero_frequency"] == 1
    assert pop["records"] == 7  # nothing dropped
    assert pop["frequency_sum"] == pytest.approx(0.4)  # negative value kept in the sum
    assert ("error", "missing_frequency") in codes
    assert ("error", "negative_frequency") in codes
    assert ("error", "nonfinite_frequency") in codes
    assert ("error", "unparseable_frequency") in codes
    assert ("warning", "zero_frequency") in codes
    assert ("error", "frequency_sum") in codes


def test_duplicates_are_counted_per_population(tmp_path: Path):
    h1, h2 = hap("01:01", "08:01"), hap("02:01", "07:02")
    text = HEADER + f"{h1},1,0.4\n{h1},1,0.1\n{h2},1,0.5\n"
    result = qc_file(write_gz(tmp_path / "DUP.freqs.gz", text), CONFIG)
    pop = result["populations"]["DUP"]
    assert (pop["records"], pop["distinct_haplotypes"], pop["duplicate_records"]) == (3, 2, 1)
    assert ("error", "duplicate_haplotype") in {(i["level"], i["code"]) for i in result["issues"]}


def test_locus_consistency(tmp_path: Path):
    rows = [
        f"{hap('01:01', '08:01')},1,0.2",
        "A*01:01~B*08:01~DRB3*01:01,1,0.2",  # wrong number of positions
        "A*01:01~C*08:01~DRB3*01:01~DRB1*03:01,1,0.2",  # C at the B position
        "A*01:01~B*08:01~DRB1*01:01~DRB1*03:01,1,0.2",  # DRB1 not allowed at the DRBx position
        "A*01:01~B*08:01~DRB3*01:01~DRB1*03:01:01,1,0.2",  # three-field allele
    ]
    result = qc_file(write_gz(tmp_path / "LOC.freqs.gz", HEADER + "\n".join(rows) + "\n"), CONFIG)
    pop = result["populations"]["LOC"]
    codes = {(i["level"], i["code"]) for i in result["issues"]}
    assert pop["malformed_haplotypes"] == 3
    assert ("error", "malformed_haplotype") in codes
    assert ("warning", "allele_resolution") in codes


def test_missing_columns_reported(tmp_path: Path):
    result = qc_file(write_gz(tmp_path / "X.freqs.gz", "a,b\n1,2\n"), CONFIG)
    assert [i["code"] for i in result["issues"]] == ["missing_column"]
    assert result["populations"] == {}


def test_corrupt_gzip_is_reported_not_raised(tmp_path: Path):
    good = gzip.compress((HEADER + f"{hap('01:01', '08:01')},1,1.0\n" * 2000).encode())
    path = tmp_path / "CORRUPT.freqs.gz"
    path.write_bytes(good[: len(good) // 2])
    result = qc_file(path, CONFIG)
    assert result["file"]["read_error"]
    assert result["file"]["sha256"] is None
    assert any(i["code"] == "unreadable" and i["level"] == "error" for i in result["issues"])


def test_empty_data_file(tmp_path: Path):
    result = qc_file(write_gz(tmp_path / "E.freqs.gz", HEADER), CONFIG)
    assert result["populations"] == {}


def test_long_format_with_population_column(tmp_path: Path):
    config = ReleaseConfig.from_dict(
        {
            "glob": "*.csv.gz",
            "columns": {"haplotype": "h", "frequency": "f", "population": "pop"},
            "loci": LOCI,
        }
    )
    h1, h2 = hap("01:01", "08:01"), hap("02:01", "07:02")
    text = f"pop,h,f\nP1,{h1},0.5\nP1,{h2},0.5\nP2,{h1},1.0\nP2,{h1},0.0\n"
    result = qc_file(write_gz(tmp_path / "ALL.csv.gz", text), config)
    assert set(result["populations"]) == {"P1", "P2"}
    assert result["populations"]["P1"]["duplicate_records"] == 0
    assert result["populations"]["P2"]["duplicate_records"] == 1  # same haplotype twice in P2
    assert result["populations"]["P1"]["frequency_sum"] == 1.0


def test_population_from_filename():
    config = ReleaseConfig.from_dict(
        {"population_from_filename": r"freqs\.(?P<population>\w+)\.csv"}
    )
    assert population_for(Path("freqs.AAFA.csv.gz"), config) == "AAFA"
    assert population_for(Path("CAU.freqs.gz"), ReleaseConfig()) == "CAU"


def test_neumaier_beats_naive_summation():
    values = [1.0] + [1e-16] * 1_000_000
    acc = Neumaier()
    naive = 0.0  # a plain loop; the built-in sum() is already compensated on Python 3.12+
    for v in values:
        acc.add(v)
        naive += v
    exact = math.fsum(values)
    assert acc.value == pytest.approx(exact, abs=1e-15)
    assert naive != pytest.approx(exact, abs=1e-15)


def test_tiny_frequencies_noted_but_kept(tmp_path: Path):
    text = HEADER + f"{hap('01:01', '08:01')},1,1.0\n{hap('02:01', '07:02')},0,1.4e-45\n"
    result = qc_file(write_gz(tmp_path / "T.freqs.gz", text), CONFIG)
    pop = result["populations"]["T"]
    assert pop["below_float32_normal"] == 1
    assert pop["min_positive_frequency"] == 1.4e-45
    assert ("info", "tiny_frequencies") in {(i["level"], i["code"]) for i in result["issues"]}


def test_many_records_bounded_memory_path(tmp_path: Path):
    # Enough records to spread across every duplicate-check bucket.
    rows = [f"A*01:{i:05d}~B*08:01~DRB3*01:01~DRB1*03:01,1,{1 / 5000}\n" for i in range(5000)]
    rows.append(rows[0])  # one duplicate
    result = qc_file(write_gz(tmp_path / "BIG.freqs.gz", HEADER + "".join(rows)), CONFIG)
    pop = result["populations"]["BIG"]
    assert (pop["records"], pop["distinct_haplotypes"], pop["duplicate_records"]) == (5001, 5000, 1)


def test_temp_files_use_configured_dir_and_are_removed(good_file: Path, tmp_path: Path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    qc_file(good_file, CONFIG, tmp_dir=scratch)
    assert list(scratch.iterdir()) == []


def test_source_files_are_not_modified(good_file: Path, tmp_path: Path):
    before = (good_file.read_bytes(), good_file.stat().st_mtime_ns, oct(good_file.stat().st_mode))
    result = run_release(good_file.parent, CONFIG)
    write_outputs(result, tmp_path / "out")
    after = (good_file.read_bytes(), good_file.stat().st_mtime_ns, oct(good_file.stat().st_mode))
    assert before == after


def test_outputs_are_complete_and_deterministic(good_file: Path, tmp_path: Path):
    outputs = {}
    for name in ("a", "b"):
        result = run_release(good_file.parent, CONFIG, top_k=(1, 10))
        written = write_outputs(result, tmp_path / name)
        outputs[name] = {p.name: p.read_bytes() for p in written}

    assert outputs["a"] == outputs["b"]
    assert set(outputs["a"]) == {
        "inventory.json",
        "inventory.csv",
        "qc.json",
        "qc-summary.csv",
        "qc-report.md",
        "SHA256SUMS",
    }
    sha = hashlib.sha256(good_file.read_bytes()).hexdigest()
    assert outputs["a"]["SHA256SUMS"].decode() == f"{sha}  {good_file.name}\n"
    summary = list(csv.DictReader((tmp_path / "a" / "qc-summary.csv").open()))
    assert summary[0]["population"] == "POP1"
    assert summary[0]["top1_cumulative"] == "0.5"
    assert "Errors: 0" in outputs["a"]["qc-report.md"].decode()
    json.loads(outputs["a"]["inventory.json"])
    assert "/Users/" not in outputs["a"]["qc.json"].decode()  # no local absolute paths


def test_cli_exit_codes_and_no_network(good_file: Path, tmp_path: Path):
    cfg = tmp_path / "release.json"
    cfg.write_text(
        json.dumps(
            {
                "glob": "*.freqs.gz",
                "columns": {"haplotype": "Haplo", "frequency": "Freq"},
                "loci": LOCI,
            }
        )
    )
    env = {**os.environ, "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9"}
    cmd = [
        sys.executable,
        "-m",
        "hfx_tools.cli",
        "release-qc",
        str(good_file.parent),
        "-c",
        str(cfg),
    ]
    ok = subprocess.run([*cmd, "-o", str(tmp_path / "ok")], capture_output=True, text=True, env=env)
    assert ok.returncode == 0, ok.stderr
    assert "0 errors" in ok.stdout

    write_gz(good_file.parent / "BAD.freqs.gz", HEADER + f"{hap('01:01', '08:01')},1,-1\n")
    bad = subprocess.run(
        [*cmd, "-o", str(tmp_path / "bad")], capture_output=True, text=True, env=env
    )
    assert bad.returncode == 1
    never = subprocess.run(
        [*cmd, "-o", str(tmp_path / "nev"), "--fail-on", "never"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert never.returncode == 0


def test_declared_null_alleles_are_counted_and_not_flagged(tmp_path: Path):
    config = ReleaseConfig.from_dict(
        {
            "columns": {"haplotype": "Haplo", "frequency": "Freq"},
            "loci": ["A", ["DRB3", "DRB4", "DRB5", "DRBX"], "DRB1"],
            "expected_fields": 2,
            "null_alleles": ["DRBX*NNNN"],
        }
    )
    text = "Haplo,Freq\nA*01:01~DRBX*NNNN~DRB1*08:01,0.5\nA*02:01~DRB3*01:01~DRB1*03:01,0.5\n"
    result = qc_file(write_gz(tmp_path / "N.freqs.gz", text), config)
    pop = result["populations"]["N"]
    assert result["issues"] == []
    assert pop["null_allele_records"] == {"DRBX*NNNN": 1}
    assert pop["allele_fields_per_position"][1] == {"2": 1}  # the placeholder is not counted


def test_undeclared_placeholder_is_still_flagged(tmp_path: Path):
    text = "Haplo,Freq\nA*01:01~DRBX*NNNN~DRB1*08:01,1.0\n"
    config = ReleaseConfig.from_dict(
        {
            "columns": {"haplotype": "Haplo", "frequency": "Freq"},
            "loci": ["A", ["DRB3", "DRB4", "DRB5"], "DRB1"],
        }
    )
    result = qc_file(write_gz(tmp_path / "U.freqs.gz", text), config)
    assert ("error", "malformed_haplotype") in {(i["level"], i["code"]) for i in result["issues"]}
