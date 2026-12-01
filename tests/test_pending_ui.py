"""The Approvals badge, the Approvals list, Today, Attention and Sidekick agree on what waits, in a real browser, and follow a decision made with the real button.

Opt-in like the other browser tests: ``RDO_BROWSER_TESTS=1``, ``node`` and Playwright resolvable from ``$PW_ROOT`` (a directory with node_modules), Chromium installed. The run itself
is ``packaging/acceptance/pending_ui.mjs``, which also runs against the installed candidate in desktop-candidate-acceptance.yml (the same script, the installed sidecar)."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "packaging" / "acceptance" / "pending_ui.mjs"
PW = os.environ.get("PW_ROOT", "")
ready = os.environ.get("RDO_BROWSER_TESTS") == "1" and shutil.which("node") and PW and (Path(PW) / "node_modules").is_dir()
pytestmark = pytest.mark.skipif(not ready, reason="browser tests are opt-in: RDO_BROWSER_TESTS=1, node and Playwright in $PW_ROOT")


def test_every_surface_agrees_and_follows_a_decision_in_a_real_browser(tmp_path):
    wrapper = tmp_path / "sidecar.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{REPO / "packaging" / "sidecar_main.py"}" "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    out = tmp_path / "result.json"
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "PW_ROOT", "SYSTEMROOT", "PYTHONPATH")}
    env["PYTHONPATH"] = str(REPO)
    done = subprocess.run(["node", str(SCRIPT), str(wrapper), str(out), str(tmp_path / "evidence")], env=env, capture_output=True, text=True, timeout=600)
    result = json.loads(out.read_text()) if out.exists() else {"results": [], "failed": 99}
    failed = [r for r in result["results"] if r["status"] != "PASS"]
    assert done.returncode == 0 and not failed and result["passed"] >= 7, (failed, done.stdout[-1500:], done.stderr[-500:])
