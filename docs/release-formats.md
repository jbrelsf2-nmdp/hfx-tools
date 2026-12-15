# Release configuration and manifest formats

All are JSON. Each has a JSON Schema (draft 2020-12) in `hfx_tools/schemas/`, shipped with the
package. None contains a secret.

| Kind | Schema file | Used by |
|---|---|---|
| `release-qc-config` | `release-qc-config.schema.json` | `hfx-release-qc`, `ReleaseConfig.from_dict` |
| `zenodo-release` | `zenodo-release.schema.json` | `hfx-zenodo`, `zenodo.parse_spec` |
| `release-manifest` | `release-manifest.schema.json` | output of `hfx-zenodo manifest` |
| `submission-manifest` | `submission-manifest.schema.json` | `build_submission_manifest` |

```python
from hfx_tools.release_formats import validate_release_file
for issue in validate_release_file("zenodo-release", Path("release.json")):
    print(issue)          # e.g. "metadata: 'title' is a required property"
```

For `zenodo-release` the schema check is followed by the code-level checks in `parse_spec` (ORCID
check digit, DataCite relation names, relative file paths), so a document that passes is accepted
by `hfx-zenodo`.

Unknown keys are rejected in `release-qc-config`, `zenodo-release` and `submission-manifest`, so a
misspelled option is reported instead of silently ignored. `release-manifest` is written by
hfx-tools from Zenodo's response and tolerates extra keys.

## Submission manifest

One record per submission. It links what was submitted (name, size, SHA-256 and MD5 of each file),
how it was checked (counts of validation and QC errors and warnings, not the reports), who submitted
it, and where it was published (the Zenodo record taken from the release manifest). It holds no
tokens and no frequency data. `format_version` is 1. License handling is outside this format, apart
from copying the license id Zenodo reports for the record.

Not yet covered by a schema: the release preparation config (`hfx-prepare-release`; keys are
documented in [prepare-release.md](prepare-release.md)), the release HFX
build config and catalog sidecar (`hfx-build-release`), and the Zenodo state file.
