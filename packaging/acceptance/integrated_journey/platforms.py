"""Install, start, restart and remove the product build on each platform of the integrated journey (standard library only).

  macos-dmg     the desktop DMG: attached read-only, the app copied out (as a person drags it), the copy's sidecar started as the
                launcher starts it. HOME is a scratch folder; the login Keychain is never used (null keyring backend).
  macos-store   the assembled Mac App Store app (build-mas.sh --assemble-only: the .app whose tree digest is in APP-DIGEST.txt beside it,
                the bytes owner-sign-upload-mas.sh signs and uploads): a copy under a SCRATCH bundle id of this run only
                (io.redevops.sandboxspike.isuitef<random>), ad hoc signed with the Store entitlements by
                packaging/macos/sandbox_ui_check.py prepare(), started sandboxed with HOME = its scratch container, as LaunchServices
                starts a Store app. Every file of the copy that ran is compared with the given app: only the files listed in
                STORE_COPY_CHANGES may differ, each for its stated reason. The real Store container is never touched.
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
#: the Store copy's bundle id is this plus 8 random hex digits, new for every run: two runs never share (or delete) one container
STORE_BUNDLE_PREFIX = SCRATCH_PREFIX + "isuitef"
_STORE_ID_RE = re.compile(re.escape(STORE_BUNDLE_PREFIX) + r"[0-9a-f]{8}")
#: the containers a scratch Store copy of this harness leaves (the app's, and its MCP helper's under its own identifier): the only ones the
#: harness ever removes; the real app's (io.redevops.agentic-apps...) can never match
_SCRATCH_CONTAINER_RE = re.compile(re.escape(STORE_BUNDLE_PREFIX) + r"[0-9a-f]{8}(\.rails-mcp)?")
LAUNCH_RE = re.compile(r"(https?://127\.0\.0\.1:\d+)/#lc=([A-Za-z0-9_-]+)")
#: the one-time launch code never reaches a log or the evidence
_LC_RE = re.compile(rb"#lc=[A-Za-z0-9_-]+")
#: how the Store copy that runs may differ from the assembled app it was made from, and why (everything else must be byte-identical)
STORE_COPY_CHANGES = {
    "main-executable": "the launcher (Contents/MacOS/<CFBundleExecutable>) is replaced by the sandbox check host this run compiled "
                       "(work/store/sandbox-check-host), the same bytes without its code signature: no WebDriver exists for WKWebView, so "
                       "the window is not driven; the host starts the sidecar as the launcher does",
    "info-plist": "Contents/Info.plist: CFBundleIdentifier is the scratch id; every other key is unchanged",
    "mcp-helper": "Contents/MacOS/rails-mcp: the given helper with mas_bundle.set_helper_bundle_id applied for the scratch id (its sandbox "
                  "needs it), the same bytes without its code signature",
    "signature": "Contents/_CodeSignature/CodeResources of the app and of each nested bundle the given app has (or a file the given app "
                 "has in such a folder): ad hoc instead of the Store identity",
    "re-signed": "a Mach-O file whose bytes, without its code signature, are identical (nothing after the signature): it was only re-signed "
                 "ad hoc",
}
#: no file of the copy that runs may carry these mode bits, and every other file keeps the given file's mode
_SPECIAL_MODE_BITS = 0o7000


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


def account_home() -> Path:
    """The home folder of the account this process runs as, from the account database: the system puts a Store app's container there
    whatever HOME this process was given (the harness may run under a scratch HOME)."""
    try:
        import pwd  # noqa: PLC0415 - POSIX only; the Store build is macOS only
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError) as e:
        raise PlatformError(f"the account's home folder cannot be found ({type(e).__name__}): the Store container cannot be located") from None


def new_store_bundle_id() -> str:
    return STORE_BUNDLE_PREFIX + secrets.token_hex(4)


def store_container(bundle_id: str) -> Path:
    """The container of a scratch Store copy of THIS harness, and of nothing else (never the real app's)."""
    if not _STORE_ID_RE.fullmatch(bundle_id):
        raise PlatformError(f"refusing bundle id {bundle_id!r}: only this harness's scratch ids ({STORE_BUNDLE_PREFIX}<8 hex>)")
    return account_home() / "Library" / "Containers" / bundle_id


_STORE_LOCK: List[Any] = []
#: where the per-account Store lock lives: a fixed folder, never $TMPDIR (a login shell and env -i give different ones, and two runs
#: started from them must still share one lock)
STORE_LOCK_DIR = Path("/tmp")


def store_lock_path() -> Path:
    return STORE_LOCK_DIR / f"{STORE_BUNDLE_PREFIX}-{os.getuid()}.lock"


def store_run_lock() -> None:
    """One Store journey at a time for this account (held until the process exits): the next one's start removes the scratch
    containers an earlier, aborted run left, which must never be a running one's."""
    if _STORE_LOCK:
        return
    import fcntl  # noqa: PLC0415 - POSIX only; the Store build is macOS only
    try:                                                 # never through a link someone else placed there
        fd = os.open(store_lock_path(), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as e:
        raise PlatformError(f"the Store run lock {store_lock_path()} cannot be opened ({type(e).__name__})") from None
    f = os.fdopen(fd, "r+b")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise PlatformError("another Store journey runs under this account: one at a time") from None
    _STORE_LOCK.append(f)


def sweep_scratch_containers() -> Dict[str, List[str]]:
    """Remove the scratch containers an earlier Store run of this harness left (it stopped before its uninstall): only folders named
    io.redevops.sandboxspike.isuitef<8 hex>[.rails-mcp], never anything else under ~/Library/Containers. Call with store_run_lock()
    held."""
    root = account_home() / "Library" / "Containers"
    removed: List[str] = []
    left: List[str] = []
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if not _SCRATCH_CONTAINER_RE.fullmatch(d.name) or d.is_symlink() or not d.is_dir():
                continue
            shutil.rmtree(d, ignore_errors=True)
            (left if d.exists() else removed).append(d.name)
    return {"removed": removed, "left": left}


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
        redact_log(self.log)
        return out


def redact_log(log: Path) -> None:
    """Whatever the sidecar wrote to its log (stderr included) keeps no one-time launch code."""
    try:
        raw = log.read_bytes()
    except OSError:
        return
    clean = _LC_RE.sub(b"#lc=<redacted>", raw)
    if clean != raw:
        log.write_bytes(clean)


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
            raise PlatformError("the Store build is given as the assembled .app (packaging/macos/build-mas.sh --assemble-only output)")
        chk = _load(repo / "packaging" / "macos" / "sandbox_ui_check.py", "sandbox_ui_check")
        mb = getattr(chk, "mas_bundle", None)
        if mb is None or not hasattr(mb, "tree_digest"):
            raise PlatformError("packaging/macos/mas_bundle.py tree_digest is not available: the assembled app cannot be named")
        isha = mb.tree_digest(installer)                # the identity mas_bundle.py digest gives the assembled app (APP-DIGEST)
        facts: Dict[str, Any] = {"digest": "mas_bundle.tree_digest"}
        facts.update(app_digest_binding(installer, isha))
        sw = work / "store"
        if sw.exists():
            raise PlatformError(f"{sw} exists: use a new --out")
        sw.mkdir(parents=True)
        store_run_lock()
        facts["earlier_scratch_containers"] = sweep_scratch_containers()
        bundle_id = new_store_bundle_id()
        container = store_container(bundle_id)
        if container.exists():
            raise PlatformError(f"the scratch container {container} already exists: refusing (it is not this run's)")
        exe = Path(chk.prepare(installer.resolve(), sw, bundle_id))
        signed = exe.parents[2]
        listing = compare_store_copy(installer, signed, bundle_id=bundle_id, host=sw / "sandbox-check-host",
                                     set_helper_id=getattr(mb, "set_helper_bundle_id", None))
        (work / "store-files.json").write_text(json.dumps(listing, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        facts.update({"bundle_id": bundle_id, "container": str(container), "signed_copy": str(signed), "version": _plist_version(signed),
                      "copy_vs_given": {k: listing[k] for k in ("files", "identical", "changed", "unexplained", "missing", "extra", "modes")},
                      "store_files_sha256": sha256_file(work / "store-files.json")})
        if listing["unexplained"] or listing["missing"] or listing["extra"]:
            raise PlatformError("the Store copy that would run is not the given app with only the listed changes: "
                                f"unexplained {listing['unexplained'][:5]}, missing {listing['missing'][:5]}, extra {listing['extra'][:5]}")
        facts["copy_bound_to_given"] = True
        return Installed(platform_, installer, isha, [str(exe)], exe.parent / "redevops-sidecar", app_dir=signed, store_home=container / "Data",
                         facts=facts)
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


def app_digest_binding(app: Path, digest: str) -> Dict[str, Any]:
    """build-mas.sh writes the assembled app's tree digest to APP-DIGEST.txt beside it, and owner-sign-upload-mas.sh signs and uploads
    only an app with the digest it is given: the journey runs on the app whose digest is that file's, or it does not run."""
    f = app.parent / "APP-DIGEST.txt"
    if not f.is_file():
        raise PlatformError(f"no APP-DIGEST.txt beside {app.name}: give the app as build-mas.sh assembled it (<out>/unsigned/<App>.app)")
    named = f.read_text(encoding="utf-8").strip()
    if named != digest:
        raise PlatformError(f"{app.name}'s tree digest is {digest[:12]}, but APP-DIGEST.txt names {named[:12]}: not the build that is uploaded")
    out: Dict[str, Any] = {"app_digest_file": "APP-DIGEST.txt", "app_digest_matches": True}
    b = app.parent / "BUILD.txt"
    if b.is_file():
        out["build_txt_sha256"] = sha256_file(b)
    return out


# ── the Store copy, file by file ────────────────────────────────────────────────────────────────────────────────────────────────────

_LC_CODE_SIGNATURE, _LC_SEGMENT_64, _MH_MAGIC_64 = 0x1D, 0x19, 0xFEEDFACF


def _thin_without_signature(b: bytes) -> bytes:
    """A 64-bit Mach-O image with its code signature taken out: the bytes before the signature, with the fields signing changes (the
    load command count and size, the LC_CODE_SIGNATURE command, __LINKEDIT's sizes) zeroed and trailing zero padding dropped."""
    import struct  # noqa: PLC0415
    if len(b) < 32 or struct.unpack_from("<I", b, 0)[0] != _MH_MAGIC_64:
        raise ValueError("not a 64-bit little-endian Mach-O image")
    ncmds, sizeofcmds = struct.unpack_from("<II", b, 16)
    if 32 + sizeofcmds > len(b):
        raise ValueError("load commands run past the end")
    out = bytearray(b)
    end = len(b)
    off = 32
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", b, off)
        if size < 8 or off + size > 32 + sizeofcmds:
            raise ValueError("a load command runs past the load commands")
        if cmd == _LC_CODE_SIGNATURE:
            dataoff, datasize = struct.unpack_from("<II", b, off + 8)
            if dataoff + datasize > len(b) or dataoff < 32 + sizeofcmds:
                raise ValueError("the code signature is outside the image")
            if b[dataoff + datasize:].strip(b"\0"):
                raise ValueError("bytes after the code signature")
            end = dataoff
            out[off:off + size] = bytes(size)
        elif cmd == _LC_SEGMENT_64 and b[off + 8:off + 24].rstrip(b"\0") == b"__LINKEDIT":
            out[off + 32:off + 40] = bytes(8)              # vmsize
            out[off + 48:off + 56] = bytes(8)              # filesize
        off += size
    out[16:24] = bytes(8)                                  # ncmds, sizeofcmds
    return bytes(out[:end]).rstrip(b"\0")


def macho_digest_without_signature(path: Path) -> str:
    """sha256 of a Mach-O file (thin or universal) with its code signature(s) taken out; ValueError when it is not one."""
    return macho_digest_without_signature_bytes(path.read_bytes())


def macho_digest_without_signature_bytes(b: bytes) -> str:
    import struct  # noqa: PLC0415
    if len(b) >= 8 and b[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
        wide = b[3] == 0xBF
        n = struct.unpack_from(">I", b, 4)[0]
        if not 0 < n <= 16:
            raise ValueError("not a universal Mach-O file")
        h = hashlib.sha256(b"fat\0")
        off = 8
        covered = bytearray(len(b))                        # the header and the slices; anything else must be zero padding
        covered[:8 + n * (32 if wide else 20)] = b"\1" * min(len(b), 8 + n * (32 if wide else 20))
        for _ in range(n):
            if wide:
                cpu, sub, o, size = struct.unpack_from(">iiQQ", b, off)
                off += 32
            else:
                cpu, sub, o, size = struct.unpack_from(">iiII", b, off)
                off += 20
            if o + size > len(b):
                raise ValueError("a slice runs past the end")
            covered[o:o + size] = b"\1" * size
            h.update(f"{cpu}/{sub & 0xFFFFFF}\0".encode() + hashlib.sha256(_thin_without_signature(b[o:o + size])).digest())
        if any(x for x, c in zip(b, covered) if not c):
            raise ValueError("bytes outside the slices of a universal file")
        return h.hexdigest()
    return hashlib.sha256(_thin_without_signature(b)).hexdigest()


def _files(app: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for p in sorted(app.rglob("*")):
        rel = p.relative_to(app).as_posix()
        if p.is_symlink():
            out[rel] = "link:" + os.readlink(p)
        elif p.is_file():
            out[rel] = sha256_file(p)
    return out


def _modes(app: Path) -> Dict[str, int]:
    return {p.relative_to(app).as_posix(): p.lstat().st_mode & 0o7777 for p in app.rglob("*") if p.is_file() and not p.is_symlink()}


_BUNDLE_SUFFIXES = (".app", ".appex", ".xpc", ".bundle", ".plugin")


def signature_folders(app: Path) -> List[str]:
    """Where codesign writes a signature folder: the app's Contents/_CodeSignature, and the one of each nested bundle the app has
    (<x>.app/Contents/, <x>.framework/Versions/<v>/ or a shallow <x>.framework/)."""
    out = {"Contents/_CodeSignature"}
    for d in app.rglob("*"):
        if d.is_symlink() or not d.is_dir():
            continue
        rel = d.relative_to(app).as_posix()
        if d.suffix in _BUNDLE_SUFFIXES and (d / "Contents").is_dir():
            out.add(f"{rel}/Contents/_CodeSignature")
        elif d.suffix == ".framework":
            versions = d / "Versions"
            if versions.is_dir() and not versions.is_symlink():
                out.update(f"{rel}/Versions/{v.name}/_CodeSignature" for v in versions.iterdir()
                           if v.is_dir() and not v.is_symlink() and v.name != "Current")
            else:
                out.add(f"{rel}/_CodeSignature")
    return sorted(out)


def _signature_file(rel: str, folders: List[str], given_files: Dict[str, str]) -> bool:
    """A signature file codesign writes (CodeResources in an expected signature folder), or a file the given app itself has in one."""
    folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
    if folder not in folders:
        return False
    return rel.endswith("/CodeResources") or rel in given_files


def _same_code(x: Path, y: Path) -> bool:
    try:
        return macho_digest_without_signature(x) == macho_digest_without_signature(y)
    except (OSError, ValueError):
        return False


def _expected_helper(given_helper: Path, bundle_id: str, set_helper_id: Any) -> Optional[Path]:
    """The given helper with set_helper_bundle_id applied for the scratch id, in a temporary file (None when it cannot be made)."""
    if not (bundle_id and callable(set_helper_id)):
        return None
    import tempfile  # noqa: PLC0415
    fd, name = tempfile.mkstemp(prefix="expected-helper-")
    os.close(fd)
    tmp = Path(name)
    try:
        shutil.copyfile(given_helper, tmp)
        set_helper_id(tmp, bundle_id)
    except (OSError, ValueError, SystemExit):
        tmp.unlink(missing_ok=True)
        return None
    return tmp


def compare_store_copy(given: Path, ran: Path, *, bundle_id: str = "", host: Optional[Path] = None, set_helper_id: Any = None) -> Dict[str, Any]:
    """Every file of the copy that runs (``ran``) against the assembled app (``given``): identical, or changed for one of the reasons
    of STORE_COPY_CHANGES, each checked against what it must be: Info.plist key by key; the main executable is ``host`` (the sandbox
    check host) and the MCP helper is the given one with ``set_helper_id`` applied for ``bundle_id``, both without their code signature;
    any other Mach-O file is the given one without its code signature, with nothing after it; signature files only where codesign writes
    them. Without ``host`` or ``set_helper_id`` a change to that file is unexplained. File modes must be the given file's, and no file may
    be setuid, setgid or sticky."""
    import plistlib  # noqa: PLC0415
    a, b = _files(given), _files(ran)
    ma, mb_ = _modes(given), _modes(ran)
    folders = signature_folders(given)
    try:
        info_a = plistlib.loads((given / "Contents" / "Info.plist").read_bytes())
        info_b = plistlib.loads((ran / "Contents" / "Info.plist").read_bytes())
    except (OSError, ValueError) as e:
        raise PlatformError(f"an Info.plist cannot be read ({type(e).__name__})") from None
    main = "Contents/MacOS/" + str(info_a.get("CFBundleExecutable") or "")
    changed: Dict[str, str] = {}
    unexplained: List[str] = []
    identical = 0
    for rel in sorted(set(a) & set(b)):
        if a[rel] == b[rel]:
            identical += 1
            continue
        why = ""
        links = a[rel].startswith("link:") or b[rel].startswith("link:")
        if links:
            why = ""
        elif rel == main and info_a.get("CFBundleExecutable"):
            why = "main-executable" if host is not None and _same_code(host, ran / rel) else ""
        elif rel == "Contents/Info.plist":
            rest = lambda d: {k: v for k, v in d.items() if k != "CFBundleIdentifier"}  # noqa: E731
            why = "info-plist" if rest(info_a) == rest(info_b) and info_b.get("CFBundleIdentifier") == (bundle_id or info_b.get("CFBundleIdentifier")) else ""
        elif rel == "Contents/MacOS/rails-mcp":
            exp = _expected_helper(given / rel, bundle_id, set_helper_id)
            try:
                why = "mcp-helper" if exp is not None and _same_code(exp, ran / rel) else ""
            finally:
                if exp is not None:
                    exp.unlink(missing_ok=True)
        elif _signature_file(rel, folders, a):
            why = "signature"
        else:
            why = "re-signed" if _same_code(given / rel, ran / rel) else ""
        if why:
            changed[rel] = why
        else:
            unexplained.append(rel)
    for rel in sorted(set(a) & set(b)):                    # the mode of every file the given app has, whatever its bytes
        if rel in ma and rel in mb_ and ma[rel] != mb_[rel] and rel not in unexplained:
            unexplained.append(rel)
    for rel, m in sorted(mb_.items()):                     # never setuid, setgid or sticky
        if m & _SPECIAL_MODE_BITS and rel not in unexplained:
            unexplained.append(rel)
    new = set(b) - set(a)
    missing = sorted(r for r in set(a) - set(b))
    extra = sorted(r for r in new if not _signature_file(r, folders, a))
    changed.update({r: "signature" for r in new if _signature_file(r, folders, a)})
    modes = {r: {"given": oct(ma.get(r, 0)), "ran": oct(m)} for r, m in mb_.items() if m != ma.get(r, m) or m & _SPECIAL_MODE_BITS}
    return {"files": len(a), "identical": identical, "changed": dict(sorted(changed.items())), "unexplained": sorted(unexplained),
            "missing": missing, "extra": extra, "modes": modes, "signature_folders": folders, "reasons": STORE_COPY_CHANGES,
            "given": a, "ran": b}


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
            lf.write(_LC_RE.sub(b"#lc=<redacted>", raw))      # the launch code is a one-time sign-in: never in a log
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
            c = store_container(str(inst.facts.get("bundle_id", "")))    # this run's scratch id, or it refuses
            helper = c.with_name(c.name + ".rails-mcp")                  # the helper's own container, when its sandbox made one
            for d in (c, helper):
                shutil.rmtree(d, ignore_errors=True)
            out["scratch_container_left"] = c.exists() or helper.exists()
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
