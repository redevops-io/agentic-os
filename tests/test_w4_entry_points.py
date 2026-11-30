"""W4: the calendar operations and the appointment messages reach the SAME enforcement boundary from every entry point (REST, MCP, a local agent, a background
agent, Sidekick, the scheduler, the webhook worker, a mission node), and what a person can take back between proposing and booking is taken back: an approval, a
terms grant, a consent, a connection, the kill switch. FIXTURE-TESTED: simulators; nothing leaves the host."""
from __future__ import annotations

import json
from typing import Any, Dict

import pytest

from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.agent_gateway.protocols.mcp import MCPEndpoint, McpGatewayBridge
from agentic_os.agent_gateway.protocols.rest import RestGatewayAdapter
from agentic_os.integration.standing_authorization import StaticDirectory
from agentic_os.integration.w1 import GatewayCaller, mission_operator
from runtime_contracts.integration import StandingGrantTerms
from tests.outbound_world import EXPIRY, GRANTS, LEADS, T, World, binding, gp
from tests.test_outbound_entry_points import ENTRY_POINTS, SUBJECT, Verifier, audit_shape, norm

SLOT = dict(start="2027-01-20T09:00:00Z", end="2027-01-20T09:30:00Z")
PERMS = {"comms.send", "crm.write", "calendar.write", "calendar.read"}


def ts(text: str) -> float:
    from agentic_os.integration import calendar_ops
    return calendar_ops.epoch(calendar_ops.instant(text))


class Driver:
    """One way in, with the calendar permissions a deployment would give that principal."""

    def __init__(self, ep: str, w: World) -> None:
        self.ep, self.w, self.subject = ep, w, SUBJECT[ep]
        GRANTS[self.subject] = set(PERMS)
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
            out = mission_operator(self.caller, T, self.subject).invoke(cap, dict(args), str(args.get("idempotency_key") or "read-1"))
            return {"pending_approval": "pending_approval", "ok": "ok", "error": "error"}[out.get("status")], {k: v for k, v in out.items() if k != "status"} or None
        r = self.caller(ep, self.subject, T, cap, args)
        return r.status.value, r.output


def cal(key: str, **kw) -> Dict[str, Any]:
    return dict(binding_id="b-cal", title="Intro call", contact_ref="lead-1", timezone="Europe/Berlin", buffer_minutes=0, idempotency_key=key, **{**SLOT, **kw})


def terms_grant(w: World, gid: str = "g-cal", binding_id: str = "b-cal", **kw) -> str:
    b = w.bindings.get(T, binding_id)
    base = dict(grant_id=gid, tenant=T, binding_id=binding_id, binding_fingerprint=b.authority_fingerprint(), spend_limit_minor=0, currency="USD", expires_at=EXPIRY, granted_by="owner",
                max_calls=50, operations=("calendar.event.create", "calendar.event.reschedule", "calendar.event.cancel"))
    base.update(kw)
    w.bindings.grant(StandingGrantTerms(**base), actor="owner")
    return gid


@pytest.fixture
def worlds(tmp_path):
    return {ep: World(tmp_path / ep) for ep in ENTRY_POINTS}


def _card(w, a):
    row = w.approvals.get(T, w.eid(a))
    return None if row is None else {k: v for k, v in json.loads(row["card"]).items() if k != "as_of"}


def run_booking(ep: str, w: World, *, conflict: bool = False) -> dict:
    d = Driver(ep, w)
    a = cal("k-w4-book")
    if conflict:
        w.cal.owner_books("primary", ts(SLOT["start"]) + 600, ts(SLOT["end"]) + 600, "taken")
    s1, o1 = d.call("calendar.event.create", a)
    waiting = {"events": len(w.cal.events()), "attempts": len(w.cal.attempts()), "approval": w.approvals.get(T, w.eid(a))["status"], "card": _card(w, a)}
    w.approve(a)
    s2, o2 = d.call("calendar.event.create", a)
    s3, o3 = d.call("calendar.event.create", a)                                                     # the same key again: a replay, not a second booking
    return {"first": (s1, o1), "waiting": waiting, "second": (s2, norm(o2)), "third": (s3, norm(o3)), "events": len([e for e in w.cal.events() if e["status"] != "cancelled"]),
            "writes": len([x for x in w.cal.attempts("write") if x["outcome"] == "accepted"]), "receipt": norm(w.receipt(a)), "audit": audit_shape(w, w.eid(a))}


def test_a_booking_gets_the_same_decision_card_receipt_and_audit_through_every_entry_point(worlds):
    results = {ep: run_booking(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["first"][0] == "pending_approval" and base["waiting"]["events"] == 0 and base["waiting"]["attempts"] == 0 and base["waiting"]["approval"] == "pending"
    assert base["second"][0] == "ok" and base["second"][1]["state"] == "sent" and base["events"] == 1 and base["writes"] == 1
    assert base["waiting"]["card"]["operation"] == "calendar.event.create" and base["waiting"]["card"]["consent"]["status"] == "not_applicable"
    for ep, got in results.items():
        assert json.loads(json.dumps(got, sort_keys=True, default=str)) == json.loads(json.dumps(base, sort_keys=True, default=str)), f"{ep} differs from rest"
    for ep, w in worlds.items():
        rows = w.approvals.audit_rows(T, w.eid(cal("k-w4-book")))
        assert {r["entry_point"] for r in rows if r["phase"] in ("proposed", "call", "result")} == {"rest" if ep in ("rest", "local_agent", "background_agent") else ep}


def test_a_taken_time_is_the_same_typed_conflict_through_every_entry_point_and_nothing_is_created(worlds):
    results = {ep: run_booking(ep, w, conflict=True) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["second"][1]["state"] == "failed" and base["second"][1]["code"] == "slot_conflict" and base["events"] == 1 and base["writes"] == 0
    for ep, got in results.items():
        assert json.loads(json.dumps(got, sort_keys=True, default=str)) == json.loads(json.dumps(base, sort_keys=True, default=str)), ep


def test_a_terms_grant_runs_the_same_way_through_every_entry_point(worlds):
    outs = {}
    for ep, w in worlds.items():
        terms_grant(w)
        s, o = Driver(ep, w).call("calendar.event.create", dict(cal("k-w4-grant"), grant_id="g-cal"))
        outs[ep] = (s, norm(o), len(w.cal.events()), w.approvals.pending(T) == [])
    base = outs["rest"]
    assert base[0] == "ok" and base[1]["state"] == "sent" and base[1]["authority"] == {"kind": "terms_grant", "id": "g-cal"} and base[2] == 1 and base[3]
    assert all(v == base for v in outs.values())


def test_availability_is_the_same_read_through_every_entry_point(worlds):
    outs = {}
    for ep, w in worlds.items():
        w.cal.owner_books("primary", ts(SLOT["start"]), ts(SLOT["end"]), "busy")
        s, o = Driver(ep, w).call("calendar.availability.read", dict(binding_id="b-cal", start="2027-01-20T00:00:00Z", end="2027-01-21T00:00:00Z"))
        outs[ep] = (s, {k: v for k, v in (o or {}).items() if k not in ("entry_point", "principal", "as_of")})
    base = outs["rest"]
    assert base[0] == "ok" and base[1]["state"] == "read" and base[1]["data"]["busy"] == [{"start": SLOT["start"], "end": SLOT["end"]}]
    assert all(v == base for v in outs.values())


@pytest.mark.parametrize("ep", ENTRY_POINTS)
def test_a_principal_without_the_calendar_grants_cannot_see_or_run_a_calendar_operation(tmp_path, ep):
    w = World(tmp_path / "w")
    d = Driver(ep, w)
    GRANTS[SUBJECT[ep]] = {"comms.send"}
    for cap, a in (("calendar.event.create", cal("k-w4-nogrant")), ("calendar.availability.read", dict(binding_id="b-cal", start=SLOT["start"], end=SLOT["end"]))):
        s, _ = d.call(cap, a)
        assert s in ("denied", "error")
    assert w.cal.attempts() == [] and w.approvals.pending(T) == []


# ═══ the confirmation and the reminders: the same messages boundary, with an appointment class ═════════
def run_message(ep: str, w: World, klass: str, key: str) -> dict:
    d = Driver(ep, w)
    w.standing.directory = StaticDirectory({"appointment_participants": LEADS})
    w.standing_policy("p-appt", recipient_selector="appointment_participants", message_classes=("appointment_confirmation", "appointment_reminder"))
    a = dict(w.args(key, subject="lead1@example.invalid", body="Your call is booked for Wednesday 20 January 2027, 09:00 GMT.", message_class=klass), grant_id="p-appt")
    w.consent.grant(T, a["subject"], "email", "service", source="web_form", evidence_ref="f-1", captured_via="b-mail")
    s, o = d.call("comms.send", a)
    return {"call": (s, norm(o)), "messages": len(w.backend.messages()), "audit": audit_shape(w, w.eid(a))}


@pytest.mark.parametrize("klass", ["appointment_confirmation", "appointment_reminder"])
def test_an_appointment_message_under_a_standing_policy_is_the_same_through_every_entry_point(worlds, klass):
    results = {ep: run_message(ep, w, klass, f"k-w4-{klass}") for ep, w in worlds.items()}
    base = results["rest"]
    assert base["call"][0] == "ok" and base["call"][1]["state"] == "sent" and base["call"][1]["authority"] == {"kind": "standing_policy", "id": "p-appt"} and base["messages"] == 1
    assert all(v == base for v in results.values())


@pytest.mark.parametrize("ep", ENTRY_POINTS)
def test_a_lead_who_opts_out_after_the_approval_gets_no_reminder_from_any_entry_point(worlds, ep):
    w = worlds[ep]
    d = Driver(ep, w)
    a = w.args("k-w4-remind", subject="lead1@example.invalid", body="Reminder: your call is tomorrow at 09:00 GMT.", message_class="appointment_reminder")
    w.consent.grant(T, a["subject"], "email", "service", source="web_form", evidence_ref="f-1", captured_via="b-mail")
    w.send(a, protocol="seed")
    w.approve(a)
    w.consent.suppress(T, a["subject"], "email", reason="STOP", source="inbound_stop", evidence_ref="reply-1")
    s, o = d.call("comms.send", a)
    assert o["state"] == "refused" and o["code"] == "consent_suppressed" and w.backend.messages() == [] and w.backend.attempts() == []


# ═══ what can be taken back between proposing and booking ═══════════════════════════════════════════
def _parked(w: World, key: str = "k-w4-rev"):
    a = cal(key)
    assert w.call("calendar.event.create", a).status is GatewayStatus.PENDING_APPROVAL
    return a


def test_an_approval_taken_back_before_the_booking_stops_it(tmp_path):
    w = World(tmp_path / "w")
    a = _parked(w)
    w.approve(a)
    assert w.boundary.revoke_approval(T, w.eid(a), actor="person:owner", reason="changed my mind")
    r = w.call("calendar.event.create", a)
    assert r.output["state"] == "refused" and r.output["code"] == "approval_revoked" and w.cal.events() == [] and w.cal.attempts() == []


def test_a_terms_grant_taken_back_before_the_booking_stops_it(tmp_path):
    w = World(tmp_path / "w")
    terms_grant(w)
    assert w.bindings.revoke_grant(T, "g-cal", actor="person:owner", reason="no more unattended bookings")
    r = w.call("calendar.event.create", dict(cal("k-w4-grant-rev"), grant_id="g-cal"))
    assert r.output["state"] == "refused" and r.output["code"].startswith("grant_") and w.cal.events() == [] and w.cal.attempts() == []


@pytest.mark.parametrize("how", ["approval", "grant"])
def test_switching_the_connection_voids_what_was_approved_or_granted_for_the_old_one(tmp_path, how):
    w = World(tmp_path / "w")
    if how == "approval":
        a = _parked(w, "k-w4-sw-a")
        w.approve(a)
    else:
        terms_grant(w)
        a = dict(cal("k-w4-sw-g"), grant_id="g-cal")
    # the person changes whose account the connection is (a holder change: part of the authority fingerprint); nothing authorized before applies
    w.bindings.put(binding("b-cal", "google_calendar", holder_id="holder-2"), actor="owner")
    r = w.call("calendar.event.create", a)
    assert r.output["state"] == "refused" and r.output["code"] in ("approval_binding_changed", "grant_binding_changed") and w.cal.events() == []
    # the same booking on ANOTHER connection (Graph) is another effect: it needs its own approval, and the old approval does not follow it
    b = dict(a, binding_id="b-msal", idempotency_key=a["idempotency_key"] + "-b")
    b.pop("grant_id", None)
    assert w.call("calendar.event.create", b).status is GatewayStatus.PENDING_APPROVAL and w.cal.events() == []


def test_the_kill_switch_stops_a_calendar_write_and_a_read_and_is_not_undone_by_lifting_it(tmp_path):
    w = World(tmp_path / "w")
    terms_grant(w)
    a = dict(cal("k-w4-kill"), grant_id="g-cal")
    w.boundary.kill(T, actor="person:owner", reason="stop everything")
    r = w.call("calendar.event.create", a)
    assert r.output["state"] == "refused" and r.output["code"] == "halted" and w.cal.events() == []
    assert w.call("calendar.availability.read", dict(binding_id="b-cal", start=SLOT["start"], end=SLOT["end"])).output["code"] == "halted"
    w.boundary.lift_halt(T, actor="person:owner")
    assert w.call("calendar.event.create", a).output["code"] == "halted" and w.cal.events() == []                      # the refusal is the effect's final answer; a person asks again with a new key
    assert w.call("calendar.event.create", dict(a, idempotency_key="k-w4-kill-2")).output["state"] == "sent"


def test_a_credential_revoked_at_the_provider_is_a_definite_refusal_and_never_a_booking(tmp_path):
    w = World(tmp_path / "w")
    a = _parked(w)
    w.approve(a)
    w.cal.revoke_credential("sim-key-cal")
    r = w.call("calendar.event.create", a)
    assert r.output["state"] == "failed" and r.output["code"] == "rejected" and w.cal.events() == []
