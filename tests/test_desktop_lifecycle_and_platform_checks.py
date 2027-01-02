"""The owner's requirements of 2026-12-28 for the desktop 0.1.12 set (local and static: no installer runs here).

1. Time zones: the "From this app, at ..." label is read by one pattern everywhere, proven against every clock label the app can write (every IANA
   zone, every whole-quarter-hour offset, Windows' long zone names), UTC, positive and negative offsets; a verification run can set a zone per
   platform (an optional input, empty by default) without changing the default qualification.
2. The native arm64 start without WebDriver (native_start.py) and its Windows helpers.
3. The installer lifecycle with the app running and stopped (installer_lifecycle.py): exit codes and their meanings, the four scenarios, the
   running app started as a person starts it, and no mix of versions after an exit 0.
   native_start.py and installer_lifecycle.py are evidence scripts, run by a diagnostic workflow: the qualification workflow runs only the scripts
   that packaging/acceptance/required_gates.json names (owner-frozen), so they are not steps of it until the owner adds them there.
4. Upgrade integrity: settings and credentials kept and working, recorded in a before/after matrix (upgrade_probe.py).
5. GHCR: each installer's os and architecture read from its own bytes (installer_arch.py), recorded in the annotations and checked again on the
   read-back; one version everywhere (oci_desktop_artifact.py versions)."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ACC = ROOT / "packaging" / "acceptance"
REL = ROOT / "scripts" / "release"
for p in (str(ROOT), str(ACC), str(REL)):
    if p not in sys.path:
        sys.path.insert(0, p)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ia = _load("installer_arch", REL / "installer_arch.py")
oci = _load("oci_desktop_artifact", REL / "oci_desktop_artifact.py")
import upgrade_probe as up  # noqa: E402
import installer_lifecycle as lc  # noqa: E402
import native_start as ns  # noqa: E402
import win_native as wn  # noqa: E402

WF = ROOT / ".github" / "workflows"


# ── 1. time zones ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _patterns() -> dict:
    mjs = (ACC / "model_claims_ui.mjs").read_text(encoding="utf-8")
    label = re.search(r"const TIME_LABEL = String\.raw`([^`]*)`;", mjs).group(1)
    py = re.search(r'TIME = re\.compile\(r"From this app, at (.*)\(\?=:\)"\)', (ACC / "model_claims.py").read_text(encoding="utf-8")).group(1)
    fg = re.search(r'_CLOCK = re\.compile\(r"\\b(.*)\(\?=:\)"\)', (ACC / "functional_gate.py").read_text(encoding="utf-8")).group(1)
    gr = re.search(r'_CLOCK = re\.compile\(r"\\b(.*)\(\?=:\)"\)', (ACC / "gate_retention.py").read_text(encoding="utf-8")).group(1)
    return {"model_claims_ui.mjs": label, "model_claims.py": py, "functional_gate.py": fg.replace(r"\d{2}", r"\d\d"),
            "gate_retention.py": gr.replace(r"\d{2}", r"\d\d")}


def test_one_time_label_pattern_everywhere_the_label_is_read():
    pats = _patterns()
    assert len(set(pats.values())) == 1, pats
    assert "[^:]*" not in pats["model_claims_ui.mjs"]


def _app_clock():
    try:
        from agentic_os.projects import app_state
        from agentic_os import local_time
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"agentic_os is not importable here: {e}")
    return app_state, local_time


def _labels() -> list:
    """Every clock label the app's own formatter writes: every IANA zone in winter and summer, every quarter-hour offset from -14:00 to +14:00,
    and the process's local zone with the names Windows gives (letters and spaces: the offset is written then)."""
    import time as _t
    import zoneinfo
    app_state, local_time = _app_clock()
    out = set()
    for ts in (1767268800, 1782907200):                        # 2026-01-01 12:00 UTC, 2026-07-01 12:00 UTC
        for z in sorted(zoneinfo.available_timezones()):
            out.add(app_state._clock(ts, local_time.resolve(z)))
        for m in range(-14 * 60, 14 * 60 + 1, 15):
            out.add(app_state._clock(ts, local_time.resolve(None, m)))
    real = _t.localtime
    for name, off in (("Pacific Standard Time", -8 * 3600), ("India Standard Time", 19800), ("Coordinated Universal Time", 0), ("UTC", 0)):
        def fake(ts=None, name=name, off=off):
            return _t.struct_time((2026, 1, 1, 4, 27, 2, 3, 1, 0), {"tm_zone": name, "tm_gmtoff": off})
        try:
            app_state.time.localtime = fake
            out.add(app_state._clock(0, local_time.Zone(local_time.LOCAL, None)))
        finally:
            app_state.time.localtime = real
    return sorted(out)


def test_every_clock_label_the_app_writes_is_read_by_the_pattern_utc_positive_and_negative():
    label = _patterns()["model_claims.py"]
    rx = re.compile("^From this app, at " + label + ": nothing is waiting for you in Approvals\\.$")
    labels = _labels()
    bad = [x for x in labels if not rx.match(f"From this app, at {x}: nothing is waiting for you in Approvals.")]
    assert not bad, bad[:20]
    kinds = {"UTC": False, "positive offset": False, "negative offset": False, "abbreviation": False}
    for x in labels:
        tail = x[9:]
        kinds["UTC"] |= tail in ("UTC", "UTC+00:00")
        kinds["positive offset"] |= tail.startswith("UTC+") and tail != "UTC+00:00"
        kinds["negative offset"] |= tail.startswith("UTC-")
        kinds["abbreviation"] |= tail.isalpha() and tail != "UTC"
    assert all(kinds.values()), kinds
    for must in ("UTC-08:00", "UTC+05:30", "UTC+05:45", "UTC+00:00", "IST", "UTC"):
        assert any(x.endswith(" " + must) for x in labels), must


def test_the_named_labels_and_the_ones_that_must_not_match():
    rx = re.compile("^From this app, at " + _patterns()["model_claims.py"] + ": 1 approval is waiting for you\\.")
    for clock in ("12:00:00 UTC", "12:00:00 UTC+05:30", "12:00:00 UTC-08:00", "12:00:00 UTC+00:00", "12:00:00 UTC+14:00", "12:00:00 UTC-12:00",
                  "12:00:00 IST", "12:00:00 ChST", "12:00:00 AEDT", "12:00:00"):
        assert rx.match(f"From this app, at {clock}: 1 approval is waiting for you."), clock
    for wrong in ("12:00 UTC", "12:00:00 Pacific Standard Time", "12:00:00 UTC-8:00", "12:00:00 UTC: Nothing. 1 approval is waiting for you."):
        assert not rx.match(f"From this app, at {wrong}: 1 approval is waiting for you."), wrong


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_every_label_also_matches_in_node():
    labels = _labels()
    mjs = (ACC / "model_claims_ui.mjs").read_text(encoding="utf-8")
    decl = re.search(r"const TIME_LABEL = String\.raw`[^`]*`;", mjs).group(0)
    code = (decl + "\nconst fromApp = (rest) => new RegExp('^From this app, at ' + TIME_LABEL + ': ' + rest);\n"
            "const labels = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
            "const bad = labels.filter((c) => !fromApp('nothing is waiting for you in Approvals\\\\.').test('From this app, at ' + c + ': nothing is waiting for you in Approvals.'));\n"
            "console.log(JSON.stringify(bad)); process.exit(bad.length ? 1 : 0);\n")
    r = subprocess.run(["node", "-e", code], input=json.dumps(labels), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout[:600] + r.stderr[:600]


def test_the_browser_check_records_the_labels_it_saw():
    mjs = (ACC / "model_claims_ui.mjs").read_text(encoding="utf-8")
    assert "clock_labels_seen" in mjs and mjs.count("noteLabel(norm(") == 2


def _timezone_step():
    wf = yaml.safe_load((WF / "desktop-candidate-acceptance.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["candidate"]["steps"]
    ids = [s.get("id") for s in steps]
    return wf, steps, ids, steps[ids.index("timezone")]


def _run_timezone_step(tmp_path, spec: str, variant: str, runner_os: str = "Linux"):
    _, _, _, step = _timezone_step()
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    (shim / "python").unlink(missing_ok=True)
    (shim / "python").symlink_to(sys.executable)
    for tool in ("sudo", "tzutil"):              # a zone that would really be set is recorded, never applied, here
        (shim / tool).write_text("#!/bin/sh\necho \"$0 $*\" >> \"$CALLS\"\n")
        (shim / tool).chmod(0o755)
    env = {"PATH": f"{shim}:/usr/bin:/bin", "VERIFY_TZ": spec, "VARIANT": variant, "RUNNER_OS": runner_os, "RUNNER_TEMP": str(tmp_path),
           "GITHUB_ENV": str(tmp_path / "github_env"), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "CALLS": str(tmp_path / "calls")}
    r = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    return r, calls


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="the step runs in bash on the runners")
def test_a_verification_zone_is_set_per_platform_and_the_default_changes_nothing(tmp_path):
    r, calls = _run_timezone_step(tmp_path, "", "linux-amd64 (deb)")
    assert r.returncode == 0, r.stderr and calls == ""
    rec = json.loads((tmp_path / "zone.json").read_text())
    assert rec["requested"].startswith("(none") and "utc_offset_minutes" in rec
    assert "time zone of linux-amd64 (deb)" in (tmp_path / "summary").read_text()
    r, calls = _run_timezone_step(tmp_path, "windows-x64=Asia/Kolkata, linux-arm64=Asia/Kathmandu", "linux-amd64 (deb)")
    assert r.returncode == 0 and calls == "", "a zone for another platform changes nothing here"
    r, calls = _run_timezone_step(tmp_path, "linux-amd64=Asia/Kathmandu", "linux-amd64 (deb)")
    assert r.returncode == 0 and "timedatectl set-timezone Asia/Kathmandu" in calls
    assert json.loads((tmp_path / "zone.json").read_text())["requested"] == "Asia/Kathmandu"
    assert "TZ=Asia/Kathmandu" in (tmp_path / "github_env").read_text()
    (tmp_path / "calls").unlink()
    r, calls = _run_timezone_step(tmp_path, "windows-x64=Asia/Kolkata", "windows-x64 (msi)", "Windows")
    assert r.returncode == 0 and 'tzutil /s India Standard Time' in calls
    # Git Bash rewrites a lone "/s" into the path "S:/" (run 52310185305: "TZUTIL: Invalid command line parameter S:/.")
    assert re.search(r"MSYS_NO_PATHCONV=1 tzutil /s ", _timezone_step()[3]["run"])
    for bad in ("windows=Asia/Kolkata", "linux-amd64=../etc", "linux-amd64=Asia Kolkata;x"):
        r, calls = _run_timezone_step(tmp_path, bad, "linux-amd64 (deb)")
        assert r.returncode != 0, bad
    r, _ = _run_timezone_step(tmp_path, "windows-x64=Pacific/Chatham", "windows-x64 (msi)", "Windows")
    assert r.returncode != 0 and "no Windows zone is mapped" in r.stdout


def test_the_workflow_sets_a_zone_only_when_asked_and_records_it():
    wf, steps, ids, tz = _timezone_step()
    inp = wf[True]["workflow_dispatch"]["inputs"]["verify_timezones"]
    assert inp["default"] == "" and inp["required"] is False
    assert "inputs.verify_timezones" in tz["env"]["VERIFY_TZ"] and ids.index("timezone") < ids.index("download")
    assert "packaging/acceptance/" not in tz["run"], "setting the zone is machine set-up, not an acceptance script"
    upload = next(s for s in steps if "upload-artifact" in str(s.get("uses")))
    # never a file of the evidence: retention refuses a file no gate declares (run 52310185305: "declared evidence: zone.json")
    assert "zone.json" not in upload["with"]["path"] and 'os.environ["RUNNER_TEMP"], "zone.json"' in tz["run"]
    assert "time_zone:" in (ACC / "model_claims_ui.mjs").read_text(encoding="utf-8")


# ── 2. the native start, without WebDriver ─────────────────────────────────────────────────────────────────────────────────────────

def test_the_native_start_is_evidence_the_webdriver_gate_is_not_softened_and_every_check_is_named():
    wf_text = (WF / "desktop-candidate-acceptance.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(wf_text)
    steps = wf["jobs"]["candidate"]["steps"]
    ids = [s.get("id") for s in steps]
    assert "continue-on-error" not in steps[ids.index("launcher-windows")]
    # not a qualification step until the owner names it in required_gates.json (frozen): the workflow runs no unlisted script
    for script in ("native_start.py", "installer_lifecycle.py", "set_timezone.py"):
        assert script not in wf_text, script
    src = (ACC / "native_start.py").read_text(encoding="utf-8")
    helpers = (ACC / "win_native.py").read_text(encoding="utf-8")
    for must in ("ProcessMachineTypeInfo", "IsWow64Process2", "EnumWindows", "UI Automation", "/healthz", "WM_CLOSE", "tree_ports", "main_window"):
        assert must in src + helpers, must
    assert "UNSUPPORTED" not in src.split('"""', 2)[2]


def test_the_hostile_step_limit_is_12_minutes_on_windows_arm64_only_and_the_suite_is_unchanged():
    wf_text = (WF / "desktop-candidate-acceptance.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(wf_text)["jobs"]["candidate"]["steps"]
    hx = next(s for s in steps if s.get("id") == "hostile")
    # owner-approved calibration of the step's limit (diag 52335451456: 72/72 three times on windows-11-arm in 183-443 s, no hang)
    assert hx["timeout-minutes"] == "${{ matrix.arch == 'arm64' && 12 || 6 }}"
    assert hx["run"] == 'python packaging/acceptance/hostile_extraction.py --sidecar "$SIDECAR" --out hx-evidence'
    assert "continue-on-error" not in hx and "if" not in hx
    assert "52335451456" in wf_text
    # matrix.arch is set only on the two windows-arm64 variants: every other variant keeps 6 minutes
    wf = yaml.safe_load(wf_text)
    assert all("arch" not in v for v in wf["jobs"]["candidate"]["strategy"]["matrix"]["include"])
    assert {v["arch"] for v in wf["jobs"]["arm64-candidate"]["strategy"]["matrix"]["include"]} == {"arm64"}


def test_the_native_start_off_windows_is_a_failure_not_a_skip(tmp_path):
    if sys.platform == "win32":
        pytest.skip("Windows runs it for real")
    ns.RESULTS.clear()
    out = tmp_path / "n.json"
    assert ns.main(["--launcher", "x.exe", "--arch", "arm64", "--out", str(out)]) == 1
    assert json.loads(out.read_text())["results"][0]["status"] == "FAIL"


def test_the_windows_helpers_answer_off_windows_without_raising():
    if sys.platform == "win32":
        pytest.skip("off Windows only")
    assert wn.processes() == [] and wn.windows_of(1) == [] and wn.listening_ports(1) == []
    assert wn.process_machine(1)["process"] == "not Windows" and wn.invoke_button(1, "Start & open") == "not Windows"
    table = [{"pid": 1, "ppid": 0}, {"pid": 2, "ppid": 1}, {"pid": 3, "ppid": 2}, {"pid": 4, "ppid": 9}]
    assert [p["pid"] for p in wn.descendants(1, table)] == [2, 3]
    assert wn.IMAGE_FILE_MACHINE[0xAA64] == "arm64" and wn.IMAGE_FILE_MACHINE[0x8664] == "x64"
    assert wn.tree_ports(1, table) == [] and wn.main_window(1) is None


def test_the_window_closed_is_the_apps_own_never_a_helper_or_ime_window(monkeypatch):
    monkeypatch.setattr(wn, "windows_of", lambda pid: [
        {"hwnd": 1, "title": "", "visible": True, "rect": [0, 0, 16, 16]},
        {"hwnd": 2, "title": "Default IME", "visible": False, "rect": [0, 0, 0, 0]},
        {"hwnd": 3, "title": "MSCTFIME UI", "visible": True, "rect": [0, 0, 2000, 2000]},
        {"hwnd": 4, "title": "Agentic Apps R0-prime", "visible": True, "rect": [78, 78, 654, 757]},
        {"hwnd": 5, "title": "tooltip", "visible": True, "rect": [0, 0, 10, 10]}])
    assert wn.main_window(7)["hwnd"] == 4


def test_the_server_answers_when_its_own_gate_refuses_and_the_agents_port_is_not_it():
    assert wn.server_answers(401) and wn.server_answers(200)
    for other in (404, 500, None, "URLError", "ConnectionRefusedError: x"):
        assert not wn.server_answers(other), other
    assert wn.AGENT_PORTS == (47615, 47616, 47617)
    src = (ROOT / "agentic_os" / "local_agents.py").read_text(encoding="utf-8")
    assert "AGENT_PORTS = (47615, 47616, 47617)" in src


def test_the_probes_person_lives_under_the_profile_on_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(up.sys, "platform", "win32")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    assert up.person_home(str(tmp_path / "work")) == os.path.join(str(tmp_path / "profile"), "AppData", "Local", "Temp", "upgrade-probe-home")
    inside = tmp_path / "profile" / "w"
    assert up.person_home(str(inside)) == os.path.join(str(inside), "home")
    monkeypatch.setattr(up.sys, "platform", "linux")
    assert up.person_home(str(tmp_path / "work")) == os.path.join(str(tmp_path / "work"), "home")


def test_the_sidecar_port_is_read_from_its_one_file_child_too(monkeypatch):
    table = [{"pid": 10, "ppid": 1}, {"pid": 11, "ppid": 10}]
    monkeypatch.setattr(wn, "listening_ports", lambda pid: {10: [], 11: [53111]}.get(pid, []))
    assert wn.tree_ports(10, table) == [53111]


# ── 3. the installer lifecycle ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_four_scenarios_upgrade_and_downgrade_running_and_stopped():
    assert set(lc.SCENARIOS) == {("upgrade", "stopped"), ("upgrade", "running"), ("downgrade", "stopped"), ("downgrade", "running")}


def test_every_exit_code_is_named_and_only_documented_successes_count():
    for code in (0, 3010, 1641, 1603, 1618, 1602, 1638):
        assert code in lc.EXIT_MEANING
    assert lc.SUCCESS == (0, 3010, 1641)
    assert lc.LOG_LINES.search("MSI (s) (A4:B8) [12:00:00:000]: RESTART MANAGER: Detected that application with id 4242, friendly name 'agentic-r0prime'")
    assert lc.LOG_LINES.search("Info 1603. The file C:\\Program Files\\Agentic Apps R0-prime\\redevops-sidecar.exe is being held in use.")
    assert lc.LOG_LINES.search("MSI (s) (A4:B8): Product: Agentic Apps R0-prime -- Installation completed successfully.")


def test_the_installer_exit_code_is_the_answer_and_a_hang_still_fails(tmp_path, monkeypatch):
    inst = up.Installer("nsis", str(tmp_path))
    exe = tmp_path / "fake-setup.cmd"
    exe.write_text("")
    monkeypatch.setattr(inst, "run", lambda *c, **k: subprocess.CompletedProcess(list(c), 2, "", ""))
    r = lc.run_installer(inst, "nsis", str(exe))
    assert r["exit_code"] == 2 and r["meaning"] == "aborted by the script"
    def hang(*c, **k):
        raise up.Hung("did not end")
    monkeypatch.setattr(inst, "run", hang)
    with pytest.raises(up.Hung):
        lc.run_installer(inst, "msi", str(exe))


def test_no_tool_of_the_upgrade_step_is_waited_for_through_a_pipe():
    # subprocess.run(capture_output=True, timeout=...) is not bounded on Windows: after the timeout CPython kills the process and then
    # calls communicate() with no timeout, which waits for every process that inherited the pipes. The probe of the MSI upgrade jobs
    # that sat until the job timeout (Q1b 52195177194, rehearsal 52288729574) ran msiexec that way; nothing in the step does now.
    for name in ("upgrade_probe.py", "data_probe.py", "installer_lifecycle.py"):
        src = (ACC / name).read_text(encoding="utf-8")
        assert "capture_output=True" not in src.replace("subprocess.run(capture_output=True, timeout=...)", ""), name
        assert ".communicate(" not in src, name


def test_a_bounded_run_ends_on_time_when_a_child_it_left_holds_the_output(tmp_path):
    import data_probe as dp
    leaves_a_child = [sys.executable, "-c", "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                      "print('started', flush=True); time.sleep(60)"]
    t = time.monotonic()
    r = dp.run_bounded(leaves_a_child, timeout=2)
    assert time.monotonic() - t < 20 and r.returncode is None and "started" in r.stdout
    ok = dp.run_bounded([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"], timeout=30)
    assert (ok.returncode, ok.stdout.strip(), ok.stderr.strip()) == (3, "out", "err")


def test_an_exit_0_with_a_mix_of_versions_fails():
    old, new = {"launcher": "a1", "sidecar": "b1"}, {"launcher": "a2", "sidecar": "b2"}
    assert lc.files_replaced(old, new, new) == (True, {"launcher": True, "sidecar": True})
    # what NSIS did with the app running: the new launcher, the old sidecar (held by the running process), exit 0
    assert lc.files_replaced(old, {"launcher": "a2", "sidecar": "b1"}, new) == (False, {"launcher": True, "sidecar": False})
    assert lc.files_replaced(old, new, None)[0] is False and lc.files_replaced(old, {}, new)[0] is False


def test_the_running_app_is_started_as_a_person_starts_it_and_the_logs_are_kept():
    src = (ACC / "installer_lifecycle.py").read_text(encoding="utf-8")
    body = src.split("def scenario(", 1)[1]
    assert "start_like_a_person(folder)" in body and '"Start & open"' in src and "tree_ports" in src
    assert body.index("app.stop()") < body.index("start_like_a_person(folder)"), "the probe's own server is not the running app"
    assert "no process of the app is left hanging" in body and "files_replaced(" in body
    assert '"/l*v"' in src and "shutil.copy(log" in src
    assert lc.SCENARIOS.index(("upgrade", "stopped")) < lc.SCENARIOS.index(("upgrade", "running"))
    assert lc.SCENARIOS.index(("downgrade", "stopped")) < lc.SCENARIOS.index(("downgrade", "running"))


# ── 4. upgrade integrity ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_model_server_records_a_digest_of_the_key_never_the_key():
    m = up.KeyedModel()
    try:
        req = urllib.request.Request(m.url + "/v1/chat/completions", data=b"{}", method="POST", headers={"Authorization": "Bearer secret-123"})
        with urllib.request.urlopen(req, timeout=10) as r:
            assert json.loads(r.read())["choices"][0]["message"]["content"] == "ok"
        assert m.used_with("secret-123", 0) and not m.used_with("other", 0)
        assert "secret-123" not in json.dumps(m.calls)
    finally:
        m.server.shutdown()


def test_the_matrix_names_kept_lost_and_observed():
    up.MATRIX.clear()
    up.mark("data: a note", "previous", True)
    up.mark("data: a note", "after the upgrade", False)
    up.mark("setting: x", "after the downgrade (previous version)", None, "recorded")
    assert up.MATRIX == {"data: a note": {"previous": "present", "after the upgrade": "LOST"},
                         "setting: x": {"after the downgrade (previous version)": "observed: recorded"}}
    up.MATRIX.clear()


def test_the_probe_covers_settings_credentials_data_and_function_in_every_phase():
    src = (ACC / "upgrade_probe.py").read_text(encoding="utf-8")
    for must in ("seed_settings", "verify_settings", "keep_credential", "set_prefs", "credentials_key=store_key", "endpoint_works",
                 "after going back and forward again, the key kept in the encrypted store works",
                 "downgrade: installing the previous version deletes nothing the person saved", '"matrix": MATRIX'):
        assert must in src, must
    assert set(up.PHASES) == {"previous", "after the upgrade", "after a restart", "after the downgrade (previous version)", "after going forward again"}


def test_a_previous_version_without_model_endpoints_is_an_observation_not_a_failure(monkeypatch):
    # app 0.1.7 (r0prime-v0.1.8): its authorization middleware denies a route it has no policy for (run 52310185305, every upgrade from it)
    deny = {"error": "forbidden", "reason": "POST /api/model-egress has no authorization policy"}
    assert up.not_in_this_build(403, deny) and up.not_in_this_build(404, {}) and up.not_in_this_build(405, {})
    assert not up.not_in_this_build(403, {"error": "forbidden", "reason": "no session"}) and not up.not_in_this_build(200, {})
    calls = []

    class Old:
        def person(self, path, method="GET", body=None):
            calls.append(method)
            return 403, dict(deny, reason=f"{method} /api/model-egress has no authorization policy")
    up.RESULTS.clear()
    up.OBSERVATIONS.clear()
    assert up.seed_settings(Old(), None, "p") == {} and calls == ["GET"]
    assert not [r for r in up.RESULTS if r["status"] == "fail"]
    assert any("no model endpoints" in o["observation"] for o in up.OBSERVATIONS)


def test_the_app_sends_the_launchers_key_only_to_a_build_that_takes_it(tmp_path):
    import data_probe as dp
    fake = tmp_path / "sidecar.py"
    fake.write_text("import sys\nprint('serve [--exit-on-stdin-eof] [--credentials-key-on-stdin]' if '--new' in open(__file__).read() else 'serve')\n")
    app = dp.App(sys.executable, str(tmp_path / "home"), extra_env={"PROBE_MODEL_KEY": "x"}, credentials_key="k")
    assert app.env["PROBE_MODEL_KEY"] == "x"
    app.sidecar = sys.executable
    assert app.takes("--credentials-key-on-stdin") is False           # python's own usage text does not name it


def test_a_key_that_was_not_kept_is_explained_by_the_app_and_the_key_never_appears(tmp_path):
    secret = "dummy-" + "x" * 12                                      # a stand-in, never a real key
    log = tmp_path / "serve.log"
    log.write_text("INFO started\nredevops-sidecar: the credential store could not be opened (PermissionError); keys cannot be kept\n"
                   f"ERROR echo {secret}\n")

    class FakeApp:
        key_sent, log_path = True, str(log)

        def person(self, path, method="GET", body=None):
            return 200, {"credentials": {"available": False, "words": "not open"}}
    ev = up.credential_evidence(FakeApp(), {"detail": {"error": "credentials_unavailable", "words": f"x {secret}"}}, secret)
    assert secret not in json.dumps(ev) and ev["credentials"] == {"available": False, "words": "not open"}
    assert ev["refusal"]["error"] == "credentials_unavailable" and any("could not be opened" in ln for ln in ev["log"])
    assert "credential_evidence(app, made, kept_key)" in (ACC / "upgrade_probe.py").read_text(encoding="utf-8")


# ── 5. GHCR: architecture and version ─────────────────────────────────────────────────────────────────────────────────────────────

def _pe(machine: int) -> bytes:
    b = bytearray(512)
    b[:2] = b"MZ"
    struct.pack_into("<I", b, 0x3C, 0x80)
    b[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", b, 0x84, machine)
    return bytes(b)


def _elf(machine: int, shoff: int = 1000, shentsize: int = 64, shnum: int = 3) -> bytes:
    b = bytearray(64)
    b[:4] = b"\x7fELF"
    b[4], b[5] = 2, 1
    struct.pack_into("<H", b, 18, machine)
    struct.pack_into("<Q", b, 0x28, shoff)
    struct.pack_into("<HH", b, 0x3A, shentsize, shnum)
    return bytes(b)


def test_the_headers_say_the_architecture():
    assert ia.pe_machine(_pe(0xAA64)) == "arm64" and ia.pe_machine(_pe(0x8664)) == "amd64" and ia.pe_machine(_pe(0x14C)) == "386"
    assert ia.elf_machine(_elf(183)) == "arm64" and ia.elf_machine(_elf(62)) == "amd64"
    assert ia.elf_end(_elf(62, 1000, 64, 3)) == 1192
    assert ia.macho_arches(struct.pack("<II", 0xFEEDFACF, 0x0100000C)) == ["arm64"]
    fat = struct.pack(">II", 0xCAFEBABE, 2) + struct.pack(">IIIII", 0x01000007, 3, 0, 0, 0) + struct.pack(">IIIII", 0x0100000C, 0, 0, 0, 0)
    assert ia.macho_arches(fat) == ["amd64", "arm64"]
    for bad in (b"nope" * 20, b""):
        for fn in (ia.pe_machine, ia.elf_machine, ia.macho_arches):
            with pytest.raises(ia.Unreadable):
                fn(bad)


def _deb(tmp: Path, arch: str, machine: int) -> Path:
    """A .deb with a control file naming `arch` and a launcher and sidecar whose ELF says `machine`."""
    def tgz(files: dict) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for n, data in files.items():
                i = tarfile.TarInfo(n)
                i.size, i.mode = len(data), 0o755
                t.addfile(i, io.BytesIO(data))
        return buf.getvalue()
    members = {"debian-binary": b"2.0\n", "control.tar.gz": tgz({"./control": f"Package: agentic\nArchitecture: {arch}\n".encode()}),
               "data.tar.gz": tgz({"./usr/bin/agentic-r0prime": _elf(machine), "./usr/bin/redevops-sidecar": _elf(machine)})}
    out = tmp / f"Agentic.Apps.R0-prime_0.1.12_{arch}.deb"
    with open(out, "wb") as f:
        f.write(b"!<arch>\n")
        for n, data in members.items():
            f.write(f"{n:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode())
            f.write(data + (b"\n" if len(data) % 2 else b""))
    return out


def test_a_deb_is_read_from_its_control_file_and_its_programs(tmp_path):
    r = ia.inspect(_deb(tmp_path, "arm64", 183), tmp_path)
    assert (r["os"], r["arch"]) == ("linux", "arm64") and len(r["evidence"]) == 3
    seen, problems = ia.check("linux-amd64", [_deb(tmp_path, "arm64", 183)], tmp_path)
    assert problems and "not linux/amd64" in problems[0]
    with pytest.raises(ia.Unreadable, match="disagree"):
        ia.inspect(_deb(tmp_path, "amd64", 183), tmp_path)          # a control file that says amd64 over arm64 programs


REFUSED_LINK = "ERROR: Dangerous link path was ignored : Agentic Apps R0-prime/Applications : /Applications\n"


def _fake_7z(monkeypatch, rc: int, stderr: str, programs: bool = True):
    """7-Zip as the CI runner's 23.01 behaves on a disk image: it unpacks the bundle, refuses the /Applications shortcut and exits 2."""
    def run(cmd, **kw):
        out = Path(next(a for a in cmd if a.startswith("-o"))[2:])
        if programs:
            macos = out / "Agentic Apps R0-prime" / "Agentic Apps R0-prime.app" / "Contents" / "MacOS"
            macos.mkdir(parents=True)
            for n in ("agentic-r0prime", "redevops-sidecar"):
                (macos / n).write_bytes(struct.pack("<II", 0xFEEDFACF, 0x0100000C) + b"\0" * 64)
        return subprocess.CompletedProcess(cmd, rc, b"Sub items Errors: %d\n" % stderr.count("ERROR"), stderr.encode())
    monkeypatch.setattr(ia.shutil, "which", lambda t: "/usr/bin/" + t)
    monkeypatch.setattr(ia.subprocess, "run", run)


def test_a_disk_image_whose_only_error_is_the_refused_applications_link_is_read(tmp_path, monkeypatch):
    dmg = tmp_path / "Agentic Apps R0-prime_0.1.12_aarch64.dmg"
    dmg.write_bytes(b"koly")
    _fake_7z(monkeypatch, 2, REFUSED_LINK)
    r = ia.inspect(dmg, tmp_path)
    assert (r["os"], r["arch"]) == ("darwin", "arm64")
    assert ia.only_refused_links(2, REFUSED_LINK + "Sub items Errors: 1\n")
    for rc, out in ((2, REFUSED_LINK + "Sub items Errors: 2\n"), (2, REFUSED_LINK + "ERROR: CRC Failed : a/b\nSub items Errors: 2\n"),
                    (2, REFUSED_LINK), (2, ""), (1, REFUSED_LINK + "Sub items Errors: 1\n"), (7, "")):
        assert not ia.only_refused_links(rc, out), (rc, out)


def test_a_disk_image_with_any_other_7z_error_or_no_programs_is_still_refused(tmp_path, monkeypatch):
    dmg = tmp_path / "Agentic Apps R0-prime_0.1.12_aarch64.dmg"
    dmg.write_bytes(b"koly")
    _fake_7z(monkeypatch, 2, REFUSED_LINK + "ERROR: Data Error : Agentic Apps R0-prime/x\n")
    with pytest.raises(ia.Unreadable, match="exited 2"):
        ia.inspect(dmg, tmp_path)
    _fake_7z(monkeypatch, 2, REFUSED_LINK, programs=False)
    with pytest.raises(ia.Unreadable):
        ia.inspect(dmg, tmp_path)


def test_an_unknown_tag_and_an_unreadable_installer_are_refused(tmp_path):
    assert ia.check("windows-riscv", [])[1]
    junk = tmp_path / "Agentic.Apps.R0-prime_0.1.12_x64-setup.exe"
    junk.write_bytes(b"not an installer")
    assert "cannot be read" in ia.check("windows-x64", [junk], tmp_path)[1][0]
    assert ia.TAG_PLATFORMS["windows-arm64"] == ("windows", "arm64") and ia.TAG_PLATFORMS["macos-arm64"] == ("darwin", "arm64")


REAL = Path(os.environ.get("REAL_INSTALLERS_DIR", "/nonexistent"))


@pytest.mark.skipif(not REAL.is_dir(), reason="REAL_INSTALLERS_DIR (published installers) is not given")
def test_the_published_installers_are_of_their_tags_platforms():
    for f in sorted(REAL.glob("Agentic.Apps.*")):
        tag = next(t for t, (_, ends) in {**oci.RELEASE_TAGS, "windows-arm64": ("", ("_arm64_en-us.msi", "_arm64-setup.exe"))}.items()
                   if f.name.lower().endswith(ends))
        seen, problems = ia.check(tag, [f])
        assert not problems, problems


def test_the_annotations_record_the_platform_per_tag_and_per_installer():
    rows = [{"file": "a_0.1.12_arm64_en-US.msi", "os": "windows", "arch": "arm64", "evidence": {"MSI Template Arm64;1033": "arm64"}}]
    a = oci.annotations("0.1.12", "t", "c" * 40, created="2026-12-28T00:00:00Z", platform="windows-arm64", arch=rows)
    m = a["$manifest"]
    assert (m[oci.PLATFORM_KEY], m[oci.OS_KEY], m[oci.ARCH_KEY]) == ("windows-arm64", "windows", "arm64")
    assert a["a_0.1.12_arm64_en-US.msi"][oci.ARCH_KEY] == "arm64" and "Template" in a["a_0.1.12_arm64_en-US.msi"][oci.ARCH_EVIDENCE_KEY]
    plain = oci.annotations("0.1.12", "t", "c" * 40, created="x")
    assert set(plain) == {"$manifest"} and oci.PLATFORM_KEY not in plain["$manifest"]


def _manifest_for(d: Path, ann: dict) -> dict:
    layers = []
    for p in sorted(d.iterdir()):
        la = {oci.TITLE: p.name, **ann.get(p.name, {})}
        layers.append({"mediaType": oci.LAYER_TYPE, "digest": "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest(), "size": p.stat().st_size, "annotations": la})
    return {"schemaVersion": 2, "mediaType": oci.MANIFEST_TYPE, "artifactType": oci.ARTIFACT_TYPE, "config": dict(oci.EMPTY_CONFIG),
            "layers": layers, "annotations": dict(ann["$manifest"])}


def test_the_read_back_checks_the_layer_annotations_too(tmp_path):
    d = tmp_path / "windows-arm64"
    d.mkdir()
    (d / "a_0.1.12_arm64_en-US.msi").write_bytes(b"x")
    rows = [{"file": "a_0.1.12_arm64_en-US.msi", "os": "windows", "arch": "arm64", "evidence": {"e": "arm64"}}]
    ann = oci.annotations("0.1.12", "t", "c" * 40, created="z", platform="windows-arm64", arch=rows)
    m = _manifest_for(d, ann)
    assert oci.problems(m, d, ann) == []
    m["layers"][0]["annotations"][oci.ARCH_KEY] = "amd64"
    assert any("layer annotations" in p for p in oci.problems(m, d, ann))
    m = _manifest_for(d, ann)
    m["annotations"][oci.ARCH_KEY] = "amd64"
    assert any("manifest annotations" in p for p in oci.problems(m, d, ann))


def _pairing(tmp: Path, signed: Path, tag="r0prime-v0.1.13", version="0.1.12", commit="c" * 40) -> Path:
    p = tmp / "releases.json"
    p.write_text(json.dumps({"desktop": [{"release_tag": tag, "app_version": version, "build_commit": commit,
                                          "manifest_sha256": hashlib.sha256(signed.read_bytes()).hexdigest()}]}))
    return p


def _stage(tmp: Path, version="0.1.12") -> tuple:
    signed = tmp / "release-manifest.json"
    signed.write_text(json.dumps({"schema": "redevops.release-manifest/1", "release_commit": "c" * 40,
                                  "platforms": {"windows": [{"name": f"Agentic Apps R0-prime_{version}_x64_en-US.msi"}]},
                                  "ghcr_artifacts": {"windows-arm64": [{"name": f"Agentic Apps R0-prime_{version}_arm64_en-US.msi"}]}}))
    stage = tmp / "stage"
    for d, f in (("windows-x64", f"Agentic Apps R0-prime_{version}_x64_en-US.msi"), ("windows-arm64", f"Agentic Apps R0-prime_{version}_arm64_en-US.msi"),
                 ("manifest", "release-manifest.json")):
        (stage / d).mkdir(parents=True)
        (stage / d / f).write_bytes(b"x")
    return signed, stage


def test_one_version_everywhere(tmp_path):
    signed, stage = _stage(tmp_path)
    assert oci.version_problems("r0prime-v0.1.13", "0.1.12", signed, _pairing(tmp_path, signed), stage) == []
    assert any("app 0.1.11" in p for p in oci.version_problems("r0prime-v0.1.13", "0.1.12", signed, _pairing(tmp_path, signed, version="0.1.11"), stage))
    assert any("0 desktop entries" in p for p in oci.version_problems("r0prime-v0.1.14", "0.1.12", signed, _pairing(tmp_path, signed), stage))
    assert any("build_commit" in p for p in oci.version_problems("r0prime-v0.1.13", "0.1.12", signed, _pairing(tmp_path, signed, commit="d" * 40), stage))
    other = tmp_path / "pairing-other.json"
    other.write_text(json.dumps({"desktop": [{"release_tag": "r0prime-v0.1.13", "app_version": "0.1.12", "build_commit": "c" * 40, "manifest_sha256": "0" * 64}]}))
    assert any("manifest_sha256" in p for p in oci.version_problems("r0prime-v0.1.13", "0.1.12", signed, other, stage))
    assert any("not of version 0.1.13" in p for p in oci.version_problems("r0prime-v0.1.13", "0.1.13", signed, _pairing(tmp_path, signed, version="0.1.13"), stage))
    (stage / "windows-riscv").mkdir()
    assert any("not a tag of the desktop set" in p for p in oci.version_problems("r0prime-v0.1.13", "0.1.12", signed, _pairing(tmp_path, signed), stage))


def test_the_arch_check_reads_every_platform_tag_but_the_manifest(tmp_path, monkeypatch):
    _, stage = _stage(tmp_path)
    seen = []
    monkeypatch.setattr(ia, "check", lambda tag, files, work=None: (seen.append((tag, [f.name for f in files])) or ([{"file": f.name} for f in files], [])))
    found, problems = oci.arch_check(stage)
    assert problems == [] and [t for t, _ in seen] == ["windows-arm64", "windows-x64"] and "manifest" not in found
    monkeypatch.setattr(ia, "check", lambda tag, files, work=None: ([], [f"{tag}: wrong"]))
    assert oci.arch_check(stage)[1] == ["windows-arm64: wrong", "windows-x64: wrong"]


def test_the_release_workflow_checks_version_and_architecture_before_the_push_and_again_after():
    text = (WF / "oci-desktop-release.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(text)
    steps = wf["jobs"]["desktop"]["steps"]
    names = [s.get("name", "") for s in steps]
    runs = [str(s.get("run", "")) for s in steps]
    push = next(i for i, s in enumerate(steps) if s.get("id") == "push")
    ver = next(i for i, r in enumerate(runs) if "oci_desktop_artifact.py versions" in r)
    arch = next(i for i, r in enumerate(runs) if "oci_desktop_artifact.py arch-check --dir stage" in r)
    gate7 = next(i for i, n in enumerate(names) if n.startswith("Gate 7 (before)"))
    assert ver < push and arch < push and arch < gate7
    assert '--platform "$what"' in runs[push] and '--arch-json "$RUNNER_TEMP/arch.json"' in runs[push]
    after = runs[push + 1]
    assert "arch-check --dir readback" in after and "arch-readback.json" in after and "versions --release-tag" in after
    assert "deploy/compat/releases.json" in runs[ver]
    assert "7zip msitools squashfs-tools" in text
