"""The documented example config (examples/prepare/) works on a tiny synthetic release."""

from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path

from hfx_tools.prepare import prepare_release

EXAMPLE_DIR = Path(__file__).resolve().parent.parent / "examples" / "prepare"


def _write_source(path: Path, n: int) -> None:
    lines = ["Haplo,Count,Freq"]
    for i in range(n):
        hap = f"A*01:{i + 1:02d}~C*07:01~B*08:01~DRB3*01:01~DRB1*03:01~DQB1*02:01"
        lines.append(f"{hap},{10 + i},{1 / n!r}")
    path.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0))


def test_example_config_prepares_a_synthetic_release(tmp_path: Path):
    spec = json.loads((EXAMPLE_DIR / "prepare.example.json").read_text(encoding="utf-8"))
    src = tmp_path / "src"
    src.mkdir()
    _write_source(src / "TSTA.freqs.gz", 4)
    _write_source(src / "TSTB.freqs.gz", 2)

    out = prepare_release(spec, src, tmp_path / "out", tmp_path / "work", EXAMPLE_DIR)

    assert out["result"]["summary"]["errors"] == 0
    assert out["result"]["summary"]["warnings"] == 0  # two-field alleles match expected_fields: 2
    released = tmp_path / "out"
    with gzip.open(released / "TSTA.freqs.gz", "rt", newline="") as f:
        assert next(csv.reader(f)) == ["Haplo", "Freq"]  # Count was dropped
    readme = (released / "README.md").read_text(encoding="utf-8")
    assert readme.startswith("# Example HLA haplotype frequencies (synthetic)")
    assert "| TSTA | Example population A (synthetic) | TST | detailed | 1,000 |" in readme
    dictionary = (released / "data-dictionary.md").read_text(encoding="utf-8")
    assert "| 4 | DRB3 or DRB4 or DRB5 or DRBX |" in dictionary
    assert (released / "SHA256SUMS").exists()
