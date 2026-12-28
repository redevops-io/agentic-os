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


# ── the follow-ups of the security review of #1192 (F1, F2, F3, F5) ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("where", ["/Volumes/rAIls Apps/rAIls Apps.app/Contents/MacOS/rails-mcp",
                                   "/private/var/folders/x/T/AppTranslocation/0A1B/d/rAIls Apps.app/Contents/MacOS/rails-mcp"])
@pytest.mark.skipif(os.name == "nt", reason="macOS disk images and App Translocation, snap and AppImage paths: POSIX layouts only")
def test_review_f1_a_helper_on_a_disk_image_or_translocated_is_never_handed_out(tmp_path, where):
    # a path under /Volumes can later lead to another user's program (an image mounted under the same name); a translocated path dies at a
    # restart: both are copied to the private agents directory, and the copy is what a client is given
    assert L._transient_helper(Path(where), {}) is True
    real = tmp_path / "app" / "rails-mcp"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"\xcf\xfa\xed\xfe helper")
    agents = tmp_path / "agents"
    assert L._transient_helper(real, {}) is False and L.stable_helper(real, agents, {}) == real     # an installed app's own path is kept
    copied = L._copy_helper(real, agents)
    assert copied == agents / "bin" / "rails-mcp" and copied.read_bytes() == real.read_bytes()
    assert os.name == "nt" or oct(os.stat(agents / "bin").st_mode & 0o777) == "0o700"


@pytest.mark.skipif(os.name == "nt", reason="macOS disk images and App Translocation, snap and AppImage paths: POSIX layouts only")
def test_review_f1_connect_from_a_disk_image_hands_out_the_private_copy(tmp_path, monkeypatch, default_env):
    real = tmp_path / "app" / "rails-mcp"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"helper on the image")
    on_image = Path("/Volumes/rAIls Apps/rAIls Apps.app/Contents/MacOS/rails-mcp")
    monkeypatch.setattr(L, "helper_path", lambda env=None: on_image)
    monkeypatch.setattr(L, "_copy_helper", lambda h, d, _orig=L._copy_helper: _orig(real, d))     # read the bytes from the stand-in file
    out = L.connect_agent("from the image", grants=["projects.read"], client="claude-desktop", env=default_env)
    cmd = out["mcp_server"]["command"]
    assert cmd == str(Path(default_env["AGENTIC_OS_LOCAL_AGENTS_DIR"]) / "bin" / "rails-mcp") and Path(cmd).read_bytes() == b"helper on the image"
    assert "/Volumes/" not in json.dumps(out["setup"])


@pytest.mark.skipif(os.name == "nt", reason="macOS disk images and App Translocation, snap and AppImage paths: POSIX layouts only")
def test_review_f2_snap_paths_go_through_current_and_the_instance_name(tmp_path, monkeypatch):
    home = tmp_path / "home" / "u" / "snap" / "railsapps_x"
    rev = home / "42"
    (rev / ".local" / "state").mkdir(parents=True)
    os.symlink("42", home / "current")
    env = {"SNAP": "/snap/railsapps_x/42", "SNAP_USER_DATA": str(rev), "SNAP_INSTANCE_NAME": "railsapps_x", "SNAP_NAME": "railsapps"}
    tok = str(rev / ".local" / "state" / "agents" / "tokens" / "a.token")
    assert L.stable_user_path(tok, env) == str(home / "current" / ".local" / "state" / "agents" / "tokens" / "a.token")
    assert L.stable_user_path("/elsewhere/a.token", env) == "/elsewhere/a.token"
    assert L.stable_user_path(tok, {}) == tok                                                     # not a snap: unchanged
    os.remove(home / "current")
    os.symlink("41", home / "current")
    assert L.stable_user_path(tok, env) == tok                                                    # `current` is another revision: unchanged
    # the helper of a parallel instance is its own /snap/<instance>/current
    snap = tmp_path / "snap" / "railsapps_x" / "42"
    (snap / "usr" / "bin").mkdir(parents=True)
    side, helper_bin = snap / "usr" / "bin" / "redevops-sidecar", snap / "usr" / "bin" / ("rails-mcp" + (".exe" if os.name == "nt" else ""))
    side.write_bytes(b"s"); helper_bin.write_bytes(b"h")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(side))
    seen = []
    monkeypatch.setattr(Path, "is_file", lambda self: seen.append(str(self)) or os.path.isfile(self) or str(self).startswith("/snap/"))
    got = L.helper_path({"SNAP": str(snap), "SNAP_INSTANCE_NAME": "railsapps_x", "SNAP_NAME": "railsapps"})
    if os.name != "nt":
        assert str(got).startswith("/snap/railsapps_x/current/") and "/snap/railsapps/current" not in " ".join(seen)


@pytest.mark.skipif(os.name == "nt", reason="macOS disk images and App Translocation, snap and AppImage paths: POSIX layouts only")
def test_review_f2_connect_in_a_snap_hands_out_the_token_through_current(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("snap is a Linux package")
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
    home = tmp_path / "snap" / "railsapps"
    rev = home / "7"
    rev.mkdir(parents=True)
    os.symlink("7", home / "current")
    env = {"AGENTIC_OS_LOCAL_AGENTS_DIR": str(rev / "agents"), "AGENTIC_OS_AUTHORITY_DB": str(rev / "authority.sqlite"),
           "SNAP": "/snap/railsapps/7", "SNAP_USER_DATA": str(rev), "SNAP_INSTANCE_NAME": "railsapps"}
    _bundled(tmp_path, monkeypatch)
    out = L.connect_agent("snap agent", grants=["projects.read"], client="generic", env=env)
    assert out["token_file"].startswith(str(home / "current") + "/") and "/7/" not in out["token_file"]
    assert out["mcp_server"]["env"]["RAILS_TOKEN_FILE"] == out["token_file"] and Path(out["token_file"]).read_text().startswith("rla_")
    assert out["mcp_server_node"]["env"]["RAILS_AGENTS_DIR"] == str(home / "current" / "agents")


@pytest.mark.skipif(os.name == "nt", reason="macOS disk images and App Translocation, snap and AppImage paths: POSIX layouts only")
def test_review_f3_the_helper_copy_is_refreshed_at_every_start(tmp_path, monkeypatch):
    real = tmp_path / "mnt" / "usr" / "bin" / "rails-mcp"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"v1")
    monkeypatch.setattr(L, "helper_path", lambda env=None: real)
    agents = tmp_path / "agents"
    appimage = {"APPIMAGE": "/home/u/rAIls.AppImage", "APPDIR": str(tmp_path / "mnt")}
    assert L.refresh_helper_copy(agents, appimage) == agents / "bin" / "rails-mcp"
    real.write_bytes(b"v2")                                                                      # an update of the AppImage
    L.refresh_helper_copy(agents, appimage)
    assert (agents / "bin" / "rails-mcp").read_bytes() == b"v2"
    # an APPIMAGE leaked into another build's environment: the helper is not inside APPDIR, so it is not copied
    other = tmp_path / "other"
    assert L.refresh_helper_copy(other, {"APPIMAGE": "x", "APPDIR": "/tmp/.mount_elsewhere"}) is None and not (other / "bin").exists()
    # an app moved to Applications later keeps the copy its earlier agents point at current
    real.write_bytes(b"v3")
    L.refresh_helper_copy(agents, {})
    assert (agents / "bin" / "rails-mcp").read_bytes() == b"v3"
    serve = (REPO / "agentic_os" / "local_serve.py").read_text()
    assert "refresh_helper_copy(agents_dir, env)" in serve


def test_review_f5_the_claude_code_command_is_quoted_for_the_system_it_runs_on(tmp_path, monkeypatch, default_env):
    _bundled(tmp_path, monkeypatch)
    monkeypatch.setattr(L.os, "name", "nt")
    assert L._shell_word(r"C:\Program Files\rAIls Apps\rails-mcp.exe") == r'"C:\Program Files\rAIls Apps\rails-mcp.exe"'
    assert L._shell_word(r"C:\Users\u\AppData\a.token") == r'"C:\Users\u\AppData\a.token"'      # always quoted: & ( ) ^ stay literal
    assert L._shell_word(r"C:\R&D\rails-mcp.exe") == r'"C:\R&D\rails-mcp.exe"'
    assert L._shell_word("C:\\dir\\") == '"C:\\dir\\\\"'                     # a trailing backslash does not escape the closing quote
    monkeypatch.setattr(L.os, "name", "posix")
    assert L._shell_word("/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp") == "'/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp'"
    monkeypatch.undo()


@pytest.mark.parametrize("folder", ["Users\\a$b", "Users\\%USERNAME%", "Users\\a`b", "Users\\a!b"])
def test_review_r_f5_a_windows_path_a_terminal_would_expand_gets_no_command(tmp_path, monkeypatch, default_env, folder):
    # cmd.exe expands %VAR% and PowerShell $var inside double quotes: no quoting keeps them literal, so no command is offered for such
    # a path, only the JSON settings (which no shell reads), and a note says why
    h = _bundled(tmp_path, monkeypatch)
    monkeypatch.setattr(L, "_windows_terminal", lambda: True)                       # not os.name: pathlib reads it too
    for word in (f"C:\\{folder}\\rails-mcp.exe", f"C:\\{folder}\\a.token"):
        with pytest.raises(L.NotShellSafe):
            L._shell_word(word)
    token_file = f"C:\\{folder}\\agents\\tokens\\a.token"
    monkeypatch.setattr(L, "stable_helper", lambda found, agents, env=None: found)
    out = L.file_client_setup(token_file, {}, {"command": "node", "args": [], "env": {}}, client="claude-code", env=default_env)
    assert "claude-code" not in [s["client"] for s in out["setup"]] and out["setup"][0]["client"] == "claude-desktop"
    assert len(out["notes"]) == 1 and "No Claude Code command is offered" in out["notes"][0] and ".mcp.json" in out["notes"][0]
    assert json.loads(out["setup"][0]["text"])["mcpServers"]["rails"]["env"]["RAILS_TOKEN_FILE"] == token_file   # the JSON entry stays
    # the helper path itself with a $ in it: the same
    monkeypatch.setattr(L, "helper_path", lambda env=None: Path(f"C:\\{folder}\\rails-mcp.exe"))
    out = L.store_client_setup("rla_" + "t" * 43, {"running": False}, env=default_env)
    assert "claude-code" not in [s["client"] for s in out["setup"]] and any("No Claude Code command" in n for n in out["notes"])
    assert "claude-desktop" in [s["client"] for s in out["setup"]] and h.exists()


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
