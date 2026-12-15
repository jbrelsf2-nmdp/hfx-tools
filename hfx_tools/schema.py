"""Validation of complete HFX documents against the version-specific JSON Schema.

The schemas under ``hfx_tools/schemas`` are copies of the files published in the
HFX specification repository (see ``schemas/README.md`` for the source commit).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

from jsonschema.validators import validator_for

SUPPORTED_VERSIONS = ("0.1.0", "0.1.1", "0.2.0")


@dataclass(frozen=True)
class SchemaIssue:
    """One schema violation, located by a JSON path such as ``metadata.producer.email``."""

    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.path or '<document>'}: {self.message}"


@cache
def load_schema(version: str) -> dict[str, Any]:
    """Return the vendored schema for an HFX ``version`` string.

    Raises:
        ValueError: the version is not supported by this release of hfx-tools.
    """
    if version not in SUPPORTED_VERSIONS:
        raise ValueError(
            f"Unsupported HFX version {version!r}; supported: {', '.join(SUPPORTED_VERSIONS)}"
        )
    text = (resources.files("hfx_tools") / "schemas" / f"hfx_{version}.schema.json").read_text(
        encoding="utf-8"
    )
    return json.loads(text)


def _format_path(parts: Any) -> str:
    out = ""
    for part in parts:
        out += f"[{part}]" if isinstance(part, int) else f".{part}"
    return out.lstrip(".")


def validate_document(hfx_obj: Any, version: str | None = None) -> list[SchemaIssue]:
    """Validate an HFX document and return every violation found (empty if valid).

    Args:
        hfx_obj: The parsed HFX JSON document, including the top-level ``version``.
        version: Schema version to use. Defaults to the document's own ``version``.
    """
    if not isinstance(hfx_obj, dict):
        return [SchemaIssue("", "HFX document must be a JSON object")]
    version = version or hfx_obj.get("version")
    if not isinstance(version, str):
        return [SchemaIssue("version", "missing or non-string top-level 'version'")]
    try:
        schema = load_schema(version)
    except ValueError as exc:
        return [SchemaIssue("version", str(exc))]

    validator_cls = validator_for(schema)
    validator = validator_cls(schema, format_checker=validator_cls.FORMAT_CHECKER)
    issues = [
        SchemaIssue(_format_path(err.absolute_path), err.message)
        for err in sorted(
            validator.iter_errors(hfx_obj), key=lambda e: list(map(str, e.absolute_path))
        )
    ]
    return issues


def assert_valid_document(hfx_obj: Any, version: str | None = None) -> None:
    """Raise ``ValueError`` listing every schema violation if the document is invalid."""
    issues = validate_document(hfx_obj, version)
    if issues:
        shown = "; ".join(str(i) for i in issues[:10])
        more = f" (+{len(issues) - 10} more)" if len(issues) > 10 else ""
        raise ValueError(f"HFX document does not conform to the schema: {shown}{more}")
