"""Inventory and quality control for original frequency data files.

The source files are only ever opened for reading and are never rewritten. Nothing here
trims, renormalises, rounds, or otherwise corrects the data: unexpected values are
reported as issues (``error`` or ``warning``) and left as they are.

Files are processed as streams, so memory use does not depend on the number of records,
except for the duplicate check, which spills hashes to temporary files in buckets
(``tmp_dir``) and loads one bucket at a time.

Everything runs locally and needs no network access.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import heapq
import io
import json
import math
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from . import __version__

TOP_K_DEFAULT = (10, 100, 1000, 10000)
N_BUCKETS = 64
FLOAT32_MIN_NORMAL = 1.1754943508222875e-38
SUM_WARN = 1e-6
SUM_ERROR = 1e-3
CHUNK = 1024 * 1024
_REC = 20  # bytes per spilled record: 4-byte population id + 16-byte hash

ERROR = "error"
WARNING = "warning"
INFO = "info"


# ---------------------------------------------------------------------------
# Release configuration
# ---------------------------------------------------------------------------


@dataclass
class ReleaseConfig:
    """Describes how to read a release's frequency files. Loaded from JSON.

    Attributes:
        release_id: Identifier for the release (free text).
        glob: Pattern selecting the data files inside the source directory.
        haplotype_column / frequency_column: Column names in the data files.
        count_column: Optional column with (possibly fractional) haplotype counts.
        population_column: Set for long-format files that hold several populations.
        population_from_filename: Regular expression with a ``population`` group, used for
            files that hold one population each. Defaults to the text before the first dot.
        loci: Declared haplotype positions, in order. Each entry is a locus name or a list of
            alternative loci that may share one position (for example DRB3/DRB4/DRB5).
        expected_fields: Optional number of colon-separated fields every allele should have.
        null_alleles: Placeholder alleles (for example ``DRBX*NNNN``) that are valid at a
            position but are not real alleles. They are counted separately and are exempt from
            the ``expected_fields`` check. Their locus must still be declared in ``loci``.
        separator: Separator between alleles in a haplotype.
    """

    release_id: str = "release"
    glob: str = "*"
    haplotype_column: str = "haplotype"
    frequency_column: str = "frequency"
    count_column: str | None = None
    population_column: str | None = None
    population_from_filename: str | None = None
    loci: list[list[str]] = field(default_factory=list)
    expected_fields: int | None = None
    null_alleles: list[str] = field(default_factory=list)
    separator: str = "~"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ReleaseConfig:
        cols = raw.get("columns", {})
        loci = [[x] if isinstance(x, str) else list(x) for x in raw.get("loci", [])]
        return cls(
            release_id=raw.get("release_id", "release"),
            glob=raw.get("glob", "*"),
            haplotype_column=cols.get("haplotype", "haplotype"),
            frequency_column=cols.get("frequency", "frequency"),
            count_column=cols.get("count"),
            population_column=cols.get("population"),
            population_from_filename=raw.get("population_from_filename"),
            loci=loci,
            expected_fields=raw.get("expected_fields"),
            null_alleles=list(raw.get("null_alleles", [])),
            separator=raw.get("separator", "~"),
        )

    @classmethod
    def load(cls, path: Path) -> ReleaseConfig:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def population_for(path: Path, config: ReleaseConfig) -> str:
    """Population label for a one-population-per-file layout."""
    if config.population_from_filename:
        m = re.search(config.population_from_filename, path.name)
        if m and "population" in m.groupdict():
            return m.group("population")
    return path.name.split(".")[0]


# ---------------------------------------------------------------------------
# Numerically stable accumulation and hashing
# ---------------------------------------------------------------------------


class Neumaier:
    """Compensated (Kahan-Babuska-Neumaier) running sum."""

    __slots__ = ("c", "s")

    def __init__(self) -> None:
        self.s = 0.0
        self.c = 0.0

    def add(self, x: float) -> None:
        t = self.s + x
        if abs(self.s) >= abs(x):
            self.c += (self.s - t) + x
        else:
            self.c += (x - t) + self.s
        self.s = t

    @property
    def value(self) -> float:
        return self.s + self.c


class _HashingReader(io.RawIOBase):
    """Read-only wrapper that hashes every byte read through it. Does not close the file."""

    def __init__(self, raw: IO[bytes]):
        self._raw = raw
        self.sha256 = hashlib.sha256()
        self.md5 = hashlib.md5()  # noqa: S324 - integrity listing only
        self.size = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        data = self._raw.read(len(b))
        n = len(data)
        b[:n] = data
        self.sha256.update(data)
        self.md5.update(data)
        self.size += n
        return n

    def drain(self) -> None:
        while self.read(CHUNK):
            pass


# ---------------------------------------------------------------------------
# Duplicate detection with bounded memory
# ---------------------------------------------------------------------------


class DuplicateCounter:
    """Counts distinct haplotypes per population using 128-bit hashes spilled to disk.

    Records go to ``N_BUCKETS`` temporary files by hash prefix, and each bucket is then
    loaded on its own, so peak memory is about ``records / N_BUCKETS`` hashes. A 128-bit
    hash makes an accidental collision negligible.
    """

    def __init__(self, tmp_dir: Path | None):
        self._dir = Path(tempfile.mkdtemp(prefix="hfx-dups-", dir=tmp_dir))
        self._files = [(self._dir / f"b{i}.bin").open("wb") for i in range(N_BUCKETS)]
        self._pop_ids: dict[str, int] = {}

    def add(self, population: str, haplotype: str) -> None:
        pid = self._pop_ids.setdefault(population, len(self._pop_ids))
        digest = hashlib.blake2b(haplotype.encode("utf-8"), digest_size=16).digest()
        self._files[digest[0] % N_BUCKETS].write(pid.to_bytes(4, "big") + digest)

    def distinct_by_population(self) -> dict[str, int]:
        for f in self._files:
            f.close()
        names = {pid: name for name, pid in self._pop_ids.items()}
        distinct: Counter[str] = Counter()
        for i in range(N_BUCKETS):
            seen: set[bytes] = set()
            with (self._dir / f"b{i}.bin").open("rb") as f:
                while chunk := f.read(_REC * 50000):
                    for off in range(0, len(chunk), _REC):
                        seen.add(chunk[off : off + _REC])
            for rec in seen:
                distinct[names[int.from_bytes(rec[:4], "big")]] += 1
        return dict(distinct)

    def cleanup(self) -> None:
        for f in self._files:
            if not f.closed:
                f.close()
        shutil.rmtree(self._dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Per-population statistics
# ---------------------------------------------------------------------------


class PopulationStats:
    def __init__(self, n_positions: int, top_k: Sequence[int]):
        self.records = 0
        self.n_missing = 0
        self.n_unparseable = 0
        self.n_nonfinite = 0
        self.n_zero = 0
        self.n_negative = 0
        self.n_below_float32_normal = 0
        self.n_malformed_haplotype = 0
        self.n_missing_count = 0
        self.sum = Neumaier()
        self.count_sum = Neumaier()
        self.entropy = Neumaier()
        self.min_pos: float | None = None
        self.max_freq: float | None = None
        self.max_k = max(top_k) if top_k else 0
        self.heap: list[float] = []
        self.field_hist: list[Counter[int]] = [Counter() for _ in range(n_positions)]
        self.locus_signatures: Counter[str] = Counter()
        self.null_allele_counts: Counter[str] = Counter()

    def add_frequency(self, f: float) -> None:
        self.sum.add(f)
        if f > 0:
            self.entropy.add(-f * math.log(f))
            if self.min_pos is None or f < self.min_pos:
                self.min_pos = f
            if f < FLOAT32_MIN_NORMAL:
                self.n_below_float32_normal += 1
            if self.max_k:
                if len(self.heap) < self.max_k:
                    heapq.heappush(self.heap, f)
                elif f > self.heap[0]:
                    heapq.heapreplace(self.heap, f)
        if self.max_freq is None or f > self.max_freq:
            self.max_freq = f


def _check_haplotype(stats: PopulationStats, haplotype: str, config: ReleaseConfig) -> None:
    alleles = haplotype.split(config.separator)
    if config.loci and len(alleles) != len(config.loci):
        stats.n_malformed_haplotype += 1
        return
    sig: list[str] = []
    ok = True
    for i, allele in enumerate(alleles):
        locus, star, _ = allele.partition("*")
        sig.append(locus)
        if allele in config.null_alleles:
            stats.null_allele_counts[allele] += 1
        elif i < len(stats.field_hist):
            stats.field_hist[i][allele.count(":") + 1] += 1
        if config.loci and (not star or locus not in config.loci[i]):
            ok = False
    stats.locus_signatures[config.separator.join(sig)] += 1
    if not ok:
        stats.n_malformed_haplotype += 1


# ---------------------------------------------------------------------------
# File processing
# ---------------------------------------------------------------------------


def _open_stream(path: Path) -> tuple[_HashingReader, io.TextIOWrapper, IO[bytes]]:
    raw = path.open("rb")
    magic = raw.read(2)
    raw.seek(0)
    hasher = _HashingReader(raw)
    if magic == b"\x1f\x8b":
        binary: IO[bytes] = gzip.GzipFile(fileobj=hasher, mode="rb")  # type: ignore[arg-type]
    else:
        binary = io.BufferedReader(hasher)
    return hasher, io.TextIOWrapper(binary, encoding="utf-8", newline=""), raw


def _issue(
    level: str, code: str, message: str, file: str, population: str | None
) -> dict[str, Any]:
    return {
        "level": level,
        "code": code,
        "file": file,
        "population": population,
        "message": message,
    }


def qc_file(
    path: Path,
    config: ReleaseConfig,
    top_k: Sequence[int] = TOP_K_DEFAULT,
    tmp_dir: Path | None = None,
) -> dict[str, Any]:
    """Compute file-level inventory and per-population QC for one data file."""
    path = Path(path)
    issues: list[dict[str, Any]] = []
    stats: dict[str, PopulationStats] = {}
    n_positions = len(config.loci)
    default_pop = population_for(path, config)
    header: list[str] = []
    dups = DuplicateCounter(tmp_dir)
    hasher, text, raw = _open_stream(path)
    read_error: str | None = None
    distinct: dict[str, int] = {}

    try:
        try:
            reader = csv.reader(text)
            header = next(reader, [])
            idx = {name: i for i, name in enumerate(header)}
            wanted = (config.haplotype_column, config.frequency_column, config.population_column)
            missing_cols = [c for c in wanted if c and c not in idx]
            if missing_cols:
                issues.append(
                    _issue(
                        ERROR,
                        "missing_column",
                        f"columns not found: {missing_cols}; header is {header}",
                        path.name,
                        None,
                    )
                )
            else:
                hi, fi = idx[config.haplotype_column], idx[config.frequency_column]
                ci = idx.get(config.count_column) if config.count_column else None
                pi = idx[config.population_column] if config.population_column else None
                for row in reader:
                    pop = row[pi] if pi is not None and pi < len(row) else default_pop
                    st = stats.get(pop)
                    if st is None:
                        st = stats[pop] = PopulationStats(n_positions, top_k)
                    st.records += 1
                    hap = row[hi] if hi < len(row) else ""
                    dups.add(pop, hap)
                    _check_haplotype(st, hap, config)
                    if ci is not None:
                        try:
                            st.count_sum.add(float(row[ci]))
                        except (ValueError, IndexError):
                            st.n_missing_count += 1
                    raw_f = row[fi].strip() if fi < len(row) else ""
                    if raw_f == "":
                        st.n_missing += 1
                        continue
                    try:
                        f = float(raw_f)
                    except ValueError:
                        st.n_unparseable += 1
                        continue
                    if not math.isfinite(f):
                        st.n_nonfinite += 1
                        continue
                    if f < 0:
                        st.n_negative += 1
                    elif f == 0:
                        st.n_zero += 1
                    st.add_frequency(f)
            hasher.drain()
        except (OSError, EOFError, UnicodeDecodeError, csv.Error) as exc:
            read_error = f"{type(exc).__name__}: {exc}"
            issues.append(_issue(ERROR, "unreadable", read_error, path.name, None))
        distinct = dups.distinct_by_population()
    finally:
        dups.cleanup()
        raw.close()

    populations = {
        pop: _summarise(pop, stats[pop], distinct.get(pop, 0), config, top_k, path.name, issues)
        for pop in sorted(stats)
    }
    file_info = {
        "file": path.name,
        "bytes": path.stat().st_size,
        "sha256": hasher.sha256.hexdigest() if read_error is None else None,
        "md5": hasher.md5.hexdigest() if read_error is None else None,
        "header": header,
        "records": sum(p["records"] for p in populations.values()),
        "populations": sorted(populations),
        "read_error": read_error,
    }
    return {"file": file_info, "populations": populations, "issues": issues}


def _summarise(
    pop: str,
    st: PopulationStats,
    distinct: int,
    config: ReleaseConfig,
    top_k: Sequence[int],
    fname: str,
    issues: list[dict[str, Any]],
) -> dict[str, Any]:
    total = st.sum.value
    deviation = abs(total - 1.0)
    h = st.entropy.value
    top = sorted(st.heap, reverse=True)
    duplicates = st.records - distinct
    out: dict[str, Any] = {
        "population": pop,
        "records": st.records,
        "distinct_haplotypes": distinct,
        "duplicate_records": duplicates,
        "missing_frequency": st.n_missing,
        "unparseable_frequency": st.n_unparseable,
        "nonfinite_frequency": st.n_nonfinite,
        "zero_frequency": st.n_zero,
        "negative_frequency": st.n_negative,
        "below_float32_normal": st.n_below_float32_normal,
        "malformed_haplotypes": st.n_malformed_haplotype,
        "frequency_sum": total,
        "frequency_sum_deviation": deviation,
        "min_positive_frequency": st.min_pos,
        "max_frequency": st.max_freq,
        "top_k_cumulative_frequency": {str(k): math.fsum(top[:k]) for k in top_k},
        "shannon_entropy_nats": h,
        "effective_number_of_haplotypes": math.exp(h) if st.min_pos is not None else None,
        "count_column_sum": st.count_sum.value if config.count_column else None,
        "observed_locus_combinations": dict(sorted(st.locus_signatures.items())),
        "null_allele_records": dict(sorted(st.null_allele_counts.items())),
        "allele_fields_per_position": [
            {str(k): v for k, v in sorted(c.items())} for c in st.field_hist
        ],
    }

    def add(level: str, code: str, msg: str) -> None:
        issues.append(_issue(level, code, msg, fname, pop))

    if st.records == 0:
        add(ERROR, "no_records", "no frequency records")
    for n, code, label in (
        (st.n_missing, "missing_frequency", "missing frequency values"),
        (st.n_unparseable, "unparseable_frequency", "frequency values that are not numbers"),
        (st.n_nonfinite, "nonfinite_frequency", "NaN or infinite frequency values"),
        (st.n_negative, "negative_frequency", "negative frequency values"),
        (
            st.n_malformed_haplotype,
            "malformed_haplotype",
            "haplotypes not matching the declared loci",
        ),
        (duplicates, "duplicate_haplotype", "duplicate haplotype records"),
        (st.n_missing_count, "missing_count", "missing or non-numeric count values"),
    ):
        if n:
            add(ERROR, code, f"{n} {label}")
    if st.n_zero:
        add(WARNING, "zero_frequency", f"{st.n_zero} haplotypes with frequency exactly 0")
    if st.records and deviation > SUM_ERROR:
        add(ERROR, "frequency_sum", f"frequencies sum to {total!r} (deviation {deviation:.3g})")
    elif st.records and deviation > SUM_WARN:
        add(WARNING, "frequency_sum", f"frequencies sum to {total!r} (deviation {deviation:.3g})")
    if st.n_below_float32_normal:
        add(
            INFO,
            "tiny_frequencies",
            f"{st.n_below_float32_normal} positive frequencies are below the smallest normal "
            f"float32 value ({FLOAT32_MIN_NORMAL:.3g}); kept unchanged",
        )
    if config.expected_fields is not None:
        for i, hist in enumerate(st.field_hist):
            bad = sum(n for fields, n in hist.items() if fields != config.expected_fields)
            if bad:
                add(
                    WARNING,
                    "allele_resolution",
                    f"position {i + 1}: {bad} alleles do not have {config.expected_fields} fields",
                )
    return out


# ---------------------------------------------------------------------------
# Release-level driver and writers
# ---------------------------------------------------------------------------


def discover_files(source_dir: Path, config: ReleaseConfig) -> list[Path]:
    return sorted(p for p in Path(source_dir).glob(config.glob) if p.is_file())


def run_release(
    source_dir: Path,
    config: ReleaseConfig,
    top_k: Sequence[int] = TOP_K_DEFAULT,
    tmp_dir: Path | None = None,
) -> dict[str, Any]:
    """Run QC for every data file in ``source_dir``. Source files are only read."""
    results = [qc_file(p, config, top_k, tmp_dir) for p in discover_files(source_dir, config)]
    issues = [i for r in results for i in r["issues"]]
    return {
        "release_id": config.release_id,
        "hfx_tools_version": __version__,
        "declared_loci": config.loci,
        "top_k": list(top_k),
        "files": [r["file"] for r in results],
        "populations": [p for r in results for p in r["populations"].values()],
        "issues": issues,
        "summary": {
            "files": len(results),
            "populations": sum(len(r["populations"]) for r in results),
            "errors": sum(1 for i in issues if i["level"] == ERROR),
            "warnings": sum(1 for i in issues if i["level"] == WARNING),
        },
    }


def _write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(columns)
        for row in rows:
            w.writerow(["" if row.get(k) is None else row[k] for k in columns])


def _flat_population(p: dict[str, Any], file_name: str, top_k: Sequence[int]) -> dict[str, Any]:
    row = {k: v for k, v in p.items() if not isinstance(v, (dict, list))}
    row["file"] = file_name
    for k in top_k:
        row[f"top{k}_cumulative"] = p["top_k_cumulative_frequency"].get(str(k))
    row["locus_combinations"] = ";".join(p["observed_locus_combinations"])
    return row


def write_outputs(result: dict[str, Any], out_dir: Path) -> list[Path]:
    """Write inventory/QC reports and the SHA-256 manifest. Output is deterministic."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    top_k = result["top_k"]
    written: list[Path] = []

    inventory_keys = (
        "file",
        "bytes",
        "sha256",
        "md5",
        "header",
        "records",
        "populations",
        "read_error",
    )
    inv = {
        "release_id": result["release_id"],
        "hfx_tools_version": result["hfx_tools_version"],
        "files": [{k: f[k] for k in inventory_keys} for f in result["files"]],
    }
    p = out_dir / "inventory.json"
    p.write_text(json.dumps(inv, indent=2) + "\n", encoding="utf-8")
    written.append(p)

    p = out_dir / "inventory.csv"
    csv_cols = ["file", "bytes", "sha256", "md5", "records", "populations", "read_error"]
    _write_csv(
        p, [{**f, "populations": ";".join(f["populations"])} for f in result["files"]], csv_cols
    )
    written.append(p)

    p = out_dir / "qc.json"
    p.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    written.append(p)

    file_of = {pop: f["file"] for f in result["files"] for pop in f["populations"]}
    rows = [
        _flat_population(pop, file_of.get(pop["population"], ""), top_k)
        for pop in result["populations"]
    ]
    columns = [
        "file", "population", "records", "distinct_haplotypes", "duplicate_records",
        "missing_frequency", "unparseable_frequency", "nonfinite_frequency", "zero_frequency",
        "negative_frequency", "below_float32_normal", "malformed_haplotypes", "frequency_sum",
        "frequency_sum_deviation", "min_positive_frequency", "max_frequency",
        *[f"top{k}_cumulative" for k in top_k],
        "shannon_entropy_nats", "effective_number_of_haplotypes", "count_column_sum",
        "locus_combinations",
    ]  # fmt: skip
    p = out_dir / "qc-summary.csv"
    _write_csv(p, rows, columns)
    written.append(p)

    p = out_dir / "qc-report.md"
    p.write_text(render_report(result), encoding="utf-8")
    written.append(p)

    p = out_dir / "SHA256SUMS"
    lines = [f"{f['sha256']}  {f['file']}" for f in result["files"] if f["sha256"]]
    p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    written.append(p)
    return written


def render_report(result: dict[str, Any]) -> str:
    s = result["summary"]
    lines = [
        f"# Frequency data QC report: {result['release_id']}",
        "",
        f"- Files: {s['files']}",
        f"- Populations (frequency distributions): {s['populations']}",
        f"- Errors: {s['errors']}",
        f"- Warnings: {s['warnings']}",
        f"- Tool: hfx-tools {result['hfx_tools_version']}",
        "",
        "The data were read as they are. Nothing was trimmed, renormalised, rounded or corrected.",
        "",
        "## Issues",
        "",
    ]
    if not result["issues"]:
        lines.append("None.")
    else:
        lines += ["| Level | File | Population | Code | Message |", "|---|---|---|---|---|"]
        order = {ERROR: 0, WARNING: 1, INFO: 2}
        for i in sorted(
            result["issues"], key=lambda x: (order[x["level"]], x["file"], str(x["population"]))
        ):
            lines.append(
                f"| {i['level']} | {i['file']} | {i['population'] or ''} "
                f"| {i['code']} | {i['message']} |"
            )
    lines += [
        "",
        "## Populations",
        "",
        "| Population | Records | Distinct | Frequency sum | Max frequency "
        "| Min positive | Effective number |",
        "|---|---|---|---|---|---|---|",
    ]
    for p in result["populations"]:
        if p["records"] and p["min_positive_frequency"] is not None:
            lines.append(
                f"| {p['population']} | {p['records']:,} | {p['distinct_haplotypes']:,} | "
                f"{p['frequency_sum']:.12g} | {p['max_frequency']:.6g} | "
                f"{p['min_positive_frequency']:.3g} | {p['effective_number_of_haplotypes']:,.0f} |"
            )
        else:
            lines.append(
                f"| {p['population']} | {p['records']:,} | {p['distinct_haplotypes']:,} | | | | |"
            )
    lines.append("")
    return "\n".join(lines)
