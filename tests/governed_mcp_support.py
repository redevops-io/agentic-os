"""Shared fixtures for the governed-MCP tests: the fake server over a real stdio process and in process, the declaration for it, and a gateway."""
from __future__ import annotations

import json
import os
import sys
import time

from agentic_os.agent_gateway import (
    AgentGateway, EventStoreAuditSink, GatewayPrincipal, GatewayRequest)
from agentic_os.governed_mcp import (
    ContextRuntimeTransport, Discovery, GovernedMcpBridge, McpCallError, McpJournal, PinStore, RegistryPolicyResolver, parse_config)
from agentic_os.integrations.business.data_use import DIMENSIONS, PolicyRegistry
from agentic_os.integrations.business.data_use_gate import DataUseGate
from agentic_os.mission.store import MemoryEventStore
from agentic_os.overlays import Principal
from tests import governed_mcp_fake_server as fake

SERVER_SCRIPT = os.path.abspath(fake.__file__)
USES_READ = ["operational", "inference", "external_model_disclosure"]
CAP_PAYOUT = "mcp.fakepay.create_payout"
CAP_SEARCH = "mcp.fakepay.search_payouts"
CAP_REPORT = "mcp.fakepay.get_report"


def stdio_available() -> bool:
    try:
        from context_runtime.tools.mcp import MCPClient
    except Exception:  # noqa: BLE001
        return False
    return hasattr(MCPClient, "discover")


def registry_doc(provider: str, *, dims: dict = None, review: str = "CLARIFIED_IN_WRITING", registration="NO", metering="NONE",
                 capabilities: dict = None) -> dict:
    """A test provider data-use document in the shared registry's schema. Every dimension is ALLOWED unless ``dims`` says otherwise
    (``{"model_training_fine_tuning": {"value": "PROHIBITED"}}``); a dimension may be dropped with ``None`` (then it is UNKNOWN)."""
    use = {}
    for d in DIMENSIONS:
        spec = {"value": "ALLOWED", "clause": f"test clause for {d}", "confidence": "CONFIRMED"}
        over = (dims or {}).get(d, {})
        if over is None:
            continue
        spec.update(over)
        if spec["value"] in ("PROHIBITED", "UNKNOWN"):
            spec.setdefault("clause", "test")
        use[d] = spec
    node = {"legal_review": review, "last_reviewed": "2026-12-12", "official_url": "https://example.test/terms", "source_clause": "test",
            "data_use": use, "agent_registration": {"required": registration, "status": "NOT_APPLICABLE" if registration == "NO" else "UNREGISTERED"},
            "metered_api": {"mode": metering}}
    if capabilities:
        node["capabilities"] = capabilities
    return {"contract_version": "provider-data-use/v1", "audited_at": "2026-12-12", "providers": {provider: node}}


def make_registry(provider: str = "fakepay", caps=("payments.payout.read", "payments.payout.create"), **kw) -> PolicyRegistry:
    return PolicyRegistry.from_dict(registry_doc(provider, **kw), known_capabilities={provider: set(caps)})


def registry_for_config(cfg, **kw) -> PolicyRegistry:
    """A registry that knows every provider and capability a parsed MCP config names, and allows every use (the file then narrows)."""
    doc = {"contract_version": "provider-data-use/v1", "audited_at": "2026-12-12", "providers": {}}
    caps = {}
    for srv in cfg.servers.values():
        for t in srv.tools.values():
            caps.setdefault(t.provider, set()).add(t.provider_capability)
    for provider in caps:
        doc["providers"].update(registry_doc(provider, **kw)["providers"])
    return PolicyRegistry.from_dict(doc, known_capabilities=caps)


def resolver(registry: PolicyRegistry = None, *, conditions=(), seal_key=None) -> RegistryPolicyResolver:
    return RegistryPolicyResolver(DataUseGate(registry or make_registry(), seal_key=seal_key), conditions=conditions)


class InprocTransport:
    """The same server logic without a process. A hang or a crash after the effect is a timeout / a lost connection after the send."""

    def __init__(self, state: str) -> None:
        self.state = state
        self.never_sent = False
        self.sent_calls = 0

    def discover(self) -> Discovery:
        info = fake.handle("initialize", {}, self.state)
        return Discovery(info["serverInfo"], fake.handle("tools/list", {}, self.state)["tools"])

    def call_tool(self, name, arguments, *, timeout=None):
        if self.never_sent:
            raise McpCallError("connection refused", sent=False)
        self.sent_calls += 1
        try:
            return fake.handle("tools/call", {"name": name, "arguments": dict(arguments)}, self.state)
        except fake.ServerHang:
            raise McpCallError("TimeoutError", sent=True, timed_out=True) from None
        except fake.ServerCrash:
            raise McpCallError("connection lost", sent=True) from None

    def close(self) -> None:
        pass


def config_dict(state: str, *, authoritative_absence: bool = False, uses=None, report_cap: int = 4096) -> dict:
    uses = uses or USES_READ
    read = {"tier": "read", "provider_capability": "payments.payout.read", "policy": {"permitted_uses": uses, "version": "p1"},
            "data_classes": ["financial"]}
    return {"version": "governed-mcp/v1", "servers": {"fakepay": {
        "provider": "fakepay", "timeout_s": 1.5, "max_response_bytes": 1_000_000,
        "transport": {"kind": "stdio", "command": [sys.executable, SERVER_SCRIPT, state]},
        "tools": {
            "search_payouts": {**read, "description": "Look up payouts by reference."},
            "get_report": {**read, "description": "Fetch a report.", "max_result_bytes": report_cap},
            "create_payout": {
                "tier": "critical", "description": "Create a payout of the stated amount.", "provider_capability": "payments.payout.create",
                "policy": {"permitted_uses": uses, "version": "p1"}, "data_classes": ["financial"], "timeout_s": 1.0,
                "irreversible": "a payout cannot be recalled once paid out",
                "verify": {"tool": "search_payouts", "arguments": {"reference": "$args.reference"}, "authoritative_absence": authoritative_absence,
                           "expect": {"items[0].amount": "$args.amount", "items[0].currency": "$args.currency"}}}}}}}


class Env:
    def __init__(self, kind: str, tmp_path) -> None:
        self.kind = kind
        self.dir = str(tmp_path)
        self.state = os.path.join(self.dir, "server-state.json")
        self.journal_path = os.path.join(self.dir, "journal.jsonl")
        self.pins_path = os.path.join(self.dir, "pins.json")
        self._transports: list = []

    def ctl(self, **kw) -> None:
        path = self.state + ".ctl"
        cur = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                cur = json.load(f)
        cur.update(kw)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cur, f)

    def fault(self, tool: str, kind: str) -> None:
        self.ctl(faults={tool: kind})

    def payouts(self) -> list:
        if not os.path.exists(self.state):
            return []
        with open(self.state, encoding="utf-8") as f:
            return json.load(f)["payouts"]

    def calls(self) -> list:
        if not os.path.exists(self.state):
            return []
        with open(self.state, encoding="utf-8") as f:
            return json.load(f)["calls"]

    def transport(self):
        t = (InprocTransport(self.state) if self.kind == "inproc"
             else ContextRuntimeTransport.stdio([sys.executable, SERVER_SCRIPT, self.state], timeout=1.5, max_response_bytes=1_000_000))
        self._transports.append(t)
        return t

    def bridge(self, *, journal=None, pins=None, policy=None, pin=True, cfg=None, transport=None, **kw) -> GovernedMcpBridge:
        cfg = cfg or parse_config(config_dict(self.state))
        b = GovernedMcpBridge(cfg, {"fakepay": transport or self.transport()}, journal=journal or McpJournal.memory(),
                              pins=pins or PinStore(), policy=policy or resolver(), **kw)
        b.discover()
        if pin:
            b.pin_declared("fakepay", by="ops@example")
        return b

    def close(self) -> None:
        for t in self._transports:
            try:
                t.close()
            except Exception:  # noqa: BLE001
                pass


PRINCIPAL = GatewayPrincipal(Principal("agent-1", "service", (), "acme"))


def gateway(bridge: GovernedMcpBridge, store=None, **kw):
    """A gateway whose only capabilities are the bridge's: permissions allow everything the identity plane is asked (the test is about the
    bridge's own gates), approvals are the bridge's exact-action store, audit is the hash-chained event store."""
    store = store if store is not None else MemoryEventStore()
    approvals = bridge.approval_store()
    gw = AgentGateway(registry=bridge.registry, authorize=lambda p, perm: True, approvals=approvals, audit=EventStoreAuditSink(store), **kw)
    return gw, approvals, store


def call(gw, capability: str, args: dict, key: str | None = None):
    return gw.invoke(GatewayRequest(PRINCIPAL, capability, args, idempotency_key=key))


def approve_all(approvals, by: str = "approver@example") -> int:
    n = 0
    for item in approvals.pending():
        approvals.approve(item["id"], by=by)
        n += 1
    return n


PAYOUT = {"amount": 1250, "currency": "usd", "reference": "inv-1001"}


def wait_for(predicate, seconds: float = 3.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False
