#!/usr/bin/env python3
"""Which UI the browser gates of this job ran against, recorded by the retention machinery itself.

  ui_identity.py --sidecar PATH --out ui-identity.json

The browser gates are evidence about the UI inside the installer only if nothing replaced it. Some of their scripts record that themselves;
pending_ui.mjs does not. This records, for the whole job: whether a variable that makes the service serve another UI directory is set, and
what the installed service really serves (every script and stylesheet of its page, by sha256). The retention check requires no override
and the same fingerprint on every variant. Standard library only; throwaway profile."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

OVERRIDES = ("PROJECTS_UI_DIR", "AA_UI_DIR")
RESULTS: list = []


def check(name: str, ok: bool, detail: object = "") -> None:
    RESULTS.append({"check": name, "status": "pass" if ok else "fail", "detail": str(detail)[:400]})
    print(("PASS " if ok else "FAIL ") + name + "  " + str(detail)[:300], flush=True)


def served(sidecar: str, home: str) -> dict:
    env = dict(os.environ)                                   # the job's own environment, as the browser gates get it, with a throwaway profile
    env.update({"HOME": home, "USERPROFILE": home, "APPDATA": os.path.join(home, "AppData"), "LOCALAPPDATA": os.path.join(home, "Local"),
                "XDG_STATE_HOME": os.path.join(home, "state"), "XDG_DATA_HOME": os.path.join(home, "share"), "PROJECTS_PORT": "0"})
    proc = subprocess.Popen([sidecar, "serve", "--exit-on-stdin-eof"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, cwd=home)
    lines: "queue.Queue[str]" = queue.Queue()
    threading.Thread(target=lambda: [lines.put(l.decode("utf-8", "replace")) for l in iter(proc.stdout.readline, b"")], daemon=True).start()
    try:
        end, log, found = time.monotonic() + 150, "", None
        while found is None:
            try:
                log += lines.get(timeout=1)
            except queue.Empty:
                if proc.poll() is not None or time.monotonic() > end:
                    raise RuntimeError("timed out after 150 s waiting for the service's address: " + log[-600:])
            found = re.search(r"http://127\.0\.0\.1:(\d+)/#lc=", log)
        base = f"http://127.0.0.1:{found.group(1)}"

        def get(path: str) -> bytes:
            for attempt in range(60):
                try:
                    with urllib.request.urlopen(base + path, timeout=15) as r:
                        return r.read()
                except OSError:
                    if attempt == 59:
                        raise
                    time.sleep(0.5)
            return b""
        page = get("/")
        names = sorted({m.decode() for m in re.findall(rb'(?:src|href)="(/[^"]+\.(?:js|css))"', page)})
        # line ends are normalised: a Windows checkout may hold the same text file with CRLF
        return {name: hashlib.sha256(get(name).replace(b"\r\n", b"\n")).hexdigest() for name in names}
    finally:
        try:
            proc.stdin.close()
            proc.wait(timeout=30)
        except Exception:  # noqa: BLE001
            proc.kill()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--sidecar", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    override = [v for v in OVERRIDES if os.environ.get(v)]
    check("no variable makes the service serve another UI than the one inside the installer", not override, override or "none of " + ", ".join(OVERRIDES) + " is set")
    home = tempfile.mkdtemp(prefix="aos-ui-id-")
    assets: dict = {}
    try:
        assets = served(os.path.abspath(a.sidecar), home)
        check("the installed service serves its page with a script and a stylesheet", any(n.endswith(".js") for n in assets) and any(n.endswith(".css") for n in assets), sorted(assets))
    except Exception as e:  # noqa: BLE001
        check("the installed service serves its page with a script and a stylesheet", False, f"{type(e).__name__}: {e}")
    finally:
        shutil.rmtree(home, ignore_errors=True)
    failed = sum(r["status"] == "fail" for r in RESULTS)
    fingerprint = hashlib.sha256(json.dumps(assets, sort_keys=True).encode()).hexdigest() if assets else ""
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump({"platform": platform.platform(), "ui": {"override": bool(override), "assets": assets, "fingerprint": fingerprint},
                   "results": RESULTS, "summary": {"pass": len(RESULTS) - failed, "fail": failed}}, fh, indent=1)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
