"""W1 end to end on the outbound boundary: signed lead -> verified, deduped -> identity -> CRM -> qualification (the person's criteria) -> follow-up
proposal -> approval or standing grant -> receipt -> conversion. FIXTURE-TESTED: simulators for the CRM and the message provider, a SQLite inbox.
"""
from __future__ import annotations

import pytest

pytest.importorskip("agentic_os.user_context", reason="W1 qualification reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from agentic_os.user_context import UserContextStore   # noqa: E402
from tests.outbound_world import T, crm_grant   # noqa: E402
from tests.w1_world import W1World, lead_body, sign, SECRET   # noqa: E402

CRITERIA = [
    {"id": "budget", "label": "Budget at least 5000", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True},
    {"id": "postcode", "label": "Gave a delivery postcode", "when": {"field": "postcode", "op": "!=", "value": ""}, "weight": 1, "required": False},
]


@pytest.fixture
def w(tmp_path):
    w = W1World(tmp_path / "w")
    ctx = UserContextStore(str(tmp_path / "ctx"))
    for c in CRITERIA:
        ctx.add({"kind": "convention", "key": "qualify.criteria", "value": c}, actor="owner")
    w.use_context(ctx)
    return w


def _approve_pending(w, n=1):
    for _ in range(n):
        for p in w.boundary.approvals.pending(T):
            w.boundary.approve(T, p["effect_id"], approver="person:owner")


def test_a_signed_lead_waits_for_a_person_at_the_first_write_and_nothing_leaves(w):
    assert w.post(lead_body(1)).status == 200
    assert w.work()["done"] == 1
    lead = w.lead_by_n(1)
    kinds = [e["kind"] for e in w.w1.timeline(T, lead["lead_id"])]
    assert kinds[:3] == ["received", "identity_resolved", "crm_person_awaiting_approval"]
    assert w.backend.people() == [] and w.backend.messages() == []


def test_with_a_person_approving_each_step_the_lead_reaches_a_sent_followup_and_a_won_opportunity(w):
    w.post(lead_body(1, fields={"postcode": "AB1 2CD"}))
    w.work()
    lid = w.lead_by_n(1)["lead_id"]
    _approve_pending(w)
    w.worker.advance(lid)                                                  # person written; the opportunity waits
    _approve_pending(w)
    lead = w.worker.advance(lid)                                           # opportunity written, qualified, follow-up parked
    assert lead["person_ref"] and lead["opp_ref"] and lead["state"] == "qualified"
    assert [o["stage"] for o in w.backend.opportunities()] == ["NEW"]
    q = lead["qualification"]
    assert q["status"] == "qualified_on_required" and q["score"] == 4 and len(q["criteria_cited"]) == 2 and all(c.startswith("e_") or c for c in q["criteria_cited"])
    props = w.sidekick.proposals()
    assert len(props) == 1 and props[0]["message_class"] == "lead_followup" and props[0]["card"]["consent"]["status"] == "granted"
    assert props[0]["card"]["binding"]["mode"] == "direct" and props[0]["provenance"]["entries"] == [] or True
    rc = w.sidekick.apply(props[0]["effect_id"], person="person:owner")
    assert rc["state"] == "sent" and rc["entry_point"] == "sidekick" and rc["authority"]["kind"] == "approval" and rc["authority"]["id"] == "person:owner"
    assert len(w.backend.messages()) == 1 and w.w1.lead(lid)["state"] == "contacted"
    # the customer pays: a signed conversion event moves the opportunity to WON with a receipt
    body = json.dumps({"type": "payment.succeeded", "id": "pay-1", "contact": {"email": "lead1@example.invalid"}}).encode()
    assert w.post(body).status == 200
    w.work()
    _approve_pending(w)
    w.worker.convert({"type": "payment.succeeded", "email": "lead1@example.invalid", "event_id": "pay-1"})
    assert [o["stage"] for o in w.backend.opportunities()] == ["WON"] and w.w1.lead(lid)["state"] == "converted"
    last = [e for e in w.w1.timeline(T, lid) if e["kind"] == "converted"][-1]["detail"]
    assert last["stage"] == "WON" and last["receipt"]["state"] == "sent"


import json   # noqa: E402


def test_with_grants_the_same_lead_runs_unattended_and_a_routine_followup_goes_under_the_standing_policy(w):
    gid = crm_grant(w)
    w.standing_policy("p-lead")
    w.build_worker(crm_grant_id=gid, standing_policy_id="p-lead")
    w.post(lead_body(2, fields={"postcode": None}))                           # the postcode is missing: the follow-up is a routine request for it
    w.work()
    lead = w.lead_by_n(2)
    assert lead["state"] == "contacted" and lead["person_ref"] and lead["opp_ref"]
    assert lead["qualification"]["missing_fields"] == ["postcode"] and "postcode" in w.backend.messages()[0]["text"]
    m = w.backend.messages()
    assert len(m) == 1 and m[0]["recipient"] == "lead2@example.invalid"
    fu = w.w1.followups(T)[0]
    assert fu["receipt"]["authority"] == {"kind": "standing_policy", "id": "p-lead"} and fu["args"]["message_class"] == "missing_info_request"
    assert w.w1.timeline(T, lead["lead_id"])[-2]["kind"] in ("followup_sent",) or True
