"""Every way a conversation's reply can be asked for passes through THE SAME enforcement boundary: a direct REST call, an MCP tool, a local and a background agent, Sidekick's apply step,
the scheduled queue, the webhook worker and a mission node. The same reply is driven through each; the decision, the receipt, the card and the audit are the same.
FIXTURE-TESTED (Chatwoot simulator). The REST and MCP rows are the real adapters; the 'local agent' and 'background agent' rows are gateway principals with those ids (see docs/integrations/W1.md)."""
from __future__ import annotations

import json

import pytest

from agentic_os.agent_gateway.protocols.mcp import MCPEndpoint, McpGatewayBridge
from agentic_os.agent_gateway.protocols.rest import RestGatewayAdapter
from agentic_os.integration.outbound import effect_id_for
from agentic_os.integration.w1 import GatewayCaller
from agentic_os.integration.w2 import mission_operator
from tests.outbound_world import GRANTS, T, gp
from tests.test_outbound_entry_points import Verifier, norm
from tests.w2_world import W2World, known_conversation, reply_for

ENTRY_POINTS = ["rest", "mcp", "local_agent", "background_agent", "sidekick", "scheduler", "webhook", "mission"]
SUBJECT = {"rest": "agent:a1", "mcp": "agent:a1", "local_agent": "agent:local-9f2c", "background_agent": "agent:bg-nightly", "sidekick": "sidekick:person:owner",
           "scheduler": "scheduler:w2", "webhook": "worker:w2", "mission": "mission:w2"}


class Driver:
    def __init__(self, ep: str, w: W2World) -> None:
        self.ep, self.w, self.subject = ep, w, SUBJECT[ep]
        GRANTS[self.subject] = {"comms.send", "support.write"}
        ver = Verifier({"tok": gp(self.subject)})
        self.rest, self.mcp = RestGatewayAdapter(w.gateway, ver), MCPEndpoint(McpGatewayBridge(w.gateway, ver))
        self.caller = GatewayCaller(w.gateway, lambda s, t: gp(s, t))

    def call(self, cap, args):
        ep = self.ep
        if ep in ("rest", "local_agent", "background_agent"):
            v = self.rest.invoke("Bearer tok", cap, dict(args))
            return v["status"], v.get("output")
        if ep == "mcp":
            v = self.mcp.handle("Bearer tok", "tools/call", {"name": cap, "arguments": dict(args)})
            return v["status"], v.get("output")
        if ep == "mission":
            out = mission_operator(self.caller, T, self.subject).invoke(cap, dict(args), str(args["idempotency_key"]))
            return {"pending_approval": "pending_approval", "ok": "ok", "error": "error"}[out["status"]], {k: v for k, v in out.items() if k != "status"} or None
        r = self.caller(ep, self.subject, T, cap, args)
        return r.status.value, r.output


@pytest.fixture
def worlds(tmp_path):
    return {ep: W2World(tmp_path / ep) for ep in ENTRY_POINTS}


def _eid(a):
    return effect_id_for(T, a["binding_id"], a["idempotency_key"])


def _card(w, a):
    row = w.approvals.get(T, _eid(a))
    c = json.loads(row["card"]) if row else None
    if c:
        c.pop("as_of", None)
    return c


def run_approval_path(ep, w):
    cid = known_conversation(w, "whatsapp")
    d = Driver(ep, w)
    a = reply_for(w, cid, "k-w2-approve")
    s1, o1 = d.call("comms.send", a)
    waiting = {"card": _card(w, a), "status": w.approvals.get(T, _eid(a))["status"], "sent": len(w.sim.messages(cid, outgoing=True, private=False))}
    w.boundary.approve(T, _eid(a), approver="person:owner")
    s2, o2 = d.call("comms.send", a)
    s3, o3 = d.call("comms.send", a)
    return {"first": (s1, o1), "waiting": waiting, "second": (s2, norm(o2)), "third": (s3, norm(o3)), "sent": len(w.sim.messages(cid, outgoing=True, private=False)),
            "receipt": norm(w.boundary.receipt(T, _eid(a))), "audit": [(r["phase"], r["code"]) for r in w.approvals.audit_rows(T, _eid(a))]}


def test_the_same_approval_path_gives_the_same_decision_receipt_card_and_audit_through_every_entry_point(worlds):
    results = {ep: run_approval_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["first"][0] == "pending_approval" and base["waiting"]["sent"] == 0 and base["waiting"]["status"] == "pending" and base["waiting"]["card"]["window"]["in_window"] is True
    assert base["second"][0] == "ok" and base["second"][1]["state"] == "sent" and base["sent"] == 1
    for ep, got in results.items():
        assert json.loads(json.dumps(got, sort_keys=True, default=str)) == json.loads(json.dumps(base, sort_keys=True, default=str)), f"{ep} differs from rest"
    for ep, w in worlds.items():
        rows = w.approvals.audit_rows(T, _eid(reply_for(w, 1, "k-w2-approve")))
        assert {r["entry_point"] for r in rows if r["phase"] in ("proposed", "call", "result")} == {"rest" if ep in ("rest", "local_agent", "background_agent") else ep}


def run_stop_path(ep, w):
    cid = known_conversation(w, n=2)
    d = Driver(ep, w)
    a = reply_for(w, cid, "k-w2-stop")
    w.gateway.invoke(w.request("comms.send", a, protocol="seed"))                # parks it
    w.boundary.approve(T, _eid(a), approver="person:owner")
    w.consent.suppress(T, a["subject"], a["channel"], reason="STOP", source="inbound_stop", evidence_ref="m-9")         # the customer opts out after approval
    s, o = d.call("comms.send", a)
    return {"call": (s, norm(o)), "sent": len(w.sim.messages(cid, outgoing=True, private=False)), "attempts": len(w.sim.attempts()), "receipt": norm(w.boundary.receipt(T, _eid(a)))}


def test_an_opt_out_after_approval_is_refused_the_same_way_through_every_entry_point(worlds):
    results = {ep: run_stop_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["call"][1]["state"] == "refused" and base["call"][1]["code"] == "consent_suppressed" and base["sent"] == 0 and base["attempts"] == 0
    for ep, got in results.items():
        assert got == base, ep


def run_standing_path(ep, w):
    cid = known_conversation(w, n=3)
    d = Driver(ep, w)
    w.support_policy("p-ep", channel="telegram")
    a = reply_for(w, cid, "k-w2-standing", grant_id="p-ep")
    s, o = d.call("comms.send", a)
    return {"call": (s, norm(o)), "sent": len(w.sim.messages(cid, outgoing=True, private=False)), "lease": w.authority.lease(_eid(a))["state"],
            "audit": [(r["phase"], r["code"]) for r in w.approvals.audit_rows(T, _eid(a))]}


def test_a_standing_policy_runs_the_same_way_through_every_entry_point(worlds):
    for w in worlds.values():
        w.cfg.declared_costs = {"telegram": 0}
    results = {ep: run_standing_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["call"][0] == "ok" and base["call"][1]["state"] == "sent" and base["call"][1]["authority"] == {"kind": "standing_policy", "id": "p-ep"} and base["sent"] == 1 and base["lease"] == "settled"
    for ep, got in results.items():
        assert got == base, ep


@pytest.mark.parametrize("ep", ENTRY_POINTS)
def test_the_private_note_and_the_assignment_go_through_the_same_door_from_every_entry_point(tmp_path, ep):
    w = W2World(tmp_path / "w")
    cid = known_conversation(w)
    d = Driver(ep, w)
    note = dict(binding_id="b-inbox", conversation_ref=f"1/{cid}", body="Draft (private)", idempotency_key="k-note")
    assign = dict(binding_id="b-inbox", conversation_ref=f"1/{cid}", assignee="maria", idempotency_key="k-assign")
    for cap, a in (("support.note.create", note), ("support.conversation.assign", assign)):
        s, _ = d.call(cap, a)
        assert s == "pending_approval"
    assert w.sim.messages(cid, outgoing=True) == [] and w.sim.conversation(cid)["assignee_id"] is None and w.sim.attempts() == []
    for a in (note, assign):
        w.boundary.approve(T, _eid(a), approver="person:owner")
    assert d.call("support.note.create", note)[1]["state"] == "sent" and d.call("support.conversation.assign", assign)[1]["state"] == "sent"
    assert len(w.sim.messages(cid, private=True)) == 1 and w.sim.conversation(cid)["assignee_id"] == 12
    assert w.sim.messages(cid, private=False, outgoing=True) == []                                      # a note is never a message to the customer


@pytest.mark.parametrize("ep", ENTRY_POINTS)
def test_a_status_change_is_approved_one_at_a_time_and_no_allowance_can_stand_in(tmp_path, ep):
    w = W2World(tmp_path / "w")
    cid = known_conversation(w)
    d = Driver(ep, w)
    w.note_grant()
    a = dict(binding_id="b-inbox", conversation_ref=f"1/{cid}", status="resolved", idempotency_key="k-status")
    s, o = d.call("support.conversation.set_status", dict(a, grant_id="g-notes", idempotency_key="k-status-g"))
    assert s == "ok" and o["state"] == "refused" and o["code"] == "grant_not_allowed" and w.sim.conversation(cid)["status"] == "open"
    s, _ = d.call("support.conversation.set_status", a)
    assert s == "pending_approval" and w.sim.conversation(cid)["status"] == "open"
    w.boundary.approve(T, _eid(a), approver="person:owner")
    assert d.call("support.conversation.set_status", a)[1]["state"] == "sent" and w.sim.conversation(cid)["status"] == "resolved"


@pytest.mark.parametrize("ep", ENTRY_POINTS)
def test_an_entry_point_whose_principal_lacks_the_grant_cannot_run_the_reply(tmp_path, ep):
    w = W2World(tmp_path / "w")
    cid = known_conversation(w)
    d = Driver(ep, w)
    GRANTS[SUBJECT[ep]] = set()
    s, _ = d.call("comms.send", reply_for(w, cid, "k-nogrant"))
    assert s in ("denied", "error") and w.sim.attempts() == [] and w.boundary.approvals.pending(T) == []
