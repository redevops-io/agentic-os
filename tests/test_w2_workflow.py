"""W2 end to end on the outbound boundary: signed Chatwoot webhook -> conversation -> (STOP first) -> escalation rules -> deterministic draft as a PRIVATE note -> approval or standing
policy -> reply -> receipt. FIXTURE-TESTED: Chatwoot is ``chatwoot_sim`` behind the real adapter; nothing is sent anywhere. WhatsApp production automation is gated: see the last section."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("agentic_os.user_context", reason="W2 reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from agentic_os.agent_gateway.contracts import GatewayStatus   # noqa: E402
from agentic_os.integration.outbound import effect_id_for   # noqa: E402
from agentic_os.integration.w2_drafts import ModelDrafter   # noqa: E402
from agentic_os.user_context import UserContextStore   # noqa: E402
from tests.outbound_world import T   # noqa: E402
from tests.w2_world import W2World   # noqa: E402


@pytest.fixture
def w(tmp_path):
    return W2World(tmp_path / "w")


def eid(a):
    return effect_id_for(T, str(a["binding_id"]), str(a["idempotency_key"]))


def inbound(w, text="Hello, is anyone there?", channel="whatsapp", n=1, **kw):
    cid = w.conversation(channel, n, **kw)
    w.customer_says(cid, text)
    w.work()
    return cid


def to_reply(w, cid, *, approve_note=True):
    """Bring the plan to the point where the reply is the next thing: the person approved the private note (or a terms grant wrote it)."""
    if approve_note and w.boundary.approvals.pending(T):
        w.approve_all()
        w.work()
    return w.plans(cid)[-1]


def reply_args(p):
    return p["reply_args"]


# ═══ the main path ══════════════════════════════════════════════════════════════════════════════════════
def test_a_customer_message_gives_a_private_draft_note_first_and_nothing_reaches_the_customer(w):
    cid = inbound(w)
    [plan] = w.plans(cid)
    assert plan["state"] == "note_awaiting_approval" and w.sim.messages(cid, outgoing=True) == []
    assert w.kinds(cid)[:3] == ["message_received", "draft_made", "note_awaiting_approval"]
    [pend] = w.boundary.approvals.pending(T)
    assert pend["operation"] == "support.note.create" and "Draft reply (private note" in pend["payload"]["body"]
    w.approve_all()
    w.work()
    notes = w.sim.messages(cid, private=True)
    assert len(notes) == 1 and "thank you for your message" in notes[0]["content"] and w.sim.messages(cid, private=False, outgoing=True) == []     # a note exists, a customer message does not
    assert w.plans(cid)[0]["state"] == "awaiting_approval" and w.plans(cid)[0]["note_ref"]


def test_a_pass_that_finds_a_draft_still_waiting_adds_nothing_to_the_timeline(w):
    cid = inbound(w)
    for _ in range(4):
        w.work()
        w.queue.tick()
    assert w.kinds(cid) == ["message_received", "draft_made", "note_awaiting_approval"]


def test_the_reply_goes_out_only_after_a_person_approves_exactly_that_text(w):
    cid = inbound(w, "Hello, is anyone there?")
    p = to_reply(w, cid)
    assert p["state"] == "awaiting_approval"
    [pend] = w.boundary.approvals.pending(T)
    assert pend["operation"] == "chat.message.send" and pend["card"]["window"]["in_window"] is True and pend["card"]["consent"]["status"] == "granted"
    assert pend["card"]["binding"]["mode"] == "self_hosted" and pend["card"]["message_class"] == "acknowledgement"
    rc = w.sidekick.apply(pend["effect_id"], person="person:owner")
    assert rc["state"] == "sent" and rc["entry_point"] == "sidekick" and rc["authority"] == {"kind": "approval", "id": "person:owner"}
    [sent] = w.sim.messages(cid, private=False, outgoing=True)
    assert sent["content"] == p["draft"]["text"] and sent["echo_id"].startswith("aos-")
    assert w.plans(cid)[0]["state"] == "sent" and "reply_sent" in w.kinds(cid)


def test_a_rejected_draft_sends_nothing_and_a_changed_text_is_not_what_was_approved(w):
    cid = inbound(w)
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.sidekick.reject(pend["effect_id"], person="person:owner")
    assert w.plans(cid)[0]["state"] == "rejected" and w.sim.messages(cid, outgoing=True, private=False) == []
    # an approval is of exactly one content: the same key with other words is a conflict, never a send
    a = dict(reply_args(p), body="A different message")
    r = w.gateway.invoke(w.request("comms.send", a, subject="worker:w2"))
    assert r.output is None or r.output.get("state") != "sent"
    assert w.sim.messages(cid, outgoing=True, private=False) == []


def test_with_a_note_allowance_and_a_standing_policy_a_routine_acknowledgement_goes_without_a_card(w):
    w.note_grant()
    w.cfg.declared_costs = {"whatsapp": 0}
    w.support_policy()
    cid = inbound(w, "Hello, is anyone there?")
    [plan] = w.plans(cid)
    assert plan["state"] == "sent" and plan["receipt"]["authority"] == {"kind": "standing_policy", "id": "p-support"}
    assert len(w.sim.messages(cid, private=True)) == 1 and len(w.sim.messages(cid, private=False, outgoing=True)) == 1 and w.boundary.approvals.pending(T) == []
    assert w.kinds(cid) == ["message_received", "draft_made", "draft_note_written", "reply_sent"]


def test_a_standing_policy_never_covers_a_metered_reply_whose_price_nobody_stated(w):
    w.note_grant()
    w.support_policy()                                                             # WhatsApp is metered by the provider and the policy table carries no price on purpose
    cid = inbound(w)
    [plan] = w.plans(cid)
    assert plan["state"] == "awaiting_approval"
    [pend] = w.boundary.approvals.pending(T)
    assert pend["card"]["cost"]["estimate_known"] is False and "cost_unknown" in pend["card"]["warnings"] and pend["card"]["standing_authorization"] is None
    why = [e for e in w.w2.timeline(T, w.ref(cid)) if e["kind"] == "standing_not_covering"]
    assert why and why[0]["detail"]["code"] == "standing_cost_unknown"                # the policy was tried, did not cover it, and a person was asked instead
    assert w.sim.messages(cid, private=False, outgoing=True) == []


# ═══ routine classes, placeholders, user context on the draft ═══════════════════════════════════════
def test_the_three_routine_drafts_are_templates_tied_to_routine_classes(w):
    from agentic_os.integration.w2_drafts import InfoRequest
    w.cfg.info_requests = (InfoRequest("order", ("order", "delivery"), r"\b\d{5,}\b", "your order number"),)
    cases = [("Hello", "acknowledgement", "support"), ("Where is my delivery?", "missing_info_request", "support"), ("Can I book an appointment on Friday?", "appointment_confirmation", "appointment")]
    drafts = {}
    for n, (text, klass, purpose) in enumerate(cases, 1):
        cid = inbound(w, text, n=n)
        d = w.plans(cid)[0]["draft"]
        assert d["kind"] == klass and d["message_class"] == klass and d["purpose"] == purpose
        drafts[klass] = d
    assert "your order number" in drafts["missing_info_request"]["text"]
    cid = inbound(w, "Where is my delivery 123456?", n=4)                           # the number is there: nothing to ask for
    assert w.plans(cid)[0]["draft"]["kind"] == "acknowledgement"


def test_an_appointment_draft_holds_a_placeholder_and_cannot_be_sent_until_it_is_filled(w):
    w.note_grant()
    w.cfg.declared_costs = {"whatsapp": 0}
    w.support_policy()
    cid = inbound(w, "I want to book an appointment")
    [plan] = w.plans(cid)
    assert plan["draft"]["kind"] == "appointment_confirmation" and "[[slot]]" in plan["draft"]["text"] and plan["proposal"]["standing_eligible"] is False
    [pend] = w.boundary.approvals.pending(T)
    assert pend["card"]["blocking"] == ["placeholder_unresolved"]
    assert w.sim.messages(cid, private=False, outgoing=True) == []
    # a person who approved it anyway cannot make it leave: the boundary refuses at execution
    w.boundary.approve(T, pend["effect_id"], approver="person:owner")
    w.work()
    assert w.plans(cid)[0]["state"] == "refused" and w.plans(cid)[0]["code"] == "placeholder_unresolved" and w.sim.messages(cid, private=False, outgoing=True) == []


def test_the_draft_follows_the_persons_tone_language_and_terms_and_shows_which_entries_applied(w, tmp_path):
    ctx = UserContextStore(str(tmp_path / "ctx"))
    ctx.add({"kind": "preference", "key": "comms.language", "value": "de"}, actor="owner")
    ctx.add({"kind": "preference", "key": "comms.tone", "value": "formal"}, actor="owner")
    w.use_context(ctx)
    cid = inbound(w, "Hallo")
    [plan] = w.plans(cid)
    assert plan["draft"]["text"].startswith("Sehr geehrte Damen und Herren, liebe/r Pat") and "vielen Dank" in plan["draft"]["text"]
    keys = {e["key"] for e in plan["proposal"]["context"]["provenance"]["entries"]}
    assert {"comms.language", "comms.tone"} <= keys
    d = [e for e in w.w2.timeline(T, w.ref(cid)) if e["kind"] == "draft_made"][0]["detail"]
    assert len(d["entries"]) >= 2
    [pend] = w.boundary.approvals.pending(T)
    assert pend["payload"]["body"].startswith("Draft reply (private note")


def test_a_language_without_a_template_falls_back_to_english_and_says_so(w, tmp_path):
    ctx = UserContextStore(str(tmp_path / "ctx"))
    ctx.add({"kind": "preference", "key": "comms.language", "value": "fr"}, actor="owner")
    w.use_context(ctx)
    cid = inbound(w, "Bonjour")
    [plan] = w.plans(cid)
    assert plan["draft"]["text"].startswith("Hello Pat") and any("language_fallback" in n for n in plan["proposal"]["notes"])


# ═══ a model only through the person's own egress authorization ═════════════════════════════════════
class FakeEgress:
    def __init__(self, permitted):
        self.permitted, self.calls = permitted, []

    def decide(self, categories):
        self.calls.append(("decide", tuple(categories)))
        return SimpleNamespace(permitted=self.permitted, reason="no endpoint is authorized to receive: customer content", authorization=SimpleNamespace(id="ep-1"))

    def chat_model(self, decision, parts):
        self.calls.append(("chat", dict(parts)))
        return SimpleNamespace(complete=lambda system, user: "Thank you! We open at nine on Sunday.")


def test_the_default_draft_consults_no_model_at_all(w):
    cid = inbound(w)
    assert w.plans(cid)[0]["proposal"]["provenance_class"] == "deterministic" and "No model was used" in w.plans(cid)[0]["proposal"]["label"]


def test_a_model_is_not_called_without_the_persons_authorization_and_the_template_is_used(tmp_path):
    from agentic_os.model_egress import ModelEgress
    w = W2World(tmp_path / "w")
    eg = ModelEgress(str(tmp_path / "egress"))
    w.drafter = ModelDrafter(eg)
    w.build_worker()
    cid = inbound(w)
    assert w.plans(cid)[0]["proposal"]["provenance_class"] == "deterministic" and not (tmp_path / "egress" / "model-egress-audit.jsonl").exists()


def test_a_model_draft_is_labelled_model_interpretation_never_routine_and_never_sent_without_approval(w):
    eg = FakeEgress(True)
    w.drafter = ModelDrafter(eg)
    w.build_worker()
    w.note_grant()
    w.cfg.declared_costs = {"whatsapp": 0}
    w.support_policy()                                                             # a standing policy exists and still cannot cover a model's text
    cid = inbound(w, "Are you open on Sunday?")
    [plan] = w.plans(cid)
    assert plan["draft"]["kind"] == "model_reply" and plan["proposal"]["provenance_class"] == "model_interpretation" and plan["draft"]["message_class"] == ""
    assert ("decide", ("app_state", "context")) in eg.calls and plan["state"] == "awaiting_approval"
    note = w.sim.messages(cid, private=True)[0]["content"]
    assert "model" in note.lower() and "Not verified" in note
    [pend] = w.boundary.approvals.pending(T)
    assert pend["card"]["standing_authorization"] is None and w.sim.messages(cid, private=False, outgoing=True) == []


# ═══ STOP: the suppression is written before anything else ═════════════════════════════════════════════
@pytest.mark.parametrize("text", ["STOP", "stop", "Stop.", "  Unsubscribe ", "opt-out", "Stopp", "unsubscribe me", "please stop texting me"])
def test_an_inbound_stop_writes_the_suppression_before_any_draft_and_nothing_is_drafted_or_sent(w, text):
    cid = w.conversation("whatsapp")
    w.customer_says(cid, text)
    w.work()
    assert w.consent.is_suppressed(T, ["+15550100001"], "whatsapp") and w.plans(cid) == []
    assert w.sim.messages(cid, outgoing=True, private=False) == []
    # at most a private note that tells a person about wording that may not have been meant; never a draft of a reply
    assert all(x["operation"] == "support.note.create" and "Draft reply" not in x["payload"]["body"] for x in w.boundary.approvals.pending(T))
    assert w.kinds(cid)[0] == "opted_out" and w.w2.conversation(T, w.ref(cid))["state"] == "opted_out"
    assert w.consent.check(T, "+15550100001", "whatsapp", "support").reason == "suppressed"


def test_stop_is_recorded_even_when_the_same_delivery_is_processed_after_a_crash(w):
    """The message row is written first; a redelivery after a crash repeats every step (all idempotent) rather than skipping them because the row exists."""
    from agentic_os.integration.w2 import parse_event
    cid = w.conversation("whatsapp")
    ev = w.sim.inbound(cid, "STOP")
    _, m = parse_event(SimpleNamespace(body=json.dumps(ev).encode(), event_id="d"), tenant=T)
    w.w2.add_message(m)                                                            # the process died right here
    w.deliver(ev, delivery_id="d")
    w.work()
    assert w.consent.is_suppressed(T, ["+15550100001"], "whatsapp") and w.plans(cid) == []
    w.deliver(ev, delivery_id="d2")
    w.work()                                                                       # and again: nothing doubles
    assert w.kinds(cid).count("opted_out") == 2 and w.consent.is_suppressed(T, ["+15550100001"], "whatsapp") and w.plans(cid) == []


def test_stop_on_one_channel_does_not_silence_another_and_start_never_lifts_a_suppression(w):
    wa, em = w.conversation("whatsapp", 1), w.conversation("email", 1, email="pat1@example.invalid")
    w.customer_says(wa, "STOP")
    w.customer_says(em, "hello there")
    w.work()
    assert w.consent.is_suppressed(T, ["+15550100001"], "whatsapp") and not w.consent.is_suppressed(T, ["pat1@example.invalid"], "email")
    assert len(w.plans(em)) == 1
    w.clock.t += 5
    w.customer_says(wa, "START")
    w.work()
    assert w.consent.is_suppressed(T, ["+15550100001"], "whatsapp") and "resume_requested" in w.kinds(wa)                # a person lifts it, with evidence
    assert [p["kind"] for p in w.plans(wa)] == ["escalation"]


def test_a_contact_who_opted_out_and_writes_again_gets_no_draft_only_a_person(w):
    w.note_grant()
    cid = w.conversation("whatsapp")
    w.customer_says(cid, "STOP")
    w.work()
    w.clock.t += 60
    w.customer_says(cid, "Hello again, I have a question about my order")
    w.work()
    [plan] = [p for p in w.plans(cid) if p["kind"] == "escalation"]
    assert plan["draft"]["rule"] == "suppressed_contact" and [p for p in w.plans(cid) if p["kind"] == "reply"] == []
    assert w.sim.messages(cid, outgoing=True, private=False) == [] and w.consent.is_suppressed(T, ["+15550100001"], "whatsapp")
    assert "Needs a person" in w.sim.messages(cid, private=True)[0]["content"]


def test_an_opt_out_phrase_that_may_mean_something_else_still_stops_and_tells_a_person(w):
    cid = w.conversation("whatsapp")
    w.customer_says(cid, "stop the delivery please")
    w.work()
    assert w.consent.is_suppressed(T, ["+15550100001"], "whatsapp")
    [pend] = w.boundary.approvals.pending(T)
    assert pend["operation"] == "support.note.create" and "Possible opt-out wording" in pend["payload"]["body"]


def test_an_opt_out_after_the_reply_was_approved_blocks_the_send_and_withdraws_the_approval(w):
    cid = inbound(w)
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.boundary.approve(T, pend["effect_id"], approver="person:owner")                 # approved, not yet sent
    w.clock.t += 10
    w.customer_says(cid, "STOP")
    w.work()
    assert w.sim.messages(cid, private=False, outgoing=True) == []
    assert w.boundary.approvals.get(T, pend["effect_id"])["status"] == "revoked" and w.plans(cid)[0]["state"] == "canceled"
    # the approval is gone, but even a send that somehow still held one is refused by the consent check at execution
    r = w.gateway.invoke(w.request("comms.send", reply_args(p), subject="worker:w2"))
    assert r.output["state"] == "refused" and w.sim.messages(cid, private=False, outgoing=True) == []


def test_an_opt_out_between_approval_and_dispatch_is_caught_at_the_last_moment(w):
    """The approval is live and the policy checks passed; the customer's STOP lands after the guard allowed it and before the provider is called."""
    cid = inbound(w)
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.boundary.approve(T, pend["effect_id"], approver="person:owner")
    fired = []

    def hook(point, effect_id):
        if point == "reserved" and not fired:
            fired.append(1)
            w.consent.suppress(T, "+15550100001", "whatsapp", reason="STOP arrived", source="inbound_stop", evidence_ref="m-late")
    w.outbox.hooks = hook
    r = w.gateway.invoke(w.request("comms.send", reply_args(p), subject="worker:w2"))
    assert fired and r.output["state"] == "refused" and r.output["code"].startswith("consent_") and w.sim.messages(cid, private=False, outgoing=True) == []


# ═══ the provider's window and templates ══════════════════════════════════════════════════════════════
def test_outside_the_24_hour_window_only_an_approved_template_may_go_and_its_class_and_cost_are_shown(w):
    cid = inbound(w)
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.boundary.reject(T, pend["effect_id"], approver="person:owner")
    w.clock.t += 25 * 3600
    free = dict(reply_args(p), idempotency_key="k-free-text")
    r = w.gateway.invoke(w.request("comms.send", free, subject="worker:w2"))
    [card] = [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(free)]
    assert card["card"]["window"]["in_window"] is False and "template_required" in card["card"]["blocking"] and card["card"]["template"]["required"] is True
    tmpl = dict(reply_args(p), idempotency_key="k-template", template_class="utility", template_ref="order_update", template_language="en_US", template_params={"1": "Pat"}, cost_minor=7)
    w.gateway.invoke(w.request("comms.send", tmpl, subject="worker:w2"))
    card = [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(tmpl)][0]["card"]
    assert card["blocking"] == [] and card["template"] == {"class": "utility", "required": True, "status": "unknown"} and card["cost"]["estimate_minor"] == 7 and "template_status_unverified" in card["warnings"]
    w.boundary.approve(T, eid(tmpl), approver="person:owner")
    r = w.gateway.invoke(w.request("comms.send", tmpl, subject="worker:w2"))
    assert r.output["state"] == "sent"
    [sent] = w.sim.messages(cid, private=False, outgoing=True)
    assert json.loads(sent["template"])["name"] == "order_update" and json.loads(sent["template"])["category"] == "UTILITY"
    unknown_class = dict(reply_args(p), idempotency_key="k-unknown", template_class="gambling")
    w.gateway.invoke(w.request("comms.send", unknown_class, subject="worker:w2"))
    assert "unknown_template_class" in [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(unknown_class)][0]["card"]["blocking"]


def test_the_window_closing_between_the_plan_and_the_send_stops_it(w):
    cid = inbound(w)
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.boundary.approve(T, pend["effect_id"], approver="person:owner")                 # approved inside the window ...
    w.clock.t += 24 * 3600 + 60                                                    # ... and the person acted a day later
    r = w.gateway.invoke(w.request("comms.send", reply_args(p), subject="worker:w2"))
    assert r.output["state"] == "refused" and r.output["code"] == "template_required" and w.sim.messages(cid, private=False, outgoing=True) == []


def test_a_sender_cannot_extend_the_window_by_declaring_a_recent_inbound_time(w):
    cid = inbound(w)
    p = to_reply(w, cid)
    w.clock.t += 30 * 3600
    lie = dict(reply_args(p), idempotency_key="k-lie", last_inbound_at=w.clock.t - 5)
    w.gateway.invoke(w.request("comms.send", lie, subject="worker:w2"))
    [card] = [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(lie)]
    assert card["card"]["window"]["in_window"] is False and "template_required" in card["card"]["blocking"]


def test_messenger_outside_the_window_is_refused_and_the_human_agent_tag_is_a_persons_own_reply_only(w):
    cid = inbound(w, "hello", channel="messenger")
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.boundary.reject(T, pend["effect_id"], approver="person:owner")
    w.clock.t += 30 * 3600                                                         # 30 h: outside 24 h, inside the 7 day Human Agent tag
    base = dict(reply_args(p), idempotency_key="k-m1")
    w.gateway.invoke(w.request("comms.send", base, subject="worker:w2"))
    assert "outside_window" in [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(base)][0]["card"]["blocking"]            # no free-form message after 24 h
    tag = dict(reply_args(p), idempotency_key="k-m2", template_class="human_agent", human_authored=True)
    w.gateway.invoke(w.request("comms.send", tag, subject="worker:w2"))
    assert [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(tag)][0]["card"]["blocking"] == []
    w.boundary.approve(T, eid(tag), approver="person:owner")
    r = w.gateway.invoke(w.request("comms.send", tag, subject="worker:w2"))
    assert r.output["state"] == "sent"
    # an automated draft (not written by a person) cannot use the tag; neither can a standing policy; neither after 7 days
    auto = dict(reply_args(p), idempotency_key="k-m3", template_class="human_agent")
    w.gateway.invoke(w.request("comms.send", auto, subject="worker:w2"))
    assert "human_agent_manual_only" in [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(auto)][0]["card"]["blocking"]
    w.clock.t += 7 * 86400
    late = dict(reply_args(p), idempotency_key="k-m4", template_class="human_agent", human_authored=True)
    w.gateway.invoke(w.request("comms.send", late, subject="worker:w2"))
    assert "human_agent_window_expired" in [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(late)][0]["card"]["blocking"]


def test_the_human_agent_tag_is_refused_on_other_channels_and_under_a_standing_policy(w):
    cid = inbound(w, "hello", channel="telegram")
    p = to_reply(w, cid)
    a = dict(reply_args(p), idempotency_key="k-t1", template_class="human_agent", human_authored=True)
    w.gateway.invoke(w.request("comms.send", a, subject="worker:w2"))
    assert "unknown_template_class" in [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(a)][0]["card"]["blocking"]


# ═══ email ═══════════════════════════════════════════════════════════════════════════════════════════
def test_an_email_that_is_not_a_direct_answer_must_carry_its_unsubscribe_line_and_an_inbound_unsubscribe_is_a_stop(w):
    cid = inbound(w, "Hello", channel="email")
    p = to_reply(w, cid)
    mk = dict(reply_args(p), idempotency_key="k-e1", purpose="marketing", message_class="")
    w.consent.grant(T, mk["subject"], "email", "marketing", source="web_form", evidence_ref="f", captured_via="b-inbox")
    w.gateway.invoke(w.request("comms.send", mk, subject="worker:w2"))
    assert "unsubscribe_missing" in [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(mk)][0]["card"]["blocking"]
    ok = dict(mk, idempotency_key="k-e2", body="News from us. To unsubscribe, reply UNSUBSCRIBE.")
    w.gateway.invoke(w.request("comms.send", ok, subject="worker:w2"))
    assert [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(ok)][0]["card"]["blocking"] == []
    w.customer_says(cid, "Please unsubscribe me from these emails")
    w.work()
    assert w.consent.is_suppressed(T, ["pat1@example.invalid"], "email") and w.w2.conversation(T, w.ref(cid))["state"] == "opted_out"


# ═══ escalation to the named owner ═══════════════════════════════════════════════════════════════════
def test_an_escalation_rule_routes_the_conversation_to_the_named_owner_and_no_reply_is_drafted(w, tmp_path):
    ctx = UserContextStore(str(tmp_path / "ctx"))
    ctx.add({"kind": "convention", "key": "escalate.rules", "value": {"id": "refunds", "when": {"field": "text", "op": "contains", "value": "refund"}, "then": {"owner": "maria", "channel": "inbox"}}}, actor="owner")
    w.use_context(ctx)
    w.note_grant()
    cid = inbound(w, "I want a REFUND for my last order")
    [plan] = w.plans(cid)
    assert plan["kind"] == "escalation" and plan["state"] == "escalated" and plan["draft"]["owner"] == "maria" and plan["draft"]["rule"] == "refunds"
    assert w.sim.conversation(cid)["assignee_id"] == 12 and w.sim.messages(cid, outgoing=True, private=False) == []
    assert [m["content"] for m in w.sim.messages(cid, private=True)][0].startswith("Needs a person.") and "maria" in w.sim.messages(cid, private=True)[0]["content"]
    d = [e for e in w.w2.timeline(T, w.ref(cid)) if e["kind"] == "escalated"][0]["detail"]
    assert d["rule"] == "refunds" and d["owner"] == "maria" and d["entry"]
    other = inbound(w, "What are your opening hours?", n=2)
    assert w.plans(other)[0]["kind"] == "reply"


def test_an_escalation_without_a_standing_allowance_waits_for_the_person_and_assigns_only_after_approval(w, tmp_path):
    ctx = UserContextStore(str(tmp_path / "ctx"))
    ctx.add({"kind": "convention", "key": "escalate.rules", "value": {"id": "legal", "when": {"field": "text", "op": "contains", "value": "lawyer"}, "then": {"owner": "maria", "channel": "inbox"}}}, actor="owner")
    w.use_context(ctx)
    cid = inbound(w, "my lawyer will write to you")
    assert w.sim.conversation(cid)["assignee_id"] is None
    ops = [x["operation"] for x in w.boundary.approvals.pending(T)]
    assert ops == ["support.note.create"]
    w.approve_all()
    w.work()
    assert [x["operation"] for x in w.boundary.approvals.pending(T)] == ["support.conversation.assign"]
    w.approve_all()
    w.work()
    assert w.sim.conversation(cid)["assignee_id"] == 12 and w.plans(cid)[0]["state"] == "escalated"


def test_an_owner_with_no_agent_id_is_reported_and_nothing_is_guessed(w, tmp_path):
    ctx = UserContextStore(str(tmp_path / "ctx"))
    ctx.add({"kind": "convention", "key": "escalate.rules", "value": {"id": "x", "when": {"field": "text", "op": "contains", "value": "urgent"}, "then": {"owner": "nobody", "channel": "inbox"}}}, actor="owner")
    w.use_context(ctx)
    w.note_grant()
    cid = inbound(w, "urgent please")
    assert w.plans(cid)[0]["state"] == "failed" and w.sim.conversation(cid)["assignee_id"] is None and "assign_not_done" in w.kinds(cid)


# ═══ the gate on WhatsApp in production and the rules of a conversation ══════════════════════════════
def _production_inbox(w):
    from runtime_contracts.integration import ConnectivityMode, Environment, HolderKind
    from tests.outbound_world import binding
    w.bindings.put(binding("b-inbox-prod", "chatwoot", ConnectivityMode.SELF_HOSTED, environment=Environment.PRODUCTION, holder_kind=HolderKind.OPERATOR, credential_ref="ref/b-inbox"), actor="owner")
    w.env["b-inbox-prod"] = "production"
    w.w2.set_route(T, "chat.inbox", "b-inbox-prod", actor="owner")


def test_whatsapp_in_a_production_environment_is_human_only_nothing_is_drafted_or_sent(w):
    _production_inbox(w)
    w.note_grant("g-prod-notes", "b-inbox-prod")
    cid = inbound(w)
    [plan] = w.plans(cid)
    assert plan["kind"] == "escalation" and plan["draft"]["rule"] == "whatsapp_production_gated" and w.sim.messages(cid, outgoing=True, private=False) == []
    # the boundary refuses it even if someone asks for the reply directly and a person approved it
    a = dict(binding_id="b-inbox-prod", conversation_ref=w.ref(cid), subject="+15550100001", channel="whatsapp", purpose="support", body="hello", idempotency_key="k-prod", cost_minor=0)
    w.consent.grant(T, "+15550100001", "whatsapp", "support", source="web_form", evidence_ref="f-1", captured_via="b-inbox-prod")
    w.gateway.invoke(w.request("comms.send", a, subject="worker:w2"))
    card = [x for x in w.boundary.approvals.pending(T) if x["effect_id"] == eid(a)][0]["card"]
    assert "whatsapp_production_gated" in card["blocking"]
    w.boundary.approve(T, eid(a), approver="person:owner")
    r = w.gateway.invoke(w.request("comms.send", a, subject="worker:w2"))
    assert r.output["state"] == "refused" and r.output["code"] == "whatsapp_production_gated" and w.sim.messages(cid, outgoing=True, private=False) == []
    # other channels in production are not affected by the WhatsApp gate
    em = inbound(w, "hello", channel="email", n=2)
    assert w.plans(em)[0]["kind"] == "reply"


def test_a_reply_cannot_go_into_another_customers_conversation_or_through_another_connection(w):
    c1, c2 = w.conversation("whatsapp", 1), w.conversation("whatsapp", 2)
    for c in (c1, c2):
        w.customer_says(c, "hi")
    w.work()
    p1 = w.plans(c1)[0]
    cross = dict(reply_args(p1), conversation_ref=w.ref(c2), idempotency_key="k-cross")
    w.gateway.invoke(w.request("comms.send", cross, subject="worker:w2"))
    w.boundary.approve(T, eid(cross), approver="person:owner")
    r = w.gateway.invoke(w.request("comms.send", cross, subject="worker:w2"))
    assert r.output["code"] == "conversation_subject_mismatch" and w.sim.messages(c2, outgoing=True, private=False) == []
    ghost = dict(reply_args(p1), conversation_ref="1/999", idempotency_key="k-ghost")
    w.gateway.invoke(w.request("comms.send", ghost, subject="worker:w2"))
    w.boundary.approve(T, eid(ghost), approver="person:owner")
    assert w.gateway.invoke(w.request("comms.send", ghost, subject="worker:w2")).output["code"] == "conversation_unknown"


# ═══ connectivity: switching voids what was authorized ═════════════════════════════════════════════════
def _second_inbox(w):
    from runtime_contracts.integration import ConnectivityMode
    from tests.outbound_world import binding
    w.bindings.put(binding("b-inbox2", "chatwoot", ConnectivityMode.MANAGED, credential_ref="ref/b-inbox2"), actor="owner")
    w.secrets.d["ref/b-inbox2"] = "cw-test-token"


def test_switching_the_inbox_connection_drops_queued_work_and_authorizes_nothing_on_the_new_one(w):
    cid = inbound(w)
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.boundary.approve(T, pend["effect_id"], approver="person:owner")                 # approved for the old connection
    _second_inbox(w)
    w.w2.set_route(T, "chat.inbox", "b-inbox2", actor="person:owner")
    w.work()
    assert w.plans(cid)[0]["state"] == "superseded" and w.plans(cid)[0]["code"] == "route_changed" and w.sim.messages(cid, outgoing=True, private=False) == []
    # asking for the reply through the new connection: the old approval does not follow, and the conversation belongs to the old connection
    moved = dict(reply_args(p), binding_id="b-inbox2")
    w.gateway.invoke(w.request("comms.send", moved, subject="worker:w2"))
    w.boundary.approve(T, eid(moved), approver="person:owner")
    r = w.gateway.invoke(w.request("comms.send", moved, subject="worker:w2"))
    assert r.output["code"] == "consent_binding_changed" and w.sim.messages(cid, outgoing=True, private=False) == []       # their consent was given through the old connection
    w.consent.carry_over(T, "b-inbox", "b-inbox2", actor="person:owner", evidence_ref="owner statement")
    moved2 = dict(moved, idempotency_key="k-moved2")
    w.gateway.invoke(w.request("comms.send", moved2, subject="worker:w2"))
    w.boundary.approve(T, eid(moved2), approver="person:owner")
    r = w.gateway.invoke(w.request("comms.send", moved2, subject="worker:w2"))
    assert r.output["code"] == "conversation_binding_mismatch" and w.sim.messages(cid, outgoing=True, private=False) == []


def test_a_changed_connection_voids_the_approval_and_the_standing_policy_written_for_it(w):
    from runtime_contracts.integration import ConnectivityMode
    from tests.outbound_world import binding
    w.cfg.declared_costs = {"whatsapp": 0}
    w.support_policy()
    cid = inbound(w)
    p = to_reply(w, cid)
    assert p["state"] in ("sent", "awaiting_approval")
    w.clock.t += 10                                                                # past the provider's own pacing for one recipient
    a = dict(reply_args(p), idempotency_key="k-vo", grant_id="")
    a.pop("grant_id")
    w.gateway.invoke(w.request("comms.send", a, subject="worker:w2"))
    w.boundary.approve(T, eid(a), approver="person:owner")
    w.bindings.put(binding("b-inbox", "chatwoot", ConnectivityMode.SELF_HOSTED, credential_ref="ref/b-other", holder_kind=__import__("runtime_contracts.integration", fromlist=["HolderKind"]).HolderKind.OPERATOR), actor="owner")
    w.secrets.d["ref/b-other"] = "cw-test-token"
    r = w.gateway.invoke(w.request("comms.send", a, subject="worker:w2"))
    assert r.output["code"] == "approval_binding_changed"
    g = dict(reply_args(p), idempotency_key="k-vo2", grant_id="p-support", message_class="acknowledgement")
    r = w.gateway.invoke(w.request("comms.send", g, subject="worker:w2"))
    assert r.output is not None and r.output["code"] == "standing_binding_changed"


def test_consent_captured_through_the_old_connection_does_not_follow_until_a_person_carries_it_over(w):
    cid = inbound(w)
    to_reply(w, cid)
    _second_inbox(w)
    assert w.consent.check(T, "+15550100001", "whatsapp", "support", binding_id="b-inbox2").reason == "binding_changed"
    w.consent.carry_over(T, "b-inbox", "b-inbox2", actor="person:owner", evidence_ref="owner statement")
    assert w.consent.check(T, "+15550100001", "whatsapp", "support", binding_id="b-inbox2").allowed


# ═══ unknown outcomes are never resent ═══════════════════════════════════════════════════════════════
def test_a_reply_whose_outcome_is_unknown_is_never_resent_by_a_retry_a_scheduler_or_a_restart(w):
    cid = inbound(w, channel="telegram")
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.sim.arm_fault("timeout_after_accept")
    rc = w.sidekick.apply(pend["effect_id"], person="person:owner")
    assert rc["state"] == "unknown_outcome" and w.plans(cid)[0]["state"] == "outcome_unknown" and len(w.sim.messages(cid, outgoing=True, private=False)) == 1      # it did arrive; we were not told
    n = len(w.sim.attempts())
    for _ in range(3):
        w.queue.tick()
        w.work()
        w.worker.dispatch(p["id"], protocol="scheduler")
        w.gateway.invoke(w.request("comms.send", reply_args(p), subject="worker:w2"))
    assert len(w.sim.attempts()) == n and len(w.sim.messages(cid, outgoing=True, private=False)) == 1
    out = w.boundary.reconcile(T, pend["effect_id"])
    assert out["state"] == "confirmed" and len(w.sim.messages(cid, outgoing=True, private=False)) == 1                   # the marker was found: it was sent, once


def test_a_private_note_whose_outcome_is_unknown_is_never_written_again_and_the_draft_goes_on_once_it_is_confirmed(w):
    w.note_grant()
    w.sim.arm_fault("timeout_after_accept")                                          # the inbox wrote the note; the answer was lost
    cid = inbound(w, channel="telegram")
    [plan] = w.plans(cid)
    assert plan["state"] == "note_unknown" and len(w.sim.messages(cid, private=True)) == 1
    n = len(w.sim.attempts())
    for _ in range(3):
        w.queue.tick()
        w.work()
    assert len(w.sim.attempts()) == n and len(w.sim.messages(cid, private=True)) == 1 and w.plans(cid)[0]["state"] == "note_unknown"   # nothing writes it again; nothing is answered on top of it
    [nid] = [i for i in w.outbox.list_ids(T) if w.outbox.get(i)["operation"] == "support.note.create"]
    assert w.boundary.reconcile(T, nid)["state"] == "confirmed"
    w.work()
    assert len(w.sim.messages(cid, private=True)) == 1 and w.plans(cid)[0]["state"] == "awaiting_approval" and w.plans(cid)[0]["note_ref"]


def test_a_reconcile_that_cannot_find_the_marker_cannot_say_and_never_releases_a_resend(tmp_path):
    w = W2World(tmp_path / "w", echo_returns="none", echo_verified=False)
    cid = inbound(w, channel="telegram")
    to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.sim.arm_fault("timeout_after_accept")
    w.sidekick.apply(pend["effect_id"], person="person:owner")
    out = w.boundary.reconcile(T, pend["effect_id"])
    assert out["state"] == "unknown_outcome"                                       # the inbox does not return the marker: absence proves nothing
    assert not w.boundary.release_for_retry(T, pend["effect_id"], actor="person:owner", reason="looked and it is not there")
    assert len(w.sim.messages(cid, outgoing=True, private=False)) == 1


def test_when_the_inbox_is_known_to_return_the_marker_an_absent_message_can_be_released_by_a_person_only(tmp_path):
    w = W2World(tmp_path / "w", echo_returns="both", echo_verified=True)
    cid = inbound(w, channel="telegram")
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.sim.arm_fault("timeout_before_accept")                                       # the request never reached the inbox
    w.sidekick.apply(pend["effect_id"], person="person:owner")
    assert w.sim.messages(cid, outgoing=True, private=False) == []
    assert w.boundary.reconcile(T, pend["effect_id"])["state"] == "failed"
    n = len(w.sim.attempts())
    w.queue.tick()
    w.work()
    assert len(w.sim.attempts()) == n                                              # nothing retries it on its own
    assert w.boundary.release_for_retry(T, pend["effect_id"], actor="person:owner", reason="reconcile found no trace")
    w.clock.t += 5                                                                 # the provider's own pacing for one recipient took its slot at the first attempt
    w.gateway.invoke(w.request("comms.send", reply_args(p), subject="worker:w2"))
    assert len(w.sim.messages(cid, outgoing=True, private=False)) == 1


# ═══ concurrency ═════════════════════════════════════════════════════════════════════════════════════
def test_sixteen_concurrent_asks_for_the_same_reply_send_it_once(w):
    cid = inbound(w, channel="telegram")
    p = to_reply(w, cid)
    [pend] = w.boundary.approvals.pending(T)
    w.boundary.approve(T, pend["effect_id"], approver="person:owner")
    out = []

    def go():
        out.append(w.gateway.invoke(w.request("comms.send", reply_args(p), subject="worker:w2")))
    ts = [threading.Thread(target=go) for _ in range(16)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(w.sim.messages(cid, outgoing=True, private=False)) == 1


def test_concurrent_standing_replies_cannot_overspend_the_policy(w):
    w.note_grant()
    w.cfg.declared_costs = {"telegram": 25}
    w.support_policy(channel="telegram", spend_limit_minor=100, max_calls=50)       # four 25-unit replies and no more
    cids = [w.conversation("telegram", n) for n in range(1, 9)]
    for c in cids:
        w.customer_says(c, "hello")
    ts = [threading.Thread(target=lambda i=i: w.worker.run_once(w.inbox, worker=f"w{i}")) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    sent = [m for c in cids for m in w.sim.messages(c, private=False, outgoing=True)]
    assert len(sent) == 4
