#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from .build import build_hfx_from_folder
from .inspect import inspect_any
from .licensing import check_license, format_report
from .pack import pack_hfx
from .prepare import PrepareError, prepare_release, refresh_documents
from .qc import qc_hfx
from .reduce import DEFAULT_FREQ_TOLERANCE, reduce_loci_hfx
from .release_hfx import (
    ReleaseHfxError,
    build_release_hfx,
    read_populations,
    verify_release_dir,
)
from .release_qc import TOP_K_DEFAULT, ReleaseConfig, run_release, write_outputs
from .remote import FetchError, FetchOptions, fetch_remote, file_digests


def _add_fetch_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("remote data")
    group.add_argument("--cache-dir", type=Path, default=None, help="Download cache directory")
    group.add_argument(
        "--offline",
        action="store_true",
        default=None,
        help="Never use the network; fail if remote data is not already cached",
    )
    group.add_argument("--timeout", type=float, default=30.0, help="Per-request timeout (seconds)")
    group.add_argument("--retries", type=int, default=3, help="Download attempts")


def _fetch_options(args: argparse.Namespace, **extra: object) -> FetchOptions:
    return FetchOptions(
        cache_dir=args.cache_dir,
        offline=args.offline,
        timeout=args.timeout,
        retries=args.retries,
        **extra,  # type: ignore[arg-type]
    )


def _add_remote_checksum_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group(
        "remote data checksums",
        "Recorded in MANIFEST.json for an http(s) frequencyLocation. Nothing is downloaded.",
    )
    group.add_argument("--remote-sha256", default=None, help="SHA-256 of the remote file")
    group.add_argument("--remote-md5", default=None, help="MD5 of the remote file")
    group.add_argument("--remote-bytes", type=int, default=None, help="Size of the remote file")
    parser.add_argument(
        "--skip-schema-validation",
        action="store_true",
        help="Do not validate against the HFX JSON Schema (debugging only)",
    )


def _remote_checksums(args: argparse.Namespace) -> dict[str, object] | None:
    values = {
        "sha256": args.remote_sha256,
        "md5": args.remote_md5,
        "bytes": args.remote_bytes,
    }
    values = {k: v for k, v in values.items() if v is not None}
    return values or None


def _add_pack_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("metadata_json", type=Path)
    parser.add_argument("-o", "--out", type=Path, required=True, help="Output .hfx path")
    parser.add_argument(
        "--manifest", action="store_true", help="Write MANIFEST.json into the archive"
    )
    parser.add_argument(
        "--hash",
        choices=["md5", "sha256"],
        default=None,
        help="Include checksums in manifest/SHA* file",
    )
    _add_remote_checksum_arguments(parser)


def _add_qc_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("metadata_json", type=Path)
    parser.add_argument(
        "--write-report",
        "--write-metadata",
        dest="write_report",
        action="store_true",
        help="Write QC stats to <metadata>.qc.json (never into the HFX document)",
    )
    parser.add_argument(
        "--index-row",
        action="store_true",
        help="Print a flattened JSON row intended for phycus catalog/index",
    )
    parser.add_argument(
        "--topk",
        type=int,
        nargs="*",
        default=[10, 100, 1000],
        help="Top-K cutoffs for cumulative frequency",
    )
    _add_fetch_arguments(parser)


def _add_inspect_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", type=Path)


def _add_build_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "input_folder", type=Path, help="Folder containing metadata and frequency data files"
    )
    parser.add_argument(
        "-n",
        "--name",
        type=str,
        required=True,
        help="Output name (without .hfx extension)",
    )
    parser.add_argument(
        "-o",
        "--out",
        type=Path,
        default=None,
        help="Output directory (defaults to input folder)",
    )
    parser.add_argument("--no-manifest", action="store_true", help="Skip writing MANIFEST.json")
    parser.add_argument(
        "--hash",
        choices=["md5", "sha256", "none"],
        default="sha256",
        help="Hash algorithm",
    )
    parser.add_argument(
        "--no-auto-update-location",
        action="store_true",
        help="Don't auto-update metadata.frequencyLocation for detected data files",
    )
    _add_remote_checksum_arguments(parser)


def _add_reduce_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("input", type=Path, help="Input .hfx bundle (or metadata.json)")
    parser.add_argument(
        "--loci",
        nargs="+",
        required=True,
        metavar="LOCUS",
        help="Loci to retain, in output order (e.g. --loci A B DRB1 DQB1)",
    )
    parser.add_argument("-o", "--out", type=Path, required=True, help="Output .hfx path")
    parser.add_argument("--no-manifest", action="store_true", help="Skip writing MANIFEST.json")
    parser.add_argument(
        "--hash",
        choices=["md5", "sha256", "none"],
        default="sha256",
        help="Hash algorithm",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=DEFAULT_FREQ_TOLERANCE,
        help="Max allowed deviation between input and output total frequency",
    )
    _add_fetch_arguments(parser)


def _run_pack(args: argparse.Namespace) -> None:
    pack_hfx(
        metadata_json=args.metadata_json,
        out_path=args.out,
        write_manifest=args.manifest,
        hash_alg=args.hash,
        remote_checksums=_remote_checksums(args),
        validate_schema=not args.skip_schema_validation,
    )


def _run_qc(args: argparse.Namespace) -> None:
    qc_hfx(
        metadata_json=args.metadata_json,
        write_metadata=args.write_report,
        index_row=args.index_row,
        topk=args.topk,
        fetch_options=_fetch_options(args),
    )


def _run_inspect(args: argparse.Namespace) -> None:
    inspect_any(args.path)


def _run_build(args: argparse.Namespace) -> None:
    logging.basicConfig(level=logging.INFO)
    hash_alg = None if args.hash == "none" else args.hash
    result = build_hfx_from_folder(
        input_folder=args.input_folder,
        output_name=args.name,
        output_dir=args.out,
        write_manifest=not args.no_manifest,
        hash_alg=hash_alg,
        auto_update_frequency_location=not args.no_auto_update_location,
        remote_checksums=_remote_checksums(args),
        validate_schema=not args.skip_schema_validation,
    )
    if not result["success"]:
        raise SystemExit(f"Build failed: {result.get('error', 'validation errors')}")


def _add_fetch_command_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("url", help="http(s) URL of a frequency file")
    _add_fetch_arguments(parser)
    parser.add_argument("--sha256", default=None, help="Expected SHA-256; fail on mismatch")
    parser.add_argument("--md5", default=None, help="Expected MD5; fail on mismatch")
    parser.add_argument("--bytes", type=int, default=None, help="Expected size; fail on mismatch")


def _run_fetch(args: argparse.Namespace) -> None:
    options = _fetch_options(
        args, expected_sha256=args.sha256, expected_md5=args.md5, expected_bytes=args.bytes
    )
    try:
        path = fetch_remote(args.url, options)
    except (FetchError, ValueError) as exc:
        raise SystemExit(f"fetch failed: {exc}") from exc
    size, sha256, md5 = file_digests(path)
    print(json.dumps({"path": str(path), "bytes": size, "sha256": sha256, "md5": md5}, indent=2))


def _add_release_qc_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("source_dir", type=Path, help="Directory holding the original data files")
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        required=True,
        help=(
            "Release config JSON. Note: expected_fields is the number of colon-separated "
            "fields per allele name (A*01:01 = 2), not the number of loci"
        ),
    )
    parser.add_argument("-o", "--out", type=Path, required=True, help="Output directory")
    parser.add_argument(
        "--top-k", type=int, nargs="+", default=list(TOP_K_DEFAULT), help="Top-K cutoffs"
    )
    parser.add_argument(
        "--tmp-dir",
        type=Path,
        default=None,
        help="Directory for temporary files (duplicate check); default is the system temp dir",
    )
    parser.add_argument(
        "--fail-on",
        choices=["error", "warning", "never"],
        default="error",
        help="Exit non-zero when an issue of this level (or worse) is found",
    )


def _run_release_qc(args: argparse.Namespace) -> None:
    config = ReleaseConfig.load(args.config)
    result = run_release(args.source_dir, config, args.top_k, args.tmp_dir)
    for path in write_outputs(result, args.out):
        print(f"Wrote: {path}")
    s = result["summary"]
    print(
        f"{s['files']} files, {s['populations']} populations: "
        f"{s['errors']} errors, {s['warnings']} warnings"
    )
    if (args.fail_on == "error" and s["errors"]) or (
        args.fail_on == "warning" and (s["errors"] or s["warnings"])
    ):
        raise SystemExit(1)


def _add_prepare_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "config",
        type=Path,
        help=(
            "Release preparation JSON (see docs/prepare-release.md). Note: qc.expected_fields "
            "is the number of colon-separated fields per allele name (A*01:01 = 2), "
            "not the number of loci"
        ),
    )
    parser.add_argument("source_dir", type=Path, help="Directory holding the source data files")
    parser.add_argument("-o", "--out", type=Path, required=True, help="Release directory to create")
    parser.add_argument("--work-dir", type=Path, required=True, help="Where full QC reports go")
    parser.add_argument("--tmp-dir", type=Path, default=None, help="Temporary files")
    parser.add_argument(
        "--docs-only",
        action="store_true",
        help="Only re-render README.md and data-dictionary.md from an earlier run",
    )


def _run_prepare(args: argparse.Namespace) -> None:
    spec = json.loads(args.config.read_text(encoding="utf-8"))
    if args.docs_only:
        try:
            refresh_documents(spec, args.out, args.work_dir, args.config.parent)
        except PrepareError as exc:
            raise SystemExit(f"prepare failed: {exc}") from exc
        print(f"Rewrote README.md and data-dictionary.md in {args.out}")
        return
    try:
        out = prepare_release(
            spec,
            args.source_dir,
            args.out,
            args.work_dir,
            base_dir=args.config.parent,
            tmp_dir=args.tmp_dir,
            progress=lambda m: print(m, flush=True),
        )
    except PrepareError as exc:
        raise SystemExit(f"prepare failed: {exc}") from exc
    s = out["result"]["summary"]
    print(
        f"Prepared {s['files']} files in {args.out}: {s['errors']} errors, {s['warnings']} warnings"
    )
    if s["errors"]:
        raise SystemExit(1)


def _add_build_release_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("config", type=Path, help="Release HFX build config JSON")
    parser.add_argument("--manifest", type=Path, required=True, help="hfx-zenodo release manifest")
    parser.add_argument("--qc", type=Path, required=True, help="qc.json from the release QC")
    parser.add_argument("-o", "--out", type=Path, required=True, help="Output directory")
    parser.add_argument(
        "--sidecar", type=Path, default=None, help="Sidecar path (default: OUT/sidecar.json)"
    )


def _run_build_release(args: argparse.Namespace) -> None:
    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    qc = json.loads(args.qc.read_text(encoding="utf-8"))
    pops = read_populations(args.config.parent / cfg["populations_csv"])
    try:
        sidecar = build_release_hfx(cfg, manifest, qc, pops, args.out)
    except ReleaseHfxError as exc:
        raise SystemExit(f"build failed: {exc}") from exc
    path = args.sidecar or args.out / "sidecar.json"
    path.write_text(json.dumps(sidecar, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Wrote {len(sidecar['entries'])} HFX files to {args.out} and {path}")


def _add_verify_release_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("hfx_dir", type=Path, help="Directory with the .hfx files")
    parser.add_argument("--sidecar", type=Path, default=None, help="Catalog sidecar JSON")
    parser.add_argument("--deep", action="store_true", help="Also parse each data file")
    parser.add_argument("--only", nargs="+", default=None, help="Verify only these .hfx names")
    _add_fetch_arguments(parser)


def _run_verify_release(args: argparse.Namespace) -> None:
    sidecar = json.loads(args.sidecar.read_text(encoding="utf-8")) if args.sidecar else None
    results = verify_release_dir(
        args.hfx_dir,
        _fetch_options(args),
        sidecar,
        deep=args.deep,
        only=set(args.only) if args.only else None,
    )
    bad = 0
    for name, problems in results.items():
        print(f"{'OK  ' if not problems else 'FAIL'} {name}")
        for p in problems:
            print(f"     {p}")
        bad += bool(problems)
    print(f"{len(results) - bad} of {len(results)} verified")
    if bad or not results:
        raise SystemExit(1)


def _run_reduce(args: argparse.Namespace) -> None:
    hash_alg = None if args.hash == "none" else args.hash
    try:
        result = reduce_loci_hfx(
            input_path=args.input,
            selected_loci=args.loci,
            output_path=args.out,
            write_manifest=not args.no_manifest,
            hash_alg=hash_alg,
            tolerance=args.tolerance,
            fetch_options=_fetch_options(args),
        )
    except FetchError as exc:
        raise SystemExit(f"reduce failed: {exc}") from exc
    if result["source"] != args.input.name:
        state = "checksum verified" if result["source_checksum_verified"] else "NO CHECKSUM"
        print(f"Source data: {result['source']} ({state})")
    print(
        f"Reduced {result['source_loci']} -> {result['selected_loci']}: "
        f"{result['n_input_haplotypes']} -> {result['n_output_haplotypes']} haplotypes "
        f"(storage={result['storage']}, "
        f"freq conservation error {result['frequency_conservation_error']:.3g})"
    )
    for w in result["license_warnings"]:
        print(f"license warning: {w}", file=sys.stderr)
    print(f"Wrote: {result['output_path']}")


def _run_license(args: argparse.Namespace) -> None:
    from .io import read_hfx_bundle

    md = read_hfx_bundle(args.input).metadata
    external = {"zenodo": args.zenodo_license} if args.zenodo_license else None
    findings = check_license(md, external=external)
    print(format_report(md, findings))


def pack_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-pack`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-pack", description="Build a bundled .hfx archive from metadata.json"
    )
    _add_pack_arguments(parser)
    _run_pack(parser.parse_args(argv))


def qc_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-qc`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-qc", description="Compute QC stats from an HFX submission JSON"
    )
    _add_qc_arguments(parser)
    _run_qc(parser.parse_args(argv))


def inspect_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-inspect`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-inspect", description="Inspect metadata.json or a bundled .hfx"
    )
    _add_inspect_arguments(parser)
    _run_inspect(parser.parse_args(argv))


def build_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-build`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-build", description="Build an HFX bundle from a folder"
    )
    _add_build_arguments(parser)
    _run_build(parser.parse_args(argv))


def fetch_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-fetch`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-fetch",
        description="Download a remote frequency file into the cache and print its checksums",
    )
    _add_fetch_command_arguments(parser)
    _run_fetch(parser.parse_args(argv))


def release_qc_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-release-qc`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-release-qc",
        description=(
            "Inventory and QC original frequency files (read-only, no network). Writes "
            "inventory.json/csv, qc.json, qc-summary.csv, qc-report.md and SHA256SUMS."
        ),
    )
    _add_release_qc_arguments(parser)
    _run_release_qc(parser.parse_args(argv))


def prepare_release_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-prepare-release`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-prepare-release",
        description=(
            "Build a release directory: optionally drop columns (verified, sources untouched), "
            "run QC, and write README, data dictionary, inventory and checksums. Local only."
        ),
    )
    _add_prepare_arguments(parser)
    _run_prepare(parser.parse_args(argv))


def build_release_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-build-release`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-build-release",
        description="Build lightweight HFX files for a published release, plus the catalog sidecar",
    )
    _add_build_release_arguments(parser)
    _run_build_release(parser.parse_args(argv))


def verify_release_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-verify-release`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-verify-release",
        description=(
            "Validate HFX files against the schema and check that each referenced data file "
            "is reachable and matches its archived checksum"
        ),
    )
    _add_verify_release_arguments(parser)
    _run_verify_release(parser.parse_args(argv))


def reduce_main(argv: Sequence[str] | None = None) -> None:
    """Run the standalone ``hfx-reduce-loci`` command."""
    parser = argparse.ArgumentParser(
        prog="hfx-reduce-loci",
        description="Project an HFX to a subset of loci by marginalizing out omitted loci",
    )
    _add_reduce_arguments(parser)
    _run_reduce(parser.parse_args(argv))


def main(argv: Sequence[str] | None = None) -> None:
    """Run the subcommand-based interface used by direct Python callers."""
    parser = argparse.ArgumentParser(prog="hfx-tools")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pack = sub.add_parser("pack", help="Build a bundled .hfx archive (zip) from metadata.json")
    _add_pack_arguments(p_pack)
    p_pack.set_defaults(handler=_run_pack)

    p_qc = sub.add_parser("qc", help="Compute QC stats from an HFX submission JSON")
    _add_qc_arguments(p_qc)
    p_qc.set_defaults(handler=_run_qc)

    p_ins = sub.add_parser("inspect", help="Inspect metadata.json or a bundled .hfx")
    _add_inspect_arguments(p_ins)
    p_ins.set_defaults(handler=_run_inspect)

    p_build = sub.add_parser("build", help="Build an HFX bundle from a folder")
    _add_build_arguments(p_build)
    p_build.set_defaults(handler=_run_build)

    p_fetch = sub.add_parser(
        "fetch", help="Download a remote frequency file into the cache and print its checksums"
    )
    _add_fetch_command_arguments(p_fetch)
    p_fetch.set_defaults(handler=_run_fetch)

    p_rqc = sub.add_parser(
        "release-qc", help="Inventory and QC original frequency files (read-only, no network)"
    )
    _add_release_qc_arguments(p_rqc)
    p_rqc.set_defaults(handler=_run_release_qc)

    p_prep = sub.add_parser(
        "prepare-release", help="Build a release directory with documentation and checksums"
    )
    _add_prepare_arguments(p_prep)
    p_prep.set_defaults(handler=_run_prepare)

    p_brel = sub.add_parser("build-release", help="Build HFX files for a published release")
    _add_build_release_arguments(p_brel)
    p_brel.set_defaults(handler=_run_build_release)

    p_vrel = sub.add_parser("verify-release", help="Verify HFX files and their remote data")
    _add_verify_release_arguments(p_vrel)
    p_vrel.set_defaults(handler=_run_verify_release)

    p_reduce = sub.add_parser(
        "reduce-loci",
        help="Project an HFX to a subset of loci by marginalizing out omitted loci",
    )
    _add_reduce_arguments(p_reduce)
    p_reduce.set_defaults(handler=_run_reduce)

    p_lic = sub.add_parser("license", help="Report the dataset license and licensing warnings")
    p_lic.add_argument("input", type=Path, help=".hfx bundle or metadata JSON")
    p_lic.add_argument("--zenodo-license", default=None, help="License id shown on Zenodo")
    p_lic.set_defaults(handler=_run_license)

    args = parser.parse_args(argv)
    args.handler(args)


if __name__ == "__main__":
    main()
