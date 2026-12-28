#!/usr/bin/env python3
"""The installed app starts natively on Windows, without WebDriver: what a person's double-click does, checked through the operating system.

    python native_start.py --launcher <installed agentic-r0prime.exe> --arch arm64|x64 --out native_start.json

Independent of the WebDriver gate (launcher_gui.py, which drives the window through tauri-driver and msedgedriver): when that gate cannot make a
session, this says whether the app itself starts. Every check is a PASS or a FAIL with its evidence; nothing is UNSUPPORTED or skipped.

  1. the launcher process starts and keeps running
  2. it runs as the machine's own processor type, not emulated: GetProcessInformation(ProcessMachineTypeInfo) is the --arch (ARM64 0xAA64 on
     windows-11-arm, x64 0x8664 on windows-x64), and so is the machine (IsWow64Process2)
  3. its window exists and is visible, with a title (EnumWindows), and the web view that draws it runs (msedgewebview2 below the launcher)
  4. "Start & open" pressed through UI Automation (no WebDriver) starts the sidecar BELOW the launcher, of the same processor type, and its
     server answers on the loopback port it (or its one-file child) listens on: /healthz answers from the app's own server (behind the desktop
     session gate that is 401; 200 where a build exempts it) and the API refuses without the person's session (401). The agents' port
     (47615-47617) is recorded, not counted.
  5. the window closed as its close button does (WM_CLOSE) ends the launcher AND its sidecar, and frees the port, within 30 s

Exit 1 when any check fails."""
from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import win_native as wn  # noqa: E402

RESULTS: list = []
EVIDENCE: dict = {}


def check(name: str, ok: bool, detail: object = "") -> bool:
    RESULTS.append({"check": name, "status": "PASS" if ok else "FAIL", "detail": str(detail)[:1200]})
    print(("PASS " if ok else "FAIL ") + name + f"  [{str(detail)[:600]}]", flush=True)
    return bool(ok)


def wait(pred, seconds: float, step: float = 0.5):
    end = time.monotonic() + seconds
    while True:
        got = pred()
        if got or time.monotonic() >= end:
            return got
        time.sleep(step)


def listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            return True
    except OSError:
        return False


def http_status(url: str) -> object:
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--launcher", required=True)
    ap.add_argument("--arch", required=True, choices=("arm64", "x64"))
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    want = a.arch
    proc = None
    try:
        if sys.platform != "win32":
            check("this runs on Windows", False, sys.platform)
            return finish(a)
        before = [p for p in wn.processes() if str(p.get("name", "")).lower() in ("agentic-r0prime.exe", "redevops-sidecar.exe")]
        check("no copy of the app runs before the start (a second copy would only bring the first one forward)", not before, before)
        proc = subprocess.Popen([a.launcher], cwd=os.path.dirname(a.launcher), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        EVIDENCE["launcher_pid"] = proc.pid
        time.sleep(3)
        if not check("1. the launcher process starts and keeps running", proc.poll() is None, f"exit code {proc.poll()}"):
            EVIDENCE["application_event_log"] = wn.ps("Get-WinEvent -FilterHashtable @{LogName='Application'; Level=1,2; StartTime=(Get-Date).AddMinutes(-5)} "
                                                      "-MaxEvents 10 -ErrorAction SilentlyContinue | Format-List TimeCreated, ProviderName, Message | Out-String -Width 300")[-3000:]
            return finish(a)
        m = wn.process_machine(proc.pid)
        EVIDENCE["launcher_machine"] = m
        check(f"2. the launcher runs as {want}, the machine's own processor type, not emulated", m["process"] == want and m["native"] == want, m)
        wins = wait(lambda: [w for w in wn.windows_of(proc.pid) if w["visible"] and w["title"]], 60)
        EVIDENCE["windows"] = wn.windows_of(proc.pid)
        check("3. its window exists, is visible and has a title", bool(wins), EVIDENCE["windows"])
        table = wn.processes()
        views = [p for p in wn.descendants(proc.pid, table) if str(p.get("name", "")).lower() == "msedgewebview2.exe"]
        EVIDENCE["webview"] = [{**p, "machine": wn.process_machine(p["pid"])["process"]} for p in views[:6]]
        check("3. the web view that draws the window runs below the launcher", bool(views), table)
        pressed = wn.invoke_button(proc.pid, "Start & open", timeout=60)
        EVIDENCE["start_button"] = pressed
        check('4. "Start & open" can be pressed through UI Automation', pressed.strip().endswith("invoked"), pressed)

        def sidecar():
            kids = [p for p in wn.descendants(proc.pid, wn.processes()) if str(p.get("name", "")).lower() == "redevops-sidecar.exe"]
            return kids[0] if kids else None
        side = wait(sidecar, 120, 1.0)
        EVIDENCE["sidecar"] = side
        if check("4. the sidecar starts below the launcher", bool(side), wn.processes()):
            sm = wn.process_machine(side["pid"])
            EVIDENCE["sidecar_machine"] = sm
            check(f"4. the sidecar runs as {want}, not emulated", sm["process"] == want, sm)
            ports = wait(lambda: wn.tree_ports(side["pid"]), 90, 1.0) or []     # the one-file sidecar's Python CHILD is what listens
            EVIDENCE["sidecar_ports"] = ports
            EVIDENCE["agent_ports"] = [p for p in ports if p in wn.AGENT_PORTS]
            ports = [p for p in ports if p not in wn.AGENT_PORTS]
            health = {p: http_status(f"http://127.0.0.1:{p}/healthz") for p in ports}
            api = {p: http_status(f"http://127.0.0.1:{p}/api/projects") for p in ports}
            EVIDENCE["health"], EVIDENCE["api_without_session"] = health, api
            check("4. the sidecar's server answers on loopback (/healthz from the app's own server: 401 behind the session gate, or 200)",
                  any(wn.server_answers(v) for v in health.values()), {"health": health, "agent_ports": EVIDENCE["agent_ports"]})
            check("4. the sidecar refuses its API without the session (401)", any(api[p] == 401 for p in ports if wn.server_answers(health.get(p))), api)
            EVIDENCE["port"] = next((p for p in ports if wn.server_answers(health.get(p))), None)
        # As a person closes it: WM_CLOSE to the app's own window only (not to the launcher's untitled helper windows or the IME's)
        win = wn.main_window(proc.pid)
        EVIDENCE["closed_window"] = win
        t0 = time.monotonic()
        if win:
            wn.close_window(win["hwnd"])
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        EVIDENCE["launcher_exit_seconds"] = round(time.monotonic() - t0, 1) if proc.poll() is not None else None
        gone = wait(lambda: not [p for p in wn.processes() if str(p.get("name", "")).lower() in ("agentic-r0prime.exe", "redevops-sidecar.exe")], 30)
        port = EVIDENCE.get("port")
        freed = port is None or wait(lambda: not listening(port), 10)
        # what was left, to tell a close that was ignored (the window is still there) from an exit that does not finish (the window is gone,
        # the process is not), and a sidecar left behind by a launcher that did end
        EVIDENCE["after_close"] = {"launcher_running": proc.poll() is None, "launcher_windows": wn.windows_of(proc.pid) if proc.poll() is None else [],
                                   "processes": wn.processes(), "port_still_listening": (not freed) if port else None,
                                   "seconds": round(time.monotonic() - t0, 1)}
        check("5. closing the window (WM_CLOSE) ends the launcher and its sidecar within 30 s, and frees the port",
              bool(win) and proc.poll() is not None and bool(gone) and bool(freed), EVIDENCE["after_close"])
    except Exception as e:  # noqa: BLE001 - a run that stops is a failed run, recorded
        check("the run reached its end", False, f"{type(e).__name__}: {e}")
    finally:
        if proc is not None and proc.poll() is None:
            wn.ps(f"taskkill /PID {proc.pid} /T /F")
        for p in wn.processes(("redevops-sidecar.exe",)):
            wn.ps(f"taskkill /PID {int(p['pid'])} /T /F")
    return finish(a)


def finish(a) -> int:
    failed = sum(r["status"] == "FAIL" for r in RESULTS)
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump({"platform": platform.platform(), "machine": platform.machine(), "python_machine_note": "the harness's Python may itself run emulated",
                   "launcher": a.launcher, "arch": a.arch, "results": RESULTS, "evidence": EVIDENCE,
                   "summary": {"pass": len(RESULTS) - failed, "fail": failed}}, fh, indent=1, default=str)
    print(f"{len(RESULTS) - failed} passed, {failed} failed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
