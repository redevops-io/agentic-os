"""The per-artifact release manifest (scripts/release/release_manifest.py, schema redevops.release-manifest/2) and the per-group publication (release-publish.yml).

A platform group is published on its own: a Linux-only publication needs no Windows signing run; mixed source commits are allowed only with complete provenance; every
installer is refused without a qualification record bound to its exact sha256 and its group's commit, without a real-build UI audit that has no open Blocker or Major
finding, or with a record whose harness revision is unknown or dirty; a group is "released" only once the file downloaded back from its channel was verified and used.
Every refusal has a negative control here. Static and local: nothing is contacted."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


RM = _load("release_manifest", ROOT / "scripts" / "release" / "release_manifest.py")
A, B = "a" * 40, "b" * 40                           # two source commits
TA, TB = "1" * 40, "2" * 40
HARNESS = "c" * 40
GROUP_VARIANTS = json.loads((ROOT / "packaging" / "acceptance" / "required_gates.json").read_text())["platform_groups"]["groups"]


def h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def audit(sha, commit, findings=(), **over):
    counts = {s: 0 for s in RM.SEVERITIES}
    for f in findings:
        counts[f["severity"]] += 1
    doc = {"schema": RM.AUDIT_SCHEMA, "artifact_sha256": sha, "source_commit": commit, "os_version": "Ubuntu 24.04.3 LTS", "auditor": "independent UI audit agent",
           "real_build": True, "real_ui": True, "real_credential_store": True, "scratch_instance": False, "report_sha256": "9" * 64,
           "findings_by_severity": counts, "findings": list(findings), "harness": {"scripts_sha256": "8" * 64}}
    doc.update(over)
    return doc


def journey(variant, sha, commit, harness=HARNESS, dirty=False):
    return {"schema": "redevops.integrated-journey/1", "verdict": "PASS", "qualifying": True, "repo_dirty": False, "variant": variant, "installer_sha256": sha,
            "repo_commit": commit, "harness_commit": harness, "harness_dirty": dirty}


class World:
    """An evidence root holding real record files, and a manifest that names them by sha256."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def put(self, rel, doc) -> dict:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(doc, sort_keys=True) + "\n")
        return {"path": rel, "sha256": RM.sha256_file(p)}

    def ref(self, kind, rel, doc, harness):
        return {"kind": kind, "harness": harness, **self.put(rel, doc)}

    def group(self, name, commit, tree, workflow="native-packaging.yml", run="51302906003"):
        variants = GROUP_VARIANTS[name]
        arts, signed = [], {}
        ci = "signed-containers-final" if workflow == RM.WINDOWS_SIGNING_WORKFLOW else "redevops-ubuntu-24.04"
        for v in variants:
            sha = h(name + v + commit)
            signed[v] = sha
            arts.append({"file": f"App_0.1.12_{v.split()[0]}_{v.split('(')[1][:-1]}.pkg", "role": "installer", "variant": v, "sha256": sha, "size": 1000,
                         "build_artifact": ci, "qualification": []})
        post = {"schema": "redevops.presign-record/2", "groups": [name], "stage": "postsign", "verdict": "QUALIFIED", "candidate": {"commit": commit},
                "signed_links": {v: {"unsigned_sha256": s, "signed_sha256": s} for v, s in signed.items()}, "produced_by": {"tool_sha256": "3" * 64}}
        report = {"scope": "release", "verdict": "QUALIFIED", "blocking": [], "groups": [name], "candidate_commit": commit,
                  "evidence_record": {"signed_artifacts": signed}, "tool_sha256": "3" * 64}
        p = self.ref("postsign-record", f"records/{name}/postsign-record.json", post, "sha256:" + "3" * 64)
        r = self.ref("release-gate-report", f"records/{name}/release-gate-report.json", report, "sha256:" + "3" * 64)
        for a in arts:
            a["qualification"] = [p, r, self.ref("real-build-audit", f"audits/{name}/{a['variant']}.json", audit(a["sha256"], commit), "sha256:" + "8" * 64)]
        arts.append({"file": f"sbom-{name}.cdx.json", "role": "sbom", "sha256": "4" * 64, "size": 10, "build_artifact": ci})
        return {"status": "qualified", "channel": "github-release", "source": {"commit": commit, "tree": tree},
                "build": [{"workflow": workflow, "run_id": run, "artifacts": [ci]}],
                "records": {"postsign": {k: p[k] for k in ("path", "sha256")}, "release_gate_report": {k: r[k] for k in ("path", "sha256")}}, "artifacts": arts}


def manifest(windows=False, root=None):
    w = World(root or Path(os.environ.get("TMPDIR", "/tmp")) / "rm-notes")
    doc = {"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "product": {"name": "Agentic Apps R0-prime", "version": "0.1.12"},
           "groups": {"linux-deb": w.group("linux-deb", A, TA), "linux-appimage": w.group("linux-appimage", A, TA),
                      "windows": w.group("windows", B, TB, RM.WINDOWS_SIGNING_WORKFLOW, "777") if windows else {"status": "pending", "channel": "github-release"},
                      "macos-dmg": {"status": "pending", "channel": "github-release"}}}
    return doc


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path / "evidence")
    doc = {"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "product": {"name": "Agentic Apps R0-prime", "version": "0.1.12"},
           "groups": {"linux-deb": w.group("linux-deb", A, TA), "linux-appimage": w.group("linux-appimage", A, TA),
                      "windows": {"status": "pending", "channel": "github-release"}, "macos-dmg": {"status": "pending", "channel": "github-release"}}}
    w.doc = doc
    return w


def problems(w, doc=None, groups=("linux-deb", "linux-appimage"), **kw):
    return RM.validate(doc or w.doc, list(groups) if groups else None, None, [str(w.root)], **kw)["problems"]


def first_installer(doc, group="linux-deb"):
    return next(a for a in doc["groups"][group]["artifacts"] if a["role"] == "installer")


# ── a Linux-only publication ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_linux_only_publication_plan_passes_without_a_windows_run(world):
    assert problems(world) == []
    rows = RM.sources(world.doc, ["linux-deb", "linux-appimage"])
    assert rows and all(wf == "native-packaging.yml" and run == "51302906003" for _, wf, run, _ in rows)
    assert not any(wf == RM.WINDOWS_SIGNING_WORKFLOW for _, wf, _, _ in rows)
    assert any("only a qualified group is published" in p for p in problems(world, groups=["linux-deb", "windows"]))


def guard_step():
    steps = yaml.safe_load((ROOT / ".github" / "workflows" / "release-publish.yml").read_text())["jobs"]["publish"]["steps"]
    return steps[0]["run"]


@pytest.mark.parametrize("groups,run_id,ok", [
    ("linux-deb,linux-appimage", "", True),            # no signing run: none is needed
    ("linux-deb", "", True),
    ("windows", "12345", True),
    ("windows,linux-deb", "12345", True),
    ("windows", "", False),                             # the windows group names its signing run
    ("linux-deb", "12345", False),                      # and only the windows group takes one
    ("macos-dmg", "", False),                           # the notarized dmg is staged by hand
    ("snap", "", False),
    ("linux-deb;rm -rf", "", False),
])
def test_the_dispatch_guard_needs_a_signing_run_only_for_the_windows_group(groups, run_id, ok):
    env = {"PATH": "/usr/bin:/bin", "TAG": "r0prime-v0.1.13", "GROUPS": groups, "RUN_ID": run_id, "GITHUB_REF": "refs/heads/release/0.6.0",
           "CONFIRM": f"PUBLISH r0prime-v0.1.13 {groups}"}
    r = subprocess.run(["bash", "-e", "-c", guard_step()], env=env, capture_output=True, text=True)
    assert (r.returncode == 0) == ok, r.stdout + r.stderr
    if ok:
        bad = subprocess.run(["bash", "-e", "-c", guard_step()], env={**env, "CONFIRM": "PUBLISH r0prime-v0.1.13"}, capture_output=True, text=True)
        assert bad.returncode != 0                                                             # the typed confirmation names the groups
        other = subprocess.run(["bash", "-e", "-c", guard_step()], env={**env, "GITHUB_REF": "refs/heads/main"}, capture_output=True, text=True)
        assert other.returncode != 0                                                           # dispatch from release/0.6.0 only


def test_the_publication_keeps_every_gate_and_runs_the_windows_steps_only_for_the_windows_group():
    t = (ROOT / ".github" / "workflows" / "release-publish.yml").read_text()
    doc = yaml.safe_load(t)
    t = t[t.index("    steps:"):]                                                                 # the steps, not the header that describes them
    order = ["check_freeze.py --require-frozen", "check-distribution-gate.py --platform all --distribution --about-slots", "source_commit_published",
             "release_manifest.py validate", "release_manifest.py sources", "gh run download", "release_manifest.py stage", "presign_record.py verify",
             "windows-link-check", "presign_record.py gate-report-check", "release_manifest.py verify-records", "privacy_scan.py scan --require-open --require-denylist",
             "gh release create", "THE PUBLIC RELEASE IS NOT WHAT WAS SCANNED"]
    at = [t.index(x) for x in order]
    assert at == sorted(at), order
    for step in doc["jobs"]["publish"]["steps"]:
        run = str(step.get("run", ""))
        if "signed-containers-final" in run or "post-sign-qualification" in run or "windows-nsis-script-person" in run:
            assert step["name"].startswith("The windows group only") and 'case ",$GROUPS," in *,windows,*) ;; *)' in run and "exit 0" in run
    assert "--clobber" not in t and "BUILD_COMMIT" not in t
    assert doc["jobs"]["publish"]["environment"] == "release"


# ── provenance ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("change,text", [
    (lambda g, a: g.pop("source"), "no source commit and tree"),
    (lambda g, a: g.update(build=[]), "no build provenance"),
    (lambda g, a: g["build"][0].pop("run_id"), "a workflow build names"),
    (lambda g, a: a.pop("sha256"), "no sha256 and size"),
    (lambda g, a: a.update(build_artifact="elsewhere"), "not an artifact of the group's build runs"),
    (lambda g, a: g["records"].pop("postsign"), "no owner-signed postsign record"),
    (lambda g, a: a.update(qualification=[]), "no qualification record"),
])
def test_an_artifact_without_provenance_is_refused(world, change, text):
    doc = copy.deepcopy(world.doc)
    change(doc["groups"]["linux-deb"], first_installer(doc))
    assert any(text in p for p in problems(world, doc)), problems(world, doc)


def test_a_missing_or_mismatched_per_artifact_record_refuses(world):
    doc = copy.deepcopy(world.doc)
    a = first_installer(doc)
    a["qualification"] = [r for r in a["qualification"] if r["kind"] != "postsign-record"]           # the group's own record is not among the artifact's
    assert any("post-sign record is not among" in p for p in problems(world, doc))
    doc = copy.deepcopy(world.doc)
    first_installer(doc)["qualification"][0]["sha256"] = "0" * 64                                    # another record than the one named
    assert any("is not the record named" in p for p in problems(world, doc))
    doc = copy.deepcopy(world.doc)
    first_installer(doc)["sha256"] = "5" * 64                                                        # a rebuilt installer: no record binds it
    found = problems(world, doc)
    assert any("does not qualify this installer's sha256" in p for p in found) and any("no qualification record opened here binds" in p for p in found)
    doc = copy.deepcopy(world.doc)
    first_installer(doc)["qualification"][0]["path"] = "records/nowhere.json"                        # the owner-signed record is not there
    assert any("is not in the repository" in p for p in problems(world, doc))
    doc = copy.deepcopy(world.doc)
    first_installer(doc)["qualification"][0]["path"] = "/abs/records/postsign-record.json"            # a machine's path
    assert any("must be relative" in p for p in problems(world, doc))


def test_a_record_of_another_commit_or_another_group_is_refused(world):
    a = first_installer(world.doc)
    other = journey(a["variant"], a["sha256"], B)
    a["qualification"].append(world.ref("integrated-journey", "journeys/other-commit.json", other, "git:" + HARNESS))
    assert any("another commit" in p for p in problems(world))
    a["qualification"].pop()
    post = json.loads((world.root / world.doc["groups"]["linux-deb"]["records"]["postsign"]["path"]).read_text())
    post["groups"] = ["windows"]
    ref = world.ref("postsign-record", "records/wrong-group.json", post, "sha256:" + "3" * 64)
    a["qualification"].append(ref)
    assert any("not of linux-deb" in p for p in problems(world))


def test_mixed_source_commits_are_allowed_only_with_complete_provenance_and_the_notes_say_so(world):
    world.doc["groups"]["windows"] = world.group("windows", B, TB, RM.WINDOWS_SIGNING_WORKFLOW, "777")
    res = RM.validate(world.doc, None, None, [str(world.root)])
    assert res["problems"] == [] and sorted(res["commits"]) == [A, B]
    notes = RM.notes(world.doc, ["windows"], ["linux-deb", "linux-appimage"])
    assert "Mixed source commits" in notes and A in notes and B in notes and "windows-signing-r0prime.yml run 777" in notes
    assert "Mixed source commits" not in RM.notes(world.doc, ["linux-deb"], [])                     # one commit on the page: nothing to say
    doc = copy.deepcopy(world.doc)
    doc["groups"]["windows"]["source"]["commit"] = "not-a-commit"                                  # the second commit is not named properly
    assert any(p.startswith("windows: no source commit") for p in RM.validate(doc, None, None, [str(world.root)])["problems"])
    doc = copy.deepcopy(world.doc)
    doc["groups"]["windows"]["build"] = []
    assert any("windows: no build provenance" in p for p in RM.validate(doc, None, None, [str(world.root)])["problems"])


def test_the_group_is_published_from_the_commit_it_was_frozen_at(world):
    freeze = {"groups": {"linux-deb": {"commit": B, "tree": TB}}}
    assert any("freeze.json pins" in p for p in problems(world, freeze=freeze))
    assert problems(world, freeze={"groups": {"linux-deb": {"commit": A, "tree": TA}}}) == []


# ── the real-build UI audit ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def set_audit(world, doc, **kw):
    a = first_installer(doc)
    a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"]
    if kw.pop("absent", False):
        return a
    rec = audit(kw.pop("sha", a["sha256"]), kw.pop("commit", A), **kw)
    a["qualification"].append(world.ref("real-build-audit", f"audits/x-{h(json.dumps(rec, sort_keys=True))[:8]}.json", rec, "sha256:" + "8" * 64))
    return a


def test_an_installer_without_a_real_build_audit_bound_to_its_exact_sha256_is_refused(world):
    doc = copy.deepcopy(world.doc)
    set_audit(world, doc, absent=True)
    assert any("no real-build UI audit" in p for p in problems(world, doc))
    doc = copy.deepcopy(world.doc)
    set_audit(world, doc, sha="6" * 64)                                                            # the audit of another build
    assert any("no real-build UI audit" in p for p in problems(world, doc))
    doc = copy.deepcopy(world.doc)
    for over in ({"scratch_instance": True}, {"real_credential_store": False}, {"real_ui": False}, {"auditor": ""}, {"os_version": ""}, {"report_sha256": "x"}):
        doc = copy.deepcopy(world.doc)
        set_audit(world, doc, **over)                                                              # a fake, a scratch instance, no auditor, no OS, no report
        assert any("no real-build UI audit" in p for p in problems(world, doc)), over
    doc = copy.deepcopy(world.doc)
    a = set_audit(world, doc)
    a["qualification"][-1]["path"] = "audits/elsewhere.json"                                       # never taken on trust: it must be opened
    assert any("cannot be opened" in p for p in problems(world, doc))


@pytest.mark.parametrize("finding,ok", [
    ({"id": "F1", "severity": "blocker", "status": "open"}, False),
    ({"id": "F2", "severity": "major", "status": "open", "evidence": "screens/2.png"}, False),
    ({"id": "F3", "severity": "major", "status": "fixed-in-this-artifact"}, False),               # fixed, but no evidence
    ({"id": "F4", "severity": "major", "status": "fixed-in-this-artifact", "evidence": "rerun/F4.json"}, True),
    ({"id": "F5", "severity": "blocker", "status": "fixed-in-this-artifact", "evidence": "rerun/F5.json"}, True),
    ({"id": "F6", "severity": "minor", "status": "open"}, True),                                   # documented and scheduled
    ({"id": "F7", "severity": "cosmetic", "status": "open"}, True),
])
def test_an_open_blocker_or_major_finding_refuses_the_installer_unless_fixed_in_this_artifact_with_evidence(world, finding, ok):
    doc = copy.deepcopy(world.doc)
    set_audit(world, doc, findings=[finding])
    found = problems(world, doc)
    assert (found == []) == ok, found
    if not ok:
        assert any(f"open {finding['severity']} finding" in p for p in found)


def test_the_audit_counts_must_be_the_findings_it_lists(world):
    doc = copy.deepcopy(world.doc)
    set_audit(world, doc, findings=[{"id": "F6", "severity": "minor", "status": "open"}], findings_by_severity={s: 0 for s in RM.SEVERITIES})
    assert any("does not count the findings" in p for p in problems(world, doc))


# ── harness provenance is not artifact provenance ────────────────────────────────────────────────────────────────────────────────────

def test_the_same_artifact_requalified_under_a_newer_harness_passes_and_another_sha256_fails(world):
    a = first_installer(world.doc)
    old = journey(a["variant"], a["sha256"], A, harness=A)                                          # the harness at the product commit
    a["qualification"].append(world.ref("integrated-journey", "journeys/first.json", old, "git:" + A))
    assert problems(world) == []
    newer = journey(a["variant"], a["sha256"], A, harness="d" * 40)                                 # a corrected harness, a later clean commit, the SAME installer
    a["qualification"][-1] = world.ref("integrated-journey", "journeys/rerun.json", newer, "git:" + "d" * 40)
    assert problems(world) == []
    rebuilt = journey(a["variant"], "7" * 64, A, harness="d" * 40)                                  # another installer: a rebuild carries its own evidence
    a["qualification"][-1] = world.ref("integrated-journey", "journeys/rebuilt.json", rebuilt, "git:" + "d" * 40)
    assert any("does not qualify this installer's sha256" in p for p in problems(world))


def test_a_record_without_a_clean_recorded_harness_revision_is_refused(world):
    a = first_installer(world.doc)
    dirty = journey(a["variant"], a["sha256"], A, harness="d" * 40, dirty=True)
    a["qualification"].append(world.ref("integrated-journey", "journeys/dirty.json", dirty, "git:" + "d" * 40))
    assert any("dirty" in p for p in problems(world))
    a["qualification"][-1] = world.ref("integrated-journey", "journeys/clean.json", journey(a["variant"], a["sha256"], A, harness="d" * 40), "git:" + "e" * 40)
    assert any("is not the one the reference names" in p for p in problems(world))               # the manifest names another harness than the record
    a["qualification"][-1].pop("harness")
    assert any("names no harness revision" in p for p in problems(world))
    a["qualification"].pop()
    rec = audit(a["sha256"], A)
    rec.pop("harness")
    a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"] + [world.ref("real-build-audit", "audits/no-harness.json", rec, "sha256:" + "8" * 64)]
    assert any("no harness revision" in p for p in problems(world))


def test_the_journey_harness_from_another_clean_commit_still_qualifies_the_run():
    """The integrated journey used to refuse a harness at another commit than the repository: a harness fix then forced a product rebuild."""
    text = (ROOT / "packaging" / "acceptance" / "integrated_journey" / "journey.py").read_text()
    judge = text[text.index("def _judge_checkout"):text.index("# ── bookkeeping")]
    assert "the harness ran from commit" in judge and "self.non_qualifying(f\"the harness ran from commit" not in judge


# ── published, then released ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_group_is_released_only_once_the_published_download_was_verified_and_used(world):
    doc = copy.deepcopy(world.doc)
    doc["groups"]["linux-deb"]["status"] = "released"
    found = RM.validate(doc, None, None, [str(world.root)])["problems"]
    assert sum("no post-publication record" in p for p in found) == 2
    for a in doc["groups"]["linux-deb"]["artifacts"]:
        if a["role"] == "installer":
            a["post_publication"] = {"channel": "github-release", "downloaded_sha256": a["sha256"],
                                     "journey": {"workflow": "published-artifacts-acceptance.yml", "run_id": "999", "job": a["variant"], "result": "pass", "installed_sha256": a["sha256"]}}
    assert RM.validate(doc, None, None, [str(world.root)])["problems"] == []
    a = first_installer(doc)
    for change, text in ((lambda pp: pp.update(downloaded_sha256="0" * 64), "has sha256"), (lambda pp: pp["journey"].update(result="fail"), "no passed operational journey"),
                         (lambda pp: pp["journey"].update(installed_sha256="0" * 64), "no passed operational journey"), (lambda pp: pp.update(channel="snap-store"), "not the group's channel")):
        saved = copy.deepcopy(a["post_publication"])
        change(a["post_publication"])
        assert any(text in p for p in RM.validate(doc, None, None, [str(world.root)])["problems"]), text
        a["post_publication"] = saved


def test_the_post_publication_acceptance_reads_the_group_manifests_and_records_the_download():
    t = (ROOT / ".github" / "workflows" / "published-artifacts-acceptance.yml").read_text()
    assert '-p "release-manifest*.json"' in t and "downloaded.json" in t and "native_check.py" in t


# ── staging exactly the files the manifest names ─────────────────────────────────────────────────────────────────────────────────────

def test_stage_takes_exactly_the_named_files_and_refuses_another_build(tmp_path, world):
    doc = copy.deepcopy(world.doc)
    g = doc["groups"]["linux-deb"]
    src = tmp_path / "dl" / "redevops-ubuntu-24.04" / "deploy" / "bundle"
    src.mkdir(parents=True)
    for a in g["artifacts"]:
        body = ("x" * a["size"]).encode()
        a["sha256"], a["size"] = hashlib.sha256(body).hexdigest(), len(body)
        if a["role"] == "sbom":
            body = json.dumps({"bomFormat": "CycloneDX", "components": [{"name": "x"}], "metadata": {"component": {"properties": [{"name": "redevops:source-commit", "value": A}]}}}).encode()
            a["sha256"], a["size"] = hashlib.sha256(body).hexdigest(), len(body)
        (src / a["file"]).write_bytes(body)
    out = tmp_path / "publish"
    names = RM.stage(doc, ["linux-deb"], tmp_path / "dl", out)
    assert sorted(names) == sorted([RM.asset_name(a) for a in g["artifacts"]] + ["release-manifest.linux-deb.json"])
    assert RM.file_problems(doc, ["linux-deb"], out) == []
    (out / "stray.deb").write_bytes(b"x")
    assert any("does not name" in p for p in RM.file_problems(doc, ["linux-deb"], out))
    (src / g["artifacts"][0]["file"]).write_bytes(b"rebuilt")
    with pytest.raises(RM.Refused, match="not the one the manifest names"):
        RM.stage(doc, ["linux-deb"], tmp_path / "dl", tmp_path / "publish2")
    with pytest.raises(RM.Refused, match="not published by the workflow"):
        RM.sources(doc, ["macos-dmg"])


def test_the_notes_name_the_groups_already_on_the_release(tmp_path, world):
    before = tmp_path / "before.json"
    before.write_text(json.dumps({"assets": [{"name": "release-manifest.linux-deb.json"}, {"name": "App.deb"}]}))
    assert RM.published_groups(before) == ["linux-deb"]
    before.write_text("")
    assert RM.published_groups(before) == []


# ── the publish allowlist is still enforced ──────────────────────────────────────────────────────────────────────────────────────────

def test_release_publish_is_still_the_only_installer_publisher_and_a_copy_under_another_name_is_refused():
    nopub = _load("test_workflow_no_publish_for_rm", ROOT / "tests" / "test_workflow_no_publish.py")
    assert "release-publish.yml" in nopub.PUBLISH_ALLOWED_WORKFLOWS
    text = (ROOT / ".github" / "workflows" / "release-publish.yml").read_text()
    assert nopub.violations(text), "the publisher itself publishes: only the allowlist lets it"
    nopub.test_only_the_signed_desktop_publisher_creates_a_github_release()
    nopub.test_the_tree_has_workflows_and_none_can_publish()
