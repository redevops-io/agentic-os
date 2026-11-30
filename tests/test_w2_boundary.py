"""W2 on the boundary: the support capabilities are registered like every outbound capability, the Chatwoot adapter acts only with a ticket, the workflow code holds no client, the channel
policy is the provider's own, the adapter's outcomes follow the boundary's rule (a message that may exist is never resent) and reconciliation never claims to know what it cannot.
FIXTURE-TESTED: ``chatwoot_sim`` and ``httpx.MockTransport``; nothing here reached a Chatwoot."""
from __future__ import annotations

import ast
import pathlib

import httpx
import pytest

from agentic_os.agent_gateway import outbound_capabilities
from agentic_os.integration.chatwoot_adapter import ChatwootAdapter, split_ref
from agentic_os.integration.chatwoot_sim import ChatwootSim, handle_http
from agentic_os.integration.outbound import TicketMint, UngovernedDispatch
from agentic_os.integration.outbox import DefiniteFailure, Effect, EffectOutbox
from agentic_os.integration.provider_policy_table import load_channel_policies, load_provider_policies
from runtime_contracts.integration import ConnectivityMode, DataClass, Environment
from tests.outbound_world import T
from tests.w2_world import TOKEN, W2World, _transport, known_conversation, reply_for

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "agentic_os"
SUPPORT = ("support.note.create", "support.conversation.assign", "support.conversation.set_status")


@pytest.fixture
def w(tmp_path):
    return W2World(tmp_path / "w")


def test_the_support_capabilities_are_registered_and_each_handler_belongs_to_this_boundary(w):
    for name in SUPPORT:
        m = w.registry.get(name) if hasattr(w.registry, "get") else next(x for x in w.registry.all() if x.name == name)
        assert m.side_effecting and m.provider == outbound_capabilities.PROVIDER_MARKER and m.approval_policy.value == "required" and m.idempotent
        h = w.registry.handler(name)
        assert getattr(h, "__governed_boundary__", None) == id(w.boundary) and h.__outbound_capability__ == name
    assert set(SUPPORT) <= set(outbound_capabilities.OUTBOUND_CAPABILITIES)


def _effect(w, op="support.note.create", **payload):
    return Effect(tenant=T, binding_id="b-inbox", provider="chatwoot", operation=op, idempotency_key="k-adapter",
                  payload={"conversation_ref": "1/1", "body": "x", "text": "x", **payload})


def test_the_chatwoot_adapter_sends_nothing_without_a_ticket_the_boundary_issued_for_that_effect(w):
    cid = w.conversation("telegram")
    a = ChatwootAdapter(w.mint, base_url="http://chatwoot.invalid", credential=TOKEN, transport=_transport(w.sim))
    e = _effect(w)
    forged = TicketMint().issue(e.effect_id, 1)                       # another mint's ticket
    other = w.mint.issue("0" * 64, 1)                                 # this mint's ticket for another effect
    for ticket in (None, "ticket", forged, other):
        with pytest.raises(UngovernedDispatch):
            a.deliver(e, ticket, "tok")
    assert w.sim.attempts() == [] and w.sim.messages(cid) == []
    ok = a.deliver(e, w.mint.issue(e.effect_id, 1), "aos-tok")        # with the right ticket it acts (and only as a private note)
    assert ok.kind == "sent" and w.sim.messages(cid, private=True)[0]["content"] == "x"


def test_the_workflow_code_holds_no_provider_client_and_the_adapter_is_built_in_one_place():
    """w2.py and w2_drafts.py reach the world only through the gateway: no HTTP library, no adapter, no boundary."""
    for name in ("w2.py", "w2_drafts.py"):
        tree = ast.parse((PKG / "integration" / name).read_text())
        imported = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                imported |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom) and n.module:
                imported |= {n.module.split(".")[0] if n.level == 0 else n.module.split(".")[0]}
                imported |= {a.name for a in n.names}
        assert not ({"httpx", "requests", "urllib", "socket", "smtplib", "ChatwootAdapter", "OutboundBoundary", "TicketMint", "GovernedAdapter", "chatwoot_adapter"} & imported), (name, imported)
    constructed = []
    for p in sorted(PKG.rglob("*.py")):
        for n in ast.walk(ast.parse(p.read_text())):
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == "ChatwootAdapter" and "integration" in p.parts:
                constructed.append(p.relative_to(PKG).as_posix())
    assert constructed == ["integration/w2_service.py"]


def test_a_private_note_is_always_private_and_a_reply_never_is(w):
    cid = known_conversation(w)
    a = dict(binding_id="b-inbox", conversation_ref=f"1/{cid}", body="Draft (private)", idempotency_key="k-n1")
    w.gateway.invoke(w.request("support.note.create", a))
    w.boundary.approve(T, w.eid(a), approver="person:owner")
    w.gateway.invoke(w.request("support.note.create", a))
    r = reply_for(w, cid, "k-r1", cost_minor=0)
    w.gateway.invoke(w.request("comms.send", r))
    w.boundary.approve(T, w.eid(r), approver="person:owner")
    w.gateway.invoke(w.request("comms.send", r))
    msgs = w.sim.messages(cid, outgoing=True)
    assert [m["private"] for m in msgs] == [1, 0] and msgs[0]["content"] == "Draft (private)"


def test_an_approval_is_of_exactly_one_content_the_text_the_template_and_whether_a_person_wrote_it(w):
    cid = known_conversation(w)
    changes = [dict(body="Another text"), dict(template_ref="t1", template_class="utility"), dict(human_authored=True), dict(subject_line="x")]
    for i, change in enumerate(changes):
        base = reply_for(w, cid, f"k-d{i}")
        w.gateway.invoke(w.request("comms.send", base))                       # parked
        w.boundary.approve(T, w.eid(base), approver="person:owner")
        out = w.registry.handler("comms.send")(w.request("comms.send", dict(base, **change), protocol="direct-handler"), None)     # asked for with other content, skipping the gateway's own replay
        assert out.output["state"] == "refused" and out.output["code"] == "approval_content_changed", (change, out.output)
    assert w.sim.messages(cid, outgoing=True) == []


def test_an_approval_does_not_follow_the_reply_into_another_conversation(w):
    cid, other = known_conversation(w, n=1), known_conversation(w, n=2)
    base = reply_for(w, cid, "k-conv")
    w.gateway.invoke(w.request("comms.send", base))
    w.boundary.approve(T, w.eid(base), approver="person:owner")
    out = w.registry.handler("comms.send")(w.request("comms.send", dict(base, conversation_ref=f"1/{other}"), protocol="direct-handler"), None)
    assert out.output["state"] == "refused" and out.output["code"] == "conversation_subject_mismatch" and w.sim.messages(other, outgoing=True) == []


def test_the_reply_args_do_not_carry_what_the_guard_must_decide_for_itself(w):
    """The payload a reply carries is bound by the digest; a sender's own claim about the window is never what the window is judged on (tested end to end in test_w2_workflow)."""
    cid = known_conversation(w)
    a = reply_for(w, cid, "k-p1", last_inbound_at=1.0)
    assert w.guard.inbound_at(w.boundary.effect_from_request(w.request("comms.send", a))) == w.w2.conversation(T, f"1/{cid}")["last_inbound_at"] != 1.0


# ═══ the channel policy is the platform's own, enforced in addition to Chatwoot's ═══════════════════════
def test_chatwoot_is_a_restricted_provider_whose_conversation_data_is_never_used_for_learning_or_training():
    pols = {p.provider: p for p in load_provider_policies()}
    p = pols["chatwoot"]
    assert p.restricted and all(not d.learning_allowed and not d.training_allowed for d in p.data_use) and {d.data_class for d in p.data_use} == set(DataClass)
    assert set(p.supported_operations) == {"chat.message.send", "support.note.create", "support.conversation.assign", "support.conversation.set_status", "support.conversation.read"}
    ch = load_channel_policies()["chatwoot"]
    assert set(ch) == {"whatsapp", "messenger", "instagram", "telegram", "email", "web", "sms"}
    assert ch["whatsapp"]["policy"] == "whatsapp_business" and ch["messenger"]["human_agent_window_hours"] == 168 and ch["email"] == {}


def test_a_message_on_a_channel_the_connection_does_not_list_is_refused_and_a_listed_one_takes_the_channels_window(w):
    pe = w.policies
    base = dict(tenant=T, binding_id="b-inbox", provider="chatwoot", mode=ConnectivityMode.SELF_HOSTED, environment=Environment.SANDBOX, operation="chat.message.send", recipient="r")
    assert pe.evaluate(**base, channel="fax", last_inbound_at=w.clock.t).code == "unsupported_channel"
    inside = pe.evaluate(**base, channel="whatsapp", last_inbound_at=w.clock.t - 60)
    outside = pe.evaluate(**base, channel="whatsapp", last_inbound_at=w.clock.t - 25 * 3600)
    assert inside.allowed and inside.in_window is True and inside.metered_by == "provider" and inside.restricted
    assert not outside.allowed and outside.code == "template_required"
    assert pe.evaluate(**base, channel="whatsapp", template_class="utility", last_inbound_at=w.clock.t - 25 * 3600, ).allowed
    assert pe.evaluate(**base, channel="email").allowed                          # an email inbox has no provider window
    assert pe.evaluate(**dict(base, operation="support.note.create"), channel="whatsapp").allowed         # a note is not a message: no window


def test_both_the_channels_quota_and_the_connections_are_taken_at_execution_and_a_refusal_names_which(w):
    pe = w.policies
    base = dict(tenant=T, binding_id="b-inbox", provider="chatwoot", mode=ConnectivityMode.SELF_HOSTED, environment=Environment.SANDBOX, operation="chat.message.send", recipient="r1", channel="telegram")
    assert pe.evaluate(**base, reserve=True).allowed
    again = pe.evaluate(**base, reserve=True)                                    # telegram: one message per second per chat
    assert not again.allowed and again.code == "quota_exceeded:per_chat"
    other = pe.evaluate(**dict(base, recipient="r2"), reserve=True)
    assert other.allowed
    for i in range(70):                                                          # the connection's own bound: 60 calls a minute
        w.clock.t += 0.001
        d = pe.evaluate(**dict(base, recipient=f"x{i}", operation="support.note.create"), reserve=True)
        if not d.allowed:
            assert d.code == "quota_exceeded:local_api_rate" and i >= 55
            break
    else:
        pytest.fail("the connection's own quota never applied")


# ═══ the adapter's outcomes follow the boundary's rule ═══════════════════════════════════════════════
def _adapter(w, status=None, exc=None, **kw):
    def handler(req):
        if exc:
            raise exc
        return httpx.Response(status, json={"x": 1}) if status else httpx.Response(200, json={"id": 5})
    return ChatwootAdapter(w.mint, base_url="http://chatwoot.invalid", credential=TOKEN, transport=httpx.MockTransport(handler), **kw)


def test_a_refusal_or_an_unreachable_inbox_is_definite_and_a_timeout_a_5xx_or_a_dropped_connection_may_have_sent(w):
    e = _effect(w)
    t = w.mint.issue(e.effect_id, 1)
    for st in (401, 404, 422, 429):
        with pytest.raises(DefiniteFailure):
            _adapter(w, status=st).deliver(e, t, "aos-x")
    with pytest.raises(DefiniteFailure):
        _adapter(w, exc=httpx.ConnectError("refused")).deliver(e, t, "aos-x")
    for st in (500, 502, 504, 408):
        with pytest.raises(ConnectionError):
            _adapter(w, status=st).deliver(e, t, "aos-x")
    with pytest.raises(TimeoutError):
        _adapter(w, exc=httpx.ReadTimeout("slow")).deliver(e, t, "aos-x")
    with pytest.raises(ConnectionError):
        _adapter(w, exc=httpx.RemoteProtocolError("dropped")).deliver(e, t, "aos-x")


def test_a_malformed_conversation_reference_and_an_unknown_owner_are_definite_failures_that_ask_nothing_of_the_inbox(w):
    for bad in ("", "42", "a/b", "1/", "/1", "1/2/3x"):
        with pytest.raises(DefiniteFailure):
            split_ref(bad)
    cid = w.conversation("telegram")
    a = ChatwootAdapter(w.mint, base_url="http://chatwoot.invalid", credential=TOKEN, transport=_transport(w.sim), owners={"maria": 12})
    e = Effect(tenant=T, binding_id="b-inbox", provider="chatwoot", operation="support.conversation.assign", idempotency_key="k-a", payload={"conversation_ref": f"1/{cid}", "assignee": "nobody"})
    with pytest.raises(DefiniteFailure):
        a.deliver(e, w.mint.issue(e.effect_id, 1), "aos-x")
    assert w.sim.attempts() == []
    e2 = Effect(tenant=T, binding_id="b-inbox", provider="chatwoot", operation="support.conversation.assign", idempotency_key="k-a2", payload={"conversation_ref": f"1/{cid}", "assignee": "Maria"})
    assert a.deliver(e2, w.mint.issue(e2.effect_id, 1), "aos-x").kind == "sent" and w.sim.conversation(cid)["assignee_id"] == 12


@pytest.mark.parametrize("echo,verified,expect", [("both", False, True), ("echo_id", False, True), ("attrs", False, True), ("none", False, None), ("none", True, False)])
def test_reconcile_finds_the_marker_when_the_inbox_returns_it_and_never_claims_absence_it_cannot_know(tmp_path, echo, verified, expect):
    w = W2World(tmp_path / "w", echo_returns=echo, echo_verified=verified)
    cid = w.conversation("telegram")
    sentfx = Effect(tenant=T, binding_id="b-inbox", provider="chatwoot", operation="chat.message.send", idempotency_key="k-rec", subject="4001", channel="telegram",
                    payload={"conversation_ref": f"1/{cid}", "text": "hi"})
    a = w.adapters["chatwoot"](w.bindings.get(T, "b-inbox"), TOKEN)
    token = EffectOutbox.provider_token(sentfx)
    assert a.lookup(sentfx).found is (False if verified else None) or echo == "none"           # nothing was sent yet
    a.deliver(sentfx, w.mint.issue(sentfx.effect_id, 1), token)
    got = a.lookup(sentfx)
    assert got.found is expect, (echo, verified, got)


def test_reconcile_of_an_unknown_conversation_is_a_definite_absence_and_of_a_down_inbox_is_unknown(w):
    e = Effect(tenant=T, binding_id="b-inbox", provider="chatwoot", operation="chat.message.send", idempotency_key="k-x", payload={"conversation_ref": "1/9999", "text": "hi"})
    assert w.adapters["chatwoot"](w.bindings.get(T, "b-inbox"), TOKEN).lookup(e).found is False
    down = ChatwootAdapter(w.mint, base_url="http://chatwoot.invalid", credential=TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(503)), echo_verified=True)
    assert down.lookup(e).found is None


def test_the_simulator_authenticates_and_scopes_every_call_to_its_account(w):
    cid = w.conversation("telegram")
    h = lambda t: {"api_access_token": t}                                         # noqa: E731
    assert handle_http(w.sim, "GET", f"/api/v1/accounts/1/conversations/{cid}", h("wrong"), b"")[0] == 401
    assert handle_http(w.sim, "GET", f"/api/v1/accounts/2/conversations/{cid}", h(TOKEN), b"")[0] == 404
    assert handle_http(w.sim, "GET", f"/api/v1/accounts/1/conversations/{cid}", h(TOKEN), b"")[0] == 200
    w.sim.revoke_token(TOKEN)
    assert handle_http(w.sim, "POST", f"/api/v1/accounts/1/conversations/{cid}/messages", h(TOKEN), b"{}")[0] == 401


def test_a_guard_that_does_not_know_the_conversations_refuses_everything_inside_one(tmp_path):
    from tests.outbound_world import World
    plain = World(tmp_path / "plain")                                       # the generic world: no conversation rules installed
    who = plain.lead("support", "telegram", "b-inbox")
    a = dict(binding_id="b-inbox", conversation_ref="1/1", subject=who, channel="telegram", purpose="support", body="hi", idempotency_key="k-plain", cost_minor=0)
    plain.send(a)
    plain.approve(a)
    out = plain.send(a).output
    assert out["state"] == "refused" and out["code"] == "conversation_rules_missing" and plain.backend.attempts() == []
    n = dict(binding_id="b-inbox", conversation_ref="1/1", body="note", idempotency_key="k-plain-n")
    plain.call("support.note.create", n)
    plain.approve(n)
    assert plain.call("support.note.create", n).output["code"] == "conversation_rules_missing" and plain.backend.attempts() == []
