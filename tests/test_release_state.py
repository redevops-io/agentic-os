"""The release state a desktop build says it is (owner decision D1): one build input, three values, and a publication check that pairs it
with the channel (packaging/release_state.py, generate_about.py, agentic_os/about_record.py, the launcher page and the web About page).

Offline. The generator runs against a synthetic repository root (tests/about_fixture.py); installers are made up here (a .deb is an ar
archive with a data.tar.gz), so no 7-Zip, msiextract or unsquashfs is needed.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from .about_fixture import (ALL_SLOT_DECISIONS, ROOT, about_record, decide, gate, gen_about, load, make_notices, make_root, run_generate,
                            signer, trust)  # noqa: F401  (signer is a fixture)

RS = load(ROOT / "packaging" / "release_state.py", "_t_release_state")
FIXTURE = ROOT / "tests" / "fixtures" / "launcher_about" / "Licenses" / "about.json"
WF = ROOT / ".github" / "workflows"
CI = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "redevops-io/agentic-os", "GITHUB_EVENT_NAME": "workflow_dispatch",
      "GITHUB_REF": "refs/heads/release/0.6.0"}
CONTEXT_VARS = ("REDEVOPS_RELEASE_STATE", "REDEVOPS_DISTRIBUTION_BUILD", *CI)


@pytest.fixture(autouse=True)
def _no_ambient_context(monkeypatch):
    """A CI runner sets GITHUB_*; every test here says exactly which context it means."""
    for v in CONTEXT_VARS:
        monkeypatch.delenv(v, raising=False)


def _ci(monkeypatch, **change):
    for k, v in {**CI, **change}.items():
        monkeypatch.setenv(k, v)


# ------------------------------------------------------------------------------------------------------ the build input
def test_exactly_three_states_and_private_candidate_is_the_default():
    assert RS.STATES == about_record.RELEASE_STATES == ("private-candidate", "release-candidate", "release")
    assert RS.DEFAULT == about_record.DEFAULT_RELEASE_STATE == "private-candidate"
    assert RS.LABELS == {"private-candidate": "Private candidate", "release-candidate": "Release candidate", "release": "Release"}
    assert RS.state_from_env({}) == "private-candidate"
    assert RS.state_from_env({"REDEVOPS_RELEASE_STATE": ""}) == "private-candidate"
    for st in RS.STATES:
        assert RS.state_from_env({"REDEVOPS_RELEASE_STATE": st}) == st


@pytest.mark.parametrize("value", ["Release", "RELEASE", " release", "release ", "rc", "release_candidate", "distribution", "1", "0",
                                   "private", "stable", "release-candidate\n"])
def test_any_other_value_is_refused_not_trimmed_or_guessed(value):
    with pytest.raises(RS.Refused) as e:
        RS.state_from_env({"REDEVOPS_RELEASE_STATE": value})
    assert e.value.code == 2


@pytest.mark.parametrize("value,dist", [("", False), ("private-candidate", False), ("release-candidate", True), ("release", True),
                                        ("Release", True), ("nonsense", True), (" ", True)])
def test_a_release_candidate_or_release_or_any_unknown_value_enforces_the_distribution_gate(value, dist):
    assert gate.is_distribution(False, {"REDEVOPS_RELEASE_STATE": value}) is dist
    assert gate.is_distribution(False, {"REDEVOPS_RELEASE_STATE": value, "REDEVOPS_DISTRIBUTION_BUILD": "1"}) is True


def test_a_private_candidate_may_be_built_anywhere():
    assert RS.build_context_problems("private-candidate", {}) == []


@pytest.mark.parametrize("state", ["release-candidate", "release"])
def test_a_release_candidate_or_release_is_built_only_by_a_push_or_dispatch_run_of_main_or_release(state):
    assert RS.build_context_problems(state, CI) == []
    on_main = RS.build_context_problems(state, {**CI, "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "push"})
    assert on_main == [] if state == "release-candidate" else any("only on a release/* branch" in p for p in on_main)   # main: candidates
    for change, words in ((None, "local build"),
                          ({"GITHUB_EVENT_NAME": "pull_request"}, "pull-request"),
                          ({"GITHUB_EVENT_NAME": "pull_request_target"}, "pull-request"),
                          ({"GITHUB_REF": "refs/heads/feature/x"}, "main or a release/*"),
                          ({"GITHUB_REF": "refs/pull/12/merge"}, "main or a release/*"),
                          ({"GITHUB_REF": "refs/tags/v1"}, "main or a release/*"),
                          ({"GITHUB_REPOSITORY": "someone/agentic-os"}, "not a build of"),
                          ({"GITHUB_ACTIONS": "false"}, "local build")):
        env = {} if change is None else {**CI, **change}
        probs = RS.build_context_problems(state, env)
        assert probs and any(words in p for p in probs), (change, probs)


def test_the_build_context_check_command(monkeypatch):
    assert RS.main(["check-build"]) == 0
    monkeypatch.setenv("REDEVOPS_RELEASE_STATE", "release")
    assert RS.main(["check-build"]) == 3
    _ci(monkeypatch)
    assert RS.main(["check-build"]) == 0
    monkeypatch.setenv("REDEVOPS_RELEASE_STATE", "Release")
    assert RS.main(["check-build"]) == 2


# ------------------------------------------------------------------------------------------------------ channels
@pytest.mark.parametrize("channel,states", sorted(RS.CHANNELS.items()))
def test_each_public_channel_takes_exactly_its_states(channel, states):
    for st in RS.STATES:
        assert (RS.channel_problem(st, channel) is None) == (st in states), (channel, st)
    assert RS.channel_problem("private-candidate", channel) is not None          # a private candidate goes to no public channel


def test_a_prerelease_pairs_with_a_release_candidate_and_a_release_with_a_release():
    assert RS.CHANNELS["github-prerelease"] == {"release-candidate"} and RS.CHANNELS["github-release"] == {"release"}
    assert RS.CHANNELS["snap-edge"] == RS.CHANNELS["snap-beta"] == {"release-candidate"} and RS.CHANNELS["snap-stable"] == {"release"}
    assert RS.CHANNELS["microsoft-store"] == {"release"}
    assert RS.channel_problem("release", "nowhere")


def test_snap_candidate_takes_a_release_awaiting_its_audit_and_only_a_release_goes_on_to_stable():
    """Owner decision S1 (2026-12-26): 0.1.12 ships as a Release, uploaded to snap candidate; the owner promotes exactly that audited
    revision to stable. candidate is the one channel with two states; stable still takes a release only, so a release-candidate revision
    that reached candidate can never be promoted."""
    assert RS.CHANNELS["snap-candidate"] == {"release-candidate", "release"}
    assert [c for c, states in RS.CHANNELS.items() if len(states) != 1] == ["snap-candidate"]
    assert RS.channel_problem("release", "snap-candidate") is None and RS.channel_problem("release-candidate", "snap-candidate") is None
    assert RS.channel_problem("release-candidate", "snap-stable") == ("the build is a release candidate and channel snap-stable takes only "
                                                                      "a release")
    assert RS.channel_problem("private-candidate", "snap-candidate").endswith("takes only a release candidate or a release")


def test_a_release_built_on_the_snap_workflows_branch_passes_every_check_on_its_way_to_candidate_and_stable(tmp_path, monkeypatch):
    """End to end, as snap-railsapps runs it with release_state: release (dispatch on release/0.6.0): check-build passes, and the
    record the build writes passes check --channel snap-candidate and snap-stable; a release candidate reaches candidate but not stable."""
    _ci(monkeypatch, REDEVOPS_RELEASE_STATE="release")
    assert RS.main(["check-build"]) == 0
    rel = _deb(tmp_path / "Rel_amd64.deb", _raw(_record("release")))
    rc = _deb(tmp_path / "Rc_amd64.deb", _raw(_record("release-candidate")))
    assert RS.main(["check", "--channel", "snap-candidate", str(rel)]) == 0
    assert RS.main(["check", "--channel", "snap-stable", str(rel)]) == 0
    assert RS.main(["check", "--channel", "snap-candidate", str(rc)]) == 0
    assert RS.main(["check", "--channel", "snap-stable", str(rc)]) == 3
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")                    # a release is never built off a release branch
    assert RS.main(["check-build"]) == 3


# ------------------------------------------------------------------------------------------------------ the record
def _record(state: str | None, mode: str | None = None) -> dict:
    """The fixture record made into a valid record of `state` (a distribution record with every legal text approved, when not private)."""
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    if state not in (None, "private-candidate") or mode == "distribution":
        doc["build"]["mode"] = "distribution"
        for sid, s in doc["legal"]["slots"].items():
            text = f"Approved fixture text for {sid}."
            doc["legal"]["slots"][sid] = {"state": "approved-verified", "tag": about_record.SLOT_TAGS["approved-verified"],
                                          "decisions": s["decisions"], "pending": [], "text": text,
                                          "text_sha256": hashlib.sha256(text.encode()).hexdigest()}
        doc["source_access"] = {"state": "offer-recorded"}
    if state is not None:
        doc["build"]["release_state"] = state
    return doc


def _raw(doc: dict) -> bytes:
    return about_record.canonical_bytes(doc)


def test_the_validator_accepts_each_state_and_a_record_without_one_is_a_private_candidate():
    assert "release_state" not in json.loads(FIXTURE.read_text())["build"]
    for st in (None, *RS.STATES):
        doc = _record(st)
        assert about_record.validate_record(doc) == [], st
        assert about_record.release_state(doc) == (st or "private-candidate")
    assert about_record.validate_record(_record("private-candidate", mode="distribution")) == []   # a label may claim less than its gate


@pytest.mark.parametrize("mutate,words", [
    (lambda d: d["build"].__setitem__("release_state", "Release"), "must be one of"),
    (lambda d: d["build"].__setitem__("release_state", ""), "must be one of"),
    (lambda d: d["build"].__setitem__("mode", "private-candidate"), "distribution build"),
    (lambda d: d["build"]["source"].__setitem__("dirty_files", 2), "clean checkout"),
])
def test_the_validator_refuses_a_state_that_claims_more_than_its_build(mutate, words):
    doc = _record("release-candidate")
    mutate(doc)
    probs = about_record.validate_record(doc)
    assert any(words in p for p in probs), probs


# ------------------------------------------------------------------------------------------------------ the generator
def _commit_all(root: Path) -> None:
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(root), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "decided"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, env=env, capture_output=True)


@pytest.fixture()
def decided(tmp_path, signer):  # noqa: F811
    """A synthetic repository where every legal decision is DECIDED and signed, committed: a distribution build passes the gate."""
    root = make_root(tmp_path)
    decide(root, ALL_SLOT_DECISIONS)
    trust(root, signer)
    _commit_all(root)
    return root, make_notices(tmp_path)


def _generated(notices: Path) -> dict:
    return json.loads((notices / "about.json").read_bytes())


def test_the_default_build_is_a_private_candidate(tmp_path):
    root, notices = make_root(tmp_path), make_notices(tmp_path)
    assert run_generate(root, notices) == 0
    b = _generated(notices)["build"]
    assert "release_state" not in b and b["mode"] == "private-candidate"     # left out: the record is what it was before the field


@pytest.mark.parametrize("state", ["release-candidate", "release"])
def test_a_ci_build_of_a_release_branch_past_the_gate_writes_its_state(decided, monkeypatch, state):
    root, notices = decided
    monkeypatch.setenv("REDEVOPS_RELEASE_STATE", state)
    _ci(monkeypatch)
    assert run_generate(root, notices) == 0                            # no --distribution: the state itself makes it a distribution build
    doc = _generated(notices)
    assert doc["build"]["release_state"] == state and doc["build"]["mode"] == "distribution"
    assert about_record.validate_record(doc) == []


def test_a_release_candidate_is_refused_outside_ci_and_no_record_is_left(decided, monkeypatch):
    root, notices = decided
    assert run_generate(root, notices) == 0 and (notices / "about.json").exists()
    monkeypatch.setenv("REDEVOPS_RELEASE_STATE", "release-candidate")
    assert run_generate(root, notices) == 3
    assert not (notices / "about.json").exists()
    _ci(monkeypatch, GITHUB_EVENT_NAME="pull_request")
    assert run_generate(root, notices) == 3 and not (notices / "about.json").exists()


def test_a_value_that_is_not_allowed_is_refused(decided, monkeypatch):
    root, notices = decided
    monkeypatch.setenv("REDEVOPS_RELEASE_STATE", "Release")
    _ci(monkeypatch)
    assert run_generate(root, notices) == 2 and not (notices / "about.json").exists()


def test_a_release_candidate_never_passes_an_open_decision(tmp_path, monkeypatch):
    root, notices = make_root(tmp_path), make_notices(tmp_path)          # the shipped policy: every decision OPEN
    assert run_generate(root, notices) == 0                                # a private candidate is built past open decisions
    monkeypatch.setenv("REDEVOPS_RELEASE_STATE", "release-candidate")
    _ci(monkeypatch)
    assert run_generate(root, notices) == 3 and not (notices / "about.json").exists()


def test_a_release_candidate_is_built_from_a_clean_checkout(decided, monkeypatch):
    root, notices = decided
    (root / "README-local.txt").write_text("changed\n")
    monkeypatch.setenv("REDEVOPS_RELEASE_STATE", "release-candidate")
    _ci(monkeypatch)
    assert run_generate(root, notices) == 3 and not (notices / "about.json").exists()


def test_build_record_refuses_a_release_state_without_the_distribution_gate(tmp_path):
    root, notices = make_root(tmp_path), make_notices(tmp_path)
    for st in ("release-candidate", "release", "Release"):
        with pytest.raises(gen_about.Refused) as e:
            gen_about.build_record(notices_dir=notices, root=root, platform="macos-arm64", distribution=False, release_state=st)
        assert e.value.code == 2


# ------------------------------------------------------------------------------------------------------ publication check
def _deb(path: Path, about: bytes | None, licences: str | None = None) -> Path:
    """licences: a source commit; the Licenses folder then also holds a complete source offer of it and its notices (what the source gate
    of scripts/release/source_gate.py requires of every installer staged for publication)."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as t:
        files = {"./usr/bin/agentic-r0prime": b"\x7fELF"}
        if about is not None:
            files["./usr/lib/Agentic Apps R0-prime/Licenses/about.json"] = about
        if licences is not None:
            lic = "./usr/lib/Agentic Apps R0-prime/Licenses/"
            files.update({lic + "THIRD_PARTY_NOTICES.txt": b"notices\n", lic + "SOURCE-OFFER.md": f"source commit `{licences}`\n".encode(),
                          lic + "NOTICES_MISSING.json": b"[]"})
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            t.addfile(info, io.BytesIO(body))
    out = b"!<arch>\n"
    for name, body in (("debian-binary", b"2.0\n"), ("control.tar.gz", b""), ("data.tar.gz", data.getvalue())):
        out += f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(body):<10}`\n".encode() + body + (b"\n" if len(body) % 2 else b"")
    path.write_bytes(out)
    return path


def _about(tmp: Path, state: str | None) -> Path:
    d = tmp / (state or "none")
    d.mkdir(exist_ok=True)
    p = d / "about.json"
    p.write_bytes(_raw(_record(state)))
    return p


@pytest.mark.parametrize("channel", sorted(RS.CHANNELS))
def test_publication_refuses_every_mismatched_label_and_channel(tmp_path, channel):
    want = RS.CHANNELS[channel]
    for st in (None, *RS.STATES):
        f = _about(tmp_path, st)
        deb = _deb(tmp_path / f"App_{st}_amd64.deb", f.read_bytes())
        for item in (f, deb):
            probs = RS.check(channel, [str(item)])
            if (st or "private-candidate") in want:
                assert probs == [], (channel, st, item.name, probs)
            else:
                assert len(probs) == 1 and probs[0][0] == 3, (channel, st, item.name, probs)


def test_a_private_candidate_goes_to_no_public_channel(tmp_path):
    deb = _deb(tmp_path / "App_amd64.deb", _raw(_record("private-candidate")))
    old = _deb(tmp_path / "Old_amd64.deb", FIXTURE.read_bytes())          # a record made before the field existed
    for channel in RS.CHANNELS:
        assert [c for c, _ in RS.check(channel, [str(deb), str(old)])] == [3, 3], channel


def test_the_command_exit_codes(tmp_path):
    rc = _deb(tmp_path / "App_rc_amd64.deb", _raw(_record("release-candidate")))
    (tmp_path / "SHA256SUMS").write_text("x\n")                          # not an installer: carries no label and is passed over
    assert RS.main(["check", "--channel", "github-prerelease", str(rc), str(tmp_path / "SHA256SUMS")]) == 0
    assert RS.main(["check", "--channel", "github-release", str(rc)]) == 3
    assert RS.main(["check", "--channel", "github-prerelease", str(tmp_path / "SHA256SUMS")]) == 2    # nothing says what the files are
    assert RS.main(["check", "--channel", "github-prerelease", str(_deb(tmp_path / "Bare_amd64.deb", None))]) == 2   # no About record
    bad = _record("release-candidate")
    bad["build"]["mode"] = "private-candidate"                           # an invalid record is never read as any state
    assert RS.main(["check", "--channel", "github-prerelease", str(_deb(tmp_path / "Bad_amd64.deb", json.dumps(bad).encode()))]) == 2
    assert RS.main(["check", "--channel", "github-prerelease", str(tmp_path)]) == 2      # a directory: every installer in it


def test_two_records_in_one_installer_must_agree(tmp_path, monkeypatch):
    a, b = _raw(_record("release-candidate")), _raw(_record("release"))
    monkeypatch.setattr(RS, "records_in", lambda p: [a, b])
    with pytest.raises(RS.Refused) as e:
        RS.state_of(tmp_path / "x.msi")
    assert e.value.code == 2


# ------------------------------------------------------------------------------------------------------ what the pages show
def test_the_launcher_page_and_the_web_about_page_use_the_same_three_labels():
    js = (ROOT / "deploy" / "launcher" / "ui" / "app.js").read_text(encoding="utf-8")
    m = re.search(r"const RELEASE_STATE_LABELS = (\{[^}]*\});", js)
    assert m and json.loads(m.group(1)) == RS.LABELS
    web = (ROOT / "agentic_os" / "about_assets" / "app.js").read_text(encoding="utf-8")
    m = re.search(r"var RELEASE_TAGS = (\{[^}]*\});", web)
    assert m and json.loads(m.group(1)) == {k: v.lower() for k, v in RS.LABELS.items()}
    # the page's own words are the least a build can claim: what shows when the record cannot be read
    html = (ROOT / "deploy" / "launcher" / "ui" / "index.html").read_text(encoding="utf-8")
    assert '<p class="sub" id="release-line">Private candidate, release line r0-prime.</p>' in html
    assert '<p class="note" id="about-private-note">Private candidate. ' in html
    # a release candidate or a release is shown only from a distribution record
    label = js.split("const releaseLabel = (rec) => {")[1].split("\n  };")[0]
    assert 'st !== "private-candidate" && b.mode !== "distribution"' in label
    assert 'st !== "private-candidate" && b.mode !== "distribution"' in web


def test_a_public_build_shows_its_legal_texts_like_the_store_build_without_the_slot_machinery():
    """B4-02 for the desktop download: a release candidate or a release shows each approved text under a plain heading (the Store
    build's rendering), not the slot ids, review tags and checking note of a private candidate."""
    js = (ROOT / "deploy" / "launcher" / "ui" / "app.js").read_text(encoding="utf-8")
    block = js.split("const slotBlock = (key, slot) => {")[1].split("\n  };")[0]
    assert 'if ((isMas || publicBuild) && st === "approved-verified" && SLOT_LABELS[key]) {' in block
    show = js.split("const showReleaseState = (rec) => {")[1].split("\n  };")[0]
    assert 'publicBuild = label !== RELEASE_STATE_LABELS["private-candidate"];' in show
    assert '(publicBuild ? PUBLIC_NOTE : PRIVATE_NOTE)' in show
    render = js.split("const renderAbout = (rec) => {")[1].split("\n  };")[0]
    assert render.index("showReleaseState(rec);") < render.index("legalBlock(rec)")       # decided before the slots are drawn
    web = (ROOT / "agentic_os" / "about_assets" / "app.js").read_text(encoding="utf-8")
    assert 'function plainLegal() { return !!STORE || releaseState() !== "private-candidate"; }' in web
    assert "if (plainLegal() && approved) {" in web and 'if (!plainLegal()) { box.appendChild(el("small", { text: "Slot " + id + "." })); }' in web


# ------------------------------------------------------------------------------------------------------ the workflows
def _input_block(text: str) -> str:
    return text.split("      release_state:\n")[1].split("\n\n")[0]


@pytest.mark.parametrize("name", ["native-packaging.yml", "windows-prebuild-r0prime.yml", "windows-prebuild-r0prime-arm64.yml"])
def test_the_build_workflows_take_the_state_as_one_input_defaulting_to_private_candidate(name):
    text = (WF / name).read_text(encoding="utf-8")
    block = _input_block(text)
    assert "type: choice" in block and "options: [private-candidate, release-candidate, release]" in block
    assert "default: private-candidate" in block
    assert "REDEVOPS_RELEASE_STATE: ${{ inputs.release_state" in text
    assert "packaging/release_state.py check-build" in text


def test_the_snap_workflow_builds_a_release_candidate_or_a_release_and_checks_it_before_candidate():
    """Owner decision S1: the snap build takes release-candidate (the default) or release, never a private candidate; a release must
    also pass the stable check, so the revision audited on candidate is promotable as it is."""
    text = (WF / "snap-railsapps.yml").read_text(encoding="utf-8")
    block = _input_block(text)
    assert "type: choice" in block and "options: [release-candidate, release]" in block and "default: release-candidate" in block
    assert "REDEVOPS_RELEASE_STATE: ${{ inputs.release_state || 'release-candidate' }}" in text
    build = text.split("\n  publish:\n")[0]
    assert build.index("packaging/release_state.py check-build") < build.index("snapcraft pack")
    assert build.index("snapcraft pack") < build.index("check --channel snap-candidate ./*.snap")
    assert ('if [ "$REDEVOPS_RELEASE_STATE" = release ]; then python3 -I packaging/release_state.py check --channel snap-stable ./*.snap; fi'
            in build)
    assert "--preserve-env=REDEVOPS_RELEASE_STATE,GITHUB_ACTIONS,GITHUB_REPOSITORY,GITHUB_EVENT_NAME,GITHUB_REF snapcraft pack" in text
    publish = text.split("\n  publish:\n")[1]
    assert publish.index("packaging/release_state.py check --channel snap-candidate snaps") < publish.index("snapcraft upload")
    payload = (ROOT / "snap" / "local" / "build-payload.sh").read_text(encoding="utf-8")
    assert "for v in REDEVOPS_RELEASE_STATE GITHUB_ACTIONS GITHUB_REPOSITORY GITHUB_EVENT_NAME GITHUB_REF; do" in payload


def test_release_publish_refuses_anything_but_the_state_of_its_channel_before_it_publishes():
    text = (WF / "release-publish.yml").read_text(encoding="utf-8")
    steps = text.split("\n      - name: ")[1:]                         # the steps of the job, not the header comment
    gate = [s for s in steps if 'packaging/release_state.py check --channel "$CHANNEL"' in s]
    assert len(gate) == 1
    create = [i for i, s in enumerate(steps) if "gh release create" in s or "gh release upload" in s]
    assert create and steps.index(gate[0]) < min(create)
    assert steps.index(gate[0]) > [i for i, s in enumerate(steps) if "apt-get install" in s and "msitools" in s][0]   # the tools that open them
    # the channel the gate names is the one the release is made as: a prerelease for github-prerelease, a draft that is not a prerelease for github-release
    create = steps[[i for i, s in enumerate(steps) if "gh release create" in s][0]]
    assert "--prerelease" in create and "--draft" in create and 'elif [ "$CHANNEL" = github-release ]; then' in create
    assert "CHANNEL: ${{ inputs.channel }}" in text and "options: [github-prerelease, github-release]" in text


# ------------------------------------------------------------------------------------------------ what cannot be read is refused
@pytest.mark.parametrize("size", [b"-120      ", b"abc       ", b"\xff\xfe        ", b"99999999  "])
def test_a_malformed_deb_is_refused_at_once_not_looped_over(tmp_path, size):
    good = _deb(tmp_path / "Good_amd64.deb", _raw(_record("release-candidate"))).read_bytes()
    bad = good[:8 + 48] + size + good[8 + 58:]                          # the size field of the first member
    with pytest.raises(RS.Refused) as e:
        RS._deb_records(bad)
    assert e.value.code == 2
    p = tmp_path / "Bad_amd64.deb"
    p.write_bytes(bad)
    assert RS.main(["check", "--channel", "github-prerelease", str(p)]) == 2


def test_a_missing_file_or_an_unmatched_pattern_is_refused_with_2_not_a_traceback(tmp_path):
    assert RS.main(["check", "--channel", "github-prerelease", str(tmp_path / "signed" / "*.msi")]) == 2


@pytest.mark.parametrize("leaf", ["App.rpm", "App.msix", "App.pkg", "App.appx"])
def test_an_installer_format_that_is_not_opened_is_refused_not_passed_over(tmp_path, leaf, monkeypatch):
    p = tmp_path / leaf
    p.write_bytes(b"not an archive")
    assert p in RS._targets([str(tmp_path)])
    monkeypatch.setattr(RS, "records_in", lambda path: [])               # opened, but no About record in it
    ev = tmp_path / "EVIDENCE.txt"
    ev.write_text("distribution:    gate enforced (--distribution) and passed\ndistribution gate: enforced (--distribution) and passed\n")
    assert RS.main(["check", "--channel", "github-prerelease", str(p), str(ev)]) == 2


# ------------------------------------------------------------------------------------------------ the published release page
def _release(tmp: Path, tag: str, prerelease: bool) -> Path:
    p = tmp / f"release-{tag}-{prerelease}.json"
    p.write_text(json.dumps({"tag_name": tag, "prerelease": prerelease, "draft": False, "assets": [{"name": "App_amd64.deb"}, {"name": "SHA256SUMS"}]}))
    return p


@pytest.mark.parametrize("prerelease,state,code", [
    (True, "release-candidate", 0), (True, "release", 3), (True, "private-candidate", 3), (True, None, 3),
    (False, "release", 0), (False, "release-candidate", 3), (False, "private-candidate", 3),
])
def test_a_published_release_is_checked_against_what_its_page_states(tmp_path, prerelease, state, code):
    assets = tmp_path / "assets"
    assets.mkdir()
    _deb(assets / "App_amd64.deb", _raw(_record(state)))
    (assets / "SHA256SUMS").write_text("x\n")
    rel = _release(tmp_path, "r0prime-v0.1.13", prerelease)
    assert RS.main(["check-release", "--release-json", str(rel), str(assets)]) == code


@pytest.mark.parametrize("prerelease,state,code", [
    (False, "release", 0), (False, "release-candidate", 3), (False, "private-candidate", 3),     # a draft of a release (release-publish, github-release)
    (True, "release-candidate", 0), (True, "release", 3),                                        # a draft prerelease becomes a prerelease
])
def test_a_draft_is_checked_as_the_page_it_becomes_when_published(tmp_path, prerelease, state, code):
    """release-publish's github-release channel keeps the release a draft; Gate 6 (before) and the owner's check before publishing run check-release on the
    draft's entry in the release list. A draft that is not a prerelease is github-release: only releases; a release candidate on it is refused."""
    assets = tmp_path / "assets"
    assets.mkdir()
    _deb(assets / "App_amd64.deb", _raw(_record(state)))
    rel = tmp_path / "draft.json"
    rel.write_text(json.dumps({"tag_name": "r0prime-v0.1.13", "draft": True, "prerelease": prerelease, "assets": [{"name": "App_amd64.deb"}]}))
    assert RS.release_channel(json.loads(rel.read_text())) == ("github-prerelease" if prerelease else "github-release")
    assert RS.main(["check-release", "--release-json", str(rel), str(assets)]) == code


def test_the_daily_check_leaves_drafts_out_and_says_why_one_named_cannot_be_read():
    text = (WF / "release-state-check.yml").read_text(encoding="utf-8")
    assert """gh api --paginate "repos/$GITHUB_REPOSITORY/releases" --jq '.[] | select(.draft != true) | .tag_name' > tags.txt""" in text
    assert "a draft is not readable here" in text and "A DRAFT release" in text.split("\nname:")[0]


def test_a_prerelease_promoted_without_a_rebuild_fails_the_check(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    _deb(assets / "App_amd64.deb", _raw(_record("release-candidate")))
    assert RS.main(["check-release", "--release-json", str(_release(tmp_path, "r0prime-v0.1.13", True)), str(assets)]) == 0
    assert RS.main(["check-release", "--release-json", str(_release(tmp_path, "r0prime-v0.1.13", False)), str(assets)]) == 3


def test_only_the_releases_published_before_the_state_existed_are_passed_over(tmp_path):
    assert RS.PRE_STATE_TAGS == {"v0.3.2", "v0.6.1", *(f"r0prime-v0.1.{n}" for n in range(2, 13))}   # closed: r0prime-v0.1.13 on are checked
    assets = tmp_path / "assets"
    assets.mkdir()
    _deb(assets / "App_amd64.deb", _raw(_record("private-candidate")))
    for tag in ("r0prime-v0.1.5", "r0prime-v0.1.12"):
        assert RS.main(["check-release", "--release-json", str(_release(tmp_path, tag, False)), str(assets)]) == 0
    assert RS.main(["check-release", "--release-json", str(_release(tmp_path, "r0prime-v0.1.13", True)), str(assets)]) == 3
    bad = tmp_path / "bad.json"
    bad.write_text("[]")
    assert RS.main(["check-release", "--release-json", str(bad), str(assets)]) == 2
    bad.write_text(json.dumps({"prerelease": True}))
    assert RS.main(["check-release", "--release-json", str(bad), str(assets)]) == 2
    assert RS.main(["check-release", "--release-json", str(tmp_path / "missing.json"), str(assets)]) == 2


def test_the_published_release_acceptance_checks_the_state_after_the_privacy_scan():
    text = (WF / "published-artifacts-acceptance.yml").read_text(encoding="utf-8")
    assert "      - packaging/release_state.py\n" in text.split("permissions:")[0]   # a change to the check runs it
    privacy = text.split("\n  privacy:\n")[1].split("\n  native:\n")[0]
    steps = privacy.split("\n      - ")[1:]
    check = [i for i, s in enumerate(steps) if "packaging/release_state.py check-release --release-json release.json published/assets" in s]
    download = [i for i, s in enumerate(steps) if "releases/tags/$TAG\" > release.json" in s]
    assert len(check) == 1 and download and download[0] < check[0]
    assert "if: ${{ !cancelled() }}" in steps[check[0]]                 # runs whether the privacy scan passed or not


# ------------------------------------------------------------------------------------------------ files staged by hand
def _stage(tmp: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(ROOT / "scripts/release/privacy_scan.py"), "stage", "--into", str(tmp / "upload"), *args],
                          capture_output=True, text=True)


def test_staging_an_installer_by_hand_needs_the_channel_and_the_matching_state(tmp_path):
    rc = _deb(tmp_path / "App_0.1.12_amd64.deb", _raw(_record("release-candidate")))
    pc = _deb(tmp_path / "Old_0.1.12_amd64.deb", _raw(_record("private-candidate")))
    sums = tmp_path / "SHA256SUMS"
    sums.write_text("0" * 64 + "  App_0.1.12_amd64.deb\n")
    q = _stage(tmp_path, str(sums))                                      # no installer: no channel needed
    assert q.returncode == 0, q.stdout + q.stderr
    for args, code in (([str(rc)], 2),                                   # an installer without --channel
                       (["--channel", "github-release", str(rc)], 3),    # a release candidate staged for a release
                       (["--channel", "github-prerelease", str(pc)], 3), # a private candidate staged for a prerelease
                       (["--channel", "github-prerelease", f"App.deb={sums}"], 2)):   # published as an installer, but no record in it
        up = tmp_path / f"u{code}{len(args)}"
        q = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/release/privacy_scan.py"), "stage", "--into", str(up), *args],
                           capture_output=True, text=True)
        assert q.returncode == code and "nothing was staged" in q.stdout and not up.exists(), (args, q.stdout, q.stderr)
    # the right channel and state, and the source gate passes (scripts/release/source_gate.py): staged
    commit = "c" * 40
    (tmp_path / "ok-src").mkdir()
    good = _deb(tmp_path / "ok-src" / "App_0.1.12_amd64.deb", _raw(_record("release-candidate")), licences=commit)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema": "redevops.release-manifest/2", "release_tag": "r0prime-v0.1.13", "groups": {"linux-deb": {
        "status": "qualified", "source": {"commit": commit},
        "artifacts": [{"file": good.name, "role": "installer", "sha256": hashlib.sha256(good.read_bytes()).hexdigest()}]}}}))
    up = tmp_path / "ok"
    q = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/release/privacy_scan.py"), "stage", "--into", str(up),
                        "--channel", "github-prerelease", "--source-manifest", str(manifest), "--source-groups", "linux-deb", str(good), str(sums)],
                       capture_output=True, text=True)
    assert q.returncode == 0, q.stdout + q.stderr
    assert sorted(p.name for p in up.iterdir()) == ["App_0.1.12_amd64.deb", "SHA256SUMS"]
    # the right channel and state, but no source offer in it: the source gate refuses (both gates run)
    up = tmp_path / "no-offer"
    q = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/release/privacy_scan.py"), "stage", "--into", str(up),
                        "--channel", "github-prerelease", "--source-manifest", str(manifest), "--source-groups", "linux-deb", str(rc), str(sums)],
                       capture_output=True, text=True)
    assert q.returncode == 1 and "SOURCE GATE REFUSED" in q.stderr and not up.exists(), q.stdout + q.stderr


def test_release_publish_and_its_notes_name_what_it_publishes_a_release_candidate():
    text = (WF / "release-publish.yml").read_text(encoding="utf-8")
    assert "private-candidate" not in text.split("\nname: release-publish\n")[1].lower()
    rm = (ROOT / "scripts" / "release" / "release_manifest.py").read_text(encoding="utf-8")
    body = rm.split("def notes(")[1].split("\ndef ")[0]
    assert "private-candidate" not in body and "Release candidate, for public pre-release testing" in body


# ------------------------------------------------------------------------------------------------ review round 2
def test_a_release_is_built_only_on_a_release_branch_and_main_builds_candidates():
    main = {**CI, "GITHUB_REF": "refs/heads/main"}
    assert RS.build_context_problems("release-candidate", main) == []
    assert any("only on a release/* branch" in p for p in RS.build_context_problems("release", main))
    assert RS.build_context_problems("release", CI) == []                          # refs/heads/release/0.6.0


def test_a_release_without_an_installer_has_nothing_to_check_and_every_listed_installer_must_be_given(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    kernel = tmp_path / "kernel.json"
    kernel.write_text(json.dumps({"tag_name": "v0.8.6", "prerelease": False, "assets": [{"name": "agentic-os-0.8.6.zip"}]}))
    assert RS.main(["check-release", "--release-json", str(kernel), str(assets)]) == 0
    _deb(assets / "App_amd64.deb", _raw(_record("release-candidate")))
    rel = tmp_path / "rel.json"
    rel.write_text(json.dumps({"tag_name": "r0prime-v0.1.13", "prerelease": True,
                               "assets": [{"name": "App_amd64.deb"}, {"name": "App_x64_en-US.msi"}, {"name": "SHA256SUMS"}]}))
    assert RS.main(["check-release", "--release-json", str(rel), str(assets)]) == 2     # the msi was not downloaded: not passed over
    rel.write_text(json.dumps({"tag_name": "r0prime-v0.1.13", "prerelease": True, "assets": [{"name": "App_amd64.deb"}]}))
    assert RS.main(["check-release", "--release-json", str(rel), str(assets)]) == 0


@pytest.mark.parametrize("name,wrapped", [("App.app.tar.gz", True), ("App_amd64.AppImage.tar.gz", True), ("App_x64-setup.nsis.zip", True),
                                          ("App_x64_en-US.msi.zip", True), ("App.dmg", True), ("SHA256SUMS", False),
                                          ("sbom-linux.cdx.json", False), ("App.app.tar.gz.sig", False), ("release-notes.md", False)])
def test_an_archive_that_wraps_an_installer_is_staged_only_through_the_check(name, wrapped):
    assert RS.is_installer_name(name) is wrapped


def test_staging_a_wrapped_installer_needs_the_check_too(tmp_path):
    f = tmp_path / "App.app.tar.gz"
    with tarfile.open(f, "w:gz") as t:
        info = tarfile.TarInfo("App.app/Contents/MacOS/app")
        info.size = 4
        t.addfile(info, io.BytesIO(b"\xcf\xfa\xed\xfe"))
    assert _stage(tmp_path, str(f)).returncode == 2                                # no --channel
    q = _stage(tmp_path, "--channel", "github-prerelease", str(f))
    assert q.returncode == 2 and "nothing was staged" in q.stdout                  # no record can be read from it: refused, not passed


def test_the_release_page_is_checked_after_every_change_to_it():
    text = (WF / "release-state-check.yml").read_text(encoding="utf-8")
    on = text.split("\non:\n")[1].split("\npermissions:")[0]
    assert "types: [published, prereleased, released, edited]" in on and "workflow_dispatch:" in on
    assert "\npermissions:\n  contents: read\n" in text and "write" not in text.split("\njobs:")[1].split("steps:")[0]
    assert 'packaging/release_state.py check-release --release-json "check/$tag/release.json" "check/$tag/assets"' in text
    assert "${{" not in text.split("steps:")[1]                                     # the tag reaches the shell only through env
    for verb in ("gh release create", "gh release edit", "gh release upload", "gh release delete"):
        assert verb not in text


# ------------------------------------------------------------------------------------------------ review round 3
def test_signing_evidence_of_a_private_candidate_run_goes_to_no_public_channel(tmp_path):
    rc = _deb(tmp_path / "App_amd64.deb", _raw(_record("release-candidate")))
    ev = tmp_path / "EVIDENCE-windows.txt"
    ev.write_text("distribution:    PRIVATE-CANDIDATE signing: signing does NOT imply permission to distribute\n")
    assert RS.main(["check", "--channel", "github-prerelease", str(rc), str(ev)]) == 3
    assert RS.main(["check", "--channel", "github-prerelease", str(tmp_path)]) == 3          # found in a directory too
    ev.write_text("distribution:    gate enforced (--distribution) and passed\n")
    assert RS.main(["check", "--channel", "github-prerelease", str(rc), str(ev)]) == 0
    up = tmp_path / "up"
    ev.write_text("*** PRIVATE-CANDIDATE SIGNING: signing and notarization do NOT imply permission to distribute.\n")
    q = _stage(tmp_path, "--channel", "github-prerelease", str(rc), f"EVIDENCE-macos.txt={ev}")
    assert q.returncode == 3 and "nothing was staged" in q.stdout and not (tmp_path / "upload").exists(), q.stdout + q.stderr
    assert _stage(tmp_path, f"EVIDENCE-macos.txt={ev}").returncode == 0            # no channel, no installer: not a publication step


def test_every_tool_agrees_on_what_an_installer_is(tmp_path):
    rel = {"tag_name": "r0prime-v0.1.13", "prerelease": True, "assets": [{"name": "App.app.tar.gz"}, {"name": "App.app.tar.gz.sig"}]}
    assert RS.installer_assets(rel) == ["App.app.tar.gz"]
    (tmp_path / "App.app.tar.gz").write_bytes(b"x")
    assert [p.name for p in RS._targets([str(tmp_path)])] == ["App.app.tar.gz"]


def test_the_installers_command_lists_what_check_release_reads(tmp_path, capsys):
    j = tmp_path / "r.json"
    j.write_text(json.dumps({"tag_name": "r0prime-v0.1.13", "assets": [{"name": "A.dmg"}, {"name": "SHA256SUMS"}, {"name": "B.msi"}]}))
    assert RS.main(["installers", "--release-json", str(j)]) == 0
    assert capsys.readouterr().out.split() == ["A.dmg", "B.msi"]
    j.write_text(json.dumps({"tag_name": "r0prime-v0.1.12", "assets": [{"name": "A.dmg"}]}))
    assert RS.main(["installers", "--release-json", str(j)]) == 0 and capsys.readouterr().out == ""   # before the state: nothing to fetch


def test_release_pages_are_checked_daily_and_before_a_group_is_added():
    text = (WF / "release-state-check.yml").read_text(encoding="utf-8")
    assert "schedule:" in text.split("\npermissions:")[0] and "gh api --paginate \"repos/$GITHUB_REPOSITORY/releases\"" in text
    pub = (WF / "release-publish.yml").read_text(encoding="utf-8")
    steps = pub.split("\n      - name: ")[1:]
    before = [i for i, s in enumerate(steps) if "check-release --release-json \"$RUNNER_TEMP/before.json\" before-assets" in s]
    upload = [i for i, s in enumerate(steps) if "gh release create" in s]
    assert len(before) == 1 and before[0] < upload[0]


def test_a_signed_installer_needs_evidence_of_distribution_mode_signing(tmp_path, monkeypatch):
    monkeypatch.setattr(RS, "state_of", lambda path: "release-candidate")
    msi = tmp_path / "App_x64_en-US.msi"
    msi.write_bytes(b"x")
    assert RS.main(["check", "--channel", "github-prerelease", str(msi)]) == 3                     # no evidence at all
    ev = tmp_path / "EVIDENCE-windows.txt"
    ev.write_text("signing done\n")
    assert RS.main(["check", "--channel", "github-prerelease", str(msi), str(ev)]) == 3            # evidence that says nothing of the mode
    ev.write_text("distribution:    gate enforced (--distribution) and passed\n")
    assert RS.main(["check", "--channel", "github-prerelease", str(msi), str(ev)]) == 0
    deb = _deb(tmp_path / "App_amd64.deb", _raw(_record("release-candidate")))
    monkeypatch.undo()
    assert RS.main(["check", "--channel", "github-prerelease", str(deb)]) == 0                    # unsigned formats need none


def test_check_release_reads_the_pages_evidence_too(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    _deb(assets / "App_amd64.deb", _raw(_record("release-candidate")))
    rel = tmp_path / "rel.json"
    rel.write_text(json.dumps({"tag_name": "r0prime-v0.1.13", "prerelease": True,
                               "assets": [{"name": "App_amd64.deb"}, {"name": "EVIDENCE-macos.txt"}]}))
    assert RS.main(["check-release", "--release-json", str(rel), str(assets)]) == 2      # listed evidence not downloaded
    (assets / "EVIDENCE-macos.txt").write_text("PRIVATE-CANDIDATE signing: signing and notarization do NOT imply permission to distribute\n")
    assert RS.main(["check-release", "--release-json", str(rel), str(assets)]) == 3      # a hand upload of private-signing evidence


def test_the_daily_loop_keeps_going_after_one_release_fails():
    text = (WF / "release-state-check.yml").read_text(encoding="utf-8")
    loop = text.split("while IFS= read -r tag; do")[1].split("done < tags.txt")[0]
    for line in loop.splitlines():
        line = line.strip()
        if line.startswith(("gh api", "python3", "bash ")) and not line.startswith("if "):
            assert "||" in line, line                                           # under bash -e an unguarded failure would end the loop


def test_staging_a_signed_installer_by_hand_needs_its_signing_evidence(tmp_path):
    dmg = tmp_path / "App_aarch64.dmg"
    dmg.write_bytes(b"not a dmg")
    q = _stage(tmp_path, "--channel", "github-prerelease", str(dmg))
    assert q.returncode == 3 and "no macos signing evidence" in q.stdout and not (tmp_path / "upload").exists(), q.stdout + q.stderr


# ------------------------------------------------------------------------------------------------ owner decision D5 (Windows signing mode)
WIN_EV = "distribution:    gate enforced (--distribution) and passed\n"
MAC_EV = "distribution gate: enforced (--distribution) and passed\n"


def test_the_signing_mode_is_the_release_states_and_nothing_else():
    assert RS.SIGNING_DISTRIBUTION == {"private-candidate": "no", "release-candidate": "yes", "release": "yes"}
    assert set(RS.SIGNING_DISTRIBUTION) == set(RS.STATES)
    with pytest.raises(RS.Refused):
        RS.signing_distribution("distribution")


@pytest.mark.parametrize("state,mode", [(None, "no"), ("private-candidate", "no"), ("release-candidate", "yes"), ("release", "yes")])
def test_signing_mode_reads_the_about_record(tmp_path, capsys, state, mode):
    about = _about(tmp_path, state)
    assert RS.main(["signing-mode", "--about", str(about)]) == 0 and capsys.readouterr().out.strip() == mode
    assert RS.main(["signing-mode", "--about", str(about), "--expect", mode]) == 0
    other = "yes" if mode == "no" else "no"
    assert RS.main(["signing-mode", "--about", str(about), "--expect", other]) == 3        # a mismatch signs nothing
    assert RS.main(["record-state", "--about", str(about), "--expect", state or "private-candidate"]) == 0
    assert RS.main(["record-state", "--about", str(about), "--expect",
                    "release" if (state or "private-candidate") != "release" else "release-candidate"]) == 3


def test_signing_mode_refuses_what_is_not_a_valid_about_record(tmp_path):
    bad = tmp_path / "x" / "about.json"
    bad.parent.mkdir()
    bad.write_text("{}")
    assert RS.main(["signing-mode", "--about", str(bad)]) == 2
    assert RS.main(["signing-mode", "--about", str(tmp_path / "missing" / "about.json")]) == 2
    other = tmp_path / "record.json"
    other.write_bytes(_raw(_record("release")))
    assert RS.main(["signing-mode", "--about", str(other)]) == 2                            # only a file named about.json
    link = tmp_path / "l" / "about.json"
    link.parent.mkdir()
    link.symlink_to(other)
    assert RS.main(["signing-mode", "--about", str(link)]) == 2                             # nor a link to a record elsewhere
    assert RS.main(["record-state", "--about", str(link)]) == 2
    claim = _record("release")
    claim["build"]["mode"] = "private-candidate"                                            # a state the build's mode does not back
    bad.write_text(json.dumps(claim))
    assert RS.main(["signing-mode", "--about", str(bad)]) == 2


@pytest.mark.parametrize("arch", ["", "-arm64"])
def test_both_windows_signing_workflows_take_the_mode_from_the_build_and_refuse_a_mismatch(arch):
    import yaml
    path = WF / f"windows-signing-r0prime{arch}.yml"
    text = path.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    on = doc.get(True) or doc.get("on")
    assert set(on["workflow_dispatch"]["inputs"]) == {"confirm", "prebuild_run_id"}          # no input chooses the mode
    assert "          distribution=no\n" not in text and text.count("          distribution=$DIST\n") == 2
    jobs = doc["jobs"]
    assert jobs["verify-inputs"]["outputs"]["distribution"] == "${{ steps.mode.outputs.distribution }}"
    mode = [s for s in jobs["verify-inputs"]["steps"] if s.get("id") == "mode"][0]["run"]
    assert "dispatch/packaging/release_state.py signing-mode --about state-dl/deploy/launcher/src-tauri/licenses/about.json" in mode
    for job in ("sign-inner", "sign-container"):
        assert jobs[job]["env"]["DIST"] == "${{ needs.verify-inputs.outputs.distribution }}"
        real = [s["run"] for s in jobs[job]["steps"] if "--real" in s.get("run", "")]
        assert len(real) == 1 and 'if [ "$DIST" = yes ]; then DIST_ARGS=(--distribution); elif [ "$DIST" != no ]' in real[0]
        assert '${DIST_ARGS[@]+"${DIST_ARGS[@]}"}' in real[0]
        plan = [s["run"] for s in jobs[job]["steps"] if "--dry-run" in s.get("run", "")]
        assert all("DIST_ARGS" not in r for r in plan)                                    # --distribution is for --real only
    sc = jobs["sign-container"]["steps"]
    cross = [i for i, s in enumerate(sc) if "signing-mode --about round2-dl/deploy/launcher/src-tauri/licenses/about.json --expect \"$DIST\"" in s.get("run", "")]
    scope = [i for i, s in enumerate(sc) if s.get("id") == "scope"]
    login = [i for i, s in enumerate(sc) if "azure/login" in str(s.get("uses", ""))]
    assert len(cross) == 1 and cross[0] < scope[0] < login[0]                             # refused before the scope and any credential
    assert "--licenses-dir round2-dl/deploy/launcher/src-tauri/licenses" in text         # the record the cross-check reads is the one check_about reads


@pytest.mark.parametrize("arch", ["", "-arm64"])
def test_the_prebuild_refuses_a_record_that_disagrees_with_its_input(arch):
    text = (WF / f"windows-prebuild-r0prime{arch}.yml").read_text(encoding="utf-8")
    assert ('release_state.py record-state --about out/state/deploy/launcher/src-tauri/licenses/about.json '
            '--expect "${REDEVOPS_RELEASE_STATE:-private-candidate}"') in text
    assert text.index("record-state --about out/state") < text.index("windows_prebuild_manifest.py build")


def test_the_signing_script_runs_the_distribution_checks_in_that_mode():
    common = (ROOT / "packaging" / "signing" / "signing-common.sh").read_text(encoding="utf-8")
    win = (ROOT / "packaging" / "signing" / "sign_windows_r0prime_v3.sh").read_text(encoding="utf-8")
    assert '--platform "$platform" --distribution --about-slots' in common and "--expect-commit \"$commit\" --distribution" in common
    assert 'case "$S_distribution:$DISTRIBUTION" in yes:1|no:0)' in win                  # the scope and the flag must agree
    assert 'echo "distribution:    gate enforced (--distribution) and passed"' in win
    assert RS._PLATFORM_SIGNING["windows"].search(WIN_EV.encode()) and not RS._PLATFORM_SIGNING["macos"].search(WIN_EV.encode())
    mac = (ROOT / "packaging" / "signing" / "sign_and_notarize_r0prime_macos_v3.sh").read_text(encoding="utf-8")
    assert 'ev "distribution gate: enforced (--distribution) and passed"' in mac
    assert RS._PLATFORM_SIGNING["macos"].search(MAC_EV.encode()) and not RS._PLATFORM_SIGNING["windows"].search(MAC_EV.encode())


@pytest.mark.parametrize("installer,evidence,ok", [
    ("App_aarch64.dmg", MAC_EV, True), ("App_aarch64.dmg", WIN_EV, False),
    ("App_x64_en-US.msi", WIN_EV, True), ("App_x64_en-US.msi", MAC_EV, False),
    ("App_x64-setup.exe", WIN_EV, True), ("App.pkg", WIN_EV, False),
])
def test_signing_evidence_counts_only_for_its_own_platform(tmp_path, monkeypatch, installer, evidence, ok):
    monkeypatch.setattr(RS, "state_of", lambda path: "release-candidate")
    f = tmp_path / installer
    f.write_bytes(b"x")
    ev = tmp_path / "EVIDENCE.txt"
    ev.write_text(evidence)
    assert (RS.main(["check", "--channel", "github-prerelease", str(f), str(ev)]) == 0) is ok
    assert bool(RS.platform_evidence_problems([installer], [evidence.encode()])) is not ok


def test_a_windows_evidence_file_never_stages_a_dmg_by_hand(tmp_path):
    dmg = tmp_path / "App_aarch64.dmg"
    dmg.write_bytes(b"not a dmg")
    ev = tmp_path / "EVIDENCE.txt"
    ev.write_text(WIN_EV)
    q = _stage(tmp_path, "--channel", "github-prerelease", str(dmg), f"EVIDENCE-windows.txt={ev}")
    assert q.returncode == 3 and "no macos signing evidence" in q.stdout, q.stdout + q.stderr


def test_an_installer_staged_under_another_signed_name_needs_the_evidence_of_both_platforms(tmp_path):
    # review (D5): the platform is taken from the staged name AND the source name, so App.exe=<a dmg> is not staged with Windows evidence alone
    dmg = tmp_path / "Real_aarch64.dmg"
    dmg.write_bytes(b"not opened here")
    ev = tmp_path / "EVIDENCE-windows.txt"
    ev.write_text("distribution:    gate enforced (--distribution) and passed\n")
    q = _stage(tmp_path, "--channel", "github-prerelease", f"App_x64-setup.exe={dmg}", str(ev))
    assert q.returncode != 0 and "nothing was staged" in q.stdout, q.stdout + q.stderr
    assert "no macos signing evidence" in q.stdout and "no windows signing evidence" not in q.stdout, q.stdout
