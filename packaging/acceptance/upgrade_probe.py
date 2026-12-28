#!/usr/bin/env python3
"""Upgrade from a PUBLISHED version to the candidate with approvals in flight, then what a downgrade does. Any of the seven installer variants.

  upgrade_probe.py --kind dmg|msi|nsis|deb|appimage --previous OLD_INSTALLER --candidate NEW_INSTALLER --work DIR --out result.json

The previous version is installed and used as a person would: a note is saved, an agent is connected, and the agent proposes three installs
through the gateway. The person approves one, rejects one and leaves the third WAITING. The candidate is then installed over it, and:
the note, the agent, its permission and token are kept; the approved application is there and the rejected one is not; both decisions are
recorded as they were; the waiting approval still waits, with the same title and the same digest, is shown by Today, Attention and Sidekick,
can be decided in the candidate, runs once, and stays decided across a restart.

Downgrade is NOT a documented feature of the desktop app, so what the previous version does with the candidate's data is recorded as an
OBSERVATION, never as a pass. What IS checked: after going back to the previous version and forward again, nothing the candidate had was lost.

Nothing here signs or publishes. The app runs in a throwaway profile under --work. Installers are installed system-wide on Windows and for
.deb (needs msiexec rights / sudo), which is why those kinds belong on a throwaway runner.

No wait is unbounded and no hang is silent (rehearsal 52288729574 and Q1b 52195177194: three MSI upgrade jobs sat in this step until the job
timeout and left no log). Every installer and tool runs with its output in a file (never a pipe a left-over child could hold open) and a
bounded wait; msiexec writes a verbose log (/l*v). A wait that runs out records, prints and fails with the evidence (the msiexec log's tail
and the processes of the installer and the app, with their parents and command lines) and then ends what it started. Before every Windows
install and uninstall the app's processes still running are recorded as an observation: an app that keeps its files open across a stop is a
product finding, not something to clean up quietly. A watchdog (--deadline-minutes, inside the step's own timeout) ends the whole run the
same way, with every thread's stack, if anything else never returns."""
from __future__ import annotations

import argparse
import base64
import faulthandler
import glob
import hashlib
import http.server
import io
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import data_probe as dp  # noqa: E402

RESULTS: list = []
OBSERVATIONS: list = []


def check(name: str, ok: bool, detail: object = "") -> bool:
    RESULTS.append({"check": name, "status": "pass" if ok else "fail", "detail": "" if ok else str(detail)[:600]})
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  [{str(detail)[:400]}]"), flush=True)
    return bool(ok)


def observe(name: str, value: object) -> None:
    OBSERVATIONS.append({"observation": name, "value": value})
    print("OBSERVED " + name + ": " + json.dumps(value)[:400], flush=True)


#: what the person had, phase by phase: {item: {phase: "kept" | "LOST" | "observed: ..." | "n/a: ..."}} (the before/after matrix of the result)
MATRIX: dict = {}
PHASES = ("previous", "after the upgrade", "after a restart", "after the downgrade (previous version)", "after going forward again")


def mark(item: str, phase: str, ok, note: str = "") -> None:
    """One cell of the matrix: True kept (a passing check), False LOST (a failing check), None observed only (with `note`)."""
    cell = ("present" if phase == "previous" else "kept") if ok else "LOST"
    MATRIX.setdefault(item, {})[phase] = cell if ok is not None else "observed: " + note[:160]


# ── installing, per kind ────────────────────────────────────────────────────────────────────────────────────────────
#: the processes that can hold the installer or the installed app: what a hang's evidence lists
EVIDENCE_PROCESSES = r"^(msiexec|agentic|redevops|rails-mcp|msedgewebview2|uninstall|python)"
#: how long one msiexec or NSIS run may take (they take seconds on a hosted runner; the job's own timeout is far away)
INSTALLER_TIMEOUT_S = 240
#: the msiexec verbose logs written so far (the newest is the one a hang is about)
MSI_LOGS: list = []


def _bounded(cmd: list, timeout: int = 60) -> str:
    """A tool's output for the evidence; never raises and never waits longer than `timeout`."""
    try:
        r = dp.run_bounded(cmd, timeout=timeout)                     # files, not pipes: see data_probe.run_bounded
        return (r.stdout + r.stderr).strip() + ("" if r.returncode is not None else f"\n(ended after {timeout} s)")
    except Exception as e:  # noqa: BLE001
        return f"(could not run {os.path.basename(cmd[0])}: {type(e).__name__}: {e})"


def processes(pattern: str = EVIDENCE_PROCESSES) -> str:
    """The running processes whose name matches `pattern`, with their parent and command line (Windows: CIM; elsewhere: ps)."""
    if sys.platform == "win32":
        return _bounded(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                         f"Get-CimInstance Win32_Process | Where-Object {{ $_.Name -match '{pattern}' }} | "
                         "Select-Object ProcessId, ParentProcessId, Name, CreationDate, ExecutablePath, CommandLine | Format-List | Out-String -Width 400"])
    out = _bounded(["ps", "-axo", "pid,ppid,etime,command"])
    return "\n".join(l for l in out.splitlines() if re.search(r"msiexec|agentic|redevops|rails-mcp|python", l) or l.lstrip().startswith("PID"))


def app_processes(install_dir: str) -> list:
    """Windows: the processes running from the installed app's folder (path and pid)."""
    if sys.platform != "win32" or not install_dir:
        return []
    folder = install_dir.replace("'", "''")
    out = _bounded(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    f"Get-CimInstance Win32_Process | Where-Object {{ $_.ExecutablePath -and $_.ExecutablePath.StartsWith('{folder}', "
                    "[System.StringComparison]::OrdinalIgnoreCase) } | ForEach-Object { \"$($_.ProcessId) $($_.ParentProcessId) $($_.ExecutablePath)\" }"])
    return [l.strip() for l in out.splitlines() if l.strip()]


def log_tail(path: str, lines: int = 80) -> str:
    """The end of a log file; msiexec writes UTF-16 with a byte-order mark."""
    try:
        raw = open(path, "rb").read()
    except OSError as e:
        return f"(no log {os.path.basename(path)}: {e.__class__.__name__})"
    text = raw.decode("utf-16", errors="replace") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-lines:])


class Hung(RuntimeError):
    """A tool did not end within its bound: always a failure, never an observation (a downgrade that hangs is not "refused")."""


def kill_tree(pid: int) -> str:
    if sys.platform == "win32":
        return _bounded(["taskkill", "/PID", str(pid), "/T", "/F"])
    try:
        os.kill(pid, 9)
        return "killed"
    except OSError as e:
        return f"{e.__class__.__name__}"


def hang_evidence(what: str) -> str:
    parts = [f"=== {what}", "--- processes:", processes()]
    if MSI_LOGS:
        parts += [f"--- the end of {os.path.basename(MSI_LOGS[-1])}:", log_tail(MSI_LOGS[-1])]
    return "\n".join(parts)


class Installer:
    """Install an installer file over whatever is there; ``sidecar()`` is the installed service program."""

    def __init__(self, kind: str, work: str):
        self.kind, self.work, self.side, self.n = kind, work, "", 0

    def run(self, *cmd: str, timeout: int = 900, ok_codes=(0,), log: str = "") -> "subprocess.CompletedProcess[str]":
        """Run a tool with its output in files and a bounded wait. Out of time: the evidence is printed and raised, and the tool's process
        tree is ended (so that nothing it left holds the step open)."""
        self.n += 1
        base = os.path.join(self.work, f"run-{self.n}-{os.path.basename(cmd[0])}")
        with open(base + ".out", "wb") as so, open(base + ".err", "wb") as se, io.open(os.devnull, "rb") as nul:
            p = subprocess.Popen(list(cmd), stdin=nul, stdout=so, stderr=se)
        try:
            code = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            evidence = hang_evidence(f"{os.path.basename(cmd[0])} did not end within {timeout} s: {' '.join(cmd)}")
            print(evidence, flush=True)
            killed = kill_tree(p.pid)
            try:
                p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
            raise Hung(f"{os.path.basename(cmd[0])} did not end within {timeout} s and was ended ({killed}); the evidence is in the step log. "
                               + evidence[:2000])
        out, err = (open(base + s, encoding="utf-8", errors="replace").read() for s in (".out", ".err"))
        if code not in ok_codes:
            extra = ("\n--- the end of the msiexec log:\n" + log_tail(log, 40)) if log else ""
            raise RuntimeError(f"{os.path.basename(cmd[0])} exited {code}: {(out + err)[-500:]}{extra}"[-2500:])
        return subprocess.CompletedProcess(list(cmd), code, out, err)

    def msiexec(self, *args: str) -> None:
        log = os.path.join(self.work, f"msiexec-{self.n + 1}.log")
        MSI_LOGS.append(log)
        self.run("msiexec", *args, "/qn", "/norestart", "/l*v", log, timeout=INSTALLER_TIMEOUT_S, log=log)

    def still_running(self, before: str) -> None:
        """Windows: the app's own processes still running before an install or uninstall (they hold its files) are recorded, not ended."""
        if self.kind in ("msi", "nsis") and self.side:
            left = app_processes(os.path.dirname(self.side))
            observe(f"processes of the installed app still running before {before}", left or "none")

    def install(self, path: str, downgrade: bool = False) -> str:
        path = os.path.abspath(path)
        if self.kind == "dmg":
            mnt, into = os.path.join(self.work, "mnt"), os.path.join(self.work, "install")
            os.makedirs(mnt, exist_ok=True)
            self.run("hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mnt, path)
            try:
                app = glob.glob(os.path.join(mnt, "*.app"))[0]
                target = os.path.join(into, os.path.basename(app))
                shutil.rmtree(target, ignore_errors=True)
                os.makedirs(into, exist_ok=True)
                shutil.copytree(app, target, symlinks=True)
            finally:
                self.run("hdiutil", "detach", mnt, "-quiet")
            self.side = os.path.join(target, "Contents", "MacOS", "redevops-sidecar")
        elif self.kind in ("msi", "nsis"):
            self.still_running("installing " + os.path.basename(path))
            if self.kind == "msi":
                self.msiexec("/i", path)
            else:
                self.run(path, "/S", timeout=INSTALLER_TIMEOUT_S)
            self.side = self._windows_sidecar()
        elif self.kind == "deb":
            self.run("sudo", "apt-get", "install", "-y", *(["--allow-downgrades"] if downgrade else []), path)
            self.side = "/usr/bin/redevops-sidecar"
        elif self.kind == "appimage":
            into = os.path.join(self.work, "appimage")
            shutil.rmtree(into, ignore_errors=True)
            os.makedirs(into)
            image = os.path.join(into, "app.AppImage")
            shutil.copy(path, image)
            os.chmod(image, 0o755)
            r = dp.run_bounded([image, "--appimage-extract"], timeout=300, cwd=into)
            if r.returncode != 0:
                raise RuntimeError(f"--appimage-extract {'did not end within 300 s' if r.returncode is None else f'exited {r.returncode}'}: {(r.stdout + r.stderr)[-500:]}")
            found = [p for p in glob.glob(os.path.join(into, "squashfs-root", "**", "redevops-sidecar"), recursive=True) if os.path.isfile(p)]
            self.side = found[0] if found else ""
        else:
            raise SystemExit("unknown kind " + self.kind)
        if not self.side or not os.path.isfile(self.side):
            raise RuntimeError("no installed sidecar after installing " + os.path.basename(path))
        return self.side

    @staticmethod
    def _windows_sidecar() -> str:
        found = []
        for base in (os.environ.get("ProgramFiles", ""), os.environ.get("LOCALAPPDATA", "")):
            if base:
                found += glob.glob(os.path.join(base, "*", "redevops-sidecar.exe")) + glob.glob(os.path.join(base, "Programs", "*", "redevops-sidecar.exe"))
        found = sorted(set(found))
        if len(found) != 1:
            raise RuntimeError(f"expected one installed sidecar, found {len(found)}: {[os.path.basename(os.path.dirname(f)) for f in found]}")
        return found[0]

    def uninstall(self, path: str) -> None:
        self.still_running("uninstalling")
        if self.kind == "msi":
            self.msiexec("/x", os.path.abspath(path))
        elif self.kind == "nsis":
            self.run(os.path.join(os.path.dirname(self.side), "uninstall.exe"), "/S", timeout=INSTALLER_TIMEOUT_S)
            end = time.monotonic() + 120
            while os.path.exists(self.side):                     # the NSIS uninstaller returns before it has finished
                if time.monotonic() >= end:
                    raise RuntimeError("timed out after 120 s waiting for the NSIS uninstaller to remove the sidecar")
                time.sleep(0.5)
        elif self.kind == "deb":
            name = self.run("dpkg-deb", "-f", os.path.abspath(path), "Package").stdout.strip()
            self.run("sudo", "apt-get", "remove", "-y", name)
        else:
            shutil.rmtree(os.path.join(self.work, "install" if self.kind == "dmg" else "appimage"), ignore_errors=True)



# ── the installation metadata in the registry (Windows msi and nsis) ────────────────────────────────────────────────
TAURI_CONF = os.path.join(HERE, "..", "..", "deploy", "launcher", "src-tauri", "tauri.conf.json")


def registry_identity(conf: str = TAURI_CONF) -> tuple:
    """(publisher, productName) from tauri.conf.json: the NSIS template writes Software\\<publisher>\\<productName>. Empty is an error, never a default."""
    with open(conf, encoding="utf-8") as fh:
        c = json.load(fh)
    publisher, product = str(c.get("bundle", {}).get("publisher") or ""), str(c.get("productName") or "")
    if not publisher or not product:
        raise RuntimeError(f"bundle.publisher or productName is empty in {conf}")
    return publisher, product


def registry_version(conf: str = TAURI_CONF) -> str:
    """`version` of tauri.conf.json (the version the checkout's installers carry)."""
    with open(conf, encoding="utf-8") as fh:
        v = str(json.load(fh).get("version") or "")
    if not v:
        raise RuntimeError(f"version is empty in {conf}")
    return v


def installer_version(path: str, fallback: str) -> tuple:
    """(version, source) the installer FILE says it is (`..._0.1.11_x64-setup.exe`), else the config's version."""
    m = re.search(r"_(\d+(?:\.\d+){1,3})_", os.path.basename(path or ""))
    if m:
        return m.group(1), f"the installer file name {os.path.basename(path)!r}"
    return fallback, "the version in tauri.conf.json"


def normalize_version(v: str) -> str:
    """Numeric form for comparing a DisplayVersion with the installer's version: components as integers, trailing zero components dropped, so an MSI's 4-part
    `0.1.11.0` equals `0.1.11`. A version that is not dotted integers is compared as the trimmed string."""
    try:
        parts = [int(x) for x in v.strip().split(".")]
    except ValueError:
        return v.strip()
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return ".".join(str(p) for p in parts)


def vendor_verdict(exists: bool, subkeys: list, values: list) -> tuple:
    """The vendor key must be gone unless something else lives under it: (ok, detail)."""
    if not exists:
        return True, "gone"
    if not subkeys and not values:
        return False, "the vendor key still exists and is empty"
    return True, f"kept because it is not empty: subkeys {sorted(subkeys)}, values {sorted(values)}"


def _read_key(path: str):
    """None when the key does not exist (FileNotFoundError and nothing else); else (default value, value names, subkey names). Any other OSError propagates."""
    import winreg
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
    except FileNotFoundError:
        return None
    with k:
        nsub, nval, _ = winreg.QueryInfoKey(k)
        names = [winreg.EnumValue(k, i)[0] for i in range(nval)]
        subs = [winreg.EnumKey(k, i) for i in range(nsub)]
        try:
            default = winreg.QueryValueEx(k, "")[0]
        except FileNotFoundError:
            default = None
    return default, names, subs


def _read_key_retry(path: str, tries: int = 5, delay: float = 0.3):
    """_read_key, tried again when the read fails: a key that the uninstaller is deleting right now can be 'marked for deletion' for a moment."""
    last = None
    for _ in range(tries):
        try:
            return _read_key(path)
        except OSError as e:
            last = e
            time.sleep(delay)
    raise last


def _uninstall_entries() -> list:
    """Every entry under the three Uninstall roots: (path, DisplayName, Publisher, lower-cased InstallLocation|UninstallString|DisplayIcon, DisplayVersion)."""
    import winreg
    uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    out = []
    for hive, hname, base in ((winreg.HKEY_CURRENT_USER, "HKCU", uninstall), (winreg.HKEY_LOCAL_MACHINE, "HKLM", uninstall),
                              (winreg.HKEY_LOCAL_MACHINE, "HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall")):
        try:
            root = winreg.OpenKey(hive, base)
        except OSError:
            continue
        with root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    name = winreg.EnumKey(root, i)
                    with winreg.OpenKey(root, name) as sub:
                        def val(n, sub=sub):
                            try:
                                return str(winreg.QueryValueEx(sub, n)[0])
                            except OSError:
                                return ""
                        out.append((hname + "\\" + base + "\\" + name, val("DisplayName"), val("Publisher"),
                                    "|".join(val(n) for n in ("InstallLocation", "UninstallString", "DisplayIcon")).lower(), val("DisplayVersion")))
                except OSError:
                    continue
    return out


def pick_installed_identity(entries: list, install_dir: str, product_hint: str) -> tuple:
    """(publisher, product, source, DisplayVersion) of the product installed in install_dir, from its own Uninstall entry; exactly one identity (the same entry under HKCU and
    HKLM, or under the 32-bit root, counts once) or an error. An MSI entry has no InstallLocation: the product name then decides."""
    needle = install_dir.rstrip("\\").lower()
    hits = [e for e in entries if needle and needle in e[3]] or [e for e in entries if product_hint and e[1] == product_hint]
    ids = sorted({(e[2], e[1]) for e in hits})
    if len(ids) != 1:
        raise RuntimeError(f"expected exactly one installed product entry for {install_dir!r} under Uninstall, found {len(ids)}: {[(e[0], e[1], e[2]) for e in hits]}")
    publisher, product = ids[0]
    if not publisher or not product:
        raise RuntimeError(f"the Uninstall entry for {install_dir!r} has an empty Publisher or DisplayName: {ids[0]}")
    versions = sorted({e[4] for e in hits})
    if len(versions) != 1:
        raise RuntimeError(f"the Uninstall entries of {product!r} carry different DisplayVersions: {[(e[0], e[4]) for e in hits]}")
    return publisher, product, "the installed product's own Uninstall entry " + hits[0][0], versions[0]


class Registry:
    """The install-location key of the installed product, checked on Windows for the msi and nsis kinds (a no-op elsewhere).

    The key names come from the INSTALLED product's own Uninstall entry (Publisher, DisplayName); for the candidate they must also equal tauri.conf.json of the checkout
    (a mismatch is a failed check that shows both and where each came from); the previous version's identity may be older, so it is used as found."""

    def __init__(self, kind: str):
        self.on = kind in ("msi", "nsis") and sys.platform == "win32"
        self.kind, self.seen = kind, False
        if self.on:
            self.conf = registry_identity()
            self.conf_version = registry_version()
            self._names(*self.conf)

    def _names(self, publisher: str, product: str) -> None:
        self.publisher, self.product = publisher, product
        self.vendor = "Software\\" + publisher
        self.key = self.vendor + "\\" + product

    @staticmethod
    def _same(a, b) -> bool:
        return str(a).rstrip("\\").lower() == str(b).rstrip("\\").lower()

    def installed(self, label: str, install_dir: str, previous: bool = False, installer: str = "") -> None:
        if not self.on:
            return
        try:
            publisher, product, source, display_version = pick_installed_identity(_uninstall_entries(), install_dir, self.conf[1])
        except RuntimeError as e:
            check(f"registry ({label}): the installed product's identity can be read from its Uninstall entry", False, e)
            return
        observe(f"registry ({label}): identity", {"tauri.conf.json of the checkout": list(self.conf), source: [publisher, product]})
        expected, expected_from = installer_version(installer, self.conf_version)
        observe(f"registry ({label}): DisplayVersion", {"installed": display_version, "expected": expected, "expected from": expected_from})
        if not previous:
            ok = (publisher, product) == tuple(self.conf)
            check(f"registry ({label}): the installed product's identity equals tauri.conf.json", ok, f"tauri.conf.json of the checkout: {self.conf}; {source}: {(publisher, product)}")
            self._names(publisher, product)          # what was installed decides which key is looked at
            # the identity is the same for the old and the new version: DisplayVersion is what shows the candidate wrote it (an MSI's 4-part 0.1.11.0 equals 0.1.11)
            check(f"registry ({label}): the Uninstall entry's DisplayVersion is the candidate's version", normalize_version(display_version) == normalize_version(expected),
                  f"DisplayVersion {display_version!r} ({source}); expected {expected!r} from {expected_from}")
        key = "Software\\" + publisher + "\\" + product
        try:
            got = _read_key_retry(key)
        except OSError as e:
            check(f"registry ({label}): the install-location key can be read", False, f"HKCU\\{key}: {e}")
            return
        check(f"registry ({label}): the install-location key exists", got is not None, f"HKCU\\{key} is absent")
        if got is None:
            return
        if not previous:
            self.seen = True
        observe(f"registry ({label}): HKCU\\{key}", {"(default)": got[0], "values": got[1]})
        if self.kind == "nsis":
            check(f"registry ({label}): its (default) value is the install folder", got[0] is not None and self._same(got[0], install_dir), [got[0], install_dir])

    def removed(self, install_dir: str, wait: int = 120) -> None:
        if not self.on:
            return
        check("registry: the product key was seen after an install, so the check after the uninstall is not vacuous", self.seen)
        end, err, state = time.monotonic() + wait, None, "unread"
        while True:                                                                  # the NSIS uninstaller removes the key at the very end of its run
            try:
                state, err = _read_key_retry(self.key), None
            except OSError as e:                                                     # still unreadable after the retries: not "gone"
                state, err = "unreadable", e
            if state is None or time.monotonic() >= end:
                break
            time.sleep(1)
        check("registry (after the uninstall): the install-location key is gone", state is None, f"HKCU\\{self.key} still exists or is unreadable: {err or state}")
        try:
            v = _read_key_retry(self.vendor)
        except OSError as e:
            check("registry (after the uninstall): the vendor key can be read", False, f"HKCU\\{self.vendor}: {e}")
            return
        ok, detail = vendor_verdict(v is not None, v[2] if v else [], v[1] if v else [])
        check("registry (after the uninstall): the vendor key is gone unless it holds something else", ok, f"HKCU\\{self.vendor}: {detail}")
        if ok and v is not None:
            observe("registry: the vendor key is kept", detail)

    @staticmethod
    def leftovers(install_dir: str) -> None:
        """INFO, not a check: what an old version installed and a later one drops is still under the folder after the uninstall."""
        left = []
        for root, dirs, files in os.walk(install_dir):
            left += [os.path.relpath(os.path.join(root, n), install_dir) for n in dirs + files]
        line = f"left under the install folder after the uninstall ({install_dir}): {len(left)} item(s): {' | '.join(sorted(left))[:3000]}"
        observe("install folder after the uninstall", {"folder": install_dir, "left": sorted(left)[:200]})
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write("INFO " + line + "\n")


# ── what the person sees ────────────────────────────────────────────────────────────────────────────────────────────
APPS = {"approved": ("upgrade-approved", "Upgrade approved"), "rejected": ("upgrade-rejected", "Upgrade rejected"), "waiting": ("upgrade-waiting", "Upgrade waiting")}


def definition(key: str) -> dict:
    app_id, name = APPS[key]
    return {**dp.definition(), "id": app_id, "name": name}


def snapshot(app: "dp.App", ids: dict) -> dict:
    _, approvals = app.person("/api/approvals")
    _, apps = app.person("/api/applications")
    cards = {}
    for key, rid in ids.items():
        s, card = app.person(f"/api/approvals/writes/{rid}")
        cards[key] = {"http": s, "state": card.get("state"), "waiting": card.get("waiting"), "title": card.get("title"), "digest": card.get("digest")}
    return {"waiting": sorted(c.get("title", "") for c in (approvals.get("waiting") or [])), "cards": cards,
            "apps": sorted(a.get("app_id", "") for a in (apps.get("applications") or []))}


def decide(app: "dp.App", rid: str, decision: str):
    _, card = app.person(f"/api/approvals/writes/{rid}")
    return app.person(f"/api/approvals/writes/{rid}/decision", "POST", {"decision": decision, "digest": card.get("digest", "")})


def seed(app: "dp.App") -> dict:
    _, projects = app.person("/api/projects")
    project = projects[0]["id"]
    note = "Call the Alvarez account about the renewal (upgrade probe)"
    s, saved = app.person(f"/api/projects/{project}/capture", "POST", {"content": note})
    check("previous: a note is saved", s == 200, [s, saved])
    s, made = app.person("/api/local-agents", "POST", {"name": "upgrade probe agent", "grants": ["projects.read", "apps.use", "apps.install"], "days": 30})
    if not check("previous: the person connects an agent that may propose installs", s == 200, [s, made]):
        raise RuntimeError("the previous version cannot connect such an agent")
    with open(made["token_file"], encoding="utf-8") as fh:
        token = fh.read().strip()
    ids = {}
    for n, key in enumerate(APPS):
        s, out = app.agent(token, "apps.request_install", definition=definition(key), idempotency_key=f"upgrade-probe-{n:06d}")
        ids[key] = (out.get("output") or {}).get("request_id", "")
        check(f"previous: the agent's proposal '{key}' waits and nothing is installed by it", s == 200 and (out.get("output") or {}).get("state") == "pending", [s, out])
    s, a = decide(app, ids["approved"], "approve")
    check("previous: the person approves one and it runs", s == 200 and a.get("state") == "executed_verified", [s, a])
    s, r = decide(app, ids["rejected"], "reject")
    check("previous: the person rejects one", s == 200 and r.get("state") == "rejected", [s, r])
    seen = snapshot(app, ids)
    ok = check("previous: one approval still waits, one application is installed", seen["waiting"] and len(seen["waiting"]) == 1 and seen["apps"] == ["upgrade-approved"], seen)
    for item in DATA_ITEMS:
        mark(item, "previous", ok)
    return {"project": project, "note": note, "agent": made.get("agent", {}).get("id"), "token": token, "ids": ids, "before": seen, "files": app.files()}


#: the person's workspace data, settings and credentials the upgrade checks follow (the rows of the matrix besides the model endpoint's)
DATA_ITEMS = ("data: every file the previous version saved", "data: a note", "data: decided approvals (approved, rejected)",
              "data: the application installed by approval", "data: an approval left waiting", "setting: a connected agent and its permissions",
              "credential: the agent's token")


def verify_upgraded(app: "dp.App", old: dict) -> None:
    ids, before = old["ids"], old["before"]
    lost = [f for f in old["files"] if f not in app.files() and not f.endswith(("-wal", "-shm", ".log")) and "/launch/" not in f and not f.endswith("gateway.json")]
    mark(DATA_ITEMS[0], "after the upgrade", check("upgrade: no file the previous version saved is gone", not lost, lost))
    _, kept = app.person(f"/api/projects/{old['project']}/capture")
    mark(DATA_ITEMS[1], "after the upgrade", check("upgrade: the note is there", isinstance(kept, list) and any(old["note"] in json.dumps(c) for c in kept), kept))
    _, agents = app.person("/api/local-agents")
    mine = [a for a in agents.get("agents", []) if a.get("id") == old["agent"]]
    agent_ok = check("upgrade: the agent is listed, active, with the same permissions", len(mine) == 1 and mine[0].get("active") and sorted(mine[0].get("grants", [])) == ["apps.install", "apps.use", "projects.read"], mine)
    mark(DATA_ITEMS[5], "after the upgrade", agent_ok)
    now = snapshot(app, ids)
    decided = True
    for key in ("approved", "rejected"):
        decided &= check(f"upgrade: the '{key}' decision is recorded as it was", now["cards"][key]["http"] == 200 and now["cards"][key]["state"] == before["cards"][key]["state"]
              and not now["cards"][key]["waiting"], [before["cards"][key], now["cards"][key]])
    mark(DATA_ITEMS[2], "after the upgrade", decided)
    mark(DATA_ITEMS[3], "after the upgrade", check("upgrade: the approved application is installed and the rejected one is not",
                                                   now["apps"] == before["apps"] == ["upgrade-approved"], now["apps"]))
    w0, w1 = before["cards"]["waiting"], now["cards"]["waiting"]
    waits = check("upgrade: the waiting approval still waits, with the same title and digest, and only it waits",
          w1["http"] == 200 and w1["waiting"] is True and w1["title"] == w0["title"] and w1["digest"] == w0["digest"] and now["waiting"] == before["waiting"], [w0, w1, now["waiting"]])
    mark(DATA_ITEMS[4], "after the upgrade", waits)
    _, today = app.person(f"/api/projects/{old['project']}/today")
    _, attention = app.person(f"/api/projects/{old['project']}/attention")
    _, said = app.person("/api/sidekick", "POST", {"ctx": {"project": old["project"]}, "text": "what needs me today?"})
    check("upgrade: Today, Attention and Sidekick report the waiting approval (the API; open screens are tested by their own browser gate)",
          (today.get("counts") or {}).get("needs_action") == 1 and sum(1 for x in attention if x.get("kind") == "approval") == 1
          and "waiting for you" in str(said.get("text", "")) and "Nothing needs you" not in str(said.get("text", "")),
          [today.get("headline"), len(attention) if isinstance(attention, list) else attention, str(said.get("text", ""))[:200]])
    status, again = app.agent(old["token"], "projects.list")
    mark(DATA_ITEMS[6], "after the upgrade", check("upgrade: the agent's token still works", status == 200 and again.get("status") == "ok", [status, again]))
    s, done = decide(app, ids["waiting"], "approve")
    asked = s == 200 and done.get("waiting") is True and done.get("title") == w0["title"] and any(
        c.get("label") == "Note" and str(c.get("value", "")).startswith("approve it again") for c in done.get("changes") or [])
    if asked:
        # An approval left waiting by a version before kernel 0.8.6 lacks the binding to target and attempt: the first yes is recorded,
        # invalidated, and asked again (UPGRADING, 0.8.5 to 0.8.6). The card must wait again, say why, and change nothing until decided.
        check("upgrade: the carried-over approval made before 0.8.6 is asked again, says why, and nothing is installed yet",
              snapshot(app, ids)["apps"] == ["upgrade-approved"], done)
        s, done = decide(app, ids["waiting"], "approve")
    check("upgrade: the carried-over approval can be decided in the candidate and runs", s == 200 and done.get("state") == "executed_verified", [s, done])
    s, twice = decide(app, ids["waiting"], "approve")
    check("upgrade: it cannot run twice", s == 409, [s, twice])
    s, replay = app.agent(old["token"], "apps.request_install", definition=definition("rejected"), idempotency_key="upgrade-probe-000001")
    after = snapshot(app, ids)
    check("upgrade: repeating the rejected proposal under its old idempotency key does not revive or install it",
          after["apps"] == ["upgrade-approved", "upgrade-waiting"] and after["cards"]["rejected"]["state"] == "rejected" and after["waiting"] == [], [s, replay, after])
    app.stop()
    app.start()
    kept_after = snapshot(app, ids)
    restarted = check("upgrade: after a restart every decision and application is kept", kept_after == after, [after, kept_after])
    for item in DATA_ITEMS[2:5]:
        mark(item, "after a restart", restarted)


# ── settings and credentials: a model endpoint the person authorized, and the keys it is used with ───────────────────────────────────
PROBE_MODEL = "probe-model"
KEPT_MODEL = "probe-model-kept"
KEY_ENV = "PROBE_MODEL_KEY"


def _fingerprint(value: str) -> str:
    """What the evidence says about a key or an Authorization header: a short digest, never the value."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


class KeyedModel:
    """A loopback model server that records, for each request, the digest of the Authorization header it got (never the header)."""

    def __init__(self):
        self.calls: list = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, raw: bytes):
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _record(self, method: str):
                outer.calls.append({"method": method, "path": self.path, "auth": _fingerprint(self.headers.get("Authorization", ""))})

            def do_GET(self):
                self._record("GET")
                self._send(json.dumps({"data": [{"id": PROBE_MODEL}, {"id": KEPT_MODEL}]}).encode())

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", 0) or 0))
                self._record("POST")
                self._send(json.dumps({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                                       "usage": {"prompt_tokens": 5, "completion_tokens": 1}}).encode())
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def used_with(self, key: str, since: int) -> bool:
        """A chat request since call `since` carried exactly ``Bearer <key>``."""
        want = _fingerprint("Bearer " + key)
        return any(c["method"] == "POST" and c["auth"] == want for c in self.calls[since:])


def endpoints(app: "dp.App") -> dict:
    """{id: (url, model, categories, key_env, key_stored)} of the model endpoints the person authorized; {} where the build has none."""
    s, view = app.person("/api/model-egress")
    if s != 200 or not isinstance(view, dict):
        return {}
    return {e["id"]: (e.get("url"), e.get("model"), tuple(e.get("categories") or ()), e.get("key_env"), bool(e.get("key_stored")))
            for e in view.get("endpoints") or [] if isinstance(e, dict) and e.get("id")}


def endpoint_works(app: "dp.App", model: KeyedModel, auth_id: str, key: str) -> tuple:
    """(ok, evidence): the app's own test of an authorized endpoint answered AND the model server received exactly that key."""
    n0 = len(model.calls)
    s, out = app.person(f"/api/model-egress/{auth_id}/test", "POST", {})
    test = (out or {}).get("test") if isinstance(out, dict) else None
    ok = s == 200 and isinstance(test, dict) and test.get("ok") is True and model.used_with(key, n0)
    return ok, {"http": s, "test_ok": (test or {}).get("ok") if isinstance(test, dict) else None, "words": str((test or {}).get("words", ""))[:160],
                "right_key_received": model.used_with(key, n0), "requests": len(model.calls) - n0}


def not_in_this_build(status: int, body: object) -> bool:
    """A route the build does not have: 404 or 405, or (app 0.1.7) the deny-by-default 403 of its authorization middleware, which names a
    route it has no policy for ("POST /api/model-egress has no authorization policy")."""
    return status in (404, 405) or (status == 403 and "has no authorization policy" in json.dumps(body))


def seed_settings(app: "dp.App", model: KeyedModel, project: str) -> dict:
    """The previous version: a model endpoint authorized for questions, its key named by a variable (the only way a key reached an app
    before the credential store). A build without model endpoints (app 0.1.7) has nothing of this to keep: that is said, not passed."""
    seen, view = app.person("/api/model-egress")
    s, made = (seen, view) if seen != 200 else app.person("/api/model-egress", "POST", {"url": model.url, "categories": ["question"], "model": PROBE_MODEL,
                                                                                     "key_env": KEY_ENV, "note": "upgrade probe", "save_anyway": True})
    if not_in_this_build(seen, view) or not_in_this_build(s, made):
        observe("previous: this version has no model endpoints (nothing of that kind to keep)", [seen, view if seen != 200 else "", s])
        for item in ("setting: the model endpoint the person authorized", "credential: the key it is used with (named variable)"):
            mark(item, "previous", None, "not in this version")
        return {}
    auth = ((made or {}).get("authorization") or {}).get("id") if isinstance(made, dict) else None
    check("previous: the person authorizes a model endpoint for questions, its key named by a variable", s == 200 and bool(auth), [s, made])
    mark("setting: the model endpoint the person authorized", "previous", s == 200 and bool(auth))
    mark("credential: the key it is used with (named variable)", "previous", None, "named; the previous version has no test of it")
    return {"endpoint": auth, "endpoints": endpoints(app)} if auth else {}


def verify_settings(app: "dp.App", model: KeyedModel, old: dict, env_key: str, phase: str) -> None:
    """The candidate after the upgrade: the endpoint and its key are kept and work."""
    if not old.get("endpoint"):
        return
    now = endpoints(app)
    same = {k: v for k, v in now.items() if k == old["endpoint"]} == {k: v for k, v in old["endpoints"].items() if k == old["endpoint"]}
    check(f"{phase}: the model endpoint the person authorized is kept as it was (address, model, what it may receive, its key's variable)", same,
          [old["endpoints"], now])
    mark("setting: the model endpoint the person authorized", phase, same)
    ok, ev = endpoint_works(app, model, old["endpoint"], env_key)
    check(f"{phase}: that endpoint still works with its key: the app's test answers and the model server received exactly that key", ok, ev)
    mark("credential: the key it is used with (named variable)", phase, ok)


def keep_credential(app: "dp.App", model: KeyedModel, kept_key: str) -> dict:
    """The candidate: a key typed into the app is kept in its encrypted credential store (the launcher's key opens it) and used."""
    check("candidate: the credential store is opened with the launcher's key (serve --credentials-key-on-stdin)", app.key_sent,
          "this build's serve does not take --credentials-key-on-stdin")
    s, made = app.person("/api/model-egress", "POST", {"url": model.url, "categories": ["question"], "model": KEPT_MODEL, "key": kept_key,
                                                        "note": "upgrade probe: a kept key"})
    auth = ((made or {}).get("authorization") or {}) if isinstance(made, dict) else {}
    kept = s == 200 and auth.get("key_stored") is True and kept_key not in json.dumps(made)
    check("candidate: a model key typed into the app is kept, encrypted (key_stored), never shown back", kept,
          [s, {k: auth.get(k) for k in ("id", "key_stored")}] if kept else [s, credential_evidence(app, made, kept_key)])
    ok, ev = endpoint_works(app, model, auth.get("id", ""), kept_key) if auth.get("id") else (False, "not kept")
    check("candidate: the kept key is used: the model server received exactly it", ok, ev)
    mark("credential: a key kept in the candidate's encrypted store", "after the upgrade", ok)
    return {"endpoint": auth.get("id", ""), "key": kept_key}


def person_home(work: str) -> str:
    """Where the person's per-user folders are (HOME, APPDATA, LOCALAPPDATA of the app). On Windows that is under the user's profile
    directory, as a person's AppData is: the app keeps keys only in a store under the profile (a key-check file outside it is not shown to
    be private, so the store stays closed). A runner's work folder (D:\\a\\_temp) is outside the profile."""
    if sys.platform == "win32":
        profile = os.environ.get("USERPROFILE", "")
        if profile and not os.path.normcase(os.path.abspath(work)).startswith(os.path.normcase(os.path.abspath(profile)) + os.sep):
            return os.path.join(profile, "AppData", "Local", "Temp", "upgrade-probe-home")
    return os.path.join(work, "home")


def credential_evidence(app: "dp.App", made: object, secret: str) -> dict:
    """Why a key was not kept, in the app's own words: the refusal, the credential store's state as the Model view reads it, and the app's log
    lines about the store. The key itself is never part of it (removed wherever it would appear)."""
    s, got = app.person("/api/model-egress")
    lines = []
    try:
        with open(getattr(app, "log_path", "") or os.devnull, encoding="utf-8", errors="replace") as fh:
            lines = [ln.strip()[:300] for ln in fh if "credential" in ln.lower() or "traceback" in ln.lower() or "error" in ln.lower()][-12:]
    except OSError:
        pass
    ev = {"refusal": (made or {}).get("detail", made) if isinstance(made, dict) else made,
          "credentials": (got or {}).get("credentials") if s == 200 and isinstance(got, dict) else [s, got],
          "key_sent_on_the_tether": app.key_sent, "log": lines}
    return json.loads(json.dumps(ev).replace(secret, "<the key>")) if secret else ev


def prefs_of(app: "dp.App", project: str):
    s, got = app.person(f"/api/projects/{project}/today/notifications")
    return (got or {}).get("prefs") if s == 200 and isinstance(got, dict) else None


def set_prefs(app: "dp.App", project: str) -> dict:
    """The candidate: the person's notification settings (kept by the installed app from 0.1.12)."""
    want = {"enabled": False, "quiet_start": 22, "quiet_end": 7, "tz_offset_minutes": 330}
    s, got = app.person(f"/api/projects/{project}/today/notification-prefs", "PUT", want)
    ok = s == 200 and all((got or {}).get(k) == v for k, v in want.items())
    check("candidate: the person changes their notification settings (off, quiet 22-7, UTC+05:30)", ok, [s, got])
    mark("setting: notification settings (kept by the app from 0.1.12)", "after the upgrade", ok)
    return prefs_of(app, project) or {}


def settings_state(app: "dp.App", project: str) -> dict:
    return {"endpoints": endpoints(app), "prefs": prefs_of(app, project)}


def write_result(a, kind: str) -> int:
    failed = sum(r["status"] == "fail" for r in RESULTS)
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump({"platform": platform.platform(), "machine": platform.machine(), "kind": kind, "previous": os.path.basename(a.previous),
                   "candidate": os.path.basename(a.candidate), "results": RESULTS, "observations": OBSERVATIONS, "matrix": MATRIX,
                   "summary": {"pass": len(RESULTS) - failed, "fail": failed}}, fh, indent=1)
    print(f"{len(RESULTS) - failed} passed, {failed} failed", flush=True)
    return failed


def watchdog(seconds: float, a) -> None:
    """If the run has not ended after `seconds`: print every thread's stack and the evidence, record a failed check, write the result, end
    the processes the run started (msiexec, the app) and exit. Never a silent wait for the job's timeout."""
    def fire():
        print(f"WATCHDOG: the run did not end within {seconds / 60:.0f} minutes; every thread's stack:", flush=True)
        faulthandler.dump_traceback(file=sys.stdout, all_threads=True)
        evidence = hang_evidence("the run's deadline")
        print(evidence, flush=True)
        check("the run ended within its deadline", False, evidence[-1500:])
        try:
            write_result(a, a.kind)
        finally:
            if sys.platform == "win32":
                for image in ("msiexec.exe", "agentic-r0prime.exe", "redevops-sidecar.exe", "rails-mcp.exe"):
                    print(_bounded(["taskkill", "/IM", image, "/T", "/F"]), flush=True)
            os._exit(1)
    t = threading.Timer(seconds, fire)
    t.daemon = True
    t.start()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--kind", required=True, choices=("dmg", "msi", "nsis", "deb", "appimage"))
    ap.add_argument("--previous", required=True)
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-downgrade", action="store_true", help="skip the downgrade observation (it is then recorded as not run)")
    ap.add_argument("--deadline-minutes", type=float, default=16.0,
                    help="the whole run's limit, inside the step's own timeout: past it the run ends with the evidence and a failed check")
    a = ap.parse_args(argv)
    watchdog(a.deadline_minutes * 60, a)
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    home = person_home(work)
    shutil.rmtree(home, ignore_errors=True)
    inst = Installer(a.kind, work)
    app = None
    model = KeyedModel()
    env_key, kept_key = "probe-" + secrets.token_urlsafe(24), "kept-" + secrets.token_urlsafe(24)    # dummy keys: never printed, only digests
    store_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")               # the launcher's key, the same every start
    extra = {KEY_ENV: env_key}

    def App(side: str) -> "dp.App":
        return dp.App(side, home, extra_env=extra, credentials_key=store_key)
    try:
        reg = Registry(a.kind)
        app = App(inst.install(a.previous))
        reg.installed("previous install", os.path.dirname(inst.side), previous=True, installer=a.previous)
        app.start()
        old = seed(app)
        old["settings"] = seed_settings(app, model, old["project"])
        app.stop()
        app = App(inst.install(a.candidate))
        reg.installed("after the upgrade to the candidate", os.path.dirname(inst.side), installer=a.candidate)
        app.start()
        verify_upgraded(app, old)
        verify_settings(app, model, old["settings"], env_key, "after the upgrade")
        kept = keep_credential(app, model, kept_key)
        prefs = set_prefs(app, old["project"])
        state = settings_state(app, old["project"])
        app.stop()
        app.start()
        again = settings_state(app, old["project"])
        same = check("after a restart: the model endpoints and notification settings are as they were", again == state, [state, again])
        mark("setting: notification settings (kept by the app from 0.1.12)", "after a restart", same and again["prefs"] == prefs)
        if old["settings"]:
            mark("setting: the model endpoint the person authorized", "after a restart", same)
            ok, ev = endpoint_works(app, model, old["settings"]["endpoint"], env_key)
            mark("credential: the key it is used with (named variable)", "after a restart",
                 check("after a restart: the endpoint authorized before the upgrade still works with its key", ok, ev))
        ok, ev = endpoint_works(app, model, kept["endpoint"], kept_key) if kept["endpoint"] else (False, "no kept key")
        mark("credential: a key kept in the candidate's encrypted store", "after a restart",
             check("after a restart: the key kept in the encrypted store still works (the store reopened with the launcher's key)", ok, ev))
        final = snapshot(app, old["ids"])
        final_files = app.files()
        app.stop()
        if a.no_downgrade:
            observe("downgrade", "not run (--no-downgrade)")
        else:
            went_back = False
            try:
                back = App(inst.install(a.previous, downgrade=True))
                went_back = True
                observe("downgrade: the installer accepts installing the previous version over the candidate", True)
            except Hung:
                raise                                              # a hang is a failure of the run, not the installer's answer
            except Exception as e:  # noqa: BLE001
                observe("downgrade: the installer accepts installing the previous version over the candidate", f"no: {e}"[:400])
            down = "after the downgrade (previous version)"
            if went_back:
                lost = [f for f in final_files if f not in dp.App.files(back) and not f.endswith(("-wal", "-shm", ".log")) and "/launch/" not in f
                        and not f.endswith("gateway.json")]
                ok = check("downgrade: installing the previous version deletes nothing the person saved", not lost, lost)
                for item in DATA_ITEMS[:5]:
                    mark(item, down, ok)
                try:
                    back.start()
                    app = back
                    observe("downgrade: the previous version starts on the candidate's data", True)
                    got = snapshot(back, old["ids"])
                    observe("downgrade: the previous version shows the same approvals, decisions and applications", True if got == final else {"candidate": final, "previous": got})
                    seen = settings_state(back, old["project"])
                    observe("downgrade: what the previous version shows of the settings (it has no credential store: a key kept there is not usable by it)",
                            {"endpoints": len(seen["endpoints"]), "same_endpoints": seen["endpoints"] == state["endpoints"],
                             "notification_settings_same": seen["prefs"] == state["prefs"]})
                    for item in ("setting: the model endpoint the person authorized", "setting: notification settings (kept by the app from 0.1.12)",
                                 "credential: a key kept in the candidate's encrypted store"):
                        mark(item, down, None, "the previous version's view is recorded, not required (downgrade is not a documented feature)")
                    back.stop()
                except (Exception, SystemExit) as e:  # noqa: BLE001 - data_probe.App.start exits when the app does not start
                    observe("downgrade: the previous version starts on the candidate's data", f"no: {e}"[:600])
                    if back.proc is not None:
                        back.stop()
            app = App(inst.install(a.candidate))
            app.start()
            fwd = "after going forward again"
            got = snapshot(app, old["ids"])
            ok = check("after going back and forward again, every decision and application the candidate had is still there", got == final, [final, got])
            for item in DATA_ITEMS[2:5]:
                mark(item, fwd, ok)
            now = settings_state(app, old["project"])
            ok = check("after going back and forward again, the model endpoints are as they were", now["endpoints"] == state["endpoints"], [state, now])
            if old["settings"]:
                mark("setting: the model endpoint the person authorized", fwd, ok)
                ok2, ev = endpoint_works(app, model, old["settings"]["endpoint"], env_key)
                mark("credential: the key it is used with (named variable)", fwd,
                     check("after going back and forward again, the endpoint authorized before the upgrade works with its key", ok2, ev))
            mark("setting: notification settings (kept by the app from 0.1.12)", fwd,
                 check("after going back and forward again, the notification settings are as they were", now["prefs"] == state["prefs"], [state["prefs"], now["prefs"]]))
            ok, ev = endpoint_works(app, model, kept["endpoint"], kept_key) if kept["endpoint"] else (False, "no kept key")
            mark("credential: a key kept in the candidate's encrypted store", fwd,
                 check("after going back and forward again, the key kept in the encrypted store works", ok, ev))
            status, again_ = app.agent(old["token"], "projects.list")
            mark(DATA_ITEMS[6], fwd, check("after going back and forward again, the agent's token works", status == 200 and again_.get("status") == "ok", [status, again_]))
            app.stop()
        folder = os.path.dirname(inst.side)
        inst.uninstall(a.candidate)
        check("uninstall: the installed service program is gone", not os.path.exists(inst.side), inst.side)
        try:                                                       # a failure here is recorded and the checks after it still run
            reg.removed(folder)
            if reg.on:
                reg.leftovers(folder)
        except Exception as e:  # noqa: BLE001
            check("registry: the checks after the uninstall ran", False, f"{type(e).__name__}: {e}")
        kept = [os.path.basename(f) for _, _, fs in os.walk(home) for f in fs]
        check("uninstall: the person's approval and application stores are still there", all(n in kept for n in ("requests.sqlite", "apps.sqlite", "capture.db", "agents.json")), sorted(set(kept))[:30])
    except (Exception, SystemExit) as e:  # noqa: BLE001 - a run that stops is a failed run, recorded
        check("the run reached its end", False, f"{type(e).__name__}: {e}")
    finally:
        if app is not None and app.proc is not None and app.proc.poll() is None:
            app.stop()
        failed = write_result(a, a.kind)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
