"""packaging/acceptance/gh_release_download.sh: a GitHub server error (HTTP 5xx) is retried, every other answer is not, and NO file is accepted until it is complete and verified
against the release API's size and sha256 digest. The job that failed (published-artifacts acceptance 46734990422, NSIS) stopped on "HTTP 500" for an asset that exists; the
privacy job of #984 then showed a retry dying on a file the first try had left behind."""
from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "packaging" / "acceptance" / "gh_release_download.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "published-artifacts-acceptance.yml"

GOOD = b"the real content of the asset " * 50
FAKE_GH = """#!/usr/bin/env python3
import hashlib, json, os, sys
st = json.load(open(os.environ["FAKE_STATE"]))
args = sys.argv[1:]
log = open(os.environ["FAKE_LOG"], "a"); log.write(" ".join(args) + "\\n"); log.close()
if args[:1] == ["api"]:
    if st.get("api_error"):
        sys.stderr.write(st["api_error"] + "\\n"); sys.exit(1)
    asset = {"name": st["name"], "size": len(st["good"].encode("latin-1"))}
    if not st.get("no_digest"):
        asset["digest"] = "sha256:" + hashlib.sha256(st["good"].encode("latin-1")).hexdigest()
    print(json.dumps({"assets": [asset]})); sys.exit(0)
n = st["calls"] = st.get("calls", 0) + 1
json.dump(st, open(os.environ["FAKE_STATE"], "w"))
script = st["script"]
step = script[min(n, len(script)) - 1]
d = args[args.index("-D") + 1] if "-D" in args else "."
if step["do"] == "error":
    if step.get("leave") is not None:
        open(os.path.join(d, st["name"]), "wb").write(step["leave"].encode("latin-1"))
    sys.stderr.write(step["text"] + "\\n"); sys.exit(step.get("rc", 1))
path = os.path.join(d, st["name"])
if os.path.exists(path) and "--clobber" not in args:
    sys.stderr.write(path + " already exists (use `--clobber` to overwrite file or `--skip-existing` to skip file)\\n"); sys.exit(1)
open(path, "wb").write(step["content"].encode("latin-1")); sys.exit(0)
"""
SERVER = {"do": "error", "text": "HTTP 500 (https://api.github.com/repos/o/r/releases/assets/1)"}


def full() -> str:
    return GOOD.decode("latin-1")


def truncated() -> str:
    return full()[: len(full()) // 2]


def corrupted() -> str:
    s = full()
    return s[:10] + ("X" if s[10] != "X" else "Y") + s[11:]                       # the same size, other bytes


def run(tmp_path, script, *, no_digest=False, api_error=None, leftover=None, declare=None, tries=3):
    tmp_path.mkdir(exist_ok=True)
    bin_dir, work = tmp_path / "bin", tmp_path / "dl"
    bin_dir.mkdir()
    work.mkdir()
    state = {"name": "asset.bin", "good": full(), "script": script, "no_digest": no_digest, "api_error": api_error}
    (tmp_path / "state.json").write_text(json.dumps(state))
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    if leftover is not None:
        (work / "asset.bin").write_bytes(leftover.encode("latin-1"))
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_STATE": str(tmp_path / "state.json"), "FAKE_LOG": str(tmp_path / "log"), "GH_DOWNLOAD_PAUSE": "0", "GH_DOWNLOAD_TRIES": str(tries),
           "GITHUB_REPOSITORY": "o/r"}
    if declare:
        env["GH_DOWNLOAD_DIGEST_UNAVAILABLE_OK"] = declare
    p = subprocess.run(["bash", str(SCRIPT), "tag", "-D", str(work), "-p", "*.bin"], capture_output=True, text=True, env=env, timeout=120)
    calls = json.loads((tmp_path / "state.json").read_text()).get("calls", 0)
    left = (work / "asset.bin").read_bytes().decode("latin-1") if (work / "asset.bin").exists() else None
    return p.returncode, calls, left, p.stderr


def test_a_complete_download_is_verified_and_accepted(tmp_path):
    rc, calls, left, err = run(tmp_path, [{"do": "write", "content": full()}])
    assert (rc, calls, left) == (0, 1, full()) and "complete and verified" in err


def test_a_truncated_file_is_deleted_and_the_retry_that_succeeds_is_verified(tmp_path):
    rc, calls, left, err = run(tmp_path, [{"do": "write", "content": truncated()}, {"do": "write", "content": full()}])
    assert (rc, calls, left) == (0, 2, full()) and "bytes, the release says" in err


def test_a_truncated_file_every_time_is_status_76_and_nothing_is_left_to_read(tmp_path):
    rc, calls, left, err = run(tmp_path, [{"do": "write", "content": truncated()}])
    assert (rc, calls, left) == (76, 3, None) and "incomplete or wrong on every one of 3 tries" in err


def test_a_corrupted_file_with_the_right_size_is_caught_by_the_digest_and_deleted(tmp_path):
    assert len(corrupted()) == len(full()) and corrupted() != full()
    rc, calls, left, err = run(tmp_path / "a", [{"do": "write", "content": corrupted()}])
    assert (rc, left) == (76, None) and "the sha256 is not the release's" in err
    assert run(tmp_path / "b", [{"do": "write", "content": corrupted()}, {"do": "write", "content": full()}])[:3] == (0, 2, full())


def test_a_missing_digest_fails_at_once_without_a_retry_and_leaves_no_file(tmp_path):
    rc, calls, left, err = run(tmp_path, [{"do": "write", "content": full()}], no_digest=True)
    assert (rc, calls, left) == (77, 1, None) and "no sha256 digest" in err


def test_a_missing_digest_is_accepted_only_when_the_call_site_names_what_verifies_it_instead_and_the_size_still_has_to_match(tmp_path):
    rc, calls, left, _ = run(tmp_path / "a", [{"do": "write", "content": full()}], no_digest=True, declare="the release's own SHA256SUMS, checked by the next step")
    assert (rc, calls, left) == (0, 1, full())
    rc, calls, left, err = run(tmp_path / "b", [{"do": "write", "content": truncated()}], no_digest=True, declare="SHA256SUMS")
    assert (rc, left) == (76, None)


def test_a_partial_leftover_of_a_failed_try_is_deleted_and_the_retry_is_verified(tmp_path):
    assert run(tmp_path, [dict(SERVER, leave=truncated()), {"do": "write", "content": full()}])[:3] == (0, 2, full())


def test_a_partial_file_that_was_in_the_folder_before_is_never_accepted_as_it_is(tmp_path):
    assert run(tmp_path / "a", [SERVER, {"do": "write", "content": full()}], leftover=truncated())[:3:2] == (0, full())      # deleted after the failed first try, then rewritten whole
    rc, calls, left, _ = run(tmp_path / "b", [dict(SERVER, leave=truncated())], leftover=truncated())
    assert (rc, left) == (75, None)


def test_a_server_error_that_goes_away_is_retried(tmp_path):
    assert run(tmp_path, [SERVER, SERVER, {"do": "write", "content": full()}])[:3] == (0, 3, full())


def test_a_server_error_that_stays_is_status_75_not_a_finding_about_the_release(tmp_path):
    assert run(tmp_path, [SERVER])[:3] == (75, 3, None)


def test_a_retry_overwrites_what_the_failed_try_left_behind(tmp_path):
    rc, calls, left, _ = run(tmp_path, [SERVER, {"do": "write", "content": full()}])
    first, second = [l for l in (tmp_path / "log").read_text().splitlines() if l.startswith("release")]
    assert (rc, calls) == (0, 2) and "--clobber" not in first and second.endswith("--clobber")


@pytest.mark.parametrize("answer", ["HTTP 404 (https://api.github.com/x)", "HTTP 403: API rate limit exceeded", "HTTP 401: Bad credentials", "no assets match the file pattern"])
def test_every_other_answer_fails_at_once_without_a_retry(tmp_path, answer):
    rc, calls, left, _ = run(tmp_path, [{"do": "error", "text": answer}])
    assert (rc, calls) == (1, 1)


def test_the_release_api_failing_means_the_download_cannot_be_checked_and_is_not_accepted(tmp_path):
    rc, calls, left, err = run(tmp_path / "a", [{"do": "write", "content": full()}], api_error="HTTP 404 (https://api.github.com/repos/o/r/releases/tags/tag)")
    assert rc == 78 and "cannot read the release" in err
    assert run(tmp_path / "b", [{"do": "write", "content": full()}], api_error="HTTP 502 (https://api.github.com/x)", tries=2)[0] == 75


def test_the_acceptance_workflow_uses_the_verifying_downloader_at_all_four_sites_and_declares_no_exception():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "gh release download" not in text
    assert text.count("gh_release_download.sh") == 4 and 'if [ "$rc" -eq 75 ]' in text
    for other in (ROOT / ".github" / "workflows").glob("*.yml"):
        assert "GH_DOWNLOAD_DIGEST_UNAVAILABLE_OK" not in other.read_text(encoding="utf-8"), other.name      # verification is mandatory at every call site: none declares the digest unavailable


VERIFY = ROOT / "packaging" / "acceptance" / "gh_release_verify.py"
FAKE_GH_DRAFT = """#!/usr/bin/env python3
import json, os, sys
st = json.load(open(os.environ["FAKE_STATE"]))
args = sys.argv[1:]
if args[:1] == ["api"] and args[-1].startswith("repos/o/r/releases/tags/"):
    sys.stderr.write("gh: Not Found (HTTP 404)\\n"); sys.exit(1)
if args[:3] == ["api", "--paginate", "--slurp"] and args[-1] == "repos/o/r/releases?per_page=100":
    print(json.dumps(st["pages"])); sys.exit(0)
sys.stderr.write("unexpected: " + " ".join(args) + "\\n"); sys.exit(2)
"""


def verify_draft(tmp_path, releases):
    import hashlib
    bin_dir, work = tmp_path / "bin", tmp_path / "dl"
    bin_dir.mkdir(parents=True)
    work.mkdir()
    (work / "asset.bin").write_bytes(GOOD)
    digest = "sha256:" + hashlib.sha256(GOOD).hexdigest()
    pages = [[dict(r, assets=[{"name": "asset.bin", "size": len(GOOD), "digest": digest if r.get("good", True) else "sha256:" + "0" * 64}]) for r in releases]]
    (tmp_path / "state.json").write_text(json.dumps({"pages": pages}))
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH_DRAFT)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_STATE": str(tmp_path / "state.json")}
    p = subprocess.run([sys.executable, "-I", str(VERIFY), "--repo", "o/r", "--tag", "tag", "--dir", str(work)], capture_output=True, text=True, env=env, timeout=60)
    return p.returncode, (work / "asset.bin").exists(), p.stderr


def test_a_draft_release_is_verified_against_its_entry_in_the_release_list(tmp_path):
    """releases/tags/<tag> never returns a draft (release-publish's github-release channel keeps the release one until the owner publishes it), while gh release
    download finds it by its pending tag: the one draft of the tag in the release list is what the files are checked against."""
    draft = {"tag_name": "tag", "draft": True}
    assert verify_draft(tmp_path / "a", [draft, {"tag_name": "other", "draft": True}])[:2] == (0, True)
    rc, left, err = verify_draft(tmp_path / "b", [dict(draft, good=False)])
    assert (rc, left) == (76, False) and "the sha256 is not the release's" in err                     # a wrong file is deleted, as for a published release
    rc, left, err = verify_draft(tmp_path / "c", [draft, draft])
    assert rc == 78 and "2 draft releases" in err                                                     # which draft is meant is not certain
    rc, left, err = verify_draft(tmp_path / "d", [{"tag_name": "tag", "draft": False}])                # not a draft and not by tag: nothing to check against
    assert rc == 78 and "cannot read the release" in err
