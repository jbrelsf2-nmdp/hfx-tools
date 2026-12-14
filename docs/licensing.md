# License preservation and reporting

Implements issue #25 under the SIP Open Science and Licensing Policy (draft, not approved;
`.github/policies/LICENSING.md`). The tools preserve and report licenses. They never choose,
change or interpret one, and findings are advisory, separate from schema/QC validation.

- `hfx-tools license <file.hfx|metadata.json> [--zenodo-license ID]` prints the declared
  license and warnings (no license, custom license, NC/ND terms, mismatch with another
  place the dataset is shown, compared case-insensitively).
- `hfx-tools reduce-loci` keeps `metadata.license` unchanged, records the source license in
  `hfeMethod.parameters` (`derivation.sourceLicense`, `derivation.sourceLicenseSource`; the
  schema allows no other provenance field) and warns, for example for NoDerivatives sources.
- Python: `hfx_tools.licensing` has `get_license`, `check_license`, `check_transformation`,
  `check_combination` (for merges and aggregation) and `record_derivation_license`.

Warnings are not legal determinations: review the license or ask the rights holder.
Not covered yet: marginalize/convert commands other than `reduce-loci` (none exist in this
repo), and `.hfx` written by `prepare`/`build-release` are not checked.
