"""The full UI of the Mac App Store build loads under the App Sandbox (packaging/macos/sandbox_ui_check.py).

TestFlight build 1.0 (1) opened a blank page: ``/`` was 200 and every ``/assets/*`` script and stylesheet a 500, because the sandbox
refused a system file that ``mimetypes`` reads on first use (agentic_os/mime_types.py). The earlier sandboxed runs asked only for ``/``.

The sandboxed run needs macOS, Xcode's command line tools and an assembled Store app, so it runs only when ``RDO_MAS_SANDBOX_APP``
names one (``packaging/macos/build-mas.sh`` output: ``<out>/unsigned/rAIls Apps.app``); it is skipped elsewhere and in CI. It signs a
copy ad hoc under a scratch bundle id (``io.redevops.sandboxspike.uicheck``: its container is the only thing it leaves behind) and
never touches the real app or its container. The checks of the script itself run everywhere.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging" / "macos" / "sandbox_ui_check.py"


def _load():
    spec = importlib.util.spec_from_file_location("sandbox_ui_check", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_script_is_stdlib_only_and_never_names_the_real_bundle_id():
    src = SCRIPT.read_text(encoding="utf-8")
    assert "io.redevops.agentic-apps" not in src
    mod = _load()
    assert mod.DEFAULT_BUNDLE_ID.startswith(mod.SCRATCH_PREFIX) and mod.SCRATCH_PREFIX == "io.redevops.sandboxspike."
    assert mod.EXPECTED_TYPES[".js"] == "text/javascript" and mod.EXPECTED_TYPES[".css"] == "text/css"
    assert (ROOT / "packaging" / "macos" / "sandbox_check_host.c").is_file()


@pytest.mark.parametrize("bid", ["io.redevops.agentic-apps.r0prime.mas", "io.redevops.agentic-apps.r0prime", "com.example.x",
                                 "io.redevops.sandboxspike.x/../../y", "io.redevops.sandboxspike.x y"])
def test_it_refuses_any_bundle_id_but_a_scratch_one(tmp_path, bid):
    if sys.platform != "darwin":
        pytest.skip("the script stops at 'macOS only' first")
    app = tmp_path / "A.app"
    (app / "Contents" / "Resources" / "agentic_os" / "projects_ui").mkdir(parents=True)
    (app / "Contents" / "Resources" / "agentic_os" / "projects_ui" / "index.html").write_text("<!doctype html>")
    assert _load().main([str(app), "--work", str(tmp_path / "w"), "--bundle-id", bid]) == 2
    assert not (tmp_path / "w").exists()


def test_it_refuses_a_work_directory_that_is_not_empty(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("the script stops at 'macOS only' first")
    app = tmp_path / "A.app"
    (app / "Contents" / "Resources" / "agentic_os" / "projects_ui").mkdir(parents=True)
    (app / "Contents" / "Resources" / "agentic_os" / "projects_ui" / "index.html").write_text("<!doctype html>")
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "keep.txt").write_text("x")
    assert _load().main([str(app), "--work", str(tmp_path / "w")]) == 2
    assert (tmp_path / "w" / "keep.txt").read_text() == "x"


@pytest.mark.skipif(sys.platform != "darwin", reason="the App Sandbox is macOS only")
def test_the_store_builds_full_ui_loads_under_the_app_sandbox(tmp_path):
    app = os.environ.get("RDO_MAS_SANDBOX_APP", "").strip()
    if not app:
        pytest.skip("set RDO_MAS_SANDBOX_APP to an assembled Store app (build-mas.sh: <out>/unsigned/rAIls Apps.app)")
    if not Path(app, "Contents", "MacOS", "redevops-sidecar").is_file():
        pytest.fail(f"RDO_MAS_SANDBOX_APP={app} is not an assembled Store app")
    if shutil.which("xcrun", path="/usr/bin") is None or shutil.which("codesign", path="/usr/bin") is None:
        pytest.skip("Xcode command line tools (xcrun, codesign) are not available")
    work = tmp_path / "check"
    p = subprocess.run(["/usr/bin/python3", "-I", str(SCRIPT), app, "--work", str(work)], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8"}, timeout=900)
    assert p.returncode != 2, p.stderr[-3000:]
    rep = json.loads((work / "result.json").read_text(encoding="utf-8"))
    assert rep["sandboxed"]["host"] is True and rep["sandboxed"]["sidecar"] and all(x is True for x in rep["sandboxed"]["sidecar"]), rep["sandboxed"]
    assert rep["session_exchange"] == 200
    http = rep["http"]
    scripts = [k for k in http if k.startswith("/assets/") and k.endswith(".js")]
    styles = [k for k in http if k.startswith("/assets/") and k.endswith(".css")]
    assert scripts and styles, http
    for path in scripts + styles + ["/"]:
        assert http[path]["status"] == 200, (path, http[path])
        assert http[path]["bytes"] > 0, path
    assert all(http[s]["type"].split(";")[0] == "text/javascript" for s in scripts), http
    assert all(http[s]["type"].split(";")[0] == "text/css" for s in styles), http
    assert rep["failures"] == [] and p.returncode == 0, (rep["failures"], p.stdout[-2000:])
