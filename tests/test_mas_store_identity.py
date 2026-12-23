"""The Mac App Store build names itself as its App Store record and bundle do, and shows no pre-release wording (App Review
Guidelines 2.1, 2.2, 2.3.8); every other build is byte-for-byte unchanged.

The About record (Licenses/about.json) is shared with the default build and names that build's product ("Agentic Apps R0-prime"),
version, release line (r0-prime), build mode (private-candidate) and bundle identifier. What the Store build shows instead:

* the sidecar's /about/ page script: its STORE line carries the app's own name, bundle identifier, version and build number
  (agentic_os/about_ui.py store_script, agentic_os/distribution.py store_identity: the Info.plist next to Contents/MacOS);
* the Projects UI sign-in panel and service-lost notice (local_capability_shim.js) name the "rAIls Apps" window;
* the notices file: title line "rAIls Apps (macos)" and the reference notices' Store wording (title_mas / note_mas).

The launcher page's own About view is covered by tests/test_launcher_tauri_config.py and tests/test_launcher_page_browser.py.
Only RFC 5737 / example.invalid values; nothing here reads the real app or its container.
"""
from __future__ import annotations

import json
import plistlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import agentic_os.about_ui as about_ui
from agentic_os import distribution
from agentic_os.local_capability import LocalCapability
from agentic_os.local_capability_ui import shim_source
from agentic_os.projects_api import SampleProjectionProvider, mounted_app

from .about_fixture import make_notices, make_root, run_generate, stage_folder

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "agentic_os" / "about_assets"
NOTICES = ROOT / "packaging" / "notices"
STORE_IDENTITY = {"name": "rAIls Apps", "bundle_identifier": "io.redevops.agentic-apps.r0prime.mas", "version": "1.0", "build": "3"}
# What App Review reads as a beta, demo or candidate, and the default build's product name.
STORE_ABSENT = ("candidate", "r0-prime", "preview", "beta", "test build", "release line")


@pytest.fixture
def mas(monkeypatch):
    monkeypatch.setenv(distribution.DISTRIBUTION_ENV, "mas")
    monkeypatch.delenv("AGENTIC_OS_CONTAINER", raising=False)


@pytest.fixture
def default_build(monkeypatch):
    monkeypatch.delenv(distribution.DISTRIBUTION_ENV, raising=False)
    monkeypatch.delenv("AGENTIC_OS_CONTAINER", raising=False)


def _bundle(tmp_path: Path, info) -> Path:
    """A stand-in <App>.app with Contents/Info.plist and Contents/MacOS/redevops-sidecar; returns the executable's path."""
    contents = tmp_path / "rAIls Apps.app" / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    exe = contents / "MacOS" / "redevops-sidecar"
    exe.write_bytes(b"")
    if info is not None:
        (contents / "Info.plist").write_bytes(info if isinstance(info, bytes) else plistlib.dumps(info))
    return exe


# ------------------------------------------------------------------------------------------------ distribution.store_identity
def test_the_store_name_is_the_name_of_the_store_record():
    overlay = json.loads((ROOT / "deploy" / "launcher" / "src-tauri" / "tauri.mas.conf.json").read_text(encoding="utf-8"))
    assert distribution.STORE_NAME == overlay["productName"] == "rAIls Apps"


def test_the_store_identity_comes_from_the_apps_own_info_plist(mas, tmp_path):
    exe = _bundle(tmp_path, {"CFBundleIdentifier": "io.redevops.agentic-apps.r0prime.mas", "CFBundleShortVersionString": "1.0",
                             "CFBundleVersion": "3", "RedevopsReleaseLine": "r0-prime"})
    assert distribution.store_identity(str(exe)) == STORE_IDENTITY


def test_the_store_identity_keeps_only_well_formed_values(mas, tmp_path):
    exe = _bundle(tmp_path, {"CFBundleIdentifier": "io.example.<b>", "CFBundleShortVersionString": "1.0-beta", "CFBundleVersion": 3})
    assert distribution.store_identity(str(exe)) == {"name": "rAIls Apps", "bundle_identifier": "", "version": "", "build": ""}


@pytest.mark.parametrize("info", [None, b"not a plist", b"\x00" * (300 * 1024), plistlib.dumps(["a list"])])
def test_an_unreadable_info_plist_gives_the_store_name_only(mas, tmp_path, info):
    exe = _bundle(tmp_path, info)
    assert distribution.store_identity(str(exe)) == {"name": "rAIls Apps", "bundle_identifier": "", "version": "", "build": ""}


def test_every_other_build_has_no_store_identity(default_build, tmp_path):
    exe = _bundle(tmp_path, {"CFBundleIdentifier": "io.redevops.agentic-apps.r0prime.mas", "CFBundleShortVersionString": "1.0"})
    assert distribution.store_identity(str(exe)) == {}


# ------------------------------------------------------------------------------------------------ the /about/ page script
def test_the_page_script_has_exactly_one_store_line_and_serves_it_unchanged_outside_the_store_build(default_build):
    js = (ASSETS / "app.js").read_bytes()
    assert js.count(about_ui.STORE_LINE) == 1
    assert about_ui.store_script(js) == js
    assert about_ui.store_script(js, {}) == js


def test_the_store_build_fills_the_store_line_with_its_own_identity():
    js = (ASSETS / "app.js").read_bytes()
    out = about_ui.store_script(js, STORE_IDENTITY)
    assert out.count(b"var STORE = null;") == 0
    line = re.search(rb"\n  var STORE = (\{.*\});\n", out)
    assert line and json.loads(line.group(1)) == STORE_IDENTITY
    assert out.replace(line.group(0), b"\n" + about_ui.STORE_LINE) == js       # nothing else changes
    # markup cannot end up in the literal (the values are checked before, and "<" is escaped anyway)
    odd = about_ui.store_script(js, {"name": "</script><b>", "bundle_identifier": "", "version": "", "build": ""})
    assert b"</script>" not in odd and b"<b>" not in odd


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.delenv("REDEVOPS_DISTRIBUTION_BUILD", raising=False)
    monkeypatch.delenv("AGENT_GATEWAY_TOKEN", raising=False)
    root = make_root(tmp_path)
    notices = make_notices(tmp_path)
    run_generate(root, notices)
    return stage_folder(root, notices, tmp_path / "Licenses")


def _client(folder: Path, monkeypatch) -> TestClient:
    monkeypatch.setenv("AGENTIC_OS_LICENSES_DIR", str(folder))
    return TestClient(mounted_app("", SampleProjectionProvider(), capability=LocalCapability(port=8787)), base_url="http://127.0.0.1:8787")


def test_the_store_build_serves_its_identity_in_the_page_script_and_the_record_unchanged(mas, folder, monkeypatch):
    monkeypatch.setattr(distribution, "store_identity", lambda executable=None: dict(STORE_IDENTITY))
    c = _client(folder, monkeypatch)
    js = c.get("/about/app.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert b'var STORE = {"name":"rAIls Apps","bundle_identifier":"io.redevops.agentic-apps.r0prime.mas","version":"1.0","build":"3"};' in js.content
    assert c.get("/about/about.json").content == (folder / "about.json").read_bytes()     # the record itself is not rewritten


def test_every_other_build_serves_the_page_script_byte_for_byte(default_build, folder, monkeypatch):
    c = _client(folder, monkeypatch)
    assert c.get("/about/app.js").content == (ASSETS / "app.js").read_bytes()


def test_the_page_script_shows_the_store_identity_instead_of_the_records_default_build_facts():
    js = (ASSETS / "app.js").read_text(encoding="utf-8")
    render = js.split("function render() {")[1].split("\n  }\n")[0]
    for needle in ('var name = STORE ? STORE.name : p.name, version = STORE ? STORE.version : p.version;',
                   'if (STORE.build) { fact(dl, "Build", STORE.build); }',
                   'if (!STORE) { fact(dl, "Launcher", p.launcher.binary + " " + p.launcher.version); }',
                   'fact(dl, "Bundle identifier", STORE ? STORE.bundle_identifier : p.bundle_identifier, true)'):
        assert needle in render, needle
    # the release line and the candidate tag are in the non-Store branch only
    store_branch, default_branch = render.split("if (STORE) {")[1].split("} else {")[:2]
    assert "release_line" not in store_branch and "private candidate" not in store_branch
    assert 'rl.appendChild(el("span", { "class": "tag", text: RELEASE_TAGS[releaseState()] }));' in default_branch.split("\n    }\n")[0]
    assert 'STORE ? "Source access for this build is not published yet." : "Source access for this build is not published yet (private candidate)."' in js


# ------------------------------------------------------------------------------------------------ sign-in panel and notices
def test_the_store_builds_sign_in_panel_and_notices_name_the_store_window(mas):
    raw = (ROOT / "agentic_os" / "local_capability_shim.js").read_bytes()
    src = shim_source()
    assert b"R0-prime" not in src and b"Agentic Apps" not in src
    # 6 places name the window: the heading, the "ask the window" line, the two "go back and press Start & open" errors, and
    # (#1246) the typed-code instruction and the "too many requests: press Deny all waiting" refusal. Each must name the Store window
    assert src.count(b"rAIls Apps window") == raw.count(b"Agentic Apps R0-prime window") == 6
    assert src.count(b"local rAIls Apps service") == raw.count(b"local Agentic Apps service") == 3
    assert b"var IN_CONTAINER = false;" in src
    # TF-10: the panel does not offer the developer path ("Running the server yourself?"): the Store app's server is started only by its window
    assert b"var STORE_BUILD = true;" in src and b"var STORE_BUILD = false;" in raw


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_store_builds_sign_in_panel_has_no_developer_wording_and_the_default_one_keeps_it(mas, monkeypatch, tmp_path):
    from tests import test_local_capability as lc
    (tmp_path / "agentic_os").mkdir()
    (tmp_path / "agentic_os" / "local_capability_shim.js").write_bytes(shim_source())
    monkeypatch.setattr(lc, "ROOT", tmp_path)
    shown = " ".join(t for s in lc._run_shim(tmp_path, "none")["snaps"] for t in s["texts"])
    assert "Running the server yourself" not in shown and "serve command" not in shown, shown
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
    (tmp_path / "agentic_os" / "local_capability_shim.js").write_bytes(shim_source())
    shown = " ".join(t for s in lc._run_shim(tmp_path, "none")["snaps"] for t in s["texts"])
    assert "Running the server yourself" in shown, shown


def test_every_other_build_serves_the_shim_byte_for_byte(default_build):
    assert shim_source() == (ROOT / "agentic_os" / "local_capability_shim.js").read_bytes()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_store_builds_sign_in_page_sends_the_user_to_the_rails_apps_window(mas, monkeypatch, tmp_path):
    from tests import test_local_capability as lc
    (tmp_path / "agentic_os").mkdir()
    (tmp_path / "agentic_os" / "local_capability_shim.js").write_bytes(shim_source())
    monkeypatch.setattr(lc, "ROOT", tmp_path)
    for mode in ("none", "neterr", "e500"):
        shown = " ".join(t for s in lc._run_shim(tmp_path, mode)["snaps"] for t in s["texts"])
        assert "rAIls Apps window" in shown and "R0-prime" not in shown, (mode, shown)
        assert not [w for w in STORE_ABSENT if w in shown.lower()], (mode, shown)


# ------------------------------------------------------------------------------------------------ the notices file
def _sbom(tmp: Path, limitations=()) -> Path:
    p = tmp / "sbom.json"
    p.write_text(json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.5", "metadata": {
        "properties": [{"name": f"redevops:limitation:{x}", "value": "x"} for x in limitations]}, "components": []}))
    return p


def _generate(tmp: Path, flavour: str, title: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location("generate_notices_store_test", NOTICES / "generate_notices.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    out = tmp / flavour
    gen.run(_sbom(tmp, ["L-CPYTHON-EXT"]), [], [], NOTICES / "texts", NOTICES / "components.json", out, title, [], flavour)
    return (out / "THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8"), json.loads((out / "notices-report.json").read_text())


def test_the_store_builds_notices_use_the_store_wording_and_the_default_build_keeps_its_own(tmp_path):
    ref = next(r for r in json.loads((NOTICES / "components.json").read_text(encoding="utf-8"))["reference_notices"]
               if r["id"] == "cpython-interpreter-libraries")
    text, rep = _generate(tmp_path, "mas", "rAIls Apps (macos)")
    assert text.startswith("THIRD-PARTY NOTICES - rAIls Apps (macos)\n")
    assert [r["title"] for r in rep["reference_notices"]] == [ref["title_mas"]] and rep["reference_notices"][0]["note"] == ref["note_mas"]
    for ln in text.splitlines():
        if ln.startswith(("[R", "Note:", "THIRD-PARTY")):
            assert not [w for w in STORE_ABSENT if w in ln.lower()], ln
    dtext, drep = _generate(tmp_path, "default", "Agentic Apps R0-prime (macos)")
    assert dtext.startswith("THIRD-PARTY NOTICES - Agentic Apps R0-prime (macos)\n")
    assert [r["title"] for r in drep["reference_notices"]] == [ref["title"]] and drep["reference_notices"][0]["note"] == ref["note"]
    # the Store wording states the same facts: only the build is named differently
    assert ref["title_mas"].replace("the macOS build", "the local macOS candidate") == ref["title"]
    assert ref["note_mas"].split(": ", 1)[1] == ref["note"].split(": ", 1)[1]


def test_the_notices_step_takes_the_store_title_and_flavour_only_in_the_store_build():
    sh = (NOTICES / "build-licenses.sh").read_text(encoding="utf-8")
    block = sh.split('PRODUCT_TITLE="$(python3 -I "$ROOT/packaging/tools/identity.py" get product_name)"; FLAVOUR_ARGS=()')[1].split("set +e")[0]
    assert 'if [ "${SIDECAR_FLAVOUR:-default}" = mas ]; then' in block
    assert '"$ROOT/deploy/launcher/src-tauri/tauri.mas.conf.json"' in block and "FLAVOUR_ARGS=(--flavour mas)" in block
    assert '--title "$PRODUCT_TITLE ($PLATFORM)" ${FLAVOUR_ARGS[@]+"${FLAVOUR_ARGS[@]}"} $FAIL' in sh
    assert "export SIDECAR_LAYOUT=onedir SIDECAR_FLAVOUR=mas" in (ROOT / "packaging" / "macos" / "build-mas.sh").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
@pytest.mark.parametrize("flavour,title,args", [("", "Agentic Apps R0-prime", ""), ("mas", "rAIls Apps", "--flavour mas")])
def test_the_notices_step_resolves_title_and_flavour(tmp_path, flavour, title, args):
    """The lines of build-licenses.sh that pick the title and the flavour argument, run on their own."""
    sh = (NOTICES / "build-licenses.sh").read_text(encoding="utf-8")
    start = sh.index('PRODUCT_TITLE="$(python3 -I')
    snippet = 'set -euo pipefail\nROOT="$1"\n' + sh[start:sh.index("set +e", start)] + \
        'printf "%s|%s\\n" "$PRODUCT_TITLE" "${FLAVOUR_ARGS[*]+${FLAVOUR_ARGS[*]}}"\n'
    (tmp_path / "s.sh").write_text(snippet)
    env = {"PATH": "/usr/bin:/bin", "SIDECAR_FLAVOUR": flavour} if flavour else {"PATH": "/usr/bin:/bin"}
    out = subprocess.run(["bash", str(tmp_path / "s.sh"), str(ROOT)], capture_output=True, text=True, env=env, timeout=30)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"{title}|{args}"
