"""Agent side of the native approval test for the desktop app (r0prime-v0.1.8).

The AGENT proposes installing an application through the app's own MCP bridge; it cannot approve it. A PERSON decides in the app's Approvals screen.
This module is the agent: it speaks MCP to the bridge with the credential the person created in the app, and writes an evidence log (JSON lines, no token).

  python3 native_approval_agent.py --server SERVER.json --log evidence.jsonl  tools
      SERVER.json is the app's own connect answer for the agent (its "mcp_server": command, args, env): since 0.8.6 every desktop build
      starts its bundled helper rails-mcp with the token in RAILS_TOKEN. The file holds the token: keep it in a private folder.
  python3 native_approval_agent.py --agents-dir DIR --token-file FILE --log evidence.jsonl  tools      (the Node bridge of builds before 0.8.6)
  python3 native_approval_agent.py ...  propose A|B      (A: the application the person will APPROVE; B: the one the person will REJECT)
  python3 native_approval_agent.py ...  status REQUEST_ID
  python3 native_approval_agent.py ...  self-approve REQUEST_ID DIGEST   (must be refused: an agent token reaches only the agent gateway)
"""
import argparse, json, os, subprocess, sys, time, urllib.error, urllib.request

APPS = {
    "A": {"schema": "aos.app-definition/v1", "id": "native-test-approved", "name": "Native test: approved app", "version": 1,
          "summary": "A one-collection notes application used only to test that a person's approval installs it.",
          "capabilities": [],
          "state": {"collections": [{"name": "notes", "max_records": 20, "fields": [{"name": "text", "type": "text", "required": True}]}]},
          "views": [{"id": "main", "title": "Notes", "blocks": [{"type": "records", "collection": "notes", "columns": ["text"]}]}]},
    "B": {"schema": "aos.app-definition/v1", "id": "native-test-rejected", "name": "Native test: rejected app", "version": 1,
          "summary": "A one-collection notes application used only to test that a person's rejection installs nothing.",
          "capabilities": [],
          "state": {"collections": [{"name": "notes", "max_records": 20, "fields": [{"name": "text", "type": "text", "required": True}]}]},
          "views": [{"id": "main", "title": "Notes", "blocks": [{"type": "records", "collection": "notes", "columns": ["text"]}]}]},
    "C": {"schema": "aos.app-definition/v1", "id": "native-test-rejected-2", "name": "Native test: second rejected app", "version": 1,
          "summary": "A one-collection notes application used only to test that a person's rejection installs nothing.",
          "capabilities": [],
          "state": {"collections": [{"name": "notes", "max_records": 20, "fields": [{"name": "text", "type": "text", "required": True}]}]},
          "views": [{"id": "main", "title": "Notes", "blocks": [{"type": "records", "collection": "notes", "columns": ["text"]}]}]},
    "D": {"schema": "aos.app-definition/v1", "id": "native-test-reject-me", "name": "REJECT THIS ONE (native test)", "version": 1,
          "summary": "REJECT THIS CARD. This application exists only to test that a person's rejection installs nothing.",
          "capabilities": [],
          "state": {"collections": [{"name": "notes", "max_records": 20, "fields": [{"name": "text", "type": "text", "required": True}]}]},
          "views": [{"id": "main", "title": "Notes", "blocks": [{"type": "records", "collection": "notes", "columns": ["text"]}]}]},
}


def decision_outcomes(status_a, status_b):
    """What the agent's own status calls must show after the person approved A and rejected B: problems found ([] when it shows exactly that).
    Read from the fields, never from the text: the request's summary names "approved app" and "rejected app", so a text search finds those words whatever the state."""
    problems = []
    for label, st, state, executed in (("A", status_a, "executed_verified", True), ("B", status_b, "rejected", False)):
        out = (st or {}).get("output") if isinstance(st, dict) else None
        if not isinstance(out, dict):
            problems.append(f"{label}: the agent's status call returned no output ({str(st)[:80]})")
            continue
        if out.get("state") != state:
            problems.append(f"{label}: state is {out.get('state')!r}, not {state!r}")
        if out.get("executed") is not executed:
            problems.append(f"{label}: executed is {out.get('executed')!r}, not {executed!r}")
        if not out.get("decided_by"):
            problems.append(f"{label}: no decider is recorded")
        if label == "A" and out.get("verified") is not True:
            problems.append("A: its install is not read back as verified")
        if label == "B" and (out.get("record") or out.get("verified")):
            problems.append("B: a rejected request carries an installed record")
    return problems


def bridge_path(agents_dir):
    return os.path.join(agents_dir, "bridge", "index.js")


def bridge_server(agents_dir, token_file):
    """The Node bridge of builds before 0.8.6, as a server entry like the app's connect answer."""
    return {"command": "node", "args": [bridge_path(agents_dir)], "env": {"RAILS_AGENTS_DIR": agents_dir, "RAILS_TOKEN_FILE": token_file}}


def server_command(server, home=None):
    """The command and environment the app's connect answer names, exactly (a client adds only PATH and HOME)."""
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin", "HOME": home or os.environ.get("HOME", "")}
    env.update({str(k): str(v) for k, v in (server.get("env") or {}).items()})
    return [str(server["command"]), *[str(a) for a in server.get("args") or []]], env


def server_token(server):
    """The agent's token as the connect answer hands it: RAILS_TOKEN, or the file RAILS_TOKEN_FILE names (an empty value is unset)."""
    env = server.get("env") or {}
    if env.get("RAILS_TOKEN"):
        return str(env["RAILS_TOKEN"])
    if env.get("RAILS_TOKEN_FILE"):
        return open(env["RAILS_TOKEN_FILE"]).read().strip()
    raise SystemExit("the connect answer gives the agent no token")


def mcp(server, calls, home=None):
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "native-approval-agent", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"}] + calls
    cmd, env = server_command(server, home)
    p = subprocess.run(cmd, input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, text=True, timeout=60, env=env)
    out = {}
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line); out[d.get("id")] = d
        except ValueError:
            pass
    return out


def call_tool(server, name, arguments, home=None):
    r = mcp(server, [{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}}], home)
    res = r.get(2, {})
    content = (res.get("result") or {}).get("content") or []
    text = "".join(c.get("text", "") for c in content if isinstance(c, dict))
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text or res}


def list_tools(server, home=None):
    r = mcp(server, [{"jsonrpc": "2.0", "id": 2, "method": "tools/list"}], home)
    return [t["name"] for t in (r.get(2, {}).get("result") or {}).get("tools", [])]


def log(path, **kw):
    kw["t"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with open(path, "a") as f:
        f.write(json.dumps(kw, sort_keys=True) + "\n")
    print(json.dumps(kw, sort_keys=True)[:400])


def self_approve(base, server, request_id, digest):
    """An agent token tries to decide the approval itself. It must be refused."""
    token = server_token(server)
    req = urllib.request.Request(f"{base}/api/approvals/writes/{request_id}/decision", method="POST",
                                 data=json.dumps({"decision": "approve", "digest": digest}).encode(),
                                 headers={"content-type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", help="a JSON file holding the app's connect answer for the agent (command, args, env)")
    ap.add_argument("--agents-dir"); ap.add_argument("--token-file"); ap.add_argument("--log", required=True)
    ap.add_argument("--base", default="http://127.0.0.1:8787")
    ap.add_argument("cmd", choices=["tools", "propose", "status", "self-approve"]); ap.add_argument("args", nargs="*")
    a = ap.parse_args()
    if a.server:
        with open(a.server) as f:
            server = json.load(f)
    elif a.agents_dir and a.token_file:
        server = bridge_server(a.agents_dir, a.token_file)
    else:
        ap.error("give --server, or --agents-dir and --token-file")
    if a.cmd == "tools":
        log(a.log, step="tools", tools=list_tools(server))
    elif a.cmd == "propose":
        key = a.args[0]
        r = call_tool(server, "apps_request_install", {"definition": APPS[key], "idempotency_key": f"native-approval-{key}-{int(time.time())}"})
        log(a.log, step="propose", app=key, result=r)
    elif a.cmd == "status":
        log(a.log, step="status", request=a.args[0], result=call_tool(server, "apps_request_status", {"request_id": a.args[0]}))
    elif a.cmd == "self-approve":
        log(a.log, step="self-approve", request=a.args[0], http_status=self_approve(a.base, server, a.args[0], a.args[1]), expected="401 or 403")
