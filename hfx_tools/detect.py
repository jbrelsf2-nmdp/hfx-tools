"""Heuristic detection of individual-level genetic data (hfx-submit ADR 0011, layers 1 and 2).

HFX files carry population haplotype frequencies. Individual-level data (one row per person,
genotypes, sample identifiers) must not be submitted. No check can prove a file is clean, so the
detector returns findings with reasons and leaves the decision to the caller and to curators.
Heuristics give false positives and false negatives; every threshold is in :class:`DetectorConfig`.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .io import iter_frequency_rows, open_text, parse_frequency_location, read_hfx_json
from .remote import FetchOptions
from .schema import validate_document

REJECT = "reject"  # obvious individual-level data: stop the submission
FLAG = "flag"  # suspicious: a curator should look

# Column names (lower-cased, separators removed) that identify a person or a sample.
_ID_WORDS = (
    "sample", "subject", "donor", "patient", "individual", "participant", "specimen", "person",
    "proband", "pedigree", "family", "mrn", "ssn",
)  # fmt: skip
_GENOTYPE_WORDS = ("genotype", "diplotype", "allele1", "allele2")
_BARE_ID = {"id", "uid", "uuid", "guid", "gt", "age", "sex", "gender", "dob", "birthdate"}


@dataclass(frozen=True)
class DetectorConfig:
    """Thresholds and extra rules. Defaults suit population frequency files."""

    # Layer 2, cardinality: rows / cohortSize at or above this ratio looks like one row per person.
    row_ratio: float = 0.5
    # Cardinality checks need at least this many rows, to avoid flagging tiny examples.
    min_rows: int = 20
    # Share of rows with one identical frequency that counts as "all frequencies equal".
    same_frequency_share: float = 0.9
    # Extra column-name regexes (matched case-insensitively against the raw column name).
    extra_column_patterns: tuple[str, ...] = ()
    # Raw column names never flagged (for example a known benign "Count" style column).
    allowed_columns: tuple[str, ...] = ()


@dataclass(frozen=True)
class Finding:
    """One reason to suspect individual-level data.

    ``layer`` is ``schema``, ``column_names`` or ``cardinality``. ``action`` is ``reject`` or
    ``flag``. ``code`` is stable and machine-readable; ``reason`` is for people.
    """

    layer: str
    code: str
    action: str
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "code": self.code,
            "action": self.action,
            "reason": self.reason,
            "evidence": dict(self.evidence),
        }


@dataclass
class DetectionReport:
    """Result of the detector. ``flagged`` is True when there is at least one finding."""

    findings: list[Finding] = field(default_factory=list)

    @property
    def flagged(self) -> bool:
        return bool(self.findings)

    @property
    def rejected(self) -> bool:
        """True when any finding asks for rejection rather than review."""
        return any(f.action == REJECT for f in self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "flagged": self.flagged,
            "rejected": self.rejected,
            "findings": [f.to_dict() for f in self.findings],
        }


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _column_findings(columns: Iterable[str], cfg: DetectorConfig) -> list[Finding]:
    extra = [re.compile(p, re.IGNORECASE) for p in cfg.extra_column_patterns]
    allowed = {c.lower() for c in cfg.allowed_columns}
    out: list[Finding] = []
    for col in columns:
        if col.lower() in allowed:
            continue
        n = _norm(col)
        if any(w in n for w in _GENOTYPE_WORDS):
            out.append(_col_finding(col, "genotype_column", "looks like a genotype column"))
        elif any(w in n for w in _ID_WORDS) or n in _BARE_ID:
            out.append(_col_finding(col, "identifier_column", "looks like a person or sample ID"))
        elif any(p.search(col) for p in extra):
            out.append(_col_finding(col, "custom_column", "matches a configured column pattern"))
    return out


def _col_finding(col: str, code: str, why: str) -> Finding:
    return Finding(
        "column_names", code, REJECT, f"Column {col!r} {why}.", {"column": col}
    )


def _frequency_findings(
    freqs: Sequence[float], cohort_size: int | None, cfg: DetectorConfig
) -> list[Finding]:
    n = len(freqs)
    if n < cfg.min_rows:
        return []
    out: list[Finding] = []
    if cohort_size and n / cohort_size >= cfg.row_ratio:
        out.append(
            Finding(
                "cardinality",
                "rows_near_cohort_size",
                FLAG,
                f"{n} rows for a cohort of {cohort_size}: about one row per individual.",
                {"rows": n, "cohortSize": cohort_size, "ratio": round(n / cohort_size, 4)},
            )
        )
    # Count each distinct frequency (rounded to absorb float noise) and take the commonest.
    counts: dict[float, int] = {}
    for f in freqs:
        key = round(f, 12)
        counts[key] = counts.get(key, 0) + 1
    value, count = max(counts.items(), key=lambda kv: kv[1])
    if value > 0 and count / n >= cfg.same_frequency_share:
        inv = 1 / value
        whole = abs(inv - round(inv)) < 1e-6 * max(1.0, inv)
        if whole and (cohort_size is None or round(inv) in (cohort_size, 2 * cohort_size)):
            out.append(
                Finding(
                    "cardinality",
                    "frequencies_one_over_2n",
                    FLAG,
                    f"{count} of {n} rows share frequency {value:g} = 1/{round(inv)}: "
                    "every row is a single observed haplotype or genotype.",
                    {"frequency": value, "denominator": round(inv), "rows": n, "matching": count},
                )
            )
    return out


def _haplotype_findings(haplotypes: Iterable[str], limit: int = 3) -> list[Finding]:
    # "+" separates the two haplotypes of a genotype (and "|" / "^" mark unphased or multi-locus
    # genotype strings). A haplotype column must hold one haplotype per row.
    bad = [h for h in haplotypes if "+" in h or "|" in h or "^" in h]
    if not bad:
        return []
    return [
        Finding(
            "column_names",
            "genotype_in_haplotype",
            REJECT,
            f"{len(bad)} haplotype value(s) look like genotypes (contain '+', '|' or '^').",
            {"count": len(bad), "examples": bad[:limit]},
        )
    ]


def detect_individual_level_data_in_rows(
    doc: dict[str, Any] | None,
    rows: Sequence[tuple[str, float]],
    columns: Sequence[str] = (),
    config: DetectorConfig | None = None,
) -> DetectionReport:
    """Run the detector on an in-memory document, its ``(haplotype, frequency)`` rows and the
    raw column names of the frequency data. ``doc`` may be None to skip document checks."""
    cfg = config or DetectorConfig()
    findings: list[Finding] = []
    cohort_size = None
    if doc is not None:
        issues = validate_document(doc)
        if issues:
            findings.append(
                Finding(
                    "schema",
                    "schema_invalid",
                    FLAG,
                    f"The document does not match the HFX schema ({len(issues)} issue(s)); "
                    f"first: {issues[0]}. Unexpected fields may carry per-individual data.",
                    {"issues": [str(i) for i in issues[:10]]},
                )
            )
        size = ((doc.get("metadata") or {}).get("cohortDescription") or {}).get("cohortSize")
        if isinstance(size, int) and not isinstance(size, bool) and size > 0:
            cohort_size = size
    findings += _column_findings(columns, cfg)
    findings += _haplotype_findings(h for h, _ in rows)
    findings += _frequency_findings([f for _, f in rows], cohort_size, cfg)
    return DetectionReport(findings)


def _raw_columns(metadata_json: Path, doc: dict[str, Any]) -> list[str]:
    """Column names of the frequency data, read from the header or the inline rows."""
    loc = (doc.get("metadata") or {}).get("frequencyLocation") or ""
    kind, val = parse_frequency_location(loc) if loc else ("none", None)
    if kind == "inline":
        names: dict[str, None] = {}
        for r in doc.get("frequencyData") or []:
            if isinstance(r, dict):
                names.update(dict.fromkeys(r))
        return list(names)
    if kind == "file" and val:
        base = metadata_json.parent
        path = (base.parent if base.name == "metadata" else base) / val
        if path.suffix.lower() in (".csv", ".gz") and path.exists():
            with open_text(path) as f:
                return list(next(csv.reader(f), []))
    return []


def detect_individual_level_data_file(
    metadata_json: Path,
    config: DetectorConfig | None = None,
    fetch_options: FetchOptions | None = None,
) -> DetectionReport:
    """Run the detector on an HFX metadata file and the frequency data it points to.

    Reads the file once and writes nothing. A frequency file that cannot be read is reported as
    a ``flag`` finding (``data_unreadable``), not an exception, because it cannot be cleared.

    Raises:
        ValueError, OSError: the metadata file cannot be read as JSON.
    """
    metadata_json = Path(metadata_json)
    doc = read_hfx_json(metadata_json)
    columns = _raw_columns(metadata_json, doc)
    try:
        rows = list(iter_frequency_rows(metadata_json, doc, fetch_options))
    except (OSError, ValueError, KeyError, ImportError) as exc:
        report = detect_individual_level_data_in_rows(doc, [], columns, config)
        report.findings.append(
            Finding(
                "schema",
                "data_unreadable",
                FLAG,
                f"The frequency data could not be read, so it could not be checked: {exc}",
                {"error": str(exc)},
            )
        )
        return report
    return detect_individual_level_data_in_rows(doc, rows, columns, config)
