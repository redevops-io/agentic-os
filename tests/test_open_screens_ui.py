"""Screens that stay open follow what waits, and every link to an approval lands on that approval, in a real browser.

The run itself is ``packaging/acceptance/open_screens_ui.mjs``; desktop-candidate-acceptance.yml runs the same script against the installed candidate.

The wiring test always runs. The browser test is opt-in like the other browser tests: ``RDO_BROWSER_TESTS=1``, ``node`` and Playwright resolvable from ``$PW_ROOT``, the browser
installed. From a checkout it exercises the UI vendored in ``agentic_os/projects_ui`` (the pinned one), or the build named by ``AA_UI_DIR``. It FAILS on a UI that reads a
screen only when the screen opens (the Projects UI up to 0.5.4)."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "packaging" / "acceptance" / "open_screens_ui.mjs"
WORKFLOW = REPO / ".github" / "workflows" / "desktop-candidate-acceptance.yml"
PW = os.environ.get("PW_ROOT", "")
ready = os.environ.get("RDO_BROWSER_TESTS") == "1" and shutil.which("node") and PW and (Path(PW) / "node_modules").is_dir()


def test_the_candidate_workflow_runs_it_against_the_installed_ui():
    wf = WORKFLOW.read_text(encoding="utf-8")
    command = 'run: node packaging/acceptance/open_screens_ui.mjs "$SIDECAR" open_screens_ui_result.json open-screens-evidence'
    assert command in wf
    assert wf.index(command) > wf.index('packaging/acceptance/pending_ui.mjs "$SIDECAR"')
    assert 'run: node packaging/acceptance/failure_states_ui.mjs "$SIDECAR" failure_states_ui_result.json failure-states-evidence' in wf
    assert "failure_states_ui_result.json" in wf
    assert "AA_BROWSER: webkit" in wf and "npx playwright install chromium webkit" in wf
    assert 'run: node packaging/acceptance/approval_records_ui.mjs "$SIDECAR" approval_records_ui_result.json approval-records-evidence' in wf
    assert 'run: node packaging/acceptance/capture_ui.mjs "$SIDECAR" capture_ui_result.json capture-evidence' in wf
    assert 'approval_records_ui.mjs "$SIDECAR" approval_records_ui_webkit_result.json approval-records-webkit-evidence' in wf
    for evidence in ("open_screens_ui_result.json", "open_screens_ui_webkit_result.json", "open-screens-evidence/*.png"):
        assert evidence in wf
    # a candidate's evidence is about the UI inside the installer: nothing in the workflow may serve another one
    assert not [line for line in wf.splitlines() if ("AA_UI_DIR" in line or "PROJECTS_UI_DIR" in line) and not line.lstrip().startswith("#")]


@pytest.mark.parametrize("script", ["pending_ui.mjs", "open_screens_ui.mjs", "failure_states_ui.mjs", "approval_records_ui.mjs", "capture_ui.mjs"])
def test_no_step_passes_because_time_went_by(script):
    """A fixed pause is only ever the interval of a loop that polls a condition with a limit: no step pauses and then judges."""
    source = (REPO / "packaging" / "acceptance" / script).read_text(encoding="utf-8")
    assert "networkidle'); await" not in source
    pauses = [line.strip() for line in source.splitlines() if "waitForTimeout(" in line]
    assert all("poll interval" in line for line in pauses), pauses
    assert "const BOUND_S = 10;" in (REPO / "packaging" / "acceptance" / "open_screens_ui.mjs").read_text(encoding="utf-8")


def test_the_script_never_navigates_a_screen_it_holds_open():
    """The fault this run exists for was missed because the older script navigated into a screen before reading it."""
    source = SCRIPT.read_text(encoding="utf-8")
    readers = source[source.index("const screens = {"):source.index("const open = {};")]
    for verb in (".goto(", ".reload(", ".click(", "location.hash =", "nav("):
        assert verb not in readers.replace("nav(p, name)", ""), f"a reader of an open screen uses {verb!r}"
    assert "no screen was reloaded or moved during the whole run" in source


@pytest.mark.skipif(not ready, reason="browser tests are opt-in: RDO_BROWSER_TESTS=1, node and Playwright in $PW_ROOT")
def test_open_screens_follow_what_waits_in_a_real_browser(tmp_path):
    wrapper = tmp_path / "sidecar.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{REPO / "packaging" / "sidecar_main.py"}" "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    out = tmp_path / "result.json"
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "PW_ROOT", "SYSTEMROOT", "AA_BROWSER", "AA_UI_DIR")}
    env["PYTHONPATH"] = str(REPO)
    done = subprocess.run(["node", str(SCRIPT), str(wrapper), str(out), str(tmp_path / "evidence")], env=env, capture_output=True, text=True, timeout=2400)
    result = json.loads(out.read_text()) if out.exists() else {"results": [], "failed": 99}
    failed = [r for r in result["results"] if r["status"] != "PASS"]
    assert done.returncode == 0 and not failed and result["passed"] >= 200, (failed[:8], done.stdout[-1500:], done.stderr[-500:])


def test_pending_ui_says_what_it_proves_and_which_ui_it_ran_against():
    """pending_ui.mjs reads every screen after navigating into it: no name or comment may call that "without a reload", it records its UI, and it swallows no press."""
    source = (REPO / "packaging" / "acceptance" / "pending_ui.mjs").read_text(encoding="utf-8")
    assert "without a reload" not in source
    assert "proves nothing about a screen that is LEFT OPEN" in source
    assert "ui, results, lags, evidence" in source and "ui = { override: !!process.env.AA_UI_DIR, assets: [] }" in source
    assert ".click().catch(() => { })" not in source and "click({ timeout: SETTLE_LIMIT_MS }).catch" not in source
    assert "did not settle" in source and "gave no answer" in source and "was still offered" in source


def test_the_damaged_record_run_damages_real_files_and_reads_the_apps_own_answers():
    source = (REPO / "packaging" / "acceptance" / "approval_records_ui.mjs").read_text(encoding="utf-8")
    for needed in ("events.jsonl", "requests.sqlite", "cannot_tell", "decision-words", "unconfirmed", "refused", "authoritative === false"):
        assert needed in source, needed
    assert source.count(".route(") == 1 and "p.route('**/api/approvals/**/decision'" in source     # the one interception only moves the damage to the moment of the press
    assert "fulfill(" not in source                                                                  # no answer is made up


def test_the_damaged_record_run_deletes_the_ledger_with_and_without_its_checkpoint_and_requires_that_neither_is_made_again():
    """The deleted ledger (dropped when the run switched to cutting it short, so that Windows would allow the damage) is back: deleted for real, tried again for a
    few seconds while the service has it open, a failure when it never goes; a decision and a new proposal are asked of the app while it is gone."""
    source = (REPO / "packaging" / "acceptance" / "approval_records_ui.mjs").read_text(encoding="utf-8")
    assert "fs.unlinkSync(x)" in source and "alsoCheckpoint ? [f, f + '.anchor'] : [f]" in source
    assert "missingLedger('R8', false)" in source and "missingLedger('R9', true)" in source
    assert "could not delete" in source and "the check would prove nothing" in source          # never a skipped check
    assert "madeAgain(deleted)" in source and "/decision`, { decision: 'reject'" in source and "apps.request_install/invoke" in source
    assert "Nothing is waiting|Nothing needs you" in source
    fi = (REPO / "packaging" / "acceptance" / "fault_injection_main.py").read_text(encoding="utf-8")
    assert 'fault == "ledger-unwatched"' in fi and "_stores.live_problem = _blind" in fi


def test_every_fault_injection_control_is_listed_and_implemented():
    """The controls that show the gates FAIL on a defect (fault_injection.py): each one in the header is run, and each says which gate it expects to fail."""
    source = (REPO / "packaging" / "acceptance" / "fault_injection.py").read_text(encoding="utf-8")
    start = source.index('"""')
    header = source[start:source.index('"""', start + 3)]
    listed = sorted(set(__import__("re").findall(r"^  (FI-\d+)\b", header, __import__("re").M)))
    assert listed == sorted("FI-%d" % n for n in range(1, 12)), listed
    for cid in listed:
        assert 'want("%s")' % cid in source, cid
    assert "no-timers" in source and "nav-dead" in source and "dashboards-dead" in source and "/assets/fault" in source        # served as files: the page's policy refuses inline scripts
    assert "inline" not in source.replace("not an inline element", "")
    assert (REPO / "packaging" / "acceptance" / "fault_injection_main.py").is_file()


def test_the_capture_run_damages_the_real_file_and_says_what_it_proves():
    source = (REPO / "packaging" / "acceptance" / "capture_ui.mjs").read_text(encoding="utf-8")
    for needed in ("capture.db", "Reminder status unavailable — saved notes could not be read.", "capture_unavailable", "ftruncateSync", "C1 ", "C1b ", "C2 ", "C3 ", "C4 ", "C5 ", "first_answers", "captures-loading", "slow-intake"):
        assert needed in source, needed
    assert "waitForTimeout" not in source and "fulfill(" not in source and ".route(" not in source           # no fixed pause, and no answer is made up or intercepted
