#!/usr/bin/env python3
"""A minimal MCP stdio client for the app's rails-mcp helper, started the way an MCP client starts it from the settings the Agents page shows.

    mcp_call.py HELPER TOKEN_FILE list
    mcp_call.py HELPER TOKEN_FILE call TOOL 'JSON-ARGS'
    mcp_call.py HELPER TOKEN_FILE call TOOL @ARGS.json

The token is never read or printed here: the helper reads RAILS_TOKEN_FILE itself. Standard library only.

To drive the helper of an app installed in a VM or on another machine (a clean macOS has no python3 until the developer tools are installed),
set UI_AUDIT_REMOTE to the command that opens a shell there, as for macos/drive.sh, e.g. UI_AUDIT_REMOTE="ssh audit-vm". HELPER and TOKEN_FILE
are then paths on that machine: the helper runs there and reads the token file there, so the token never leaves it.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # page text and tool descriptions are Unicode; a Windows console or pipe is cp1252 by default (and -I ignores PYTHONIOENCODING)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if len(argv) < 3 or argv[2] not in ("list", "call") or (argv[2] == "call" and len(argv) != 5):
        print(__doc__, file=sys.stderr)
        return 2
    helper, token_file, op = argv[0], argv[1], argv[2]
    remote = os.environ.get("UI_AUDIT_REMOTE", "").strip()
    if remote:
        cmd = shlex.split(remote) + [f"RAILS_TOKEN_FILE={shlex.quote(token_file)} {shlex.quote(helper)}"]
        env = dict(os.environ)
    else:
        cmd = [helper]
        env = dict(os.environ, RAILS_TOKEN_FILE=token_file)
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True, encoding="utf-8")
    counter = [0]

    def rpc(method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            counter[0] += 1
            msg["id"] = counter[0]
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        if notify:
            return None
        while True:
            line = p.stdout.readline()
            if not line:
                return {"eof": True, "stderr": p.stderr.read()[-2000:]}
            r = json.loads(line)
            if r.get("id") == counter[0]:
                return r

    init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "ui-audit-client", "version": "1"}})
    print(json.dumps((init.get("result") or {}).get("serverInfo") or init))
    rpc("notifications/initialized", notify=True)
    if op == "list":
        r = rpc("tools/list", {})
        for t in (r.get("result") or {}).get("tools", []):
            print(t["name"], "|", (t.get("description") or "")[:150].replace("\n", " "), "| args:", list((t.get("inputSchema") or {}).get("properties", {}).keys()))
        if "error" in r:
            print("ERROR", r["error"])
    else:
        raw = argv[4]
        args = json.loads(open(raw[1:], encoding="utf-8").read() if raw.startswith("@") else raw)
        print(json.dumps(rpc("tools/call", {"name": argv[3], "arguments": args}), indent=1)[:8000])
    p.stdin.close()
    p.wait(timeout=10)
    return 0


if __name__ == "__main__":
    sys.exit(main())
