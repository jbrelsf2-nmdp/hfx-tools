"""Zenodo publication workflow, tested against an in-memory Zenodo (no network)."""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from fake_zenodo import API, FakeZenodo

from hfx_tools import zenodo as z
from hfx_tools import zenodo_cli

TOKEN = "secret-token-1234567890"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    d = tmp_path / "data"
    d.mkdir()
    (d / "POP1.freqs.gz").write_bytes(b"alpha" * 1000)
    (d / "POP2.freqs.gz").write_bytes(b"beta" * 2000)
    (d / "README.md").write_text("readme\n")
    return d


def release_doc(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "release_id": "test-release",
        "community": "sip-sandbox",
        "metadata": {
            "title": "Synthetic frequency test release",
            "description": "<p>Synthetic data.</p>",
            "version": "1.0.0",
            "license": "cc-by-nc-nd-4.0",
            "creators": [
                {
                    "name": "Lovelace, Ada",
                    "affiliation": "Institute",
                    "orcid": "0000-0002-1825-0097",
                }
            ],
            "keywords": ["test"],
            "related_identifiers": [
                {"identifier": "10.1234/paper", "relation": "isSupplementTo", "scheme": "doi"}
            ],
        },
        "files": ["POP1.freqs.gz", "POP2.freqs.gz", "README.md"],
    }
    doc.update(over)
    return doc


@pytest.fixture
def config(tmp_path: Path, data_dir: Path) -> Path:
    path = tmp_path / "release.json"
    path.write_text(json.dumps(release_doc()))
    return path


@pytest.fixture
def fake() -> FakeZenodo:
    return FakeZenodo(token=TOKEN)


@pytest.fixture(autouse=True)
def token_env(monkeypatch):
    monkeypatch.setenv("ZENODO_SANDBOX_TOKEN", TOKEN)
    monkeypatch.setenv("ZENODO_TOKEN", "production-token-should-not-be-used")


def run(fake: FakeZenodo, config: Path, tmp_path: Path, *args: str, target: str = "custom") -> int:
    argv = [
        args[0], str(config), "--api-base", API, "--token-env", "ZENODO_SANDBOX_TOKEN",
        "--state-dir", str(tmp_path / "state"), "--files-dir", str(config.parent / "data"),
        *args[1:],
    ]  # fmt: skip
    return zenodo_cli.main(argv, opener=fake)


def state_of(tmp_path: Path) -> dict[str, Any]:
    (path,) = (tmp_path / "state" / ".hfx-zenodo").glob("*.json")
    return json.loads(path.read_text())


def fingerprint_of(config: Path, data_dir: Path, base: str = API) -> str:
    spec = z.load_spec(config)
    return z.fingerprint(base, spec, z.inventory_files(spec, data_dir))


# ---- configuration -------------------------------------------------------------------


def test_spec_validation_rejects_bad_input():
    good = release_doc()
    assert z.parse_spec(good).community == "sip-sandbox"
    for mutate in (
        lambda d: d["metadata"].pop("title"),
        lambda d: d["metadata"].update(creators=[]),
        lambda d: d["metadata"]["creators"][0].update(orcid="0000-0002-1825-0098"),
        lambda d: d["metadata"].update(access_right="closed"),
        lambda d: d["metadata"]["related_identifiers"][0].update(relation="madeUp"),
        lambda d: d.update(files=["a", "a"]),
        lambda d: d.update(files=["../escape"]),
        lambda d: d.update(files=["/abs/path"]),
        lambda d: d.update(community="bad slug!"),
        lambda d: d.update(release_id="bad id"),
    ):
        doc = release_doc()
        mutate(doc)
        with pytest.raises(z.ConfigError):
            z.parse_spec(doc)


def test_community_is_optional_and_not_in_metadata_when_absent():
    spec = z.parse_spec(release_doc(community=None))
    assert spec.community is None
    assert "communities" not in spec.metadata


def test_target_must_be_explicit():
    with pytest.raises(z.ConfigError, match="no default"):
        z.resolve_target(None)
    assert z.resolve_target("production")[1] == "https://zenodo.org/api"
    assert z.resolve_target("production")[2] == "ZENODO_TOKEN"
    assert z.resolve_target("sandbox")[2] == "ZENODO_SANDBOX_TOKEN"
    with pytest.raises(z.ConfigError):
        z.resolve_target(None, "http://insecure.example/api", "T")
    with pytest.raises(z.ConfigError):
        z.resolve_target(None, "https://user:pw@example.org/api", "T")
    with pytest.raises(z.ConfigError, match="token-env"):
        z.resolve_target(None, "https://example.org/api")


def test_limits_enforced(tmp_path: Path, data_dir: Path):
    spec = z.parse_spec(release_doc(limits={"max_files": 2}))
    with pytest.raises(z.ConfigError, match="exceeds"):
        z.inventory_files(spec, data_dir)
    with pytest.raises(z.ConfigError, match="not found"):
        z.inventory_files(z.parse_spec(release_doc(files=["missing.gz"])), data_dir)


def test_fingerprint_changes_with_content_target_and_community(config: Path, data_dir: Path):
    base = fingerprint_of(config, data_dir)
    assert base == fingerprint_of(config, data_dir)
    assert base != fingerprint_of(config, data_dir, "https://zenodo.org/api")
    (data_dir / "POP1.freqs.gz").write_bytes(b"changed")
    assert base != fingerprint_of(config, data_dir)
    other = config.parent / "other.json"
    other.write_text(json.dumps(release_doc(community=None)))
    assert fingerprint_of(config, data_dir) != fingerprint_of(other, data_dir)


# ---- plan / dry run ---------------------------------------------------------------------


def test_plan_makes_no_requests_and_needs_no_token(fake, config, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ZENODO_SANDBOX_TOKEN")
    assert run(fake, config, tmp_path, "plan") == 0
    out = capsys.readouterr().out
    assert fake.calls == []
    assert "Dry run only" in out and "PUBLIC, IRREVERSIBLE" in out
    assert not (tmp_path / "state").exists()  # nothing written, not even state


# ---- draft / upload / idempotency --------------------------------------------------------


def test_draft_upload_verify_and_resume(fake, config, tmp_path, capsys):
    assert run(fake, config, tmp_path, "draft") == 0
    assert run(fake, config, tmp_path, "upload") == 0
    assert run(fake, config, tmp_path, "verify") == 0
    state = state_of(tmp_path)
    assert state["reserved_doi"].startswith("10.5072/")
    assert set(state["files"]) == {"POP1.freqs.gz", "POP2.freqs.gz", "README.md"}

    # Re-running is idempotent: same deposition, nothing re-uploaded.
    deps_before, calls_before = dict(fake.deps), len(fake.calls)
    assert run(fake, config, tmp_path, "draft") == 0
    capsys.readouterr()
    assert run(fake, config, tmp_path, "upload") == 0
    assert "unchanged POP1.freqs.gz" in capsys.readouterr().out
    assert set(fake.deps) == set(deps_before) and len(fake.deps) == 1
    assert not any(m == "PUT" and "/files/bucket" in p for m, p in fake.calls[calls_before:])


def test_interrupted_upload_resumes_without_duplicates(fake, config, tmp_path, capsys):
    run(fake, config, tmp_path, "draft")
    fake.fail.append(("PUT", r"POP2", 400))  # second file fails permanently
    with pytest.raises(SystemExit):
        run(fake, config, tmp_path, "upload")
    (dep,) = fake.deps.values()
    assert set(dep["files"]) == {"POP1.freqs.gz"}
    capsys.readouterr()
    assert run(fake, config, tmp_path, "upload") == 0
    out = capsys.readouterr().out
    assert "unchanged POP1.freqs.gz" in out and "uploaded POP2.freqs.gz" in out
    assert len(fake.deps) == 1
    assert run(fake, config, tmp_path, "verify") == 0


def test_lost_state_does_not_create_a_duplicate_deposit(fake, config, tmp_path):
    run(fake, config, tmp_path, "draft")
    for f in (tmp_path / "state" / ".hfx-zenodo").glob("*.json"):
        f.unlink()
    with pytest.raises(SystemExit, match="already exist"):
        run(fake, config, tmp_path, "draft")
    assert len(fake.deps) == 1
    (dep_id,) = fake.deps
    assert run(fake, config, tmp_path, "draft", "--adopt", str(dep_id)) == 0
    assert len(fake.deps) == 1


def test_changed_file_is_replaced_and_extra_files_need_prune(fake, config, tmp_path, data_dir):
    run(fake, config, tmp_path, "draft")
    run(fake, config, tmp_path, "upload")
    (data_dir / "README.md").write_text("new readme\n")
    run(fake, config, tmp_path, "upload")
    assert run(fake, config, tmp_path, "verify") == 0

    spec = json.loads(config.read_text())
    spec["files"] = ["POP1.freqs.gz", "POP2.freqs.gz"]
    config.write_text(json.dumps(spec))
    with pytest.raises(SystemExit, match="--prune"):
        run(fake, config, tmp_path, "upload")
    assert run(fake, config, tmp_path, "upload", "--prune") == 0
    assert set(next(iter(fake.deps.values()))["files"]) == {"POP1.freqs.gz", "POP2.freqs.gz"}


def test_server_checksum_mismatch_removes_file_and_fails(fake, config, tmp_path):
    run(fake, config, tmp_path, "draft")
    fake.corrupt_upload = True
    with pytest.raises(SystemExit, match="checksum"):
        run(fake, config, tmp_path, "upload")
    assert next(iter(fake.deps.values()))["files"] == {}


def test_post_is_never_retried_but_get_is(fake, config, tmp_path):
    fake.fail.append(("POST", r"/deposit/depositions$", 502))
    with pytest.raises(SystemExit):
        run(fake, config, tmp_path, "draft")
    assert fake.deps == {}  # one POST attempt, not retried
    assert [c for c in fake.calls if c[0] == "POST"] == [("POST", "/deposit/depositions")]

    fake.calls.clear()
    fake.fail.append(("GET", r"/deposit/depositions$", 503))
    client = z.ZenodoClient(API, TOKEN, opener=fake, backoff=0)
    assert client.request("GET", "/deposit/depositions")[0] == 200
    assert len([c for c in fake.calls if c[0] == "GET"]) == 2


def test_unknown_community_is_reported(fake, config, tmp_path):
    spec = json.loads(config.read_text())
    spec["community"] = "does-not-exist"
    config.write_text(json.dumps(spec))
    with pytest.raises(SystemExit, match="unknown community"):
        run(fake, config, tmp_path, "draft")


# ---- publishing and approval -------------------------------------------------------------


def prepared(fake, config, tmp_path):
    for step in ("draft", "upload", "verify"):
        assert run(fake, config, tmp_path, step) == 0


def test_publish_requires_the_exact_approval(fake, config, tmp_path, data_dir):
    prepared(fake, config, tmp_path)
    with pytest.raises(SystemExit, match="Approval does not match"):
        run(fake, config, tmp_path, "publish", "--approve", "0" * 64)
    assert not next(iter(fake.deps.values()))["submitted"]

    # Approving one fingerprint and then changing a file invalidates it.
    approved = fingerprint_of(config, data_dir)
    (data_dir / "README.md").write_text("changed after approval\n")
    with pytest.raises(SystemExit, match="Approval does not match"):
        run(fake, config, tmp_path, "publish", "--approve", approved)
    assert not next(iter(fake.deps.values()))["submitted"]


def test_review_prints_fingerprint_and_warns(fake, config, tmp_path, data_dir, capsys):
    prepared(fake, config, tmp_path)
    capsys.readouterr()
    assert run(fake, config, tmp_path, "review") == 0
    out = capsys.readouterr().out
    assert fingerprint_of(config, data_dir) in out
    assert "PUBLIC" in out and "cannot be undone" in out


def test_publish_is_idempotent_and_never_mints_a_second_doi(fake, config, tmp_path, data_dir):
    prepared(fake, config, tmp_path)
    fp = fingerprint_of(config, data_dir)
    assert run(fake, config, tmp_path, "publish", "--approve", fp) == 0
    doi = state_of(tmp_path)["doi"]
    publishes = [c for c in fake.calls if c[1].endswith("actions/publish")]
    assert len(publishes) == 1

    assert run(fake, config, tmp_path, "publish", "--approve", fp) == 0
    assert len([c for c in fake.calls if c[1].endswith("actions/publish")]) == 1
    assert state_of(tmp_path)["doi"] == doi and len(fake.deps) == 1
    with pytest.raises(SystemExit, match="already published"):
        run(fake, config, tmp_path, "draft")


def test_publish_blocked_when_draft_differs(fake, config, tmp_path, data_dir):
    prepared(fake, config, tmp_path)
    (dep,) = fake.deps.values()
    dep["files"]["README.md"]["md5"] = "0" * 32  # someone altered the draft on Zenodo
    with pytest.raises(SystemExit, match="not ready"):
        run(fake, config, tmp_path, "publish", "--approve", fingerprint_of(config, data_dir))
    assert not dep["submitted"]


# ---- community review --------------------------------------------------------------------


def publish_release(fake, config, tmp_path, data_dir):
    prepared(fake, config, tmp_path)
    run(fake, config, tmp_path, "publish", "--approve", fingerprint_of(config, data_dir))


def test_release_is_not_complete_until_the_community_accepts(
    fake, config, tmp_path, data_dir, capsys
):
    publish_release(fake, config, tmp_path, data_dir)
    capsys.readouterr()
    assert run(fake, config, tmp_path, "community-status", "--require-complete") == 2
    status = json.loads(capsys.readouterr().out)
    assert status["request_status"] == "submitted" and status["complete"] is False
    assert (
        run(fake, config, tmp_path, "manifest", "-o", str(tmp_path / "m.json")) == 2
    )  # incomplete

    req = status["request"]
    with pytest.raises(SystemExit, match="approve-accept"):
        run(fake, config, tmp_path, "community-accept", "--approve-accept", "wrong")
    assert fake.requests_db[req]["status"] == "submitted"

    assert run(fake, config, tmp_path, "community-accept", "--approve-accept", req) == 0
    capsys.readouterr()
    assert run(fake, config, tmp_path, "community-status", "--require-complete") == 0
    assert json.loads(capsys.readouterr().out)["complete"] is True


def test_cannot_accept_a_request_for_another_record(fake, config, tmp_path, data_dir):
    publish_release(fake, config, tmp_path, data_dir)
    fake.requests_db["other"] = {
        "id": "other", "type": "community-inclusion", "status": "submitted",
        "topic": {"record": "99999"}, "receiver": {"community": "sip-sandbox"},
    }  # fmt: skip
    state = state_of(tmp_path)
    client = z.ZenodoClient(API, TOKEN, opener=fake)
    with pytest.raises(z.ZenodoError, match="not for this release"):
        z.accept_community_request(client, {**state, "request_id": None}, "other", "other")
    assert fake.requests_db["other"]["status"] == "submitted"


def test_release_without_community_is_complete_when_published(fake, tmp_path, data_dir):
    cfg = tmp_path / "nocomm.json"
    cfg.write_text(json.dumps(release_doc(community=None)))
    for step in ("draft", "upload"):
        run(fake, cfg, tmp_path, step)
    run(fake, cfg, tmp_path, "publish", "--approve", fingerprint_of(cfg, data_dir))
    assert run(fake, cfg, tmp_path, "community-status", "--require-complete") == 0
    assert fake.requests_db == {}


def test_manifest_matches_published_record(fake, config, tmp_path, data_dir):
    publish_release(fake, config, tmp_path, data_dir)
    req = next(iter(fake.requests_db))
    run(fake, config, tmp_path, "community-accept", "--approve-accept", req)
    out = tmp_path / "m.json"
    assert run(fake, config, tmp_path, "manifest", "-o", str(out)) == 0
    m = json.loads(out.read_text())
    assert m["community_complete"] is True and m["license"] == "cc-by-nc-nd-4.0"
    assert m["doi"].startswith("10.5072/") and m["concept_doi"] != m["doi"]
    assert {f["name"] for f in m["files"]} == {"POP1.freqs.gz", "POP2.freqs.gz", "README.md"}
    assert all(f["matches_local"] and len(f["sha256"]) == 64 for f in m["files"])
    assert all(f["download_url"].startswith(API + "/records/") for f in m["files"])
    assert "/Users/" not in out.read_text() and str(tmp_path) not in out.read_text()


def test_new_version_is_explicit_and_keeps_history(fake, config, tmp_path, data_dir):
    publish_release(fake, config, tmp_path, data_dir)
    first = state_of(tmp_path)
    assert run(fake, config, tmp_path, "new-version") == 0
    second = state_of(tmp_path)
    assert second["deposition_id"] != first["deposition_id"]
    assert second["history"][0]["doi"] == first["doi"]
    assert "published" not in second


# ---- secrets -----------------------------------------------------------------------------


def test_token_only_in_authorization_header(fake, config, tmp_path, data_dir, capsys):
    publish_release(fake, config, tmp_path, data_dir)
    run(fake, config, tmp_path, "status")
    with pytest.raises(SystemExit) as exc:
        run(fake, config, tmp_path, "community-accept", "--approve-accept", "nope")
    outputs = capsys.readouterr()
    everything = outputs.out + outputs.err + str(exc.value)
    for f in (tmp_path / "state").rglob("*"):
        if f.is_file():
            everything += f.read_text()
    assert TOKEN not in everything
    assert all(a == f"Bearer {TOKEN}" for a in fake.auth_seen)


def test_error_messages_do_not_contain_the_token(fake, config, tmp_path):
    fake.token = "something-else"  # server rejects our token
    with pytest.raises(SystemExit) as exc:
        run(fake, config, tmp_path, "draft")
    assert TOKEN not in str(exc.value) and "401" in str(exc.value)


def test_client_refuses_to_send_credentials_to_another_host(fake):
    client = z.ZenodoClient(API, TOKEN, opener=fake)
    with pytest.raises(z.ZenodoError, match="another host"):
        client.request("GET", "https://evil.example/api/deposit/depositions")
    assert fake.calls == []


def test_redirect_to_another_host_drops_authorization():
    import urllib.request

    handler = z._SameOriginRedirects()
    req = urllib.request.Request(f"{API}/x", headers={"Authorization": f"Bearer {TOKEN}"})
    new = handler.redirect_request(req, None, 302, "Found", {}, "https://elsewhere.example/y")
    assert new is not None and not new.has_header("Authorization")
    same = handler.redirect_request(req, None, 302, "Found", {}, f"{API}/y")
    assert same.has_header("Authorization")


def test_token_with_whitespace_or_missing_is_rejected(monkeypatch):
    with pytest.raises(z.ConfigError):
        z.ZenodoClient(API, "bad token")
    monkeypatch.delenv("ZENODO_SANDBOX_TOKEN")
    with pytest.raises(z.ConfigError, match="not set"):
        z.token_from_env("ZENODO_SANDBOX_TOKEN")


def test_network_errors_become_clean_errors(config, tmp_path):
    def boom(request, timeout=None):
        raise urllib.error.URLError(f"cannot connect with {TOKEN}")  # even if a library leaks it

    client = z.ZenodoClient(API, TOKEN, opener=boom, retries=2, backoff=0)
    with pytest.raises(z.ZenodoError) as exc:
        client.request("GET", "/deposit/depositions")
    assert TOKEN not in str(exc.value)


def test_upload_timeout_grows_with_file_size(fake, tmp_path):
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 10_000)
    client = z.ZenodoClient(API, TOKEN, opener=fake, timeout=60, upload_min_rate=100)
    _, dep = client.request("POST", "/deposit/depositions")
    client.request("PUT", f"{API}/files/bucket-{dep['id']}/big.bin", body_file=big)
    client.request("GET", "/deposit/depositions")
    put = [t for m, t in fake.timeouts if m == "PUT"][0]
    get = [t for m, t in fake.timeouts if m == "GET"][0]
    assert put == 120 + 10_000 / 100  # scaled for the 10 kB file at an assumed 100 B/s
    assert get == 60  # ordinary requests keep the configured timeout
