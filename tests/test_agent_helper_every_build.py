"""Connecting an AI agent works the same in every desktop build: the bundled helper ``rails-mcp``, not Node.js.

The release gate found that the macOS DMG and the Linux deb told an MCP client to start ``node``, which a fresh computer does not have, while
only the Mac App Store build shipped the helper. Every installed build now hands out the helper; the build that keeps the token in a private
file (every build but the Store one) gives the helper that file (``RAILS_TOKEN_FILE``), so no secret is printed, and keeps the Node.js bridge
only as the last alternative. docs/EDITIONS.md lists what still differs (the Store build shows the token once and writes no file).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_os import local_agents as L

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mas_agent_connect import INIT, _free_port, _run_helper, _running_app, helper  # noqa: E402,F401  (helper: the built-helper fixture)


@pytest.fixture
def default_env(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
    return {"AGENTIC_OS_LOCAL_AGENTS_DIR": str(tmp_path / "agents"), "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.sqlite")}


def _bundled(tmp_path, monkeypatch):
    h = tmp_path / "app" / "rails-mcp"
    h.parent.mkdir(parents=True)
    h.write_bytes(b"\x7fELF helper")
    monkeypatch.setattr(L, "helper_path", lambda env=None: h)
    return h


def test_an_installed_build_hands_out_the_helper_with_the_token_file_and_never_the_token(tmp_path, monkeypatch, default_env):
    h = _bundled(tmp_path, monkeypatch)
    out = L.connect_agent("Claude Desktop", grants=["projects.read"], client="claude-desktop", env=default_env)
    token_file = out["token_file"]
    token = Path(token_file).read_text().strip()
    assert token.startswith("rla_") and token not in json.dumps(out) and "token" not in out
    assert out["mcp_server"] == {"command": str(h), "args": [], "env": {"RAILS_TOKEN_FILE": token_file}}
    assert [s["client"] for s in out["setup"]] == ["claude-desktop", "claude-code", "cursor", "gemini-cli", "generic", "node"]
    assert not any(s["advanced"] for s in out["setup"])                                            # Node.js only as the last alternative
    for c in ("claude-desktop", "cursor", "gemini-cli", "generic"):
        entry = json.loads(next(s for s in out["setup"] if s["client"] == c)["text"])
        assert entry == {"mcpServers": {"rails": out["mcp_server"]}}, c
    code = next(s for s in out["setup"] if s["client"] == "claude-code")["text"]
    assert code.startswith("claude mcp add --transport stdio --env RAILS_TOKEN_FILE=") and str(h) in code and token not in code
    node = out["setup"][-1]
    assert "needs Node.js" in node["title"] and json.loads(node["text"])["mcpServers"]["rails"]["command"] == "node"
    assert out["mcp_server_node"]["command"] == "node" and out["mcp_server_node"]["env"]["RAILS_TOKEN_FILE"] == token_file


def test_a_source_checkout_without_a_helper_gives_the_node_settings(default_env):
    out = L.connect_agent("dev", grants=["projects.read"], env=default_env)
    assert out["mcp_server"]["command"] == "node" and "setup" not in out


@pytest.mark.skipif(os.name == "nt", reason="snap and AppImage are Linux packages (the Windows helper is rails-mcp.exe in the install folder)")
def test_the_helper_path_survives_a_snap_update_and_an_appimage_restart(tmp_path, monkeypatch):
    snap = tmp_path / "snap" / "railsapps" / "42"
    (snap / "usr" / "bin").mkdir(parents=True)
    side, helper_bin = snap / "usr" / "bin" / "redevops-sidecar", snap / "usr" / "bin" / "rails-mcp"
    side.write_bytes(b"s"); helper_bin.write_bytes(b"h")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(side))
    assert L.helper_path({}) == helper_bin
    # the snap's `current` link is handed out when it leads to the same helper
    current = Path("/snap/railsapps/current/usr/bin/rails-mcp")
    monkeypatch.setattr(Path, "is_file", lambda self: True if str(self) == str(current) else os.path.isfile(self))
    assert L.helper_path({"SNAP": str(snap), "SNAP_NAME": "railsapps"}) == current
    monkeypatch.undo()
    # an AppImage: copied once to the agents directory and refreshed when the app's copy changes
    agents = tmp_path / "agents"
    stable = L.stable_helper(helper_bin, agents, {"APPIMAGE": "/home/u/Agentic.AppImage"})
    assert stable == agents / "bin" / "rails-mcp" and stable.read_bytes() == b"h" and os.access(stable, os.X_OK)
    helper_bin.write_bytes(b"h2")
    assert L.stable_helper(helper_bin, agents, {"APPIMAGE": "x"}).read_bytes() == b"h2"
    assert L.stable_helper(helper_bin, agents, {}) == helper_bin                                   # everywhere else: where it is installed


def test_every_desktop_build_bundles_the_helper():
    conf = json.loads((REPO / "deploy" / "launcher" / "src-tauri" / "tauri.conf.json").read_text())
    assert "binaries/rails-mcp" in conf["bundle"]["externalBin"] and "binaries/redevops-sidecar" in conf["bundle"]["externalBin"]
    # the Store flavour installs its own sandboxed copy (packaging/macos/build-mas.sh), so it does not take the bundler's
    mas = json.loads((REPO / "deploy" / "launcher" / "src-tauri" / "tauri.mas.conf.json").read_text())
    assert mas["bundle"]["externalBin"] == ["binaries/redevops-sidecar"]
    stage = (REPO / "packaging" / "stage-sidecar.sh").read_text()
    assert "deploy/mcp-helper" in stage and "rails-mcp-$TRIPLE" in stage and "--locked" in stage


# ── against a real default-build sidecar, with the helper built from source ─────────────────────────────────────────────────────

def test_the_helper_reaches_a_default_build_with_the_token_file(helper, tmp_path):
    agent_port = _free_port()
    with _running_app(tmp_path / "home", agent_port, store=False) as (found, agents_dir, probe, _log):
        assert found["agent_url"] == f"http://127.0.0.1:{agent_port}"
        out = L.connect_agent("helper test", grants=["projects.read"], client="generic", env=probe)
        token_file = out["token_file"]
        replies, err = _run_helper(helper, {"RAILS_TOKEN_FILE": token_file, "RAILS_AGENT_PORTS": str(agent_port)},
                                   [INIT, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
        tools = [t["name"] for t in replies[1]["result"]["tools"]]
        assert "projects_list" in tools, err
        assert Path(token_file).read_text().strip() not in err
