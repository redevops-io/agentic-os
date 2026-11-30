"""Owner requirement 2: Sidekick, direct API calls, scheduled workflows, webhook-triggered workflows, MCP tools, local and background agents and mission nodes
pass through THE SAME enforcement boundary. The same action is driven through each; the decision, the receipt, the card and the boundary's audit are the same.

FIXTURE-TESTED (simulators). The entry points are real code paths: the REST adapter, the MCP endpoint, the W1 follow-up queue, the Sidekick apply step, the
W1 worker and the mission operator; the 'local agent' and 'background agent' rows are gateway principals with those ids (see the documented limits).
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

import pytest

from agentic_os.agent_gateway.auth import GatewayAuthError
from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.agent_gateway.protocols.mcp import MCPEndpoint, McpGatewayBridge
from agentic_os.agent_gateway.protocols.rest import RestGatewayAdapter
from agentic_os.integration.w1 import GatewayCaller, mission_operator
from tests.outbound_world import GRANTS, T, World, gp

ENTRY_POINTS = ["rest", "mcp", "local_agent", "background_agent", "sidekick", "scheduler", "webhook", "mission"]
SUBJECT = {"rest": "agent:a1", "mcp": "agent:a1", "local_agent": "agent:local-9f2c", "background_agent": "agent:bg-nightly", "sidekick": "sidekick:person:owner",
           "scheduler": "scheduler:w1", "webhook": "worker:w1", "mission": "mission:w1"}


class Verifier:
    def __init__(self, table):
        self.table = table

    def verify(self, token):
        return self.table.get(token)


class Driver:
    """One way in. ``call`` returns ``(status, output)`` as that entry point presents it."""

    def __init__(self, ep: str, w: World) -> None:
        self.ep, self.w, self.subject = ep, w, SUBJECT[ep]
        GRANTS[self.subject] = {"comms.send", "crm.write"}
        ver = Verifier({"tok": gp(self.subject)})
        self.rest, self.mcp = RestGatewayAdapter(w.gateway, ver), MCPEndpoint(McpGatewayBridge(w.gateway, ver))
        self.caller = GatewayCaller(w.gateway, lambda s, t: gp(s, t))

    def call(self, cap: str, args: Dict[str, Any]):
        ep, w = self.ep, self.w
        if ep in ("rest", "local_agent", "background_agent"):
            v = self.rest.invoke("Bearer tok", cap, dict(args))
            return v["status"], v.get("output")
        if ep == "mcp":
            v = self.mcp.handle("Bearer tok", "tools/call", {"name": cap, "arguments": dict(args)})
            return v["status"], v.get("output")
        if ep == "mission":
            out = mission_operator(self.caller, T, self.subject).invoke(cap, dict(args), str(args["idempotency_key"]))
            st = out.get("status")
            return {"pending_approval": "pending_approval", "ok": "ok", "error": "error"}[st], {k: v for k, v in out.items() if k != "status"} or None
        r = self.caller(ep, self.subject, T, cap, args)
        return r.status.value, r.output


def norm(rc: Optional[dict]) -> Optional[dict]:
    """A receipt without the fields that name who asked and when."""
    if rc is None:
        return None
    out = {k: v for k, v in rc.items() if k not in ("entry_point", "principal", "as_of", "log", "provider_ref")}
    out["has_provider_ref"] = bool(rc.get("provider_ref"))                  # the provider's own id differs per run; that it exists must not
    return out


def audit_shape(w: World, eid: str):
    return [(r["phase"], r["code"]) for r in w.approvals.audit_rows(T, eid)]


def scenario_state(w: World, a) -> dict:
    row = w.approvals.get(T, w.eid(a))
    return {"messages": len(w.backend.messages()), "attempts": len(w.backend.attempts()), "approval_status": row["status"] if row else None,
            "card": json.loads(row["card"]) if row else None}


def _strip_card(card):
    if not card:
        return card
    card = dict(card)
    card.pop("as_of", None)
    return card


@pytest.fixture
def worlds(tmp_path):
    return {ep: World(tmp_path / ep) for ep in ENTRY_POINTS}


def run_approval_path(ep: str, w: World) -> dict:
    d = Driver(ep, w)
    a = w.args("k-ep-approve", subject="lead1@example.invalid")
    w.consent.grant(T, a["subject"], "email", "service", source="web_form", evidence_ref="f-1", captured_via="b-mail")
    s1, o1 = d.call("comms.send", a)
    state_waiting = scenario_state(w, a)
    w.approve(a)
    s2, o2 = d.call("comms.send", a)
    s3, o3 = d.call("comms.send", a)                                 # the same key again: replay, not a second send
    return {"first": (s1, o1), "waiting": {**state_waiting, "card": _strip_card(state_waiting["card"])}, "second": (s2, norm(o2)), "third": (s3, norm(o3)),
            "final": scenario_state(w, a), "receipt": norm(w.receipt(a)), "audit": audit_shape(w, w.eid(a))}


def test_the_same_approval_path_gives_the_same_decision_receipt_and_audit_through_every_entry_point(worlds):
    results = {ep: run_approval_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["first"][0] == "pending_approval" and base["waiting"]["messages"] == 0 and base["waiting"]["approval_status"] == "pending"
    assert base["second"][0] == "ok" and base["second"][1]["state"] == "sent" and base["final"]["messages"] == 1
    for ep, got in results.items():
        got = json.loads(json.dumps(got, sort_keys=True, default=str))
        want = json.loads(json.dumps(base, sort_keys=True, default=str))
        assert got == want, f"{ep} differs from rest"
    # the boundary recorded WHO came in, and that is the only difference
    for ep, w in worlds.items():
        rows = w.approvals.audit_rows(T, w.eid(w.args("k-ep-approve", subject="lead1@example.invalid")))
        assert {r["entry_point"] for r in rows if r["phase"] in ("proposed", "call", "result")} == {"rest" if ep in ("rest", "local_agent", "background_agent") else ep}


def run_refusal_path(ep: str, w: World) -> dict:
    d = Driver(ep, w)
    a = w.args("k-ep-refuse", subject="lead2@example.invalid")
    w.consent.grant(T, a["subject"], "email", "service", source="web_form", evidence_ref="f-2", captured_via="b-mail")
    w.send(a, protocol="seed")                                     # parks it
    w.approve(a)
    w.consent.revoke(T, a["subject"], "email", "service", source="inbound_stop", evidence_ref="reply-2")        # the person opts out after approval
    s, o = d.call("comms.send", a)
    return {"call": (s, norm(o)), "messages": len(w.backend.messages()), "attempts": len(w.backend.attempts()), "receipt": norm(w.receipt(a)),
            "approval": w.approvals.get(T, w.eid(a))["status"]}


def test_an_opt_out_after_approval_is_refused_the_same_way_through_every_entry_point(worlds):
    results = {ep: run_refusal_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["call"][1]["state"] == "refused" and base["call"][1]["code"].startswith("consent_") and base["messages"] == 0 and base["attempts"] == 0
    for ep, got in results.items():
        assert got == base, ep


def run_standing_path(ep: str, w: World) -> dict:
    d = Driver(ep, w)
    w.standing_policy("p1")
    a = dict(w.args("k-ep-standing", subject="lead3@example.invalid"), grant_id="p1")
    w.consent.grant(T, a["subject"], "email", "service", source="web_form", evidence_ref="f-3", captured_via="b-mail")
    s, o = d.call("comms.send", a)
    return {"call": (s, norm(o)), "messages": len(w.backend.messages()), "spent_calls": int(w.authority.ledger.used("standing/acme/p1").get("g0:calls", 0)),
            "lease": w.authority.lease(w.eid(a))["state"], "audit": audit_shape(w, w.eid(a))}


def test_a_standing_grant_runs_the_same_way_through_every_entry_point(worlds):
    results = {ep: run_standing_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["call"][0] == "ok" and base["call"][1]["state"] == "sent" and base["call"][1]["authority"] == {"kind": "standing_policy", "id": "p1"}
    assert base["messages"] == 1 and base["spent_calls"] == 1 and base["lease"] == "settled"
    for ep, got in results.items():
        assert got == base, ep


@pytest.mark.parametrize("ep", ENTRY_POINTS)
def test_an_entry_point_whose_principal_lacks_the_grant_cannot_see_or_run_the_capability(tmp_path, ep):
    w = World(tmp_path / "w")
    GRANTS[SUBJECT[ep]] = set()
    d = Driver(ep, w)
    GRANTS[SUBJECT[ep]] = set()
    a = w.args("k-ep-nogrant")
    s, o = d.call("comms.send", a)
    assert s in ("denied", "error") and w.backend.attempts() == []
    assert w.approvals.pending(T) == []                                # not even a proposal for a principal that may not ask


def test_an_unauthenticated_rest_or_mcp_call_never_reaches_the_boundary(tmp_path):
    w = World(tmp_path / "w")
    ver = Verifier({})
    for call in (lambda: RestGatewayAdapter(w.gateway, ver).invoke("Bearer nope", "comms.send", w.args("k-x")),
                 lambda: MCPEndpoint(McpGatewayBridge(w.gateway, ver)).handle("Bearer nope", "tools/call", {"name": "comms.send", "arguments": w.args("k-y")})):
        with pytest.raises(GatewayAuthError):
            call()
    assert w.approvals.audit_rows(T) == [] and w.backend.attempts() == []


def test_the_mcp_tool_list_for_a_principal_is_the_filtered_registry(tmp_path):
    w = World(tmp_path / "w")
    GRANTS["agent:a1"] = {"comms.send"}
    ep = MCPEndpoint(McpGatewayBridge(w.gateway, Verifier({"tok": gp("agent:a1")})))
    assert [t["name"] for t in ep.handle("Bearer tok", "tools/list")["tools"]] == ["comms.send"]
