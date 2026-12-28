#!/usr/bin/env python3
"""Upgrade AND downgrade on Windows with the app RUNNING and with it STOPPED (msi and nsis): what the installer does, with its evidence.

    installer_lifecycle.py --kind msi|nsis --previous OLD_INSTALLER --candidate NEW_INSTALLER --work DIR --out result.json

Four scenarios, each from a clean machine state (nothing installed, a new profile): upgrade stopped, upgrade running, downgrade stopped,
downgrade running. "From" is installed and used (a note, an agent, approvals decided and one left waiting: upgrade_probe.seed), then "to" is
installed over it. "Running": the installed launcher (its window) and the installed sidecar serving the profile are running from the install
folder while the installer runs (what a person who installs an update without quitting the app has).

For EVERY installer run the result holds: the exit code and its meaning (0, 3010 restart required, 1641 restart started, 1603 fatal error,
1618 another installation in progress, ...), how long it took, the msiexec verbose log (/l*v, kept as a file beside the result, and its lines
about files in use, the Restart Manager and the return values), and the processes of the app and the installer before and after (pid, parent,
path) with the files of the install folder that were held open. Every wait is bounded (upgrade_probe.Installer.run): a hang fails with that
evidence and is never retried quietly.

What is ASSERTED, whatever the installer chooses to do with a running app (each scenario):
  - the installer ends within its bound, with an exit code that Windows Installer (or NSIS) documents;
  - its outcome is consistent: a success (0, 3010, 1641) leaves the "to" version registered, and on 0 the installed launcher and sidecar are
    the "to" version's files; a failure leaves the "from" version registered and its files in place (a clean refusal, rolled back);
  - after the app is stopped, the installed app starts and the person's data is all there (the approvals, decisions and applications as
    they were, no saved file gone);
  - no process of the app is left hanging: each one that was running either still answers or has ended.
What the installer did with the running app (closed it, left it running, asked for a restart of Windows) is RECORDED as the defined
behaviour, scenario by scenario; a hang, a lost file or an inconsistent install is a product finding and fails."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import data_probe as dp  # noqa: E402
import upgrade_probe as up  # noqa: E402
import win_native as wn  # noqa: E402

#: what the exit codes of msiexec mean (Windows Installer error codes); NSIS: 0 success, 1 cancelled, 2 aborted
EXIT_MEANING = {0: "success", 3010: "success, a restart of Windows is required to finish (files in use are replaced at restart)",
                1641: "success, the installer started a restart of Windows", 1603: "fatal error during installation (rolled back)",
                1618: "another installation is already in progress", 1602: "cancelled", 1638: "another version of this product is already installed",
                1625: "forbidden by system policy", 1619: "the package could not be opened", 1612: "the installation source is not available"}
NSIS_MEANING = {0: "success", 1: "cancelled by the user", 2: "aborted by the script"}
SUCCESS = (0, 3010, 1641)
#: the lines of an msiexec verbose log about files in use, the Restart Manager, restarts and failures (what the result keeps of it)
LOG_LINES = re.compile(r"RESTART MANAGER|Restart Manager|RmShutdown|RmRegister|in use|FilesInUse|MsiRMFilesInUse|reboot|REBOOT|"
                       r"Return value 3|error 1[0-9]{3}|Error 1[0-9]{3}|Product: .*(completed|failed)|Installation success or error status", re.I)
APP_IMAGES = ("agentic-r0prime.exe", "redevops-sidecar.exe", "rails-mcp.exe", "msedgewebview2.exe")
SCENARIOS = (("upgrade", "stopped"), ("upgrade", "running"), ("downgrade", "stopped"), ("downgrade", "running"))
RECORD: list = []


def sha(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError as e:
        return f"unreadable: {e.__class__.__name__}"


def app_state(install_dir: str) -> dict:
    """The processes of the app and the installer, and the files of the install folder held open."""
    table = wn.processes(APP_IMAGES + ("msiexec.exe",))
    return {"processes": [{k: p.get(k) for k in ("pid", "ppid", "name", "path")} for p in table],
            "held_files": wn.held_files(install_dir) if install_dir and os.path.isdir(install_dir) else []}


def log_summary(path: str) -> list:
    text = up.log_tail(path, 100000)
    return [l.strip()[:300] for l in text.splitlines() if LOG_LINES.search(l)][-60:]


def run_installer(inst: "up.Installer", kind: str, path: str) -> dict:
    """Install `path` over whatever is there, bounded; the exit code is the answer, never an exception (a hang still raises up.Hung)."""
    t0 = time.monotonic()
    log = ""
    if kind == "msi":
        log = os.path.join(inst.work, f"msiexec-{len(up.MSI_LOGS) + 1}.log")
        up.MSI_LOGS.append(log)
        cmd = ["msiexec", "/i", os.path.abspath(path), "/qn", "/norestart", "/l*v", log]
    else:
        cmd = [os.path.abspath(path), "/S"]
    try:
        done = inst.run(*cmd, timeout=up.INSTALLER_TIMEOUT_S, ok_codes=tuple(range(0, 65536)), log=log)
        code = done.returncode
    except up.Hung:
        raise
    meaning = (EXIT_MEANING if kind == "msi" else NSIS_MEANING).get(code, "not a documented exit code")
    return {"command": " ".join(os.path.basename(c) if i == 0 else c for i, c in enumerate(cmd[:2])) + (" /qn /norestart /l*v" if kind == "msi" else ""),
            "exit_code": code, "meaning": meaning, "seconds": round(time.monotonic() - t0, 1), "log": os.path.basename(log) if log else "",
            "log_lines": log_summary(log) if log else []}


def installed_version() -> str:
    try:
        entries = up._uninstall_entries()
    except Exception as e:  # noqa: BLE001
        return f"unreadable: {e.__class__.__name__}"
    hits = [e for e in entries if "r0-prime" in (e[1] + e[3]).lower() or "r0prime" in (e[1] + e[3]).lower()]   # (path, name, publisher, locations, version)
    return ",".join(sorted({up.normalize_version(e[4]) for e in hits if e[4]})) or "none"


def clean(inst: "up.Installer", kind: str, candidate: str, previous: str) -> None:
    """Nothing of the app installed or running (between scenarios)."""
    for image in APP_IMAGES:
        up._bounded(["taskkill", "/IM", image, "/T", "/F"])
    for p in (candidate, previous):
        try:
            if kind == "msi":
                inst.run("msiexec", "/x", os.path.abspath(p), "/qn", "/norestart", timeout=up.INSTALLER_TIMEOUT_S, ok_codes=tuple(range(0, 65536)))
            elif inst.side and os.path.exists(os.path.join(os.path.dirname(inst.side), "uninstall.exe")):
                inst.uninstall(p)
        except up.Hung:
            raise
        except Exception:  # noqa: BLE001 - nothing to remove
            pass


def scenario(a, inst: "up.Installer", direction: str, app_mode: str, n: int) -> dict:
    frm, to = (a.previous, a.candidate) if direction == "upgrade" else (a.candidate, a.previous)
    name = f"{direction} with the app {app_mode}"
    rec = {"scenario": name, "from": os.path.basename(frm), "to": os.path.basename(to)}
    RECORD.append(rec)
    home = os.path.join(inst.work, f"home-{n}")
    shutil.rmtree(home, ignore_errors=True)
    side = inst.install(frm)
    folder = os.path.dirname(side)
    rec["from_files"] = {"launcher": sha(os.path.join(folder, "agentic-r0prime.exe")), "sidecar": sha(side)}
    rec["registered_before"] = installed_version()
    app = dp.App(side, home)
    app.start()
    old = up.seed(app)
    before = up.snapshot(app, old["ids"])
    files_before = app.files()
    launcher = None
    if app_mode == "stopped":
        app.stop()
    else:
        import subprocess
        launcher = subprocess.Popen([os.path.join(folder, "agentic-r0prime.exe")], cwd=folder, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        up.check(f"{name}: the launcher window is up before the installer runs",
                 bool(wait(lambda: [w for w in wn.windows_of(launcher.pid) if w["visible"]], 60)), wn.windows_of(launcher.pid))
        rec["running"] = {"launcher_pid": launcher.pid, "sidecar_pid": app.proc.pid}
    rec["before"] = app_state(folder)
    try:
        rec["installer"] = run_installer(inst, a.kind, to)
    except up.Hung as e:
        rec["installer"] = {"hung": str(e)[:3000]}
        up.check(f"{name}: the installer ends within {up.INSTALLER_TIMEOUT_S} s", False, str(e)[:1500])
        return rec
    rec["after"] = app_state(folder)
    code = rec["installer"]["exit_code"]
    up.check(f"{name}: the installer ends within {up.INSTALLER_TIMEOUT_S} s, with a documented exit code",
             rec["installer"]["meaning"] != "not a documented exit code", rec["installer"])
    rec["registered_after"] = installed_version()
    try:
        new_side = up.Installer._windows_sidecar()
    except Exception as e:  # noqa: BLE001
        new_side = ""
        rec["installed_after"] = f"no installed sidecar: {e}"
    rec["to_files"] = {"launcher": sha(os.path.join(os.path.dirname(new_side or side), "agentic-r0prime.exe")), "sidecar": sha(new_side)} if new_side else {}
    running_after = []
    if app_mode == "running":
        alive = {"launcher": launcher.poll() is None, "sidecar": app.proc.poll() is None}
        answers = None
        if alive["sidecar"]:
            try:
                answers = app.person("/api/approvals")[0]
            except Exception as e:  # noqa: BLE001
                answers = f"{type(e).__name__}"
        rec["running_after"] = {**alive, "sidecar_answers": answers}
        running_after = [k for k, v in alive.items() if v]
        up.check(f"{name}: each app process that was running still answers or has ended (none is left hanging)",
                 (not alive["sidecar"] or answers == 200) and (not alive["launcher"] or bool(wn.windows_of(launcher.pid))), rec["running_after"])
        for h in [w["hwnd"] for w in wn.windows_of(launcher.pid) if w["visible"]] if alive["launcher"] else []:
            wn.close_window(h)
        if alive["sidecar"]:
            app.stop()
        if launcher.poll() is None:
            try:
                launcher.wait(timeout=30)
            except Exception:  # noqa: BLE001
                up._bounded(["taskkill", "/PID", str(launcher.pid), "/T", "/F"])
    rec["what_the_installer_did_with_the_running_app"] = (
        "n/a (the app was stopped)" if app_mode == "stopped" else
        ("closed it (no process of it was left running)" if not running_after else f"left it running ({', '.join(running_after)})")
        + f"; exit {code} ({rec['installer']['meaning']})")
    if code in SUCCESS:
        to_version = up.normalize_version(up.installer_version(to, "")[0])
        rec["to_version"] = to_version
        reg_ok = rec["registered_after"] == to_version
        up.check(f"{name}: a success leaves the version it installed registered (and only it)", reg_ok,
                 [rec["registered_before"], rec["registered_after"], to_version])
        if code == 0:
            up.check(f"{name}: an exit 0 leaves the installed launcher and sidecar replaced (not the files it was upgrading from)",
                     bool(rec["to_files"]) and rec["to_files"] != rec["from_files"], [rec["from_files"], rec["to_files"]])
    else:
        up.check(f"{name}: a refusal leaves the version it was upgrading from registered, with its files (rolled back)",
                 rec["registered_after"] == rec["registered_before"] and rec["to_files"] == rec["from_files"],
                 [rec["registered_before"], rec["registered_after"], rec["from_files"], rec["to_files"]])
    try:
        later = dp.App(new_side or side, home)
        later.start()
        got = up.snapshot(later, old["ids"])
        lost = [f for f in files_before if f not in later.files() and not f.endswith(("-wal", "-shm", ".log")) and "/launch/" not in f
                and not f.endswith("gateway.json")]
        later.stop()
        rec["data_after"] = {"same_approvals_decisions_applications": got == before, "files_lost": lost}
        up.check(f"{name}: after the app is stopped, the installed app starts and the person's data is all there",
                 got == before and not lost, rec["data_after"] if (got != before or lost) else "")
    except (Exception, SystemExit) as e:  # noqa: BLE001
        rec["data_after"] = f"the installed app did not start: {type(e).__name__}: {e}"[:600]
        up.check(f"{name}: after the app is stopped, the installed app starts and the person's data is all there", False, rec["data_after"])
    return rec


def wait(pred, seconds: float):
    end = time.monotonic() + seconds
    while True:
        got = pred()
        if got or time.monotonic() >= end:
            return got
        time.sleep(0.5)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--kind", required=True, choices=("msi", "nsis"))
    ap.add_argument("--previous", required=True)
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--deadline-minutes", type=float, default=30.0)
    a = ap.parse_args(argv)
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    up.watchdog(a.deadline_minutes * 60, argparse.Namespace(out=a.out + ".watchdog.json", previous=a.previous, candidate=a.candidate, kind=a.kind))
    inst = up.Installer(a.kind, work)
    try:
        if sys.platform != "win32":
            up.check("this runs on Windows", False, sys.platform)
        else:
            for n, (direction, mode) in enumerate(SCENARIOS, 1):
                try:
                    clean(inst, a.kind, a.candidate, a.previous)
                    scenario(a, inst, direction, mode, n)
                except up.Hung as e:
                    up.check(f"{direction} with the app {mode}: every wait ended within its bound", False, str(e)[:1500])
                except (Exception, SystemExit) as e:  # noqa: BLE001
                    up.check(f"{direction} with the app {mode}: the scenario reached its end", False, f"{type(e).__name__}: {e}")
            clean(inst, a.kind, a.candidate, a.previous)
    finally:
        for log in up.MSI_LOGS:                                   # the verbose logs, beside the result
            if os.path.exists(log):
                shutil.copy(log, os.path.join(os.path.dirname(os.path.abspath(a.out)), os.path.basename(log)))
        failed = sum(r["status"] == "fail" for r in up.RESULTS)
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump({"platform": platform.platform(), "machine": platform.machine(), "kind": a.kind, "previous": os.path.basename(a.previous),
                       "candidate": os.path.basename(a.candidate), "scenarios": RECORD, "results": up.RESULTS, "observations": up.OBSERVATIONS,
                       "summary": {"pass": len(up.RESULTS) - failed, "fail": failed}}, fh, indent=1, default=str)
        print(f"{len(up.RESULTS) - failed} passed, {failed} failed", flush=True)
        for r in RECORD:
            print(f"SCENARIO {r['scenario']}: {r.get('what_the_installer_did_with_the_running_app', '')} | installer {json.dumps(r.get('installer', {}))[:300]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
