"""Host-only comparison of the installed gateway's read transports on a synthetic profile.

The caller supplies a dedicated projects.read credential in memory. No configured URL,
redirect, proxy, agent-supplied arguments, project content or automatic fallback.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from http.client import HTTPConnection

from agentic_os.agent_gateway.protocols.streamable import PROTOCOLS, tool_name
from agentic_os.local_agents import HELLO_CONTEXT, HELLO_PATH, MCP_HTTP_PATH, hello_proof


def project_count(port: int, token: str, *, transport: str) -> int:
    """Read the visible project count once. A refusal or indeterminate reply raises."""
    if transport not in ("mcp", "rest") or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid comparison settings")
    key = hashlib.sha256(token.encode()).digest()
    nonce = secrets.token_urlsafe(24)
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    conn.auto_open = False  # never reconnect to a replacement listener with a bearer

    def exchange(path, data=None, *, authenticated=True):
        headers = {"Accept": "application/json, text/event-stream"}
        if authenticated:
            headers["Authorization"] = "Bearer " + token
        if data is not None:
            headers["Content-Type"] = "application/json"
        conn.request("GET" if data is None else "POST", path,
                     None if data is None else json.dumps(data).encode(), headers)
        response = conn.getresponse()
        raw = response.read(1_048_577)
        if response.status == 202 and not raw:
            return None
        if response.status != 200 or len(raw) > 1_048_576:
            raise PermissionError("gateway response refused")
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("invalid gateway response")
        return obj

    def rpc(mid, method, params):
        reply = exchange(MCP_HTTP_PATH, {"jsonrpc": "2.0", "method": method, "params": params, "id": mid})
        if (not reply or reply.get("jsonrpc") != "2.0" or type(reply.get("id")) is not int
                or reply["id"] != mid or "error" in reply):
            raise ValueError("invalid MCP reply")
        return reply["result"]

    try:
        conn.connect()
        hello = exchange(f"{HELLO_PATH}?kid={key.hex()[:16]}&nonce={nonce}", authenticated=False)
        if (not hello or hello.get("schema") != HELLO_CONTEXT
                or not hmac.compare_digest(hello.get("proof", ""), hello_proof(key, nonce, port))):
            raise PermissionError("gateway identity unconfirmed")
        if transport == "rest":
            base = "/api/agent-gateway/capabilities"
            catalog = exchange(base)["capabilities"]
            if (not any(c["name"] == "projects.list" for c in catalog)
                    or any(c["side_effecting"] is not False or c["name"] not in
                           ("projects.list", "projects.get_status") for c in catalog)):
                raise PermissionError("unexpected REST grant")
            view = exchange(base + "/projects.list/invoke", {})
        else:
            init = rpc(1, "initialize", {"protocolVersion": PROTOCOLS[0], "capabilities": {},
                                        "clientInfo": {"name": "qualification", "version": "1"}})
            if init["protocolVersion"] not in PROTOCOLS or "tools" not in init["capabilities"]:
                raise ValueError("incompatible MCP server")
            if exchange(MCP_HTTP_PATH, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is not None:
                raise ValueError("unexpected notification reply")
            tools = rpc(2, "tools/list", {})["tools"]
            name = tool_name("projects.list")
            if (not any(t["name"] == name for t in tools)
                    or any(t["annotations"]["readOnlyHint"] is not True or t["name"] not in
                           (name, tool_name("projects.get_status")) for t in tools)):
                raise PermissionError("unexpected MCP grant")
            result = rpc(3, "tools/call", {"name": name, "arguments": {}})
            if result["isError"] is not False:
                raise PermissionError("MCP read denied")
            view = result["structuredContent"]
        if view["status"] != "ok" or not view.get("request_id") or not isinstance(view["output"], list):
            raise ValueError("project read unconfirmed")
        return len(view["output"])
    finally:
        conn.close()
