"""JSON Schemas and validation for the release configuration and manifest formats.

Four formats, each with a schema under ``hfx_tools/schemas``:

======================  ==============================================  ======================
kind                    what it is                                      read or written by
======================  ==============================================  ======================
``release-qc-config``   how to read a release's frequency files         ``hfx-release-qc``
``zenodo-release``      Zenodo record metadata and the files to upload  ``hfx-zenodo``
``release-manifest``    the published Zenodo record, from Zenodo        ``hfx-zenodo manifest``
``submission-manifest`` one submission's files, checks and publication  ``submission_manifest``
======================  ==============================================  ======================

``validate_release_document`` returns every problem as a :class:`FormatIssue` and never raises
for a bad document. For ``zenodo-release`` it also runs the code-level checks that a schema
cannot express (ORCID check digit, DataCite relation names, safe file paths).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from jsonschema.validators import validator_for

FORMAT_KINDS: dict[str, str] = {
    "release-qc-config": "release-qc-config.schema.json",
    "zenodo-release": "zenodo-release.schema.json",
    "release-manifest": "release-manifest.schema.json",
    "submission-manifest": "submission-manifest.schema.json",
}


@dataclass(frozen=True)
class FormatIssue:
    """One problem in a document, located by a JSON path such as ``metadata.creators[0].name``."""

    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.path or '<document>'}: {self.message}"


@cache
def load_format_schema(kind: str) -> dict[str, Any]:
    """Return the schema for ``kind``. Raises ``ValueError`` for an unknown kind."""
    if kind not in FORMAT_KINDS:
        raise ValueError(f"Unknown format {kind!r}; known: {', '.join(sorted(FORMAT_KINDS))}")
    text = (resources.files("hfx_tools") / "schemas" / FORMAT_KINDS[kind]).read_text(
        encoding="utf-8"
    )
    return json.loads(text)


def _path(parts: Any) -> str:
    out = ""
    for part in parts:
        out += f"[{part}]" if isinstance(part, int) else f".{part}"
    return out.lstrip(".")


def validate_release_document(kind: str, doc: Any) -> list[FormatIssue]:
    """Validate ``doc`` against the schema for ``kind``. Empty list means valid."""
    schema = load_format_schema(kind)
    cls = validator_for(schema)
    validator = cls(schema, format_checker=cls.FORMAT_CHECKER)
    issues = [
        FormatIssue(_path(e.absolute_path), e.message)
        for e in sorted(validator.iter_errors(doc), key=lambda e: list(map(str, e.absolute_path)))
    ]
    if issues or kind != "zenodo-release":
        return issues
    from .zenodo import ConfigError, parse_spec  # deferred: zenodo pulls in urllib machinery

    try:
        parse_spec(doc)
    except ConfigError as exc:
        issues.append(FormatIssue("", str(exc)))
    return issues


def validate_release_file(kind: str, path: Path) -> list[FormatIssue]:
    """Read a JSON file and validate it. An unreadable file is reported as an issue."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [FormatIssue("", f"cannot read {Path(path).name}: {exc}")]
    return validate_release_document(kind, doc)


def assert_valid_release_document(kind: str, doc: Mapping[str, Any]) -> None:
    """Raise ``ValueError`` listing the problems (at most ten) if ``doc`` is invalid."""
    issues = validate_release_document(kind, doc)
    if issues:
        shown = "; ".join(str(i) for i in issues[:10])
        more = f" (+{len(issues) - 10} more)" if len(issues) > 10 else ""
        raise ValueError(f"Invalid {kind}: {shown}{more}")
