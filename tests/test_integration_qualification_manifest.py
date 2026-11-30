"""The integration qualification manifest (qualification/integrations/): schema, every validator rule with a failing example, git rules on a throwaway
repository, deterministic generation, release derivation, promotion by a new record only, the migration importer, and a scan of the committed records.

The git rules run here against a repository built in a temporary directory, so this file needs no history of the real repository. The same rules run on the
real records, with the full history, in .github/workflows/integration-qualification.yml.
"""
from __future__ import annotations

import copy
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from qualification.integrations import RECORDS_DIR, RELEASES_FILE, SNAPSHOT_FILE, generate, gitcheck, importer, records as rec_mod
from qualification.integrations.records import load_records, validate_record, validate_set

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
SHA2 = "b" * 40
DIG = "sha256:" + "c" * 64
RUN_URL = "https://github.com/redevops-io/agentic-os/actions/runs/123456"


def fixture_record(**over):
    rec = {
        "schema": "redevops.integration-qualification/v1", "id": "demo-thing-fixture", "connector": "demo",
        "component": {"name": "demo thing", "kind": "product-component", "paths": ["pkg/thing.py"]},
        "operations": [{"name": "thing.read", "access": "read", "result": "read from a simulator"}],
        "implementation": {"commit": SHA, "ref": "feat/x", "product": "integration-layer"},
        "service": None, "class": "fixture-tested", "run": None, "data": "synthetic",
        "evidence": [{"kind": "test-code", "path": "tests/test_thing.py", "commit": SHA}],
        "simulated": ["the provider"], "limitations": ["fixtures only"],
        "public_text": {"title": "Demo thing: tested with fixtures", "verified": "It passes its tests against a simulator."},
    }
    rec.update(over)
    return rec


def real_record(**over):
    rec = fixture_record(
        id="demo-thing-real", **{"class": "real-service-tested"},
        service={"product": "demo", "version": "1.2.3", "edition": "community", "deployment": "self-hosted-throwaway",
                 "images": [{"ref": f"demo/demo:1.2.3@{DIG}", "digest": DIG}]},
        run={"id": "r1", "date": "2026-11-30", "where": "developer-machine", "url": None, "passed": 10, "failed": 0, "skipped": None},
        exercised_paths=["pkg/thing.py"],
    )
    rec.update(over)
    return rec


def errors(rec):
    return validate_record(copy.deepcopy(rec))


def has(rec, text):
    got = errors(rec)
    assert any(text in e for e in got), f"expected an error containing {text!r}, got {got}"


# ---------------------------------------------------------------------------------------------------------------- structure


def test_a_valid_fixture_record_and_a_valid_real_record_pass():
    assert errors(fixture_record()) == []
    assert errors(real_record()) == []


def test_the_schema_file_and_the_validator_share_one_vocabulary():
    schema = json.loads((ROOT / "qualification/integrations/schema.json").read_text())
    assert schema["properties"]["class"]["enum"] == list(rec_mod.CLASSES)
    assert set(schema["required"]) <= set(schema["properties"])
    assert set(rec_mod.RECORD_KEYS) == set(schema["properties"])


@pytest.mark.parametrize("key", ["id", "connector", "component", "operations", "implementation", "class", "data", "evidence", "simulated", "limitations", "public_text"])
def test_a_missing_required_field_is_refused(key):
    rec = fixture_record()
    del rec[key]
    has(rec, f"missing {key}")


def test_unknown_fields_and_a_wrong_schema_are_refused():
    has(fixture_record(surprise=1), "unknown field surprise")
    has(fixture_record(schema="other/v1"), "schema must be")


def test_ids_connector_and_the_file_name_are_stable():
    has(fixture_record(id="Bad_Id"), "id must be lowercase")
    has(fixture_record(connector="Twenty"), "connector must be a stable lowercase id")
    rec = fixture_record()
    rec["__file__"] = "other.yaml"
    has(rec, "file is <id>.yaml")
    a, b = fixture_record(), fixture_record()
    assert any("used twice" in e for e in validate_set([a, b]))


def test_releases_are_never_typed():
    rec = fixture_record()
    rec["implementation"]["releases"] = ["v1.0.0"]
    has(rec, "never typed")
    rec = fixture_record()
    rec["implementation"]["in_published_release"] = True
    has(rec, "never typed")


def test_the_commit_must_be_a_full_hash():
    rec = fixture_record()
    rec["implementation"]["commit"] = "32cd76a"
    has(rec, "40-hex")


def test_operations_need_name_access_and_result():
    has(fixture_record(operations=[{"name": "x", "access": "delete", "result": "r"}]), "access is one of")
    has(fixture_record(operations=[{"name": "x", "access": "read"}]), "exactly name, access and result")


def test_limitations_and_public_text_are_required_and_plain():
    has(fixture_record(limitations=[]), "limitations must say")
    has(fixture_record(public_text={"title": "t", "verified": ""}), "public_text needs")
    has(fixture_record(public_text={"title": "Run `x`", "verified": "v"}), "plain English")


# ---------------------------------------------------------------------------------------------------------------- class rules


def test_a_class_above_fixture_needs_a_run_a_service_and_images():
    has(real_record(run=None), "needs a run")
    has(real_record(service=None), "needs the service")
    rec = real_record()
    rec["service"]["images"] = []
    has(rec, "needs the images")


def test_an_image_needs_a_digest_or_a_published_name_with_a_tag():
    rec = real_record()
    rec["service"]["images"] = [{"ref": "demo/demo:1.2.3", "digest": None}]
    assert errors(rec) == []
    rec["service"]["images"] = [{"ref": "demo/demo", "digest": None}]
    has(rec, "published image name with a tag")
    rec["service"]["images"] = [{"ref": "demo/demo:1", "digest": "sha256:short"}]
    has(rec, "sha256:<64 hex>")
    rec["service"]["images"] = [{"ref": f"demo/demo:1@{DIG}", "digest": "sha256:" + "d" * 64}]
    has(rec, "disagree")


def test_the_deployment_must_match_the_class():
    rec = real_record()
    rec["service"]["deployment"] = "production"
    has(rec, "rests on a self-hosted-throwaway deployment")
    rec = real_record(**{"class": "production-verified"}, data="synthetic")
    rec["service"]["deployment"] = "production"
    has(rec, "cannot rest on synthetic data")
    has(real_record(data="production"), "production data belongs")


def test_a_run_must_have_executed_something_and_not_failed():
    rec = real_record()
    rec["run"].update(passed=0, failed=0)
    has(rec, "executed nothing")
    rec["run"].update(passed=9, failed=1)
    has(rec, "cannot rest on a run with failures")
    rec["run"].update(passed=None, failed=None)
    has(rec, "passed and failed counts")


def test_counts_must_be_consistent_and_skipped_null_means_not_recorded():
    rec = real_record()
    rec["run"].update(passed=10, failed=0, skipped=None, total=12)
    has(rec, "skipped is not recorded")
    rec["run"].update(skipped=2, total=12)
    assert errors(rec) == []
    rec["run"].update(skipped=1, total=12)
    has(rec, "is not passed + failed + skipped")
    rec["run"].update(passed=-1)
    has(rec, "must be a count or null")
    rec = real_record()
    del rec["run"]["skipped"]
    has(rec, "run.skipped is required (null means not recorded)")


def test_a_public_ci_run_names_its_url_and_lists_it_as_evidence():
    rec = real_record()
    rec["run"].update(where="public-ci", url=None)
    has(rec, "names its run URL")
    rec["run"]["url"] = RUN_URL
    has(rec, "also be in evidence as a ci-run")
    rec["evidence"].append({"kind": "ci-run", "url": RUN_URL})
    assert errors(rec) == []


def test_a_report_alone_is_not_evidence_for_a_class_above_fixture():
    rec = real_record(evidence=[{"kind": "public-report", "path": "docs/x.md", "commit": SHA}])
    has(rec, "test code or a CI run")


def test_evidence_needs_a_commit_and_a_relative_path():
    has(fixture_record(evidence=[{"kind": "test-code", "path": "tests/t.py"}]), "needs the full commit")
    has(fixture_record(evidence=[{"kind": "test-code", "path": "../x.py", "commit": SHA}]), "not a repository-relative path")
    has(fixture_record(evidence=[]), "at least one public item")


# ---------------------------------------------------------------------------------------------------------------- harness and product adapters


def harness_record(**over):
    rec = real_record(
        id="demo-harness-real", component={"name": "harness adapter", "kind": "test-harness-adapter", "paths": ["packaging/acceptance/real_services/demo_boundary.py"]},
        qualifies_product_adapter=False, exercised_paths=["pkg/verifier.py"],
    )
    rec.update(over)
    return rec


def test_a_harness_adapter_record_is_valid_only_when_it_says_it_qualifies_nothing():
    assert errors(harness_record()) == []
    rec = harness_record()
    del rec["qualifies_product_adapter"]
    has(rec, "qualifies_product_adapter: false")
    has(harness_record(qualifies_product_adapter=True), "qualifies_product_adapter: false")


def test_a_harness_adapter_cannot_live_in_product_code():
    rec = harness_record()
    rec["component"]["paths"] = ["agentic_os/integration/chatwoot_adapter.py"]
    has(rec, "lives in the harness")


def test_only_a_harness_record_carries_the_harness_flag():
    has(real_record(qualifies_product_adapter=False), "belongs to test-harness-adapter records only")


def test_a_product_record_above_fixture_must_show_what_the_run_executed():
    rec = real_record()
    del rec["exercised_paths"]
    has(rec, "lists exercised_paths")
    has(real_record(exercised_paths=["pkg/other.py"]), "not shown to have executed")
    rec = real_record(exercised_paths=["packaging/acceptance/x.py", "pkg/thing.py"])
    has(rec, "names product code, not harness code")


def test_a_product_adapter_cannot_borrow_the_run_of_a_harness_adapter():
    """The Chatwoot case: the run drove a harness-local adapter, so a product record claiming the same run and commit is refused."""
    harness = harness_record()
    product = real_record(id="demo-adapter-real")
    got = validate_set([harness, product])
    assert any("a harness adapter never qualifies a product adapter" in e for e in got), got
    other_run = copy.deepcopy(product)
    other_run["run"]["id"] = "r2"
    assert validate_set([harness, other_run]) == []


def test_the_w2_chatwoot_adapter_stays_fixture_tested_in_the_committed_records():
    records, errs = load_records()
    assert errs == []
    w2 = [r for r in records if "agentic_os/integration/chatwoot_adapter.py" in r["component"]["paths"]]
    assert w2, "the W2 Chatwoot adapter has a record"
    assert {r["class"] for r in w2} == {"fixture-tested"}
    assert all(any("own real-service run" in lim for lim in r["limitations"]) for r in w2)
    harness = [r for r in records if r["component"]["kind"] == "test-harness-adapter" and r["connector"] == "chatwoot"]
    assert harness and all(r["qualifies_product_adapter"] is False for r in harness)


# ---------------------------------------------------------------------------------------------------------------- workflows


def workflow_record(**over):
    rec = fixture_record(component={"name": "wf", "kind": "workflow", "paths": ["pkg/thing.py"]}, end_to_end=False)
    rec.update(over)
    return rec


def test_a_workflow_record_states_end_to_end_and_it_is_false_with_anything_simulated():
    assert errors(workflow_record()) == []
    rec = workflow_record()
    del rec["end_to_end"]
    has(rec, "says end_to_end")
    has(workflow_record(end_to_end=True), "end_to_end must be false while anything in simulated[]")
    has(workflow_record(end_to_end=True, simulated=[]), "end_to_end true needs a class above fixture-tested")
    has(fixture_record(end_to_end=False), "belongs to workflow records only")
    ok = real_record(component={"name": "wf", "kind": "workflow", "paths": ["pkg/thing.py"]}, end_to_end=True, simulated=[])
    assert errors(ok) == []


# ---------------------------------------------------------------------------------------------------------------- private markers


@pytest.mark.parametrize("text", [
    "/Users/someone/qualification/run", "see /home/dev/notes", "~/qualification/integrations-assessment/x", "in /private/tmp/x", "C:\\Users\\x",
    "run-20261130-152814", "the qualification/ workspace", "https://user:pw@example.com/x", "integrations-assessment",
])
def test_private_markers_are_refused_anywhere_in_a_record(text):
    has(fixture_record(limitations=[text]), "contains")
    rec = fixture_record()
    rec["public_text"]["verified"] = text
    has(rec, "contains")


def test_an_evidence_path_into_a_private_workspace_is_refused():
    has(fixture_record(evidence=[{"kind": "test-code", "path": "qualification/runs/x.json", "commit": SHA}]), "private")


def test_the_committed_records_carry_no_private_marker_and_are_valid():
    records, errs = load_records()
    assert errs == [] and records
    assert validate_set(records) == []
    for p in RECORDS_DIR.glob("*.yaml"):
        text = p.read_text(encoding="utf-8")
        for rx, what in rec_mod.PRIVATE_MARKERS:
            assert not rx.search(text), f"{p.name} contains {what}"
        assert p.name == yaml.safe_load(text)["id"] + ".yaml"


def test_every_committed_record_is_plain_data_for_the_site():
    for r in load_records()[0]:
        assert r["public_text"]["title"] and r["public_text"]["verified"]
        for op in r["operations"]:
            assert op["access"] in ("read", "write", "webhook") and op["result"]
        if r["run"]:
            assert "skipped" in r["run"]


# ---------------------------------------------------------------------------------------------------------------- git rules on a throwaway repository


def _git(repo, *args):
    cmd = ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, f"git {args}: {res.stderr}"
    return res.stdout.strip()


class _Repo:
    """A throwaway repository: a path, plus the commits the tests talk about."""

    def __init__(self, path):
        self.path = path

    def __fspath__(self):
        return str(self.path)

    def __str__(self):
        return str(self.path)

    def __truediv__(self, other):
        return self.path / other


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "pkg").mkdir()
    (r / "tests").mkdir()
    (r / "pkg/thing.py").write_text("x = 1\n")
    (r / "tests/test_thing.py").write_text("def test_x(): pass\n")
    _git(r, "add", "pkg", "tests")
    _git(r, "commit", "-q", "-m", "one")
    one = _git(r, "rev-parse", "HEAD")
    (r / "pkg/later.py").write_text("y = 1\n")
    _git(r, "add", "pkg")
    _git(r, "commit", "-q", "-m", "two")
    two = _git(r, "rev-parse", "HEAD")
    _git(r, "tag", "v1.0.0", one)           # a release that contains `one` only
    _git(r, "update-ref", "refs/remotes/origin/main", two)
    _git(r, "checkout", "-q", "-b", "dev")
    (r / "pkg/dev.py").write_text("z = 1\n")
    _git(r, "add", "pkg")
    _git(r, "commit", "-q", "-m", "dev only, never pushed")
    dev = _git(r, "rev-parse", "HEAD")
    out = _Repo(r)
    out.one, out.two, out.dev = one, two, dev
    return out


def with_commit(rec, sha):
    rec = copy.deepcopy(rec)
    rec["implementation"]["commit"] = sha
    for ev in rec["evidence"]:
        if "commit" in ev:
            ev["commit"] = sha
    return rec


def test_git_rules_accept_a_public_commit_with_its_files(repo):
    assert gitcheck.validate_git([with_commit(fixture_record(), repo.one)], repo) == []


def test_a_commit_that_does_not_exist_is_refused(repo):
    got = gitcheck.validate_git([fixture_record()], repo)
    assert any("does not exist" in e for e in got), got


def test_a_commit_on_no_public_ref_is_refused(repo):
    got = gitcheck.validate_git([with_commit(fixture_record(), repo.dev)], repo)
    assert any("not an ancestor of any public ref" in e for e in got), got


def test_a_component_or_evidence_path_missing_at_its_commit_is_refused(repo):
    rec = with_commit(fixture_record(), repo.one)
    rec["component"]["paths"] = ["pkg/later.py"]   # exists at `two`, not at `one`
    rec["evidence"][0]["path"] = "tests/test_missing.py"
    got = gitcheck.validate_git([rec], repo)
    assert any("pkg/later.py does not exist at implementation.commit" in e for e in got), got
    assert any("tests/test_missing.py does not exist" in e for e in got), got


# ---------------------------------------------------------------------------------------------------------------- releases and the snapshot


RELEASES_DOC = lambda repo: {  # noqa: E731
    "schema": "redevops.integration-releases/v1", "repository": "x/y", "source": "test", "excluded_drafts_and_prereleases": 0,
    "releases": [{"tag": "v1.0.0", "commit": repo.one, "published_at": "2026-11-01T00:00:00Z"}],
}


def test_release_inclusion_is_derived_from_ancestry_and_a_dev_commit_never_carries_a_release(repo):
    doc = RELEASES_DOC(repo)
    inside = with_commit(fixture_record(), repo.one)
    after = with_commit(fixture_record(id="demo-after-fixture"), repo.two)   # public, but newer than the release
    dev = with_commit(fixture_record(id="demo-dev-fixture"), repo.dev)
    snap = generate.build_snapshot([inside, after, dev], doc, repo)
    by_id = {r["id"]: r["implementation"] for r in snap["records"]}
    assert by_id["demo-thing-fixture"]["releases"] == ["v1.0.0"] and by_id["demo-thing-fixture"]["in_published_release"] is True
    assert by_id["demo-after-fixture"] == {**by_id["demo-after-fixture"], "releases": [], "in_published_release": False}
    assert by_id["demo-dev-fixture"]["releases"] == [] and by_id["demo-dev-fixture"]["in_published_release"] is False


def test_the_snapshot_is_deterministic_and_states_what_it_was_generated_from(repo):
    doc = RELEASES_DOC(repo)
    recs = [with_commit(fixture_record(id="demo-b-fixture"), repo.one), with_commit(fixture_record(id="demo-a-fixture"), repo.one)]
    first = generate.canonical(generate.build_snapshot(recs, doc, repo))
    second = generate.canonical(generate.build_snapshot(list(reversed(recs)), copy.deepcopy(doc), repo))
    assert first == second
    snap = json.loads(first)
    assert [r["id"] for r in snap["records"]] == ["demo-a-fixture", "demo-b-fixture"]
    assert snap["source"]["releases_list"]["published_releases"] == doc["releases"]
    assert snap["source"]["releases_list"]["sha256"] and snap["source"]["records_sha256"]
    assert "Users" not in first and "timestamp" not in first
    stamped = generate.build_snapshot(recs, doc, repo, stamp_head=True)
    assert stamped["source"]["git_head"] == repo.dev and snap["source"]["git_head"] is None


def test_an_invalid_set_writes_no_snapshot(tmp_path):
    (tmp_path / "bad.yaml").write_text("id: bad\n")
    text, errs = generate.render_snapshot(tmp_path, RELEASES_FILE, ROOT)
    assert text == "" and errs


def test_refresh_leaves_out_drafts_and_prereleases(monkeypatch, repo):
    listing = "v1.0.0\tfalse\tfalse\t2026-11-01T00:00:00Z\nv2.0.0-rc1\tfalse\ttrue\t2026-11-02T00:00:00Z\nv3.0.0\ttrue\tfalse\t\n"
    real_run = subprocess.run

    def fake(cmd, *a, **kw):
        if cmd[0] == "gh":
            return subprocess.CompletedProcess(cmd, 0, listing, "")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(generate.subprocess, "run", fake)
    doc = generate.fetch_published_releases("x/y", repo)
    assert [r["tag"] for r in doc["releases"]] == ["v1.0.0"] and doc["excluded_drafts_and_prereleases"] == 2
    assert doc["releases"][0]["commit"] == repo.one


def test_the_committed_releases_list_lists_no_draft_or_prerelease():
    doc, errs = gitcheck.load_releases()
    assert errs == []
    assert doc["releases"] and all(set(r) == {"tag", "commit", "published_at"} for r in doc["releases"])
    assert not [r["tag"] for r in doc["releases"] if re.search(r"-(rc|alpha|beta|pre)", r["tag"])]


def test_the_committed_snapshot_matches_the_records_and_the_releases_list():
    """Byte equality of the derived release fields needs the full history and is checked by the integration-qualification workflow; here everything
    else is compared, so a record edited without regenerating is caught on every run."""
    snap = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
    records = [rec_mod.strip_meta(r) for r in load_records()[0]]
    assert snap["source"]["records_sha256"] == generate.sha256_text(generate.canonical(sorted(records, key=lambda r: r["id"])))
    doc, _ = gitcheck.load_releases()
    assert snap["source"]["releases_list"]["published_releases"] == doc["releases"]
    assert snap["source"]["releases_list"]["sha256"] == generate.sha256_text(generate.canonical(doc))
    assert snap["source"]["git_head"] is None
    committed = {r["id"]: r for r in snap["records"]}
    tags = {r["tag"] for r in doc["releases"]}
    for rec in records:
        got = copy.deepcopy(committed[rec["id"]])
        derived = got["implementation"].pop("releases"), got["implementation"].pop("in_published_release")
        assert got == rec
        assert set(derived[0]) <= tags and derived[1] == bool(derived[0])


# ---------------------------------------------------------------------------------------------------------------- promotion by a new record


def _write_records(repo, recs):
    d = repo / "qualification/integrations/records"
    d.mkdir(parents=True, exist_ok=True)
    for r in recs:
        (d / f"{r['id']}.yaml").write_text(yaml.safe_dump(r, sort_keys=False))


def test_a_merged_record_cannot_be_promoted_edited_or_deleted_only_superseded(repo):
    old = with_commit(fixture_record(), repo.one)
    _write_records(repo, [old])
    _git(repo, "add", "qualification")
    _git(repo, "commit", "-q", "-m", "records")
    _git(repo, "update-ref", "refs/remotes/origin/base", _git(repo, "rev-parse", "HEAD"))
    base = "refs/remotes/origin/base"
    # unchanged
    assert gitcheck.validate_immutable([old], base, repo) == []
    # wording may be corrected
    reworded = copy.deepcopy(old)
    reworded["public_text"]["verified"] = "A clearer sentence."
    assert gitcheck.validate_immutable([reworded], base, repo) == []
    # the class moving up on the same record is refused
    promoted = copy.deepcopy(old)
    promoted["class"] = "real-service-tested"
    got = gitcheck.validate_immutable([promoted], base, repo)
    assert any("class changed after the record was merged" in e for e in got), got
    # a changed run or commit is refused
    moved = copy.deepcopy(old)
    moved["implementation"]["commit"] = repo.two
    assert any("implementation.commit changed" in e for e in gitcheck.validate_immutable([moved], base, repo))
    # deletion is refused; a NEW record beside it is how a class moves
    assert any("was removed" in e for e in gitcheck.validate_immutable([], base, repo))
    newer = with_commit(real_record(id="demo-thing-real-2"), repo.one)
    assert gitcheck.validate_immutable([old, newer], base, repo) == []


# ---------------------------------------------------------------------------------------------------------------- legacy view and migration


def test_the_legacy_status_view_is_generated_from_records_and_parses():
    records = [rec_mod.strip_meta(r) for r in load_records()[0]]
    text = generate.render_status_view(records)
    assert text.startswith("# Integration status") and "GENERATED" in text
    doc = yaml.safe_load(text)
    assert doc["contract_version"] == "integration-status/v1" and doc["classes"] == list(rec_mod.CLASSES)
    assert len(doc["items"]) == len(records)
    assert {i["class"] for i in doc["items"]} <= set(rec_mod.CLASSES)
    assert all({"provider", "aspect", "class", "evidence", "note"} <= set(i) for i in doc["items"])
    assert generate.render_status_view(list(reversed(records))) == text


def test_the_importer_makes_fixture_records_only_for_what_it_can_show(repo):
    status = {
        "contract_version": "integration-status/v1",
        "items": [
            {"provider": "demo", "aspect": "webhook.ingress", "class": "fixture-tested", "evidence": ["tests/test_thing.py", "tests/gone.py"], "note": "signature checked by the test"},
            {"provider": "*", "aspect": "durable_inbox", "class": "fixture-tested", "evidence": ["tests/test_thing.py"], "note": "survives a crash"},
            {"provider": "demo", "aspect": "crm", "class": "real-service-tested", "evidence": ["tests/test_thing.py"], "note": "ran against the real thing", "recorded_run": "run-20261130-152814"},
            {"provider": "demo", "aspect": "noevidence", "class": "fixture-tested", "evidence": ["tests/gone.py"], "note": "x"},
            {"provider": "demo", "aspect": "private", "class": "fixture-tested", "evidence": ["tests/test_thing.py"], "note": "kept in ~/qualification/run"},
        ],
    }
    p = repo / "agentic_os/integrations/business"
    p.mkdir(parents=True)
    (p / "integration_status.yaml").write_text(yaml.safe_dump(status))
    _git(repo, "checkout", "-q", "main")
    _git(repo, "add", "agentic_os")
    _git(repo, "commit", "-q", "-m", "status")
    _git(repo, "update-ref", "refs/remotes/origin/status", _git(repo, "rev-parse", "HEAD"))
    result = importer.plan("refs/remotes/origin/status", repo)
    ids = {r["id"] for r in result["records"]}
    assert ids == {"imported-demo-webhook-ingress", "imported-platform-durable-inbox"}
    for r in result["records"]:
        assert r["class"] == "fixture-tested" and r["run"] is None and r["service"] is None
        assert validate_record(r) == []
        assert gitcheck.validate_git([r], repo) == []
    reasons = dict(result["skipped"])
    assert "needs its own hand-written record" in reasons["demo/crm"]
    assert "none of its evidence files exist" in reasons["demo/noevidence"]
    assert "private" in reasons["demo/private"] or "path" in reasons["demo/private"]
    written = importer.write_records(result["records"], repo / "out") if (repo / "out").mkdir() is None else []
    assert len(written) == 2 and all(w.read_text().startswith("schema:") for w in written)


def test_the_importer_refuses_a_branch_that_is_not_public(repo):
    status = {"items": [{"provider": "demo", "aspect": "a", "class": "fixture-tested", "evidence": ["tests/test_thing.py"], "note": "n"}]}
    (repo / "agentic_os/integrations/business").mkdir(parents=True)
    (repo / "agentic_os/integrations/business/integration_status.yaml").write_text(yaml.safe_dump(status))
    _git(repo, "add", "agentic_os")
    _git(repo, "commit", "-q", "-m", "unpushed status")
    with pytest.raises(ValueError, match="not on a public ref"):
        importer.plan("HEAD", repo)


# ---------------------------------------------------------------------------------------------------------------- CI


def test_the_ci_check_exists_validates_with_git_and_publishes_nothing():
    wf = (ROOT / ".github/workflows/integration-qualification.yml").read_text()
    assert "fetch-depth: 0" in wf and "validate --git" in wf and "--check-snapshot" in wf
    assert re.search(r"permissions:\s*\n\s*contents: read", wf)
    for banned in ("docker push", "gh release", "twine", "pypi", "packages: write", "id-token", "upload-artifact"):
        assert banned not in wf.lower(), banned
