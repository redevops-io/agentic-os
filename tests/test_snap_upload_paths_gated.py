"""Every path that can put a railsapps snap in front of the public is gated on the exact-version sources being published first (owner decision
2026-12-25: mandatory before every publicly distributed snap, experimental channels included, so retrospective backfills are no longer needed),
and the channel progression is candidate -> stable: the workflow uploads to candidate only, stable promotion is the owner's `snapcraft release`.

  * the repository holds exactly one Snap Store upload: snap-railsapps.yml's publish job (fresh build and from_run alike), and one listing-text push
    that uploads no revision (snap-railsapps-metadata.yml); any other `snapcraft upload/push/release/...`, publish action or store credential fails;
  * that upload has no channel input, uploads to the literal candidate, and runs only after the privacy gate, the release-state check and the source
    gate, uploading exactly the bytes the source gate wrote into source-gated.sha256 (the step script is run here against a fake snapcraft);
  * source_gate.py refuses a draft or foreign release, a private repository, and a source offer whose first-party address is not a public commit.
Offline; the GitHub API is a fake."""
from __future__ import annotations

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

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows"
COMMIT = "c" * 40
PIN = "d" * 40
REPO = "redevops-io/agentic-os"
TAG = "r0prime-v9.9.9"

#: a command that writes to the Snap Store (a revision, a channel, or the listing), in a shell line or an argv list
STORE_WRITE = re.compile(r"\bsnapcraft\b[\"',\s\[\]\\()]+(?:-{1,2}[\w-]+(?:=\S+)?[\"',\s\[\]\\()]+)*"
                         r"(upload-metadata|upload|push|release|promote|close|set-default-track)\b")
STORE_ACTION = re.compile(r"(snapcore|canonical)/action-publish|snapcraft-store", re.I)
UPLOAD = ("snap-railsapps.yml", "publish")
METADATA = ("snap-railsapps-metadata.yml", "push-metadata")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


G = _load("source_gate", ROOT / "scripts" / "release" / "source_gate.py")


def workflow(name: str) -> dict:
    return yaml.safe_load((WF / name).read_text(encoding="utf-8"))


def step_text(step: dict) -> str:
    return "\n".join([str(step.get("run", "")), str(step.get("uses", "")), json.dumps(step.get("with") or {})])


# ── every Store write in the repository ─────────────────────────────────────────────────────────────────────────────────────────────

def store_writes_in_workflows() -> list[tuple]:
    out = []
    for path in sorted(WF.glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for jname, job in (doc.get("jobs") or {}).items():
            if job.get("uses") and STORE_ACTION.search(str(job["uses"])):
                out.append((path.name, jname, "reusable", "action"))
            for i, step in enumerate(job.get("steps") or []):
                text = step_text(step)
                out += [(path.name, jname, i, m.group(1)) for m in STORE_WRITE.finditer(text)]
                if STORE_ACTION.search(text):
                    out.append((path.name, jname, i, "action"))
    return out


def test_the_only_store_writes_are_the_gated_upload_and_the_listing_text_push():
    writes = store_writes_in_workflows()
    assert sorted((w, j, v) for w, j, _i, v in writes) == [(*METADATA, "upload-metadata"), (*UPLOAD, "upload")], writes


def test_store_write_pattern_sees_through_options_continuations_and_argv_lists():
    for cmd in ('snapcraft upload "$f"', "snapcraft \\\n  upload x.snap", "snapcraft --verbose upload x", "snapcraft -v --quiet push x",
                '["snapcraft", "upload", path]', 'run("snapcraft", "release", "railsapps")', "snapcraft release railsapps 11 candidate"):
        assert STORE_WRITE.search(re.sub(r"\\\n\s*", " ", cmd)), cmd
    for cmd in ("snapcraft pack --destructive-mode", "sudo snap install snapcraft --classic", "snapcraft login"):
        assert not STORE_WRITE.search(cmd), cmd


def test_no_workflow_hands_all_secrets_to_another_workflow_or_dumps_them():
    for path in sorted(WF.glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"secrets:\s*inherit|toJSON\(\s*secrets\s*\)", text), path.name


def test_store_credentials_reach_only_the_upload_and_the_listing_push_steps():
    for path in sorted(WF.glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        if "SNAPCRAFT_STORE_CREDENTIALS" not in text:
            continue
        doc = yaml.safe_load(text)
        assert "SNAPCRAFT_STORE_CREDENTIALS" not in json.dumps(doc.get("env") or {}), path.name
        for jname, job in doc["jobs"].items():
            assert "SNAPCRAFT_STORE_CREDENTIALS" not in json.dumps(job.get("env") or {}), (path.name, jname)
            for step in job.get("steps") or []:
                if "SNAPCRAFT_STORE_CREDENTIALS" in json.dumps(step.get("env") or {}):
                    assert (path.name, jname) in (UPLOAD, METADATA), (path.name, jname)
                    assert STORE_WRITE.search(str(step.get("run", ""))), (path.name, jname, step.get("name"))
                elif "SNAPCRAFT_STORE_CREDENTIALS" in json.dumps(step):
                    # only the presence check reads the secret outside the env of the write itself
                    assert (path.name, jname) in (UPLOAD, METADATA) and 'if [ -z "${{ secrets.SNAPCRAFT_STORE_CREDENTIALS }}" ]' in step["run"], path.name


def tracked_files() -> list[Path]:
    try:
        names = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout.decode().split("\0")
        return [ROOT / n for n in names if n]
    except (OSError, subprocess.CalledProcessError):
        skip = {".git", "node_modules", ".venv", "__pycache__"}
        return [p for p in ROOT.rglob("*") if p.is_file() and not skip & set(p.relative_to(ROOT).parts)]


def test_no_script_or_tool_outside_the_workflows_writes_to_the_snap_store():
    """A script would be an upload path around the workflow's gates (docs say manual uploads are not allowed; this keeps the repository honest)."""
    hits = []
    for p in tracked_files():
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith((".github/workflows/", "tests/")) or p.suffix.lower() in (".md", ".txt", ".png", ".svg", ".jpg", ".ico", ".icns", ".tgz", ".gz",
                                                                                     ".zip", ".pdf", ".woff", ".woff2", ".ttf"):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        # whole-line comments say, they do not do; continuation lines are folded so a command split over lines is still one command
        code = "\n".join(line for line in text.splitlines() if not line.strip().startswith(("#", "//", "*", "<!--")))
        code = re.sub(r"\\\n\s*", " ", code)
        for m in list(STORE_WRITE.finditer(code)) + list(STORE_ACTION.finditer(code)):
            hits.append(f"{rel}: {code[max(0, m.start() - 40):m.end() + 40]!r}")
    assert hits == [], hits


# ── the one upload: no channel choice, candidate only, after every gate, exactly the gated bytes ───────────────────────────────────────

def publish_steps() -> list[dict]:
    return workflow(UPLOAD[0])["jobs"][UPLOAD[1]]["steps"]


def index_of(steps, needle: str) -> int:
    found = [i for i, s in enumerate(steps) if needle in step_text(s)]
    assert len(found) == 1, (needle, found)
    return found[0]


def test_the_workflow_has_no_channel_input_and_uploads_to_the_literal_candidate():
    doc = workflow(UPLOAD[0])
    inputs = doc[True if True in doc else "on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"tag", "confirm", "release_tag", "build_only", "from_run", "release_state"}, \
        "a new input could choose a channel: gate it here first"
    # release_state (owner decision S1) chooses what the snap says it is, never where it goes: candidate takes both
    assert inputs["release_state"]["type"] == "choice" and inputs["release_state"]["options"] == ["release-candidate", "release"]
    runs = "\n".join(str(s.get("run", "")) for j in doc["jobs"].values() for s in j.get("steps") or [])
    assert re.findall(r"--release[= ]\S*", runs) == ["--release=candidate"]
    # the snap-stable one is a label check of a release build (release_state.py), so the revision audited on candidate is promotable; no upload
    assert re.findall(r"--channel[= ]\S+", runs) == ["--channel snap-candidate", "--channel snap-stable", "--channel snap-candidate"]
    assert all(line.lstrip().startswith(("python3 -I packaging/release_state.py check --channel", "if [ \"$REDEVOPS_RELEASE_STATE\" = release ]"))
               for line in runs.splitlines() if "--channel" in line)
    assert "edge" not in runs.lower()
    assert "PUBLISH $TAG TO CANDIDATE DESPITE SNAP-D1" in runs and "TO EDGE" not in runs


def test_the_upload_runs_after_every_gate_in_one_job_for_both_a_fresh_build_and_from_run():
    steps = publish_steps()
    confirm = index_of(steps, 'PUBLISH $TAG TO CANDIDATE DESPITE SNAP-D1" ] ||')
    downloads = [i for i, s in enumerate(steps) if "download-artifact" in str(s.get("uses", ""))]
    privacy = index_of(steps, "privacy_scan.py scan")
    state = index_of(steps, "release_state.py check --channel snap-candidate snaps")
    gate = index_of(steps, "source_gate.py snap-sources-published")
    upload = index_of(steps, 'snapcraft upload "snaps/$name"')
    assert confirm == 0 and len(downloads) == 2 and max(downloads) < privacy < state < gate < upload
    for d in downloads:     # the fresh build and from_run share this job: either run's snaps land in snaps/ before every gate
        assert steps[d]["with"]["path"] == "snaps" and steps[d]["with"]["run-id"] == "${{ inputs.from_run || github.run_id }}"
    for i in (privacy, state, gate, upload):
        assert steps[i].get("if") == steps[upload].get("if") == "env.publish_skipped != '1'" and not steps[i].get("continue-on-error")
        assert "|| true" not in str(steps[i].get("run", ""))
    # nothing after the gate puts files into snaps/
    for s in steps[gate + 1:upload]:
        assert "snaps" not in json.dumps(s.get("with") or {}) and not re.search(r"\b(cp|mv|ln|curl|wget|gh)\b[^\n]*snaps", str(s.get("run", "")))
    call = steps[gate]["run"]
    for arg in ('--commit "$COMMIT"', '--repository "$GITHUB_REPOSITORY"', '--release-tag "$RELEASE_TAG"', '--gated-out "$RUNNER_TEMP/source-gated.sha256"'):
        assert arg in call, arg
    assert call.index('rm -f "$RUNNER_TEMP/source-gated.sha256"') < call.index("source_gate.py snap-sources-published")
    job = workflow(UPLOAD[0])["jobs"][UPLOAD[1]]
    assert job["environment"] == "release" and "inputs.build_only" in job["if"]


def run_upload_step(tmp_path: Path, scanned: str | None, gated: str | None, snaps: dict) -> tuple[subprocess.CompletedProcess, list[str]]:
    script = publish_steps()[index_of(publish_steps(), 'snapcraft upload "snaps/$name"')]["run"]
    work = tmp_path / "work"
    (work / "snaps").mkdir(parents=True)
    for n, b in snaps.items():
        (work / "snaps" / n).write_bytes(b)
    temp = tmp_path / "temp"
    temp.mkdir()
    if scanned is not None:
        (temp / "scanned.sha256").write_text(scanned)
    if gated is not None:
        (temp / "source-gated.sha256").write_text(gated)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "snapcraft.log"
    fake = bindir / "snapcraft"
    fake.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\n')
    fake.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin", "RUNNER_TEMP": str(temp)}
    r = subprocess.run(["bash", "-e", "-c", script], cwd=work, env=env, capture_output=True, text=True)
    return r, (log.read_text().splitlines() if log.exists() else [])


def sums(snaps: dict) -> str:
    import hashlib
    return "".join(f"{hashlib.sha256(b).hexdigest()}  {n}\n" for n, b in sorted(snaps.items()))


@pytest.mark.skipif(not shutil.which("sha256sum"), reason="sha256sum not installed")
def test_the_upload_step_uploads_exactly_the_source_gated_bytes_to_candidate(tmp_path):
    snaps = {"railsapps_9.9.9_amd64.snap": b"amd", "railsapps_9.9.9_arm64.snap": b"arm"}
    r, calls = run_upload_step(tmp_path / "ok", sums(snaps), sums(snaps), snaps)
    assert r.returncode == 0, r.stderr
    assert calls == ["upload snaps/railsapps_9.9.9_amd64.snap --release=candidate", "upload snaps/railsapps_9.9.9_arm64.snap --release=candidate"]
    for label, scanned, gated, have in (
        ("no gate output", sums(snaps), None, snaps),
        ("empty gate output", sums(snaps), "", snaps),
        ("gated other bytes", sums(snaps), sums({**snaps, "railsapps_9.9.9_arm64.snap": b"other"}), snaps),
        ("bytes changed after the gate", sums(snaps), sums(snaps), {**snaps, "railsapps_9.9.9_arm64.snap": b"swapped"}),
        ("an extra snap", sums(snaps), sums(snaps), {**snaps, "railsapps_9.9.9_riscv64.snap": b"extra"}),
    ):
        r, calls = run_upload_step(tmp_path / label.replace(" ", "-"), scanned, gated, have)
        assert r.returncode != 0 and calls == [], (label, r.stdout, r.stderr)


def test_the_build_job_checks_the_candidate_phrase_and_state():
    build = workflow(UPLOAD[0])["jobs"]["build"]
    runs = "\n".join(str(s.get("run", "")) for s in build["steps"])
    assert 'WANT="PUBLISH $TAG TO CANDIDATE DESPITE SNAP-D1"' in runs and "release_state.py check --channel snap-candidate ./*.snap" in runs


def test_the_listing_push_uploads_no_revision_and_reads_the_candidate_listing():
    steps = workflow(METADATA[0])["jobs"][METADATA[1]]["steps"]
    runs = "\n".join(str(s.get("run", "")) for s in steps)
    assert [m.group(1) for m in STORE_WRITE.finditer(runs)] == ["upload-metadata"]
    assert "snap download railsapps --channel=candidate" in runs and "--channel=edge" not in runs


# ── source_gate.py: the sources are where the snap says, and that place is public ─────────────────────────────────────────────────────

def offer(*pairs) -> str:
    rows = [f"| x | AGPL | {u} | - | - | `{c}` | `git clone {u} && git checkout {c}` |" for u, c in pairs]
    return "\n".join(["# Source code of Agentic Apps", *rows, f"1. `git clone https://github.com/{REPO} && git checkout {COMMIT}`", ""])


def release(**over) -> dict:
    return {"draft": False, "prerelease": True, "tag_name": TAG, "html_url": f"https://github.com/{REPO}/releases/tag/{TAG}", "assets": [{"name": "x"}],
            **over}


def fake_github(private=()):
    seen = []

    def get_json(url):
        seen.append(url)
        m = re.fullmatch(r"https://api\.github\.com/repos/([^/]+/[^/]+)", url)
        assert m, url
        return {"full_name": m.group(1), "private": m.group(1) in private}
    get_json.seen = seen
    return get_json


def fake_clone(have=None, unclonable=()):
    """clone_has as an anonymous clone would answer: `have` maps a clone address to the commits its branches and tags reach."""
    have = {f"https://github.com/{REPO}": {COMMIT}, "https://github.com/redevops-io/runtime-contracts.git": {PIN}} if have is None else have
    calls = []

    def clone_has(url, shas):
        calls.append((url, tuple(shas)))
        if url in unclonable:
            return {s: f"`git clone {url}` fails without credentials (Repository not found)" for s in shas}
        return {s: None if s in have.get(url, set()) else f"a plain clone of {url} does not contain commit {s}" for s in shas}
    clone_has.calls = calls
    return clone_has


GOOD = {"railsapps_9.9.9_amd64.snap": [offer((f"https://github.com/{REPO}", COMMIT), ("https://github.com/redevops-io/runtime-contracts.git", PIN))],
        "railsapps_9.9.9_arm64.snap": [offer((f"https://github.com/{REPO}", COMMIT), ("https://github.com/redevops-io/runtime-contracts.git", PIN))]}


def test_published_sources_at_public_addresses_pass_with_one_clone_per_address():
    gj, ch = fake_github(), fake_clone()
    assert G.public_source_problems(release(), REPO, TAG, COMMIT, GOOD, gj, ch) == []
    assert gj.seen == [f"https://api.github.com/repos/{REPO}"]
    assert sorted(ch.calls) == [(f"https://github.com/{REPO}", (COMMIT,)), ("https://github.com/redevops-io/runtime-contracts.git", (PIN,))]


@pytest.mark.parametrize("label,kw,text", [
    ("draft release", {"release": release(draft=True)}, "is a draft"),
    ("draft unknown", {"release": {k: v for k, v in release().items() if k != "draft"}}, "is a draft"),
    ("another repository's release", {"release": release(html_url=f"https://github.com/someone/else/releases/tag/{TAG}")}, "is not redevops-io/agentic-os's release"),
    ("another tag", {"release": release(tag_name="v0")}, "is not redevops-io/agentic-os's release"),
    ("private repository", {"gj": fake_github(private={REPO})}, "redevops-io/agentic-os is not a public GitHub repository"),
    ("API unreachable", {"gj": lambda url: (_ for _ in ()).throw(OSError("network down"))}, "could not be read as a public GitHub repository"),
    ("first-party repository not clonable", {"ch": fake_clone(unclonable={"https://github.com/redevops-io/runtime-contracts.git"})},
     "runtime-contracts.git` fails without credentials"),
    ("first-party commit only in a fork or deleted branch", {"ch": fake_clone(have={f"https://github.com/{REPO}": {COMMIT}})},
     f"does not contain commit {PIN}"),
    ("build commit not reachable", {"ch": fake_clone(have={"https://github.com/redevops-io/runtime-contracts.git": {PIN}})},
     f"does not contain commit {COMMIT}"),
    ("offer gives another commit", {"offers": {"a.snap": [offer().replace(COMMIT, PIN)]}, "ch": fake_clone(have={f"https://github.com/{REPO}": {PIN}})},
     "does not give `git clone https://github.com/redevops-io/agentic-os && git checkout"),
    ("not an https address", {"offers": {"a.snap": [offer(("git@github.com:redevops-io/x.git", PIN))]}}, "not a plain https address"),
    ("unpinned address", {"offers": {"a.snap": [offer(("https://github.com/redevops-io/runtime-contracts.git", "?"))]}}, "not a full commit id"),
    ("a clone spelled otherwise", {"offers": {"a.snap": [offer() + "`git clone --depth 1 https://github.com/redevops-io/x && git checkout " + PIN + "`\n"]}},
     "2 `git clone` instructions and only 1 read as"),
    ("snap could not be opened", {"offers": {"a.snap": None}}, "could not be opened"),
    ("snap has no offer", {"offers": {"a.snap": []}}, "no SOURCE-OFFER.md"),
])
def test_a_source_that_is_not_published_at_a_public_address_refuses_the_upload(label, kw, text):
    probs = G.public_source_problems(kw.get("release", release()), REPO, TAG, COMMIT, kw.get("offers", GOOD), kw.get("gj", fake_github()),
                                     kw.get("ch", fake_clone()))
    assert any(text in p for p in probs), (label, probs)


@pytest.mark.parametrize("repo,tag,commit,text", [
    ("not-a-repo", TAG, COMMIT, "is not owner/name"),
    (REPO, "bad tag", COMMIT, "letters, digits"),
    (REPO, TAG, "", "is not a full commit id"),
    (REPO, TAG, "abc", "is not a full commit id"),
])
def test_the_public_check_refuses_unusable_arguments(repo, tag, commit, text):
    assert any(text in p for p in G.public_source_problems(release(), repo, tag, commit, GOOD, fake_github(), fake_clone()))


@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_the_anonymous_clone_answers_for_the_commits_its_branches_and_tags_reach(tmp_path, monkeypatch):
    """The real clone_has against local repositories (file:// is refused by protocol.allow, so it is reached through a patched base): a commit on a
    branch is held, one left only on a deleted branch is not, and a repository that cannot be cloned fails every commit."""
    src = tmp_path / "src"
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    git = lambda *a: subprocess.run(["git", "-C", str(src), *a], env=env, check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], env=env, check=True)
    git("commit", "-q", "--allow-empty", "-m", "one")
    on_main = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "gone")
    git("commit", "-q", "--allow-empty", "-m", "two")
    gone = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    git("branch", "-q", "-D", "gone")
    real_run = subprocess.run

    def run(cmd, *a, **k):     # let this test's local file:// source through the https-only protocol rule
        cmd = [c.replace("protocol.allow=never", "protocol.allow=always") for c in cmd]
        return real_run(cmd, *a, **k)
    monkeypatch.setattr(G.subprocess, "run", run)
    got = G._anonymous_clone_has(src.as_uri(), [on_main, gone])
    assert got[on_main] is None and "does not contain commit" in got[gone]
    assert all("fails without credentials" in p for p in G._anonymous_clone_has((tmp_path / "absent").as_uri(), [on_main]).values())


def test_offer_texts_reads_every_licenses_folders_source_offer(tmp_path):
    from .test_release_source_gate import licenses, make_deb
    deb = make_deb(tmp_path / "app_amd64.deb", licenses())
    texts = G.offer_texts(deb)
    assert len(texts) == 1 and COMMIT in texts[0]
    junk = tmp_path / "junk.deb"
    junk.write_bytes(b"nope")
    assert G.offer_texts(junk) is None


def test_the_github_reader_talks_only_to_the_api_host():
    with pytest.raises(ValueError):
        G._github_json("https://example.org/repos/a/b")


# ── the command line the workflow runs ───────────────────────────────────────────────────────────────────────────────────────────────

def cli_case(tmp_path):
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    for a in ("amd64", "arm64"):
        (snaps / f"railsapps_9.9.9_{a}.snap").write_bytes(a.encode())
    (tmp_path / "release.json").write_text(json.dumps(release()))
    (tmp_path / "assets").mkdir()
    return ["snap-sources-published", "--release-json", str(tmp_path / "release.json"), "--snaps", str(snaps), "--assets-dir", str(tmp_path / "assets"),
            "--commit", COMMIT, "--repository", REPO, "--release-tag", TAG, "--gated-out", str(tmp_path / "gated.sha256")]


def test_the_command_writes_the_gated_list_only_when_every_check_passes(tmp_path, monkeypatch):
    argv = cli_case(tmp_path)
    seen = {}
    monkeypatch.setattr(G, "snap_sources_published", lambda rel, snaps, assets, commit, tools=None, **kw: seen.update(commit=commit, **kw) or ["NO SOURCE"])
    assert G._main(argv) == 1 and not (tmp_path / "gated.sha256").exists()
    assert seen == {"commit": COMMIT, "repository": REPO, "tag": TAG, "third_party_report": None}
    monkeypatch.setattr(G, "snap_sources_published", lambda *a, **k: [])
    assert G._main(argv) == 0
    import hashlib
    assert (tmp_path / "gated.sha256").read_text() == "".join(f"{hashlib.sha256(a.encode()).hexdigest()}  railsapps_9.9.9_{a}.snap\n" for a in ("amd64", "arm64"))


def test_the_command_refuses_snaps_that_change_while_checked(tmp_path, monkeypatch):
    argv = cli_case(tmp_path)

    def swap(rel, snaps, *a, **k):
        snaps[0].write_bytes(b"swapped")
        return []
    monkeypatch.setattr(G, "snap_sources_published", swap)
    (tmp_path / "gated.sha256").unlink(missing_ok=True)
    assert G._main(argv) == 1 and not (tmp_path / "gated.sha256").exists()


@pytest.mark.parametrize("drop", ["--commit", "--repository", "--release-tag"])
def test_the_command_cannot_be_run_without_the_public_address_arguments(tmp_path, drop):
    argv = cli_case(tmp_path)
    i = argv.index(drop)
    del argv[i:i + 2]
    with pytest.raises(SystemExit):
        G._main(argv)


# ── the rule is written down where the release owner reads it ────────────────────────────────────────────────────────────────────────

def test_the_release_docs_state_the_rule_and_the_progression():
    doc = (ROOT / "docs" / "release" / "SNAP_STORE.md").read_text(encoding="utf-8")
    assert "## Source availability before every upload" in doc
    for phrase in ("candidate -> stable", "Manual uploads are not allowed", "every channel", "tests/test_snap_upload_paths_gated.py",
                   "release/0.6.0"):
        assert phrase in doc, phrase
