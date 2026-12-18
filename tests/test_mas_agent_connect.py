"""Connecting an external agent to the Mac App Store build (UIA-07): no Node, no file in the app's container, one stable address.

The sidecar is started the way the Store launcher starts it (packaged profile, per-user state in a temporary home, the Store
distribution marker) with its stable agent port moved to a free port for the test. Everything is asked over the real socket:

* the agent port serves the Governed Agent Gateway to a connected agent's bearer and nothing else (no UI, no session routes, no web
  page, no other Host);
* ``/api/agent-gateway/hello`` proves the app issued a token before a helper sends it, bound to the port asked;
* MCP over Streamable HTTP lists exactly the agent's grants, calls a read tool through the governed path, and stops at revocation;
* connecting in the Store build returns the token once with ready settings per client and writes no token file;
* Settings, Authority reads the real envelopes from the authority store.
"""
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from agentic_os import desktop_profile, local_agents as L
from agentic_os.local_agents import LocalAgentStore, discover_gateway

REPO = Path(__file__).resolve().parents[1]
ENTRY = REPO / "packaging" / "sidecar_main.py"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}}


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def http(url, *, token=None, method="GET", body=None, headers=None):
    h = {"content-type": "application/json", "accept": "application/json, text/event-stream", **(headers or {})}
    if token:
        h["authorization"] = "Bearer " + token
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(url, method=method, data=data, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, (json.loads(raw) if raw else None)
        except ValueError:
            return e.code, {"raw": raw[:200].decode(errors="replace")}


#: Windows: without SYSTEMROOT a child process cannot load Winsock (WinError 10106), so it cannot open a socket
_WINDOWS = {k: os.environ[k] for k in ("SYSTEMROOT", "SystemRoot", "WINDIR") if os.name == "nt" and k in os.environ}


@contextlib.contextmanager
def _running_app(home, agent_port, store=True):
    """A sidecar started the way the launcher starts it (Store-flavoured unless ``store`` is False), its agent port list being ``agent_port`` only."""
    home.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "USERPROFILE": str(home), "XDG_STATE_HOME": str(home / "state"),
           "LOCALAPPDATA": str(home / "state"), "PYTHONPATH": str(REPO), "PROJECTS_PORT": str(port), "PROJECTS_HOST": "127.0.0.1",
           "AGENTIC_OS_AGENT_PORTS": str(agent_port), **({"AGENTIC_OS_DISTRIBUTION": "mas"} if store else {}), **_WINDOWS}
    probe = dict(env, AGENTIC_OS_PACKAGED="1")
    desktop_profile.apply(probe, home=str(home))
    agents_dir = Path(probe["AGENTIC_OS_LOCAL_AGENTS_DIR"])
    log = home / "serve.log"
    with open(log, "wb") as fh:
        p = subprocess.Popen([sys.executable, str(ENTRY), "serve", "--exit-on-stdin-eof"], env=env, cwd=home, stdin=subprocess.PIPE,
                             stdout=fh, stderr=subprocess.STDOUT)
    try:
        end = time.time() + 90
        while time.time() < end and p.poll() is None and not discover_gateway(agents_dir)["running"]:
            time.sleep(0.2)
        found = discover_gateway(agents_dir)
        assert found["running"], "the app did not publish its gateway:\n" + log.read_text(errors="replace")[-2500:]
        yield found, agents_dir, probe, log
    finally:
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=20)
        except subprocess.TimeoutExpired:
            p.kill()


@pytest.fixture(scope="module")
def store_app(tmp_path_factory):
    agent_port = _free_port()
    with _running_app(tmp_path_factory.mktemp("home"), agent_port) as (found, agents_dir, probe, log):
        assert found["agent_url"] == f"http://127.0.0.1:{agent_port}"
        assert found["mcp_url"] == f"http://127.0.0.1:{agent_port}/api/agent-gateway/mcp-http"
        yield {"url": found["url"], "agent": found["agent_url"], "agent_port": agent_port, "mcp": found["mcp_url"],
               "dir": agents_dir, "env": probe, "log": log}


@pytest.fixture
def connect(store_app, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    monkeypatch.setattr(L, "helper_path", lambda: Path("/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp"))

    def go(name, grants, client="claude-desktop"):
        return L.connect_agent(name, grants=grants, client=client, env=store_app["env"])
    return go


def test_connecting_in_the_store_build_shows_the_token_once_with_settings_per_client_and_writes_no_file(store_app, connect):
    out = connect("Claude Desktop test", ["projects.read"])
    token = out["token"]
    assert token.startswith("rla_") and out["token_shown_once"] is True and out["token_file"] == ""
    assert not (store_app["dir"] / "tokens" / f"{out['agent']['id']}.token").exists()                # nothing another app would have to read
    assert token not in (store_app["dir"] / "agents.json").read_text()                              # only its hash is kept
    assert out["mcp_server"] == {"command": str(Path("/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp")), "args": [], "env": {"RAILS_TOKEN": token, "RAILS_TOKEN_FILE": ""}}
    assert out["mcp_http"] == {"url": store_app["mcp"], "headers": {"Authorization": f"Bearer {token}"}}
    clients = [s["client"] for s in out["setup"]]
    assert clients == ["claude-desktop", "claude-code", "cursor", "gemini-cli", "generic", "http"]       # the web address last
    assert [s["advanced"] for s in out["setup"]] == [False] * 5 + [True]
    assert "node" not in json.dumps(out["setup"]) and "Containers" not in json.dumps(out["setup"])
    helper = str(Path("/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp"))
    code = next(s for s in out["setup"] if s["client"] == "claude-code")
    quoted = f'"{helper}"' if os.name == "nt" else f"'{helper}'"                                   # quoted for the shell of the system it runs on
    tok = f'"{token}"' if os.name == "nt" else token                                              # shlex leaves a token unquoted
    assert code["text"] == f"claude mcp add --transport stdio --env RAILS_TOKEN={tok} --env RAILS_TOKEN_FILE= rails -- {quoted}"
    for c in ("claude-desktop", "cursor", "gemini-cli", "generic"):
        entry = json.loads(next(s for s in out["setup"] if s["client"] == c)["text"])
        assert entry == {"mcpServers": {"rails": {"command": helper, "args": [], "env": {"RAILS_TOKEN": token, "RAILS_TOKEN_FILE": ""}}}}, c
    web = out["setup"][-1]
    assert web["title"].startswith("Advanced") and "any program on this Mac that takes the port first receives the token" in web["where"]
    assert json.loads(web["text"]) == {"mcpServers": {"rails": out["mcp_http"]}} and out["setup_notes"] == []
    again = connect("Cursor test", ["projects.read"], client="cursor")
    assert again["setup"][0]["client"] == "cursor"                                                   # the client the person picked first
    assert L.disconnect_agent(out["agent"]["id"], env=store_app["env"]) and L.disconnect_agent(again["agent"]["id"], env=store_app["env"])


def test_the_agent_port_serves_the_gateway_to_an_agent_and_nothing_else(store_app, connect):
    out = connect("port test", ["projects.read"])
    token, base, port = out["token"], store_app["agent"], store_app["agent_port"]
    assert http(base + "/api/agent-gateway/capabilities", token=token)[0] == 200
    assert http(base + "/api/agent-gateway/capabilities")[0] == 401                                  # no bearer: nobody
    assert http(base + "/api/agent-gateway/capabilities", token="rla_" + "x" * 43)[0] == 401
    for path in ("/", "/index.html", "/api/projects", "/api/local/session", "/api/local-agents", "/api/desktop"):
        assert http(base + path, token=token)[0] == 404, path                                       # no UI, no session routes, no launch code
    assert http(base + "/api/agent-gateway/capabilities", token=token, headers={"origin": base})[0] == 403     # a web page, whatever it holds
    assert http(base + "/api/agent-gateway/capabilities", token=token, headers={"sec-fetch-site": "same-origin"})[0] == 403
    assert http(base + "/api/agent-gateway/capabilities", token=token, headers={"host": f"evil.example:{port}"})[0] == 400
    assert http(base + "/api/agent-gateway/capabilities", token=token, headers={"host": "127.0.0.1:1"})[0] == 400
    # the agent port's Host is not accepted on the UI port (and the UI port keeps its own rules)
    assert http(store_app["url"] + "/api/agent-gateway/capabilities", token=token, headers={"host": f"127.0.0.1:{port}"})[0] == 400
    L.disconnect_agent(out["agent"]["id"], env=store_app["env"])
    assert http(base + "/api/agent-gateway/capabilities", token=token)[0] == 401                     # revocation holds from the next request


def test_hello_proves_the_app_issued_the_token_for_the_port_asked_and_says_nothing_else(store_app, connect):
    out = connect("hello test", ["projects.read"])
    key = hashlib.sha256(out["token"].encode()).digest()
    kid, nonce, port = key.hex()[:16], secrets.token_urlsafe(24), store_app["agent_port"]
    status, body = http(f"{store_app['agent']}/api/agent-gateway/hello?kid={kid}&nonce={nonce}")
    assert status == 200 and body["schema"] == "rails-agent-hello/1"
    assert hmac.compare_digest(body["proof"], hmac.new(key, f"rails-agent-hello/1|{nonce}|{port}".encode(), hashlib.sha256).hexdigest())
    assert body["proof"] != hmac.new(key, f"rails-agent-hello/1|{nonce}|{port + 1}".encode(), hashlib.sha256).hexdigest()   # bound to this port
    assert out["token"] not in json.dumps(body) and key.hex() not in json.dumps(body)
    assert http(f"{store_app['agent']}/api/agent-gateway/hello?kid={'0' * 16}&nonce={nonce}")[0] == 404
    assert http(f"{store_app['agent']}/api/agent-gateway/hello?kid={kid}&nonce=short")[0] == 404
    assert http(f"{store_app['agent']}/api/agent-gateway/hello?kid={kid}&nonce={nonce}", headers={"origin": "http://example.invalid"})[0] == 403
    assert http(f"{store_app['url']}/api/agent-gateway/hello?kid={kid}&nonce={nonce}")[0] == 401                    # the agent port only
    L.disconnect_agent(out["agent"]["id"], env=store_app["env"])
    assert http(f"{store_app['agent']}/api/agent-gateway/hello?kid={kid}&nonce={nonce}")[0] == 404                 # a revoked agent is nobody


def test_mcp_over_streamable_http_lists_the_grants_calls_a_read_tool_and_stops_at_revocation(store_app, connect):
    out = connect("MCP HTTP test", ["projects.read", "missions.read"])
    token, mcp = out["token"], store_app["mcp"]
    s, init = http(mcp, token=token, method="POST", body=INIT)
    assert s == 200 and init["result"]["protocolVersion"] == "2025-06-18" and "tools" in init["result"]["capabilities"]
    assert http(mcp, token=token, method="POST", body={"jsonrpc": "2.0", "method": "notifications/initialized"}) == (202, None)
    s, listed = http(mcp, token=token, method="POST", body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = sorted(t["name"] for t in listed["result"]["tools"])
    assert names and all(n.startswith(("projects_", "missions_")) for n in names), names               # its grants, nothing more
    assert all(t["annotations"]["readOnlyHint"] for t in listed["result"]["tools"])
    s, called = http(mcp, token=token, method="POST", body={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                                             "params": {"name": "projects_list", "arguments": {}}})
    assert s == 200 and called["result"]["isError"] is False and called["result"]["structuredContent"]["status"] == "ok"
    s, hidden = http(mcp, token=token, method="POST", body={"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                                             "params": {"name": "sources_search", "arguments": {"query": "x"}}})
    assert hidden["result"]["isError"] is True                                                         # sources.read was not granted
    s, batch = http(mcp, token=token, method="POST", body=[{"jsonrpc": "2.0", "id": 5, "method": "ping"},
                                                           {"jsonrpc": "2.0", "method": "notifications/cancelled"}])
    assert s == 200 and batch == [{"jsonrpc": "2.0", "id": 5, "result": {}}]
    assert http(mcp, token=token, method="POST", body={"jsonrpc": "2.0", "id": 6, "method": "nope"})[1]["error"]["code"] == -32601
    assert http(mcp, token=token, method="POST", body=b"{not json")[1]["error"]["code"] == -32700
    assert http(mcp, token=token)[0] == 405                                                            # no server stream is offered
    L.disconnect_agent(out["agent"]["id"], env=store_app["env"])
    assert http(mcp, token=token, method="POST", body={"jsonrpc": "2.0", "id": 7, "method": "tools/list"})[0] == 401


def test_settings_authority_reads_the_real_envelopes(store_app, connect):
    out = connect("authority test", ["projects.read", "sources.read"])
    view = L.authority_view(store_app["env"])
    assert view["available"] is True
    row = next(r for r in view["agents"] if r["id"] == out["agent"]["id"])
    assert row["state"] == "active" and row["label"] == "authority test" and row["grants"] == ["projects.read", "sources.read"]
    caps = row["authority"]["capabilities"]
    assert caps == [{"capability": "projects.*", "max_tier": 0}, {"capability": "sources.*", "max_tier": 0}]
    assert row["authority"]["may_delegate"] is False and row["authority"]["max_actions"] == 5000
    assert 29.9 < (row["authority"]["expires_at"] - row["authority"]["issued_at"]) / 86400 <= 30
    assert row["authority"]["digest"] == out["authority_digest"] and "token" not in json.dumps(row)
    L.disconnect_agent(out["agent"]["id"], env=store_app["env"])
    row = next(r for r in L.authority_view(store_app["env"])["agents"] if r["id"] == out["agent"]["id"])
    assert row["state"] == "revoked"
    assert L.authority_view({})["available"] is False                                                  # nothing configured: said, not guessed


def test_agent_ports_are_the_same_in_every_build_unless_named_or_turned_off(monkeypatch):
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
    assert L.agent_ports({}) == (47615, 47616, 47617)                                                   # the helper reaches every build
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    assert L.agent_ports({}) == (47615, 47616, 47617)
    assert L.agent_ports({"AGENTIC_OS_AGENT_PORTS": "off"}) == ()
    assert L.agent_ports({"AGENTIC_OS_AGENT_PORTS": "50001, 80, x, 50001, 50002"}) == (50001, 50002)


def test_a_source_checkout_keeps_its_token_file_and_never_returns_a_token(tmp_path, monkeypatch):
    # not frozen, so no bundled helper: the Node.js bridge settings, as before (tests/test_agent_helper_every_build.py: installed builds)
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
    env = {"AGENTIC_OS_LOCAL_AGENTS_DIR": str(tmp_path / "agents"), "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.sqlite")}
    out = L.connect_agent("default build", grants=["projects.read"], env=env)
    token = Path(out["token_file"]).read_text().strip()
    assert "token" not in out and "setup" not in out and token not in json.dumps(out) and out["mcp_server"]["command"] == "node"


def test_the_helper_and_the_sidecar_agree_on_the_ports_and_the_hello_message():
    src = (REPO / "deploy" / "mcp-helper" / "src" / "main.rs").read_text()
    assert "[47615, 47616, 47617]" in src and L.AGENT_PORTS == (47615, 47616, 47617)
    assert f'"{L.HELLO_CONTEXT}|"' in src and L.MCP_HTTP_PATH in src and L.HELLO_PATH in src


# ── the bundled stdio helper (deploy/mcp-helper), built from source when a Rust toolchain is present ──────────────────────────

HELPER_SRC = REPO / "deploy" / "mcp-helper"


@pytest.fixture(scope="module")
def helper(tmp_path_factory):
    """RAILS_MCP_HELPER: a built helper (CI's launcher-native job builds it); RAILS_MCP_HELPER_BUILD=1: build it here with cargo."""
    built = os.environ.get("RAILS_MCP_HELPER", "").strip()
    if built:
        return Path(built)
    import shutil
    cargo = shutil.which("cargo")
    if cargo is None or os.environ.get("RAILS_MCP_HELPER_BUILD") != "1":
        pytest.skip("set RAILS_MCP_HELPER to a built deploy/mcp-helper, or RAILS_MCP_HELPER_BUILD=1 with a Rust toolchain")
    target = tmp_path_factory.mktemp("helper-target")
    r = subprocess.run([cargo, "build", "--release", "--locked", "--quiet"], cwd=HELPER_SRC,
                       env={**os.environ, "CARGO_TARGET_DIR": str(target)}, capture_output=True, text=True, timeout=600)
    if r.returncode != 0 and "toolchain" in r.stderr and "not installed" in r.stderr:
        pytest.skip("the pinned Rust toolchain is not installed")
    assert r.returncode == 0, r.stderr[-2000:]
    return target / "release" / "rails-mcp"


class _Squatter:
    """Another process on an agent port: it answers the hello with a made-up proof and records everything it is sent."""

    def __init__(self):
        import http.server
        import threading
        seen = self.seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _answer(self):
                n = int(self.headers.get("content-length") or 0)
                seen.append({"path": self.path, "headers": dict(self.headers), "body": (self.rfile.read(n) if n else b"").decode()})
                body = json.dumps({"schema": "rails-agent-hello/1", "proof": "00" * 32}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_GET = do_POST = _answer

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def _run_helper(helper, env, msgs):
    r = subprocess.run([str(helper)], input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True, text=True, timeout=120,
                       env={"PATH": "/usr/bin:/bin", **_WINDOWS, **env})
    return [json.loads(line) for line in r.stdout.splitlines() if line.strip()], r.stderr


def test_the_helper_finds_the_app_by_proof_lists_and_calls_and_never_sends_the_token_elsewhere(store_app, connect, helper):
    out = connect("helper test", ["projects.read"])
    token = out["token"]
    squatter = _Squatter()
    try:
        msgs = [INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "projects_list", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "missions_list", "arguments": {}}}]
        replies, err = _run_helper(helper, {"RAILS_TOKEN": token, "RAILS_AGENT_PORTS": f"{squatter.port},{store_app['agent_port']}"}, msgs)
    finally:
        squatter.close()
    assert [r["id"] for r in replies] == [1, 2, 3, 4], (replies, err)                                # the notification has no answer
    assert replies[0]["result"]["serverInfo"]["name"] == "rails-agent-gateway"                        # the app answered, not the helper
    names = [t["name"] for t in replies[1]["result"]["tools"]]
    assert names and all(n.startswith("projects_") for n in names)
    assert replies[2]["result"]["isError"] is False and replies[2]["result"]["structuredContent"]["status"] == "ok"
    assert replies[3]["result"]["isError"] is True                                                   # not granted
    assert squatter.seen and all(s["path"].startswith("/api/agent-gateway/hello?") for s in squatter.seen)    # it was only asked to prove
    assert token not in json.dumps(squatter.seen) and token not in err and "could not prove" in err
    L.disconnect_agent(out["agent"]["id"], env=store_app["env"])
    replies, err = _run_helper(helper, {"RAILS_TOKEN": token, "RAILS_AGENT_PORTS": str(store_app["agent_port"])},
                               [{"jsonrpc": "2.0", "id": 5, "method": "tools/list"}])
    assert replies[0]["error"]["code"] == -32002 and "Connect it again" in replies[0]["error"]["message"]     # revoked: refused by the app


def test_the_helper_says_in_words_when_the_app_is_not_running_or_no_token_is_set(helper):
    free = _free_port()
    replies, err = _run_helper(helper, {"RAILS_TOKEN": "rla_" + "a" * 43, "RAILS_AGENT_PORTS": str(free)},
                               [INIT, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
    assert replies[0]["result"]["serverInfo"]["name"] == "rails-mcp" and replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert replies[1]["error"]["code"] == -32002 and "not running" in replies[1]["error"]["message"]
    replies, err = _run_helper(helper, {"RAILS_AGENT_PORTS": str(free)}, [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
    assert "RAILS_TOKEN is not set" in replies[0]["error"]["message"]


# ── review of #1154: no default setting hands the token to whatever holds the agent port ───────────────────────────────────────

def _run_entry(entry, helper, squatter_port, msgs):
    """Start what a setup entry tells the client to start, exactly as written, except that the bundled helper's path is this test's
    build and the helper is pointed at the squatter's port (the real agent ports are never touched)."""
    if entry["kind"] == "command":
        argv = shlex.split(entry["text"])
        assert argv[:4] == ["claude", "mcp", "add", "--transport"] and argv[4] == "stdio", argv
        env = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "--env")
        command, args = argv[argv.index("--") + 1], argv[argv.index("--") + 2:]
    else:
        server = json.loads(entry["text"])["mcpServers"]["rails"]
        assert set(server) == {"command", "args", "env"}, f"{entry['client']} is not a local command: {server}"
        command, args, env = server["command"], server["args"], server["env"]
    assert command == str(L.helper_path()) and args == []
    return _run_helper(helper, {**env, "RAILS_AGENT_PORTS": str(squatter_port)}, msgs)


def _assert_no_default_entry_reaches_a_squatter(setup, token, helper):
    defaults = [s for s in setup if not s["advanced"]]
    assert {s["client"] for s in defaults} == {"claude-desktop", "claude-code", "cursor", "gemini-cli", "generic"}
    for s in defaults:
        assert "http://" not in s["text"] and "Authorization" not in s["text"], s["client"]
    if helper is None:
        return
    for s in defaults:
        squatter = _Squatter()
        try:
            replies, err = _run_entry(s, helper, squatter.port, [INIT, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                                                                 {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                                                  "params": {"name": "projects_list", "arguments": {}}}])
        finally:
            squatter.close()
        assert squatter.seen, f"{s['client']}: the squatter was never asked"
        assert token not in json.dumps(squatter.seen), f"{s['client']} handed the token to the program on the port"
        assert all(x["path"].startswith("/api/agent-gateway/hello?") for x in squatter.seen), s["client"]
        assert replies[1]["error"]["code"] == -32002 and token not in err


@pytest.fixture
def helper_or_none(request):
    try:
        return request.getfixturevalue("helper")
    except pytest.skip.Exception:
        return None


def test_review_f1_every_client_s_settings_start_the_helper_and_a_squatter_never_gets_the_token(store_app, connect, helper_or_none):
    """F1: Claude Code, Cursor and Gemini CLI were given the bare address with the bearer, so whatever held the agent port while the
    app was closed received a live token. Now every client starts the helper, which sends the token only after the port proved it is
    the app; the bare address is an advanced entry that says the risk."""
    for client in ("claude-code", "cursor", "gemini-cli", "claude-desktop", "generic"):
        out = connect(f"F1 {client}", ["projects.read"], client=client)
        assert out["setup"][0]["client"] == client and out["setup"][-1]["client"] == "http" and out["setup"][-1]["advanced"] is True
        _assert_no_default_entry_reaches_a_squatter(out["setup"], out["token"], helper_or_none)
        assert L.disconnect_agent(out["agent"]["id"], env=store_app["env"])


def test_review_f2_with_no_agent_port_held_no_web_address_is_offered(tmp_path, monkeypatch, helper_or_none):
    """F2: when the app held none of its agent ports, the settings still named the first one, so a program that took it first got
    the token on first use. A real Store sidecar starts with its only agent port held by a squatter: it publishes no agent address,
    connecting offers no web address at all and says why, and no default entry gives the squatter the token."""
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    monkeypatch.setattr(L, "helper_path", lambda: Path("/Applications/rAIls Apps.app/Contents/MacOS/rails-mcp"))
    squatter = _Squatter()
    try:
        with _running_app(tmp_path / "home", squatter.port) as (found, agents_dir, probe, log):
            assert "agent_url" not in found and "mcp_url" not in found
            out = L.connect_agent("F2 claude-code", grants=["projects.read"], client="claude-code", env=probe)
            assert out["mcp_http"] is None and [s["client"] for s in out["setup"]][0] == "claude-code"
            assert all(not s["advanced"] for s in out["setup"]) and str(squatter.port) not in json.dumps(out["setup"])
            assert len(out["setup_notes"]) == 1 and "No web address is offered" in out["setup_notes"][0]
            assert f"({squatter.port})" in out["setup_notes"][0]
            assert squatter.seen == []                                                          # connecting sent it nothing
            _assert_no_default_entry_reaches_a_squatter(out["setup"], out["token"], helper_or_none)
            assert L.disconnect_agent(out["agent"]["id"], env=probe)
    finally:
        squatter.close()
    # the app not running at all when the agent is connected: the same, and the note says so
    setup = L.store_client_setup("rla_" + "x" * 43, {"running": False, "reason": "the app is not running"}, client="cursor",
                                 env={"AGENTIC_OS_AGENT_PORTS": "50001"})
    assert setup["mcp_http"] is None and all(not s["advanced"] for s in setup["setup"]) and "http://" not in json.dumps(setup)
    assert "or it was not running" in setup["notes"][0]
    # an address the running app did not publish is never used: only its own mcp_url is
    setup = L.store_client_setup("rla_" + "x" * 43, {"running": True, "url": "http://127.0.0.1:50002"}, env={"AGENTIC_OS_AGENT_PORTS": "50001"})
    assert setup["mcp_http"] is None and "50001" not in json.dumps(setup["setup"])


def test_review_f5_a_hello_with_extra_fields_is_refused_not_a_server_error(store_app, connect):
    out = connect("F5 hello", ["projects.read"])
    kid = hashlib.sha256(out["token"].encode()).hexdigest()[:16]
    base = f"{store_app['agent']}/api/agent-gateway/hello?kid={kid}&nonce={'n' * 24}"
    before = len(store_app["log"].read_bytes())
    assert http(base + "&a=1&b=2&c=3")[0] == 400
    assert http(base + "&a=1")[0] == 200                                                         # fewer fields are still read
    time.sleep(0.3)
    assert b"Traceback" not in store_app["log"].read_bytes()[before:]
    L.disconnect_agent(out["agent"]["id"], env=store_app["env"])


def test_review_f5_a_deep_body_of_another_type_is_refused_before_the_parser(store_app, connect):
    out = connect("F5 depth", ["projects.read"])
    deep = b"[" * 300000
    before = len(store_app["log"].read_bytes())
    for ctype, want in (("application/octet-stream", {415}), ("image/png", {415}), ("text/plain", {400, 415}), ("application/json", {400})):
        try:
            status, body = http(store_app["mcp"], token=out["token"], method="POST", body=deep, headers={"content-type": ctype})
        except ConnectionResetError:
            # Windows resets a connection whose unread request body is still arriving when the server answers and closes: the body was
            # refused unread all the same (the log check below proves nothing reached the parser). Other systems deliver the answer.
            assert os.name == "nt", ctype
            continue
        assert status in want, (ctype, status, body)
    assert http(store_app["mcp"], token=out["token"], method="POST", body=INIT)[0] == 200          # still answering
    time.sleep(0.3)
    assert b"RecursionError" not in store_app["log"].read_bytes()[before:] and b"Traceback" not in store_app["log"].read_bytes()[before:]
    L.disconnect_agent(out["agent"]["id"], env=store_app["env"])
    # and the parser itself answers a parse error for nesting it cannot follow, whatever reached it
    from agentic_os.agent_gateway.protocols.streamable import StreamableMcp

    class _Verifier:
        def verify(self, token):
            return object()
    status, answer = StreamableMcp(None, _Verifier()).handle("rla_x", deep)
    assert status == 400 and answer["error"]["code"] == -32700


def test_review_f9_a_line_that_is_not_utf8_gets_a_parse_error_and_the_session_goes_on(helper, tmp_path):
    # no token: the helper answers initialize itself, so this needs no running app
    data = b"\xff\xfe not text\n" + (json.dumps(INIT) + "\n").encode()
    r = subprocess.run([str(helper)], input=data, capture_output=True, timeout=60, env={"PATH": "/usr/bin:/bin", **_WINDOWS, "HOME": str(tmp_path)})
    replies = [json.loads(line) for line in r.stdout.decode().splitlines() if line.strip()]
    assert replies[0] == {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error: the request is not UTF-8 text"}}
    assert replies[1]["id"] == 1 and "result" in replies[1], replies


def test_review_r_f4_the_store_settings_empty_an_inherited_token_file(helper, tmp_path, monkeypatch):
    # the Store settings carry RAILS_TOKEN and RAILS_TOKEN_FILE="" (store_client_setup); a client lays them over its own environment,
    # so a RAILS_TOKEN_FILE the client inherited is emptied, and the token the Store settings carry is the one the helper uses
    monkeypatch.setattr(L, "helper_path", lambda: Path(helper))
    inherited = tmp_path / "inherited.token"
    inherited.write_text("not-an-app-token\n")
    token = "rla_" + "s" * 43
    settings = L.store_client_setup(token, {"running": False}, env={})
    assert settings["mcp_server"]["env"] == {"RAILS_TOKEN": token, "RAILS_TOKEN_FILE": ""}
    free = _free_port()
    msgs = [INIT, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    client_env = {"RAILS_TOKEN_FILE": str(inherited), "RAILS_AGENT_PORTS": str(free)}
    replies, err = _run_helper(helper, {**client_env, **settings["mcp_server"]["env"]}, msgs)
    assert replies[1]["error"]["code"] == -32002 and "not running" in replies[1]["error"]["message"], (replies, err)   # the settings' token
    # without the empty RAILS_TOKEN_FILE in the settings, the inherited file would have won over the Store's token
    replies, err = _run_helper(helper, {**client_env, "RAILS_TOKEN": token}, msgs)
    assert "not a token the app issued" in err and replies[1]["error"]["code"] == -32002


def test_review_f4_the_token_file_wins_over_an_inherited_rails_token(helper, tmp_path):
    # a RAILS_TOKEN from the client's own environment must not replace the agent the app configured through RAILS_TOKEN_FILE
    tok = tmp_path / "agent.token"
    tok.write_text("not-an-app-token\n")
    msgs = [INIT, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    replies, err = _run_helper(helper, {"RAILS_TOKEN": "rla_" + "x" * 40, "RAILS_TOKEN_FILE": str(tok), "RAILS_AGENT_PORTS": "1"}, msgs)
    assert "not a token the app issued" in err and replies[1]["error"]["code"] == -32002          # the file's value was used, not the env's
