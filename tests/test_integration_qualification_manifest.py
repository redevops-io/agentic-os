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
        "service": None, "subject": "repository-code", "class": "fixture-tested", "run": None, "data": "synthetic",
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


@pytest.mark.parametrize("key", ["id", "connector", "component", "operations", "implementation", "subject", "class", "data", "evidence", "simulated", "limitations", "public_text"])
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
    rec["service"]["images"] = [{"ref": "demo/demo:1.2.3", "digest": None, "digest_note": "not in the run log"}]
    assert errors(rec) == []
    rec["service"]["images"] = [{"ref": "demo/demo", "digest": None, "digest_note": "not in the run log"}]
    has(rec, "published image name with a tag")
    rec["service"]["images"] = [{"ref": "demo/demo:1", "digest": "sha256:short"}]
    has(rec, "sha256:<64 hex>")
    rec["service"]["images"] = [{"ref": f"demo/demo:1@{DIG}", "digest": "sha256:" + "d" * 64}]
    has(rec, "disagree")


def test_a_null_digest_needs_a_note_saying_why():
    rec = real_record()
    rec["service"]["images"] = [{"ref": "demo/demo:1.2.3", "digest": None}]
    has(rec, "needs a digest_note")
    rec["service"]["images"] = [{"ref": "demo/demo:1.2.3", "digest": None, "digest_note": "the run log did not print it"}]
    assert errors(rec) == []
    rec["service"]["images"] = [{"ref": f"demo/demo:1@{DIG}", "digest": DIG, "digest_note": "x"}]
    has(rec, "digest_note belongs to an image with no digest")


def test_a_published_images_record_is_identified_by_digests_and_needs_a_run():
    rec = real_record(subject="published-images")
    assert errors(rec) == []
    has(fixture_record(subject="published-images"), "class above fixture-tested")
    rec["service"]["images"] = [{"ref": "demo/demo:1.2.3", "digest": None, "digest_note": "n"}]
    has(rec, "every image needs one")
    has(real_record(subject="elsewhere"), "subject must be one of")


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
    """The Chatwoot case: the run drove a harness-local adapter. Keyed on connector and commit, so another run id does not get round it."""
    harness = harness_record()
    adapter = real_record(id="demo-adapter-real", component={"name": "adapter", "kind": "product-component", "paths": ["pkg/demo_adapter.py"]},
                          exercised_paths=["pkg/demo_adapter.py"])
    got = validate_set([harness, adapter])
    assert any("a harness adapter never qualifies a product adapter" in e and "Flag for review" in e for e in got), got
    other_run = copy.deepcopy(adapter)
    other_run["run"]["id"] = "r2"                      # a new run id at the same commit is not an own run
    assert any("never qualifies a product adapter" in e for e in validate_set([harness, other_run]))
    other_commit = copy.deepcopy(adapter)
    other_commit["implementation"]["commit"] = SHA2    # its own run at its own commit is
    other_commit["evidence"][0]["commit"] = SHA2
    assert validate_set([harness, other_commit]) == []


def test_a_product_record_at_the_harness_commit_may_claim_only_what_the_harness_run_executed():
    harness = harness_record()
    verifier = real_record(id="demo-verifier-real", exercised_paths=["pkg/verifier.py"], component={"name": "verifier", "kind": "product-component", "paths": ["pkg/verifier.py"]})
    assert validate_set([harness, verifier]) == []
    other = real_record(id="demo-other-real", exercised_paths=["pkg/thing.py"])
    assert any("needs its own run" in e for e in validate_set([harness, other]))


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
    ok = real_record(component={"name": "wf", "kind": "workflow", "paths": ["pkg/thing.py"]}, end_to_end=True, simulated=[], providers=["demo"])
    assert errors(ok) == []


def _w1_pair():
    w1 = real_record(id="demo-w1-real", component={"name": "wf", "kind": "workflow", "paths": ["pkg/thing.py"]}, end_to_end=False,
                     simulated=["the lead source", "the message provider"])
    copy_ = copy.deepcopy(w1)
    copy_.update(id="demo-w1-real-copy", simulated=[], end_to_end=True, providers=["demo"])
    return w1, copy_


def test_a_copy_of_a_run_cannot_say_end_to_end_when_the_run_it_copies_simulated_things():
    w1, copy_ = _w1_pair()
    assert errors(copy_) == [] and errors(w1) == []                         # each is valid on its own
    got = validate_set([w1, copy_])
    assert any("demo-w1-real-copy: end_to_end true" in e and "shares its run id r1" in e for e in got), got


def test_changing_the_run_id_of_the_copy_does_not_get_round_it():
    w1, copy_ = _w1_pair()
    copy_["run"]["id"] = "r2"
    got = validate_set([w1, copy_])
    assert any("demo-w1-real-copy: end_to_end true" in e and "shares its connector and commit" in e for e in got), got
    own = copy.deepcopy(copy_)                                               # its own run: another commit and another service image
    own["implementation"]["commit"] = SHA2
    own["evidence"][0]["commit"] = SHA2
    assert validate_set([w1, own]) == []


def test_two_records_of_one_component_that_share_a_run_must_agree_on_what_was_simulated():
    a = real_record(id="demo-a-real", simulated=["the message provider"])
    b = copy.deepcopy(a)
    b.update(id="demo-b-real", simulated=["something else"])
    got = validate_set([a, b])
    assert any("disagree on what was simulated" in e for e in got), got
    b["simulated"] = list(a["simulated"])
    assert validate_set([a, b]) == []
    other_component = copy.deepcopy(b)
    other_component.update(id="demo-c-real", simulated=["x"], component={"name": "another", "kind": "product-component", "paths": ["pkg/thing.py"]})
    assert validate_set([a, other_component]) == []                         # a different component of the same run may differ


def test_the_committed_records_pass_the_shared_run_rule_and_w1_stays_not_end_to_end():
    records = load_records()[0]
    assert rec_mod._shared_run_errors(records) == []
    w1 = [r for r in records if r["id"] == "twenty-w1-lead-followup-real-20261130"][0]
    assert w1["end_to_end"] is False and w1["simulated"]


def test_end_to_end_true_names_each_real_provider_in_service_or_evidence():
    wf = {"name": "wf", "kind": "workflow", "paths": ["pkg/thing.py"]}
    no_providers = real_record(component=wf, end_to_end=True, simulated=[])
    has(no_providers, "needs providers[]")
    unnamed = real_record(component=wf, end_to_end=True, simulated=[], providers=["stripe"])
    has(unnamed, "provider stripe is not named in service or evidence")
    in_evidence = real_record(component=wf, end_to_end=True, simulated=[], providers=["stripe"])
    in_evidence["evidence"].append({"kind": "test-code", "path": "tests/test_stripe_real.py", "commit": SHA})
    assert errors(in_evidence) == []
    also_simulated = real_record(component=wf, end_to_end=True, simulated=[], providers=["demo"])
    also_simulated["simulated"] = ["the demo provider"]
    has(also_simulated, "end_to_end must be false while anything")
    only = real_record(component=wf, end_to_end=True, simulated=[], providers=["demo"])
    only["providers"] = ["demo"]
    assert errors(only) == []
    has(fixture_record(providers=["demo"]), "providers belongs to workflow records only")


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
    (r / "pkg/thing.py").write_text("x = 2\n")                   # the tested file changes
    _git(r, "add", "pkg")
    _git(r, "commit", "-q", "-m", "three")
    three = _git(r, "rev-parse", "HEAD")
    (r / "pkg/after.py").write_text("w = 1\n")                   # a commit after a desktop build and before its tag
    _git(r, "add", "pkg")
    _git(r, "commit", "-q", "-m", "four")
    four = _git(r, "rev-parse", "HEAD")
    _git(r, "update-ref", "refs/remotes/origin/main", four)
    _git(r, "checkout", "-q", "-b", "dev")
    (r / "pkg/dev.py").write_text("z = 1\n")
    _git(r, "add", "pkg")
    _git(r, "commit", "-q", "-m", "dev only, never pushed")
    dev = _git(r, "rev-parse", "HEAD")
    out = _Repo(r)
    out.one, out.two, out.three, out.four, out.dev = one, two, three, four, dev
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


LINES = {
    "kernel-source": {"description": "source releases", "ships": ["*"]},
    "desktop": {"description": "installers", "ships": []},
}


def releases_doc(repo, *which):
    allr = {
        # a kernel source release: built from the tag's commit
        "v1.0.0": {"tag": "v1.0.0", "line": "kernel-source", "tag_commit": repo.two, "build_commit": repo.two, "release_tree": None, "published_at": "2026-11-01T00:00:00Z"},
        # a desktop release built from `three`; its tag was put on `four`, a commit that is NOT in the installers
        "r-1.0.0": {"tag": "r-1.0.0", "line": "desktop", "tag_commit": repo.four, "build_commit": repo.three, "release_tree": None, "published_at": "2026-11-02T00:00:00Z"},
        "v2.0.0": {"tag": "v2.0.0", "line": "kernel-source", "tag_commit": repo.four, "build_commit": repo.four, "release_tree": None, "published_at": "2026-11-03T00:00:00Z"},
        "unknown-1": {"tag": "unknown-1", "line": "desktop", "tag_commit": repo.four, "build_commit": None, "release_tree": None, "published_at": "2026-11-04T00:00:00Z"},
    }
    return {"schema": "redevops.integration-releases/v2", "repository": "x/y", "source": "test", "excluded_drafts_and_prereleases": 0, "lines": LINES,
            "releases": [allr[w] for w in (which or ("v1.0.0", "r-1.0.0", "v2.0.0", "unknown-1"))]}


def exercised(rec, *paths):
    rec = copy.deepcopy(rec)
    rec["exercised_paths"] = list(paths)
    return rec


def derived(repo, rec, *which):
    return {d["tag"]: d for d in gitcheck.derive_releases(rec, releases_doc(repo, *which), repo)}


def test_a_desktop_release_is_derived_from_its_build_commit_not_its_tag_commit(repo):
    """The tag sits on `four` but the installers were built from `three`: a commit after the build and before the tag is in no installer."""
    after_build = with_commit(fixture_record(id="demo-after-build-fixture"), repo.four)
    got = derived(repo, after_build, "r-1.0.0")
    assert got == {}, "a commit between the build and the tag must not derive the desktop release"
    in_build = with_commit(fixture_record(id="demo-in-build-fixture"), repo.three)
    assert list(derived(repo, in_build, "r-1.0.0")) == ["r-1.0.0"]


def test_a_release_whose_build_commit_is_unknown_derives_nothing(repo):
    rec = with_commit(fixture_record(), repo.one)
    assert derived(repo, rec, "unknown-1") == {}


def test_the_relation_says_whether_the_tested_files_are_unchanged_in_the_build(repo):
    rec = exercised(with_commit(fixture_record(), repo.one), "pkg/thing.py")
    got = derived(repo, rec)
    assert got["v1.0.0"] == {"tag": "v1.0.0", "line": "kernel-source", "relation": "tested-files-unchanged", "ships_component": True}
    assert got["r-1.0.0"]["relation"] == "contains-commit-files-changed"      # thing.py changed in `three`
    assert got["v2.0.0"]["relation"] == "contains-commit-files-changed"
    # a file that did not change between the commit and a build is unchanged even though the build has other changes
    stable = exercised(with_commit(fixture_record(id="demo-stable-fixture"), repo.two), "pkg/later.py")
    stable["component"]["paths"] = ["pkg/later.py"]
    s_got = derived(repo, stable)
    assert s_got["v1.0.0"]["relation"] == s_got["r-1.0.0"]["relation"] == s_got["v2.0.0"]["relation"] == "tested-files-unchanged"


def test_in_published_release_needs_unchanged_files_in_a_line_that_ships_the_component(repo):
    stable = exercised(with_commit(fixture_record(id="demo-stable-fixture"), repo.two), "pkg/later.py")
    stable["component"]["paths"] = ["pkg/later.py"]
    desktop_only = gitcheck.derive_releases(stable, releases_doc(repo, "r-1.0.0"), repo)
    assert [d["relation"] for d in desktop_only] == ["tested-files-unchanged"] and desktop_only[0]["ships_component"] is False
    assert gitcheck.in_published_release(stable, desktop_only) is False       # the installers do not ship it: not "in a release"
    kernel = gitcheck.derive_releases(stable, releases_doc(repo, "v1.0.0"), repo)
    assert gitcheck.in_published_release(stable, kernel) is True
    changed = exercised(with_commit(fixture_record(), repo.one), "pkg/thing.py")
    only_changed = gitcheck.derive_releases(changed, releases_doc(repo, "v2.0.0"), repo)
    assert gitcheck.in_published_release(changed, only_changed) is False      # contained, but the tested file is not what was tested


def test_a_path_that_exists_in_neither_commit_is_not_called_unchanged(repo):
    """git diff --quiet says nothing changed for a path that exists nowhere; the derivation must not turn that into a claim."""
    rec = exercised(with_commit(fixture_record(), repo.one), "pkg/does_not_exist.py")
    got = derived(repo, rec, "v1.0.0")
    assert got["v1.0.0"]["relation"] == "contains-commit-files-changed"
    assert gitcheck.in_published_release(rec, list(got.values())) is False
    assert any("does not exist at implementation.commit" in e for e in gitcheck.validate_git([rec], repo))


def test_a_line_ships_only_what_the_lines_table_says():
    assert gitcheck.ships({"ships": ["*"]}, ["a/b.py"]) is True
    assert gitcheck.ships({"ships": []}, ["a/b.py"]) is False
    assert gitcheck.ships({"ships": ["agentic_os/"]}, ["agentic_os/x.py"]) is True
    assert gitcheck.ships({"ships": ["agentic_os/"]}, ["agentic_os/x.py", "apps/y.py"]) is False
    assert gitcheck.ships({"ships": ["*"]}, []) is False


def test_a_published_images_record_derives_no_release_from_ancestry(repo):
    rec = with_commit(real_record(subject="published-images", exercised_paths=["pkg/thing.py"]), repo.one)
    assert gitcheck.derive_releases(rec, releases_doc(repo), repo) == []
    assert gitcheck.in_published_release(rec, []) is None
    snap = generate.build_snapshot([rec], releases_doc(repo), repo)
    item = snap["records"][0]
    assert item["implementation"]["releases"] == [] and item["implementation"]["in_published_release"] is None
    assert item["identity"] == {"kind": "published-images", "digests": [DIG]}


def test_release_inclusion_is_derived_from_ancestry_and_a_dev_commit_never_carries_a_release(repo):
    doc = releases_doc(repo)
    inside = with_commit(fixture_record(), repo.one)
    dev = with_commit(fixture_record(id="demo-dev-fixture"), repo.dev)   # on no public ref and in no release
    snap = generate.build_snapshot([inside, dev], doc, repo)
    by_id = {r["id"]: r["implementation"] for r in snap["records"]}
    assert [d["tag"] for d in by_id["demo-thing-fixture"]["releases"]] == ["v1.0.0", "r-1.0.0", "v2.0.0"]
    assert by_id["demo-dev-fixture"]["releases"] == [] and by_id["demo-dev-fixture"]["in_published_release"] is False


def test_the_snapshot_is_deterministic_and_states_what_it_was_generated_from(repo):
    doc = releases_doc(repo)
    recs = [with_commit(fixture_record(id="demo-b-fixture"), repo.one), with_commit(fixture_record(id="demo-a-fixture"), repo.one)]
    first = generate.canonical(generate.build_snapshot(recs, doc, repo))
    second = generate.canonical(generate.build_snapshot(list(reversed(recs)), copy.deepcopy(doc), repo))
    assert first == second
    snap = json.loads(first)
    assert [r["id"] for r in snap["records"]] == ["demo-a-fixture", "demo-b-fixture"]
    assert snap["source"]["releases_list"]["published_releases"] == doc["releases"]
    assert snap["source"]["releases_list"]["lines"] == LINES
    assert snap["source"]["releases_list"]["sha256"] and snap["source"]["records_sha256"]
    assert "Users" not in first and "timestamp" not in first
    stamped = generate.build_snapshot(recs, doc, repo, stamp_head=True)
    assert stamped["source"]["git_head"] == repo.dev and snap["source"]["git_head"] is None


def test_an_invalid_set_writes_no_snapshot(tmp_path):
    (tmp_path / "bad.yaml").write_text("id: bad\n")
    text, errs = generate.render_snapshot(tmp_path, RELEASES_FILE, ROOT)
    assert text == "" and errs


def test_refresh_uses_the_signed_manifest_for_desktop_releases_and_leaves_out_drafts_and_prereleases(monkeypatch, repo):
    _git(repo, "tag", "v1.0.0", repo.two)
    _git(repo, "tag", "r-1.0.0", repo.four)
    _git(repo, "tag", "v0.6.1", repo.three)       # a desktop release that happens to carry a v tag: told apart by its manifest
    listing = (
        "v1.0.0\tfalse\tfalse\t2026-11-01T00:00:00Z\t\n"
        "r-1.0.0\tfalse\tfalse\t2026-11-02T00:00:00Z\trelease-manifest.json,x.dmg\n"
        "v0.6.1\tfalse\tfalse\t2026-11-03T00:00:00Z\trelease-manifest.json\n"
        "v2.0.0-rc1\tfalse\ttrue\t2026-11-04T00:00:00Z\t\n"
        "v3.0.0\ttrue\tfalse\t\t\n"
    )
    real_run = subprocess.run
    tree3 = _git(repo, "rev-parse", f"{repo.three}^{{tree}}")

    def fake(cmd, *a, **kw):
        if cmd[:3] == ["gh", "release", "download"]:
            commit = repo.three
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"release_commit": commit, "release_tree": tree3}), "")
        if cmd[0] == "gh":
            return subprocess.CompletedProcess(cmd, 0, listing, "")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(generate.subprocess, "run", fake)
    doc = generate.fetch_published_releases("x/y", repo)
    by_tag = {r["tag"]: r for r in doc["releases"]}
    assert set(by_tag) == {"v1.0.0", "r-1.0.0", "v0.6.1"} and doc["excluded_drafts_and_prereleases"] == 2
    assert by_tag["v1.0.0"]["line"] == "kernel-source" and by_tag["v1.0.0"]["build_commit"] == repo.two == by_tag["v1.0.0"]["tag_commit"]
    assert by_tag["r-1.0.0"]["line"] == "desktop" and by_tag["r-1.0.0"]["tag_commit"] == repo.four and by_tag["r-1.0.0"]["build_commit"] == repo.three
    assert by_tag["v0.6.1"]["line"] == "desktop"
    assert set(doc["lines"]) >= {"kernel-source", "desktop"} and doc["lines"]["desktop"]["ships"] == []
    assert gitcheck.validate_releases_git(doc, repo) == []
    # a manifest naming a tree the build commit does not have is refused
    def wrong_tree(cmd, *a, **kw):
        if cmd[:3] == ["gh", "release", "download"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"release_commit": repo.three, "release_tree": "0" * 40}), "")
        return fake(cmd, *a, **kw)
    monkeypatch.setattr(generate.subprocess, "run", wrong_tree)
    with pytest.raises(RuntimeError, match="does not have the tree"):
        generate.fetch_published_releases("x/y", repo)


def test_the_committed_releases_list_lists_no_draft_or_prerelease_and_every_desktop_release_has_its_build_commit():
    doc, errs = gitcheck.load_releases()
    assert errs == []
    assert doc["releases"] and all(set(r) == gitcheck.RELEASE_KEYS for r in doc["releases"])
    assert not [r["tag"] for r in doc["releases"] if re.search(r"-(rc|alpha|beta|pre)", r["tag"])]
    desktop = [r for r in doc["releases"] if r["line"] == "desktop"]
    assert desktop and all(r["build_commit"] for r in desktop)
    assert any(r["build_commit"] != r["tag_commit"] for r in desktop), "the r0prime tags are later than their builds"
    assert doc["lines"]["desktop"]["ships"] == [] and doc["lines"]["kernel-source"]["ships"] == ["*"]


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
    tags = {r["tag"]: r["line"] for r in doc["releases"]}
    for rec in records:
        got = copy.deepcopy(committed[rec["id"]])
        entries = got["implementation"].pop("releases")
        flag = got["implementation"].pop("in_published_release")
        got.pop("identity")
        assert got == rec
        assert all(tags[e["tag"]] == e["line"] and e["relation"] in gitcheck.RELATIONS for e in entries)
        if rec["subject"] == "published-images":
            assert entries == [] and flag is None
        else:
            assert flag == any(e["relation"] == "tested-files-unchanged" and e["ships_component"] for e in entries)


def test_no_record_claims_a_release_the_installers_do_not_contain():
    """The CrowdSec records rest on published images, so the repository's release list says nothing about them."""
    snap = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
    crowdsec = [r for r in snap["records"] if r["connector"] == "crowdsec"]
    assert crowdsec and all(r["subject"] == "published-images" and r["implementation"]["in_published_release"] is None and r["implementation"]["releases"] == [] for r in crowdsec)
    for r in snap["records"]:
        for e in r["implementation"]["releases"]:
            if e["line"] == "desktop":
                assert e["ships_component"] is False


# ---------------------------------------------------------------------------------------------------------------- promotion by a new record


def _write_records(repo, recs):
    d = repo / "qualification/integrations/records"
    d.mkdir(parents=True, exist_ok=True)
    for r in recs:
        (d / f"{r['id']}.yaml").write_text(yaml.safe_dump(r, sort_keys=False))


def _merged(repo, *recs):
    _write_records(repo, list(recs))
    _git(repo, "add", "qualification")
    _git(repo, "commit", "-q", "-m", "records")
    _git(repo, "update-ref", "refs/remotes/origin/base", _git(repo, "rev-parse", "HEAD"))
    return "refs/remotes/origin/base"


def test_a_merged_record_cannot_be_promoted_edited_or_deleted_only_superseded(repo):
    old = with_commit(fixture_record(), repo.one)
    base = _merged(repo, old)
    assert gitcheck.validate_immutable([old], base, repo) == []
    promoted = copy.deepcopy(old)
    promoted["class"] = "real-service-tested"
    assert any("class changed after the record was merged" in e for e in gitcheck.validate_immutable([promoted], base, repo))
    moved = copy.deepcopy(old)
    moved["implementation"]["commit"] = repo.two
    assert any("implementation changed" in e for e in gitcheck.validate_immutable([moved], base, repo))
    assert any("was removed" in e for e in gitcheck.validate_immutable([], base, repo))
    newer = with_commit(real_record(id="demo-thing-real-2"), repo.one)       # a NEW record beside it is how a class moves
    assert gitcheck.validate_immutable([old, newer], base, repo) == []


def test_emptying_simulated_or_setting_end_to_end_true_on_a_merged_workflow_record_is_refused(repo):
    """The attempt that used to be accepted: a merged W1 record with its simulated list emptied and end_to_end turned on, with no new run."""
    old = with_commit(workflow_record(simulated=["the CRM", "the message provider"]), repo.one)
    base = _merged(repo, old)
    emptied = copy.deepcopy(old)
    emptied["simulated"] = []
    emptied["end_to_end"] = True
    got = gitcheck.validate_immutable([emptied], base, repo)
    assert any("simulated lost an entry" in e for e in got), got
    assert any("end_to_end changed after the record was merged" in e for e in got), got
    only_flag = copy.deepcopy(old)
    only_flag["end_to_end"] = True
    assert any("end_to_end changed" in e for e in gitcheck.validate_immutable([only_flag], base, repo))
    only_empty = copy.deepcopy(old)
    only_empty["simulated"] = ["the CRM"]
    assert any("simulated lost an entry" in e for e in gitcheck.validate_immutable([only_empty], base, repo))
    # and the same record would not pass the structural rules either
    assert any("end_to_end must be false" in e for e in errors({**emptied, "simulated": ["the CRM"]}))


@pytest.mark.parametrize("field,value", [
    ("exercised_paths", ["pkg/other.py"]), ("providers", ["demo"]), ("subject", "published-images"), ("public_text", {"title": "Bigger claim", "verified": "It does more."}),
    ("data", "production"), ("run", {"id": "r9", "date": "2026-12-01", "where": "developer-machine", "url": None, "passed": 1, "failed": 0, "skipped": None}),
    ("service", {"product": "demo", "version": "9", "edition": "x", "deployment": "production", "images": []}),
    ("operations", []), ("evidence", []), ("component", {"name": "other", "kind": "app", "paths": []}), ("qualifies_product_adapter", False),
])
def test_every_field_that_bears_on_a_claim_is_frozen_once_merged(repo, field, value):
    old = with_commit(real_record(), repo.one)
    base = _merged(repo, old)
    edited = copy.deepcopy(old)
    edited[field] = value
    got = gitcheck.validate_immutable([edited], base, repo)
    assert any(f"{field} changed after the record was merged" in e for e in got), got


def test_limitations_and_simulated_may_only_gain_entries_once_merged(repo):
    old = with_commit(fixture_record(), repo.one)
    base = _merged(repo, old)
    more = copy.deepcopy(old)
    more["limitations"].append("a further limit that was found later")
    more["simulated"].append("another stand-in that was found later")
    assert gitcheck.validate_immutable([more], base, repo) == []
    fewer = copy.deepcopy(old)
    fewer["limitations"] = ["something else"]
    assert any("limitations lost an entry" in e for e in gitcheck.validate_immutable([fewer], base, repo))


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
    step = re.search(r"- name: Records, git rules and the committed snapshot\n(?P<body>(?:        .*\n)+)", wf)
    assert step and "validate --git --check-snapshot" in step["body"], "the git-backed validation is a step of its own"
    assert not re.search(r"^\s+(if|continue-on-error):", step["body"], re.M), "the git-backed validation can be neither skipped nor allowed to fail"
    assert "validate --git" in wf and wf.count("validate") >= 2
    for banned in ("docker push", "gh release", "twine", "pypi", "packages: write", "id-token", "upload-artifact"):
        assert banned not in wf.lower(), banned
