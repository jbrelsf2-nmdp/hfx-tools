# HFX files for a published release

After the data are on a durable host such as Zenodo (see [zenodo-publishing.md](zenodo-publishing.md)),
`hfx-build-release` writes one lightweight HFX file per data file. Each file holds only
`metadata.json` and `MANIFEST.json`. `metadata.frequencyLocation` is the file's own URL.
`hfx-verify-release` then checks every file.

```bash
hfx-build-release build.json --manifest release-manifest.json --qc qc.json -o hfx/
hfx-verify-release hfx/ --sidecar hfx/sidecar.json            # downloads and checks each data file
hfx-verify-release hfx/ --sidecar hfx/sidecar.json --deep     # also parses each file
```

Inputs: the manifest from `hfx-zenodo manifest`, `qc.json` from `hfx-release-qc` or
`hfx-prepare-release`, a population table (CSV) and the build config below. The build refuses to
run unless the release is complete (the community accepted it), every file's QC checksum equals the
published checksum, and every file has a verified download URL. It does not contact the network.

## Build config

```json
{
  "producer": "nmdp",
  "release": "us-hla-untrimmed-v1.0.0",
  "name_pattern": "{producer}.{release}.{population}.{loci}",
  "hfx_id_pattern": "urn:hfx:{producer}:{release}:{population}:{loci}",
  "loci_label": "A-C-B-DRBX-DRB1-DQA1-DQB1-DPA1-DPB1",
  "file_pattern": "^(?P<population>[A-Za-z0-9]+)\\.freqs\\.gz$",
  "populations_csv": "populations.csv",
  "fixed": { "outputResolution": [], "hfeMethod": {}, "nomenclatureUsed": {},
             "producer": {}, "license": {}, "frequencyFileHeader": {} },
  "cohort": { "species": "Homo sapiens", "geoLocation": {"ISO3166": "US"},
              "dataSource": "Registry", "description": "...", "broad_description": "..." },
  "sidecar": { "trimmed": false }
}
```

`fixed` is copied into every document. `description` and `broad_description` may use `{code}`,
`{name}`, `{level}`, `{broad_code}` and `{broad_name}`. The population table has the columns
`population_code, population_name, broad_population_code, population_level, cohort_size, country`.

## Identifiers

- **`metadata.hfxID`** identifies the HFX submission. It does not depend on where anything is
  hosted. The example uses a `urn:hfx:` URI built from the producer, release, population and loci.
- **The data DOI** (and the Zenodo record) is kept in the **catalog sidecar** (`sidecar.json`),
  keyed by `hfxID`. Several HFX files share one data DOI.
- **`producer.publication.doi`** is the scientific paper only. It never holds the data DOI.

## Naming

`name_pattern` gives the file name without `.hfx`. It must be unique and use only letters, digits,
`.`, `_` and `-`. The default includes the producer, the release, the population and the loci.

## What `hfx-verify-release` checks

1. The archive has only `metadata.json`, `MANIFEST.json` (and a checksum list). No data file.
2. The document passes the HFX JSON Schema.
3. `frequencyLocation` is an `https` URL and matches the remote file in `MANIFEST.json`.
4. `hfxID` is a URI, unique in the directory, and present in the sidecar.
5. The data file can be fetched and its size, SHA-256 and MD5 equal the values archived in the
   HFX. With `--deep` its records are parsed and counted against the sidecar.

With `--sidecar`, every file the sidecar lists must be in the directory. If you downloaded only some
files of a release, add `--only-present`: the files you have are checked in full, and sidecar entries
without a file are not reported as failures. The default is unchanged.

```bash
hfx-verify-release hfx/ --sidecar sidecar.json --deep --only-present
```

Use `--cache-dir`, `--offline`, `--timeout` and `--retries` as for `hfx-fetch`.

## Reading the data

```python
from hfx_tools.io import iter_hfx_archive_rows

for haplotype, frequency in iter_hfx_archive_rows("AAFA.hfx"):   # streams, caches the download
    ...
```
