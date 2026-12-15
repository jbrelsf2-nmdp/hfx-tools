"""Build and verify lightweight HFX files for a published data release.

Each HFX file describes one frequency data file that lives at a stable URL (for example a
version-specific Zenodo file). The archive holds only ``metadata.json`` and ``MANIFEST.json``.
The data stay where they are.

Inputs:

* a release manifest from ``hfx-zenodo manifest`` (file names, sizes, checksums, download URLs
  taken from the published record),
* the QC results from ``hfx-release-qc`` / ``hfx-prepare-release``,
* a population table, and
* a build configuration with the fixed scientific metadata.

Identifiers kept apart:

* ``metadata.hfxID`` identifies the HFX submission (one per data file).
* The data DOI and the Zenodo record go to a *catalog sidecar* keyed by ``hfxID``. Several HFX
  files share one data DOI.
* ``producer.publication.doi`` holds the scientific publication only.
"""

from __future__ import annotations

import csv
import json
import re
import tempfile
import zipfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .io import iter_hfx_archive_rows
from .pack import pack_hfx
from .remote import ChecksumError, FetchError, FetchOptions, fetch_remote
from .schema import validate_document

SIDECAR_FORMAT = "phycus-catalog-sidecar-v1"
NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
QC_FIELDS = (
    "records",
    "distinct_haplotypes",
    "frequency_sum",
    "max_frequency",
    "min_positive_frequency",
    "shannon_entropy_nats",
    "effective_number_of_haplotypes",
    "top_k_cumulative_frequency",
)


class ReleaseHfxError(Exception):
    """The release HFX files cannot be built or are inconsistent."""


def read_populations(path: Path) -> dict[str, dict[str, str]]:
    with Path(path).open(encoding="utf-8", newline="") as f:
        return {r["population_code"]: r for r in csv.DictReader(f)}


def _check_uri(value: str, what: str) -> str:
    parsed = urlparse(value)
    if not parsed.scheme or (not parsed.netloc and not parsed.path):
        raise ReleaseHfxError(f"{what} is not a valid URI: {value!r}")
    if any(c.isspace() for c in value):
        raise ReleaseHfxError(f"{what} contains whitespace: {value!r}")
    return value


def _fill(pattern: str, **values: str) -> str:
    try:
        return pattern.format(**values)
    except KeyError as exc:
        raise ReleaseHfxError(f"Unknown placeholder {exc} in pattern {pattern!r}") from exc


def _population_text(
    template: str, row: Mapping[str, str], pops: Mapping[str, Mapping[str, str]]
) -> str:
    broad = pops.get(row["broad_population_code"], {})
    return template.format(
        code=row["population_code"],
        name=row["population_name"],
        level=row["population_level"],
        broad_code=row["broad_population_code"],
        broad_name=broad.get("population_name", row["broad_population_code"]),
    )


def build_metadata(
    cfg: Mapping[str, Any],
    row: Mapping[str, str],
    pops: Mapping[str, Mapping[str, str]],
    manifest: Mapping[str, Any],
    file_entry: Mapping[str, Any],
    hfx_id: str,
) -> dict[str, Any]:
    """The HFX document for one data file. Only supported schema properties are used."""
    cohort_cfg = cfg["cohort"]
    template_key = "broad_description" if row["population_level"] == "broad" else "description"
    size = int(row["cohort_size"])
    population = {
        "name": row["population_code"],
        "geoLocation": dict(cohort_cfg["geoLocation"]),
        "ethnicity": row["population_name"],
        "populationDescription": _population_text(cohort_cfg[template_key], row, pops),
        "populationSize": size,
    }
    md: dict[str, Any] = {
        "creationDateTime": f"{manifest['publication_date']}T00:00:00Z",
        **json.loads(json.dumps(cfg["fixed"])),
        "cohortDescription": {
            "species": cohort_cfg["species"],
            "population": [population],
            "cohortSize": size,
            "dataSource": cohort_cfg["dataSource"],
        },
        "frequencyLocation": file_entry["download_url"],
        "hfxID": hfx_id,
    }
    return {"version": cfg.get("version", "0.1.1"), "metadata": md}


def build_release_hfx(
    cfg: Mapping[str, Any],
    manifest: Mapping[str, Any],
    qc: Mapping[str, Any],
    pops: Mapping[str, Mapping[str, str]],
    out_dir: Path,
) -> dict[str, Any]:
    """Write one ``.hfx`` per matching data file in ``manifest`` and return the sidecar document.

    Raises :class:`ReleaseHfxError` when the manifest, QC results and population table do not
    agree, or when names or identifiers are not unique.
    """
    if not manifest.get("community_complete", True):
        raise ReleaseHfxError("The release is not complete (community has not accepted it yet)")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    file_re = re.compile(cfg["file_pattern"])
    qc_files = {f["file"]: f for f in qc["files"]}
    qc_pops = {p["population"]: p for p in qc["populations"]}
    entries: dict[str, Any] = {}
    names: set[str] = set()

    selected = []
    for f in sorted(manifest["files"], key=lambda x: x["name"]):
        m = file_re.match(f["name"])
        if m:
            selected.append((m.group("population"), f))
    if not selected:
        raise ReleaseHfxError("No data files in the manifest match file_pattern")

    for code, f in selected:
        if code not in pops:
            raise ReleaseHfxError(
                f"{f['name']}: population {code!r} is not in the population table"
            )
        if code not in qc_pops or f["name"] not in qc_files:
            raise ReleaseHfxError(f"{f['name']}: no QC results")
        if qc_files[f["name"]]["sha256"] != f["sha256"]:
            raise ReleaseHfxError(f"{f['name']}: QC checksum differs from the published file")
        if not f.get("matches_local", True) or not f.get("download_url"):
            raise ReleaseHfxError(f"{f['name']}: the manifest has no verified download URL")
        values = {
            "producer": cfg["producer"],
            "release": cfg["release"],
            "population": code,
            "loci": cfg["loci_label"],
        }
        stem = _fill(cfg["name_pattern"], **values)
        if not NAME_RE.fullmatch(stem):
            raise ReleaseHfxError(f"Unsafe file name: {stem!r}")
        hfx_id = _check_uri(_fill(cfg["hfx_id_pattern"], **values), "hfxID")
        if stem in names or hfx_id in entries:
            raise ReleaseHfxError(f"Duplicate name or identifier for {f['name']}")
        names.add(stem)
        row = pops[code]
        doc = build_metadata(cfg, row, pops, manifest, f, hfx_id)
        issues = validate_document(doc)
        if issues:
            raise ReleaseHfxError(f"{stem}: " + "; ".join(str(i) for i in issues))

        with tempfile.TemporaryDirectory() as tmp:
            meta_path = Path(tmp) / "metadata.json"
            meta_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
            pack_hfx(
                meta_path,
                out_dir / f"{stem}.hfx",
                write_manifest=True,
                hash_alg="sha256",
                remote_checksums={"bytes": f["size"], "sha256": f["sha256"], "md5": f["md5"]},
                remote_name=f["name"],
                reproducible=True,
            )
        stats = qc_pops[code]
        entries[hfx_id] = {
            "hfx_file": f"{stem}.hfx",
            "data_file": f["name"],
            "download_url": f["download_url"],
            "bytes": f["size"],
            "sha256": f["sha256"],
            "md5": f["md5"],
            "population": code,
            "population_name": row["population_name"],
            "population_level": row["population_level"],
            "broad_group": row["broad_population_code"],
            "cohort_size": int(row["cohort_size"]),
            "loci": cfg["loci_label"].split("-"),
            "trimmed": cfg["sidecar"]["trimmed"],
            "haplotypes": stats["records"],
            "qc": {k: stats[k] for k in QC_FIELDS},
        }

    return {
        "format": SIDECAR_FORMAT,
        "release": {
            "id": cfg["release"],
            "producer": cfg["producer"],
            "version": manifest["version"],
            "title": manifest["title"],
            "license": manifest["license"],
            "publication_date": manifest["publication_date"],
            "trimmed": cfg["sidecar"]["trimmed"],
            "zenodo": {
                "record_id": manifest["record_id"],
                "doi": manifest["doi"],
                "concept_doi": manifest["concept_doi"],
                "record_url": manifest["record_url"],
                "community": manifest.get("community"),
            },
        },
        "entries": dict(sorted(entries.items())),
    }


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def verify_hfx_file(
    path: Path,
    fetch_options: FetchOptions | None = None,
    sidecar: Mapping[str, Any] | None = None,
    deep: bool = False,
) -> list[str]:
    """Check one ``.hfx``. Returns a list of problems (empty when it is sound).

    Checks the archive layout, the whole document against the HFX JSON Schema, that the
    frequency location is an https URL matching the manifest, and that the referenced data file
    can be fetched and matches the checksum and size archived with the HFX. With ``deep`` the
    file is also parsed and its record count compared with the sidecar.
    """
    path = Path(path)
    problems: list[str] = []
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            doc = json.loads(z.read("metadata.json"))
            manifest = json.loads(z.read("MANIFEST.json"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        return [f"cannot read archive: {exc}"]
    extra = sorted(set(names) - {"metadata.json", "MANIFEST.json", "SHA256SUMS"})
    if extra:
        problems.append(f"archive contains unexpected files (data must stay remote): {extra}")
    problems += [f"schema: {i}" for i in validate_document(doc)]
    md = doc.get("metadata", {})
    location = md.get("frequencyLocation", "")
    if not str(location).startswith("https://"):
        problems.append(f"frequencyLocation is not an https URL: {location!r}")
        return problems
    remote = [f for f in manifest.get("files", []) if f.get("remote")]
    if len(remote) != 1 or remote[0].get("url") != location:
        problems.append("MANIFEST.json does not describe the frequencyLocation as its remote file")
        return problems
    rec = remote[0]
    if not rec.get("sha256") or rec.get("bytes") is None:
        problems.append("MANIFEST.json has no checksum or size for the remote file")
        return problems
    hfx_id = md.get("hfxID", "")
    try:
        _check_uri(hfx_id, "hfxID")
    except ReleaseHfxError as exc:
        problems.append(str(exc))
    if sidecar is not None and hfx_id not in sidecar.get("entries", {}):
        problems.append("hfxID is missing from the catalog sidecar")

    options = replace(
        fetch_options or FetchOptions(),
        expected_sha256=rec["sha256"],
        expected_md5=rec.get("md5"),
        expected_bytes=rec["bytes"],
    )
    try:
        fetch_remote(location, options)
    except ChecksumError as exc:
        problems.append(f"data file does not match the archived checksum: {exc}")
        return problems
    except FetchError as exc:
        problems.append(f"data file is not accessible: {exc}")
        return problems
    if deep:
        n = sum(1 for _ in iter_hfx_archive_rows(path, options))
        want = (sidecar or {}).get("entries", {}).get(hfx_id, {}).get("haplotypes")
        if want is not None and n != want:
            problems.append(f"parsed {n} records, sidecar says {want}")
    return problems


def verify_release_dir(
    hfx_dir: Path,
    fetch_options: FetchOptions | None = None,
    sidecar: Mapping[str, Any] | None = None,
    deep: bool = False,
    only: set[str] | None = None,
    only_present: bool = False,
) -> dict[str, list[str]]:
    """Verify every ``.hfx`` in a directory, and that identifiers are unique.

    With ``only_present`` a sidecar entry without a file in the directory is not a failure,
    so a user holding a few files of a release can check just those.
    """
    results: dict[str, list[str]] = {}
    ids: dict[str, str] = {}
    for path in sorted(Path(hfx_dir).glob("*.hfx")):
        probs: list[str] = []
        if not only or path.name in only:
            probs = verify_hfx_file(path, fetch_options, sidecar, deep)
        try:
            with zipfile.ZipFile(path) as z:
                hid = json.loads(z.read("metadata.json"))["metadata"].get("hfxID")
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            hid = None
        if hid:
            if hid in ids:
                probs.append(f"duplicate hfxID, also used by {ids[hid]}")
            ids[hid] = path.name
        results[path.name] = probs
    if sidecar is not None and not only_present:
        listed = {e["hfx_file"] for e in sidecar.get("entries", {}).values()}
        for missing in sorted(listed - set(results)):
            results[missing] = ["listed in the sidecar but not found"]
    return results
