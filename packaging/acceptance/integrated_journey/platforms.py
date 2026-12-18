"""Install, start, restart and remove the product build on each platform of the integrated journey (standard library only).

  macos-dmg     the desktop DMG: attached read-only, the app copied out (as a person drags it), the copy's sidecar started as the
                launcher starts it. HOME is a scratch folder; the login Keychain is never used (null keyring backend).
  macos-store   the assembled Mac App Store app: a copy under a SCRATCH bundle id (io.redevops.sandboxspike.*), ad hoc signed with the
                Store entitlements by packaging/macos/sandbox_ui_check.py prepare(), started sandboxed with HOME = its scratch
                container, exactly as LaunchServices starts a Store app. The real Store container is never touched.
  linux-deb     apt-get install of the .deb (in a VM or a CI runner: it needs root), /usr/bin/redevops-sidecar.
  linux-snap    snap install --dangerous of the .snap, the sidecar run inside the snap's strict confinement (snap run --shell).
  windows-msi   msiexec /i /qn; windows-nsis: the setup with /S. The installed redevops-sidecar.exe.

The launcher window itself is not driven: no WebDriver exists for WKWebView, and the desktop acceptance already covers the launcher
window per OS (required_gates.json never_covered). Everything the person does happens in the app's UI, in a real browser, served by the
installed sidecar, which is what the launcher opens.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import secrets
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

PLATFORMS = ("macos-dmg", "macos-store", "linux-deb", "linux-snap", "windows-msi", "windows-nsis")
#: the variant names of required_gates.json each platform's evidence is filed under
VARIANT = {"macos-dmg": "macos-arm64 (dmg)", "macos-store": "macos-arm64 (Mac App Store)", "linux-deb": "linux-{arch} (deb)",
           "linux-snap": "linux-{arch} (snap)", "windows-msi": "windows-x64 (msi)", "windows-nsis": "windows-x64 (nsis exe)"}
SCRATCH_PREFIX = "io.redevops.sandboxspike."
STORE_BUNDLE_ID = SCRATCH_PREFIX + "isuitef"
LAUNCH_RE = re.compile(r"(https?://127\.0\.0\.1:\d+)/#lc=([A-Za-z0-9_-]+)")


class PlatformError(RuntimeError):
    pass


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def free_ports(n: int) -> List[int]:
    socks, out = [], []
    for _ in range(n):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        socks.append(s)
        out.append(s.getsockname()[1])
    for s in socks:
        s.close()
    return out


def linux_arch() -> str:
    m = os.uname().machine if hasattr(os, "uname") else ""
    return "arm64" if m in ("aarch64", "arm64") else "amd64"


def variant_of(platform_: str) -> str:
    return VARIANT[platform_].format(arch=linux_arch())


def _run(argv: List[str], log: Path, timeout: int = 900, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
    with log.open("a", encoding="utf-8") as f:
        f.write(f"$ {' '.join(argv)}\nexit {r.returncode}\n{r.stdout[-4000:]}\n{r.stderr[-4000:]}\n")
    return r


@dataclass
class Installed:
    platform: str
    installer: Path
    installer_sha256: str
    sidecar_argv: List[str]                      # how to run the installed sidecar (a path, or snap run ...)
    sidecar_path: Optional[Path]                 # the binary on disk, when there is one to hash
    app_dir: Optional[Path] = None
    store_home: Optional[Path] = None
    facts: Dict[str, Any] = field(default_factory=dict)
    credentials_key: str = field(default="", repr=False)   # the Store build's scratch store key: memory only, never in evidence

    @property
    def sidecar_sha256(self) -> str:
        return sha256_file(self.sidecar_path) if self.sidecar_path and self.sidecar_path.is_file() else ""


@dataclass
class Running:
    proc: subprocess.Popen
    origin: str
    launch_url: str
    home: Path
    log: Path
    agent_ports: List[int]
    started_s: float
    facts: Dict[str, Any] = field(default_factory=dict)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self, timeout: int = 60) -> Dict[str, Any]:
        """Close the tether (stdin), as the launcher does when it goes away, and wait. Returns how it stopped."""
        out: Dict[str, Any] = {}
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            out["exit_code"] = self.proc.wait(timeout)
            out["stopped_by"] = "tether closed"
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                out["exit_code"] = self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                out["exit_code"] = self.proc.wait(10)
            out["stopped_by"] = "terminated after the tether was closed"
        return out


# ── install ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def install(platform_: str, installer: Path, work: Path, repo: Path) -> Installed:
    work.mkdir(parents=True, exist_ok=True)
    log = work / "install.log"
    if not installer.exists():
        raise PlatformError(f"no installer at {installer}")
    isha = sha256_file(installer) if installer.is_file() else _dir_digest(installer)
    if platform_ == "macos-dmg":
        mnt = work / "mnt"
        mnt.mkdir(exist_ok=True)
        r = _run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", str(mnt), str(installer)], log)
        if r.returncode != 0:
            raise PlatformError(f"hdiutil attach exited {r.returncode}")
        try:
            apps = sorted(mnt.glob("*.app"))
            if len(apps) != 1:
                raise PlatformError(f"expected one .app in the DMG, found {len(apps)}")
            dest = work / "Applications"
            dest.mkdir(exist_ok=True)
            r = _run(["/usr/bin/ditto", str(apps[0]), str(dest / apps[0].name)], log)
            if r.returncode != 0:
                raise PlatformError("copying the app out of the DMG failed")
        finally:
            _run(["/usr/bin/hdiutil", "detach", str(mnt)], log)
        app = dest / apps[0].name
        side = app / "Contents" / "MacOS" / "redevops-sidecar"
        if not side.is_file():
            raise PlatformError(f"{app.name} has no Contents/MacOS/redevops-sidecar")
        sig = _run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], log)
        return Installed(platform_, installer, isha, [str(side)], side, app_dir=app,
                         facts={"app": app.name, "signature": "valid" if sig.returncode == 0 else "none or invalid (a candidate is unsigned)",
                                "version": _plist_version(app)})
    if platform_ == "macos-store":
        if not installer.is_dir() or installer.suffix != ".app":
            raise PlatformError("the Store build is given as the assembled .app (packaging/macos/build-mas.sh output)")
        chk = _load(repo / "packaging" / "macos" / "sandbox_ui_check.py", "sandbox_ui_check")
        mb = getattr(chk, "mas_bundle", None)
        if mb is not None and hasattr(mb, "tree_digest"):
            isha = mb.tree_digest(installer)            # the identity mas_bundle.py digest gives the assembled app (APP-DIGEST)
        sw = work / "store"
        if sw.exists():
            raise PlatformError(f"{sw} exists: use a new --out")
        sw.mkdir(parents=True)
        container = Path.home() / "Library" / "Containers" / STORE_BUNDLE_ID
        if container.exists():
            # a previous run's scratch container: ONLY this scratch id, never the real app's
            shutil.rmtree(container, ignore_errors=True)
        exe = Path(chk.prepare(installer.resolve(), sw, STORE_BUNDLE_ID))
        return Installed(platform_, installer, isha, [str(exe)], exe.parent / "redevops-sidecar", app_dir=exe.parents[2], store_home=container / "Data",
                         facts={"bundle_id": STORE_BUNDLE_ID, "signed_copy": str(exe.parents[2]), "version": _plist_version(exe.parents[2]),
                                "digest": "mas_bundle.tree_digest" if mb is not None else "file list sha256"})
    if platform_ == "linux-deb":
        pkg = _run(["dpkg-deb", "-f", str(installer), "Package"], log).stdout.strip()
        r = _run(["sudo", "-n", "apt-get", "install", "-y", str(installer.resolve())], log, timeout=1800,
                 env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
        if r.returncode != 0:
            raise PlatformError(f"apt-get install exited {r.returncode} (see {log})")
        side = Path("/usr/bin/redevops-sidecar")
        if not side.is_file():
            raise PlatformError("/usr/bin/redevops-sidecar is not there after the install")
        return Installed(platform_, installer, isha, [str(side)], side, facts={"package": pkg})
    if platform_ == "linux-snap":
        r = _run(["sudo", "-n", "snap", "install", "--dangerous", str(installer.resolve())], log, timeout=1800)
        if r.returncode != 0:
            raise PlatformError(f"snap install exited {r.returncode} (see {log})")
        name = "railsapps"
        _run(["sudo", "-n", "snap", "connect", f"{name}:docker", "docker:docker-daemon"], log)   # what a person grants for the suite
        side = Path(f"/snap/{name}/current/usr/bin/redevops-sidecar")
        argv = ["snap", "run", "--shell", name, "-c", 'exec "$SNAP/usr/bin/redevops-sidecar" "$@"', "sidecar"]
        return Installed(platform_, installer, isha, argv, side, facts={"snap": name})
    if platform_ in ("windows-msi", "windows-nsis"):
        if platform_ == "windows-msi":
            r = _run(["msiexec", "/i", str(installer.resolve()), "/qn", "/norestart"], log, timeout=1800)
        else:
            r = _run([str(installer.resolve()), "/S"], log, timeout=1800)
        if r.returncode != 0:
            raise PlatformError(f"the installer exited {r.returncode}")
        found = []
        for root in (os.environ.get("ProgramFiles", ""), os.environ.get("LOCALAPPDATA", "")):
            if root and Path(root).is_dir():
                found += [p for p in Path(root).rglob("redevops-sidecar.exe")]
        if len(found) != 1:
            raise PlatformError(f"expected one installed redevops-sidecar.exe, found {len(found)}")
        return Installed(platform_, installer, isha, [str(found[0])], found[0], app_dir=found[0].parent)
    raise PlatformError(f"unknown platform {platform_}")


def _plist_version(app: Path) -> str:
    try:
        import plistlib
        return str(plistlib.loads((app / "Contents" / "Info.plist").read_bytes()).get("CFBundleShortVersionString", ""))
    except Exception:  # noqa: BLE001
        return ""


def _dir_digest(d: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(x for x in d.rglob("*") if x.is_file() and not x.is_symlink()):
        h.update(str(p.relative_to(d)).encode() + b"\0" + sha256_file(p).encode() + b"\n")
    return h.hexdigest()


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── start ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def base_env(home: Path) -> Dict[str, str]:
    """The sidecar's environment: an allowlist, a scratch HOME, no keyring (never the login Keychain or a desktop secret service)."""
    tmp = os.environ.get("TMPDIR") or os.environ.get("TEMP") or "/tmp"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "USERPROFILE": str(home), "LANG": "C.UTF-8",
           "APPDATA": str(home / "AppData"), "LOCALAPPDATA": str(home / "Local"), "XDG_DATA_HOME": str(home / ".local" / "share"),
           "XDG_STATE_HOME": str(home / ".local" / "state"), "XDG_CONFIG_HOME": str(home / ".config"), "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp,
           "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "REDEVOPS_SECRETS_NO_KEYRING": "1", "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
    for k in ("DOCKER_HOST", "PROJECTS_UI_DIR", "DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return {k: v for k, v in env.items() if v != "" or k == "SYSTEMROOT"}


def serve_takes(inst: Installed, flag: str, env: Dict[str, str]) -> bool:
    """Whether this build's ``serve`` accepts a flag (its usage text names it); asked once per installation."""
    known = inst.facts.setdefault("serve_flags", {})
    if flag not in known:
        try:
            r = subprocess.run(inst.sidecar_argv + ["serve", "--help"], capture_output=True, timeout=120, env=env)
            known[flag] = flag in (r.stdout + r.stderr).decode("utf-8", "replace")
        except (OSError, subprocess.TimeoutExpired):
            known[flag] = False
    return known[flag]


def key_record(inst: Installed, mode: str = "same") -> bytes:
    """The credential store's key record, as every launcher sends it first on the tether. A launcher takes the key from the OS
    secret store; this harness never touches one (no Keychain, no Secret Service), so it holds a random key of its own for the
    journey, the same on restart as the OS store would give, in memory only. Only the key field: a sidecar older than the
    ``credentials_store`` field refuses a record that has it."""
    if mode == "none":                       # the OS store was locked or refused: the launcher starts the sidecar and sends no key
        return b""
    if not inst.credentials_key:
        inst.credentials_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    key = inst.credentials_key if mode == "same" else base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    return json.dumps({"credentials_key": key}).encode() + b"\n"   # "other": a NEW key, as an OS store that lost or replaced its item gives


def start(inst: Installed, home: Path, log: Path, agent_ports: List[int], extra_env: Optional[Dict[str, str]] = None, timeout: int = 240,
          key_mode: str = "same") -> Running:
    """Start the installed sidecar as its launcher does and return the launch URL (one-time code) it hands the window."""
    home.mkdir(parents=True, exist_ok=True)
    env = base_env(inst.store_home if inst.store_home else home)
    port = free_ports(1)[0]
    env.update({"PROJECTS_PORT": str(port), "PROJECTS_HOST": "127.0.0.1", "AGENTIC_OS_AGENT_PORTS": ",".join(map(str, agent_ports))})
    env.update(extra_env or {})
    t0 = time.time()
    lf = log.open("ab")
    if inst.platform == "macos-store":
        env.update({"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "PROJECTS_PORT": "0", "PROJECTS_BASE_PATH": "", "AGENTIC_OS_HANDOFF": "stdout",
                    "AGENTIC_OS_HANDOFF_LAUNCH_CODE": "1"})
        p = subprocess.Popen(inst.sidecar_argv + ["serve", "--exit-on-stdin-eof", "--folder-grants-on-stdin", "--credentials-key-on-stdin"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=lf, env=env)
        line = b""
        deadline = time.time() + timeout
        while not line.endswith(b"\n") and time.time() < deadline and p.poll() is None:
            r, _, _ = select.select([p.stdout], [], [], 0.5)
            if r:
                ch = os.read(p.stdout.fileno(), 65536)
                if not ch:
                    break
                line += ch
        if not line.strip():
            p.kill()
            raise PlatformError(f"the Store sidecar wrote no hand-off record within {timeout} s (exit {p.poll()}; log {log})")
        rec = json.loads(line.split(b"\n", 1)[0])
        p.stdin.write(key_record(inst, key_mode))       # as the Store launcher does: the store's key first, then the folder grants
        p.stdin.write(b'{"folder_grants": []}\n')     # the Store launcher's start-up record: no folder chosen
        p.stdin.flush()
        origin = f"http://127.0.0.1:{int(rec['port'])}"
        facts = {"handoff_keys": sorted(rec), "credentials_key_sent": key_mode != "none", "key_mode": key_mode}
        try:
            chk = sys.modules.get("sandbox_ui_check")
            if chk is not None:
                kids = chk._children(p.pid)
                facts["sandboxed"] = {"host": chk.is_sandboxed(p.pid), "sidecar": [chk.is_sandboxed(k) for k in kids]}
        except Exception as e:  # noqa: BLE001 - recorded
            facts["sandboxed"] = f"not determined: {type(e).__name__}"
        return Running(p, origin, f"{origin}/#lc={rec.get('launch_code', '')}", Path(env["HOME"]), log, agent_ports, round(time.time() - t0, 1), facts)
    with_key = serve_takes(inst, "--credentials-key-on-stdin", env)     # every desktop build's launcher sends the key once it can
    p = subprocess.Popen(inst.sidecar_argv + ["serve", "--exit-on-stdin-eof"] + (["--credentials-key-on-stdin"] if with_key else []),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    if with_key:
        p.stdin.write(key_record(inst, key_mode))
        p.stdin.flush()
    buf: List[str] = []

    def pump() -> None:
        for raw in iter(p.stdout.readline, b""):
            lf.write(raw)
            lf.flush()
            buf.append(raw.decode("utf-8", "replace"))
    threading.Thread(target=pump, daemon=True).start()
    deadline = time.time() + timeout
    while time.time() < deadline and p.poll() is None:
        m = LAUNCH_RE.search("".join(buf))
        if m:
            return Running(p, m.group(1), m.group(0), home, log, agent_ports, round(time.time() - t0, 1), {"credentials_key_sent": with_key and key_mode != "none", "key_mode": key_mode})
        time.sleep(0.5)
    if p.poll() is None:
        p.kill()
    raise PlatformError(f"the sidecar printed no launch URL within {timeout} s (exit {p.poll()}; log {log})")


# ── remove ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def processes_from(path: str) -> List[str]:
    if os.name == "nt":
        r = subprocess.run(["powershell", "-NoProfile", "-Command", f"Get-Process | Where-Object {{ $_.Path -eq '{path}' }} | ForEach-Object {{ $_.Id }}"],
                           capture_output=True, text=True)
        return r.stdout.split()
    r = subprocess.run(["pgrep", "-f", path], capture_output=True, text=True)
    return r.stdout.split()


def uninstall(inst: Installed, work: Path) -> Dict[str, Any]:
    log = work / "uninstall.log"
    out: Dict[str, Any] = {}
    side = str(inst.sidecar_path) if inst.sidecar_path else ""
    out["running_before_removal"] = processes_from(side) if side else []
    if inst.platform in ("macos-dmg", "macos-store"):
        if inst.app_dir and inst.app_dir.exists():
            shutil.rmtree(inst.app_dir)
        if inst.platform == "macos-store":
            for d in (work / "store",):
                shutil.rmtree(d, ignore_errors=True)
            c = Path.home() / "Library" / "Containers" / STORE_BUNDLE_ID
            assert c.name.startswith(SCRATCH_PREFIX)
            shutil.rmtree(c, ignore_errors=True)
            out["scratch_container_left"] = c.exists()
        out["app_left"] = bool(inst.app_dir and inst.app_dir.exists())
    elif inst.platform == "linux-deb":
        r = _run(["sudo", "-n", "apt-get", "remove", "-y", inst.facts.get("package", "")], log, env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
        out["remove_exit"] = r.returncode
        out["app_left"] = Path("/usr/bin/redevops-sidecar").exists()
    elif inst.platform == "linux-snap":
        r = _run(["sudo", "-n", "snap", "remove", "--purge", inst.facts.get("snap", "railsapps")], log)
        out["remove_exit"] = r.returncode
        out["app_left"] = Path("/snap/railsapps/current").exists()
    elif inst.platform == "windows-msi":
        r = _run(["msiexec", "/x", str(inst.installer.resolve()), "/qn", "/norestart"], log)
        out["remove_exit"] = r.returncode
        out["app_left"] = bool(inst.sidecar_path and inst.sidecar_path.exists())
    elif inst.platform == "windows-nsis":
        un = inst.app_dir / "uninstall.exe" if inst.app_dir else None
        if un and un.is_file():
            r = _run([str(un), "/S"], log)
            out["remove_exit"] = r.returncode
            for _ in range(60):
                if not (inst.sidecar_path and inst.sidecar_path.exists()):
                    break
                time.sleep(2)
        else:
            out["remove_exit"] = "no uninstall.exe next to the sidecar"
        out["app_left"] = bool(inst.sidecar_path and inst.sidecar_path.exists())
    out["running_after_removal"] = processes_from(side) if side else []
    return out
