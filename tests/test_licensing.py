"""License preservation and reporting. Offline; no Zenodo, no credentials."""

import copy
import json
import zipfile

from hfx_tools.cli import main
from hfx_tools.licensing import (
    check_combination,
    check_license,
    check_transformation,
    format_report,
    get_license,
    same_license,
)
from hfx_tools.pack import pack_hfx
from hfx_tools.reduce import reduce_loci_hfx
from hfx_tools.schema import validate_document

NINE_LOCI = ["A", "C", "B", "DRB3", "DRB1", "DQA1", "DQB1", "DPA1", "DPB1"]


def _doc(valid_doc, ident=None, **extra):
    d = copy.deepcopy(valid_doc)
    if ident or extra:
        d["metadata"]["license"] = {**({"identifier": ident} if ident else {}), **extra}
    return d


def _codes(findings, level=None):
    return {f.code for f in findings if level in (None, f.level)}


def test_missing_license_warns(valid_doc):
    assert get_license(valid_doc).canonical == "none"
    assert "no-license" in _codes(check_license(valid_doc), "warning")


def test_cc_by_is_clean(valid_doc):
    assert not _codes(check_license(_doc(valid_doc, "CC-BY-4.0")), "warning")


def test_nc_nd_warns_and_wording(valid_doc):
    f = check_license(_doc(valid_doc, "CC-BY-NC-ND-4.0"))
    assert "restrictive-terms" in _codes(f, "warning")
    assert "not as open" in next(x for x in f if x.code == "restrictive-terms").message


def test_custom_license_and_case(valid_doc):
    assert "custom-license" in _codes(check_license(_doc(valid_doc, "LicenseRef-x")))
    f = check_license(_doc(valid_doc, "cc-by-4.0"))
    assert "spdx-case" in _codes(f) and not _codes(f, "warning")


def test_external_mismatch_ignores_case(valid_doc):
    d = _doc(valid_doc, "CC-BY-NC-ND-4.0")
    assert same_license("CC-BY-NC-ND-4.0", "cc-by-nc-nd-4.0")
    assert "license-mismatch" not in _codes(
        check_license(d, external={"zenodo": "cc-by-nc-nd-4.0"})
    )
    assert "license-mismatch" in _codes(check_license(d, external={"zenodo": "cc-by-4.0"}))


def test_transformation_and_combination(valid_doc):
    assert "nd-derivative" in _codes(check_transformation(_doc(valid_doc, "CC-BY-ND-4.0"), "x"))
    assert "nd-derivative" not in _codes(
        check_transformation(_doc(valid_doc, "CC-BY-ND-4.0"), "x", redistribute=False)
    )
    mixed = [_doc(valid_doc, "CC-BY-4.0"), _doc(valid_doc, "CC-BY-NC-4.0")]
    assert "combine-mixed" in _codes(check_combination(mixed))
    assert not check_combination([_doc(valid_doc, "CC-BY-4.0")])


def test_license_check_does_not_touch_schema_validation(valid_doc):
    validate_document(_doc(valid_doc, "CC-BY-NC-ND-4.0"))  # no-license is not a schema error
    validate_document(valid_doc)


def test_reduce_preserves_license_and_records_source(tmp_path):
    meta = {
        "version": "0.1.1",
        "metadata": {
            "outputResolution": [{"locus": loc, "resolution": "g"} for loc in NINE_LOCI],
            "hfeMethod": {"method": "EM", "parameters": []},
            "cohortDescription": {
                "species": "Homo sapiens",
                "cohortSize": 2,
                "population": [
                    {"name": "T", "geoLocation": {"ISO3166": "US"}, "populationSize": 2}
                ],
            },
            "nomenclatureUsed": {"database": "IPD-IMGT/HLA", "version": "3.57.0"},
            "frequencyLocation": "inline",
            "license": {"identifier": "CC-BY-NC-ND-4.0", "name": "CC BY-NC-ND 4.0"},
        },
        "frequencyData": [
            {
                "haplotype": "A*01:01~C*07:01~B*08:01~DRB3*01:01~DRB1*03:01"
                "~DQA1*05:01~DQB1*02:01~DPA1*01:03~DPB1*04:01",
                "frequency": 1.0,
            }
        ],
    }
    src_json = tmp_path / "metadata.json"
    src_json.write_text(json.dumps(meta), encoding="utf-8")
    src = tmp_path / "src.hfx"
    pack_hfx(src_json, src)
    out = tmp_path / "out.hfx"
    result = reduce_loci_hfx(src, ["A", "B"], out)

    with zipfile.ZipFile(out) as z:
        got = json.loads(z.read("metadata.json"))
    assert got["metadata"]["license"] == meta["metadata"]["license"]
    params = {p["parameter"]: p["value"] for p in got["metadata"]["hfeMethod"]["parameters"]}
    assert params["derivation.sourceLicense"] == "CC-BY-NC-ND-4.0"
    assert result["license"] == "CC-BY-NC-ND-4.0"
    assert any("NoDerivatives" in w for w in result["license_warnings"])
    validate_document(got)


def test_cli_license_report(tmp_path, capsys, valid_doc):
    p = tmp_path / "metadata.json"
    p.write_text(json.dumps(_doc(valid_doc, "CC-BY-NC-ND-4.0")), encoding="utf-8")
    main(["license", str(p), "--zenodo-license", "cc-by-nc-nd-4.0"])
    out = capsys.readouterr().out
    assert "license: CC-BY-NC-ND-4.0" in out and "license-mismatch" not in out
    assert "restrictive-terms" in format_report(_doc(valid_doc, "CC-BY-NC-ND-4.0"))
