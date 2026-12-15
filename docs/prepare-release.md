# Preparing a release: the `hfx-prepare-release` config

`hfx-prepare-release` turns a directory of source frequency files into a release directory that is
ready to publish. It works locally and never changes the source files. It:

1. optionally drops columns from each data file (every kept value, the row order and the line endings
   stay as they were, and each new file is read back and compared with its source),
2. runs the release QC on the files that will be published,
3. writes the documents that travel with the data: `README.md`, `data-dictionary.md`,
   `inventory.csv`, `inventory.json`, `qc-summary.csv`, `provenance.csv` and `SHA256SUMS`.

```bash
hfx-prepare-release prepare.json /path/to/source -o release/ --work-dir work/
```

- `prepare.json` is the config described below.
- `source` holds the original data files.
- `-o/--out` is the release directory to create. `--work-dir` receives the full QC reports
  (`qc.json`, `qc-report.md`, ...), which are not part of the release. Both must differ from the
  source directory.
- `--tmp-dir` sets where temporary files go (for the duplicate check).
- `--docs-only` re-renders `README.md` and `data-dictionary.md` after you edit the text in the
  config. It refuses to run if a data file changed since the last full run.

The command exits with status 1 if the QC finds errors.

A working example is in [`examples/prepare/`](../examples/prepare/):
[`prepare.example.json`](../examples/prepare/prepare.example.json) and
[`populations.example.csv`](../examples/prepare/populations.example.csv). It is exercised by
`tests/test_prepare_example.py`.

Paths in the config (`populations_csv`) are relative to the directory that holds the config file.
There is no JSON Schema for this config yet; see [release-formats.md](release-formats.md). The
`qc` block takes the same options as the `hfx-release-qc` config.

## Top-level keys

| Key | Required | Meaning |
|---|---|---|
| `release_id` | yes | Identifier of the release (free text). Used in the QC reports. |
| `source_glob` | yes | Pattern, relative to the source directory, that selects the data files (for example `*.freqs.gz`). At least one file must match. |
| `drop_columns` | no | Column names to remove from every data file. Each file must have all of them, and at least one column must remain. Default: none (files are copied byte for byte). |
| `populations_csv` | no | Path to a CSV that describes the populations (see below). Without it the file table in the README has empty description columns and the data dictionary has no population rows. |
| `qc` | yes | How to read the files and what to check (see below). |
| `document` | yes | Text for the generated README and data dictionary (see below). |

Files may be plain text or gzip; gzip is detected from the file contents. When columns are dropped,
the released files are written gzip-compressed with a fixed header, so the same input gives the same
bytes.

## `populations_csv`

One row per population. Columns used:

| Column | Meaning |
|---|---|
| `population_code` | Matches the population found in the data (see `qc.population_from_filename`). |
| `population_name` | Description shown in the README and data dictionary. |
| `broad_population_code` | Broad group the population belongs to. |
| `population_level` | For example `detailed` or `broad`. |
| `cohort_size` | Number of people (integer). |
| `country` | Optional. |

Other columns are ignored. Broad groups and detailed populations overlap, so the generated README
tells readers not to add cohort sizes together.

## `qc`

Describes the data files. The QC runs on the files **after** columns are dropped, so `qc.columns`
must name columns that remain.

| Key | Default | Meaning |
|---|---|---|
| `columns.haplotype` | `haplotype` | Name of the haplotype column. |
| `columns.frequency` | `frequency` | Name of the frequency column. |
| `columns.count` | none | Optional column of (possibly fractional) haplotype counts. Do not set it if you drop that column. |
| `columns.population` | none | Set for long-format files that hold several populations in one file. |
| `population_from_filename` | text before the first `.` of the file name | Regular expression with a named group `population`, for files that hold one population each. Example: `^(?P<population>[A-Za-z0-9]+)\.freqs\.gz$`. |
| `loci` | `[]` | Haplotype positions, in order. Each entry is a locus name, or a list of loci that may share one position (for example `["DRB3", "DRB4", "DRB5"]`). With `loci` set, every haplotype must have exactly this many alleles and each allele's locus must be allowed at its position. |
| `expected_fields` | none | See the next section. |
| `null_alleles` | `[]` | Placeholder alleles (for example `DRBX*NNNN`) that are valid at a position but are not real alleles. They are counted separately and skip the `expected_fields` check. Their locus (`DRBX`) must still be listed in `loci`. |
| `separator` | `~` | Separator between alleles in a haplotype. |

`qc.release_id` and `qc.glob` are ignored: the top-level `release_id` and `source_glob` are used.

### `expected_fields` counts fields in an allele name, not loci

`expected_fields` is the number of colon-separated fields in each allele name. `A*01:01` has 2
fields, `A*01:01:01` has 3, `A*01` has 1. It is **not** the number of loci (that is the length of
`loci`). The name is kept for compatibility.

An allele with a different number of fields produces an `allele_resolution` warning, for example
`position 3: 12 alleles do not have 2 fields`. Alleles listed in `null_alleles` are not checked.

## `document`

Free text for the generated documents. Nothing here changes the data.

| Key | Required | Meaning |
|---|---|---|
| `title` | yes | Title of the README (`# title`). |
| `summary` | yes | Opening paragraph of the README. |
| `sections` | no | List of `{ "heading": ..., "text": ... }`. Each becomes a `##` section after the summary, in order. |
| `columns` | no | Map from column name to its meaning, used for the table in `data-dictionary.md`. That table lists the columns of the released files; columns not in the map get an empty description. |
| `haplotype_format` | no | Description of the haplotype string. A table of positions and loci (from `qc.loci`) follows it. |
| `allele_notes` | no | List of bullet points about alleles (for example the resolution, or what a null allele means). |
| `facts` | no | Map of label to value, listed under "Release facts" in the data dictionary (license, version, ...). |

## Output files

| File | Content |
|---|---|
| data files | One per source file, with `drop_columns` removed. |
| `README.md` | Title, summary, your sections, file table, QC summary, how to verify checksums. |
| `data-dictionary.md` | Columns, haplotype format, populations, release facts. |
| `inventory.csv`, `inventory.json` | Size, SHA-256, MD5 and record count per data file. |
| `qc-summary.csv` | Per-population QC results. |
| `provenance.csv` | Source and released checksums, dropped columns, and whether the read-back check passed. |
| `SHA256SUMS` | Checksums of the data files (`sha256sum -c SHA256SUMS`). |

`qc.json`, `qc-report.md` and `prepare-summary.json` are written to the work directory and are not
part of the release.
