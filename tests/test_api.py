"""The stable Python API (hfx_tools.api), with an in-memory Zenodo and no credentials."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from fake_zenodo import API, FakeZenodo

from hfx_tools import api

TOKEN = "fake-token-not-real"


def release_doc() -> dict:
    return {
        "release_id": "api-test",
        "community": "sip-sandbox",
        "metadata": {
            "title": "API test release",
            "description": "<p>Synthetic.</p>",
            "version": "1.0.0",
            "license": "cc-by-4.0",
            "creators": [{"name": "Lovelace, Ada", "affiliation": "Institute"}],
        },
        "files": ["POP1.freqs.gz", "README.md"],
    }


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    d = tmp_path / "data"
    d.mkdir()
    rows = "Haplo,Freq\nA*01:01~B*08:01,0.6\nA*02:01~B*07:02,0.4\n"
    (d / "POP1.freqs.gz").write_bytes(gzip.compress(rows.encode(), mtime=0))
    (d / "README.md").write_text("readme\n")
    return d


@pytest.fixture
def fake() -> FakeZenodo:
    return FakeZenodo(token=TOKEN)


def make(data_dir, fake, **kw) -> api.ZenodoRelease:
    return api.ZenodoRelease(
        release_doc(), data_dir, api_base=API, token=TOKEN, opener=fake, **kw
    )


def test_public_names_exist():
    for name in api.__all__:
        assert hasattr(api, name), name
    assert api.API_VERSION == 1


# --- validation -------------------------------------------------------------------------


def test_validate_hfx_ok(tmp_path, valid_doc):
    path = tmp_path / "m.json"
    path.write_text(json.dumps(valid_doc))
    report = api.validate_hfx(path)
    assert report.ok, report.errors
    d = report.to_dict()
    assert d["summary"]["errors"] == 0 and d["issues"]
    json.dumps(d)  # JSON-safe


def test_validate_hfx_reports_errors_without_raising(tmp_path, valid_doc):
    valid_doc["version"] = "9.9.9"
    path = tmp_path / "m.json"
    path.write_text(json.dumps(valid_doc))
    report = api.validate_hfx(path)
    assert not report.ok and report.errors


def test_validate_hfx_unreadable_raises_config_error(tmp_path):
    with pytest.raises(api.ConfigError):
        api.validate_hfx(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    with pytest.raises(api.ConfigError):
        api.validate_hfx(bad)


def test_validate_hfx_document(valid_doc):
    assert api.validate_hfx_document(valid_doc) == []
    assert api.validate_hfx_document([]) != []


# --- QC ---------------------------------------------------------------------------------


def test_qc_hfx_returns_stats_and_writes_nothing(tmp_path, valid_doc):
    path = tmp_path / "m.json"
    path.write_text(json.dumps(valid_doc))
    qc = api.qc_hfx(path, top_k=(1,))
    assert qc["nHaplotypes"] == 2
    assert [p.name for p in tmp_path.iterdir()] == ["m.json"]


def test_qc_release_validates_config_and_runs(data_dir):
    cfg = {"release_id": "r", "glob": "*.freqs.gz",
           "columns": {"haplotype": "Haplo", "frequency": "Freq"}, "loci": ["A", "B"]}  # fmt: skip
    result = api.qc_release(data_dir, cfg)
    assert result["summary"]["files"] == 1 and result["summary"]["errors"] == 0
    with pytest.raises(api.ConfigError, match="Invalid release QC config"):
        api.qc_release(data_dir, {"glob": 5})


# --- Zenodo -----------------------------------------------------------------------------


def test_plan_is_offline_and_needs_no_token(data_dir):
    rel = api.ZenodoRelease(release_doc(), data_dir, target="sandbox")
    plan = rel.plan()
    assert plan["api_base"].startswith("https://sandbox.zenodo.org")
    assert [f["name"] for f in plan["files"]] == ["POP1.freqs.gz", "README.md"]
    assert len(plan["fingerprint"]) == 64
    with pytest.raises(api.ConfigError, match="token"):
        rel.draft()


def test_target_is_required():
    with pytest.raises(api.ConfigError, match="no default"):
        api.ZenodoRelease(release_doc(), Path("."), token=TOKEN)


def test_invalid_spec_raises_config_error(data_dir):
    spec = release_doc()
    spec["files"] = []
    with pytest.raises(api.ConfigError):
        api.ZenodoRelease(spec, data_dir, target="sandbox")


def test_full_flow_with_approval_gate_and_state_callback(data_dir, fake):
    saved: list[dict] = []
    rel = make(data_dir, fake, on_state_change=lambda s: saved.append(json.loads(json.dumps(s))))
    rel.draft()
    rel.upload()
    assert rel.verify() == []

    with pytest.raises(api.ZenodoError, match="Approval"):
        rel.publish(None)
    with pytest.raises(api.ZenodoError, match="Approval"):
        rel.publish("0" * 64)
    assert not rel.state.get("published")

    rel.publish(rel.plan()["fingerprint"])
    assert rel.state["published"] and rel.state["doi"]
    manifest = rel.manifest()
    assert manifest["doi"] == rel.state["doi"]
    assert api.validate_release_document("release-manifest", manifest) == []
    assert saved and saved[-1]["published"]


def test_token_never_leaks(data_dir, fake):
    rel = make(data_dir, fake)
    rel.draft()
    rel.upload()
    assert TOKEN not in repr(rel)
    assert TOKEN not in json.dumps(rel.state)
    assert TOKEN not in json.dumps(rel.plan())


def test_resume_from_saved_state(data_dir, fake):
    first = make(data_dir, fake)
    first.draft()
    state = json.loads(json.dumps(first.state))
    again = make(data_dir, fake, state=state)
    again.draft()
    again.upload()
    assert again.state["deposition_id"] == first.state["deposition_id"]
    assert len(fake.deps) == 1


def test_state_from_another_release_is_refused(data_dir, fake):
    with pytest.raises(api.ZenodoError, match="different release"):
        make(data_dir, fake, state={"release_id": "other", "api_base": API})


def test_upload_before_draft_is_refused(data_dir, fake):
    with pytest.raises(api.ZenodoError, match="draft"):
        make(data_dir, fake).upload()


def test_end_to_end_submission_manifest(data_dir, fake):
    rel = make(data_dir, fake)
    rel.draft()
    rel.upload()
    rel.publish(rel.fingerprint())
    doc = api.build_submission_manifest(
        "api-test",
        [{"name": f["name"], "size": f["bytes"], "sha256": f["sha256"]}
         for f in rel.plan()["files"]],
        release_manifest=rel.manifest(),
    )  # fmt: skip
    assert doc["zenodo"]["doi"] == rel.state["doi"]
