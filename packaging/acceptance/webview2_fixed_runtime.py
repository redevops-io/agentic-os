#!/usr/bin/env python3
"""Microsoft's Fixed Version WebView2 runtime 131 for the launcher-window gate on the windows-arm64 variants only.

  webview2_fixed_runtime.py prepare --out DIR      (Windows, by hand) prints {"folder", "driver", "version", ...} as JSON on stdout

Owner decision 2026-12-29. WebView2 runtime 159 keeps only the browser arguments an app sets itself, so the remote-debugging switch that
msedgedriver passes never reaches the browser and no WebDriver session can be made (diag 52317319847 and 52343356081). The x64 launcher
window qualified on runtime 131.0.2903.86, the one the windows-2022 image carries. The arm64 gate therefore runs its web view on Microsoft's
Fixed Version runtime of exactly that version for arm64, with msedgedriver of the same version. Nothing is rebuilt and the product is not
changed: the launcher is the one the MSI or NSIS installation put on the machine, and it uses the fixed runtime only because the gate's own
step asks for it (WV2_FIXED_OUT, set on the arm64 variants only) and launcher_gui.py then sets WEBVIEW2_BROWSER_EXECUTABLE_FOLDER for its own
process tree (prepare_from_env). Every other step and every x64 variant keeps the evergreen runtime.

Fail closed: the runtime's .cab and the driver's .zip are downloaded only from Microsoft's own hosts, refused unless their sha256 is the one
pinned in the workflow, and refused again unless msedgewebview2.exe and msedgedriver.exe carry a valid Authenticode signature by Microsoft
Corporation and the version that was asked for. The runtime exists only on the test runner: it is neither bundled nor redistributed."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import data_probe as dp  # noqa: E402  (run_bounded: output in files, a wait that ends)

#: the only hosts a runtime or a driver is taken from
MICROSOFT_HOSTS = ("msedge.sf.dl.delivery.mp.microsoft.com", "msedgedriver.microsoft.com")
#: what the signer's subject must name
MICROSOFT_SIGNER = "O=Microsoft Corporation"


class Refused(RuntimeError):
    """The runtime or the driver is not the pinned, Microsoft-signed file: the gate does not run on it."""


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def require_sha256(path: str, expected: str) -> str:
    """The file's sha256 when it is the pinned one; else Refused (and the file is removed, so nothing can use it)."""
    expected = (expected or "").strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise Refused(f"no valid sha256 is pinned for {os.path.basename(path)}: {expected!r}")
    got = sha256_of(path)
    if got != expected:
        try:
            os.remove(path)
        except OSError:
            pass
        raise Refused(f"{os.path.basename(path)} has sha256 {got}, not the pinned {expected}: refused")
    return got


def require_microsoft_url(url: str) -> str:
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or u.hostname not in MICROSOFT_HOSTS:
        raise Refused(f"{url} is not on one of Microsoft's hosts {MICROSOFT_HOSTS} over https: refused")
    return url


def download(url: str, dest: str, timeout: float = 600) -> str:
    require_microsoft_url(url)
    with urllib.request.urlopen(url, timeout=timeout) as r, open(dest, "wb") as f:
        if urllib.parse.urlparse(r.geturl()).scheme != "https":
            raise Refused(f"{url} was redirected to {r.geturl()}: refused")
        shutil.copyfileobj(r, f, 1 << 20)
    return dest


def _ps_env(environ=None) -> dict:
    """The environment for Windows PowerShell 5.1 started from a PowerShell 7 step: without PSModulePath. Inherited, it points 5.1 at
    PowerShell 7's own Microsoft.PowerShell.Security, which 5.1 cannot load, and Get-AuthenticodeSignature then answers nothing at all
    (seen on the windows-11-arm runner, run 52487096330). Without it, 5.1 uses its own default module path."""
    env = dict(os.environ if environ is None else environ)
    for k in [k for k in env if k.upper() == "PSMODULEPATH"]:
        env.pop(k)
    return env


def _ps(script: str, timeout: float = 120) -> str:
    """stdout of a bounded Windows PowerShell call; stderr is kept with it when it says something, so a refusal can say why."""
    r = dp.run_bounded(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=timeout, env=_ps_env())
    if r.returncode is None:
        raise Refused(f"PowerShell did not answer within {timeout} s: {script[:120]}")
    if r.returncode != 0 or (r.stderr or "").strip():
        return (r.stdout.strip() + "\n" + (r.stderr or "").strip()).strip()
    return r.stdout.strip()


def signature(path: str) -> dict:
    """Authenticode status and signer subject (Windows), as Get-AuthenticodeSignature reads them."""
    p = path.replace("'", "''")
    out = _ps(f"$s = Get-AuthenticodeSignature -LiteralPath '{p}'; [pscustomobject]@{{status = [string]$s.Status; "
              f"subject = [string]$s.SignerCertificate.Subject; version = [string](Get-Item -LiteralPath '{p}').VersionInfo.FileVersion}} | ConvertTo-Json -Compress")
    try:
        got = json.loads(out.splitlines()[0]) if out else {}
    except (ValueError, IndexError):
        raise Refused(f"the signature of {path} could not be read: {out[:600]}")
    if not got.get("status"):
        raise Refused(f"the signature of {path} could not be read: {out[:600]}")
    return got


def require_microsoft_signed(path: str, version: str, read=signature) -> dict:
    s = read(path)
    if s.get("status") != "Valid" or MICROSOFT_SIGNER not in (s.get("subject") or ""):
        raise Refused(f"{os.path.basename(path)} is not validly signed by Microsoft Corporation: {s}")
    if (s.get("version") or "").strip() != version:
        raise Refused(f"{os.path.basename(path)} is version {s.get('version')!r}, not {version}: refused")
    return s


def _find(root: str, name: str) -> str:
    found = [os.path.join(d, name) for d, _, fs in os.walk(root) if name in fs]
    if len(found) != 1:
        raise Refused(f"expected one {name} under {root}, found {len(found)}")
    return found[0]


def prepare(out: str, runtime_url: str, runtime_sha256: str, driver_url: str, driver_sha256: str, version: str) -> dict:
    if not version or not version.startswith("131."):
        raise Refused(f"the fixed runtime's version must be pinned to 131.x (the version the x64 gate qualified on), not {version!r}")
    os.makedirs(out, exist_ok=True)
    cab = download(runtime_url, os.path.join(out, "runtime.cab"))
    require_sha256(cab, runtime_sha256)                       # before anything is unpacked
    unpacked = os.path.join(out, "runtime")
    shutil.rmtree(unpacked, ignore_errors=True)
    os.makedirs(unpacked)
    r = dp.run_bounded(["expand.exe", "-F:*", cab, unpacked], timeout=600)
    if r.returncode != 0:
        raise Refused(f"expand.exe did not unpack the runtime (exit {r.returncode}): {(r.stdout + r.stderr)[-400:]}")
    exe = _find(unpacked, "msedgewebview2.exe")
    folder = os.path.dirname(exe)
    exe_sig = require_microsoft_signed(exe, version)
    # the renderer runs in an app container; Microsoft's guidance for a Fixed Version folder outside Program Files
    for sid in ("*S-1-15-2-2", "*S-1-15-2-1"):
        dp.run_bounded(["icacls", folder, "/grant", f"{sid}:(OI)(CI)(RX)", "/T", "/Q"], timeout=300)
    z = download(driver_url, os.path.join(out, "driver.zip"))
    require_sha256(z, driver_sha256)
    drv_dir = os.path.join(out, "driver")
    shutil.rmtree(drv_dir, ignore_errors=True)
    with zipfile.ZipFile(z) as zf:
        zf.extractall(drv_dir)
    drv = _find(drv_dir, "msedgedriver.exe")
    drv_sig = require_microsoft_signed(drv, version)
    return {"folder": folder, "driver": drv, "version": version, "runtime_sha256": runtime_sha256, "driver_sha256": driver_sha256,
            "runtime_signer": exe_sig.get("subject"), "driver_signer": drv_sig.get("subject"), "runtime_url": runtime_url, "driver_url": driver_url}


# ── what the launcher's web view actually loaded (read while it runs) ─────────────────────────────────────────────────────────────

LOADED = ("Get-CimInstance Win32_Process -Filter \"Name='msedgewebview2.exe'\" | ForEach-Object { [pscustomobject]@{ path = [string]$_.ExecutablePath; "
          "command = [string]$_.CommandLine; version = [string](Get-Item -LiteralPath $_.ExecutablePath -ErrorAction SilentlyContinue).VersionInfo.FileVersion } } "
          "| ConvertTo-Json -Compress")


def pick_browser(rows: list, exe_name: str = "agentic-r0prime.exe") -> dict:
    """The launcher's own browser process (not a renderer or a helper, and not another app's web view): its image path and version."""
    mine = [r for r in rows if f"--webview-exe-name={exe_name}" in (r.get("command") or "") and "--type=" not in (r.get("command") or "")]
    paths = sorted({(r.get("path") or "", r.get("version") or "") for r in mine})
    if len(paths) != 1:
        return {"path": "", "version": "", "seen": len(mine), "detail": f"{len(paths)} distinct browser images for {exe_name}: {paths}"}
    return {"path": paths[0][0], "version": paths[0][1], "seen": len(mine)}


def loaded_runtime(exe_name: str = "agentic-r0prime.exe") -> dict:
    out = ""
    try:
        out = _ps(LOADED, timeout=60)
        rows = json.loads(out.splitlines()[0] if out else "[]")
    except (ValueError, Refused) as e:
        return {"path": "", "version": "", "seen": 0, "detail": f"could not be read: {e}: {out[:400]}"}
    return pick_browser(rows if isinstance(rows, list) else [rows], exe_name)


def runs_on_the_asked_runtime(loaded: dict, folder: str) -> bool:
    """True when no folder was asked for, or the browser image is inside the folder that was asked for."""
    if not folder:
        return True
    p = os.path.normcase(os.path.abspath(loaded.get("path") or ""))
    f = os.path.normcase(os.path.abspath(folder))
    return bool(loaded.get("path")) and os.path.dirname(p) == f


def prepare_from_env(out: str, env=None) -> dict:
    """prepare() with the pins the workflow step sets: WV2_FIXED_URL, WV2_FIXED_SHA256, WV2_DRIVER_URL, WV2_DRIVER_SHA256, WV2_FIXED_VERSION."""
    env = os.environ if env is None else env
    return prepare(out, env.get("WV2_FIXED_URL", ""), env.get("WV2_FIXED_SHA256", ""), env.get("WV2_DRIVER_URL", ""),
                   env.get("WV2_DRIVER_SHA256", ""), env.get("WV2_FIXED_VERSION", ""))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
        got = prepare_from_env(a.out)
    except (Refused, OSError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    print(json.dumps(got))
    return 0


if __name__ == "__main__":
    sys.exit(main())
