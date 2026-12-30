"""The real-build UI audit harness (packaging/acceptance/ui_audit/): write_record.py writes only records the publication gate accepts, and the gate's own
checks (scripts/release/release_manifest.py of this checkout) accept what it writes; the drivers carry no personal data; the Windows on Arm audit
workflow is manual, read-only and publishes nothing. Static and local: a temporary git repository stands in for the reviewed branch; nothing is contacted."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "packaging" / "acceptance" / "ui_audit"
WRITER = UI / "write_record.py"
WORKFLOW = ROOT / ".github" / "workflows" / "ui-audit-windows-arm64.yml"
GIT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


RM = _load("release_manifest_for_ui_audit", ROOT / "scripts" / "release" / "release_manifest.py")
WR = _load("ui_audit_write_record", WRITER)
NO_PUBLISH = _load("workflow_no_publish_for_ui_audit", ROOT / "tests" / "test_workflow_no_publish.py")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """A repository whose origin/main holds the ui_audit drivers as committed here, a product commit, and an installer file outside it."""
    repo = tmp_path_factory.mktemp("ui-audit-repo")
    git(repo, "init", "-q")
    shutil.copytree(UI, repo / "packaging" / "acceptance" / "ui_audit", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    git(repo, *GIT, "add", "-A")
    git(repo, *GIT, "commit", "-q", "-m", "harness")
    harness = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "product.txt").write_text("the product\n")
    git(repo, *GIT, "add", "-A")
    git(repo, *GIT, "commit", "-q", "-m", "product")
    source = git(repo, "rev-parse", "HEAD")                         # not published: the source commit is the group's, the harness is checked
    unpublished = git(repo, *GIT, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "a local harness commit")
    installer = tmp_path_factory.mktemp("dl") / "Agentic Apps R0-prime_0.1.12_arm64_en-US.msi"
    installer.write_bytes(os.urandom(4096))
    sha = hashlib.sha256(installer.read_bytes()).hexdigest()
    report = repo / "audit-reports" / sha / "windows-arm64-msi.md"
    report.parent.mkdir(parents=True)
    report.write_text("# audit report\n\nFindings and evidence, cited by sha256.\n")
    return {"repo": repo, "harness": harness, "source": source, "unpublished": unpublished, "installer": installer, "sha": sha,
            "report": f"audit-reports/{sha}/windows-arm64-msi.md"}


def findings_file(tmp_path, findings, defects=None):
    p = tmp_path / f"findings-{len(list(tmp_path.iterdir()))}.json"
    p.write_text(json.dumps({"findings": findings, "harness_defects": defects or []}))
    return str(p)


def run(*args):
    return subprocess.run([sys.executable, "-I", str(WRITER), *map(str, args)], capture_output=True, text=True)


def audit_args(w, findings, name="windows-arm64-msi", **over):
    opts = {"--repo": w["repo"], "--installer": w["installer"], "--source-commit": w["source"], "--os-version": "Windows 11 Enterprise 10.0.26200 ARM64",
            "--auditor": "independent agent (Claude)", "--real-build": "true", "--real-ui": "true", "--real-credential-store": "true",
            "--scratch-instance": "false", "--findings": findings, "--report": w["report"], "--name": name, "--harness-commit": w["harness"]}
    opts.update(over)
    args = ["audit"]
    for k, v in opts.items():
        if v is None:
            continue
        args += [k] if v is True else [k, v]
    return args


def gate_problems(w, ref):
    """The gate's per-installer check, as `validate` runs it for one installer that names this reference (draft: no owner-signed records yet)."""
    artifact = {"file": w["installer"].name, "role": "installer", "variant": "windows-arm64 (msi)", "sha256": w["sha"], "qualification": [ref]}
    return RM.installer_problems("windows-arm64 (msi)", artifact, "windows-arm64", w["source"], {}, [str(w["repo"])], True, False,
                                 RM.Git(w["repo"]), w["repo"])


def cleanup(w):
    shutil.rmtree(w["repo"] / "audits", ignore_errors=True)
    shutil.rmtree(w["repo"] / "audit-retests", ignore_errors=True)


@pytest.fixture
def w(world):
    cleanup(world)
    yield world
    cleanup(world)


# ── round trips: what write_record.py writes, the gate accepts ───────────────────────────────────────────────────────────────────────

def test_an_audit_with_a_clean_harness_checkout_is_accepted_by_the_gate(w, tmp_path):
    f = findings_file(tmp_path, [{"id": "W-9", "severity": "Cosmetic", "title": "Unix paths in client hints"},
                                 {"id": "W-5", "severity": "minor", "status": "open", "title": "developer error in the Apps view"}],
                      [{"id": "H-1", "what": "a locator was wrong", "handling": "corrected and rerun"}])
    r = run(*audit_args(w, f))
    assert r.returncode == 0, r.stderr
    ref = json.loads(r.stdout)
    assert ref["kind"] == "real-build-audit" and ref["path"] == f"audits/{w['sha']}/windows-arm64-msi.json" and ref["harness"] == f"git:{w['harness']}"
    doc = json.loads((w["repo"] / ref["path"]).read_text())
    assert doc["findings_by_severity"] == {"blocker": 0, "major": 0, "minor": 1, "cosmetic": 1}
    assert doc["report_sha256"] == hashlib.sha256((w["repo"] / w["report"]).read_bytes()).hexdigest()
    assert doc["harness"] == {"commit": w["harness"], "dirty": False} and doc["harness_defects"][0]["id"] == "H-1"
    assert doc["artifact_sha256"] == w["sha"] and ref["sha256"] == RM.sha256_file(w["repo"] / ref["path"])
    assert gate_problems(w, ref) == []
    assert RM.binding("real-build-audit", doc, "windows-arm64", "windows-arm64 (msi)", w["sha"], w["source"], [str(w["repo"])], ref["path"])[:2] == (True, True)


def test_a_hand_run_harness_names_the_digest_release_manifest_harness_digest_prints(w, tmp_path):
    r = run(*audit_args(w, findings_file(tmp_path, []), **{"--harness-commit": None, "--harness-scripts-commit": w["harness"], "--harness-scripts-all": True}))
    assert r.returncode == 0, r.stderr
    ref = json.loads(r.stdout)
    doc = json.loads((w["repo"] / ref["path"]).read_text())
    scripts = doc["harness"]["scripts"]
    assert "packaging/acceptance/ui_audit/write_record.py" in scripts and "packaging/acceptance/ui_audit/windows/audit_session.ps1" in scripts
    printed = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "release" / "release_manifest.py"), "harness-digest", "--repo", str(w["repo"]),
                              "--commit", w["harness"], *scripts], capture_output=True, text=True, check=True).stdout.strip()
    assert doc["harness"]["scripts_sha256"] == printed and ref["harness"] == f"sha256:{printed}"
    assert gate_problems(w, ref) == []


def test_a_blocker_cleared_by_a_passed_retest_on_this_installer_is_accepted(w, tmp_path):
    where = f"audits/{w['sha']}/windows-arm64-msi.json"
    r = run("retest", "--repo", w["repo"], "--artifact-sha256", w["sha"], "--audit", where, "--finding", "W-1", "--result", "pass",
            "--os-version", "Windows 11 ARM64", "--auditor", "independent agent (Claude)", "--harness-commit", w["harness"])
    assert r.returncode == 0, r.stderr
    evidence = json.loads(r.stdout)["retest"]
    assert evidence["path"].startswith(f"audit-retests/{w['sha']}/") and "not written yet" in r.stderr
    f = findings_file(tmp_path, [{"id": "W-1", "severity": "blocker", "status": "harness-defect", "evidence": evidence}])
    r = run(*audit_args(w, f))
    assert r.returncode == 0, r.stderr
    ref = json.loads(r.stdout)
    assert gate_problems(w, ref) == []
    # a second passed re-test replaces the evidence in the written audit, which the gate re-checks before it is rewritten
    r = run("retest", "--repo", w["repo"], "--artifact-sha256", w["sha"], "--audit", where, "--finding", "W-1", "--result", "pass", "--replace",
            "--os-version", "Windows 11 ARM64", "--auditor", "independent agent (Claude)", "--notes", "rerun", "--update-audit", "--status", "fixed-in-this-artifact")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    doc = json.loads((w["repo"] / where).read_text())
    assert doc["findings"][0]["status"] == "fixed-in-this-artifact" and doc["findings"][0]["evidence"] == out["retest"]
    assert gate_problems(w, out["audit"]) == []


# ── refusals: what the gate refuses, write_record.py does not write ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("flag,value", [("--real-build", "false"), ("--real-ui", "false"), ("--real-credential-store", "false"), ("--scratch-instance", "true")])
def test_a_fake_or_scratch_audit_is_refused_and_nothing_is_written(w, tmp_path, flag, value):
    r = run(*audit_args(w, findings_file(tmp_path, []), **{flag: value}))
    assert r.returncode == 1 and "REFUSED" in r.stderr and "fakes and scratch instances do not count" in r.stderr
    assert not (w["repo"] / "audits").exists()


@pytest.mark.parametrize("report,why", [("audit-reports/missing.md", "not found"), ("audits/x/REPORT.md", "never under audits/"),
                                        ("/etc/hosts", "relative"), ("../outside.md", "relative")])
def test_a_missing_or_misplaced_report_is_refused(w, tmp_path, report, why):
    r = run(*audit_args(w, findings_file(tmp_path, []), **{"--report": report}))
    assert r.returncode == 1 and why in r.stderr
    assert not (w["repo"] / "audits").exists()


@pytest.mark.parametrize("finding", [
    {"id": "B-0", "severity": "blocker"},                                                                    # open
    {"id": "MJ-1", "severity": "Major", "status": "open"},
    {"id": "MJ-2", "severity": "major", "status": "fixed-in-this-artifact"},                                   # cleared without a re-test
    {"id": "MJ-3", "severity": "major", "status": "waived", "evidence": {"path": "x.json", "sha256": "0" * 64}},
])
def test_an_open_blocker_or_major_without_a_passed_retest_is_refused(w, tmp_path, finding):
    r = run(*audit_args(w, findings_file(tmp_path, [finding])))
    assert r.returncode == 1 and f"open {finding['severity'].lower()} finding" in r.stderr
    assert not (w["repo"] / "audits").exists()


def test_a_failed_retest_or_one_of_another_audit_does_not_clear_a_finding(w, tmp_path):
    other = f"audits/{w['sha']}/another.json"
    common = ["--repo", w["repo"], "--artifact-sha256", w["sha"], "--finding", "W-1", "--os-version", "Windows 11", "--auditor", "agent"]
    failed = json.loads(run("retest", "--audit", f"audits/{w['sha']}/windows-arm64-msi.json", "--result", "fail", *common).stdout)["retest"]
    elsewhere = json.loads(run("retest", "--audit", other, "--result", "pass", *common).stdout)["retest"]
    for evidence, why in ((failed, "not a passed re-test"), (elsewhere, "answers the audit")):
        r = run(*audit_args(w, findings_file(tmp_path, [{"id": "W-1", "severity": "major", "status": "fixed-in-this-artifact", "evidence": evidence}])))
        assert r.returncode == 1 and why in r.stderr
    assert not (w["repo"] / "audits").exists()


def test_an_unpublished_or_dirty_harness_and_a_wrong_installer_are_refused(w, tmp_path):
    f = findings_file(tmp_path, [])
    r = run(*audit_args(w, f, **{"--harness-commit": w["unpublished"]}))
    assert r.returncode == 1 and "not reachable" in r.stderr
    driver = w["repo"] / "packaging" / "acceptance" / "ui_audit" / "common" / "mcp_call.py"
    original = driver.read_text()
    try:
        driver.write_text(original + "# changed after the commit\n")
        r = run(*audit_args(w, f))
        assert r.returncode == 1 and "dirty harness" in r.stderr
    finally:
        driver.write_text(original)
    r = run(*audit_args(w, f, **{"--artifact-sha256": "0" * 64}))
    assert r.returncode == 1 and "not the --artifact-sha256" in r.stderr
    r = run(*audit_args(w, f, **{"--harness-commit": None, "--harness-scripts-commit": w["harness"], "--harness-script": "packaging/acceptance/gate_retention.py"}))
    assert r.returncode == 1
    assert not (w["repo"] / "audits").exists()


def test_the_manifest_check_binds_the_installer_to_its_group_commit(w, tmp_path):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"groups": {"windows-arm64": {"source": {"commit": w["source"]}, "artifacts": [
        {"file": w["installer"].name, "role": "installer", "variant": "windows-arm64 (msi)", "sha256": w["sha"]}]}}}))
    f = findings_file(tmp_path, [])
    r = run(*audit_args(w, f, **{"--manifest": manifest, "--source-commit": w["harness"]}))
    assert r.returncode == 1 and "not from --source-commit" in r.stderr
    r = run(*audit_args(w, f, **{"--manifest": manifest}))
    assert r.returncode == 0, r.stderr
    assert json.loads((w["repo"] / "audits" / w["sha"] / "windows-arm64-msi.json").read_text())["variant"] == "windows-arm64 / windows-arm64 (msi)"


def test_the_written_audit_is_never_replaced_silently(w, tmp_path):
    f = findings_file(tmp_path, [])
    assert run(*audit_args(w, f)).returncode == 0
    r = run(*audit_args(w, f))
    assert r.returncode == 1 and "exists" in r.stderr
    assert run(*audit_args(w, f, **{"--replace": True})).returncode == 0


# ── the mirror used without the gate module behaves as the gate does ─────────────────────────────────────────────────────────────────

def test_the_mirror_of_the_gate_checks_agrees_with_the_gate(w, tmp_path):
    mirror = WR._mirror()
    assert WR.load_gate().__file__ == str(ROOT / "scripts" / "release" / "release_manifest.py")
    for name in ("AUDIT_SCHEMA", "RETEST_SCHEMA", "AUDITS_DIR", "SEVERITIES", "BLOCKING_SEVERITIES", "CLEARED", "PUBLISHED_REFS", "HARNESS_SCRIPT_DIRS",
                 "HARNESS_SCRIPT_HELPERS"):
        assert getattr(mirror, name) == getattr(RM, name), name
    assert mirror.HARNESS_SCRIPT_FILES.pattern == RM.HARNESS_SCRIPT_FILES.pattern
    assert run(*audit_args(w, findings_file(tmp_path, [{"id": "C-1", "severity": "cosmetic"}]))).returncode == 0
    roots, where = [str(w["repo"])], f"audits/{w['sha']}/windows-arm64-msi.json"
    good = json.loads((w["repo"] / where).read_text())
    variants = [good, {**good, "real_ui": False}, {**good, "scratch_instance": True}, {**good, "auditor": " "}, {**good, "artifact_sha256": "1" * 64},
                {**good, "report_sha256": "2" * 64}, {**good, "report_path": "/etc/hosts"}, {**good, "findings_by_severity": {"blocker": 0}},
                {**good, "findings_by_severity": {**good["findings_by_severity"], "cosmetic": True}},
                {**good, "findings": good["findings"] * 2, "findings_by_severity": {**good["findings_by_severity"], "cosmetic": 2}},
                {**good, "findings": [{"id": "M", "severity": "major", "status": "harness-defect", "evidence": {"path": where, "sha256": "3" * 64}}]},
                {**good, "findings": [{"severity": "minor"}, {"id": "x", "severity": "severe"}]}, {**good, "schema": "x"}, [],
                {**good, "harness": {"commit": w["harness"], "dirty": True}}, {**good, "harness": {"scripts_sha256": "4" * 64, "scripts": ["/etc/x"]}}]
    git = RM.Git(w["repo"])
    for doc in variants:
        assert mirror.audit_problems(doc, w["sha"], roots, where) == RM.audit_problems(doc, w["sha"], roots, where), doc
        assert mirror.harness_of("real-build-audit", doc) == RM.harness_of("real-build-audit", doc), doc
        revision, _ = RM.harness_of("real-build-audit", doc)
        if revision and revision.startswith("git:"):
            assert mirror.harness_problems("real-build-audit", doc, revision, mirror.Git(w["repo"]), w["repo"]) == \
                RM.harness_problems("real-build-audit", doc, revision, git, w["repo"])
    for path in ("packaging/acceptance/ui_audit/x.py", "packaging/acceptance/gate_retention.py", "packaging/acceptance/ui_audit/../required_gates.json",
                 "packaging/acceptance/context_ui.mjs", "packaging/acceptance/waits.mjs", "/abs"):
        assert mirror.harness_script_allowed(path) == RM.harness_script_allowed(path), path
    blobs = {s: git.blob_sha256(w["harness"], s) for s in ("packaging/acceptance/ui_audit/README.md", "packaging/acceptance/ui_audit/write_record.py")}
    assert mirror.scripts_digest(blobs) == RM.scripts_digest(blobs)
    assert mirror.Git(w["repo"]).blob_sha256(w["harness"], "packaging/acceptance/ui_audit/README.md") == blobs["packaging/acceptance/ui_audit/README.md"]
    assert mirror.every_audit_problems("i", w["sha"], roots) == RM.every_audit_problems("i", w["sha"], roots) == []
    (w["repo"] / "audits" / w["sha"] / "REPORT.md").write_text("a report in the wrong place\n")
    assert mirror.every_audit_problems("i", w["sha"], roots) == RM.every_audit_problems("i", w["sha"], roots) != []


# ── the drivers and the workflow carry no personal data ─────────────────────────────────────────────────────────────────────────────

PERSONAL = {
    "a macOS or Linux home path": re.compile(r"/(?:Users|home)/(?!Shared\b)[A-Za-z0-9][A-Za-z0-9._-]*"),
    "a Windows profile path": re.compile(r"[A-Za-z]:\\+Users\\+(?!Public\b|Default\b)[A-Za-z0-9][A-Za-z0-9._-]*", re.I),
    "an e-mail address": re.compile(r"[A-Za-z0-9._%+-]+@(?!example\.invalid\b)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"),
    "an IPv4 address other than loopback": re.compile(r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}\b"),
    "a token": re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}|xox[abpr]-\w+|eyJ[A-Za-z0-9_-]{10,}\.eyJ|-----BEGIN [A-Z ]*PRIVATE KEY"),
    "a machine-local path or host": re.compile(r"/private/tmp/claude|\bssh\s+-F\s|\blimactl\b|\bqm\s+(?:guest|monitor|sendkey)\b|\.(?:lan|internal)\b", re.I),
}


def harness_files():
    return sorted([p for p in UI.rglob("*") if p.is_file() and "__pycache__" not in p.parts] + [WORKFLOW])


def test_the_drivers_and_the_workflow_contain_no_personal_data():
    names = set()
    for key in ("user.name", "user.email"):
        r = subprocess.run(["git", "-C", str(ROOT), "config", key], capture_output=True, text=True)
        if r.returncode == 0 and len(r.stdout.strip()) >= 4:
            names.add(r.stdout.strip().lower())
    home = Path.home().name.lower()
    if len(home) >= 4 and home not in {"runner", "root", "user", "admin", "runneradmin", "ubuntu", "vscode", "home"}:
        names.add(home)
    assert len(harness_files()) >= 25
    found = []
    for p in harness_files():
        text = p.read_text(encoding="utf-8")
        for what, rx in PERSONAL.items():
            found += [f"{p.relative_to(ROOT)}: {what}: {m.group(0)!r}" for m in rx.finditer(text)]
        found += [f"{p.relative_to(ROOT)}: the name of this machine's user or committer" for n in names if re.search(rf"\b{re.escape(n)}\b", text.lower())]
    assert found == []


def test_the_personal_data_patterns_catch_what_earlier_hand_run_drivers_carried():
    samples = {"a macOS or Linux home path": "/Users/someone/qualification/x", "a Windows profile path": r"C:\Users\someone\AppData\Local",
               "an e-mail address": "person@company.com", "an IPv4 address other than loopback": "RELAY = 'http://192.0.2.10:1025/'",
               "a machine-local path or host": "ssh -F ~/.vm/ssh.config guest", "a token": "ghp_" + "a" * 36}
    for what, text in samples.items():
        assert PERSONAL[what].search(text), what
    for fine in ("http://127.0.0.1:18443", "t@example.invalid", "version 10.0.26200", "/Users/Shared", r"C:\Users\Public\Desktop"):
        assert not any(rx.search(fine) for rx in PERSONAL.values()), fine


def test_every_driver_is_a_file_the_gate_may_name_as_a_hand_run_harness():
    for p in harness_files():
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith("packaging/acceptance/ui_audit/"):
            assert RM.harness_script_allowed(rel), rel
            assert not p.is_symlink(), rel


def test_write_record_and_the_common_drivers_use_only_the_standard_library():
    stdlib = set(sys.stdlib_module_names)
    for p in [WRITER, *sorted((UI / "common").glob("*.py")), UI / "windows" / "cdp.py", UI / "macos" / "ax_text.py"]:
        mods = {m.split(".")[0] for m in re.findall(r"^\s*(?:import|from)\s+([A-Za-z_][\w.]*)", p.read_text(), re.M)}
        assert mods - {"__future__"} <= stdlib, (p.name, sorted(mods - stdlib))
    r = subprocess.run([sys.executable, "-I", str(WRITER), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "audit" in r.stdout and "retest" in r.stdout


# ── the Windows on Arm audit workflow ─────────────────────────────────────────────────────────────────────────────────────────────

def test_the_arm64_audit_workflow_is_manual_read_only_and_publishes_nothing():
    text = WORKFLOW.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    triggers = doc.get(True, doc.get("on"))
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"signing_run_id", "installer", "install_mode", "source", "uninstall_app_data"} and inputs["installer"]["options"] == ["msi", "nsis"]
    # the signed bytes are the default; prebuild (unsigned, pre-sign only) is checked against its own run's prebuild-manifest
    assert inputs["source"]["default"] == "signing" and inputs["source"]["options"] == ["signing", "prebuild"]
    assert inputs["uninstall_app_data"]["default"] == "default" and inputs["uninstall_app_data"]["options"] == ["default", "tick", "untick"]
    assert doc["permissions"] == {"contents": "read", "actions": "read"}
    assert [j["runs-on"] for j in doc["jobs"].values()] == ["windows-11-arm"]
    assert NO_PUBLISH.violations(text) == []
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "secrets." not in code and not re.search(r"gh\s+api\b|gh\s+release\b", code)
    steps = doc["jobs"]["audit"]["steps"]
    runs = "\n".join(str(s.get("run", "")) for s in steps)
    assert all(re.search(r"@[0-9a-f]{40}\b", s["uses"]) for s in steps if "uses" in s)
    assert "windows-signing-r0prime-arm64.yml" in runs and "-n signed-containers-final" in runs
    assert "windows-prebuild-r0prime-arm64.yml" in runs and "-n unsigned-installers" in runs and "-n prebuild-manifest" in runs
    assert "never recordable" in text
    assert "packaging/release/manifests/r0prime-v0.1.13.json" in text and 'h.hexdigest() == art["sha256"]' in runs
    assert "audit_session.ps1" in runs and any(str(s.get("uses", "")).startswith("actions/upload-artifact@") for s in steps)
    assert "WebView2Fixed" not in text and "WV2_FIXED" not in text                     # the evergreen runtime of the image, not CI's fixed 131
    assert (ROOT / "packaging/release/manifests/r0prime-v0.1.13.json").is_file()
