"""Stable Python API for validation, QC and Zenodo publication.

This is the supported entry point for programs that embed hfx-tools (for example HFX Submit).
Everything in ``__all__`` follows these rules, and a change to them is a breaking change:

* Functions take paths and plain dicts and return plain dicts or small dataclasses with a
  ``to_dict()`` method. Nothing prints, reads environment variables, or exits the process.
* Secrets are arguments. A Zenodo token is passed in by the caller, never read from the
  environment, and never appears in a return value, state dict, error message or ``repr``.
* Expected failures raise :class:`ConfigError` (bad input) or :class:`ZenodoError` (the
  workflow cannot safely continue). Problems found *in the data* are reported in the result.
* Publishing needs the approval fingerprint of exactly what was reviewed, as in the CLI.
  This module adds no way to skip it.
* ``API_VERSION`` changes only on a breaking change to this module.

Everything outside ``hfx_tools.api`` (other modules, private names) may change without notice.
See ``docs/python-api.md``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import zenodo as _z
from .detect import (
    DetectionReport,
    DetectorConfig,
    Finding,
    detect_individual_level_data_file,
    detect_individual_level_data_in_rows,
)
from .io import load_frequency_rows, read_hfx_json
from .qc import compute_qc
from .release_formats import (
    FORMAT_KINDS,
    FormatIssue,
    assert_valid_release_document,
    validate_release_document,
    validate_release_file,
)
from .release_qc import TOP_K_DEFAULT, ReleaseConfig, run_release
from .remote import FetchOptions
from .schema import SchemaIssue
from .schema import validate_document as _validate_schema
from .submission_manifest import build_submission_manifest
from .validators import ValidationFramework
from .zenodo import ConfigError, ZenodoError

API_VERSION = 1

__all__ = [
    "API_VERSION",
    "FORMAT_KINDS",
    "ConfigError",
    "DetectionReport",
    "DetectorConfig",
    "Finding",
    "FormatIssue",
    "SchemaIssue",
    "ValidationIssue",
    "ValidationReport",
    "ZenodoError",
    "ZenodoRelease",
    "assert_valid_release_document",
    "build_submission_manifest",
    "detect_individual_level_data",
    "detect_individual_level_data_in_rows",
    "qc_hfx",
    "qc_release",
    "validate_hfx",
    "validate_hfx_document",
    "validate_release_document",
    "validate_release_file",
]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ValidationIssue:
    """One validator outcome. ``level`` is ``error``, ``warning`` or ``info``."""

    validator: str
    level: str
    passed: bool
    message: str


@dataclass
class ValidationReport:
    """Result of :func:`validate_hfx`. ``ok`` is False when any error-level check failed."""

    ok: bool
    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "error" and not i.passed]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "warning" and not i.passed]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "summary": {"errors": len(self.errors), "warnings": len(self.warnings)},
            "issues": [vars(i).copy() for i in self.issues],
        }


def validate_hfx(metadata_json: Path, data_folder: Path | None = None) -> ValidationReport:
    """Run every built-in validator on an HFX metadata file.

    Args:
        metadata_json: Path to the HFX JSON document.
        data_folder: Where relative data files are resolved. Defaults to the file's folder.

    Raises:
        ConfigError: the file cannot be read or is not JSON.
    """
    metadata_json = Path(metadata_json)
    try:
        doc = read_hfx_json(metadata_json)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Cannot read HFX metadata {metadata_json.name}: {exc}") from exc
    framework = ValidationFramework()
    results = framework.validate(metadata_json, doc, Path(data_folder or metadata_json.parent))
    return ValidationReport(
        ok=not framework.has_errors(results),
        issues=[ValidationIssue(r.validator_name, r.level, r.passed, r.message) for r in results],
    )


def validate_hfx_document(doc: Any, version: str | None = None) -> list[SchemaIssue]:
    """Validate an in-memory HFX document against the JSON Schema. Empty list means valid."""
    return _validate_schema(doc, version)


def detect_individual_level_data(
    metadata_json: Path,
    config: DetectorConfig | None = None,
    fetch_options: FetchOptions | None = None,
) -> DetectionReport:
    """Check an HFX file for signs of individual-level genetic data (hfx-submit ADR 0011).

    Runs the schema check, column-name heuristics and cardinality heuristics. Returns a
    :class:`DetectionReport`: ``flagged`` (any finding), ``rejected`` (a finding asks for
    rejection) and ``findings``, each with a stable ``code`` and a human ``reason``. An empty
    report does not prove the data is clean; the attestation and curator review still apply.

    Raises:
        ConfigError: the metadata file cannot be read or is not JSON.
    """
    try:
        return detect_individual_level_data_file(Path(metadata_json), config, fetch_options)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Cannot read HFX metadata {Path(metadata_json).name}: {exc}") from exc


# ---------------------------------------------------------------------------
# QC
# ---------------------------------------------------------------------------


def qc_hfx(
    metadata_json: Path,
    top_k: Sequence[int] = (10, 100, 1000),
    fetch_options: FetchOptions | None = None,
) -> dict[str, Any]:
    """Compute QC statistics for one HFX document and return them. Writes nothing."""
    metadata_json = Path(metadata_json)
    doc = read_hfx_json(metadata_json)
    rows = load_frequency_rows(metadata_json, doc, fetch_options)
    return compute_qc(rows, topk=list(top_k))


def qc_release(
    source_dir: Path,
    config: Mapping[str, Any] | ReleaseConfig,
    top_k: Sequence[int] = TOP_K_DEFAULT,
    tmp_dir: Path | None = None,
) -> dict[str, Any]:
    """Run release QC over the files in ``source_dir`` (streaming; sources are only read).

    ``config`` is a ``release-qc-config`` dict (see :func:`validate_release_document`) or a
    :class:`ReleaseConfig`. Returns the report dict, including ``summary`` and ``issues``.

    Raises:
        ConfigError: the config does not match the ``release-qc-config`` schema.
    """
    if not isinstance(config, ReleaseConfig):
        issues = validate_release_document("release-qc-config", config)
        if issues:
            raise ConfigError("Invalid release QC config: " + "; ".join(map(str, issues[:10])))
        config = ReleaseConfig.from_dict(dict(config))
    return run_release(Path(source_dir), config, top_k=top_k, tmp_dir=tmp_dir)


# ---------------------------------------------------------------------------
# Zenodo
# ---------------------------------------------------------------------------


class ZenodoRelease:
    """One release on one Zenodo target, driven step by step.

    The steps mirror ``hfx-zenodo``: :meth:`plan` (offline), :meth:`draft`, :meth:`upload`,
    :meth:`verify`, :meth:`publish`, :meth:`community_status`, :meth:`manifest`,
    :meth:`new_version`. :meth:`publish` is irreversible and needs the fingerprint that
    :meth:`plan` returns for exactly this release, target, metadata and files.

    Args:
        spec: A ``zenodo-release`` dict (or a parsed ``ReleaseSpec``).
        files_dir: Folder the release's ``files`` are relative to. Needed for every step that
            touches file content (everything except the metadata-only calls).
        target: ``"sandbox"`` or ``"production"``. There is no default. Use ``api_base`` for
            another Zenodo-compatible server.
        token: Zenodo access token. Required except for :meth:`plan`.
        api_base: Explicit ``https://`` API base, instead of ``target``.
        state: The resumable state from an earlier run (a plain JSON-safe dict, no secrets).
            Mutated in place and available as :attr:`state`.
        on_state_change: Called with the state dict after every step that changes it, so the
            caller can persist it. Persist it before relying on a resumed run.
        opener: A ``urllib``-style opener, for tests. Defaults to real HTTP.
    """

    def __init__(
        self,
        spec: Mapping[str, Any] | _z.ReleaseSpec,
        files_dir: Path,
        *,
        target: str | None = None,
        token: str | None = None,
        api_base: str | None = None,
        state: dict[str, Any] | None = None,
        on_state_change: Callable[[dict[str, Any]], None] | None = None,
        opener: _z.Opener | None = None,
    ):
        self.spec = spec if isinstance(spec, _z.ReleaseSpec) else _z.parse_spec(spec)
        # token_env is unused: the caller supplies the token. A custom api_base needs a name.
        self.label, self.api_base, _ = _z.resolve_target(
            target, api_base, "UNUSED" if api_base else None
        )
        self.files_dir = Path(files_dir)
        self._token = token
        self._opener = opener
        self._on_change = on_state_change
        if state is None:
            state = {"schema": _z.STATE_SCHEMA, "release_id": self.spec.release_id,
                     "api_base": self.api_base}  # fmt: skip
        elif (
            state.get("api_base") not in (None, self.api_base)
            or state.get("release_id") not in (None, self.spec.release_id)
        ):
            raise ZenodoError("The state belongs to a different release or target")
        else:
            state.setdefault("api_base", self.api_base)
            state.setdefault("release_id", self.spec.release_id)
        self.state = state
        self._local: list[_z.LocalFile] | None = None
        self._client: _z.ZenodoClient | None = None

    def __repr__(self) -> str:
        return f"ZenodoRelease(release_id={self.spec.release_id!r}, target={self.label!r})"

    # -- internals -----------------------------------------------------------------------

    @property
    def local_files(self) -> list[_z.LocalFile]:
        if self._local is None:
            self._local = _z.inventory_files(self.spec, self.files_dir)
        return self._local

    def _zenodo(self) -> _z.ZenodoClient:
        if self._client is None:
            if not self._token:
                raise ConfigError("A Zenodo token is required for this step")
            self._client = _z.ZenodoClient(self.api_base, self._token, opener=self._opener)
        return self._client

    def _changed(self) -> None:
        if self._on_change:
            self._on_change(self.state)

    # -- steps ---------------------------------------------------------------------------

    def fingerprint(self) -> str:
        """Approval fingerprint for exactly this target, metadata and file content."""
        return _z.fingerprint(self.api_base, self.spec, self.local_files)

    def plan(self) -> dict[str, Any]:
        """Offline dry run: hash the files and return what would be published."""
        files = self.local_files
        return {
            "release_id": self.spec.release_id,
            "target": self.label,
            "api_base": self.api_base,
            "community": self.spec.community,
            "metadata": self.spec.metadata,
            "files": [{"name": f.name, "bytes": f.size, "sha256": f.sha256} for f in files],
            "total_bytes": sum(f.size for f in files),
            "limits": self.spec.limits,
            "fingerprint": self.fingerprint(),
        }

    def draft(
        self, adopt_id: int | None = None, allow_duplicate_title: bool = False
    ) -> dict[str, Any]:
        """Create the private draft (or reuse the one in the state) and set its metadata."""
        try:
            dep = _z.ensure_draft(
                self._zenodo(), self.spec, self.state, adopt_id, allow_duplicate_title
            )
        finally:
            self._changed()
        return dep

    def upload(
        self, prune: bool = False, report: Callable[[str], None] = lambda _: None
    ) -> None:
        """Upload missing or changed files to the draft. Safe to repeat after an interruption."""
        if not self.state.get("deposition_id"):
            raise ZenodoError("No draft yet. Call draft() first.")
        try:
            _z.upload_files(self._zenodo(), self.state, self.local_files, prune, report)
        finally:
            self._changed()

    def verify(self) -> list[str]:
        """Compare the draft with the local files and the config. Empty list means ready."""
        client = self._zenodo()
        return _z.verify_draft(client, self.state, self.local_files) + _z.check_draft_metadata(
            client, self.state, self.spec
        )

    def publish(self, approval: str | None) -> dict[str, Any]:
        """Publish the draft. Public and irreversible. ``approval`` must equal :meth:`plan`'s
        fingerprint, otherwise :class:`ZenodoError` is raised and nothing is sent."""
        try:
            return _z.publish(self._zenodo(), self.spec, self.state, self.local_files, approval)
        finally:
            self._changed()

    def community_status(self) -> dict[str, Any]:
        try:
            return _z.community_status(self._zenodo(), self.spec, self.state)
        finally:
            self._changed()

    def accept_community_request(self, request_id: str, approval: str | None) -> dict[str, Any]:
        """Curator step. ``approval`` must equal ``request_id``."""
        return _z.accept_community_request(self._zenodo(), self.state, request_id, approval)

    def manifest(self) -> dict[str, Any]:
        """The ``release-manifest`` of the published record, as reported by Zenodo."""
        return _z.build_manifest(self._zenodo(), self.spec, self.state, self.label)

    def new_version(self) -> dict[str, Any]:
        """Start a new-version draft of the published record. Never implicit."""
        try:
            return _z.new_version(self._zenodo(), self.state)
        finally:
            self._changed()
