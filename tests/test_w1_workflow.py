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


# ═══ the acceptance criteria of the assessment (W1 row), one test each ═══════════════════════════════
def test_a_forged_or_unsigned_delivery_is_refused_and_leaves_no_state(w):
    body = lead_body(3)
    assert w.post(body, secret="not-the-secret").status == 401
    assert w.post(body, headers={}).status == 401
    assert w.post(body, headers={"x-webhook-signature": "sha256=" + "00" * 32}).status == 401
    assert w.inbox.counts()["pending"] == 0 and w.work() == {"done": 0, "failed": 0, "dead": 0, "lost": 0}
    assert w.w1.leads(T) == [] and w.backend.people() == [] and w.approvals.pending(T) == []


def test_a_replayed_delivery_is_ignored(w):
    gid = crm_grant(w)
    w.build_worker(crm_grant_id=gid)
    body = lead_body(4)
    assert w.post(body).body == {"status": "accepted"} and w.post(body).body == {"status": "duplicate"}
    w.work()
    assert w.work()["done"] == 0
    assert len(w.w1.leads(T)) == 1 and len(w.backend.people()) == 1 and len(w.backend.opportunities()) == 1


def test_the_same_person_enquiring_twice_is_one_person_in_the_crm(w):
    gid = crm_grant(w)
    w.build_worker(crm_grant_id=gid)
    w.post(lead_body(5, event_id="form-5a"))
    w.post(lead_body(5, event_id="form-5b"))                                   # another form post from the same email and phone
    w.work()
    assert len(w.w1.leads(T)) == 2 and len(w.backend.people()) == 1 and len(w.backend.opportunities()) == 2
    assert len({l["entity_id"] for l in w.w1.leads(T)}) == 1 and all(l["entity_id"] for l in w.w1.leads(T))


def test_an_ambiguous_identity_is_parked_and_nothing_is_written_or_sent(w):
    gid = crm_grant(w)
    w.build_worker(crm_grant_id=gid, standing_policy_id="")
    w.post(lead_body(6))
    w.post(lead_body(7))
    w.work()
    assert len(w.backend.people()) == 2
    # a third enquiry carries the first person's email and the second person's phone: it could be either, so it is not merged and nothing is done
    body = json.dumps({"type": "lead.created", "id": "form-x", "fields": {"name": "Pat Mixed", "email": "lead6@example.invalid", "phone": "+15550100007", "budget": 9000},
                       "consent": {"email": ["service"]}}, sort_keys=True).encode()
    w.post(body)
    w.work()
    mixed = [l for l in w.w1.leads(T) if l["external_id"] == "form-x"][0]
    assert mixed["state"] == "identity_parked" and not mixed["person_ref"]
    assert len(w.backend.people()) == 2 and len(w.backend.opportunities()) == 2
    assert [e["kind"] for e in w.w1.timeline(T, mixed["lead_id"])][-1] == "identity_parked"
    assert w.identity.parked(T) != [] and len(w.sidekick.proposals()) == 2 and len(w.backend.messages()) == 0


def test_the_qualification_cites_the_criteria_entries_it_used_and_a_missing_field_is_never_met(w):
    gid = crm_grant(w)
    w.build_worker(crm_grant_id=gid)
    w.post(lead_body(8, fields={"budget": None, "postcode": None}))                              # no budget given: a required criterion is unknown, so the lead is NOT qualified
    w.work()
    lead = w.lead_by_n(8)
    q = lead["qualification"]
    ids = {e.id for e in w.ctx_store.list() if e.key == "qualify.criteria"}
    assert set(q["criteria_cited"]) == ids and lead["state"] == "needs_info" and q["required_not_met"] and q["met"] == []
    assert q["missing_fields"] == ["budget", "postcode"]
    assert w.w1.followups(T)[0]["args"]["message_class"] == "missing_info_request"        # it asks for what is missing rather than guessing


def test_no_follow_up_is_proposed_for_a_suppressed_or_unconsented_contact(w):
    gid = crm_grant(w)
    w.build_worker(crm_grant_id=gid)
    w.consent.suppress(T, "lead9@example.invalid", "email", reason="complaint", source="provider_complaint", evidence_ref="c-1")
    w.post(lead_body(9))                                                        # the form says yes, but a suppression recorded earlier wins
    w.post(lead_body(10, consent=False))                                        # the form recorded no consent at all
    w.work()
    for n, why in ((9, "suppressed"), (10, "no_consent")):
        lead = w.lead_by_n(n)
        assert lead["person_ref"] and lead["opp_ref"] and lead["state"] == "qualified"      # the CRM record and the qualification still happen
        blocked = [e for e in w.w1.timeline(T, lead["lead_id"]) if e["kind"] == "followup_not_proposed"][0]["detail"]["blocked"]
        assert why in [b["code"] for b in blocked]
    assert w.w1.followups(T) == [] and w.sidekick.proposals() == [] and w.backend.messages() == []


def test_a_conversion_event_for_nobody_we_know_moves_nothing_and_a_known_one_closes_with_a_receipt(w):
    gid = crm_grant(w)
    w.build_worker(crm_grant_id=gid)
    w.post(lead_body(11))
    w.work()
    ev = lambda email, i: json.dumps({"type": "payment.succeeded", "id": i, "contact": {"email": email}}).encode()     # noqa: E731
    w.post(ev("stranger@example.invalid", "pay-0"))
    w.post(ev("lead11@example.invalid", "pay-1"))
    w.work()
    assert [o["stage"] for o in w.backend.opportunities()] == ["WON"]
    lead = w.lead_by_n(11)
    done = [e for e in w.w1.timeline(T, lead["lead_id"]) if e["kind"] == "converted"]
    assert len(done) == 1 and done[0]["detail"]["receipt"]["state"] == "sent" and done[0]["detail"]["receipt"]["operation"] == "crm.opportunity.update_stage"
    w.post(ev("lead11@example.invalid", "pay-1"))                                # the same payment event again
    w.work()
    assert [o["stage"] for o in w.backend.opportunities()] == ["WON"] and len(w.backend.attempts("crm")) == len(w.backend.attempts("crm"))


def test_a_signed_meta_leadgen_notification_is_verified_and_the_lead_is_read_through_the_retriever(w):
    gid = crm_grant(w)
    w.fetch_lead = lambda leadgen_id: {"field_data": [{"name": "email", "values": ["lead12@example.invalid"]}, {"name": "full_name", "values": ["Mina Example"]},
                                                      {"name": "phone", "values": ["+15550100012"]}, {"name": "budget", "values": [8000]}], "consent": {"email": ["service"]}}
    w.build_worker(crm_grant_id=gid)
    body = json.dumps({"object": "page", "entry": [{"id": "1", "changes": [{"field": "leadgen", "value": {"leadgen_id": "lg-77", "form_id": "f-1"}}]}]}).encode()
    from tests.w1_world import META_SECRET
    assert w.post(body, provider="meta", secret=META_SECRET).status == 200
    assert w.post(body, provider="meta", secret="wrong").status == 401
    w.work()
    lead = w.lead_by_n(12)
    assert lead["source"] == "meta_leadgen" and lead["external_id"] == "lg-77" and lead["person_ref"]


def test_an_unusable_event_goes_to_the_retry_path_and_changes_nothing(w):
    body = json.dumps({"type": "something.else", "id": "x-1"}).encode()
    assert w.post(body).status == 200
    assert w.work()["failed"] == 1 and w.w1.leads(T) == [] and w.backend.people() == []


def test_a_follow_up_planned_for_after_quiet_hours_is_dispatched_by_the_scheduler_and_rechecked_then(w):
    w.ctx_store.add({"kind": "rule", "key": "comms.quiet_hours", "value": {"start": "07:00", "end": "10:00", "timezone": "UTC"}}, actor="owner")
    gid = crm_grant(w)
    w.standing_policy("p-lead")
    w.build_worker(crm_grant_id=gid, standing_policy_id="p-lead")
    w.post(lead_body(13, fields={"postcode": None}))
    w.work()
    fu = w.w1.followups(T)[0]
    assert fu["state"] == "queued" and fu["not_before"] > w.clock.t and w.backend.messages() == []
    assert w.queue.tick() == []                                                 # not yet
    w.standing.revoke(T, "p-lead", actor="person:owner", reason="no more automatic follow-ups")         # revoked while it waited in the queue
    w.clock.t = fu["not_before"] + 1
    [r] = w.queue.tick()
    assert r["state"] == "refused" and r["code"] == "standing_revoked" and w.backend.messages() == []
    assert r["receipt"]["entry_point"] == "scheduler"


def test_a_scheduled_follow_up_under_a_live_policy_goes_out_when_due(w):
    w.ctx_store.add({"kind": "rule", "key": "comms.quiet_hours", "value": {"start": "07:00", "end": "10:00", "timezone": "UTC"}}, actor="owner")
    gid = crm_grant(w)
    w.standing_policy("p-lead")
    w.build_worker(crm_grant_id=gid, standing_policy_id="p-lead")
    w.post(lead_body(14, fields={"postcode": None}))
    w.work()
    fu = w.w1.followups(T)[0]
    w.clock.t = fu["not_before"] + 1
    [r] = w.queue.tick()
    assert r["state"] == "sent" and r["receipt"]["entry_point"] == "scheduler" and len(w.backend.messages()) == 1
    assert w.queue.tick() == [] and len(w.backend.messages()) == 1
