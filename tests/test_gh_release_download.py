"""packaging/acceptance/gh_release_download.sh: a GitHub server error (HTTP 5xx) is retried, every other answer is not. The job that failed
(published-artifacts acceptance 46734990422, NSIS) stopped on "HTTP 500" for an asset that exists."""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "packaging" / "acceptance" / "gh_release_download.sh"
WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "published-artifacts-acceptance.yml"


def run(tmp_path, answers):
    """A fake gh that answers with the listed (status, text) in turn and counts its calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter = tmp_path / "calls"
    counter.write_text("0")
    script = ["#!/bin/sh", f'n=$(cat "{counter}"); n=$((n+1)); echo $n > "{counter}"; echo "$@" >> "{tmp_path}/args"', 'case $n in']
    for i, (status, text) in enumerate(answers, 1):
        script.append(f"  {i}) echo '{text}' >&2; exit {status} ;;")
    script.append(f"  *) echo '{answers[-1][1]}' >&2; exit {answers[-1][0]} ;;")
    script.append("esac")
    gh = bin_dir / "gh"
    gh.write_text("\n".join(script) + "\n")
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "GH_DOWNLOAD_PAUSE": "0", "GH_DOWNLOAD_TRIES": "3"}
    p = subprocess.run(["bash", str(SCRIPT), "tag", "-p", "x"], capture_output=True, text=True, env=env, timeout=60)
    return p.returncode, int(counter.read_text())


SERVER = (1, "HTTP 500 (https://api.github.com/repos/o/r/releases/assets/1)")


def test_a_server_error_that_goes_away_is_retried_and_succeeds(tmp_path):
    assert run(tmp_path, [SERVER, SERVER, (0, "")]) == (0, 3)


def test_a_retry_overwrites_what_the_failed_try_left_behind(tmp_path):
    """The privacy job of #984 failed twice over: HTTP 500 on the second asset, then the retry died on 'already exists' for the first."""
    assert run(tmp_path, [SERVER, (0, "")]) == (0, 2)
    first, second = (tmp_path / "args").read_text().splitlines()
    assert "--clobber" not in first and second.endswith("--clobber")


def test_a_server_error_that_stays_is_status_75_not_a_finding_about_the_release(tmp_path):
    assert run(tmp_path, [SERVER]) == (75, 3)


@pytest.mark.parametrize("answer", [(1, "HTTP 404 (https://api.github.com/x)"), (1, "HTTP 403: API rate limit exceeded"), (1, "HTTP 401: Bad credentials"),
                                    (1, "no assets match the file pattern")])
def test_every_other_answer_fails_at_once_without_a_retry(tmp_path, answer):
    code, calls = run(tmp_path, [answer])
    assert (code, calls) == (1, 1)


def test_the_acceptance_workflow_uses_the_retrying_downloader_everywhere():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "gh release download" not in text
    assert text.count("gh_release_download.sh") == 4 and 'if [ "$rc" -eq 75 ]' in text
