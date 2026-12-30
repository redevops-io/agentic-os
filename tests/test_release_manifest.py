"""The per-artifact release manifest (scripts/release/release_manifest.py, schema redevops.release-manifest/2) and the per-group publication (release-publish.yml).

A platform group is published on its own: a Linux-only publication needs no Windows signing run; mixed source commits are allowed only with complete provenance; every
installer is refused without a qualification record bound to its exact sha256 and its group's commit, without a real-build UI audit that has no open Blocker or Major
finding, or with a record whose harness revision is unknown or dirty; a group is "released" only once the file downloaded back from its channel was verified and used.
Every refusal has a negative control here. Static and local: nothing is contacted."""
from __future__ import annotations

import atexit
import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import re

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
GIT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def commit_all(repo, message):
    git(repo, *GIT, "add", "-A")
    git(repo, *GIT, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")


DRIVER = "packaging/acceptance/ui_audit/drive.py"                                     # a hand-run audit driver, where such drivers are committed


def _make_repo():
    """A real repository, so that every check of a commit, a tree and a harness revision runs against git: A and B are two product commits, H a later harness
    correction on the reviewed branch (origin/main), U a clean commit that was never published."""
    repo = Path(tempfile.mkdtemp(prefix="release-manifest-repo-"))
    atexit.register(shutil.rmtree, repo, True)
    git(repo, "init", "-q")
    for rel in ("packaging/acceptance/required_gates.json", RM.GATE_TOOL):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, repo / rel)
    (repo / DRIVER).parent.mkdir(parents=True)
    (repo / DRIVER).write_text("print('audit the installed build')\n")
    a, ta = commit_all(repo, "product A")
    (repo / "product-b.txt").write_text("b\n")
    b, tb = commit_all(repo, "product B")
    (repo / DRIVER).write_text("print('audit the installed build, corrected')\n")
    (repo / DRIVER).parent.joinpath("lib").mkdir()
    (repo / DRIVER).parent.joinpath("lib", "helper.py").write_text("x = 1\n")
    (repo / DRIVER).parent.joinpath("link.py").symlink_to("drive.py")                         # a symbolic link is not a script
    hh, _ = commit_all(repo, "harness correction")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    unpublished = git(repo, *GIT, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "a local harness commit")
    return repo, a, ta, b, tb, hh, unpublished


REPO, A, TA, B, TB, HARNESS, UNPUBLISHED = _make_repo()
TOOL = "sha256:" + RM.sha256_file(ROOT / RM.GATE_TOOL)                                  # what the owner-signed records name as their harness
SCRIPTS = {"scripts_commit": HARNESS, "scripts": [DRIVER]}
SCRIPTS["scripts_sha256"] = RM.scripts_digest({DRIVER: RM.Git(REPO).blob_sha256(HARNESS, DRIVER)})
AUDIT_HARNESS = "sha256:" + SCRIPTS["scripts_sha256"]
GROUP_VARIANTS = json.loads((ROOT / "packaging" / "acceptance" / "required_gates.json").read_text())["platform_groups"]["groups"]


def h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def audit(sha, commit, findings=(), report=None, **over):
    counts = {s: 0 for s in RM.SEVERITIES}
    for f in findings:
        counts[f["severity"]] += 1
    doc = {"schema": RM.AUDIT_SCHEMA, "artifact_sha256": sha, "source_commit": commit, "os_version": "Ubuntu 24.04.3 LTS", "auditor": "independent UI audit agent",
           "real_build": True, "real_ui": True, "real_credential_store": True, "scratch_instance": False, **(report or {}),
           "findings_by_severity": counts, "findings": list(findings), "harness": dict(SCRIPTS)}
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

    def report(self, sha, text="the audit report"):
        p = self.root / "reports" / f"{sha}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text + "\n")
        return {"report_path": f"reports/{sha}.md", "report_sha256": RM.sha256_file(p)}

    def audit_ref(self, sha, commit, name="audit.json", **kw):
        """An audit where every audit of the installer is read: audits/<sha256>/."""
        kw.setdefault("report", self.report(sha))
        return self.ref("real-build-audit", f"audits/{sha}/{name}", audit(sha, commit, **kw), AUDIT_HARNESS)

    def retest(self, sha, finding, result="pass", audit=None):
        """A re-test of one finding of one audit (audit: that audit's path)."""
        name = f"retests/{sha[:8]}-{finding}-{result}-{h(str(audit))[:6]}.json"
        return self.put(name, {"schema": RM.RETEST_SCHEMA, "artifact_sha256": sha, "finding": finding, "result": result, "audit": audit})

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
                "signed_links": {v: {"unsigned_sha256": s, "signed_sha256": s} for v, s in signed.items()}, "produced_by": {"tool_sha256": TOOL[7:]}}
        report = {"scope": "release", "verdict": "QUALIFIED", "blocking": [], "groups": [name], "candidate_commit": commit,
                  "evidence_record": {"signed_artifacts": signed}, "tool_sha256": TOOL[7:]}
        where = RM.WINDOWS_RECORDS if name == "windows" else {"postsign": f"records/{name}/postsign-record.json", "release_gate_report": f"records/{name}/release-gate-report.json"}
        p = self.ref("postsign-record", where["postsign"], post, TOOL)
        r = self.ref("release-gate-report", where["release_gate_report"], report, TOOL)
        for a in arts:
            a["qualification"] = [p, r, self.audit_ref(a["sha256"], commit)]
        arts.append({"file": f"sbom-{name}.cdx.json", "role": "sbom", "sha256": "4" * 64, "size": 10, "build_artifact": ci})
        if name in ("linux-appimage", "snap"):                    # what they bundle: per installer its inventory, one source index, the sources
            for v in variants:
                arts.append({"file": f"{name}-inventory-{v.split()[0]}.json", "role": "source-inventory", "sha256": h("inv" + v), "size": 10, "build_artifact": ci})
            arts.append({"file": f"{name}-sources-index.json", "role": "source-index", "sha256": "5" * 64, "size": 10, "build_artifact": ci})
            arts.append({"file": "foo_1.2-3.dsc", "role": "source", "sha256": "6" * 64, "size": 10, "build_artifact": ci})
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


def freeze_of(doc):
    """freeze.json as the owner would write it for this manifest: each platform group pinned at its source."""
    return {"groups": {n: dict(g["source"]) for n, g in doc["groups"].items() if n in GROUP_VARIANTS and isinstance(g.get("source"), dict)}}


def problems(w, doc=None, groups=("linux-deb", "linux-appimage"), **kw):
    kw.setdefault("freeze", freeze_of(doc or w.doc))
    return RM.validate(doc or w.doc, list(groups) if groups else None, REPO, [str(w.root)], **kw)["problems"]


def every(w, doc, **kw):
    kw.setdefault("freeze", freeze_of(doc))
    return RM.validate(doc, None, REPO, [str(w.root)], **kw)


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
    ("snap", "", True),                                 # its inventories and sources only; the .snap goes to the Snap Store
    ("snap", "12345", False),
    ("linux-appimage,snap", "", True),
    ("linux-deb;rm -rf", "", False),
    ("linux-deb,linux-deb", "", False),                 # each group once
    ("windows,linux-deb,windows", "12345", False),
])
@pytest.mark.parametrize("channel", ["github-prerelease", "github-release"])
def test_the_dispatch_guard_needs_a_signing_run_only_for_the_windows_group(groups, run_id, ok, channel):
    env = {"PATH": "/usr/bin:/bin", "TAG": "r0prime-v0.1.13", "GROUPS": groups, "RUN_ID": run_id, "GITHUB_REF": "refs/heads/release/0.6.0", "CHANNEL": channel,
           "CONFIRM": f"PUBLISH r0prime-v0.1.13 {groups} {channel}"}
    r = subprocess.run(["bash", "-e", "-c", guard_step()], env=env, capture_output=True, text=True)
    assert (r.returncode == 0) == ok, r.stdout + r.stderr
    if ok:
        bad = subprocess.run(["bash", "-e", "-c", guard_step()], env={**env, "CONFIRM": "PUBLISH r0prime-v0.1.13"}, capture_output=True, text=True)
        assert bad.returncode != 0                                                             # the typed confirmation names the groups
        bad = subprocess.run(["bash", "-e", "-c", guard_step()], env={**env, "CONFIRM": f"PUBLISH r0prime-v0.1.13 {groups}"}, capture_output=True, text=True)
        assert bad.returncode != 0                                                             # and the channel
        other_channel = "github-release" if channel == "github-prerelease" else "github-prerelease"
        bad = subprocess.run(["bash", "-e", "-c", guard_step()], env={**env, "CONFIRM": f"PUBLISH r0prime-v0.1.13 {groups} {other_channel}"}, capture_output=True,
                             text=True)
        assert bad.returncode != 0                                                             # the channel typed is the channel chosen
        for wrong in ("ghcr", "github-release;x", ""):
            bad = subprocess.run(["bash", "-e", "-c", guard_step()], env={**env, "CHANNEL": wrong, "CONFIRM": f"PUBLISH r0prime-v0.1.13 {groups} {wrong}"},
                                 capture_output=True, text=True)
            assert bad.returncode != 0, wrong                                                  # only the two GitHub Release channels
        other = subprocess.run(["bash", "-e", "-c", guard_step()], env={**env, "GITHUB_REF": "refs/heads/main"}, capture_output=True, text=True)
        assert other.returncode != 0                                                           # dispatch from release/0.6.0 only


def test_the_publication_keeps_every_gate_and_runs_the_windows_steps_only_for_the_windows_group():
    t = (ROOT / ".github" / "workflows" / "release-publish.yml").read_text()
    doc = yaml.safe_load(t)
    t = t[t.index("    steps:"):]                                                                 # the steps, not the header that describes them
    order = ["check_freeze.py --require-frozen", "check-distribution-gate.py --platform all --distribution --about-slots", "source_commit_published",
             'release_manifest.py validate --manifest "packaging/release/manifests/$TAG.json" --groups "$GROUPS" --tag "$TAG"', "release_manifest.py sources",
             "release_manifest.py check-run", "gh run download", "release_manifest.py stage", "presign_record.py verify",
             "windows-link-check", "presign_record.py gate-report-check", "release_manifest.py verify-records", "release_manifest.py existing",
             "privacy_scan.py scan --require-open --require-denylist", "gh release create", "release_manifest.py published-check"]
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
    ref = world.ref("postsign-record", "records/wrong-group.json", post, TOOL)
    a["qualification"].append(ref)
    assert any("not of linux-deb" in p for p in problems(world))


def test_mixed_source_commits_are_allowed_only_with_complete_provenance_and_the_notes_say_so(world):
    world.doc["groups"]["windows"] = world.group("windows", B, TB, RM.WINDOWS_SIGNING_WORKFLOW, "777")
    res = every(world, world.doc)
    assert res["problems"] == [] and sorted(res["commits"]) == sorted([A, B])
    notes = RM.notes(world.doc, ["windows"], ["linux-deb", "linux-appimage"])
    assert "Mixed source commits" in notes and A in notes and B in notes and "windows-signing-r0prime.yml run 777" in notes
    assert "Mixed source commits" not in RM.notes(world.doc, ["linux-deb"], [])                     # one commit on the page: nothing to say
    doc = copy.deepcopy(world.doc)
    doc["groups"]["windows"]["source"]["commit"] = "not-a-commit"                                  # the second commit is not named properly
    assert any(p.startswith("windows: no source commit") for p in every(world, doc)["problems"])
    doc = copy.deepcopy(world.doc)
    doc["groups"]["windows"]["build"] = []
    assert any("windows: no build provenance" in p for p in every(world, doc)["problems"])


def test_the_group_is_published_from_the_commit_it_was_frozen_at(world):
    freeze = {"groups": {"linux-deb": {"commit": B, "tree": TB}}}
    assert any("freeze.json pins" in p for p in problems(world, freeze=freeze))
    assert problems(world, freeze={"groups": {"linux-deb": {"commit": A, "tree": TA}, "linux-appimage": {"commit": A, "tree": TA}}}) == []
    # the earlier one-commit freeze.json pins EVERY platform group, as check_freeze.py reads it: it is not a freeze without pins
    assert any(p.startswith("linux-deb:") and "freeze.json pins" in p for p in problems(world, freeze={"build_commit": B, "tree": TB, "tree_prefix": TB[:8]}))
    assert problems(world, freeze={"build_commit": A, "tree": TA, "tree_prefix": TA[:8]}) == []


def test_a_group_without_a_pin_or_without_a_freeze_is_refused(world):
    """The freeze comparison does not fail open: a platform group freeze.json does not pin is refused, and so is a validation without freeze.json."""
    doc = copy.deepcopy(world.doc)
    doc["groups"]["linux-deb"]["source"] = {"commit": B, "tree": TB}                              # another commit than any pin
    found = problems(world, doc, freeze={"groups": {"windows": {"commit": B, "tree": TB}}})
    assert any(p.startswith("linux-deb:") and "pins no commit" in p for p in found)
    assert any("no freeze.json given" in p for p in problems(world, freeze=None))
    with pytest.raises(SystemExit):
        RM.main(["validate", "--manifest", str(world.root / "m.json"), "--repo", str(REPO)])            # --freeze is required


def test_a_source_commit_that_was_never_published_is_refused(world):
    doc = copy.deepcopy(world.doc)
    doc["groups"]["linux-deb"]["source"] = {"commit": UNPUBLISHED, "tree": git(REPO, "rev-parse", UNPUBLISHED + "^{tree}")}
    assert any("not reachable from origin/main" in p and p.startswith("linux-deb:") for p in problems(world, doc))
    assert any("give --repo" in p for p in RM.validate(world.doc, ["linux-deb"], None, [str(world.root)], freeze=freeze_of(world.doc))["problems"])


def test_the_windows_records_are_the_files_the_windows_only_steps_verify(world):
    world.doc["groups"]["windows"] = world.group("windows", B, TB, RM.WINDOWS_SIGNING_WORKFLOW, "777")
    assert problems(world, groups=["windows"]) == []
    text = (ROOT / ".github" / "workflows" / "release-publish.yml").read_text()
    assert all(f"--record {p}" in text or f"--report {p}" in text for p in RM.WINDOWS_RECORDS.values())
    doc = copy.deepcopy(world.doc)
    rec = doc["groups"]["windows"]["records"]["postsign"]
    rec["path"] = "records/windows/postsign-record.json"
    assert any("the Windows-only publication steps verify" in p for p in problems(world, doc, groups=["windows"]))


def test_the_release_build_workflows_restore_no_actions_cache():
    """The Actions cache is per branch, not per commit: a release build takes nothing from it."""
    for name in ("native-packaging.yml", "snap-railsapps.yml", "windows-prebuild-r0prime.yml", "windows-prebuild-r0prime-arm64.yml", "windows-signing-r0prime.yml",
                 "windows-signing-r0prime-arm64.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text()
        doc = yaml.safe_load(text)
        assert "type=gha" not in text and "SCCACHE_GHA_ENABLED" not in text and "ACTIONS_CACHE" not in text, name
        for job in doc["jobs"].values():
            for step in job.get("steps") or []:
                uses = str(step.get("uses", ""))
                if uses:
                    assert uses.split("@")[0] in CACHE_FREE_ACTIONS, f"{name}: {uses} is not on the list of actions known to take nothing from the Actions cache"
                with_ = step.get("with") or {}
                if uses.startswith("astral-sh/setup-uv@"):
                    assert with_.get("enable-cache") is False, name                               # on by default
                if uses.startswith(("actions/setup-python@", "actions/setup-node@")):
                    assert not with_.get("cache"), name                                            # off unless asked
                assert not re.search(r"\b(docker (buildx )?build|buildx)\b.*--cache-from", str(step.get("run", ""))), name


#: the actions a release build may use; each takes nothing from the Actions cache as configured above. A new action (setup-go and setup-java cache by default,
#: docker/build-push-action, any cache action) fails the test until it is added here with its cache off.
CACHE_FREE_ACTIONS = {"actions/checkout", "actions/upload-artifact", "actions/download-artifact", "actions/setup-python", "astral-sh/setup-uv", "dtolnay/rust-toolchain",
                      "azure/login"}


def test_the_manifest_is_of_the_tag_being_published_and_every_asset_name_is_one_publish_star_sees(world):
    assert any("this publication of r0prime-v9" in p for p in problems(world, tag="r0prime-v9"))
    assert problems(world, tag="r0prime-v0.1.13") == []
    for bad in (".hidden.deb", "dir/App.deb", "App with space.deb", "release-manifest.linux-deb.json", "../App.deb"):
        doc = copy.deepcopy(world.doc)
        first_installer(doc)["asset"] = bad
        assert any("asset name" in p for p in problems(world, doc)), bad
        with pytest.raises(RM.Refused, match="asset name"):
            RM.stage(doc, ["linux-deb"], world.root, world.root.parent / f"stage-{h(bad)[:6]}")


def test_a_group_is_built_only_by_its_allowed_workflow(world):
    doc = copy.deepcopy(world.doc)
    doc["groups"]["linux-deb"]["build"][0]["workflow"] = "my-fork-build.yml"
    assert any("the linux-deb group's files come from" in p for p in problems(world, doc))


# ── the real-build UI audit ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def set_audit(world, doc, **kw):
    a = first_installer(doc)
    a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"]
    if kw.pop("absent", False):
        return a
    sha = kw.pop("sha", a["sha256"])
    name = kw.pop("name", None) or f"audit-{h(json.dumps(kw, sort_keys=True, default=str))[:8]}.json"
    a["qualification"].append(world.audit_ref(sha, kw.pop("commit", A), name=name, **kw))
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


@pytest.mark.parametrize("finding,evidence,ok", [
    ({"id": "F1", "severity": "blocker", "status": "open"}, None, False),
    ({"id": "F2", "severity": "major", "status": "open"}, "retest", False),                        # a passed re-test does not close an open finding
    ({"id": "F3", "severity": "major", "status": "fixed-in-this-artifact"}, None, False),          # fixed, but no evidence
    ({"id": "F3b", "severity": "major", "status": "fixed-in-this-artifact"}, "a sentence", False), # evidence that is only words
    ({"id": "F3c", "severity": "major", "status": "fixed-in-this-artifact"}, "unopenable", False), # a record that is not there
    ({"id": "F4", "severity": "major", "status": "fixed-in-this-artifact"}, "retest", True),
    ({"id": "F5", "severity": "blocker", "status": "fixed-in-this-artifact"}, "retest", True),
    ({"id": "F5b", "severity": "blocker", "status": "fixed-in-this-artifact"}, "retest-of-another-build", False),
    ({"id": "F5c", "severity": "blocker", "status": "fixed-in-this-artifact"}, "retest-failed", False),
    ({"id": "F5d", "severity": "blocker", "status": "fixed-in-this-artifact"}, "retest-of-another-finding", False),
    ({"id": "F5f", "severity": "blocker", "status": "fixed-in-this-artifact"}, "retest-of-another-audit", False),
    ({"id": "F5e", "severity": "blocker", "status": "harness-defect"}, "retest", True),            # a harness defect: corrected and re-run on the same installer
    ({"id": "F6", "severity": "minor", "status": "open"}, None, True),                             # documented and scheduled
    ({"id": "F7", "severity": "cosmetic", "status": "open"}, None, True),
])
def test_an_open_blocker_or_major_finding_refuses_the_installer_unless_cleared_by_a_retest_of_this_installer(world, finding, evidence, ok):
    doc = copy.deepcopy(world.doc)
    sha = first_installer(doc)["sha256"]
    finding = dict(finding)
    if evidence == "a sentence":
        finding["evidence"] = "re-tested, works now"
    elif evidence == "unopenable":
        finding["evidence"] = {"path": "retests/nowhere.json", "sha256": "0" * 64}
    elif evidence:
        where = f"audits/{sha}/audit-{finding['id']}.json"
        finding["evidence"] = world.retest({"retest-of-another-build": "6" * 64}.get(evidence, sha),
                                           {"retest-of-another-finding": "F0"}.get(evidence, finding["id"]), "fail" if evidence == "retest-failed" else "pass",
                                           {"retest-of-another-audit": f"audits/{sha}/another.json"}.get(evidence, where))
    set_audit(world, doc, findings=[finding], name=f"audit-{finding['id']}.json")
    found = problems(world, doc)
    assert (found == []) == ok, found
    if not ok:
        assert any(f"open {finding['severity']} finding" in p for p in found)


def test_every_audit_of_the_installer_is_read_so_one_with_an_open_blocker_cannot_be_left_out(world):
    sha = first_installer(world.doc)["sha256"]
    assert problems(world) == []
    blocked = audit(sha, A, findings=[{"id": "B1", "severity": "blocker", "status": "open"}], report=world.report(sha))
    world.put(f"audits/{sha}/second-auditor.json", blocked)                                         # on disk, not named by the manifest
    assert any("second-auditor.json refuses this installer" in p and "open blocker finding 'B1'" in p for p in problems(world))
    (world.root / "audits" / sha / "second-auditor.json").unlink()
    a = set_audit(world, copy.deepcopy(world.doc))
    a["qualification"][-1]["path"] = f"audits/elsewhere/{sha}.json"                                # an audit kept where the others are not looked for
    world.put(a["qualification"][-1]["path"], audit(sha, A, report=world.report(sha)))
    a["qualification"][-1]["sha256"] = RM.sha256_file(world.root / a["qualification"][-1]["path"])
    doc = copy.deepcopy(world.doc)
    first_installer(doc)["qualification"] = a["qualification"]
    assert any("is not under audits/<this installer's sha256>/" in p for p in problems(world, doc))


def test_the_audit_report_is_opened_and_must_be_the_one_named(world):
    sha = first_installer(world.doc)["sha256"]
    (world.root / "reports" / f"{sha}.md").write_text("another report\n")                         # the report changed after the audit named it
    assert any("the audit report" in p and "is not the file named" in p for p in problems(world))
    (world.root / "reports" / f"{sha}.md").unlink()
    assert any("the audit report" in p and "cannot be opened" in p for p in problems(world))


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
    newer = journey(a["variant"], a["sha256"], A, harness=HARNESS)                                  # a corrected harness, a later published commit, the SAME installer
    a["qualification"][-1] = world.ref("integrated-journey", "journeys/rerun.json", newer, "git:" + HARNESS)
    assert problems(world) == []
    rebuilt = journey(a["variant"], "7" * 64, A, harness=HARNESS)                                   # another installer: a rebuild carries its own evidence
    a["qualification"][-1] = world.ref("integrated-journey", "journeys/rebuilt.json", rebuilt, "git:" + HARNESS)
    assert any("does not qualify this installer's sha256" in p for p in problems(world))


@pytest.mark.parametrize("commit,why", [("d" * 40, "made up"), (None, "a clean commit that was never published")])
def test_a_harness_commit_that_is_not_published_does_not_qualify(world, commit, why):
    a = first_installer(world.doc)
    commit = commit or UNPUBLISHED
    rec = journey(a["variant"], a["sha256"], A, harness=commit)
    a["qualification"].append(world.ref("integrated-journey", "journeys/unpublished.json", rec, "git:" + commit))
    assert any("is not reachable from origin/main" in p for p in problems(world)), why
    assert RM.validate(world.doc, ["linux-deb"], None, [str(world.root)])["problems"]             # and nothing is taken on trust without the repository


def test_a_hand_run_harness_is_its_scripts_as_committed_at_a_published_commit(world):
    sha = first_installer(world.doc)["sha256"]
    for change, text in ((lambda hh: hh.update(scripts_sha256="8" * 64), "have the digest"),     # a self-declared digest
                         (lambda hh: hh.update(scripts_commit=UNPUBLISHED), "is not reachable"),
                         (lambda hh: hh.update(scripts=["packaging/acceptance/ui_audit/missing.py"]), "are not regular files in commit"),
                         (lambda hh: hh.pop("scripts"), "names its scripts")):
        doc = copy.deepcopy(world.doc)
        a = first_installer(doc)
        rec = audit(sha, A, report=world.report(sha))
        change(rec["harness"])
        a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"]
        a["qualification"].append(world.ref("real-build-audit", f"audits/{sha}/h-{text[:6].strip()}.json", rec, "sha256:" + rec["harness"]["scripts_sha256"]))
        assert any(text in p for p in problems(world, doc)), text
        (world.root / a["qualification"][-1]["path"]).unlink()
    assert RM.main(["harness-digest", "--repo", str(REPO), "--commit", HARNESS, DRIVER]) == 0


def test_an_owner_signed_record_is_of_this_checkouts_gate_tool(world):
    doc = copy.deepcopy(world.doc)
    a = first_installer(doc)
    post = json.loads((world.root / doc["groups"]["linux-deb"]["records"]["postsign"]["path"]).read_text())
    post["produced_by"]["tool_sha256"] = "3" * 64                                                   # made by another gate tool than the one in this checkout
    ref = world.ref("postsign-record", "records/other-tool.json", post, "sha256:" + "3" * 64)
    a["qualification"][0] = ref
    doc["groups"]["linux-deb"]["records"]["postsign"] = {"path": ref["path"], "sha256": ref["sha256"]}
    assert any("not this checkout's" in p for p in problems(world, doc))


def test_a_record_without_a_clean_recorded_harness_revision_is_refused(world):
    a = first_installer(world.doc)
    dirty = journey(a["variant"], a["sha256"], A, harness=HARNESS, dirty=True)
    a["qualification"].append(world.ref("integrated-journey", "journeys/dirty.json", dirty, "git:" + HARNESS))
    assert any("dirty" in p for p in problems(world))
    a["qualification"][-1] = world.ref("integrated-journey", "journeys/clean.json", journey(a["variant"], a["sha256"], A, harness=HARNESS), "git:" + "e" * 40)
    assert any("is not the one the reference names" in p for p in problems(world))               # the manifest names another harness than the record
    a["qualification"][-1].pop("harness")
    assert any("names no harness revision" in p for p in problems(world))
    a["qualification"].pop()
    rec = audit(a["sha256"], A)
    rec.pop("harness")
    a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"] + [world.ref("real-build-audit", f"audits/{a['sha256']}/no-harness.json", rec, AUDIT_HARNESS)]
    assert any("no harness revision" in p for p in problems(world))


def test_the_journey_harness_from_another_published_commit_still_qualifies_the_run():
    """The integrated journey used to refuse a harness at another commit than the repository: a harness fix then forced a product rebuild. Now a harness at another
    commit qualifies only when that commit is published (tests/test_integrated_journey.py runs both)."""
    text = (ROOT / "packaging" / "acceptance" / "integrated_journey" / "journey.py").read_text()
    judge = text[text.index("def _judge_checkout"):text.index("# ── bookkeeping")]
    assert "the harness ran from commit" in judge and "published_commit(HARNESS_ROOT, h)" in judge


# ── published, then released ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_group_is_released_only_once_the_published_download_was_verified_and_used(world):
    doc = copy.deepcopy(world.doc)
    doc["groups"]["linux-deb"]["status"] = "released"
    found = every(world, doc)["problems"]
    assert sum("no post-publication record" in p for p in found) == 2
    for a in doc["groups"]["linux-deb"]["artifacts"]:
        if a["role"] == "installer":
            a["post_publication"] = {"channel": "github-release", "downloaded_sha256": a["sha256"],
                                     "journey": {"workflow": "published-artifacts-acceptance.yml", "run_id": "999", "job": a["variant"], "result": "pass", "installed_sha256": a["sha256"]}}
    assert every(world, doc)["problems"] == []
    a = first_installer(doc)
    for change, text in ((lambda pp: pp.update(downloaded_sha256="0" * 64), "has sha256"), (lambda pp: pp["journey"].update(result="fail"), "no passed operational journey"),
                         (lambda pp: pp["journey"].update(installed_sha256="0" * 64), "no passed operational journey"), (lambda pp: pp.update(channel="snap-store"), "not the group's channel")):
        saved = copy.deepcopy(a["post_publication"])
        change(a["post_publication"])
        assert any(text in p for p in every(world, doc)["problems"]), text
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


@pytest.mark.parametrize("state,channel,ok", [("release-candidate", "github-prerelease", True), ("private-candidate", "github-prerelease", False),
                                              ("release", "github-prerelease", False), ("release-candidate", "github-release", False),
                                              ("release", "github-release", True), (None, "github-prerelease", False)])
def test_stage_refuses_an_installer_whose_release_state_is_not_the_channels(tmp_path, world, state, channel, ok):
    from .test_release_state import _deb, _raw, _record                 # owner decision D1: the label inside each installer against the channel
    doc = copy.deepcopy(world.doc)
    g = doc["groups"]["linux-deb"]
    src = tmp_path / "dl" / "redevops-ubuntu-24.04" / "deploy" / "bundle"
    src.mkdir(parents=True)
    for i, a in enumerate(g["artifacts"]):
        if a["role"] == "installer":
            a["file"] = a["asset"] = f"App_0.1.12_{i}.deb"                     # a real deb, opened as one
            body = _deb(tmp_path / "deb.tmp", _raw(_record(state))).read_bytes()
        elif a["role"] == "sbom":
            body = json.dumps({"bomFormat": "CycloneDX", "components": [{"name": "x"}], "metadata": {"component": {"properties": [{"name": "redevops:source-commit", "value": A}]}}}).encode()
        else:
            body = b"x"
        a["sha256"], a["size"] = hashlib.sha256(body).hexdigest(), len(body)
        (src / a["file"]).write_bytes(body)
    out = tmp_path / "publish"
    if ok:
        assert RM.stage(doc, ["linux-deb"], tmp_path / "dl", out, channel)
    else:
        with pytest.raises(RM.Refused, match="release state"):
            RM.stage(doc, ["linux-deb"], tmp_path / "dl", out, channel)
        assert not out.exists()                                         # nothing is left staged


def test_stage_refuses_signing_evidence_of_a_private_candidate_run(tmp_path, world):
    from .test_release_state import _deb, _raw, _record
    doc = copy.deepcopy(world.doc)
    g = doc["groups"]["linux-deb"]
    src = tmp_path / "dl" / "redevops-ubuntu-24.04" / "deploy" / "bundle"
    src.mkdir(parents=True)
    g["artifacts"].append({**g["artifacts"][-1], "file": "EVIDENCE-linux.txt", "asset": "EVIDENCE-linux.txt", "role": "evidence"})
    for i, a in enumerate(g["artifacts"]):
        if a["role"] == "installer":
            a["file"] = a["asset"] = f"App_0.1.12_{i}.deb"
            body = _deb(tmp_path / "deb.tmp", _raw(_record("release-candidate"))).read_bytes()
        elif a["role"] == "sbom":
            body = json.dumps({"bomFormat": "CycloneDX", "components": [{"name": "x"}], "metadata": {"component": {"properties": [{"name": "redevops:source-commit", "value": A}]}}}).encode()
        elif a["role"] == "evidence":
            body = b"distribution:    PRIVATE-CANDIDATE signing: signing does NOT imply permission to distribute\n"
        else:
            body = b"x"
        a["sha256"], a["size"] = hashlib.sha256(body).hexdigest(), len(body)
        (src / a["file"]).write_bytes(body)
    with pytest.raises(RM.Refused, match="private-candidate signing"):
        RM.stage(doc, ["linux-deb"], tmp_path / "dl", tmp_path / "publish", "github-prerelease")
    assert not (tmp_path / "publish").exists()


@pytest.mark.parametrize("evidence,ok", [(b"distribution:    gate enforced (--distribution) and passed\n", False),
                                         (b"distribution gate: enforced (--distribution) and passed\n", True)])
def test_stage_refuses_a_signed_installer_with_evidence_of_another_platform_only(tmp_path, world, monkeypatch, evidence, ok):
    # the installer's own label is checked elsewhere (test_stage_refuses_an_installer_whose_release_state_is_not_the_channels); here only the
    # rule that a DMG is staged with macOS signing evidence, never with a Windows run's
    monkeypatch.setattr(RM, "release_state_problem", lambda path, channel: None)
    doc = copy.deepcopy(world.doc)
    g = doc["groups"]["linux-deb"]
    src = tmp_path / "dl" / "redevops-ubuntu-24.04" / "deploy" / "bundle"
    src.mkdir(parents=True)
    g["artifacts"].append({**g["artifacts"][-1], "file": "EVIDENCE-signing.txt", "asset": "EVIDENCE-signing.txt", "role": "evidence"})
    for i, a in enumerate(g["artifacts"]):
        if a["role"] == "installer":
            a["file"] = a["asset"] = f"App_0.1.12_{i}.dmg"
            body = b"dmg"
        elif a["role"] == "sbom":
            body = json.dumps({"bomFormat": "CycloneDX", "components": [{"name": "x"}], "metadata": {"component": {"properties": [{"name": "redevops:source-commit", "value": A}]}}}).encode()
        elif a["role"] == "evidence":
            body = evidence
        else:
            body = b"x"
        a["sha256"], a["size"] = hashlib.sha256(body).hexdigest(), len(body)
        (src / a["file"]).write_bytes(body)
    out = tmp_path / "publish"
    if ok:
        assert RM.stage(doc, ["linux-deb"], tmp_path / "dl", out, "github-prerelease")
    else:
        with pytest.raises(RM.Refused, match="no macos signing evidence"):
            RM.stage(doc, ["linux-deb"], tmp_path / "dl", out, "github-prerelease")
        assert not out.exists()

def test_the_command_always_names_the_channel_and_release_publish_stages_for_the_channel_it_was_dispatched_with():
    with pytest.raises(SystemExit):
        RM.main(["stage", "--manifest", "m.json", "--groups", "linux-deb", "--from", "dl", "--into", "publish"])
    t = (ROOT / ".github" / "workflows" / "release-publish.yml").read_text()
    assert '--from dl --into publish --channel "$CHANNEL"' in t and "--channel github-prerelease" not in t.split("\n    steps:")[1]
    steps = t.split("\n      - name: ")[1:]
    tools = [i for i, s in enumerate(steps) if "apt-get install" in s and "msitools" in s]
    stage = [i for i, s in enumerate(steps) if "release_manifest.py stage" in s]
    assert tools and stage and tools[0] < stage[0]                      # the tools that open the installers are there before staging reads them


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


# ── the build runs, the release before and after the upload, the owner-signed chain: the publication's own checks, run ─────────────────

def run_doc(**over):
    doc = {"id": 51302906003, "status": "completed", "conclusion": "success", "path": ".github/workflows/native-packaging.yml", "event": "workflow_dispatch",
           "head_branch": "main", "head_sha": A}
    doc.update(over)
    return doc


@pytest.mark.parametrize("group,workflow,over,pin,signing,text", [
    ("linux-deb", "native-packaging.yml", {}, A, "", None),                                         # a dispatch run of a reviewed commit on main
    ("linux-deb", "native-packaging.yml", {"head_branch": "release/0.6.0"}, A, "", None),
    ("linux-deb", "native-packaging.yml", {"head_branch": "qual/desktop-0.1.12-candidate"}, A, "", "a build counts only from main or release/0.6.0"),   # its cache is its own
    ("linux-deb", "native-packaging.yml", {"head_branch": "release/0.6.0;x"}, A, "", "a build counts only from main or release/0.6.0"),
    ("linux-deb", "native-packaging.yml", {"head_branch": "release/0.7.0"}, A, "", "a build counts only from main or release/0.6.0"),   # not a reviewed-only branch
    ("linux-deb", "native-packaging.yml", {"event": "push", "head_branch": "v0.8.6"}, A, "", "a build counts only from main or release/0.6.0"),  # a tag build
    ("linux-deb", "native-packaging.yml", {"event": "push", "head_branch": "main"}, A, "", None),
    ("linux-deb", "native-packaging.yml", {"head_sha": B}, A, "", "is frozen at"),                  # built another commit than the pin
    ("linux-deb", "native-packaging.yml", {"head_sha": UNPUBLISHED}, UNPUBLISHED, "", "never reviewed"),
    ("linux-deb", "native-packaging.yml", {"event": "pull_request"}, A, "", "pull_request run builds a merge commit"),
    ("linux-deb", "native-packaging.yml", {"event": "pull_request_target"}, A, "", "only push, workflow_dispatch"),
    ("linux-deb", "native-packaging.yml", {"conclusion": "failure"}, A, "", "not completed/success"),
    ("linux-deb", "native-packaging.yml", {"status": "in_progress", "conclusion": None}, A, "", "not completed/success"),
    ("linux-deb", "native-packaging.yml", {"id": 1}, A, "", "the run read is 1"),
    ("linux-deb", "my-build.yml", {"path": ".github/workflows/my-build.yml"}, A, "", "files come from"),
    ("linux-deb", "native-packaging.yml", {"path": ".github/workflows/other.yml"}, A, "", "files come from"),
    ("windows", RM.WINDOWS_SIGNING_WORKFLOW, {"id": 777, "path": ".github/workflows/windows-signing-r0prime.yml", "head_branch": "release/0.6.0", "head_sha": B}, "", "777", None),
    ("windows", RM.WINDOWS_SIGNING_WORKFLOW, {"id": 777, "path": ".github/workflows/windows-signing-r0prime.yml", "head_branch": "release/0.6.0"}, "", "778", "named signing run"),
    ("windows", RM.WINDOWS_SIGNING_WORKFLOW, {"id": 777, "path": ".github/workflows/windows-signing-r0prime.yml", "head_branch": "main"}, "", "777", "named signing run"),
    ("linux-deb", RM.WINDOWS_SIGNING_WORKFLOW, {"id": 777, "path": ".github/workflows/windows-signing-r0prime.yml", "head_branch": "release/0.6.0"}, A, "777", "files come from"),
])
def test_a_build_run_is_the_one_the_manifest_names(group, workflow, over, pin, signing, text):
    run = run_doc(**over)
    found = RM.run_problems(group, workflow, str(run["id"]) if text != "the run read is 1" else "51302906003", run, pin, signing, RM.Git(REPO))
    assert (found == []) if text is None else any(text in p for p in found), found


def test_the_check_run_command_reads_the_run_the_workflow_saved(tmp_path):
    f = tmp_path / "run.json"
    f.write_text(json.dumps(run_doc()))
    base = ["check-run", "--group", "linux-deb", "--workflow", "native-packaging.yml", "--run-id", "51302906003", "--run-json", str(f), "--repo", str(REPO)]
    assert RM.main(base + ["--pin", A]) == 0
    assert RM.main(base + ["--pin", B]) == 1


def asset(name, digest):
    return {"name": name, "digest": "sha256:" + digest}


def test_before_the_upload_an_existing_asset_or_a_release_that_is_no_longer_a_prerelease_refuses():
    before = {"prerelease": True, "draft": False, "assets": [asset("release-manifest.linux-deb.json", "1" * 64), asset("App_amd64.deb", "2" * 64)]}
    assert RM.existing_problems(None, ["App_amd64.AppImage"]) == []                                 # the first group creates the release
    assert RM.existing_problems(before, ["App_amd64.AppImage", "release-manifest.linux-appimage.json"]) == []
    assert any("already on the release: ['App_amd64.deb']" in p for p in RM.existing_problems(before, ["App_amd64.deb"]))
    assert any("not a published prerelease" in p for p in RM.existing_problems(dict(before, prerelease=False), ["x.AppImage"]))
    assert any("not a published prerelease" in p for p in RM.existing_problems(dict(before, draft=True), ["x.AppImage"]))


def test_after_the_upload_what_is_public_is_what_was_scanned_and_nothing_earlier_changed(tmp_path):
    before = {"prerelease": True, "assets": [asset("App_amd64.deb", "2" * 64)]}
    after = {"prerelease": True, "body": "notes\r\n", "assets": [asset("App_amd64.deb", "2" * 64), asset("App_amd64.AppImage", "3" * 64)]}
    assert RM.published_problems(["3" * 64], before, after, "notes\n") == []
    assert any("not the scanned files" in p for p in RM.published_problems(["4" * 64], before, after, "notes\n"))
    assert any("earlier assets changed" in p for p in RM.published_problems(["3" * 64], before, dict(after, assets=[asset("App_amd64.deb", "9" * 64), asset("App_amd64.AppImage", "3" * 64)]), "notes"))
    assert any("earlier assets changed" in p for p in RM.published_problems(["3" * 64], before, dict(after, assets=[asset("App_amd64.AppImage", "3" * 64)]), "notes"))
    assert any("notes are not" in p for p in RM.published_problems(["3" * 64], before, after, "other notes"))
    assert any("not marked prerelease" in p for p in RM.published_problems(["3" * 64], before, dict(after, prerelease=False), "notes"))
    assert any("not the scanned files" in p for p in RM.published_problems(["3" * 64], before, dict(after, assets=after["assets"][:1]), "notes"))   # a half-done upload
    files = {n: tmp_path / n for n in ("scanned", "before", "published", "notes")}
    files["scanned"].write_text("3" * 64 + "\n")
    files["before"].write_text(json.dumps(before))
    files["published"].write_text(json.dumps(after))
    files["notes"].write_text("notes\n")
    args = ["published-check", "--channel", "github-prerelease"] + [x for k, f in files.items() for x in (f"--{k}", str(f))]
    assert RM.main(args) == 0
    files["published"].write_text(json.dumps(dict(after, prerelease=False)))
    assert RM.main(args) == 1
    pub = tmp_path / "publish"
    pub.mkdir()
    (pub / "App_amd64.deb").write_bytes(b"x")
    assert RM.main(["existing", "--before", str(files["before"]), "--publish", str(pub), "--channel", "github-prerelease"]) == 1
    empty = tmp_path / "none.json"
    empty.write_text("")
    assert RM.main(["existing", "--before", str(empty), "--publish", str(pub), "--channel", "github-prerelease"]) == 0
    assert RM.main(["existing", "--before", str(empty), "--publish", str(pub), "--channel", "github-release"]) == 0      # the first group creates the draft
    with pytest.raises(SystemExit):
        RM.main(["existing", "--before", str(empty), "--publish", str(pub)])                                           # the channel is always named


def test_verify_records_refuses_a_record_that_is_not_the_named_one_or_not_signed(world, tmp_path):
    doc = copy.deepcopy(world.doc)
    staged = tmp_path / "publish"
    staged.mkdir()
    post = doc["groups"]["linux-deb"]["records"]["postsign"]
    (world.root / post["path"]).write_text((world.root / post["path"]).read_text() + " ")          # changed after the manifest named it
    found = RM.verify_records(doc, ["linux-deb"], staged, world.root, ROOT / "packaging" / "signing" / "release-signing-key.pub")
    assert found == [f"linux-deb: {post['path']} is not the record the manifest names"]
    post["sha256"] = RM.sha256_file(world.root / post["path"])
    found = RM.verify_records(doc, ["linux-deb"], staged, world.root, ROOT / "packaging" / "signing" / "release-signing-key.pub")
    assert found and all("presign_record.py" in f and "refused" in f for f in found)              # no owner signature: the real verifier refuses it


# ── the second review's probes, each now a refusal ───────────────────────────────────────────────────────────────────────────────────

def test_an_audit_in_a_subdirectory_of_the_installers_audits_is_refused_not_ignored(world):
    sha = first_installer(world.doc)["sha256"]
    blocked = audit(sha, A, findings=[{"id": "B1", "severity": "blocker", "status": "open"}], report=world.report(sha))
    world.put(f"audits/{sha}/older/second-auditor.json", blocked)
    assert any("older/second-auditor.json: only audit records (*.json) directly in the directory" in p for p in problems(world))


def test_the_named_audit_may_not_live_in_a_subdirectory_either(world):
    doc = copy.deepcopy(world.doc)
    a = first_installer(doc)
    sha = a["sha256"]
    a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"]
    a["qualification"].append(world.ref("real-build-audit", f"audits/{sha}/x/y.json", audit(sha, A, report=world.report(sha)), AUDIT_HARNESS))
    found = problems(world, doc)
    assert any("is not under audits/<this installer's sha256>/" in p for p in found) and any("x/y.json: only audit records" in p for p in found)


def test_a_boolean_is_not_a_count(world):
    doc = copy.deepcopy(world.doc)
    counts = {"blocker": False, "major": False, "minor": True, "cosmetic": False}                  # True == 1 and False == 0, but they are not counts
    set_audit(world, doc, findings=[{"id": "F6", "severity": "minor", "status": "open"}], findings_by_severity=counts)
    assert any("each count is a whole number" in p for p in problems(world, doc))


def test_a_hand_run_harness_may_name_only_acceptance_drivers(world):
    doc = copy.deepcopy(world.doc)
    a = first_installer(doc)
    sha = a["sha256"]
    blobs = {RM.GATE_TOOL: RM.Git(REPO).blob_sha256(HARNESS, RM.GATE_TOOL)}                       # the gate tool itself, committed and published
    harness = {"scripts_commit": HARNESS, "scripts": [RM.GATE_TOOL], "scripts_sha256": RM.scripts_digest(blobs)}
    a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"]
    a["qualification"].append(world.ref("real-build-audit", f"audits/{sha}/z.json", audit(sha, A, report=world.report(sha), harness=harness), "sha256:" + harness["scripts_sha256"]))
    assert any("are not acceptance drivers" in p for p in problems(world, doc))


def test_a_named_harness_checkout_that_is_dirty_or_unpublished_does_not_fall_back_to_a_scripts_digest(world):
    for extra in ({"commit": UNPUBLISHED, "dirty": True}, {"commit": UNPUBLISHED, "dirty": False}, {"commit": HARNESS, "dirty": True}):
        doc = copy.deepcopy(world.doc)
        a = first_installer(doc)
        sha = a["sha256"]
        harness = dict(SCRIPTS, **extra)                                                            # a valid scripts digest beside a checkout that does not count
        name = f"fallback-{h(json.dumps(extra, sort_keys=True))[:6]}.json"
        a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"]
        a["qualification"].append(world.ref("real-build-audit", f"audits/{sha}/{name}", audit(sha, A, report=world.report(sha), harness=harness), AUDIT_HARNESS))
        found = problems(world, doc)
        assert any(name in p and ("unknown or dirty" in p or "is not the one the reference names" in p) for p in found), (extra, found)
        a["qualification"][-1]["harness"] = "git:" + extra["commit"]
        found = problems(world, doc)
        assert any(name in p and ("unknown or dirty" in p or "not reachable" in p) for p in found), (extra, found)
        (world.root / "audits" / sha / name).unlink()


def test_a_finding_that_is_not_an_object_is_refused_cleanly(world):
    doc = copy.deepcopy(world.doc)
    a = first_installer(doc)
    sha = a["sha256"]
    bad = audit(sha, A, report=world.report(sha))
    bad["findings"] = ["oops"]
    a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"]
    a["qualification"].append(world.ref("real-build-audit", f"audits/{sha}/n.json", bad, AUDIT_HARNESS))
    assert any("is not an object with an id" in p for p in problems(world, doc))                    # no AttributeError


def test_one_retest_does_not_clear_two_findings_with_the_same_id(world):
    doc = copy.deepcopy(world.doc)
    sha = first_installer(doc)["sha256"]
    ev = world.retest(sha, "F1", audit=f"audits/{sha}/dup.json")
    f1 = {"id": "F1", "severity": "blocker", "status": "fixed-in-this-artifact", "evidence": ev}
    f2 = {"id": "F1", "severity": "major", "status": "fixed-in-this-artifact", "evidence": ev}
    set_audit(world, doc, findings=[f1, f2], name="dup.json")
    assert any("finding ids ['F1'] are used twice" in p for p in problems(world, doc))


# ── the third review ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_tag_named_like_the_reviewed_branch_does_not_make_a_commit_published():
    """git resolves refs/tags/origin/main before refs/remotes/origin/main, and the publication checkout fetches every tag: the refs are fully qualified."""
    gr = _load("gate_retention_for_rm", ROOT / "packaging" / "acceptance" / "gate_retention.py")
    assert RM.PUBLISHED_REFS == gr.PUBLISHED_REFS == ("refs/remotes/origin/main", "refs/remotes/origin/release/0.6.0")
    journey_text = (ROOT / "packaging" / "acceptance" / "integrated_journey" / "journey.py").read_text()
    assert 'PUBLISHED_REFS = ("refs/remotes/origin/main", "refs/remotes/origin/release/0.6.0")' in journey_text
    git(REPO, "tag", "origin/main", UNPUBLISHED)
    git(REPO, "tag", "origin/release/0.6.0", UNPUBLISHED)
    try:
        assert RM.Git(REPO, ("origin/main",)).published(UNPUBLISHED)                                # what an unqualified name would have accepted
        assert not RM.Git(REPO).published(UNPUBLISHED)
        assert not gr.published_commit(UNPUBLISHED, REPO)
        assert RM.Git(REPO).published(HARNESS) and gr.published_commit(HARNESS, REPO)
    finally:
        git(REPO, "tag", "-d", "origin/main")
        git(REPO, "tag", "-d", "origin/release/0.6.0")


def test_a_retest_clears_the_finding_of_the_audit_it_names_and_no_other(world):
    """Two auditors report F1 on the same installer; the re-test of the first audit's F1 does not clear the second's (the same id, qualified by its audit)."""
    sha = first_installer(world.doc)["sha256"]
    ev = world.retest(sha, "F1", audit=f"audits/{sha}/first.json")
    fixed = {"id": "F1", "severity": "blocker", "status": "fixed-in-this-artifact", "evidence": ev}
    doc = copy.deepcopy(world.doc)
    set_audit(world, doc, findings=[fixed], name="first.json")
    assert problems(world, doc) == []
    world.put(f"audits/{sha}/second.json", audit(sha, A, findings=[dict(fixed, severity="major")], report=world.report(sha)))   # another audit, the same retest
    found = problems(world, doc)
    assert any("second.json refuses this installer" in p and "answers the audit" in p for p in found), found


@pytest.mark.parametrize("script,text", [
    ("packaging/acceptance/ui_audit/lib", "not regular files"),                                     # a directory (a tree)
    ("packaging/acceptance/ui_audit/link.py", "not regular files"),                                 # a symbolic link (120000)
    ("packaging/acceptance/ui_audit/", "not regular files"),
])
def test_a_harness_script_is_a_regular_file(world, script, text):
    sha = first_installer(world.doc)["sha256"]
    blobs = {DRIVER: RM.Git(REPO).blob_sha256(HARNESS, DRIVER)}
    harness = {"scripts_commit": HARNESS, "scripts": [DRIVER, script], "scripts_sha256": RM.scripts_digest(blobs)}
    doc = copy.deepcopy(world.doc)
    a = first_installer(doc)
    a["qualification"] = [r for r in a["qualification"] if r["kind"] != "real-build-audit"]
    a["qualification"].append(world.ref("real-build-audit", f"audits/{sha}/s.json", audit(sha, A, report=world.report(sha), harness=harness), "sha256:" + harness["scripts_sha256"]))
    assert any(text in p for p in problems(world, doc))
    assert RM.Git(REPO).blob_sha256(HARNESS, script) is None and RM.Git(REPO).blob_sha256(HARNESS, DRIVER)


def test_the_harness_allowlist_is_closed_and_holds_every_module_its_drivers_import():
    for ok in (DRIVER, "packaging/acceptance/context_ui.mjs", "packaging/acceptance/waits.mjs", "packaging/acceptance/sqlite_busy.mjs", "packaging/acceptance/ui_workflow.mjs",
               "packaging/acceptance/integrated_journey/journey.py"):
        assert RM.harness_script_allowed(ok), ok
    for bad in (RM.GATE_TOOL, "packaging/acceptance/required_gates.json", "packaging/acceptance/safety_findings.json", "packaging/signing/presign_record.py",
                "packaging/acceptance/a_new_gate.py", "packaging/acceptance/ui_audit/../gate_retention.py", "/etc/passwd"):
        assert not RM.harness_script_allowed(bad), bad
    acceptance = ROOT / "packaging" / "acceptance"
    for f in sorted(acceptance.rglob("*.mjs")):
        rel = f.relative_to(ROOT).as_posix()
        if not RM.harness_script_allowed(rel):
            continue
        for spec in re.findall(r"""(?:from\s+|import\s*\(\s*)['"](\.{1,2}/[^'"]+)['"]""", f.read_text()):
            target = (f.parent / spec).resolve().relative_to(ROOT.resolve()).as_posix()
            assert RM.harness_script_allowed(target), f"{rel} imports {target}, which a harness cannot name"


def test_the_windows_signing_runs_take_a_prebuild_only_from_a_reviewed_branch():
    for name in ("windows-signing-r0prime.yml", "windows-signing-r0prime-arm64.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text()
        assert "--json headBranch -q .headBranch > prebuild-branch.txt" in text and "grep -Eqx 'main|release/0\\.6\\.0' prebuild-branch.txt" in text, name


def test_the_post_publication_run_records_the_installed_file():
    text = (ROOT / ".github" / "workflows" / "published-artifacts-acceptance.yml").read_text()
    record = text.index("Record the file that was installed")
    assert text.index("Linux - unpack the AppImage") < record < text.index("Native checks of the installed app")
    assert 'doc["installed_sha256"] = hashlib.sha256(open(os.environ["ASSET"], "rb").read()).hexdigest()' in text


def test_stage_takes_signing_evidence_only_of_the_installers_own_platform():
    win, mac = b"distribution:    gate enforced (--distribution) and passed\n", b"distribution gate: enforced (--distribution) and passed\n"
    assert RM._platform_problems(["App_x64_en-US.msi", "App_x64-setup.exe"], [win]) == []
    assert RM._platform_problems(["App_x64_en-US.msi"], [mac])                       # a macOS evidence file never stands for a Windows group
    assert RM._platform_problems(["App_aarch64.dmg"], [win])
    assert RM._platform_problems(["App_amd64.deb"], []) == []                         # an unsigned group needs none


# ── owner ruling 2026-12-26: the windows group's hosted exact-source copies come from native-packaging, and only they ─────────────────

def test_the_windows_group_takes_only_its_hosted_copies_from_native_packaging(tmp_path):
    doc = manifest(windows=True, root=tmp_path / "evidence")
    w = World(tmp_path / "evidence")
    g = doc["groups"]["windows"]
    g["build"].append({"workflow": "native-packaging.yml", "run_id": "51302906003", "artifacts": ["third-party-sources"]})
    g["artifacts"] += [{"file": "windows-third-party-sources-index.json", "role": "source-index", "sha256": "7" * 64, "size": 10, "build_artifact": "third-party-sources"},
                       {"file": "nsis-3.11-src.tar.bz2", "role": "source", "sha256": "8" * 64, "size": 10, "build_artifact": "third-party-sources"}]
    base = [p for p in problems(w, doc, groups=["windows"], draft=True)]
    assert not any("third-party-sources" in p or "native-packaging" in p for p in base), base
    bad = copy.deepcopy(doc)
    bad["groups"]["windows"]["build"][-1]["artifacts"].append("redevops-windows-2022")
    assert any("built by native-packaging.yml" in p for p in problems(w, bad, groups=["windows"], draft=True))
    bad = copy.deepcopy(doc)
    first_installer(bad, "windows")["build_artifact"] = "third-party-sources"
    assert any("only role source or source-index may come from it" in p for p in problems(w, bad, groups=["windows"], draft=True))


# ── owner decision 2026-12-28: the Windows on Arm installers are an OCI artifact on GHCR (group windows-arm64, channel ghcr) ────────────

ARM64_FILES = {"windows-arm64 (msi)": "Agentic.Apps.R0-prime_0.1.12_arm64_en-US.msi", "windows-arm64 (nsis exe)": "Agentic.Apps.R0-prime_0.1.12_arm64-setup.exe"}


@pytest.fixture()
def arm64(tmp_path, monkeypatch):
    """A manifest with a qualified windows-arm64 group built at the windows group's pin (B) by the named arm64 signing run 888, and real files for it."""
    monkeypatch.setitem(GROUP_VARIANTS, "windows-arm64", list(RM.OCI_VARIANTS["windows-arm64"]))      # only for World.group; required_gates.json is not changed
    w = World(tmp_path / "evidence")
    g = w.group("windows-arm64", B, TB, RM.WINDOWS_ARM64_SIGNING_WORKFLOW, "888")
    g["channel"] = "ghcr"
    g["build"][0]["artifacts"] = ["signed-containers-final"]
    g["artifacts"].append({"file": "EVIDENCE.txt", "asset": "EVIDENCE-windows-arm64.txt", "role": "evidence", "sha256": "", "size": 0})
    src = tmp_path / "dl" / "signed-containers-final"
    src.mkdir(parents=True)
    for a in g["artifacts"]:
        a["build_artifact"] = "signed-containers-final"
        if a["role"] == "installer":
            a["file"] = ARM64_FILES[a["variant"]]
            body = ("installer " + a["variant"]).encode()
        elif a["role"] == "evidence":                                  # the signing run's evidence: distribution-mode signing, as stage requires of a signed group
            body = f"build commit {B}\ndistribution:    gate enforced (--distribution) and passed\nRESULT: signify verification PASS\n".encode()
        else:
            body = json.dumps({"bomFormat": "CycloneDX", "components": [{"name": "x"}], "metadata": {"component": {"properties": [{"name": "redevops:source-commit", "value": B}]}}}).encode()
        a["sha256"], a["size"] = hashlib.sha256(body).hexdigest(), len(body)
        (src / a["file"]).write_bytes(body)
    for a in g["artifacts"]:                                           # records bound to the files' real digests, as the owner's would be
        if a["role"] == "installer":
            a["qualification"] = [q for q in a["qualification"] if q["kind"] != "real-build-audit"] + [w.audit_ref(a["sha256"], B)]
    post = json.loads((w.root / g["records"]["postsign"]["path"]).read_text())
    post["signed_links"] = {a["variant"]: {"unsigned_sha256": a["sha256"], "signed_sha256": a["sha256"]} for a in g["artifacts"] if a["role"] == "installer"}
    report = json.loads((w.root / g["records"]["release_gate_report"]["path"]).read_text())
    report["evidence_record"]["signed_artifacts"] = {v: s["signed_sha256"] for v, s in post["signed_links"].items()}
    p = w.ref("postsign-record", g["records"]["postsign"]["path"], post, TOOL)
    r = w.ref("release-gate-report", g["records"]["release_gate_report"]["path"], report, TOOL)
    g["records"] = {"postsign": {k: p[k] for k in ("path", "sha256")}, "release_gate_report": {k: r[k] for k in ("path", "sha256")}}
    for a in g["artifacts"]:
        if a["role"] == "installer":
            a["qualification"] = [p, r] + [q for q in a["qualification"] if q["kind"] == "real-build-audit"]
    w.doc = {"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "product": {"name": "Agentic Apps R0-prime", "version": "0.1.12"},
             "groups": {"windows": {"status": "pending", "channel": "github-release"}, "windows-arm64": g}}
    w.freeze = {"groups": {"windows": {"commit": B, "tree": TB}}}
    w.dl = tmp_path / "dl"
    w.tmp = tmp_path
    monkeypatch.setattr(RM, "release_state_problem", lambda path, channel: None if channel == "ghcr" else "not a release of channel ghcr")
    return w


def arm64_problems(w, doc=None, **kw):
    kw.setdefault("freeze", w.freeze)
    return RM.validate(doc or w.doc, ["windows-arm64"], REPO, [str(w.root)], **kw)["problems"]


def signed_v1(w, **over):
    """The owner-signed release-manifest.json (schema /1, scripts/release/verify_signed.py) of the seven-variant release, naming the arm64 files under ghcr_artifacts."""
    inst = [a for a in w.doc["groups"]["windows-arm64"]["artifacts"] if a["role"] == "installer"]
    doc = {"schema": "redevops.release-manifest/1", "release_commit": B,
           "platforms": {"windows": [{"name": "App_x64_en-US.msi", "sha256": "1" * 64, "size": 3}]},
           "ghcr_artifacts": {"windows-arm64": [{"name": a["file"], "sha256": a["sha256"], "size": a["size"]} for a in inst]}}
    doc.update(over)
    return doc


def store_track(**over):
    doc = {"arch": "arm64", "results": [{"check": c, "status": "pass"} for c in RM._presign_record().ARM64_STORE_TRACK]}
    doc.update(over)
    return doc


def test_the_windows_arm64_group_is_qualified_like_any_group_and_built_at_the_windows_pin(arm64):
    assert "windows-arm64" in RM.GROUPS and RM.CHANNELS["windows-arm64"] == "ghcr" and RM.BUILD_WORKFLOWS["windows-arm64"] == ("windows-signing-r0prime-arm64.yml",)
    assert "windows-arm64" not in GROUP_VARIANTS or GROUP_VARIANTS["windows-arm64"] == list(RM.OCI_VARIANTS["windows-arm64"])
    assert "windows-arm64" not in json.loads((ROOT / "packaging" / "acceptance" / "required_gates.json").read_text())["platform_groups"]["groups"]
    assert arm64_problems(arm64) == []
    assert any("freeze.json pins no commit for the windows group" in p for p in arm64_problems(arm64, freeze={"groups": {}}))
    assert any("a group is published from the commit it was frozen at" in p for p in arm64_problems(arm64, freeze={"groups": {"windows": {"commit": A, "tree": TA}}}))
    doc = copy.deepcopy(arm64.doc)
    doc["groups"]["windows-arm64"]["artifacts"] = [a for a in doc["groups"]["windows-arm64"]["artifacts"] if a.get("variant") != "windows-arm64 (nsis exe)"]
    assert any("the group is ['windows-arm64 (msi)', 'windows-arm64 (nsis exe)']" in p for p in arm64_problems(arm64, doc))
    doc = copy.deepcopy(arm64.doc)
    doc["groups"]["windows-arm64"]["build"][0]["workflow"] = RM.WINDOWS_SIGNING_WORKFLOW
    assert any("built by windows-signing-r0prime.yml; the windows-arm64 group's files come from" in p for p in arm64_problems(arm64, doc))
    doc = copy.deepcopy(arm64.doc)
    first_installer(doc, "windows-arm64")["qualification"] = [q for q in first_installer(doc, "windows-arm64")["qualification"] if q["kind"] != "real-build-audit"]
    assert arm64_problems(arm64, doc)                                  # no real-build audit, no publication


def test_the_windows_arm64_files_come_only_from_the_arm64_signing_run_and_never_with_a_github_release_group(arm64):
    assert RM.sources(arm64.doc, ["windows-arm64"]) == [("windows-arm64", RM.WINDOWS_ARM64_SIGNING_WORKFLOW, "888", "signed-containers-final")]
    doc = copy.deepcopy(arm64.doc)
    doc["groups"]["windows"] = manifest(windows=True, root=arm64.tmp / "w")["groups"]["windows"]
    with pytest.raises(RM.Refused, match="never with a GitHub Release group"):
        RM.sources(doc, ["windows", "windows-arm64"])
    doc["groups"]["windows-arm64"]["build"][0]["workflow"] = RM.WINDOWS_SIGNING_WORKFLOW
    with pytest.raises(RM.Refused, match="takes files from a Windows signing run"):          # the x64 signing run never stands for it
        RM.sources(doc, ["windows-arm64"])
    doc["groups"]["windows-arm64"]["build"][0]["workflow"] = "native-packaging.yml"
    with pytest.raises(RM.Refused, match="come from a windows-signing-r0prime-arm64.yml run"):
        RM.sources(doc, ["windows-arm64"])
    doc["groups"]["linux-deb"] = manifest(root=arm64.tmp / "l")["groups"]["linux-deb"]
    doc["groups"]["linux-deb"]["build"][0]["workflow"] = RM.WINDOWS_ARM64_SIGNING_WORKFLOW
    with pytest.raises(RM.Refused, match="linux-deb: takes files from a Windows arm64 signing run"):
        RM.sources(doc, ["linux-deb"])


@pytest.mark.parametrize("group,workflow,over,signing,arm64_signing,text", [
    ("windows-arm64", RM.WINDOWS_ARM64_SIGNING_WORKFLOW, {}, "", "888", None),
    ("windows-arm64", RM.WINDOWS_ARM64_SIGNING_WORKFLOW, {}, "888", "", "named arm64 signing run"),            # the x64 signing run id does not stand for it
    ("windows-arm64", RM.WINDOWS_ARM64_SIGNING_WORKFLOW, {}, "", "889", "named arm64 signing run"),
    ("windows-arm64", RM.WINDOWS_ARM64_SIGNING_WORKFLOW, {"head_branch": "main"}, "", "888", "named arm64 signing run"),
    ("windows-arm64", RM.WINDOWS_ARM64_SIGNING_WORKFLOW, {"head_branch": "feat/x"}, "", "888", "named arm64 signing run"),
    ("windows-arm64", RM.WINDOWS_ARM64_SIGNING_WORKFLOW, {"conclusion": "failure"}, "", "888", "not completed/success"),
    ("windows", RM.WINDOWS_ARM64_SIGNING_WORKFLOW, {}, "", "888", "named arm64 signing run"),                  # another group never takes the arm64 run
    ("windows-arm64", RM.WINDOWS_SIGNING_WORKFLOW, {"path": ".github/workflows/windows-signing-r0prime.yml"}, "888", "888", "files come from"),
])
def test_the_arm64_signing_run_is_the_one_the_person_named_on_release_0_6_0(group, workflow, over, signing, arm64_signing, text):
    run = run_doc(**{"id": 888, "path": f".github/workflows/{workflow}", "head_branch": "release/0.6.0", "head_sha": B, **over})
    found = RM.run_problems(group, workflow, "888", run, "", signing, RM.Git(REPO), "signed-containers-final", arm64_signing)
    assert (found == []) if text is None else any(text in p for p in found), found


def test_the_check_run_command_takes_the_arm64_signing_run(tmp_path):
    f = tmp_path / "run.json"
    f.write_text(json.dumps(run_doc(id=888, path=".github/workflows/windows-signing-r0prime-arm64.yml", head_branch="release/0.6.0", head_sha=B)))
    base = ["check-run", "--group", "windows-arm64", "--workflow", RM.WINDOWS_ARM64_SIGNING_WORKFLOW, "--run-id", "888", "--run-json", str(f), "--pin", B, "--repo", str(REPO)]
    assert RM.main(base + ["--arm64-signing-run-id", "888"]) == 0
    assert RM.main(base + ["--arm64-signing-run-id", "887"]) == 1
    assert RM.main(base) == 1


def test_stage_takes_the_arm64_group_only_for_channel_ghcr_and_alone(arm64):
    names = RM.stage(arm64.doc, ["windows-arm64"], arm64.dl, arm64.tmp / "oci", "ghcr")
    assert sorted(names) == sorted([RM.asset_name(a) for a in arm64.doc["groups"]["windows-arm64"]["artifacts"]] + ["release-manifest.windows-arm64.json"])
    assert RM.file_problems(arm64.doc, ["windows-arm64"], arm64.tmp / "oci") == []
    paths, extra = RM.staged_installers(arm64.doc, ["windows-arm64"], arm64.tmp / "oci")
    assert sorted(Path(p).name for p in paths) == sorted(ARM64_FILES.values()) and extra == []
    for channel in ("github-release", "github-prerelease", None):
        with pytest.raises(RM.Refused, match="staged only for channel ghcr"):
            RM.stage(arm64.doc, ["windows-arm64"], arm64.dl, arm64.tmp / f"x-{channel}", channel)
    with pytest.raises(RM.Refused, match="channel ghcr stages only an OCI group"):
        RM.stage(arm64.doc, ["windows"], arm64.dl, arm64.tmp / "y", "ghcr")
    with pytest.raises(RM.Refused, match="alone"):
        RM.stage(arm64.doc, ["windows", "windows-arm64"], arm64.dl, arm64.tmp / "z", "ghcr")


def test_the_oci_tags_are_the_product_version(arm64):
    assert RM.oci_tags(arm64.doc, "windows-arm64") == ("0.1.12-windows-arm64", "0.1.12-manifest")
    doc = copy.deepcopy(arm64.doc)
    doc["product"]["version"] = "0.1.12-rc1;x"
    with pytest.raises(RM.Refused, match="not a plain version"):
        RM.oci_tags(doc, "windows-arm64")
    with pytest.raises(RM.Refused, match="not an OCI group"):
        RM.oci_tags(arm64.doc, "windows")


def test_the_oci_push_needs_the_owner_signed_manifest_to_name_exactly_these_installers_and_every_store_track_row_passed(arm64):
    staged = arm64.tmp / "oci"
    RM.stage(arm64.doc, ["windows-arm64"], arm64.dl, staged, "ghcr")
    assert RM.oci_problems(arm64.doc, "windows-arm64", staged, signed_v1(arm64), store_track()) == []
    inst = signed_v1(arm64)["ghcr_artifacts"]["windows-arm64"]
    for change, text in (
            (dict(schema="redevops.release-manifest/2"), "not schema redevops.release-manifest/1"),
            (dict(release_commit=A), "the signed release-manifest.json is of"),
            (dict(ghcr_artifacts={}), "names under ghcr_artifacts.windows-arm64 nothing"),
            (dict(ghcr_artifacts={"windows-arm64": inst[:1]}), "names under ghcr_artifacts.windows-arm64"),
            (dict(ghcr_artifacts={"windows-arm64": inst + inst[:1]}), "names under ghcr_artifacts.windows-arm64"),
            (dict(ghcr_artifacts={"windows-arm64": [{**inst[0], "sha256": "0" * 64}, inst[1]]}), "names under ghcr_artifacts.windows-arm64"),
            (dict(ghcr_artifacts={"windows-arm64": [{**inst[0], "size": 1}, inst[1]]}), "names under ghcr_artifacts.windows-arm64"),
            (dict(platforms={"windows": [inst[0]]}), "under platforms")):
        found = RM.oci_problems(arm64.doc, "windows-arm64", staged, signed_v1(arm64, **change), store_track())
        assert any(text in p for p in found), (change, found)
    rows = store_track()["results"]
    for st in (store_track(arch="x64"), store_track(results=rows[:-1]), store_track(results=rows + rows[:1]),
               store_track(results=[{**rows[0], "status": "fail"}] + rows[1:]), None, {"arch": "arm64"}):
        assert any("Store-track results" in p for p in RM.oci_problems(arm64.doc, "windows-arm64", staged, signed_v1(arm64), st)), st
    assert any("only a qualified group" in p for p in RM.oci_problems({**arm64.doc, "groups": {**arm64.doc["groups"], "windows-arm64": {
        **arm64.doc["groups"]["windows-arm64"], "status": "pending"}}}, "windows-arm64", staged, signed_v1(arm64), store_track()))
    (staged / "extra.txt").write_text("x")
    assert any("does not name" in p for p in RM.oci_problems(arm64.doc, "windows-arm64", staged, signed_v1(arm64), store_track()))


def test_the_oci_commands(arm64, capsys):
    staged = arm64.tmp / "oci"
    RM.stage(arm64.doc, ["windows-arm64"], arm64.dl, staged, "ghcr")
    m, s, t = arm64.tmp / "m.json", arm64.tmp / "signed.json", arm64.tmp / "st.json"
    m.write_text(json.dumps(arm64.doc))
    s.write_text(json.dumps(signed_v1(arm64)))
    t.write_text(json.dumps(store_track()))
    assert RM.main(["oci-tag", "--manifest", str(m), "--group", "windows-arm64"]) == 0
    assert capsys.readouterr().out.strip() == "0.1.12-windows-arm64 0.1.12-manifest"
    base = ["oci-check", "--manifest", str(m), "--group", "windows-arm64", "--staged", str(staged), "--signed-manifest", str(s)]
    assert RM.main(base + ["--store-track", str(t)]) == 0
    assert RM.main(base + ["--store-track", str(arm64.tmp / "missing.json")]) == 1
    assert "OCI PUBLICATION REFUSED" in capsys.readouterr().err


def test_release_publish_cannot_name_the_arm64_group():
    assert "windows-arm64" not in RM.WORKFLOW_PUBLISHABLE
    t = (ROOT / ".github" / "workflows" / "release-publish.yml").read_text()
    assert "windows-arm64" not in t and "ghcr" not in t


def test_the_desktop_set_on_ghcr_is_one_tag_per_platform_and_the_manifest_and_the_release_groups_keep_their_channel(arm64, capsys):
    assert RM.oci_all_tags(arm64.doc) == ["0.1.12-macos-arm64", "0.1.12-windows-x64", "0.1.12-windows-arm64", "0.1.12-linux-amd64", "0.1.12-linux-arm64",
                                          "0.1.12-manifest"]
    assert set(RM.oci_tags(arm64.doc, "windows-arm64")) <= set(RM.oci_all_tags(arm64.doc))
    assert not any("snap" in t for t in RM.oci_all_tags(arm64.doc))                   # the Snap Store distributes snaps
    assert {g: RM.CHANNELS[g] for g in ("windows", "linux-deb", "linux-appimage", "macos-dmg")} == {
        "windows": "github-release", "linux-deb": "github-release", "linux-appimage": "github-release", "macos-dmg": "github-release"}
    assert RM.OCI_GROUPS == ("windows-arm64",)                                         # the mirror of the release groups is not a channel of theirs
    m = arm64.tmp / "m.json"
    m.write_text(json.dumps(arm64.doc))
    assert RM.main(["oci-tags", "--manifest", str(m)]) == 0
    assert capsys.readouterr().out.split() == RM.oci_all_tags(arm64.doc)
    m.write_text(json.dumps({**arm64.doc, "product": {"version": "0.1"}}))
    assert RM.main(["oci-tags", "--manifest", str(m)]) != 0


# ── the stage command takes channel ghcr for an OCI group (oci-desktop-release.yml calls it so), and only for one ─────────────────────────

def test_the_stage_command_accepts_channel_ghcr_for_an_oci_group_and_still_refuses_it_for_any_other(arm64, capsys):
    m = arm64.tmp / "m.json"
    m.write_text(json.dumps(arm64.doc))
    base = ["stage", "--manifest", str(m), "--from", str(arm64.dl), "--channel", "ghcr"]
    assert RM.main(base + ["--groups", "windows-arm64", "--into", str(arm64.tmp / "oci")]) == 0                  # what oci-desktop-release.yml runs
    assert sorted(capsys.readouterr().out.split("\n")[:-1]) == sorted(
        [RM.asset_name(a) for a in arm64.doc["groups"]["windows-arm64"]["artifacts"]] + ["release-manifest.windows-arm64.json"])
    assert RM.file_problems(arm64.doc, ["windows-arm64"], arm64.tmp / "oci") == []
    assert RM.main(base + ["--groups", "windows", "--into", str(arm64.tmp / "x")]) == 1                          # a GitHub Release group: never ghcr
    assert "channel ghcr stages only an OCI group" in capsys.readouterr().err and not (arm64.tmp / "x").exists()
    assert RM.main(base + ["--groups", "windows,windows-arm64", "--into", str(arm64.tmp / "y")]) == 1            # an OCI group is staged alone
    assert "alone" in capsys.readouterr().err
    for channel in ("github-release", "github-prerelease"):                                                     # and an OCI group only for ghcr
        assert RM.main(["stage", "--manifest", str(m), "--from", str(arm64.dl), "--channel", channel, "--groups", "windows-arm64",
                        "--into", str(arm64.tmp / f"z-{channel}")]) == 1
        assert "staged only for channel ghcr" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        RM.main(["stage", "--manifest", str(m), "--from", str(arm64.dl), "--channel", "snap-stable", "--groups", "windows-arm64", "--into", str(arm64.tmp / "w")])
    wf = (ROOT / ".github" / "workflows" / "oci-desktop-release.yml").read_text()
    assert 'release_manifest.py stage --manifest "packaging/release/manifests/$TAG.json" --groups "$GROUP" --from dl --into "stage/$GROUP" --channel ghcr' in wf


# ── the windows x64 SBOM comes from the native-packaging run (artifact redevops-windows-2022), role sbom only ─────────────────────────────

def windows_with_native_sbom(tmp_path):
    w = World(tmp_path / "evidence")
    doc = manifest(windows=True, root=tmp_path / "evidence")
    g = doc["groups"]["windows"]
    g["build"].append({"workflow": "native-packaging.yml", "run_id": "52172526939", "artifacts": ["redevops-windows-2022"]})
    sbom = next(a for a in g["artifacts"] if a["role"] == "sbom")
    sbom.update({"file": "sbom.cdx.json", "asset": "sbom-windows-x64.cdx.json", "build_artifact": "redevops-windows-2022"})
    return w, doc


def test_the_windows_group_takes_its_sbom_and_only_its_sbom_from_the_native_packaging_windows_artifact(tmp_path):
    w, doc = windows_with_native_sbom(tmp_path)
    assert problems(w, doc, groups=["windows"]) == []
    assert RM.sbom_only("windows", "native-packaging.yml", ["redevops-windows-2022"]) and RM.sbom_only("windows", "native-packaging.yml", "redevops-windows-2022")
    assert not RM.sbom_only("windows", "native-packaging.yml", ["redevops-windows-2022", "redevops-ubuntu-24.04"])
    assert not RM.sbom_only("linux-deb", "native-packaging.yml", ["redevops-windows-2022"])
    assert not RM.sbom_only("windows", "snap-railsapps.yml", ["redevops-windows-2022"])
    bad = copy.deepcopy(doc)                                                    # an installer from that artifact: the unsigned build, never published
    first_installer(bad, "windows")["build_artifact"] = "redevops-windows-2022"
    assert any("only role sbom may come from it" in p for p in problems(w, bad, groups=["windows"]))
    bad = copy.deepcopy(doc)                                                    # any other artifact of that workflow: refused as before
    bad["groups"]["windows"]["build"][-1]["artifacts"].append("redevops-ubuntu-24.04")
    assert any("built by native-packaging.yml" in p for p in problems(w, bad, groups=["windows"]))
    bad = copy.deepcopy(doc)                                                    # the SBOM artifact from another workflow: refused
    bad["groups"]["windows"]["build"][-1]["workflow"] = "my-build.yml"
    assert any("built by my-build.yml" in p for p in problems(w, bad, groups=["windows"]))
    bad = copy.deepcopy(doc)                                                    # another group may not take it
    bad["groups"]["linux-deb"]["build"].append({"workflow": "snap-railsapps.yml", "run_id": "1", "artifacts": ["redevops-windows-2022"]})
    assert any("built by snap-railsapps.yml" in p for p in problems(w, bad, groups=["linux-deb"]))
    # release-publish downloads it from that run: sources() names it beside the signing run's artifact, and the two artifacts never collide
    rows = RM.sources(doc, ["windows"])
    assert ("windows", "native-packaging.yml", "52172526939", "redevops-windows-2022") in rows
    assert ("windows", RM.WINDOWS_SIGNING_WORKFLOW, "777", "signed-containers-final") in rows


@pytest.mark.parametrize("over,pin,text", [
    ({}, B, None),                                                                                    # a dispatch run of the windows group's commit on main
    ({"head_branch": "release/0.6.0"}, B, None),
    ({"head_branch": "qual/desktop-0.1.12-candidate"}, B, "a build counts only from main or release/0.6.0"),
    ({"event": "push", "head_branch": "v0.8.6"}, B, "a build counts only from main or release/0.6.0"),   # native-packaging's push runs are tag builds
    ({"event": "pull_request"}, B, "pull_request run builds a merge commit"),
    ({"head_sha": A}, B, "is frozen at"),                                                             # another commit than the windows pin
    ({"conclusion": "failure"}, B, "not completed/success"),
    ({"path": ".github/workflows/other.yml"}, B, "files come from"),
    ({"head_sha": UNPUBLISHED}, UNPUBLISHED, "never reviewed"),
])
def test_the_windows_sbom_run_is_checked_like_a_linux_build_run(over, pin, text):
    run = run_doc(**{"id": 52172526939, "head_sha": B, **over})
    found = RM.run_problems("windows", "native-packaging.yml", "52172526939", run, pin, "777", RM.Git(REPO), "redevops-windows-2022")
    assert (found == []) if text is None else any(text in p for p in found), found
    if text is None:      # only that artifact: any other of the same run is not the group's
        assert any("files come from" in p for p in RM.run_problems("windows", "native-packaging.yml", "52172526939", run, pin, "777", RM.Git(REPO),
                                                                    "redevops-ubuntu-24.04"))


def test_the_check_run_command_takes_the_windows_sbom_run(tmp_path):
    f = tmp_path / "run.json"
    f.write_text(json.dumps(run_doc(id=52172526939, head_branch="release/0.6.0", head_sha=B)))
    base = ["check-run", "--group", "windows", "--workflow", "native-packaging.yml", "--run-id", "52172526939", "--run-json", str(f), "--pin", B,
            "--signing-run-id", "777", "--repo", str(REPO)]
    assert RM.main(base + ["--artifact", "redevops-windows-2022"]) == 0
    assert RM.main(base + ["--artifact", "redevops-macos-15"]) == 1
    assert RM.main(base[:-6] + ["--pin", A, "--signing-run-id", "777", "--repo", str(REPO), "--artifact", "redevops-windows-2022"]) == 1


# ── a GA release (channel github-release): a draft until the owner publishes it; one page never mixes release states ─────────────────────

def test_a_github_release_publication_adds_only_to_a_draft_that_is_not_a_prerelease():
    draft = {"draft": True, "prerelease": False, "assets": [asset("release-manifest.linux-deb.json", "1" * 64), asset("App_amd64.deb", "2" * 64)]}
    assert RM.existing_problems(None, ["App_amd64.AppImage"], channel="github-release") == []                 # the first group creates the draft
    assert RM.existing_problems(draft, ["App_amd64.AppImage", "release-manifest.linux-appimage.json"], channel="github-release") == []
    assert any("already on the release: ['App_amd64.deb']" in p for p in RM.existing_problems(draft, ["App_amd64.deb"], channel="github-release"))
    assert any("no longer a draft" in p for p in RM.existing_problems(dict(draft, draft=False), ["x.AppImage"], channel="github-release"))   # public
    assert any("is a prerelease" in p for p in RM.existing_problems(dict(draft, draft=False, prerelease=True), ["x.AppImage"], channel="github-release"))
    assert any("is a prerelease" in p for p in RM.existing_problems(dict(draft, prerelease=True), ["x.AppImage"], channel="github-release"))
    # and the prerelease channel refuses a draft or a release exactly as before: the two never meet on one page
    for page in (draft, dict(draft, draft=False)):
        assert any("not a published prerelease" in p for p in RM.existing_problems(page, ["x.AppImage"], channel="github-prerelease"))
    assert RM.existing_problems(dict(draft, draft=False, prerelease=True), ["x.AppImage"], channel="github-prerelease") == []
    assert any("unknown channel" in p for p in RM.existing_problems(None, ["x"], channel="ghcr"))


def test_after_a_github_release_upload_the_page_is_still_a_draft_with_exactly_the_scanned_files(tmp_path):
    before = {"draft": True, "prerelease": False, "assets": [asset("App_amd64.deb", "2" * 64)]}
    after = {"draft": True, "prerelease": False, "body": "notes", "assets": [asset("App_amd64.deb", "2" * 64), asset("App_amd64.AppImage", "3" * 64)]}
    assert RM.published_problems(["3" * 64], before, after, "notes", "github-release") == []
    assert RM.published_problems(["3" * 64], None, dict(after, assets=after["assets"][1:]), "notes", "github-release") == []     # it created the draft
    assert any("not a draft" in p for p in RM.published_problems(["3" * 64], before, dict(after, draft=False), "notes", "github-release"))
    assert any("not a draft" in p for p in RM.published_problems(["3" * 64], before, dict(after, prerelease=True), "notes", "github-release"))
    assert any("not the scanned files" in p for p in RM.published_problems(["4" * 64], before, after, "notes", "github-release"))
    assert any("earlier assets changed" in p for p in RM.published_problems(["3" * 64], before, dict(after, assets=after["assets"][1:]), "notes", "github-release"))
    assert any("not marked prerelease" in p for p in RM.published_problems(["3" * 64], before, after, "notes", "github-prerelease"))
    assert RM.published_problems(["3" * 64], before, None, "notes", "github-release") == ["the release does not exist after the upload"]
    files = {n: tmp_path / n for n in ("scanned", "before", "published", "notes")}
    files["scanned"].write_text("3" * 64 + "\n")
    files["before"].write_text(json.dumps(before))
    files["published"].write_text(json.dumps(after))
    files["notes"].write_text("notes\n")
    args = ["published-check"] + [x for k, f in files.items() for x in (f"--{k}", str(f))]
    assert RM.main(args + ["--channel", "github-release"]) == 0
    assert RM.main(args + ["--channel", "github-prerelease"]) == 1
    files["published"].write_text("")                                         # release-json found no release of the tag after the upload
    assert RM.main(args + ["--channel", "github-release"]) == 1
    with pytest.raises(SystemExit):
        RM.main(args)


def test_the_release_page_is_read_from_the_release_list_drafts_included_and_two_of_one_tag_refuse(tmp_path, capsys):
    rel = {"tag_name": "r0prime-v0.1.13", "draft": True, "prerelease": False, "assets": []}
    other = {"tag_name": "r0prime-v0.1.12", "draft": False, "prerelease": False, "assets": []}
    assert RM.release_of([[other], [rel]], "r0prime-v0.1.13") == rel                          # a draft is found (releases/tags/<tag> never returns one)
    assert RM.release_of([[other]], "r0prime-v0.1.13") is None
    assert RM.release_of([], "r0prime-v0.1.13") is None
    with pytest.raises(RM.Refused, match="2 releases have the tag r0prime-v0.1.13"):
        RM.release_of([[rel], [dict(rel, draft=False)]], "r0prime-v0.1.13")
    with pytest.raises(RM.Refused, match="list of pages"):
        RM.release_of([rel], "r0prime-v0.1.13")                                              # not gh api --paginate --slurp
    pages = tmp_path / "releases.json"
    pages.write_text(json.dumps([[other, rel]]))
    assert RM.main(["release-json", "--releases", str(pages), "--tag", "r0prime-v0.1.13"]) == 0
    assert json.loads(capsys.readouterr().out) == rel
    assert RM.main(["release-json", "--releases", str(pages), "--tag", "r0prime-v0.1.14"]) == 0
    assert capsys.readouterr().out == ""                                                     # no release yet: before.json stays empty
    pages.write_text(json.dumps([[rel, rel]]))
    assert RM.main(["release-json", "--releases", str(pages), "--tag", "r0prime-v0.1.13"]) == 1
    pages.write_text("{")
    assert RM.main(["release-json", "--releases", str(pages), "--tag", "r0prime-v0.1.13"]) == 1


def test_the_owner_checks_that_every_github_group_is_on_the_draft_before_publishing_it(tmp_path):
    doc = manifest(windows=True, root=tmp_path / "evidence")
    doc["groups"]["macos-dmg"] = {"status": "qualified", "channel": "github-release", "source": {"commit": A, "tree": TA}, "build": [],
                                  "artifacts": [{"file": "App_aarch64.dmg", "role": "installer", "variant": "macos-arm64 (dmg)", "sha256": "9" * 64, "size": 5}]}
    on_page = [(RM.asset_name(a), a["sha256"]) for n in ("linux-deb", "linux-appimage", "windows", "macos-dmg") for a in doc["groups"][n]["artifacts"]]
    draft = {"tag_name": "r0prime-v0.1.13", "draft": True, "prerelease": False, "assets": [asset(n, s) for n, s in on_page] + [asset("release-manifest.windows.json", "0" * 64)]}
    assert RM.draft_problems(doc, draft) == []
    assert any("App_aarch64.dmg: not on the draft" in p for p in RM.draft_problems(doc, dict(draft, assets=draft["assets"][:-2])))   # the hand-staged dmg missing
    assert any("another sha256" in p for p in RM.draft_problems(doc, dict(draft, assets=[asset(n, "f" * 64) for n, _ in on_page])))
    assert any("not a draft" in p for p in RM.draft_problems(doc, dict(draft, draft=False)))
    assert any("not a draft" in p for p in RM.draft_problems(doc, dict(draft, prerelease=True)))
    assert any("the manifest of" in p for p in RM.draft_problems(doc, dict(draft, tag_name="r0prime-v0.1.14")))
    assert RM.draft_problems(doc, None) == ["there is no release of this tag (release-json printed nothing)"]
    m, j = tmp_path / "m.json", tmp_path / "draft.json"
    m.write_text(json.dumps(doc))
    j.write_text(json.dumps(draft))
    assert RM.main(["draft-check", "--manifest", str(m), "--release-json", str(j)]) == 0
    j.write_text(json.dumps(dict(draft, assets=draft["assets"][1:])))
    assert RM.main(["draft-check", "--manifest", str(m), "--release-json", str(j)]) == 1


def test_the_notes_say_what_the_page_is():
    doc = manifest(windows=True)
    pre, rel = RM.notes(doc, ["linux-deb"], [], "github-prerelease"), RM.notes(doc, ["linux-deb"], [], "github-release")
    assert "Release candidate, for public pre-release testing" in pre and RM.notes(doc, ["linux-deb"], []) == pre
    assert "Release, for production use" in rel and "Release candidate" not in rel and "pre-release" not in rel
    with pytest.raises(RM.Refused):
        RM.notes(doc, ["linux-deb"], [], "ghcr")
    t = (ROOT / ".github" / "workflows" / "release-publish.yml").read_text()
    assert '--published-assets "$RUNNER_TEMP/before.json" --channel "$CHANNEL" > release-notes.md' in t


def _publish_step(name_start):
    steps = yaml.safe_load((ROOT / ".github" / "workflows" / "release-publish.yml").read_text())["jobs"]["publish"]["steps"]
    return next(s for s in steps if s.get("name", "").startswith(name_start))


@pytest.mark.parametrize("channel,existing,want", [
    ("github-prerelease", False, ["release create r0prime-v0.1.13 --repo o/r --target release/0.6.0 --title Agentic Apps R0-prime (r0prime-v0.1.13) --prerelease "
                                  "--notes-file release-notes.md publish/a.deb"]),
    ("github-release", False, ["release create r0prime-v0.1.13 --repo o/r --target 0123abc --title Agentic Apps R0-prime (r0prime-v0.1.13) --draft "
                               "--notes-file release-notes.md publish/a.deb"]),
    ("github-prerelease", True, ["release upload r0prime-v0.1.13 --repo o/r publish/a.deb", "release edit r0prime-v0.1.13 --repo o/r --notes-file release-notes.md"]),
    ("github-release", True, ["release upload r0prime-v0.1.13 --repo o/r publish/a.deb", "release edit r0prime-v0.1.13 --repo o/r --notes-file release-notes.md"]),
])
def test_the_publish_step_creates_a_prerelease_or_a_draft_and_never_publishes_a_draft(tmp_path, channel, existing, want):
    """The publish step's own shell, with a stand-in for gh: github-release creates a DRAFT (never --prerelease, never public) at the run's commit; a later group
    only uploads and sets the scanned notes (Gate 5 (before) has refused any page that is not a draft); nothing in it publishes, un-drafts or replaces."""
    step = _publish_step("Create the GitHub Release")
    run = step["run"]
    assert "--draft=false" not in run and "--clobber" not in run and "--latest" not in run
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "gh").write_text('#!/bin/sh\nfor a in "$@"; do printf "%s " "$a"; done >> "$LOG"; echo >> "$LOG"\n')
    (bin_ / "gh").chmod(0o755)
    (tmp_path / "publish").mkdir()
    (tmp_path / "publish" / "a.deb").write_bytes(b"x")
    before = tmp_path / "before.json"
    before.write_text('{"draft": true}' if existing else "")
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "LOG": str(tmp_path / "log"), "RUNNER_TEMP": str(tmp_path), "TAG": "r0prime-v0.1.13", "CHANNEL": channel,
           "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "0123abc"}
    r = subprocess.run(["bash", "-e", "-c", run], env=env, cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert [line.strip() for line in (tmp_path / "log").read_text().splitlines()] == want


def test_the_release_page_is_read_from_the_list_before_and_after_the_upload_never_by_tag():
    runs = "\n".join(str(s.get("run", "")) for s in yaml.safe_load((ROOT / ".github" / "workflows" / "release-publish.yml").read_text())["jobs"]["publish"]["steps"])
    assert "releases/tags/" not in runs and "gh release view" not in runs            # neither reads a draft the way it reads a release
    before = _publish_step("Gate 5 (before)")["run"]
    assert 'gh api --paginate --slurp "repos/$GITHUB_REPOSITORY/releases?per_page=100" > "$RUNNER_TEMP/releases-before.json"' in before
    assert 'release-json --releases "$RUNNER_TEMP/releases-before.json" --tag "$TAG" > "$RUNNER_TEMP/before.json"' in before
    assert 'existing --before "$RUNNER_TEMP/before.json" --publish publish --channel "$CHANNEL"' in before
    after = _publish_step("Gate 5 - what was uploaded")["run"]
    assert 'release-json --releases "$RUNNER_TEMP/releases-after.json" --tag "$TAG" > published.json' in after and '--channel "$CHANNEL"' in after
    assert before.index("release-json") < before.index("existing")
