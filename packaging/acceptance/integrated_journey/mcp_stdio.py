"""A minimal MCP client over stdio (newline-delimited JSON-RPC 2.0), standard library only, as an external agent uses the app's built-in
MCP server: it starts the command the app's connect answer names (the bundled ``rails-mcp`` helper in the Store build, the installed
bridge elsewhere), initializes, lists the tools and calls one read tool. The token is passed in the environment and never printed.
"""
from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

PROTOCOL = "2025-06-18"


class McpError(RuntimeError):
    pass


class StdioClient:
    def __init__(self, command: str, args: List[str], env: Dict[str, str], stderr_log: Path):
        self.errf = stderr_log.open("ab")
        self.p = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errf, env=env)
        self.q: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self.next_id = 0
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for line in iter(self.p.stdout.readline, b""):
            self.q.put(line)
        self.q.put(None)

    def _send(self, doc: Dict[str, Any]) -> None:
        self.p.stdin.write(json.dumps(doc).encode() + b"\n")
        self.p.stdin.flush()

    def request(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 60) -> Dict[str, Any]:
        self.next_id += 1
        rid = self.next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                line = self.q.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            if line is None:
                raise McpError(f"the MCP server exited (code {self.p.poll()}) before answering {method}")
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if doc.get("id") == rid:
                if "error" in doc:
                    raise McpError(f"{method}: {str(doc['error'])[:300]}")
                return doc.get("result") or {}
        raise McpError(f"no answer to {method} within {timeout} s")

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def close(self) -> Optional[int]:
        try:
            self.p.stdin.close()
            return self.p.wait(15)
        except (OSError, subprocess.TimeoutExpired):
            self.p.kill()
            return self.p.wait(5)
        finally:
            self.errf.close()


def exercise(command: str, args: List[str], env: Dict[str, str], stderr_log: Path, read_tool: str = "projects_list") -> Dict[str, Any]:
    """initialize -> tools/list -> tools/call(read_tool). Returns what happened; raises McpError on the first failure."""
    c = StdioClient(command, args, env, stderr_log)
    out: Dict[str, Any] = {"command": Path(command).name}
    try:
        init = c.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "integrated-journey", "version": "1"}})
        out["server"] = {k: (init.get("serverInfo") or {}).get(k) for k in ("name", "version")}
        out["protocol"] = init.get("protocolVersion")
        c.notify("notifications/initialized")
        tools = [t.get("name") for t in (c.request("tools/list").get("tools") or [])]
        out["tools"] = sorted(t for t in tools if t)
        if read_tool not in out["tools"]:
            raise McpError(f"the read tool {read_tool!r} is not offered ({len(tools)} tools)")
        res = c.request("tools/call", {"name": read_tool, "arguments": {}}, timeout=90)
        text = " ".join(str(x.get("text", "")) for x in res.get("content") or [] if isinstance(x, dict))
        out["call"] = {"tool": read_tool, "isError": bool(res.get("isError")), "content_chars": len(text)}
        if res.get("isError"):
            raise McpError(f"{read_tool} answered an error: {text[:200]}")
        return out
    finally:
        out["exit"] = c.close()
