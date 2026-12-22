"""Run explicitly with pytest inside a disposable offline environment with Codex on PATH (Node for bridge cases)."""
import json
import os
import select
import shutil
import subprocess
import time

from pathlib import Path

import pytest

from agentic_os.local_agents import connect_agent, disconnect_agent, mcp_server_config
from tests.test_local_agent_gateway import app, call  # noqa: F401


def test_codex_client(app, tmp_path):
    link = connect_agent("Codex", client="generic", grants=["projects.read"], env=app["env"])
    config = mcp_server_config(link["token_file"], str(app["dir"]))
    exercise(tmp_path, link, config, app["url"], lambda: disconnect_agent(link["agent"]["id"], env=app["env"]))


def test_packaged_client(tmp_path):
    """Use the shipping CLI and bridge, without importing the checkout into the package."""
    binary = os.environ.get("NR_PACKAGED_SIDECAR")
    if not binary:
        pytest.skip("set NR_PACKAGED_SIDECAR to a verified package executable")
    env = dict(PATH=os.environ["PATH"], TMPDIR=str(tmp_path), HOME=str(tmp_path), XDG_STATE_HOME=str(tmp_path / "state"),
               PROJECTS_HOST="127.0.0.1", PROJECTS_PORT="0")

    def cli(*args):
        reply = subprocess.run([binary, "agent", *args], cwd=tmp_path, env=env, capture_output=True, timeout=30)
        if reply.returncode:
            raise RuntimeError("package CLI failed during " + args[0])
        return json.loads(reply.stdout)

    service = subprocess.Popen([binary, "serve", "--exit-on-stdin-eof"], env=env, cwd=tmp_path,
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 90
        while not cli("status").get("running"):
            if service.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("packaged gateway did not start")
            time.sleep(0.5)
        link = cli("connect", "--name", "Codex", "--grants", "projects.read")
        url = link["gateway"]["url"]
        assert url.startswith("http://127.0.0.1:")
        exercise(tmp_path, link, link["mcp_server"], url,
                 lambda: cli("disconnect", link["agent"]["id"])["disconnected"], package=binary)
    finally:
        service.stdin.close()
        try:
            service.wait(timeout=20)
        except subprocess.TimeoutExpired:
            service.kill()
            service.wait()


def exercise(tmp_path, link, config, base, revoke, *, package=None):
    exe = shutil.which("codex")
    assert exe
    command = config["command"]
    sibling = Path(package).resolve().with_name("rails-mcp") if package else None
    if command == "node":
        assert shutil.which("node")
        if sibling and sibling.exists():
            pytest.fail("package offered Node despite a bundled helper")
    else:
        assert sibling and sibling.is_file() and not sibling.is_symlink()
        assert Path(command) == sibling and os.access(sibling, os.X_OK)
        assert config["args"] == []
        assert config["env"] == {"RAILS_TOKEN_FILE": link["token_file"]}
    token = Path(link["token_file"]).read_text().strip()
    if not token or token in json.dumps(config):
        raise ValueError("invalid credential handoff")
    home = tmp_path / "client"
    home.mkdir(mode=0o700)
    env = {"HOME": str(home), "CODEX_HOME": str(home), "TMPDIR": str(home), "PATH": os.environ["PATH"]}
    settings = ["[mcp_servers.rails]", "command = " + json.dumps(command), "args = " + json.dumps(config["args"]),
                "[mcp_servers.rails.env]"]
    settings.extend(k + " = " + json.dumps(v) for k, v in config["env"].items())
    (home / "config.toml").write_text("\n".join(settings) + "\n")
    proc = subprocess.Popen([exe, "app-server"], env=env, cwd=home, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    pending = bytearray()

    class AgentRefused(Exception):
        pass

    def rpc(number, method, **params):
        request = dict(method=method, params=params)
        if number:
            request["id"] = number
        proc.stdin.write(json.dumps(request).encode() + b"\n")
        deadline = time.monotonic() + 60
        while number:
            if time.monotonic() >= deadline:
                raise TimeoutError(method)
            if b"\n" not in pending:
                if not select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                    raise TimeoutError(method)
                data = os.read(proc.stdout.fileno(), 65536)
                if not data:
                    raise RuntimeError("client exited during " + method)
                pending.extend(data)
                if len(pending) > 2**22:
                    raise ValueError("oversized client message")
                continue
            line, _, rest = pending.partition(b"\n")
            pending[:] = rest
            if token.encode() in line:
                raise RuntimeError("credential exposed by client")
            msg = json.loads(line)
            if msg.get("id") == number:
                if "error" in msg:
                    # rails-mcp rejects an unknown agent at discovery or a refused tool call.
                    # Other failures, including unavailable gateways, also use -32002.
                    if (msg["error"].get("code") == -32002 and "result" not in msg
                            and msg["error"].get("message") in {
                                "the app refused this agent: it was disconnected, or its permissions ended. "
                                "Connect it again in the app (Agents, Connect)",
                                "the app on this computer does not know this agent: it was disconnected, or its "
                                "permissions ended. Connect it again in the app (Agents, Connect) and put the new "
                                "settings in this client",
                            }):
                        raise AgentRefused
                    raise RuntimeError(method + " failed " + str(msg["error"]["code"]))
                return msg["result"]

    try:
        rpc(1, "initialize", clientInfo={"name": "qualification", "version": "1"},
            capabilities={"experimentalApi": True})
        rpc(None, "initialized")
        thread = rpc(2, "thread/start", cwd=str(home), ephemeral=True, approvalPolicy="never",
                     sandbox="read-only")["thread"]["id"]
        listing = rpc(3, "mcpServerStatus/list", threadId=thread, serverName="rails")
        tools = listing["data"][0]["tools"]
        assert set(tools) == {"projects_list", "projects_get_status"}
        args = dict(threadId=thread, server="rails", tool="projects_list", arguments={})
        result = rpc(4, "mcpServer/tool/call", **args)
        assert not result.get("isError")
        actual = json.loads(result["content"][0]["text"])
        url = base + "/api/agent-gateway/capabilities/projects.list/invoke"
        status, expected = call(url, token=token, method="POST", body={})
        assert status == 200 and expected["status"] == actual["status"] == "ok"
        assert isinstance(actual["output"], list) and actual["output"] == expected["output"]
        assert revoke()
        assert call(url, token=token, method="POST", body={})[0] in (401, 403)
        if command == "node":
            assert rpc(5, "mcpServer/tool/call", **args)["isError"]
        else:
            with pytest.raises(AgentRefused):
                rpc(5, "mcpServer/tool/call", **args)
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
