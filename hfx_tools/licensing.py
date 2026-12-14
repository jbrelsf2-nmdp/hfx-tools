"""License inspection, preservation and reporting (issue #25).

Implements the HFX-tools behavior recommended by the SIP Open Science and Licensing
Policy (draft, not approved), section 8.3: preserve license information through
transformations, warn about potential conflicts, and never make a legal determination
or change a license.

License checks are kept apart from scientific validation: nothing here is called by
``validate_document`` or QC, and findings are advisory (``warning`` / ``info``), never
errors that block a build.

Everything is offline and works on the metadata dict only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# Policy section 5.1. Canonical SPDX id -> (policy status, NC, ND, SA).
_POLICY: dict[str, tuple[str, bool, bool, bool]] = {
    "CC0-1.0": ("strongly encouraged", False, False, False),
    "CC-BY-4.0": ("preferred default", False, False, False),
    "CC-BY-SA-4.0": ("accepted", False, False, True),
    "CC-BY-NC-4.0": ("accepted with documented restrictions", True, False, False),
    "CC-BY-ND-4.0": ("discouraged but accepted", False, True, False),
    "CC-BY-NC-ND-4.0": ("discouraged but accepted", True, True, False),
}
_CANON = {k.lower(): k for k in _POLICY}
NO_LICENSE = "none"
CUSTOM = "custom"

REVIEW = "Review the license terms or ask the rights holder; this is not a legal determination."

# hfeMethod.parameters names used to carry license provenance (the schema allows no
# extra metadata properties, same approach as reduce.py's derivation parameters).
PARAM_SOURCE_LICENSE = "derivation.sourceLicense"
PARAM_SOURCE_ID = "derivation.sourceLicenseSource"


@dataclass(frozen=True)
class LicenseInfo:
    """The license declared in ``metadata.license``."""

    identifier: str | None  # as written, or None when absent
    name: str | None
    description: str | None

    @property
    def canonical(self) -> str:
        """Canonical SPDX id, ``custom`` for an unlisted id, ``none`` when absent."""
        if not self.identifier:
            return NO_LICENSE if not (self.name or self.description) else CUSTOM
        return _CANON.get(self.identifier.strip().lower(), CUSTOM)

    @property
    def non_commercial(self) -> bool:
        return _POLICY.get(self.canonical, ("", False, False, False))[1]

    @property
    def no_derivatives(self) -> bool:
        return _POLICY.get(self.canonical, ("", False, False, False))[2]

    @property
    def share_alike(self) -> bool:
        return _POLICY.get(self.canonical, ("", False, False, False))[3]

    @property
    def label(self) -> str:
        return self.identifier or self.name or NO_LICENSE


@dataclass(frozen=True)
class Finding:
    level: str  # "warning" or "info"
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.level}: [{self.code}] {self.message}"


def get_license(document_or_metadata: Mapping[str, Any]) -> LicenseInfo:
    """Read the license from an HFX document or its ``metadata`` mapping."""
    md = document_or_metadata.get("metadata", document_or_metadata)
    lic = md.get("license") if isinstance(md, Mapping) else None
    if not isinstance(lic, Mapping):
        return LicenseInfo(None, None, None)
    return LicenseInfo(
        identifier=lic.get("identifier") or None,
        name=lic.get("name") or None,
        description=lic.get("licenseDescription") or None,
    )


def same_license(a: str | None, b: str | None) -> bool:
    """Compare two license identifiers, ignoring case (Zenodo lower-cases SPDX ids)."""
    return bool(a and b) and a.strip().lower() == b.strip().lower()


def check_license(
    document_or_metadata: Mapping[str, Any],
    *,
    external: Mapping[str, str | None] | None = None,
) -> list[Finding]:
    """Advisory findings for one dataset's license.

    ``external`` maps a label (for example ``"zenodo"`` or ``"phycus"``) to the license
    identifier shown there. Policy section 14 asks that every place showing a dataset
    show the same identifier, so a difference is reported.
    """
    info = get_license(document_or_metadata)
    out: list[Finding] = []
    canon = info.canonical

    if canon == NO_LICENSE:
        out.append(
            Finding(
                "warning",
                "no-license",
                "No license declared. A dataset without an explicit license is not eligible "
                "for the SIP curation workflow until this is resolved. " + REVIEW,
            )
        )
    elif canon == CUSTOM:
        out.append(
            Finding(
                "warning",
                "custom-license",
                f"License {info.label!r} is not one of the SPDX ids in the SIP acceptance "
                "list; it needs case-by-case curator review.",
            )
        )
    else:
        if info.identifier != canon:
            out.append(
                Finding(
                    "info",
                    "spdx-case",
                    f"License identifier {info.identifier!r} is not the canonical SPDX "
                    f"spelling {canon!r}.",
                )
            )
        status = _POLICY[canon][0]
        out.append(Finding("info", "policy-status", f"{canon}: {status} under SIP policy 5.1."))
        if info.non_commercial or info.no_derivatives:
            terms = " and ".join(
                t
                for t, on in (
                    ("NonCommercial", info.non_commercial),
                    ("NoDerivatives", info.no_derivatives),
                )
                if on
            )
            out.append(
                Finding(
                    "warning",
                    "restrictive-terms",
                    f"{canon} carries {terms} terms. Describe the data as publicly available "
                    "under this license, not as open or unrestricted data (policy 5.3).",
                )
            )

    for label, value in (external or {}).items():
        if value is None:
            continue
        if info.identifier and not same_license(info.identifier, value):
            out.append(
                Finding(
                    "warning",
                    "license-mismatch",
                    f"HFX license {info.identifier!r} differs from {label} license {value!r}. "
                    "The HFX, Zenodo and PHYCUS entries should show the same identifier.",
                )
            )
    return out


def check_transformation(
    document_or_metadata: Mapping[str, Any], transformation: str, *, redistribute: bool = True
) -> list[Finding]:
    """Findings that apply when ``transformation`` produces a derived resource.

    The result is never relicensed. Section 8.2: private analysis is usually fine, public
    redistribution of adapted data is the higher-risk case.
    """
    info = get_license(document_or_metadata)
    out: list[Finding] = []
    if info.canonical == NO_LICENSE:
        out.append(
            Finding(
                "warning",
                "derived-no-license",
                f"Source for {transformation} has no declared license; the derived file "
                "cannot be assumed to be reusable. " + REVIEW,
            )
        )
    elif info.no_derivatives and redistribute:
        out.append(
            Finding(
                "warning",
                "nd-derivative",
                f"Source is {info.label}; whether {transformation} output may be redistributed "
                "under NoDerivatives is unclear. " + REVIEW,
            )
        )
    elif info.canonical == CUSTOM:
        out.append(
            Finding(
                "warning",
                "derived-custom-license",
                f"Source license {info.label!r} is custom; check whether {transformation} "
                "output may be shared. " + REVIEW,
            )
        )
    elif info.share_alike:
        out.append(
            Finding(
                "info",
                "share-alike",
                f"Source is {info.label}; the derived resource keeps the same license and "
                "attribution.",
            )
        )
    elif info.canonical != "CC0-1.0":
        out.append(
            Finding(
                "info",
                "attribution",
                f"Source is {info.label}; keep attribution to the data owner.",
            )
        )
    return out


def check_combination(documents: Iterable[Mapping[str, Any]]) -> list[Finding]:
    """Warn when datasets under different licenses are merged or aggregated."""
    infos = [get_license(d) for d in documents]
    out: list[Finding] = []
    if len(infos) < 2:
        return out
    for i in infos:
        if i.canonical in (NO_LICENSE, CUSTOM):
            out.append(
                Finding(
                    "warning", "combine-unknown", f"A source has license {i.label!r}. " + REVIEW
                )
            )
    known = {i.canonical for i in infos if i.canonical not in (NO_LICENSE, CUSTOM)}
    if len(known) > 1:
        out.append(
            Finding(
                "warning",
                "combine-mixed",
                "Sources carry different licenses (" + ", ".join(sorted(known)) + "). Their "
                "terms can conflict for redistribution of a combined dataset. " + REVIEW,
            )
        )
    if any(i.no_derivatives for i in infos):
        out.append(
            Finding(
                "warning",
                "combine-nd",
                "A source has NoDerivatives terms; a merged or aggregated output may not be "
                "redistributable. " + REVIEW,
            )
        )
    if any(i.share_alike for i in infos) and len(known) > 1:
        out.append(
            Finding(
                "warning",
                "combine-sa",
                "A ShareAlike source requires the same terms on the combined output. " + REVIEW,
            )
        )
    return out


def record_derivation_license(
    metadata: dict[str, Any], source_license: LicenseInfo, source_identifier: str | None
) -> None:
    """Record the source license in ``hfeMethod.parameters`` of a derived dataset.

    ``metadata['license']`` is left exactly as it is: the license travels with the derived
    resource and is never replaced; this function does not touch it.
    """
    hfe = metadata.get("hfeMethod")
    if not isinstance(hfe, dict):
        return
    params = list(hfe.get("parameters", []) or [])
    params.append({"parameter": PARAM_SOURCE_LICENSE, "value": source_license.label})
    if source_identifier:
        params.append({"parameter": PARAM_SOURCE_ID, "value": source_identifier})
    hfe["parameters"] = params


def format_report(
    document_or_metadata: Mapping[str, Any], findings: Sequence[Finding] | None = None
) -> str:
    """Plain-text license report."""
    info = get_license(document_or_metadata)
    findings = check_license(document_or_metadata) if findings is None else findings
    lines = [f"license: {info.label}"]
    if info.name:
        lines.append(f"name: {info.name}")
    if info.description:
        lines.append(f"description: {info.description}")
    lines += [str(f) for f in findings]
    return "\n".join(lines)
