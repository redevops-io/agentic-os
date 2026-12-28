#!/usr/bin/env python3
"""Sandboxed full-UI check of an assembled Mac App Store build: does the page the browser opens actually load under the App Sandbox?

  /usr/bin/python3 -I packaging/macos/sandbox_ui_check.py <rAIls Apps.app> --work <empty scratch dir> [--bundle-id io.redevops.sandboxspike.<x>]

Why. TestFlight build 1.0 (1) opened a blank page: ``GET /`` was 200, but every ``/assets/*`` script and stylesheet was a 500, because
the sandbox refused the read of ``/etc/apache2/mime.types`` that Python's ``mimetypes`` makes on first use (agentic_os/mime_types.py).
The earlier sandboxed runs only asked for ``/`` and for API refusals, never for a file the page loads.

What it does (stdlib only; macOS only; ad hoc signatures only; nothing is installed):

1. copies the app (the input is never changed) and gives the copy a SCRATCH bundle id (``io.redevops.sandboxspike.*`` only: the real
   app's container is never touched), so its container is ``~/Library/Containers/<scratch id>``; the MCP helper's embedded
   Info.plist gets the matching ``<scratch id>.rails-mcp`` (its own container, when a client starts it);
2. replaces the copy's main executable with ``sandbox_check_host.c`` (compiled here): the launcher's Start is a button, so this
   stand-in spawns ``Contents/MacOS/redevops-sidecar`` beside itself with its own stdio, as the launcher does;
3. signs the copy with this repository's ``sign-mas.sh`` (ad hoc; the Store entitlements: app-sandbox on the app, app-sandbox +
   inherit on the sidecar);
4. runs ``serve --exit-on-stdin-eof`` through it with an allowlisted environment, takes the hand-off record, checks that the sidecar
   process IS sandboxed (``sandbox_check``), exchanges the launch code for a session, then GETs ``/``, every script and stylesheet
   ``index.html`` names and every file of the bundled UI's ``assets/`` folder (as a browser does: no session header), and one API
   route with the session; each must be 200, scripts ``text/javascript`` and stylesheets ``text/css``;
5. closes stdin (the launcher's tether) and waits for the sidecar to stop.

Writes ``<work>/result.json`` (statuses, content types, sizes; never the hand-off secret, launch code or session) and the sidecar's
stderr beside it. Exit 0 when every check passed, 1 when one failed, 2 on a usage or setup error.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import plistlib
import re
import select
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mas_bundle  # noqa: E402

SCRATCH_PREFIX = "io.redevops.sandboxspike."
DEFAULT_BUNDLE_ID = SCRATCH_PREFIX + "uicheck"
#: what each served file of the UI must be labelled as (a browser refuses a module script or a stylesheet with another type)
EXPECTED_TYPES = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css", ".html": "text/html",
                  ".svg": "image/svg+xml", ".woff2": "font/woff2", ".json": "application/json", ".png": "image/png"}
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


class SetupError(Exception):
    pass


def _run(cmd: list[str], log: Path, env: dict | None = None) -> None:
    with log.open("ab") as f:
        f.write(("$ " + " ".join(cmd) + "\n").encode())
        f.flush()
        rc = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, env=env if env is not None else {"PATH": SYSTEM_PATH}).returncode
    if rc != 0:
        raise SetupError(f"{cmd[0]} failed ({rc}); see {log}")


def prepare(app: Path, work: Path, bundle_id: str) -> Path:
    """The signed scratch copy's main executable (steps 1-3)."""
    log = work / "prepare.log"
    unsigned = work / "unsigned" / app.name
    unsigned.parent.mkdir(parents=True)
    _run(["/usr/bin/ditto", str(app), str(unsigned)], log)
    info_p = unsigned / "Contents" / "Info.plist"
    info = plistlib.loads(info_p.read_bytes())
    exe_name = info.get("CFBundleExecutable")
    if not exe_name or not (unsigned / "Contents" / "MacOS" / "redevops-sidecar").is_file():
        raise SetupError(f"{app} is not an assembled Store app (no CFBundleExecutable or no Contents/MacOS/redevops-sidecar)")
    info["CFBundleIdentifier"] = bundle_id
    info_p.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_XML))
    helper = unsigned / "Contents" / "MacOS" / mas_bundle.HELPER_NAME
    if helper.is_file():                                # its own identifier must follow the scratch id, or sign-mas.sh's check refuses it
        try:
            mas_bundle.set_helper_bundle_id(helper, bundle_id)
        except SystemExit as e:
            raise SetupError(str(e)) from None
    host = work / "sandbox-check-host"
    _run(["/usr/bin/xcrun", "clang", "-O2", "-Wall", "-mmacosx-version-min=12.0", "-o", str(host), str(HERE / "sandbox_check_host.c")], log)
    shutil.copyfile(host, unsigned / "Contents" / "MacOS" / exe_name)
    os.chmod(unsigned / "Contents" / "MacOS" / exe_name, 0o755)
    _run(["/bin/bash", str(HERE / "sign-mas.sh"), str(unsigned), str(work / "signed")], log,
         env={"PATH": SYSTEM_PATH, "LANG": "en_US.UTF-8", "MAS_MODE": "adhoc", "MAS_BUNDLE_ID": bundle_id})
    return work / "signed" / app.name / "Contents" / "MacOS" / exe_name


def is_sandboxed(pid: int) -> bool | None:
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        fn = lib.sandbox_check
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        fn.restype = ctypes.c_int
        return fn(pid, None, 0) == 1                    # SANDBOX_FILTER_NONE, no operation: 1 when the process is sandboxed
    except (OSError, AttributeError):
        return None


def _req(port: int, path: str, *, method: str = "GET", body: bytes | None = None, headers: dict | None = None):
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, (resp.headers.get("content-type") or ""), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, (e.headers.get("content-type") or ""), e.read() or b""


def _children(pid: int) -> list[int]:
    out = subprocess.run(["/usr/bin/pgrep", "-P", str(pid)], capture_output=True, text=True, env={"PATH": SYSTEM_PATH}).stdout
    return [int(x) for x in out.split()]


def drive(exe: Path, ui_dir: Path, work: Path, bundle_id: str) -> dict:
    """Step 4 and 5."""
    home = work / "home"
    home.mkdir()
    env = {"PATH": SYSTEM_PATH, "HOME": str(home), "LANG": "en_US.UTF-8", "REDEVOPS_SECRETS_NO_KEYRING": "1",
           "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring", "PROJECTS_PORT": "0",
           "AGENTIC_OS_HANDOFF": "stdout", "AGENTIC_OS_HANDOFF_LAUNCH_CODE": "1"}
    rep: dict = {"bundle_id": bundle_id, "env_keys": sorted(env), "failures": []}
    fail = rep["failures"].append
    errf = work / "sidecar.stderr.txt"
    with errf.open("wb") as err:
        p = subprocess.Popen([str(exe), "serve", "--exit-on-stdin-eof"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, env=env)
        try:
            line, deadline = b"", time.time() + 120
            while not line.endswith(b"\n") and time.time() < deadline and p.poll() is None:
                ready, _, _ = select.select([p.stdout], [], [], 0.5)
                if ready:
                    chunk = os.read(p.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    line += chunk
            if not line.strip():
                fail("no hand-off record from the sidecar (see sidecar.stderr.txt)")
                return rep
            rec = json.loads(line.split(b"\n", 1)[0])
            port = int(rec["port"])
            rep["handoff_keys"] = sorted(rec)
            kids = _children(p.pid)
            rep["sidecar_pids"] = kids
            rep["sandboxed"] = {"host": is_sandboxed(p.pid), "sidecar": [is_sandboxed(k) for k in kids]}
            if rep["sandboxed"]["host"] is not True or not kids or not all(x is True for x in rep["sandboxed"]["sidecar"]):
                fail(f"the processes are not (all) sandboxed: {rep['sandboxed']}")
            st, _, body = _req(port, "/api/local/session", method="POST", body=json.dumps({"code": rec.get("launch_code", "")}).encode(),
                               headers={"Content-Type": "application/json"})
            rep["session_exchange"] = st
            auth: dict = {}
            if st == 200:
                s = json.loads(body)
                auth = {s["session_header"]: s["session_token"], s["csrf_header"]: s["csrf_token"]}
            else:
                fail(f"launch-code exchange answered {st}")
            http: dict = {}
            st, ctype, body = _req(port, "/")
            http["/"] = {"status": st, "type": ctype, "bytes": len(body)}
            html = body.decode("utf-8", "replace")
            refs = re.findall(r"<script\b[^>]*\bsrc=\"([^\"]+)\"", html) + re.findall(r"<link\b[^>]*\brel=\"(?:stylesheet|modulepreload)\"[^>]*\bhref=\"([^\"]+)\"", html) \
                + re.findall(r"<link\b[^>]*\bhref=\"([^\"]+)\"[^>]*\brel=\"(?:stylesheet|modulepreload)\"", html)
            rep["index_refs"] = sorted(set(refs))
            if not any(r.startswith("/assets/") for r in refs):
                fail("index.html names no /assets/ script or stylesheet")
            files = sorted({"/" + f.relative_to(ui_dir).as_posix() for f in (ui_dir / "assets").rglob("*") if f.is_file()})
            rep["bundle_assets"] = files
            ui_paths = {r for r in set(refs) | set(files) if r.startswith("/") and "?" not in r}
            for path in sorted(ui_paths):
                st, ctype, body = _req(port, path)
                http[path] = {"status": st, "type": ctype, "bytes": len(body)}
                if st >= 400:
                    http[path]["body"] = body[:120].decode("utf-8", "replace")
            st, ctype, body = _req(port, "/api/ui-config", headers=auth)
            http["/api/ui-config (session)"] = {"status": st, "type": ctype, "bytes": len(body)}
            rep["http"] = http
            for path, r in http.items():
                if r["status"] != 200:
                    fail(f"{path}: {r['status']}")
                    continue
                want = "text/html" if path == "/" else EXPECTED_TYPES.get(os.path.splitext(path)[1].lower()) if path in ui_paths else None
                if want and r["type"].split(";")[0].strip().lower() != want:
                    fail(f"{path}: content type {r['type']!r}, expected {want}")
        finally:
            p.stdin.close()
            try:
                rep["exit_code"] = p.wait(30)
            except subprocess.TimeoutExpired:
                p.terminate()
                rep["exit_code"] = p.wait(10)
                rep["forced_stop"] = True
    stderr = errf.read_text(errors="replace")
    rep["stderr_errors"] = [l for l in stderr.splitlines() if re.search(r"Traceback|Error|denied|not permitted", l)][:40]
    container = Path.home() / "Library" / "Containers" / bundle_id
    rep["container"] = str(container)
    if not container.is_dir():
        fail(f"no sandbox container at {container}: the run was not sandboxed")
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("app", type=Path, help="the assembled Store app (build-mas.sh: <out>/unsigned/rAIls Apps.app)")
    ap.add_argument("--work", type=Path, required=True, help="an empty or absent scratch directory")
    ap.add_argument("--bundle-id", default=DEFAULT_BUNDLE_ID, help=f"scratch bundle id ({SCRATCH_PREFIX}*), default {DEFAULT_BUNDLE_ID}")
    a = ap.parse_args(argv)
    if sys.platform != "darwin":
        print("sandbox_ui_check: macOS only", file=sys.stderr)
        return 2
    if not a.bundle_id.startswith(SCRATCH_PREFIX) or not re.fullmatch(r"[A-Za-z0-9.-]+", a.bundle_id):
        print(f"sandbox_ui_check: refusing bundle id {a.bundle_id!r}: only scratch ids {SCRATCH_PREFIX}* (never the real app's container)",
              file=sys.stderr)
        return 2
    app = a.app.resolve()
    ui_dir = app / "Contents" / "Resources" / "agentic_os" / "projects_ui"
    if not (ui_dir / "index.html").is_file():
        print(f"sandbox_ui_check: {app} has no bundled UI at {ui_dir}", file=sys.stderr)
        return 2
    work = a.work.resolve()
    if work.exists() and any(work.iterdir()):
        print(f"sandbox_ui_check: {work} is not empty", file=sys.stderr)
        return 2
    work.mkdir(parents=True, exist_ok=True)
    try:
        exe = prepare(app, work, a.bundle_id)
    except SetupError as e:
        print(f"sandbox_ui_check: {e}", file=sys.stderr)
        return 2
    rep = drive(exe, ui_dir, work, a.bundle_id)
    rep["app"] = str(app)
    (work / "result.json").write_text(json.dumps(rep, indent=1) + "\n")
    for path, r in rep.get("http", {}).items():
        print(f"{r['status']}  {r['type'] or '-':40}  {r['bytes']:>8} B  {path}")
    print("FAIL:\n  " + "\n  ".join(rep["failures"]) if rep["failures"] else "PASS: the full UI loads under the App Sandbox")
    return 1 if rep["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
