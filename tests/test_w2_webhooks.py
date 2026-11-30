"""W2 inbound: Chatwoot's documented webhook scheme verified strictly, deduplicated by the durable inbox AND by message id, mapped to an InteractionEvent, identity by contact-point key.
FIXTURE-TESTED: the deliveries are produced by ``chatwoot_sim`` with the scheme Chatwoot documents (X-Chatwoot-Signature = sha256 HMAC over "<timestamp>.<raw body>", 5 minutes);
nothing here was checked against a live Chatwoot. If Chatwoot's real scheme differs, these tests would still pass: the real-service tier is what confirms it."""
from __future__ import annotations

import hashlib
import hmac
import json
import threading

import pytest

from agentic_os.integration.chatwoot_sim import sign_delivery
from agentic_os.integration.w2 import BadEvent, CHANNEL_OF, parse_event
from agentic_os.integration.webhook_route import handle_webhook
from tests.outbound_world import T
from tests.w2_world import SECRET, W2World


@pytest.fixture
def w(tmp_path):
    return W2World(tmp_path / "w")


def _event(w, text="Hello, I have a question"):
    cid = w.conversation("whatsapp")
    return cid, w.sim.inbound(cid, text)


# ═══ the verifier is strict and fails closed ═════════════════════════════════════════════════════════
def test_a_forged_unsigned_or_tampered_delivery_is_refused_and_leaves_no_state(w):
    cid, ev = _event(w)
    body = json.dumps(ev, sort_keys=True).encode()
    assert w.deliver(ev, secret="not-the-secret").status == 401
    assert w.deliver(ev, headers={}).status == 401
    good = sign_delivery(SECRET, body, ts=int(w.clock.t))
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, good, body + b" ").status == 401                       # a byte changed after signing
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, {**good, "x-chatwoot-signature": "sha256=" + "0" * 64}, body).status == 401
    assert w.inbox.counts()["pending"] == 0 and w.work() == {"done": 0, "failed": 0, "dead": 0, "lost": 0}
    assert w.w2.conversations(T) == [] and w.boundary.approvals.pending(T) == []


def test_the_signature_must_cover_the_timestamp_and_the_prefix_and_the_clock(w):
    cid, ev = _event(w)
    body = json.dumps(ev, sort_keys=True).encode()
    ts = str(int(w.clock.t))
    body_only = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    ok = "sha256=" + hmac.new(SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    base = {"x-chatwoot-timestamp": ts}
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, {**base, "x-chatwoot-signature": body_only}, body).status == 401         # not over "<ts>.<body>"
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, {**base, "x-chatwoot-signature": ok[len("sha256="):]}, body).status == 401  # no sha256= prefix
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, {"x-chatwoot-signature": ok}, body).status == 401                       # no timestamp
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, {**base, "x-chatwoot-signature": ok.upper().replace("SHA256=", "sha256=")}, body).status == 200  # hex case does not matter
    stale = sign_delivery(SECRET, body, ts=int(w.clock.t) - 301)
    future = sign_delivery(SECRET, body, ts=int(w.clock.t) + 301)
    junk_ts = {**base, "x-chatwoot-timestamp": "12abc", "x-chatwoot-signature": ok}
    other = w.sim.inbound(w.conversation("whatsapp", 2), "second")
    body2 = json.dumps(other, sort_keys=True).encode()
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, sign_delivery(SECRET, body2, ts=int(w.clock.t) - 301), body2).status == 401   # a captured signature is not good forever
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, sign_delivery(SECRET, body2, ts=int(w.clock.t) + 301), body2).status == 401
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, junk_ts, body).status == 401
    assert stale["x-chatwoot-signature"] != future["x-chatwoot-signature"]


def test_without_a_configured_secret_nothing_is_accepted(tmp_path):
    from agentic_os.integration.durable_inbox import DurableEventInbox
    inbox = DurableEventInbox(str(tmp_path / "i.db"), secrets={}, clock=lambda: 1_800_000_000.0)
    body = b'{"event":"message_created"}'
    r = handle_webhook(inbox, "chatwoot", "POST", {}, sign_delivery("anything", body, ts=1_800_000_000), body)
    assert r.status == 503 and inbox.counts()["pending"] == 0


def test_an_oversized_body_is_refused_before_any_mac_work(w):
    big = b"x" * (257 * 1024)
    assert handle_webhook(w.inbox, "chatwoot", "POST", {}, sign_delivery(SECRET, big, ts=int(w.clock.t)), big).status == 413


# ═══ replay, duplication, order ══════════════════════════════════════════════════════════════════════
def test_a_replayed_delivery_is_ignored(w):
    cid, ev = _event(w)
    assert w.deliver(ev, delivery_id="dlv-1").body == {"status": "accepted"} and w.deliver(ev, delivery_id="dlv-1").body == {"status": "duplicate"}
    w.work()
    assert w.work()["done"] == 0
    assert len(w.w2.messages(T, w.ref(cid))) == 1 and len(w.plans(cid)) == 1 and len(w.boundary.approvals.pending(T)) == 1


def test_the_same_message_redelivered_under_a_new_delivery_id_is_still_one_message(w):
    """Chatwoot may send an event again as a new delivery (a retry of the job): the inbox sees two events, the workflow answers once."""
    cid, ev = _event(w)
    assert w.deliver(ev, delivery_id="dlv-A").body == {"status": "accepted"}
    assert w.deliver(ev, delivery_id="dlv-B").body == {"status": "accepted"}
    assert w.work()["done"] == 2
    assert len(w.w2.messages(T, w.ref(cid))) == 1 and len(w.plans(cid)) == 1
    assert len([k for k in w.kinds(cid) if k == "draft_made"]) == 1 and len(w.boundary.approvals.pending(T)) == 1


def test_deliveries_may_arrive_out_of_order_and_a_late_one_never_pulls_the_window_back_or_is_answered_over_the_newer(w):
    cid = w.conversation("whatsapp")
    old = w.sim.inbound(cid, "first question", at=w.clock.t - 3600)
    new = w.sim.inbound(cid, "second question", at=w.clock.t - 60)
    w.deliver(new, delivery_id="d2")
    w.deliver(old, delivery_id="d1")                                           # the older message arrives second
    w.work()
    c = w.w2.conversation(T, w.ref(cid))
    assert c["last_inbound_at"] == w.clock.t - 60 and c["last_inbound_msg"] == new["id"]
    assert [p["inbound_msg"] for p in w.plans(cid)] == [new["id"]]               # only the newest was answered
    assert "older_message_not_answered" in w.kinds(cid)
    assert len(w.w2.messages(T, w.ref(cid))) == 2


def test_a_newer_customer_message_supersedes_a_reply_still_waiting_for_approval(w):
    cid = w.conversation("whatsapp")
    w.customer_says(cid, "first question")
    w.work()
    first = w.plans(cid)[0]
    w.clock.t += 30
    w.customer_says(cid, "wait, second question")
    w.work()
    states = {p["inbound_msg"]: p["state"] for p in w.plans(cid)}
    assert list(states.values()).count("superseded") == 1 and states[first["inbound_msg"]] == "superseded"
    assert all(p["effect_id"] != "" for p in w.boundary.approvals.pending(T))
    pending_ops = [x["operation"] for x in w.boundary.approvals.pending(T)]
    assert pending_ops.count("support.note.create") == 1                              # the old plan's approval was withdrawn


def test_a_person_answering_in_the_inbox_withdraws_the_waiting_draft(w):
    cid = w.conversation("whatsapp")
    w.customer_says(cid, "when do you open?")
    w.work()
    assert [p["state"] for p in w.plans(cid)] == ["note_awaiting_approval"]
    ev = w.sim.agent_reply(cid, "We open at nine.")
    w.deliver(ev, delivery_id="agent-1")
    w.work()
    assert [p["state"] for p in w.plans(cid)] == ["handled_by_person"] and "person_replied" in w.kinds(cid)
    assert w.boundary.approvals.pending(T) == []


def test_our_own_private_note_coming_back_as_a_webhook_never_triggers_another_draft(w):
    """The note is written to the inbox; the inbox reports it as a message_created event. It is private and ours: nothing is drafted for it."""
    w.note_grant()
    cid = w.conversation("whatsapp")
    w.customer_says(cid, "hello")
    w.work()
    assert len(w.sim.messages(cid, private=True)) == 1
    for body, headers in w.sim.drain(SECRET, ts=int(w.clock.t)):
        w.deliver(json.loads(body), delivery_id=headers.get("x-chatwoot-delivery", ""))
    w.work()
    assert len(w.plans(cid)) == 1 and len(w.sim.messages(cid, private=True)) == 1 and w.kinds(cid).count("draft_made") == 1


# ═══ the InteractionEvent mapping, one test per inbox type ═══════════════════════════════════════════
@pytest.mark.parametrize("channel,point_prefix", [("whatsapp", "phone:+15550100001"), ("messenger", "handle:messenger:psid-1"), ("instagram", "handle:instagram:igsid-1"),
                                                  ("telegram", "handle:telegram:4001"), ("email", "email:pat1@example.invalid"), ("web", "email:pat1@example.invalid")])
def test_a_message_created_event_becomes_an_interaction_event_for_every_inbox_type(w, channel, point_prefix):
    cid = w.conversation(channel)
    ev = w.sim.inbound(cid, "Is the shop open on Sunday?")
    from types import SimpleNamespace
    kind, m = parse_event(SimpleNamespace(body=json.dumps(ev).encode(), event_id="dlv-1"), tenant=T)
    ie = m.interaction
    assert kind == "message" and m.channel == channel and ie.channel.value == channel and ie.direction.value == "inbound"
    assert ie.participant_ref == point_prefix and ie.sender_ref == point_prefix and ie.text == "Is the shop open on Sunday?"
    assert ie.conversation_id == f"chatwoot:1/{cid}" and ie.interaction_id == f"chatwoot:1:{ev['id']}" and ie.tenant == T and ie.evidence_refs == ("inbox:dlv-1",)
    assert ie.content_hash == parse_event(SimpleNamespace(body=json.dumps(ev).encode(), event_id="dlv-1"), tenant=T)[1].interaction.content_hash       # content-addressed and stable


def test_an_outgoing_message_and_a_private_note_are_outbound_and_never_the_customers(w):
    cid = w.conversation("whatsapp")
    from types import SimpleNamespace
    ev = w.sim.agent_reply(cid, "We open at nine.")
    kind, m = parse_event(SimpleNamespace(body=json.dumps(ev).encode(), event_id="d"), tenant=T)
    assert m.direction == "outbound" and m.interaction.direction.value == "outbound" and not m.private
    note = dict(ev, private=True, id=ev["id"] + 1, content="draft")
    assert parse_event(SimpleNamespace(body=json.dumps(note).encode(), event_id="d"), tenant=T)[1].interaction.text == ""     # a private note's text is not kept in the event


def test_an_unsupported_inbox_a_bad_payload_and_other_events_are_not_answered(w):
    from types import SimpleNamespace
    cid = w.conversation("whatsapp")
    ev = w.sim.inbound(cid, "hello")
    bad = dict(ev, conversation=dict(ev["conversation"], channel="Channel::Line"))
    with pytest.raises(BadEvent):
        parse_event(SimpleNamespace(body=json.dumps(bad).encode(), event_id="d"), tenant=T)
    for broken in (b"not json", b"[]", json.dumps({"event": "message_created", "id": "x"}).encode(), json.dumps(dict(ev, id=-1)).encode(), json.dumps(dict(ev, created_at="soon")).encode()):
        with pytest.raises(BadEvent):
            parse_event(SimpleNamespace(body=broken, event_id="d"), tenant=T)
    assert parse_event(SimpleNamespace(body=json.dumps({"event": "conversation_status_changed", "id": 1}).encode(), event_id="d"), tenant=T) == ("ignored", {"event": "conversation_status_changed"})
    assert set(CHANNEL_OF.values()) == {"whatsapp", "messenger", "instagram", "telegram", "email", "web", "sms"}
    # through the inbox: the unsupported event is retried and ends in the dead-letter queue, never answered
    w.deliver(bad, delivery_id="bad-1")
    for _ in range(8):
        w.clock.t += 7200
        w.work()
    assert w.inbox.dlq() != [] and w.plans() == [] and w.boundary.approvals.pending(T) == []


# ═══ identity by contact-point key; never auto-merged ═══════════════════════════════════════════════════
def test_the_same_phone_on_two_conversations_is_one_person_and_a_contested_contact_is_parked(w):
    a = w.conversation("whatsapp", 1)
    b = w.conversation("whatsapp", 1)                                           # the same number writes again in a new conversation
    c = w.conversation("email", 2, name="Sam Other")
    for cid in (a, b, c):
        w.customer_says(cid, "hello")
    w.work()
    ents = {cid: w.w2.conversation(T, w.ref(cid))["entity_id"] for cid in (a, b, c)}
    assert ents[a] and ents[a] == ents[b] and ents[c] and ents[c] != ents[a]
    # a contact carrying the first person's phone and the second person's email could be either: parked, not merged
    d = w.sim.open_conversation(channel="whatsapp", name="Mixed", phone="+15550100001", email="pat2@example.invalid", source_id="15550100001")
    w.customer_says(d, "hi")
    w.work()
    assert "identity_parked" in w.kinds(d) and w.w2.conversation(T, w.ref(d))["state"] == "identity_parked" and w.identity.parked(T) != []
    assert w.identity.find(T, "phone:+15550100001") == ents[a] and w.identity.find(T, "email:pat2@example.invalid") == ents[c]


def test_concurrent_workers_over_one_inbox_process_each_message_once(w):
    cids = [w.conversation("whatsapp", n) for n in range(1, 7)]
    for cid in cids:
        w.customer_says(cid, "hello")
    t = [threading.Thread(target=lambda i=i: w.worker.run_once(w.inbox, worker=f"w{i}")) for i in range(4)]
    [x.start() for x in t]
    [x.join() for x in t]
    assert sorted(len(w.plans(cid)) for cid in cids) == [1] * 6
    assert len([x for x in w.boundary.approvals.pending(T) if x["operation"] == "support.note.create"]) == 6
