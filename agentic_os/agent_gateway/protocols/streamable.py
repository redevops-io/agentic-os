"""MCP over Streamable HTTP for the Governed Agent Gateway, standard library only.

A standard MCP client (Claude Code, Cursor, VS Code, Gemini CLI, the MCP SDKs, the app's own stdio helper ``rails-mcp``) POSTs
JSON-RPC 2.0 messages to one URL with the agent's bearer token. This module answers them with the gateway the REST routes use:

    initialize   -> the protocol version both sides speak, ``tools`` capability, server name and instructions
    ping         -> {}
    tools/list   -> the capabilities THIS principal may see (``AgentGateway.capabilities_for``), as MCP tools
    tools/call   -> one governed invocation (``AgentGateway.invoke``); the gateway's verdict is the result
    resources/list, prompts/list -> empty

It adds no authority: the token is verified on every message (a revocation holds from the next one), a capability the principal
cannot see is neither listed nor callable, and a denial or a pending approval is returned as the tool's result, not retried around.
The transport is the simple form of Streamable HTTP: every POST is answered with one ``application/json`` body (no SSE stream), a
POST that carries only notifications or responses is answered 202 with no body, and no session id is issued (the server keeps no
per-client state; the spec makes sessions optional). The fastmcp server (``build_fastmcp_server``) remains for hosted deployments
that install the ``mcp`` extra; the installed app ships this one, which needs nothing beyond the standard library.

MCP tool names are limited to ``[A-Za-z0-9_-]`` by several clients, and capability names have dots: a tool is named after its
capability with every other character replaced by ``_`` (``projects.list`` -> ``projects_list``), the same mapping the Node bridge
uses. Two capabilities that would map to one name: the second is not offered.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from ..auth import GatewayAuthError, TokenVerifier
from ..contracts import GatewayRequest
from ..gateway import AgentGateway

#: newest first; a client asking for another version is answered with the newest (the client then decides)
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "rails-agent-gateway", "version": "1.0.0"}
INSTRUCTIONS = ("Tools are the capabilities the rAIls app on this computer grants this agent. Every call is checked by the app "
                "(permission, budget, approval, egress policy) and recorded in its audit log. A denial or a pending approval is final "
                "here: report it to the person, do not look for another route.")
MAX_BATCH = 50

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL = -32700, -32600, -32601, -32602, -32603


def tool_name(capability: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(capability))[:64]


def _error(mid: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _ok(mid: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


class StreamableMcp:
    """Answers the JSON-RPC body of one Streamable-HTTP POST for the principal its bearer token names."""

    def __init__(self, gateway: AgentGateway, verifier: TokenVerifier) -> None:
        self.gateway = gateway
        self.verifier = verifier

    def principal(self, token: str):
        gp = self.verifier.verify(token or "") if token else None
        if gp is None:
            raise GatewayAuthError("invalid or missing token")            # transport -> 401
        return gp

    def _tools(self, gp) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
        tools: List[Dict[str, Any]] = []
        names: Dict[str, str] = {}
        for c in self.gateway.capabilities_for(gp):
            cap = str(c.get("name", ""))
            name = tool_name(cap)
            if not cap or name in names:
                continue
            names[name] = cap
            schema = c.get("input_schema") if isinstance(c.get("input_schema"), dict) and c["input_schema"].get("type") == "object" else None
            notes = "; ".join(x for x in (f"kind: {c['kind']}" if c.get("kind") else "",
                                          "changes data" if c.get("side_effecting") else "read only",
                                          f"approval in the app: {c['approval']}" if c.get("approval") not in (None, "", "none") else "") if x)
            tools.append({"name": name,
                          "description": " ".join(x for x in (str(c.get("description") or cap), f"({notes})" if notes else "",
                                                              f"[rAIls capability {cap}]") if x),
                          "inputSchema": schema or {"type": "object", "properties": {}},
                          "annotations": {"readOnlyHint": not bool(c.get("side_effecting"))}})
        return tools, names

    def _call(self, gp, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name")
        _tools, names = self._tools(gp)
        cap = names.get(name) if isinstance(name, str) else None
        if cap is None:
            shown = json.dumps(str(name if name is not None else "")[:80])
            return {"isError": True, "content": [{"type": "text", "text": f"unknown tool {shown}: this agent is not offered that capability"}]}
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return {"isError": True, "content": [{"type": "text", "text": "invalid arguments: send the tool's inputs as an object"}]}
        result = self.gateway.invoke(GatewayRequest(gp, cap, dict(args), protocol="mcp", idempotency_key=args.get("idempotency_key")))
        view = json.loads(json.dumps(result.client_view(), default=str))             # what is sent must be plain JSON
        failed = view.get("status") != "ok"
        out: Dict[str, Any] = {"isError": failed, "content": [{"type": "text", "text": json.dumps(view)}]}
        if not failed:
            out["structuredContent"] = view
        return out

    def _one(self, gp, msg: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            mid = msg.get("id") if isinstance(msg, dict) and isinstance(msg.get("id"), (str, int)) else None
            return _error(mid, INVALID_REQUEST, "invalid request: not a JSON-RPC 2.0 message")
        method, mid = msg.get("method"), msg.get("id")
        if not isinstance(method, str):
            return None if ("result" in msg or "error" in msg) else _error(mid if isinstance(mid, (str, int)) else None, INVALID_REQUEST, "invalid request")
        if "id" not in msg or mid is None:
            return None                                                       # a notification: nothing to answer
        if not isinstance(mid, (str, int)) or isinstance(mid, bool):
            return _error(None, INVALID_REQUEST, "invalid request: the id must be a string or a number")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        try:
            if method == "initialize":
                asked = params.get("protocolVersion")
                return _ok(mid, {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                                 "capabilities": {"tools": {"listChanged": False}}, "serverInfo": dict(SERVER_INFO),
                                 "instructions": INSTRUCTIONS})
            if method == "ping":
                return _ok(mid, {})
            if method == "tools/list":
                return _ok(mid, {"tools": self._tools(gp)[0]})
            if method == "tools/call":
                if not isinstance(params.get("name"), str):
                    return _error(mid, INVALID_PARAMS, "tools/call needs params.name")
                return _ok(mid, self._call(gp, params))
            if method == "resources/list":
                return _ok(mid, {"resources": []})
            if method == "resources/templates/list":
                return _ok(mid, {"resourceTemplates": []})
            if method == "prompts/list":
                return _ok(mid, {"prompts": []})
        except GatewayAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - the type only: the text may carry internals
            return _error(mid, INTERNAL, f"the app could not answer ({type(exc).__name__})")
        return _error(mid, METHOD_NOT_FOUND, f"method not found: {method[:80]}")

    def handle(self, token: str, body: bytes) -> Tuple[int, Optional[Any]]:
        """(HTTP status, JSON body or None) for one POST. Raises ``GatewayAuthError`` for a token that is not an active agent's."""
        gp = self.principal(token)
        try:
            payload = json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, ValueError, RecursionError):   # nesting too deep for the parser: a parse error, not a crash
            return 400, _error(None, PARSE_ERROR, "parse error")
        if isinstance(payload, list):
            if not payload or len(payload) > MAX_BATCH:
                return 400, _error(None, INVALID_REQUEST, f"a batch holds 1 to {MAX_BATCH} messages")
            answers = [a for a in (self._one(gp, m) for m in payload) if a is not None]
            return (200, answers) if answers else (202, None)
        answer = self._one(gp, payload)
        return (200, answer) if answer is not None else (202, None)
