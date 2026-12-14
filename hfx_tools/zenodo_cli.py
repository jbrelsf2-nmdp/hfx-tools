"""Command line interface for the Zenodo publication workflow (``hfx-zenodo``).

Which commands contact Zenodo, upload data, or publish:

=================  =========  ========  =========================================
command            network    uploads   effect
=================  =========  ========  =========================================
plan               no         no        local checks only (the dry run)
draft              yes        no        creates or updates a private draft
upload             yes        yes       uploads files to the private draft
verify             yes        no        compares draft files with local files
review             yes        no        prints the fingerprint to approve
publish            yes        no        PUBLIC AND IRREVERSIBLE: mints the DOI
community-status   yes        no        reads the community review status
community-accept   yes        no        accepts into a community (curators only)
manifest           yes        no        writes the release manifest
new-version        yes        no        creates a new-version draft
status             yes        no        reads the draft or record state
run                yes        yes       draft, upload, verify, review (stops there)
=================  =========  ========  =========================================
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import zenodo as z

WORKFLOW = [
    ("plan", "local", "Validate the config and hash the files. Nothing leaves this machine."),
    ("draft", "contacts Zenodo", "Create a private draft and set its metadata. Reserves a DOI."),
    ("upload", "uploads data", "Upload files to the private draft. Safe to repeat."),
    ("verify", "contacts Zenodo", "Compare Zenodo's checksums with the local files."),
    ("review", "contacts Zenodo", "Print the fingerprint a person must approve."),
    (
        "publish",
        "PUBLIC, IRREVERSIBLE",
        "Make the record public and mint the DOI (needs --approve).",
    ),
    ("community-status", "contacts Zenodo", "Check whether the community has accepted it."),
    ("community-accept", "changes the community", "Curators only (needs --approve-accept)."),
    ("manifest", "contacts Zenodo", "Write the authoritative release manifest."),
]


class Context:
    def __init__(self, args: argparse.Namespace, need_files: bool, opener: Any = None):
        self.args = args
        self.spec = z.load_spec(args.config)
        self.label, self.api_base, self.token_env = z.resolve_target(
            args.target, args.api_base, args.token_env
        )
        self.files_dir = Path(args.files_dir) if args.files_dir else Path(args.config).parent
        self.state_file = z.state_path(self.spec, self.label, Path(args.state_dir))
        self.state = z.load_state(self.state_file, self.api_base, self.spec.release_id)
        self.local = z.inventory_files(self.spec, self.files_dir) if need_files else []
        self._opener = opener

    def client(self) -> z.ZenodoClient:
        return z.ZenodoClient(
            self.api_base,
            z.token_from_env(self.token_env),
            opener=self._opener,
            timeout=self.args.timeout,
            retries=self.args.retries,
        )

    def save(self) -> None:
        z.save_state(self.state_file, self.state)

    @property
    def fingerprint(self) -> str:
        return z.fingerprint(self.api_base, self.spec, self.local)


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("config", type=Path, help="Release JSON file")
    p.add_argument("--target", choices=sorted(z.TARGETS), help="sandbox or production (no default)")
    p.add_argument("--api-base", help="Custom https API base (use with --token-env)")
    p.add_argument("--token-env", help="Environment variable that holds the API token")
    p.add_argument("--files-dir", type=Path, help="Directory with the files (default: config dir)")
    p.add_argument("--state-dir", type=Path, default=Path("."), help="Where .hfx-zenodo/ is kept")
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("--retries", type=int, default=3)


def cmd_plan(ctx: Context) -> int:
    total = sum(f.size for f in ctx.local)
    out = {
        "release_id": ctx.spec.release_id,
        "target": ctx.label,
        "api_base": ctx.api_base,
        "token_env": ctx.token_env,
        "community": ctx.spec.community,
        "title": ctx.spec.metadata["title"],
        "version": ctx.spec.metadata["version"],
        "license": ctx.spec.metadata["license"],
        "creators": [c["name"] for c in ctx.spec.metadata["creators"]],
        "files": [{"name": f.name, "bytes": f.size, "sha256": f.sha256} for f in ctx.local],
        "total_bytes": total,
        "limits": ctx.spec.limits,
        "fingerprint": ctx.fingerprint,
        "workflow": [{"step": s, "effect": e, "what": w} for s, e, w in WORKFLOW],
    }
    if ctx.args.json:
        print(json.dumps(out, indent=2))
        return 0
    print(f"Release {out['release_id']} -> {ctx.label} ({ctx.api_base})")
    print(f"Title: {out['title']}  Version: {out['version']}  License: {out['license']}")
    print(f"Community: {out['community'] or 'none'}")
    print(f"{len(ctx.local)} files, {total:,} bytes (limits {ctx.spec.limits['max_files']} files, "
          f"{ctx.spec.limits['max_bytes']:,} bytes)")  # fmt: skip
    for f in ctx.local:
        print(f"  {f.name}  {f.size:,}  {f.sha256[:16]}...")
    print(f"Fingerprint: {ctx.fingerprint}")
    print("Workflow:")
    for step, effect, what in WORKFLOW:
        print(f"  {step:<17} [{effect}] {what}")
    print("Dry run only: nothing was sent to Zenodo.")
    return 0


def cmd_draft(ctx: Context) -> int:
    client = ctx.client()
    try:
        dep = z.ensure_draft(
            client, ctx.spec, ctx.state, ctx.args.adopt, ctx.args.allow_duplicate_title
        )
    finally:
        ctx.save()
    print(f"Draft {dep['id']} ready. Reserved DOI: {ctx.state.get('reserved_doi')}", flush=True)
    return 0


def cmd_upload(ctx: Context) -> int:
    if not ctx.state.get("deposition_id"):
        raise z.ZenodoError("No draft yet. Run 'draft' first.")
    try:
        z.upload_files(
            ctx.client(),
            ctx.state,
            ctx.local,
            ctx.args.prune,
            lambda m: print(f"  {m}", flush=True),
        )
    finally:
        ctx.save()
    return 0


def cmd_verify(ctx: Context) -> int:
    client = ctx.client()
    problems = z.verify_draft(client, ctx.state, ctx.local) + z.check_draft_metadata(
        client, ctx.state, ctx.spec
    )
    for p in problems:
        print(f"PROBLEM: {p}")
    print("Draft matches the release." if not problems else f"{len(problems)} problem(s).")
    return 1 if problems else 0


def cmd_review(ctx: Context) -> int:
    rc = cmd_verify(ctx)
    if rc:
        return rc
    print(f"\nRelease: {ctx.spec.metadata['title']} (version {ctx.spec.metadata['version']})")
    print(f"Target: {ctx.label}   Community: {ctx.spec.community or 'none'}")
    print(f"Reserved DOI: {ctx.state.get('reserved_doi')}")
    print(f"Files: {len(ctx.local)}, {sum(f.size for f in ctx.local):,} bytes")
    print("\nPublishing makes the record PUBLIC and mints the DOI immediately, before any "
          "community accepts it. It cannot be undone.")  # fmt: skip
    print(f"To approve exactly this release: --approve {ctx.fingerprint}")
    return 0


def cmd_publish(ctx: Context) -> int:
    try:
        dep = z.publish(ctx.client(), ctx.spec, ctx.state, ctx.local, ctx.args.approve)
    finally:
        ctx.save()
    print(f"Published. DOI: {ctx.state.get('doi') or dep.get('doi')}")
    if ctx.state.get("doi_matches_reserved") is False:
        reserved = ctx.state.get("reserved_doi")
        print(f"Note: the DOI differs from the one reserved at draft time ({reserved}).")
    if ctx.spec.community:
        print(f"Community '{ctx.spec.community}' must still accept it: run community-status.")
    return 0


def cmd_community_status(ctx: Context) -> int:
    client = ctx.client()
    try:
        status = z.community_status(client, ctx.spec, ctx.state)
    finally:
        ctx.save()
    print(json.dumps(status, indent=2))
    if ctx.args.require_complete and not status.get("complete"):
        return 2
    return 0


def cmd_community_accept(ctx: Context) -> int:
    if not ctx.state.get("record_id"):
        raise z.ZenodoError("The release is not published yet")
    client = ctx.client()
    req = ctx.state.get("request_id") or (
        z.find_inclusion_request(client, ctx.state["record_id"]) or {}
    ).get("id")
    if not req:
        raise z.ZenodoError("No community inclusion request found for this record")
    body = z.accept_community_request(client, ctx.state, req, ctx.args.approve_accept)
    print(f"Request {req}: {body.get('status')}")
    return 0


def cmd_manifest(ctx: Context) -> int:
    manifest = z.build_manifest(ctx.client(), ctx.spec, ctx.state, ctx.label)
    out = Path(ctx.args.out)
    out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out}")
    return (
        0
        if manifest["community_complete"] and all(f["matches_local"] for f in manifest["files"])
        else 2
    )


def cmd_new_version(ctx: Context) -> int:
    try:
        body = z.new_version(ctx.client(), ctx.state)
    finally:
        ctx.save()
    print(f"New-version draft: {ctx.state['deposition_id']}")
    del body
    return 0


def cmd_status(ctx: Context) -> int:
    client = ctx.client()
    dep_id = ctx.state.get("deposition_id")
    out: dict[str, Any] = {
        "state_file": ctx.state_file.name,
        **{k: v for k, v in ctx.state.items() if k != "files"},
    }
    if dep_id:
        _, dep = client.request("GET", f"/deposit/depositions/{dep_id}")
        out["remote"] = {
            "state": dep.get("state"),
            "submitted": dep.get("submitted"),
            "doi": dep.get("doi"),
        }
    print(json.dumps(out, indent=2))
    return 0


def cmd_run(ctx: Context) -> int:
    """draft -> upload -> verify -> review. Never publishes."""
    for step in (cmd_draft, cmd_upload, cmd_review):
        rc = step(ctx)
        if rc:
            return rc
    return 0


COMMANDS: dict[str, tuple[Callable[[Context], int], bool]] = {
    "plan": (cmd_plan, True),
    "draft": (cmd_draft, False),
    "upload": (cmd_upload, True),
    "verify": (cmd_verify, True),
    "review": (cmd_review, True),
    "publish": (cmd_publish, True),
    "community-status": (cmd_community_status, False),
    "community-accept": (cmd_community_accept, False),
    "manifest": (cmd_manifest, False),
    "new-version": (cmd_new_version, False),
    "status": (cmd_status, False),
    "run": (cmd_run, True),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hfx-zenodo",
        description="Publish frequency data as a Zenodo dataset record.",
        epilog=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in COMMANDS:
        p = sub.add_parser(name, help=dict((s, w) for s, _, w in WORKFLOW).get(name))
        _add_common(p)
        if name == "plan":
            p.add_argument("--json", action="store_true")
        if name in ("draft", "run"):
            p.add_argument("--adopt", type=int, help="Continue with this existing deposition id")
            p.add_argument("--allow-duplicate-title", action="store_true")
        if name in ("upload", "run"):
            p.add_argument(
                "--prune", action="store_true", help="Delete draft files not in the config"
            )
        if name == "publish":
            p.add_argument("--approve", required=True, metavar="FINGERPRINT")
        if name == "community-accept":
            p.add_argument("--approve-accept", required=True, metavar="REQUEST_ID")
        if name == "community-status":
            p.add_argument("--require-complete", action="store_true")
        if name == "manifest":
            p.add_argument("-o", "--out", type=Path, default=Path("release-manifest.json"))
    return parser


def main(argv: Sequence[str] | None = None, opener: Any = None) -> int:
    args = build_parser().parse_args(argv)
    handler, need_files = COMMANDS[args.cmd]
    try:
        return handler(Context(args, need_files, opener))
    except (z.ZenodoError, z.ConfigError) as exc:
        raise SystemExit(f"error: {exc}") from None


def entry() -> None:  # pragma: no cover - console script
    raise SystemExit(main())


if __name__ == "__main__":  # pragma: no cover
    entry()
