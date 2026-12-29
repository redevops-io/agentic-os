"""The windows-arm64 launcher-window gate on Microsoft's Fixed Version WebView2 runtime 131 (owner decision 2026-12-29).

The pin (version, Microsoft URL, sha256 of the runtime and of its driver), that only the arm64 variants' launcher-window step gets
WEBVIEW2_BROWSER_EXECUTABLE_FOLDER, that a file that is not the pinned one is refused before anything uses it, and that the gate fails when
the web view did not load the runtime it asked for."""
from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ACC = ROOT / "packaging" / "acceptance"
if str(ACC) not in sys.path:
    sys.path.insert(0, str(ACC))
import webview2_fixed_runtime as wfr  # noqa: E402

WF = ROOT / ".github" / "workflows" / "desktop-candidate-acceptance.yml"
RUNTIME_SHA = "fd18276adbbf9391299f2cecdd2f15b65a293aa94a52146cddf6d0ed9fd0bce6"
DRIVER_SHA = "d1da469f8d2af308eae6f82c775f668fe45c9864bbab39ffd01c94e55fdb6bb7"


def _step():
    text = WF.read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["candidate"]["steps"]
    return text, steps, next(s for s in steps if s.get("id") == "launcher-windows")


def test_the_runtime_and_its_driver_are_pinned_to_131_on_microsofts_hosts():
    _, _, step = _step()
    env = step["env"]
    assert env["WV2_FIXED_VERSION"] == "131.0.2903.86"            # the version the x64 gate qualified on (windows-2022)
    assert env["WV2_FIXED_URL"].startswith("https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/")
    assert env["WV2_FIXED_URL"].endswith("/Microsoft.WebView2.FixedVersionRuntime.131.0.2903.86.arm64.cab")
    assert env["WV2_FIXED_SHA256"] == RUNTIME_SHA
    assert env["WV2_DRIVER_URL"] == "https://msedgedriver.microsoft.com/131.0.2903.86/edgedriver_arm64.zip"
    assert env["WV2_DRIVER_SHA256"] == DRIVER_SHA
    for u in (env["WV2_FIXED_URL"], env["WV2_DRIVER_URL"]):
        assert wfr.require_microsoft_url(u) == u


def test_only_the_arm64_launcher_window_step_gets_the_fixed_runtime():
    text, steps, step = _step()
    # asked for in exactly one place: the arm64 branch of this step's own script (a process variable, never GITHUB_ENV)
    assert text.count("WV2_FIXED_OUT") == 1
    run = step["run"]
    arm = run[run.index("if ('${{ matrix.arch }}' -eq 'arm64') {"):run.index("} else {")]
    other = run[run.index("} else {"):]
    assert "$env:WV2_FIXED_OUT = Join-Path $env:RUNNER_TEMP 'webview2-fixed'" in arm
    assert "WV2" not in other and "WEBVIEW2" not in other and "edgedriver_win64.zip" in other
    assert "GITHUB_ENV" not in run and "$env:WEBVIEW2_BROWSER_EXECUTABLE_FOLDER" not in text
    # launcher_gui.py sets the folder and driver for its own process tree, and only when the step asked for it
    src = (ACC / "launcher_gui.py").read_text(encoding="utf-8")
    block = src[src.index('if sys.platform == "win32" and os.environ.get("WV2_FIXED_OUT"):'):src.index('cmd = ["tauri-driver"')]
    assert 'os.environ["WEBVIEW2_BROWSER_EXECUTABLE_FOLDER"] = env["WEBVIEW2_BROWSER_EXECUTABLE_FOLDER"] = fixed["folder"]' in block
    assert 'os.environ["NATIVE_DRIVER"] = env["NATIVE_DRIVER"] = fixed["driver"]' in block
    assert "sys.exit(2)" in block and "except (wfr.Refused, OSError)" in block
    assert sum('os.environ["WEBVIEW2_BROWSER_EXECUTABLE_FOLDER"] =' in ln for ln in src.splitlines()) == 1
    for s in steps:                                                # no other step knows of the fixed runtime
        if s is not step:
            assert "WV2_" not in str(s) and "webview2_fixed_runtime" not in str(s), s.get("name")
    # the installed launcher, unchanged; the gate's command is the same for every Windows variant
    assert "$app = Join-Path (Split-Path $env:SIDECAR) 'agentic-r0prime.exe'" in run
    assert run.rstrip().endswith("python packaging/acceptance/launcher_gui.py $app launcher_gui.json")
    assert "continue-on-error" not in step
    # matrix.arch is set on the two windows-arm64 variants only
    wf = yaml.safe_load(text)
    assert all("arch" not in v for v in wf["jobs"]["candidate"]["strategy"]["matrix"]["include"])   # x64 variants: matrix.arch is empty
    assert {v["arch"] for v in wf["jobs"]["arm64-candidate"]["strategy"]["matrix"]["include"]} == {"arm64"}


def test_a_file_that_is_not_the_pinned_one_is_refused_and_removed(tmp_path):
    f = tmp_path / "runtime.cab"
    f.write_bytes(b"not the runtime")
    with pytest.raises(wfr.Refused, match="not the pinned"):
        wfr.require_sha256(str(f), RUNTIME_SHA)
    assert not f.exists()
    g = tmp_path / "x.cab"
    g.write_bytes(b"abc")
    with pytest.raises(wfr.Refused, match="no valid sha256"):
        wfr.require_sha256(str(g), "")
    assert wfr.require_sha256(str(g), hashlib.sha256(b"abc").hexdigest()) == hashlib.sha256(b"abc").hexdigest()


def test_a_hash_mismatch_stops_before_anything_is_unpacked_or_run(tmp_path, monkeypatch):
    def fake_download(url, dest, timeout=600):
        wfr.require_microsoft_url(url)
        Path(dest).write_bytes(b"something else")
        return dest

    ran = []
    monkeypatch.setattr(wfr, "download", fake_download)
    monkeypatch.setattr(wfr.dp, "run_bounded", lambda *a, **k: ran.append(a) or (_ for _ in ()).throw(AssertionError("nothing may run")))
    with pytest.raises(wfr.Refused, match="not the pinned"):
        wfr.prepare(str(tmp_path), "https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/x/r.cab", RUNTIME_SHA,
                    "https://msedgedriver.microsoft.com/131.0.2903.86/edgedriver_arm64.zip", DRIVER_SHA, "131.0.2903.86")
    assert ran == [] and not (tmp_path / "runtime.cab").exists()
    # and the command line says so and exits non-zero, which the step turns into a failure
    monkeypatch.setenv("WV2_FIXED_URL", "https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/x/r.cab")
    monkeypatch.setenv("WV2_FIXED_SHA256", RUNTIME_SHA)
    monkeypatch.setenv("WV2_DRIVER_URL", "https://msedgedriver.microsoft.com/131.0.2903.86/edgedriver_arm64.zip")
    monkeypatch.setenv("WV2_DRIVER_SHA256", DRIVER_SHA)
    monkeypatch.setenv("WV2_FIXED_VERSION", "131.0.2903.86")
    assert wfr.main(["prepare", "--out", str(tmp_path / "o")]) == 2
    with pytest.raises(wfr.Refused, match="not the pinned"):          # what launcher_gui.py calls, which then exits 2 before any window
        wfr.prepare_from_env(str(tmp_path / "p"))


def test_other_hosts_other_versions_and_unsigned_files_are_refused(tmp_path):
    for url in ("http://msedgedriver.microsoft.com/x.zip", "https://example.com/Microsoft.WebView2.FixedVersionRuntime.131.0.2903.86.arm64.cab",
                "https://msedge.sf.dl.delivery.mp.microsoft.com.evil.example/x.cab"):
        with pytest.raises(wfr.Refused):
            wfr.require_microsoft_url(url)
    with pytest.raises(wfr.Refused, match="131"):
        wfr.prepare(str(tmp_path), "", "", "", "", "159.0.4402.78")
    good = {"status": "Valid", "subject": "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US", "version": "131.0.2903.86"}
    assert wfr.require_microsoft_signed("m.exe", "131.0.2903.86", read=lambda p: good) == good
    for bad in ({**good, "status": "NotSigned"}, {**good, "status": "HashMismatch"}, {**good, "subject": "CN=Someone Else, O=Someone"},
                {**good, "version": "159.0.4402.78"}):
        with pytest.raises(wfr.Refused):
            wfr.require_microsoft_signed("m.exe", "131.0.2903.86", read=lambda p, b=bad: b)


def test_the_runtime_the_web_view_loaded_is_read_from_its_browser_process():
    folder = os.path.join("C:", os.sep, "t", "webview2-fixed", "runtime", "Microsoft.WebView2.FixedVersionRuntime.131.0.2903.86.arm64")
    exe = os.path.join(folder, "msedgewebview2.exe")
    rows = [
        {"path": exe, "version": "131.0.2903.86", "command": f'"{exe}" --embedded-browser-webview=1 --webview-exe-name=agentic-r0prime.exe --user-data-dir=x'},
        {"path": exe, "version": "131.0.2903.86", "command": f'"{exe}" --type=renderer --webview-exe-name=agentic-r0prime.exe'},
        {"path": r"C:\Program Files (x86)\Microsoft\EdgeWebView\Application\159.0.4402.55\msedgewebview2.exe", "version": "159.0.4402.55",
         "command": "msedgewebview2.exe --embedded-browser-webview=1 --webview-exe-name=SearchHost.exe"},
    ]
    got = wfr.pick_browser(rows)
    assert (got["path"], got["version"], got["seen"]) == (exe, "131.0.2903.86", 1)
    assert wfr.runs_on_the_asked_runtime(got, folder)
    evergreen = wfr.pick_browser([{**rows[2], "command": rows[0]["command"].replace(exe, rows[2]["path"])} | {"path": rows[2]["path"]}])
    assert not wfr.runs_on_the_asked_runtime(evergreen, folder)          # asked for the fixed runtime, got the evergreen one: the gate fails
    assert wfr.runs_on_the_asked_runtime(evergreen, "")                  # nothing asked (x64): whatever is installed
    assert not wfr.runs_on_the_asked_runtime({"path": "", "version": ""}, folder)


def test_the_gate_fails_when_the_web_view_did_not_load_the_runtime_it_asked_for():
    src = (ACC / "launcher_gui.py").read_text(encoding="utf-8")
    t_window = src[src.index("def t_window():"):src.index("def _ps(")]
    assert "wfr.loaded_runtime(" in t_window and "assert wfr.runs_on_the_asked_runtime(webview2_runtime, asked)" in t_window
    assert "GITHUB_STEP_SUMMARY" in t_window and '"webview2_runtime": webview2_runtime' in src
    # no new check name: retention reads the same required checks (required_gates.json is frozen)
    assert not re.search(r'check\("[^"]*runtime', src)


def test_the_runtime_is_not_bundled_or_redistributed():
    conf = (ROOT / "deploy" / "launcher" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8")
    assert "FixedVersionRuntime" not in conf and "fixedRuntime" not in conf
    for p in (ROOT / "packaging").rglob("*"):
        if p.is_file() and p.suffix.lower() in (".cab", ".zip"):
            assert "WebView2" not in p.name and "edgedriver" not in p.name, p


def test_windows_powershell_is_not_pointed_at_powershell_7s_modules_and_an_unreadable_signature_is_refused(monkeypatch):
    # run 52487096330: started from a pwsh step, Windows PowerShell inherited PowerShell 7's PSModulePath and Get-AuthenticodeSignature
    # answered nothing; the gate refused (fail closed), and the call no longer inherits that path
    env = wfr._ps_env({"PSModulePath": r"C:\pwsh7\Modules", "Path": r"C:\Windows", "OTHER": "1"})
    assert "PSModulePath" not in env and env["OTHER"] == "1" and env["Path"]
    for out in ("", '{"status":"","subject":"","version":"131.0.2903.86"}\nGet-AuthenticodeSignature: module could not be loaded', "not json"):
        monkeypatch.setattr(wfr, "_ps", lambda script, timeout=120, o=out: o)
        with pytest.raises(wfr.Refused, match="could not be read"):
            wfr.signature("m.exe")
    monkeypatch.setattr(wfr, "_ps", lambda script, timeout=120: '{"status":"Valid","subject":"O=Microsoft Corporation","version":"131.0.2903.86"}')
    assert wfr.signature("m.exe")["status"] == "Valid"
