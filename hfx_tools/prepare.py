"""Prepare a release directory for publication.

Steps (all local, no network):

1. Optionally drop columns from the data files, writing new files. The sources are only read.
   Kept fields are copied as the same text, in the same row order, with the source's line
   endings, so nothing is rounded, reformatted or reordered. Each new file is re-read and
   compared with its source before it is accepted.
2. Run the release QC (:mod:`hfx_tools.release_qc`) on the files that will be published.
3. Write the documentation that travels with the data: ``README.md``, ``data-dictionary.md``,
   ``inventory.csv``/``inventory.json``, ``qc-summary.csv``, ``provenance.csv`` and ``SHA256SUMS``.

The free text (summary, method, notes) comes from the release configuration. This module adds
the tables that can be computed: files, populations, QC results, provenance.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .release_qc import (
    ReleaseConfig,
    discover_files,
    run_release,
    write_outputs,
)
from .remote import file_digests

GZIP_LEVEL = 6


class PrepareError(Exception):
    """The release cannot be prepared safely."""


# ---------------------------------------------------------------------------
# Dropping columns
# ---------------------------------------------------------------------------


def _open_text(path: Path) -> io.TextIOWrapper:
    with path.open("rb") as raw:
        gz = raw.read(2) == b"\x1f\x8b"
    binary = gzip.open(path, "rb") if gz else path.open("rb")
    return io.TextIOWrapper(binary, encoding="utf-8", newline="")


def detect_line_terminator(path: Path) -> str:
    """Return ``"\\r\\n"`` or ``"\\n"`` depending on how the first line of ``path`` ends."""
    with _open_text(path) as f:
        head = f.read(1 << 16)
    first = head.split("\n", 1)[0]
    return "\r\n" if head.find("\n") != -1 and first.endswith("\r") else "\n"


def drop_columns(src: Path, dst: Path, drop: Sequence[str]) -> dict[str, Any]:
    """Write ``dst`` as ``src`` without the ``drop`` columns, then verify it.

    Returns a record with record counts, sizes, checksums and the verification result.
    Raises :class:`PrepareError` if a column is missing or the verification fails (the
    incomplete destination is removed).
    """
    src, dst = Path(src), Path(dst)
    if src.resolve() == dst.resolve():
        raise PrepareError("Refusing to overwrite the source file")
    terminator = detect_line_terminator(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    n_in = 0
    try:
        with _open_text(src) as fin:
            reader = csv.reader(fin)
            header = next(reader, None)
            if not header:
                raise PrepareError(f"{src.name}: empty file")
            missing = [c for c in drop if c not in header]
            if missing:
                raise PrepareError(f"{src.name}: columns not found: {missing}")
            keep = [i for i, c in enumerate(header) if c not in set(drop)]
            if not keep:
                raise PrepareError(f"{src.name}: no columns would remain")
            with open(tmp, "wb") as raw_out:
                # mtime=0 and no file name inside the gzip header make the output deterministic.
                gz = gzip.GzipFile(
                    filename="", mode="wb", fileobj=raw_out, compresslevel=GZIP_LEVEL, mtime=0
                )
                with io.TextIOWrapper(gz, encoding="utf-8", newline="") as fout:
                    writer = csv.writer(fout, lineterminator=terminator)
                    writer.writerow([header[i] for i in keep])
                    for row in reader:
                        n_in += 1
                        writer.writerow([row[i] if i < len(row) else "" for i in keep])
        _verify_derived(src, tmp, keep, n_in)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)

    s_size, s_sha, s_md5 = file_digests(src)
    d_size, d_sha, d_md5 = file_digests(dst)
    return {
        "records": n_in,
        "dropped": list(drop),
        "line_terminator": "CRLF" if terminator == "\r\n" else "LF",
        "source_bytes": s_size,
        "source_sha256": s_sha,
        "source_md5": s_md5,
        "bytes": d_size,
        "sha256": d_sha,
        "md5": d_md5,
        "verified": True,
    }


def _verify_derived(src: Path, derived: Path, keep: list[int], expected_rows: int) -> None:
    """Compare every kept field of every row, in order. Raises on the first difference."""
    with _open_text(src) as a, _open_text(derived) as b:
        ra, rb = csv.reader(a), csv.reader(b)
        ha, hb = next(ra), next(rb)
        if hb != [ha[i] for i in keep]:
            raise PrepareError(f"{src.name}: header of the derived file is wrong")
        n = 0
        for n, (x, y) in enumerate(zip(ra, rb, strict=False), start=1):
            if y != [x[i] if i < len(x) else "" for i in keep]:
                raise PrepareError(f"{src.name}: row {n} differs after dropping columns")
        if n != expected_rows or next(ra, None) is not None or next(rb, None) is not None:
            raise PrepareError(f"{src.name}: row count differs after dropping columns")


# ---------------------------------------------------------------------------
# Release preparation
# ---------------------------------------------------------------------------


def _read_populations(path: Path | None) -> dict[str, dict[str, str]]:
    if path is None:
        return {}
    with Path(path).open(encoding="utf-8", newline="") as f:
        return {r["population_code"]: r for r in csv.DictReader(f)}


def _fmt_int(n: Any) -> str:
    return f"{int(n):,}"


def render_readme(
    doc: Mapping[str, Any],
    files: list[dict[str, Any]],
    qc: dict[str, Any],
    pops: Mapping[str, Mapping[str, str]],
    provenance: list[dict[str, Any]],
    dropped: Sequence[str],
) -> str:
    qs = qc["summary"]
    total_records = sum(f["records"] for f in qc["files"])
    max_dev = max((p["frequency_sum_deviation"] for p in qc["populations"]), default=0.0)
    dup = sum(p["duplicate_records"] for p in qc["populations"])
    smallest = min(
        (p["min_positive_frequency"] for p in qc["populations"] if p["min_positive_frequency"]),
        default=None,
    )
    lines = [f"# {doc['title']}", ""]
    lines += [doc["summary"].strip(), ""]
    for section in doc.get("sections", []):
        lines += [f"## {section['heading']}", "", section["text"].strip(), ""]

    lines += [
        "## Files",
        "",
        "| Population | Description | Group | Level | Cohort size | File | Records | Bytes |",
        "|---|---|---|---|---|---|---|---|",
    ]
    by_pop = {p: f for f in files for p in f["populations"]}
    for code in sorted(by_pop):
        f = by_pop[code]
        meta = pops.get(code, {})
        lines.append(
            f"| {code} | {meta.get('population_name', '')} "
            f"| {meta.get('broad_population_code', '')} "
            f"| {meta.get('population_level', '')} "
            f"| {_fmt_int(meta['cohort_size']) if meta.get('cohort_size') else ''} | "
            f"{f['file']} | {_fmt_int(f['records'])} | {_fmt_int(f['bytes'])} |"
        )
    lines += [
        "",
        "Broad groups and detailed populations overlap. Do not add their cohort sizes together.",
        "",
    ]

    lines += ["## Checks on the files in this record", ""]
    lines += [
        f"- {qs['files']} files, {qs['populations']} populations, "
        f"{_fmt_int(total_records)} haplotype records.",
        f"- Errors: {qs['errors']}. Warnings: {qs['warnings']}.",
        f"- Duplicate haplotypes: {dup}.",
        f"- Largest deviation of a file's frequency sum from 1: {max_dev:.2e}.",
    ]
    if smallest:
        lines.append(
            f"- Smallest positive frequency: {smallest:.3g}. "
            "Very small values are kept as they are."
        )
    lines += ["- Nothing was trimmed, renormalised, rounded or reordered.", ""]

    if dropped:
        lines += [
            "## How these files relate to the source files",
            "",
            f"The source files also had the column(s) {', '.join(dropped)}. "
            "They were removed for this release. Every other value, the row order and the "
            "number of rows are unchanged. Each new file was read back and compared with its "
            "source row by row. `provenance.csv` lists the source and released checksums.",
            "",
        ]

    lines += [
        "## Checking your download",
        "",
        "```bash",
        "sha256sum -c SHA256SUMS",
        "```",
        "",
        "The file `SHA256SUMS` covers the data files. On macOS use `shasum -a 256 -c SHA256SUMS`.",
        "",
        "## Other files in this record",
        "",
        "- `data-dictionary.md`: columns, haplotype format, populations.",
        "- `inventory.csv`, `inventory.json`: size, checksums and record count of each data file.",
        "- `qc-summary.csv`: per-population checks.",
        "- `provenance.csv`: how each released file relates to its source file.",
        "",
    ]
    return "\n".join(lines)


def render_dictionary(
    doc: Mapping[str, Any],
    header: list[str],
    config: ReleaseConfig,
    pops: Mapping[str, Mapping[str, str]],
) -> str:
    lines = ["# Data dictionary", "", "## Columns", "", "| Column | Meaning |", "|---|---|"]
    meanings = doc.get("columns", {})
    for col in header:
        lines.append(f"| `{col}` | {meanings.get(col, '')} |")
    lines += ["", "## Haplotype format", ""]
    lines += [doc.get("haplotype_format", "").strip(), ""]
    lines += ["| Position | Locus |", "|---|---|"]
    for i, alts in enumerate(config.loci, start=1):
        lines.append(f"| {i} | {' or '.join(alts)} |")
    lines.append("")
    for note in doc.get("allele_notes", []):
        lines += [f"- {note}"]
    lines += [
        "",
        "## Populations",
        "",
        "| Code | Description | Group | Level | Cohort size | Country |",
        "|---|---|---|---|---|---|",
    ]
    for code in sorted(pops):
        m = pops[code]
        lines.append(
            f"| {code} | {m['population_name']} | {m['broad_population_code']} "
            f"| {m['population_level']} | "
            f"{_fmt_int(m['cohort_size'])} | {m.get('country', '')} |"
        )
    lines += ["", "## Release facts", ""]
    for k, v in doc.get("facts", {}).items():
        lines.append(f"- {k}: {v}")
    lines.append("")
    return "\n".join(lines)


def prepare_release(
    spec: Mapping[str, Any],
    source_dir: Path,
    out_dir: Path,
    work_dir: Path,
    base_dir: Path,
    tmp_dir: Path | None = None,
    progress: Callable[[str], None] = lambda _: None,
) -> dict[str, Any]:
    """Build the release directory ``out_dir``. Full QC reports go to ``work_dir``."""
    source_dir, out_dir, work_dir = Path(source_dir), Path(out_dir), Path(work_dir)
    if source_dir.resolve() in (out_dir.resolve(), work_dir.resolve()):
        raise PrepareError("The output directories must differ from the source directory")
    qc_raw = {**spec["qc"], "release_id": spec["release_id"], "glob": spec["source_glob"]}
    config = ReleaseConfig.from_dict(qc_raw)
    drop = list(spec.get("drop_columns", []))
    sources = discover_files(source_dir, config)
    if not sources:
        raise PrepareError("No source files matched the pattern")
    out_dir.mkdir(parents=True, exist_ok=True)

    provenance: list[dict[str, Any]] = []
    for src in sources:
        dst = out_dir / src.name
        if drop:
            progress(f"dropping {drop} from {src.name}")
            rec = drop_columns(src, dst, drop)
        else:
            size, sha, md5 = file_digests(src)
            dst.write_bytes(src.read_bytes())
            rec = {"records": None, "dropped": [], "source_bytes": size, "source_sha256": sha,
                   "bytes": size, "sha256": sha, "md5": md5, "verified": True}  # fmt: skip
        provenance.append({"file": src.name, **rec})

    progress("running QC on the files to be published")
    result = run_release(out_dir, config, tmp_dir=tmp_dir)
    write_outputs(result, work_dir)  # complete QC reports stay out of the record
    for name in ("inventory.csv", "inventory.json", "qc-summary.csv", "SHA256SUMS"):
        (out_dir / name).write_bytes((work_dir / name).read_bytes())

    for p in provenance:  # the QC and the drop step must agree on every file
        info = next(f for f in result["files"] if f["file"] == p["file"])
        if info["sha256"] != p["sha256"] or (
            p["records"] is not None and info["records"] != p["records"]
        ):
            raise PrepareError(f"{p['file']}: QC and column removal disagree")

    pops = _read_populations(
        Path(base_dir) / spec["populations_csv"] if spec.get("populations_csv") else None
    )
    with (out_dir / "provenance.csv").open("w", encoding="utf-8", newline="") as f:
        cols = [
            "file",
            "records",
            "dropped",
            "source_bytes",
            "source_sha256",
            "bytes",
            "sha256",
            "md5",
            "verified",
        ]
        w = csv.writer(f, lineterminator="\n")
        w.writerow(cols)
        for p in provenance:
            w.writerow([";".join(p["dropped"]) if c == "dropped" else p.get(c, "") for c in cols])
    header = result["files"][0]["header"] if result["files"] else []
    doc = spec["document"]
    (out_dir / "README.md").write_text(
        render_readme(doc, result["files"], result, pops, provenance, drop), encoding="utf-8"
    )
    (out_dir / "data-dictionary.md").write_text(
        render_dictionary(doc, header, config, pops), encoding="utf-8"
    )
    (work_dir / "prepare-summary.json").write_text(
        json.dumps({"provenance": provenance}, indent=2) + "\n"
    )
    return {"result": result, "provenance": provenance}


def refresh_documents(
    spec: Mapping[str, Any], out_dir: Path, work_dir: Path, base_dir: Path
) -> None:
    """Re-render README and data dictionary from an earlier run, without redoing the data work.

    Refuses to run unless every data file in ``out_dir`` still has the checksum recorded by
    the earlier run, so the documents always describe the files that are actually there.
    """
    out_dir, work_dir = Path(out_dir), Path(work_dir)
    try:
        result = json.loads((work_dir / "qc.json").read_text(encoding="utf-8"))
        provenance = json.loads((work_dir / "prepare-summary.json").read_text(encoding="utf-8"))[
            "provenance"
        ]
    except (OSError, ValueError, KeyError) as exc:
        raise PrepareError(f"No earlier run found in the work directory: {exc}") from exc
    for info in result["files"]:
        path = out_dir / info["file"]
        if not path.is_file() or file_digests(path)[1] != info["sha256"]:
            raise PrepareError(
                f"{info['file']} changed since the earlier run; run the full preparation"
            )
    qc_raw = {**spec["qc"], "release_id": spec["release_id"], "glob": spec["source_glob"]}
    config = ReleaseConfig.from_dict(qc_raw)
    pops = _read_populations(
        Path(base_dir) / spec["populations_csv"] if spec.get("populations_csv") else None
    )
    doc = spec["document"]
    drop = list(spec.get("drop_columns", []))
    (out_dir / "README.md").write_text(
        render_readme(doc, result["files"], result, pops, provenance, drop), encoding="utf-8"
    )
    header = result["files"][0]["header"] if result["files"] else []
    (out_dir / "data-dictionary.md").write_text(
        render_dictionary(doc, header, config, pops), encoding="utf-8"
    )
