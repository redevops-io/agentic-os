"""The Windows prebuild and signing workflows (x64 and arm64): what each stage can reach, that nothing signing-related is compiled, that every stage checks what it is given, and that
the pins that name the candidate are placeholders before the freeze and one set of values after it. Each control is a structural test of the workflow text, so removing a control is a visible change of a test."""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WF = REPO / ".github" / "workflows"
SIGN_DIR = REPO / "packaging" / "signing"
ARCHS = {"x64": ("windows-prebuild-r0prime.yml", "windows-signing-r0prime.yml", "presign-record.json", "windows_inner"),
         "arm64": ("windows-prebuild-r0prime-arm64.yml", "windows-signing-r0prime-arm64.yml", "presign-record-arm64.json", "windows_arm64_inner")}
CREDENTIAL_JOBS = {"sign-inner", "sign-container"}
PIN_WORKFLOWS = ("windows-prebuild-r0prime.yml", "windows-prebuild-r0prime-arm64.yml", "windows-signing-r0prime.yml", "windows-signing-r0prime-arm64.yml", "release-publish.yml")


def load(name):
    return yaml.safe_load((WF / name).read_text(encoding="utf-8"))


def text(name):
    return (WF / name).read_text(encoding="utf-8")


def job_text(name, job):
    t = text(name)
    start = t.index(f"\n  {job}:\n")
    nxt = re.search(r"\n  [a-z][a-z0-9-]*:\n", t[start + 1:])
    return t[start:start + 1 + nxt.start()] if nxt else t[start:]


def triggers(doc):
    return doc.get(True, doc.get("on"))


@pytest.mark.parametrize("arch", ARCHS)
def test_the_prebuild_is_dispatch_only_and_holds_no_credential_of_any_kind(arch):
    name = ARCHS[arch][0]
    doc, t = load(name), text(name)
    assert set(triggers(doc)) == {"workflow_dispatch"}                                           # no push, pull_request or schedule: a person types the phrase
    assert doc["permissions"] == {"contents": "read"}
    for job, body in doc["jobs"].items():
        assert body.get("permissions", {}) == {"contents": "read"}, job
        assert "environment" not in body, job
    for forbidden in ("secrets.", "id-token", "azure/login", "environment:", "vars.AZURE", "az ", "jsign", "windows-signing"):
        assert forbidden not in re.sub(r"(?m)^\s*#.*$", "", t), (name, forbidden)
    assert [j for j in doc["jobs"]] == ["guard", "build"]


@pytest.mark.parametrize("arch", ARCHS)
def test_the_prebuild_writes_the_manifest_and_uploads_installers_payloads_state_and_manifest(arch):
    t = text(ARCHS[arch][0])
    assert "windows_prebuild_manifest.py build" in t and "windows_prebuild_manifest.py verify" in t
    for artifact in ("unsigned-installers", "signable-payloads", "round1-state", "prebuild-manifest"):
        assert f"name: {artifact}" in t
    assert "check_freeze.py --require-frozen" in t


@pytest.mark.parametrize("arch", ARCHS)
def test_only_the_two_signing_jobs_have_azure_a_token_or_the_signing_environment(arch):
    name = ARCHS[arch][1]
    doc, t = load(name), text(name)
    for job, body in doc["jobs"].items():
        jt = job_text(name, job)
        has = ("azure/login" in jt, "id-token: write" in jt, body.get("environment") == "windows-signing", "vars.AZURE" in jt, "secrets." in jt)
        if job in CREDENTIAL_JOBS:
            assert has[:4] == (True, True, True, True) and not has[4], job
        else:
            assert not any(has), (job, has)
            assert body["permissions"] == {"contents": "read", "actions": "read"}, job
    assert "secrets." not in re.sub(r"(?m)^\s*#.*$", "", t)


@pytest.mark.parametrize("arch", ARCHS)
def test_the_signing_workflow_compiles_nothing(arch):
    t = re.sub(r"(?m)^\s*#.*$", "", text(ARCHS[arch][1]))
    for forbidden in ("cargo build", "cargo tauri build", "cargo tauri dev", "pyinstaller", "build-sidecar", "stage-sidecar", "build-wheelhouse", "build-notices", "uv sync", "uv pip", "pip install -r",
                      "npm run build", "npm ci", "--no-bundle"):
        assert forbidden not in t.lower(), forbidden
    assert t.count("cargo tauri bundle") == 2                                                    # MSI and NSIS repackaging with the signed payloads: bundling only
    assert "name: collect" not in t and "\n  collect:" not in t and "\n  build:" not in t


@pytest.mark.parametrize("arch", ARCHS)
def test_every_stage_checks_what_it_is_given_before_it_uses_it(arch):
    name, _, rec, key = ARCHS[arch][1], None, ARCHS[arch][2], ARCHS[arch][3]
    doc = load(name)
    assert list(doc["jobs"])[:6] == ["guard", "verify-inputs", "sign-inner", "repackage", "verify-containers", "sign-container"]
    assert [doc["jobs"][j].get("needs") for j in ("verify-inputs", "sign-inner", "repackage", "verify-containers", "sign-container", "verify-signed")] == \
        ["guard", "verify-inputs", "sign-inner", "repackage", ["verify-inputs", "verify-containers"], "sign-container"]   # D5: the signing mode from verify-inputs
    guard = job_text(name, "guard")
    assert "check_freeze.py --require-frozen" in guard and "windows_prebuild_manifest.py verify" in guard and "presign_record.py verify" in guard and f"presign/{rec}" in guard
    # the run named by the person is the run that wrote the manifest: its head sha is the workflow sha the manifest records
    assert "--json headSha" in guard and "prebuild-head.txt" in guard and "m['workflow']['sha'] == h" in guard
    assert 'tr -d' not in guard and guard.index("prebuild-head.txt") < guard.index("m['workflow']['sha']")
    assert "completed success" in guard and "workflow_dispatch" in guard                          # the named prebuild run is a successful dispatch of the prebuild workflow
    vi = job_text(name, "verify-inputs")
    assert "--payloads payloads-dl/round1/requests-inner" in vi and "--requests" in vi and "--state state-dl" in vi and "--record" in vi and f"--inner-key {key}" in vi
    inner = job_text(name, "sign-inner")
    assert inner.index("windows_prebuild_manifest.py verify") < inner.index("azure/login") and inner.index("presign_record.py verify") < inner.index("azure/login")
    assert "verified-payloads" in inner and "round1-state" not in inner                          # it signs the payloads verify-inputs checked, and never touches the build tree
    repack = job_text(name, "repackage")
    assert repack.index("windows_prebuild_manifest.py verify") < repack.index("cargo tauri bundle")
    assert "windows_prebuild_manifest.py signed" in repack and "windows_prebuild_manifest.py state-compare" in repack
    assert repack.index("state-compare") > repack.index("cargo tauri bundle")                   # after the bundling: nothing but the signed payloads changed
    cont = job_text(name, "sign-container")
    assert cont.index("presign_record.py verify") < cont.index("azure/login")
    vs = job_text(name, "verify-signed")
    assert "windows_post_sign.py" in vs and "verify_signature_v2.py" in vs and "post-sign-qualification" in vs


def frozen_values():
    """The values freeze.json names, or None while the repository holds placeholders (before the freeze)."""
    fz = json.loads((SIGN_DIR / "freeze.json").read_text(encoding="utf-8"))
    win = (fz.get("groups") or {}).get("windows") or {}            # the Windows workflows carry the windows group's pins
    flat = {"build_commit": win.get("commit"), "tree": win.get("tree"), "tree_prefix": win.get("tree_prefix"), "product_slug": fz.get("product_slug"), "product_version": fz.get("product_version")}
    return None if any(v in (None, "__SET_AT_FREEZE__") for v in flat.values()) else flat


def no_commit_ids(t, allowed=()):
    """40-hex ids in a workflow text, action pins by sha excepted, minus the allowed ones."""
    return sorted(set(re.findall(r"\b[0-9a-f]{40}\b", re.sub(r"@[0-9a-f]{40}", "", t))) - set(allowed))


@pytest.mark.parametrize("arch", ARCHS)
def test_the_pins_that_name_the_candidate_are_placeholders_before_the_freeze_and_one_set_of_values_after_it_and_no_phrase_is_written(arch):
    fz = frozen_values()
    want = {"BUILD_COMMIT": fz["build_commit"], "TREE_PREFIX": fz["tree_prefix"], "PRODUCT_SLUG": fz["product_slug"], "PRODUCT_VERSION": fz["product_version"]} if fz else {k: "__SET_AT_FREEZE__" for k in ("BUILD_COMMIT", "TREE_PREFIX", "PRODUCT_SLUG", "PRODUCT_VERSION")}
    for name in ARCHS[arch][:2]:
        t = text(name)
        pins = {k: v.strip('"') for k, v in re.findall(r"(?m)^  (BUILD_COMMIT|TREE_PREFIX|PRODUCT_SLUG|PRODUCT_VERSION): *(\S.*?) *$", t)}
        assert pins == want, name
        assert not no_commit_ids(t, [fz["build_commit"]] if fz else []), name                      # no commit id but the frozen one, real or old (action pins by sha excepted)
        assert not re.search(r"Type EXACTLY: (sign|prebuild)( arm64)? [0-9a-f]{7,}", t), name     # the confirmation phrases are derived at run time
        assert "026e03b4" not in t and "dc2b1544" not in t and "0.1.9" not in t.replace("windows-signing", ""), name
    rp = text("release-publish.yml")
    # the publication names no commit: one BUILD_COMMIT for every group would couple the groups again; it reads each published group's pin from freeze.json
    assert not re.search(r"(?m)^ +(BUILD_COMMIT|TREE_PREFIX):", rp) and not no_commit_ids(rp) and "check_freeze.py --print-group" in rp
    if fz:   # after the freeze the version the pins name is the version of this tree
        ident = json.loads((REPO / "packaging" / "identity.json").read_text(encoding="utf-8"))["r0prime"]
        assert fz["product_version"] == ident["version"] and fz["product_slug"] == f"{ident['product_name']}_{ident['version']}" and fz["tree"].startswith(fz["tree_prefix"])


def test_the_arm64_store_track_is_separate_from_the_seven_variants():
    manifest = json.loads((REPO / "packaging" / "acceptance" / "required_gates.json").read_text(encoding="utf-8"))
    assert not [v for v in manifest["variants"] if "arm64" in v and "windows" in v]
    a = text("windows-signing-r0prime-arm64.yml")
    assert "presign-record-arm64.json" in a and "presign-record.json" not in a.replace("presign-record-arm64.json", "") and "--kind arm64" in a
    assert "install-smoke" in a and "arm64-store-track" in a and "windows-arm64-store-track" not in text("windows-signing-r0prime.yml")
    # the Store-track rows that need the signed files are made by this run, and a row not passed fails it (the assembler exits 1 under bash -e); the
    # pre-sign record the guard reads carries only the rows checkable on the unsigned prebuild (presign_record.ARM64_PRESIGN)
    assert "continue-on-error" not in a
    step = a[a.index("- name: Assemble the Store-track results"):]
    step = step[:step.index("- uses:")]
    assert "shell: bash" in step and "windows_arm64_store_track.py --post-sign" in step and "|| true" not in step
    for g in manifest["manual_gates"]:
        assert "arm64" not in g["id"].replace("appimage-window-close-person-arm64", "").replace("linux", "") or g["id"].startswith("appimage")
    x = text("windows-signing-r0prime.yml")
    assert "arm64" not in re.sub(r"(?m)^\s*#.*$", "", x).lower().replace("windows_arm64", "")


def test_the_candidate_acceptance_can_take_the_windows_installers_from_a_prebuild_or_a_signing_run_and_every_release_download_is_verified():
    t = text("desktop-candidate-acceptance.yml")
    assert "windows_source_run_id" in t and "windows_source_artifact" in t and 'SRC_RUN="$WIN_SRC_RUN"; SRC_ART="$WIN_SRC_ARTIFACT"' in t
    assert "gh release download" not in t and t.count("gh_release_download.sh") == 2
    # both the candidate job and the upgrade job take the Windows installers from that run (found on a Windows runner: the upgrade job did not)
    assert t.count('SRC_RUN="$WIN_SRC_RUN"; SRC_ART="$WIN_SRC_ARTIFACT"') == 2 and t.count("WIN_SRC_RUN: ${{ inputs.windows_source_run_id }}") == 2


def test_release_publish_requires_the_freeze_and_the_signing_link():
    t = text("release-publish.yml")
    assert t.index("check_freeze.py --require-frozen") < t.index("Gate 1")
    assert "windows-link-check" in t and "post-sign-qualification" in t and t.index("windows-link-check") < t.index("gh release create")


# ── the freeze check ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def load_freeze():
    spec = importlib.util.spec_from_file_location("check_freeze", SIGN_DIR / "check_freeze.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_freeze"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def frozen_repo(tmp_path):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / "packaging" / "signing").mkdir(parents=True)
    (tmp_path / "packaging" / "acceptance").mkdir(parents=True)
    shutil.copy(REPO / "packaging" / "acceptance" / "required_gates.json", tmp_path / "packaging" / "acceptance" / "required_gates.json")
    for name in PIN_WORKFLOWS:   # the pins are put back to placeholders: these tests are about the mechanism, not about the values the repository holds after its freeze
        t = re.sub(r"(?m)^( +(?:BUILD_COMMIT|TREE_PREFIX|PRODUCT_SLUG|PRODUCT_VERSION)): .*$", r"\1: __SET_AT_FREEZE__", text(name))
        (tmp_path / ".github" / "workflows" / name).write_text(t, encoding="utf-8")
    shutil.copy(SIGN_DIR / "freeze.json", tmp_path / "packaging" / "signing" / "freeze.json")
    fj = tmp_path / "packaging" / "signing" / "freeze.json"
    def placeholders(v):
        return {k: placeholders(x) for k, x in v.items()} if isinstance(v, dict) else "__SET_AT_FREEZE__"
    fj.write_text(json.dumps({k: (placeholders(v) if k != "_comment" else v) for k, v in json.loads(fj.read_text(encoding="utf-8")).items()}), encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "-m", "c"], check=True)
    commit = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    tree = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD^{tree}"], capture_output=True, text=True).stdout.strip()
    return tmp_path, commit, tree


def freeze_at(repo, commit, tree, slug="Agentic Apps R0-prime_9.9.9", version="9.9.9", prefix=None, workflows_only=None):
    prefix = prefix or tree[:8]
    values = {"BUILD_COMMIT": commit, "TREE_PREFIX": prefix, "PRODUCT_SLUG": slug, "PRODUCT_VERSION": version}
    for name in PIN_WORKFLOWS:
        p = repo / ".github" / "workflows" / name
        t = p.read_text()
        for k, v in values.items():
            t = re.sub(rf"(?m)^( +{k}): *__SET_AT_FREEZE__", lambda m: f'{m.group(1)}: "{v}"' if " " in v else f"{m.group(1)}: {v}", t)
        p.write_text(t)
    groups = {g: {"commit": commit, "tree": tree} for g in ("macos-dmg", "linux-deb", "linux-appimage")}
    groups["windows"] = {"commit": commit, "tree": tree, "tree_prefix": prefix}
    (repo / "packaging" / "signing" / "freeze.json").write_text(json.dumps({"product_slug": slug, "product_version": version, "groups": groups}))


def test_a_run_is_refused_while_the_pins_are_placeholders_and_the_pull_request_checks_pass_without_a_freeze(frozen_repo):
    cf, (repo, commit, tree) = load_freeze(), frozen_repo
    assert cf.check(repo, require_frozen=False) == []                                              # the repository as it is: pins agree with each other
    problems = cf.check(repo, require_frozen=True)
    assert problems and "placeholders" in problems[0] and "not frozen" in problems[0]
    assert cf.main(["--repo", str(repo), "--require-frozen"]) == 1 and cf.main(["--repo", str(repo)]) == 0


def test_a_run_is_accepted_only_when_the_frozen_pins_agree_everywhere(frozen_repo, capsys):
    cf, (repo, commit, tree) = load_freeze(), frozen_repo
    freeze_at(repo, commit, tree)
    # the commit's own tree is the one in freeze.json only if the freeze commit is the one that holds it: here the pins are made after the commit, so the tree check is skipped
    # by using a build commit that exists and whose tree is the recorded one
    assert cf.check(repo, True) == []
    p = repo / ".github" / "workflows" / "windows-signing-r0prime.yml"
    p.write_text(p.read_text().replace(f"BUILD_COMMIT: {commit}", f"BUILD_COMMIT: {'1' * 40}", 1))                                    # one workflow names another commit
    assert any("windows-signing-r0prime.yml: BUILD_COMMIT" in x for x in cf.check(repo, True))
    p.write_text(p.read_text().replace("1" * 40, commit, 1))
    q = repo / ".github" / "workflows" / "windows-prebuild-r0prime-arm64.yml"
    q.write_text(q.read_text().replace('PRODUCT_VERSION: "9.9.9"', 'PRODUCT_VERSION: "9.9.8"', 1) if 'PRODUCT_VERSION: "9.9.9"' in q.read_text() else q.read_text().replace("PRODUCT_VERSION: 9.9.9", "PRODUCT_VERSION: 9.9.8", 1))
    assert any("PRODUCT_VERSION" in x for x in cf.check(repo, True))


def test_a_tree_that_is_not_the_frozen_one_and_a_commit_that_is_not_in_the_repository_are_refused(frozen_repo):
    cf, (repo, commit, tree) = load_freeze(), frozen_repo
    freeze_at(repo, commit, "0" * 40, prefix="00000000")
    assert any("tree of" in x for x in cf.check(repo, True))
    freeze_at(repo, "2" * 40, tree)
    assert any("not in this repository" in x for x in cf.check(repo, True))
    freeze_at(repo, commit, tree, prefix="ffffffff")
    assert any("tree_prefix" in x for x in cf.check(repo, True))


def test_a_frozen_candidates_commit_and_tree_have_a_provenance_entry_that_git_confirms():
    """The literal gate lives in tests/test_signing_procedure_r0prime.py, which runs on macOS only, so a freeze that forgot these two entries
    passed CI. This holds on every system: when freeze.json names a candidate, both literals are listed and the repository's own objects agree."""
    freeze = frozen_values()
    if freeze is None:
        pytest.skip("not frozen: freeze.json holds placeholders")
    spec = importlib.util.spec_from_file_location("_literals", SIGN_DIR / "tools" / "check_literals_against_sources.py")
    chk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chk)
    entries = {e["value"]: e for e in json.loads((SIGN_DIR / "LITERALS-PROVENANCE.json").read_text(encoding="utf-8"))["entries"]}
    for key in ("build_commit", "tree"):
        assert freeze[key] in entries, f"freeze.json {key} {freeze[key]} has no entry in LITERALS-PROVENANCE.json"
    for group, pin in json.loads((SIGN_DIR / "freeze.json").read_text(encoding="utf-8"))["groups"].items():   # every group's pin, not only the windows group's
        for key in ("commit", "tree"):
            assert pin[key] == "__SET_AT_FREEZE__" or pin[key] in entries, f"freeze.json {group}.{key} {pin[key]} has no entry in LITERALS-PROVENANCE.json"
    mine = [entries[freeze["build_commit"]], entries[freeze["tree"]]]
    if not Path("/usr/bin/git").exists():
        pytest.skip("the source check runs /usr/bin/git, as the signer's gate does")
    assert chk.verify(mine, SIGN_DIR, REPO) == []
    wrong = dict(mine[1], value="0" * 40, check={"type": "git_commit_tree", "commit": freeze["build_commit"], "tree": "0" * 40})
    assert any("the tree of" in p for p in chk.verify([wrong], SIGN_DIR, REPO)), "a wrong tree must be refused"
    other = dict(mine[0], check={"type": "git_commit_tree", "commit": "0" * 40, "tree": freeze["tree"]})
    assert chk.verify([other], SIGN_DIR, REPO), "a check about another commit must be refused"


def test_every_workflow_that_names_the_candidate_runs_the_freeze_check_first():
    for name in PIN_WORKFLOWS:
        assert "check_freeze.py --require-frozen" in text(name), name
    cf = load_freeze()
    assert set(cf.WORKFLOWS) == set(PIN_WORKFLOWS) and cf.check(REPO, False) == []
    for name in PIN_WORKFLOWS[:4]:                                # the Windows workflows serve the windows group only
        assert "check_freeze.py --require-frozen --group windows" in text(name), name


# ── per-group freeze: a group is frozen, and re-frozen, on its own ─────────────────────────────────────────────────────────────────
def test_a_linux_group_can_be_frozen_and_published_while_the_windows_group_is_not_frozen(frozen_repo):
    cf, (repo, commit, tree) = load_freeze(), frozen_repo
    fj = repo / "packaging" / "signing" / "freeze.json"
    doc = json.loads(fj.read_text())
    doc.update(product_slug="Agentic Apps R0-prime_9.9.9", product_version="9.9.9")
    for g in ("linux-deb", "linux-appimage"):
        doc["groups"][g] = {"commit": commit, "tree": tree}
    fj.write_text(json.dumps(doc))
    for name in PIN_WORKFLOWS[:4]:                                                      # the release's product pins; the Windows commit stays a placeholder
        w = repo / ".github" / "workflows" / name
        w.write_text(w.read_text().replace("PRODUCT_SLUG: __SET_AT_FREEZE__", 'PRODUCT_SLUG: "Agentic Apps R0-prime_9.9.9"').replace("PRODUCT_VERSION: __SET_AT_FREEZE__", 'PRODUCT_VERSION: "9.9.9"'))
    assert cf.check(repo, True, require_groups=["linux-deb", "linux-appimage"]) == []
    assert cf.main(["--repo", str(repo), "--print-group", "linux-deb"]) == 0
    problems = cf.check(repo, True, require_groups=["windows"])                       # the Windows workflows still refuse to run
    assert problems and "windows.commit" in problems[0]
    assert cf.check(repo, True)                                                         # without --group, every group must be frozen
    assert cf.main(["--repo", str(repo), "--print-group", "windows"]) == 1


def test_a_half_finished_windows_re_freeze_does_not_hold_back_a_linux_publication(frozen_repo):
    """The owner's direction: a Windows defect does not prevent distribution of a qualified Linux package. A Linux-only run reads only the Linux pins."""
    cf, (repo, commit, tree) = load_freeze(), frozen_repo
    freeze_at(repo, commit, tree)
    fj = repo / "packaging" / "signing" / "freeze.json"
    doc = json.loads(fj.read_text())
    doc["groups"]["windows"] = {"commit": "3" * 40, "tree": "4" * 40, "tree_prefix": "444444"}   # freeze.json moved, the Windows workflows not yet (and the commit is not here)
    fj.write_text(json.dumps(doc))
    assert cf.check(repo, True, require_groups=["linux-deb", "linux-appimage"]) == []
    win = cf.check(repo, True, require_groups=["windows"])
    assert any("BUILD_COMMIT" in p for p in win) and any("not in this repository" in p for p in win)
    assert cf.check(repo, False)                                                          # the pull-request check (every group) still sees the disagreement


def test_re_freezing_one_group_leaves_the_others_pins_and_the_windows_workflows_follow_the_windows_group_only(frozen_repo):
    cf, (repo, commit, tree) = load_freeze(), frozen_repo
    freeze_at(repo, commit, tree)
    assert cf.check(repo, True) == []
    fj = repo / "packaging" / "signing" / "freeze.json"
    doc = json.loads(fj.read_text())
    doc["groups"]["linux-deb"] = {"commit": "3" * 40, "tree": "4" * 40}                  # another group moves: the Windows pins are untouched and still agree
    fj.write_text(json.dumps(doc))
    assert not [p for p in cf.check(repo, False) if "windows" in p.split(":")[0] or ".yml" in p]
    assert any(p.startswith("linux-deb:") and "not in this repository" in p for p in cf.check(repo, True, require_groups=["linux-deb"]))
    assert cf.check(repo, True, require_groups=["windows"]) == []
    doc["groups"]["windows"]["commit"] = "3" * 40                                        # the windows group moves without its workflows: refused
    fj.write_text(json.dumps(doc))
    assert any("BUILD_COMMIT" in p for p in cf.check(repo, False))


def test_a_pin_in_release_publish_is_refused_and_the_earlier_one_commit_freeze_is_read_as_every_group(frozen_repo):
    cf, (repo, commit, tree) = load_freeze(), frozen_repo
    freeze_at(repo, commit, tree)
    rp = repo / ".github" / "workflows" / "release-publish.yml"
    rp.write_text(rp.read_text().replace("      TAG: ${{ inputs.release_tag }}\n", f"      TAG: ${{{{ inputs.release_tag }}}}\n      BUILD_COMMIT: {commit}\n", 1))
    assert any("release-publish.yml" in p for p in cf.check(repo, False))
    rp.write_text(text("release-publish.yml"))
    fj = repo / "packaging" / "signing" / "freeze.json"
    fj.write_text(json.dumps({"build_commit": commit, "tree": tree, "tree_prefix": tree[:8], "product_slug": "Agentic Apps R0-prime_9.9.9", "product_version": "9.9.9"}))
    assert cf.check(repo, True) == []
    assert cf.group_pins(json.loads(fj.read_text()), cf.known_groups(repo))["linux-deb"]["commit"] == commit
