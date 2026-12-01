"""Owner requirement 4: revocation between planning and execution. A queued action, or a workflow a person approved earlier, is re-checked at dispatch:
revocation, kill switch, expiry, consent opt-out, connection change. What cannot be taken back once a provider has accepted it, and what is done about that.

FIXTURE-TESTED (simulators).
"""
from __future__ import annotations

import pytest

from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.integration.outbound import DEFAULT_APPROVAL_TTL_S
from tests.outbound_world import T, World, crm_grant

HOOK = [lambda point, eid: None]


def world(tmp_path, **kw):
    return World(tmp_path / "w", hooks=lambda p, e: HOOK[0](p, e), **kw)


@pytest.fixture(autouse=True)
def _reset_hook():
    HOOK[0] = lambda p, e: None
    yield
    HOOK[0] = lambda p, e: None


def refused(w, a, code_prefix):
    r = w.send(a)
    assert r.status is GatewayStatus.OK and r.output["state"] == "refused" and r.output["executed"] is False, r
    assert r.output["code"].startswith(code_prefix), r.output["code"]
    assert w.backend.messages() == [] and w.backend.attempts() == []
    return r


# ═══ an action approved earlier (per-action approval) ═══════════════════════════════════════════════
def test_a_revoked_approval_is_refused_at_dispatch(tmp_path):
    w = world(tmp_path)
    a = w.args("k-rev-appr")
    w.send(a)
    w.approve(a)
    assert w.boundary.revoke_approval(T, w.eid(a), actor="person:owner", reason="changed my mind")
    refused(w, a, "approval_revoked")


def test_an_expired_approval_is_refused_at_dispatch(tmp_path):
    w = world(tmp_path)
    a = w.args("k-exp-appr")
    w.send(a)
    w.approve(a)
    w.clock.t += DEFAULT_APPROVAL_TTL_S + 1
    refused(w, a, "approval_expired")


def test_an_opt_out_after_approval_is_refused_at_dispatch(tmp_path):
    w = world(tmp_path)
    a = w.args("k-optout")
    w.send(a)
    w.approve(a)
    w.consent.revoke(T, a["subject"], "email", "service", source="inbound_stop", evidence_ref="reply-9")
    refused(w, a, "consent_")


def test_a_suppression_recorded_after_approval_is_refused_at_dispatch_and_before_the_approval_is_spent(tmp_path):
    w = world(tmp_path)
    a = w.args("k-supp")
    w.send(a)
    w.approve(a)
    w.consent.suppress(T, a["subject"], "email", reason="spam complaint", source="provider_complaint", evidence_ref="c-77")
    refused(w, a, "consent_suppressed")
    assert w.approvals.get(T, w.eid(a))["status"] == "approved"            # refused by the first read; the approval was not spent


def test_the_kill_switch_stops_an_approved_action_a_standing_policy_and_a_crm_grant(tmp_path):
    w = world(tmp_path)
    w.standing_policy("p1")
    g = crm_grant(w)
    appr = w.args("k-kill-appr")
    w.send(appr)
    w.approve(appr)
    stand = dict(w.args("k-kill-stand"), grant_id="p1")
    crm = dict(binding_id="b-crm", email="k@example.invalid", first="K", last="L", idempotency_key="k-kill-crm", grant_id=g)
    w.boundary.kill(T, actor="person:owner", reason="incident")
    for cap, args in (("comms.send", appr), ("comms.send", stand), ("crm.person.upsert", crm)):
        r = w.call(cap, args)
        assert r.output["state"] == "refused" and r.output["code"] in ("halted", "standing_killed"), (cap, r.output)
    assert w.backend.attempts() == [] and w.backend.people() == []
    w.boundary.lift_halt(T, actor="person:owner", reason="resolved")
    assert w.send(appr).output["state"] == "refused"                       # a refusal is terminal for its key ...
    assert w.send(dict(stand, idempotency_key="k-kill-stand-2")).output["state"] == "sent"       # ... and a new effect runs again once the switch is off


# ═══ a standing grant ═══════════════════════════════════════════════════════════════════════════════
def test_a_revoked_standing_policy_is_refused_at_dispatch(tmp_path):
    w = world(tmp_path)
    w.standing_policy("p1")
    a = dict(w.args("k-rev-stand"), grant_id="p1")
    w.standing.revoke(T, "p1", actor="person:owner", reason="no more automatic follow-ups")
    refused(w, a, "standing_revoked")


def test_a_policy_that_expired_between_planning_and_dispatch_is_refused(tmp_path):
    w = world(tmp_path)
    w.standing_policy("p1", expires_at="2027-01-16T00:00:00Z")
    a = dict(w.args("k-exp-stand"), grant_id="p1")
    w.clock.t += 2 * 86400
    refused(w, a, "standing_expired")


def test_a_revocation_that_lands_between_the_reservation_and_the_provider_call_is_caught_and_the_allowance_returned(tmp_path):
    w = world(tmp_path)
    w.standing_policy("p1")
    a = dict(w.args("k-race-rev"), grant_id="p1")
    HOOK[0] = lambda point, eid: w.standing.revoke(T, "p1", actor="person:owner", reason="race") if point == "reserved" else None
    r = w.send(a)
    assert r.output["state"] == "refused" and r.output["code"] == "standing_revoked" and w.backend.messages() == [] and w.backend.attempts() == []
    assert w.authority.lease(w.eid(a))["state"] == "released"
    assert int(w.authority.ledger.used(f"standing/{T}/p1").get("g0:calls", 0)) == 0


def test_an_opt_out_that_lands_between_the_reservation_and_the_provider_call_is_caught(tmp_path):
    w = world(tmp_path)
    w.standing_policy("p1")
    a = dict(w.args("k-race-opt"), grant_id="p1")
    HOOK[0] = lambda point, eid: w.consent.revoke(T, a["subject"], "email", "service", source="inbound_stop", evidence_ref="r") if point == "reserved" else None
    r = w.send(a)
    assert r.output["state"] == "refused" and r.output["code"].startswith("consent_") and w.backend.attempts() == []
    assert w.authority.lease(w.eid(a))["state"] == "released"


def test_the_kill_switch_that_lands_between_the_reservation_and_the_call_is_caught_for_an_approval_too(tmp_path):
    w = world(tmp_path)
    a = w.args("k-race-kill")
    w.send(a)
    w.approve(a)
    HOOK[0] = lambda point, eid: w.boundary.kill(T, actor="person:owner", reason="r") if point == "reserved" else None
    r = w.send(a)
    assert r.output["code"] == "halted" and w.backend.attempts() == []
    assert w.approvals.get(T, w.eid(a))["status"] == "approved"            # the single-use door was never reached


def test_a_credential_removed_from_the_store_stops_the_call_before_the_provider(tmp_path):
    w = world(tmp_path)
    w.standing_policy("p1")
    a = dict(w.args("k-cred-gone"), grant_id="p1")
    del w.secrets.d["ref/b-mail"]
    r = w.send(a)
    assert r.output["state"] == "failed" and r.output["code"] == "rejected" and w.backend.attempts() == []
    assert int(w.authority.ledger.used(f"standing/{T}/p1").get("g0:calls", 0)) == 0


# ═══ what cannot be taken back ═══════════════════════════════════════════════════════════════════════
def test_a_message_the_provider_already_accepted_stays_sent_and_what_the_product_does_is_stop_mark_reconcile_audit(tmp_path):
    w = world(tmp_path)
    w.standing_policy("p1")
    a = dict(w.args("k-late"), grant_id="p1")
    assert w.send(a).output["state"] == "sent"
    w.standing.revoke(T, "p1", actor="person:owner", reason="too late for this one")
    w.boundary.kill(T, actor="person:owner", reason="stop everything further")
    # 1. the message is at the provider and nothing here can recall it
    assert len(w.backend.messages()) == 1 and w.receipt(a)["state"] == "sent"
    # 2. no further message goes, under that policy or any other authority
    assert w.send(dict(w.args("k-late-2"), grant_id="p1")).output["state"] == "refused"
    # 3. it is marked: the receipt says what authorized it, and a reconcile confirms it against the provider
    assert w.receipt(a)["authority"] == {"kind": "standing_policy", "id": "p1"}
    assert w.boundary.reconcile(T, w.eid(a))["state"] == "confirmed"
    # 4. everything is in the audit chain, in order, and the chain verifies
    phases = [(r["phase"], r["code"]) for r in w.approvals.audit_rows(T)]
    assert ("halt", "killed") in phases and ("result", "sent") in phases and ("reconciled", "confirmed") in phases
    assert phases.index(("result", "sent")) < phases.index(("halt", "killed"))
    assert w.approvals.verify_audit() and w.store.verify_chain()
    assert any(e["event"] == "revoked" for e in w.store.events(T, "p1"))


def test_an_effect_in_flight_with_an_unknown_outcome_can_still_be_reconciled_after_a_revocation(tmp_path):
    w = world(tmp_path)
    w.standing_policy("p1")
    a = dict(w.args("k-unk-rev"), grant_id="p1")
    w.backend.arm_fault("messages", "timeout_after_accept")
    w.send(a)
    w.standing.revoke(T, "p1", actor="person:owner", reason="revoked while in doubt")
    w.boundary.kill(T, actor="person:owner")
    assert w.boundary.reconcile(T, w.eid(a))["state"] == "confirmed"       # reading the provider is not an execution: a halt does not blind the reconcile
    assert len(w.backend.messages()) == 1


def test_the_audit_chain_detects_a_tampered_row(tmp_path):
    w = world(tmp_path)
    w.send(w.args("k-chain"))
    assert w.approvals.verify_audit()
    with w.approvals._db.tx() as c:
        c.execute("UPDATE audit SET code='tampered' WHERE seq=1")
    assert not w.approvals.verify_audit()
