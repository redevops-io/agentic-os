"""Fixes from rehearsal run 52288729574 (desktop-candidate-acceptance, the seven variants and Windows arm64).

1. The MSI upgrade jobs that sat in "Upgrade with approvals decided and waiting" until the job's timeout and left no log: every tool the upgrade
   probe runs has a bounded wait and its output in files (a pipe a left-over child holds open can no longer hold the probe), a run that is out
   of time fails with its evidence, a hang is never recorded as the installer's answer, and a watchdog ends the whole run inside the step's
   timeout. The app's own processes left running before an install are recorded (a product finding, not cleaned up).
2. The model-claims browser check that could not read "From this app, at 04:27:02 UTC-08:00: ..." (a zone label with a colon).
3. The Windows launcher window that could not get a WebDriver session on windows-11-arm: the failure keeps its FAIL and now carries why.
Local and static: no installer runs here."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ACC = ROOT / "packaging" / "acceptance"
sys.path.insert(0, str(ACC))
import data_probe as dp  # noqa: E402
import upgrade_probe as probe  # noqa: E402

PY = sys.executable


# ── 1. the upgrade probe ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_tool_that_does_not_end_fails_within_its_bound_with_evidence_and_is_ended(tmp_path):
    inst = probe.Installer("msi", str(tmp_path))
    t0 = time.monotonic()
    with pytest.raises(probe.Hung, match="did not end within 2 s") as e:
        inst.run(PY, "-c", "import time; time.sleep(60)", timeout=2)
    assert time.monotonic() - t0 < 20
    assert "--- processes:" in str(e.value)


def test_a_child_left_running_by_the_tool_cannot_hold_the_wait(tmp_path):
    # with a pipe (capture_output), the wait lasted until the grandchild ended: here the tool ends at once and its output is still read
    code = "import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); print(p.pid)"
    inst = probe.Installer("msi", str(tmp_path))
    t0 = time.monotonic()
    r = inst.run(PY, "-c", code, timeout=25)
    took = time.monotonic() - t0
    try:
        os.kill(int(r.stdout.strip()), 9)
    except (OSError, ValueError):
        pass
    assert took < 10, took


def test_a_failed_tool_says_why_with_the_end_of_the_msiexec_log(tmp_path):
    log = tmp_path / "msiexec-1.log"
    log.write_bytes("\ufeffAction start: InstallFiles\nMSI (s): Product: Agentic Apps -- Installation failed.\n".encode("utf-16-le"))
    inst = probe.Installer("msi", str(tmp_path))
    with pytest.raises(RuntimeError, match="Installation failed") as e:
        inst.run(PY, "-c", "import sys; print('out'); sys.exit(3)", timeout=20, log=str(log))
    assert not isinstance(e.value, probe.Hung) and "exited 3" in str(e.value)
    assert inst.run(PY, "-c", "print('fine')", timeout=20).stdout.strip() == "fine"


def test_every_msiexec_run_is_quiet_logged_and_bounded(tmp_path, monkeypatch):
    seen = []
    inst = probe.Installer("msi", str(tmp_path))
    monkeypatch.setattr(inst, "run", lambda *cmd, **kw: seen.append((cmd, kw)))
    inst.msiexec("/i", "x.msi")
    inst.msiexec("/x", "x.msi")
    for cmd, kw in seen:
        assert cmd[0] == "msiexec" and "/qn" in cmd and "/norestart" in cmd and "/l*v" in cmd
        assert kw["timeout"] == probe.INSTALLER_TIMEOUT_S <= 300 and kw["log"] == cmd[cmd.index("/l*v") + 1]
    text = (ACC / "upgrade_probe.py").read_text(encoding="utf-8")
    assert "subprocess.run(list(cmd), capture_output=True" not in text
    assert re.search(r'self\.msiexec\("/i", path\)', text) and re.search(r'self\.msiexec\("/x", ', text)
    assert 'self.run(path, "/S", timeout=INSTALLER_TIMEOUT_S)' in text


def test_a_hang_is_never_recorded_as_the_installers_answer_to_a_downgrade():
    text = (ACC / "upgrade_probe.py").read_text(encoding="utf-8")
    i = text.index('observe("downgrade: the installer accepts installing the previous version over the candidate", True)')
    tail = text[i:i + 400]
    assert tail.index("except Hung:") < tail.index("except Exception as e:") and "raise" in tail[tail.index("except Hung:"):tail.index("except Exception as e:")]


def test_the_watchdog_ends_the_run_with_its_evidence_and_a_result(tmp_path):
    out = tmp_path / "result.json"
    script = (f"import sys, time, argparse; sys.path.insert(0, {str(ACC)!r}); import upgrade_probe as p\n"
              f"a = argparse.Namespace(out={str(out)!r}, kind='msi', previous='old.msi', candidate='new.msi')\n"
              "p.check('a first check', True)\np.watchdog(1.5, a)\ntime.sleep(60)\n")
    t0 = time.monotonic()
    r = subprocess.run([PY, "-c", script], capture_output=True, text=True, timeout=50)
    assert time.monotonic() - t0 < 40 and r.returncode == 1
    assert "WATCHDOG" in r.stdout and "Thread" in r.stdout + r.stderr
    doc = json.loads(out.read_text())
    assert doc["summary"] == {"pass": 1, "fail": 1} and doc["results"][-1]["check"] == "the run ended within its deadline"


def test_the_workflow_gives_the_run_a_deadline_inside_the_steps_timeout():
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "desktop-candidate-acceptance.yml").read_text(encoding="utf-8"))["jobs"]
    step = next(s for s in jobs["upgrade"]["steps"] if "upgrade_probe.py" in str(s.get("run")))
    deadline = float(re.search(r"--deadline-minutes (\d+(?:\.\d+)?)", step["run"]).group(1))
    assert deadline + 3 <= step["timeout-minutes"]
    assert jobs["arm64-upgrade"]["steps"] == jobs["upgrade"]["steps"]
    assert probe.INSTALLER_TIMEOUT_S * 3 < deadline * 60                      # a run that must give up on one installer still reports in time


def test_the_apps_processes_left_before_an_install_are_recorded_not_ended(monkeypatch, tmp_path):
    inst = probe.Installer("msi", str(tmp_path))
    inst.side = str(tmp_path / "app" / "redevops-sidecar.exe")
    monkeypatch.setattr(probe, "app_processes", lambda d: ["4242 1 " + d + "\\redevops-sidecar.exe"])
    before = len(probe.OBSERVATIONS)
    inst.still_running("installing x.msi")
    got = probe.OBSERVATIONS[before:]
    assert got and got[0]["observation"] == "processes of the installed app still running before installing x.msi" and "4242" in got[0]["value"][0]
    assert "taskkill" not in (ACC / "upgrade_probe.py").read_text(encoding="utf-8").split("def still_running")[1].split("def ")[0]


def test_the_session_wait_is_bounded_in_all(tmp_path, monkeypatch):
    sidecar = tmp_path / "sidecar"
    sidecar.write_text("#!/bin/sh\necho '#lc=" + "a" * 43 + "'\nsleep 60\n")
    sidecar.chmod(0o755)
    if os.name == "nt":
        pytest.skip("a shell script stands in for the sidecar")

    def never(url, timeout=60, **kw):
        time.sleep(min(timeout, 0.5))
        raise OSError("timed out")
    monkeypatch.setattr(dp, "request", never)
    monkeypatch.setattr(dp, "SESSION_WAIT_S", 2.0)
    app = dp.App(str(sidecar), str(tmp_path / "home"))
    t0 = time.monotonic()
    with pytest.raises(SystemExit, match="no session"):
        app.start()
    took = time.monotonic() - t0
    app.proc.kill()
    assert took < 10, took


# ── 2. the time label the app writes at the person's own clock ───────────────────────────────────────────────────────────────────────

def _mjs():
    return (ACC / "model_claims_ui.mjs").read_text(encoding="utf-8")


def test_the_browser_check_reads_every_time_label_the_app_writes():
    m = re.search(r"const TIME_LABEL = String\.raw`([^`]*)`;", _mjs())
    assert m, "TIME_LABEL is gone"
    label = m.group(1)
    py = re.search(r'TIME = re\.compile\(r"From this app, at (.*)\(\?=:\)"\)', (ACC / "model_claims.py").read_text(encoding="utf-8")).group(1)
    assert label == py                                                       # one pattern for the API check and the browser check
    rx = re.compile("^From this app, at " + label + ": 1 approval is waiting for you\\.")
    for clock in ("04:27:02 UTC-08:00", "10:00:00 UTC+05:30", "10:00:00 UTC", "10:00:00 IST", "10:00:00"):
        assert rx.match(f"From this app, at {clock}: 1 approval is waiting for you."), clock
    assert not rx.match("From this app, at 04:27:02 UTC-08:00: Nothing. 1 approval is waiting for you.")
    assert "[^:]*" not in _mjs()                                             # the pattern that could not read UTC-08:00
    assert _mjs().count("fromApp('") >= 2 and "new RegExp(TIME_LABEL + '(?=:)', 'g')" in _mjs()


def test_the_browser_check_runs_its_time_label_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed here")
    label = re.search(r"const TIME_LABEL = String\.raw`([^`]*)`;", _mjs()).group(0)
    code = (label + "\nconst fromApp = (rest) => new RegExp('^From this app, at ' + TIME_LABEL + ': ' + rest);\n"
            "const ok = ['04:27:02 UTC-08:00', '10:00:00 IST', '10:00:00'].every((c) => fromApp('nothing is waiting for you in Approvals\\\\.').test("
            "'From this app, at ' + c + ': nothing is waiting for you in Approvals.'));\nprocess.exit(ok ? 0 : 1);\n")
    assert subprocess.run([node, "-e", code], capture_output=True, timeout=30).returncode == 0
    assert subprocess.run([node, "--check", str(ACC / "model_claims_ui.mjs")], capture_output=True, timeout=30).returncode == 0


# ── 3. the launcher window on Windows: the failure keeps its FAIL and says why ──────────────────────────────────────────────────────

def test_a_windows_session_that_cannot_be_made_stays_a_failure_and_carries_its_evidence():
    text = (ACC / "launcher_gui.py").read_text(encoding="utf-8")
    tail = text[text.index('check("the launcher window opens with its controls", t_window)'):]
    block = tail[:tail.index("td.kill(); finish()")]
    assert 'if sys.platform == "win32":' in block and "windows_session_diagnosis()" in block and 'r_["diagnosis"] = diagnosis' in block
    assert "UNSUPPORTED" not in block and "NotTested" not in block                # never turned into "not supported"
    diag = text[text.index("def windows_session_diagnosis"):text.index('check("the launcher window opens with its controls", t_window)')]
    for needed in ("--verbose", "--log-path", '"browserName": "webview2"', '"ms:edgeOptions"', "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "/json/version",
                   "launcher.lock", "exit_code_within_60s", "Get-WinEvent", "_pe_machine"):
        assert needed in diag, needed
