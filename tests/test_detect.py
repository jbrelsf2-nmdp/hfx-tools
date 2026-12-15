"""Individual-level data detector (ADR 0011). Synthetic data only, no network."""

from __future__ import annotations

import json
from pathlib import Path

from hfx_tools import api


def codes(report: api.DetectionReport) -> set[str]:
    return {f.code for f in report.findings}


def write_doc(tmp_path: Path, valid_doc: dict, csv_text: str, cohort: int | None = None) -> Path:
    (tmp_path / "f.csv").write_text(csv_text)
    valid_doc["metadata"]["frequencyLocation"] = "file://f.csv"
    if cohort:
        valid_doc["metadata"]["cohortDescription"]["cohortSize"] = cohort
    valid_doc.pop("frequencyData")
    path = tmp_path / "m.json"
    path.write_text(json.dumps(valid_doc))
    return path


def population_csv(n: int = 30) -> str:
    # n distinct haplotypes with varied frequencies summing to 1.
    total = n * (n + 1) / 2
    rows = [f"A*01:{i:02d}~B*07:{i:02d},{(i + 1) / total}" for i in range(n)]
    return "haplotype,frequency\n" + "\n".join(rows) + "\n"


def test_clean_population_file_not_flagged(tmp_path, valid_doc):
    path = write_doc(tmp_path, valid_doc, population_csv(), cohort=5000)
    report = api.detect_individual_level_data(path)
    assert not report.flagged and not report.rejected
    assert report.to_dict() == {"flagged": False, "rejected": False, "findings": []}


def test_identifier_and_genotype_columns_rejected(tmp_path, valid_doc):
    csv_text = "SampleID,haplotype,frequency,Genotype\ns1,A*01:01,0.5,A*01:01+A*02:01\n"
    report = api.detect_individual_level_data(write_doc(tmp_path, valid_doc, csv_text))
    assert report.rejected
    found = {f.evidence["column"]: f.code for f in report.findings if "column" in f.evidence}
    assert found == {"SampleID": "identifier_column", "Genotype": "genotype_column"}
    assert all(f.reason for f in report.findings)


def test_header_mapped_columns_are_still_inspected_by_raw_name(tmp_path, valid_doc):
    valid_doc["metadata"]["frequencyFileHeader"] = {"Haplo": "haplotype", "Freq": "frequency"}
    csv_text = "Haplo,Freq,donor_id\nA*01:01,0.5,d1\n"
    report = api.detect_individual_level_data(write_doc(tmp_path, valid_doc, csv_text))
    assert "identifier_column" in codes(report)


def test_genotype_values_in_haplotype_column(tmp_path, valid_doc):
    csv_text = "haplotype,frequency\nA*01:01+A*02:01,0.5\nA*03:01+A*03:01,0.5\n"
    report = api.detect_individual_level_data(write_doc(tmp_path, valid_doc, csv_text))
    assert "genotype_in_haplotype" in codes(report) and report.rejected


def test_rows_near_cohort_size_flagged_not_rejected(tmp_path, valid_doc):
    report = api.detect_individual_level_data(
        write_doc(tmp_path, valid_doc, population_csv(30), cohort=40)
    )
    assert codes(report) == {"rows_near_cohort_size"}
    assert report.flagged and not report.rejected


def test_frequencies_of_one_over_2n(tmp_path, valid_doc):
    n_cohort = 15
    rows = "\n".join(f"A*01:{i:02d},{1 / (2 * n_cohort)}" for i in range(30))
    report = api.detect_individual_level_data(
        write_doc(tmp_path, valid_doc, "haplotype,frequency\n" + rows + "\n", cohort=n_cohort)
    )
    (finding,) = [f for f in report.findings if f.code == "frequencies_one_over_2n"]
    assert finding.evidence["denominator"] == 30


def test_small_files_skip_cardinality_checks(tmp_path, valid_doc):
    csv_text = "haplotype,frequency\nA*01:01,0.25\nA*02:01,0.25\nA*03:01,0.5\n"
    assert not api.detect_individual_level_data(
        write_doc(tmp_path, valid_doc, csv_text, cohort=2)
    ).flagged


def test_config_extra_pattern_and_allowed_columns(tmp_path, valid_doc):
    csv_text = "haplotype,frequency,barcode,subject_count\nA*01:01,0.5,x,1\n"
    path = write_doc(tmp_path, valid_doc, csv_text)
    cfg = api.DetectorConfig(
        extra_column_patterns=(r"^barcode$",), allowed_columns=("subject_count",)
    )
    report = api.detect_individual_level_data(path, cfg)
    assert [f.evidence["column"] for f in report.findings] == ["barcode"]


def test_schema_invalid_flagged(valid_doc):
    valid_doc["frequencyData"][0]["sampleId"] = "s1"
    report = api.detect_individual_level_data_in_rows(valid_doc, [("A*01:01", 0.6)], ["sampleId"])
    assert {"schema_invalid", "identifier_column"} <= codes(report)


def test_inline_extra_field_detected_via_file(tmp_path, valid_doc):
    valid_doc["frequencyData"][0]["genotype"] = "A*01:01+A*02:01"
    path = tmp_path / "m.json"
    path.write_text(json.dumps(valid_doc))
    report = api.detect_individual_level_data(path)
    assert {"schema_invalid", "genotype_column"} <= codes(report)


def test_missing_data_file_is_flagged_not_raised(tmp_path, valid_doc):
    valid_doc["metadata"]["frequencyLocation"] = "file://nope.csv"
    valid_doc.pop("frequencyData")
    path = tmp_path / "m.json"
    path.write_text(json.dumps(valid_doc))
    assert "data_unreadable" in codes(api.detect_individual_level_data(path))


def test_unreadable_metadata_raises_config_error(tmp_path):
    bad = tmp_path / "m.json"
    bad.write_text("{not json")
    try:
        api.detect_individual_level_data(bad)
    except api.ConfigError:
        return
    raise AssertionError("expected ConfigError")
