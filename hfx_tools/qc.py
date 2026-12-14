from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .io import load_frequency_rows, read_hfx_json
from .remote import FetchOptions
from .util import flatten_index_row


def _shannon_entropy(freqs: list[float]) -> float:
    # natural log entropy
    h = 0.0
    for p in freqs:
        if p > 0:
            h -= p * math.log(p)
    return h


def _topk_cumsum(freqs_sorted_desc: list[float], k: int) -> float:
    return float(sum(freqs_sorted_desc[:k])) if k > 0 else 0.0


def compute_qc(rows: list[tuple[str, float]], topk: list[int]) -> dict[str, Any]:
    warnings: list[str] = []

    haplotypes = [h for h, _ in rows]
    freqs = [f for _, f in rows]

    n = len(freqs)
    n_nan = sum(1 for f in freqs if isinstance(f, float) and math.isnan(f))
    n_nonpos = sum(1 for f in freqs if (not (isinstance(f, float) and math.isnan(f))) and f <= 0)

    # duplicates
    seen = set()
    dup = 0
    for h in haplotypes:
        if h in seen:
            dup += 1
        else:
            seen.add(h)

    # filter usable freqs for math
    usable = [f for f in freqs if isinstance(f, (int, float)) and not math.isnan(f) and f > 0]
    if len(usable) != n:
        warnings.append(f"{n - len(usable)} rows have NaN or non-positive frequency")

    s = float(sum(usable))
    if abs(s - 1.0) > 1e-6:
        warnings.append(f"Sum of positive frequencies is {s:.10f} (deviation {abs(s - 1.0):.3g})")

    freqs_sorted = sorted(usable, reverse=True)
    h = _shannon_entropy(usable)
    eff = float(math.exp(h)) if h >= 0 else None

    qc: dict[str, Any] = {
        "nHaplotypes": n,
        "nUsable": len(usable),
        "nNaN": n_nan,
        "nNonPositive": n_nonpos,
        "nDuplicateHaplotypes": dup,
        "sumFrequency": s,
        "sumAbsDeviationFrom1": abs(s - 1.0),
        "minFrequency": float(min(usable)) if usable else None,
        "maxFrequency": float(max(usable)) if usable else None,
        "entropyShannon": float(h),
        "effectiveNumber": eff,
        "warnings": warnings,
    }

    for k in topk:
        qc[f"top{k}Cumulative"] = _topk_cumsum(freqs_sorted, k)

    return qc


def qc_report_path(metadata_json: Path) -> Path:
    """Sidecar path for QC output: ``<metadata stem>.qc.json`` next to the metadata file."""
    return metadata_json.with_name(f"{metadata_json.stem}.qc.json")


def qc_hfx(
    metadata_json: Path,
    write_metadata: bool,
    index_row: bool,
    topk: list[int],
    fetch_options: FetchOptions | None = None,
) -> None:
    """Compute QC statistics and print them as JSON.

    With ``write_metadata`` the statistics are also written to a separate report file
    (see :func:`qc_report_path`). They are never written into the HFX document, because
    the HFX schema forbids additional properties.
    """
    hfx = read_hfx_json(metadata_json)
    rows = load_frequency_rows(metadata_json, hfx, fetch_options)
    qc = compute_qc(rows, topk=topk)

    if write_metadata:
        report = qc_report_path(metadata_json)
        report.write_text(json.dumps(qc, indent=2) + "\n", encoding="utf-8")

    if index_row:
        row = flatten_index_row(hfx, qc)
        print(json.dumps(row, indent=2))
    else:
        print(json.dumps(qc, indent=2))
