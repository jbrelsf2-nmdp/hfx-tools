# Python API

`hfx_tools.api` is the supported entry point for programs that embed hfx-tools, such as HFX Submit.
Import from it and nothing else. Other modules and private names can change without notice.
`api.API_VERSION` changes only when this module changes in a breaking way.

Rules the module follows:

- Paths and plain dicts in, plain dicts or small dataclasses (with `to_dict()`) out. Nothing prints,
  reads environment variables or exits the process.
- Secrets are arguments. The Zenodo token is passed in, never read from the environment, and never
  appears in a return value, state dict, error message or `repr`.
- Bad input raises `ConfigError`. A workflow that cannot continue safely raises `ZenodoError`.
  Problems found in the data are returned in the result.
- Publishing needs the approval fingerprint of exactly what was reviewed. There is no way around it.

## Validation

```python
from hfx_tools import api

report = api.validate_hfx(Path("metadata.json"))      # ValidationReport
report.ok; report.errors; report.warnings; report.to_dict()
issues = api.validate_hfx_document(doc)                # list[SchemaIssue], in memory
```

`validate_hfx` and `validate_hfx_document` pick the schema from the document's `version`
(`0.1.0`, `0.1.1`, `0.2.0`). Other versions are reported as a `version` issue.

## Individual-level data detector

```python
report = api.detect_individual_level_data(Path("metadata.json"), config=api.DetectorConfig())
report.flagged; report.rejected; report.to_dict()
for f in report.findings:
    f.layer, f.code, f.action, f.reason, f.evidence    # action is "reject" or "flag"
# already in memory: api.detect_individual_level_data_in_rows(doc, rows, columns, config)
```

Implements layers 1 and 2 of hfx-submit ADR 0011: the schema check, column-name heuristics
(identifier and genotype columns, genotype strings in the haplotype column) and cardinality
heuristics (rows near `cohortSize`, frequencies equal to 1/2n). Thresholds and extra column
patterns are in `DetectorConfig`. An empty report does not prove the data is clean; the submitter
attestation and curator review remain. A frequency file that cannot be read gives a `flag`
finding (`data_unreadable`).

## QC

```python
stats = api.qc_hfx(Path("metadata.json"), top_k=(10, 100))   # one HFX document, writes nothing
report = api.qc_release(source_dir, qc_config_dict)          # streams large files
report["summary"]  # {"files", "populations", "errors", "warnings"}
```

`qc_release` checks the config against the `release-qc-config` schema first.

## Zenodo

```python
rel = api.ZenodoRelease(spec_dict, files_dir, target="sandbox", token=token,
                        state=saved_state, on_state_change=persist)
plan = rel.plan()          # offline: hashes files, returns the fingerprint
rel.draft(); rel.upload()  # private draft, safe to repeat
problems = rel.verify()    # [] means ready
rel.publish(plan["fingerprint"])   # public and irreversible
rel.community_status(); rel.manifest(); rel.new_version()
```

`target` is `"sandbox"` or `"production"` and has no default. Use `api_base="https://..."` for another
Zenodo-compatible server. `state` is a JSON-safe dict with no secrets. It is updated in place and
passed to `on_state_change` after each step so the caller can store it and resume later.
Tests can pass `opener=` (a `urllib`-style callable) to avoid any network access.

## Formats and manifests

`validate_release_document(kind, doc)` and `validate_release_file(kind, path)` return a list of
`FormatIssue`. See [release-formats.md](release-formats.md). `build_submission_manifest(...)` builds
and validates the per-submission record.

## Stability

Names in `hfx_tools.api.__all__` are stable. Adding fields to returned dicts is not a breaking
change, so read the keys you need and ignore the rest.
