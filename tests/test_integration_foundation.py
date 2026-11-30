"""Integration foundation (I-1): consent and suppression, the effect outbox, provider policy and quota, tiers, bindings and grants,
and the durable idempotency store.

FIXTURE-TESTED. Providers are in-test fakes; nothing is sent, no network is used, and no provider account exists. Identifiers and
addresses are synthetic (``example.org``); secrets are assembled at run time.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest
import yaml

from agentic_os.agent_gateway import (
    AgentGateway, CapabilityKind, CapabilityManifest, GatewayPrincipal, GatewayRequest, GatewayStatus, HandlerResult, RiskTier,
)
from agentic_os.agent_gateway.idempotency import CONFLICT, IN_PROGRESS, NEW, REPLAY, InMemoryIdempotencyStore
from agentic_os.agent_gateway.registry import CapabilityRegistry
from agentic_os.agent_gateway.sqlite_idempotency import SqliteIdempotencyStore, from_env as idem_from_env
from agentic_os.integration.bindings import (
    AmbiguousBinding, BindingChangeRefused, BindingStore, CredentialUnavailable, EnvFallback, NoBinding, resolve_credential, select_binding,
)
from agentic_os.integration.consent_store import ConsentGate, ConsentStore
from agentic_os.integration.outbox import (
    CONFIRMED, FAILED, PENDING, SENT, UNKNOWN, DefiniteFailure, Effect, EffectOutbox, IdempotencyConflict, LookupResult, OutboundGuard, SendOutcome,
)
from agentic_os.integration.provider_policy_table import PolicyEnforcer, QuotaLedger, load_provider_policies
from agentic_os.integration.tiers import approval_policy_for, connector_tier_of, gateway_tier
from agentic_os.integrations.business.capabilities import connector_capability, load_connector_capabilities, provider_capabilities
from agentic_os.overlays import Principal
from runtime_contracts.integration import (
    ConnectivityBinding, ConnectivityMode, DataClass, Environment, HolderKind, StandingGrantTerms,
)

ROOT = Path(__file__).resolve().parent.parent
T = "acme"


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


def binding(bid="b-direct", provider="whatsapp_business", mode=ConnectivityMode.DIRECT, **kw):
    base = dict(binding_id=bid, tenant=T, provider=provider, mode=mode, credential_ref=f"ref/{bid}",
                holder_kind=HolderKind.CUSTOMER if mode is not ConnectivityMode.MANAGED else HolderKind.MANAGED_SERVICE, holder_id="holder-1")
    base.update(kw)
    return ConnectivityBinding(**base)


class World:
    """One tenant's stores in a temporary directory, with a shared clock."""

    def __init__(self, tmp, clock):
        self.clock = clock
        self.consent = ConsentStore(str(tmp / "consent.db"), clock=clock)
        self.bindings = BindingStore(str(tmp / "bindings.db"), clock=clock)
        self.ledger = QuotaLedger(str(tmp / "quota.db"))
        self.policies = PolicyEnforcer(load_provider_policies(), self.ledger, clock=clock)
        self.guard = OutboundGuard(bindings=self.bindings, policies=self.policies, consent=self.consent, clock=clock)
        self.outbox = EffectOutbox(str(tmp / "outbox.db"), clock=clock)
        self.bindings.put(binding(), actor="owner")

    def effect(self, key="k1", **kw):
        base = dict(tenant=T, binding_id="b-direct", provider="whatsapp_business", operation="chat.message.send", idempotency_key=key,
                    payload={"text": "hello"}, subject="+15550100", channel="whatsapp", purpose="support", last_inbound_at=self.clock.t - 60)
        base.update(kw)
        return Effect(**base)

    def consented(self, subject="+15550100", channel="whatsapp", purpose="support", via="b-direct"):
        self.consent.grant(T, subject, channel, purpose, source="inbound_message", evidence_ref="msg-1", captured_via=via)


@pytest.fixture
def w(tmp_path, clock):
    return World(tmp_path, clock)


class Provider:
    """A fake provider with a controllable answer and a count of how often it was called."""

    def __init__(self, answer="sent"):
        self.calls, self.answer = [], answer

    def send(self, effect, token):
        self.calls.append((effect.idempotency_key, token))
        if self.answer == "sent":
            return SendOutcome("sent", provider_ref="pm-1")
        if self.answer == "rejected":
            raise DefiniteFailure("invalid recipient")
        raise TimeoutError("read timed out after the request was written")


# ═══ consent and suppression ═════════════════════════════════════════════════════════════════════════
def test_no_consent_record_means_no_send(w):
    eid = w.outbox.enqueue(w.effect())
    p = Provider()
    assert w.outbox.execute(eid, p.send, w.guard) == FAILED
    assert p.calls == [] and w.outbox.get(eid)["failure_code"] == "consent_no_record"


def test_a_consented_send_goes_out(w):
    w.consented()
    eid = w.outbox.enqueue(w.effect())
    p = Provider()
    assert w.outbox.execute(eid, p.send, w.guard) == SENT and len(p.calls) == 1


def test_opt_out_after_approval_blocks_the_send_at_execution(w):
    w.consented()
    e = w.effect()
    assert w.guard.check_for_approval(e).allowed                      # approved while consent held
    eid = w.outbox.enqueue(e)
    w.clock.t += 5
    w.consent.revoke(T, "+15550100", "whatsapp", "support", source="inbound_message", evidence_ref="msg-2")   # the person withdraws
    p = Provider()
    assert w.outbox.execute(eid, p.send, w.guard) == FAILED
    assert p.calls == [] and w.outbox.get(eid)["failure_code"] == "consent_revoked"


def test_a_stop_message_suppression_blocks_every_purpose_on_the_channel(w):
    w.consented()
    w.consented(purpose="marketing")
    w.consent.suppress(T, "+15550100", "whatsapp", reason="STOP", source="inbound_message", evidence_ref="msg-3")
    for purpose in ("support", "marketing"):
        assert w.consent.check(T, "+15550100", "whatsapp", purpose).reason == "suppressed"
    assert w.consent.check(T, "+15550100", "email", "support").reason == "no_record"      # another channel is not covered by a consent it never had


@pytest.mark.parametrize("override,reason", [({"purpose": "marketing"}, "no_record"), ({"channel": "sms"}, "no_record"), ({"subject": "+15550999"}, "no_record")])
def test_consent_is_exact_on_purpose_channel_and_subject(w, override, reason):
    w.consented()
    args = dict(subject="+15550100", channel="whatsapp", purpose="support")
    args.update(override)
    assert w.consent.check(T, args["subject"], args["channel"], args["purpose"]).reason == reason


def test_consent_is_tenant_scoped(w):
    w.consented()
    assert w.consent.check("other-tenant", "+15550100", "whatsapp", "support").reason == "no_record"
    w.consent.suppress("other-tenant", "+15550100", "whatsapp", source="x")
    assert w.consent.check(T, "+15550100", "whatsapp", "support").allowed


def test_the_store_is_append_only(w):
    w.consented()
    w.consent.suppress(T, "x@example.org", "email", source="s")
    c = sqlite3.connect(str(w.consent._db.path))
    for sql in ("UPDATE consent_records SET state='revoked'", "DELETE FROM consent_records", "UPDATE suppressions SET state='lifted'",
                "DELETE FROM suppressions"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            c.execute(sql)


def test_lifting_a_suppression_needs_evidence_and_is_recorded(w):
    w.consent.suppress(T, "a@example.org", "email", source="s")
    with pytest.raises(Exception):
        w.consent.lift_suppression(T, "a@example.org", "email", source="owner", evidence_ref="")
    assert w.consent.lift_suppression(T, "a@example.org", "email", source="owner", evidence_ref="ticket-9") is True
    assert w.consent.is_suppressed(T, ["a@example.org"], "email") is False
    assert w.consent.suppress(T, "a@example.org", "email", source="s") is True       # and it can be suppressed again


def test_expired_consent_is_not_consent(w):
    w.consent.grant(T, "a@example.org", "email", "marketing", source="web_form", evidence_ref="f1", expires_at="2027-02-01T00:00:00Z", at=w.clock.t)
    assert w.consent.check(T, "a@example.org", "email", "marketing", at=w.clock.t + 86400).allowed
    assert w.consent.check(T, "a@example.org", "email", "marketing", at=1_900_000_000.0).reason == "expired"


def test_email_subject_case_cannot_dodge_an_opt_out(w):
    w.consent.grant(T, "Pat@Example.org", "email", "marketing", source="web_form", evidence_ref="f1")
    w.consent.suppress(T, "PAT@example.ORG", "email", source="unsubscribe_link")
    assert w.consent.check(T, "pat@example.org", "email", "marketing").reason == "suppressed"


# ── the three older suppression mechanisms, as adapters into the store ─────────────────────────────────
def test_the_email_suppression_list_mirrors_into_the_store_and_reads_from_it(tmp_path, w):
    from agentic_os.intelligence.email.bridge import SuppressionList
    s = SuppressionList(str(tmp_path / "s.jsonl"), consent=w.consent)
    assert s.add(T, "a@example.org", "bounced") is True and s.add(T, "a@example.org", "bounced") is False
    assert w.consent.is_suppressed(T, ["a@example.org"], "email")                       # mirrored
    w.consent.suppress(T, "b@example.org", "email", source="inbound_message")           # another mechanism's opt-out
    assert s.contains(T, "b@example.org") and not s.contains("other", "b@example.org")  # read through, tenant-scoped
    assert SuppressionList(str(tmp_path / "s.jsonl")).contains(T, "a@example.org")      # the file still works without the store


def test_the_suppression_ledger_mirrors_domains_tokens_and_addresses(tmp_path, w):
    from agentic_os.world.outreach import SuppressionLedger, unsubscribe_token
    led = SuppressionLedger(str(tmp_path / "o.txt"), consent=w.consent, tenant=T)
    led.suppress("a@example.org")
    led.suppress("blocked.example")
    led.suppress(unsubscribe_token("t@example.org"))
    assert w.consent.is_suppressed(T, ["a@example.org"], "email") and w.consent.is_suppressed(T, ["blocked.example"], "email")
    w.consent.suppress(T, "x@example.org", "email", source="elsewhere")
    assert led.is_suppressed("x@example.org") and led.is_suppressed("anyone@blocked.example") and led.is_suppressed("t@example.org")
    assert not led.is_suppressed("fine@example.net")
    plain = SuppressionLedger(str(tmp_path / "o.txt"))
    assert plain.is_suppressed("a@example.org") and plain.is_suppressed("blocked.example")   # unchanged without the store


def test_the_opt_out_detector_feeds_the_store_and_the_thread_state(w):
    from agentic_os.support_autonomy import FollowUpPolicy, OptOutDetector, ThreadState, opted_out
    det = OptOutDetector()
    assert det.detect("STOP").opted_out and not det.detect("what time do you open").opted_out      # detect is unchanged
    assert det.record("please stop", store=w.consent, tenant=T, subject="+15550100", channel="whatsapp", evidence_ref="m1").opted_out
    assert not det.record("thanks!", store=w.consent, tenant=T, subject="+15550222", channel="whatsapp").opted_out
    assert opted_out(w.consent, T, "+15550100", "whatsapp") and not opted_out(w.consent, T, "+15550222", "whatsapp")
    ts = ThreadState(last_inbound_at=0.0, last_outbound_at=1.0, opted_out=opted_out(w.consent, T, "+15550100", "whatsapp"))
    assert FollowUpPolicy().assess(ts).should_follow_up is False


def test_an_opt_out_recorded_after_approval_blocks_send_email(tmp_path, w):
    from agentic_os.intelligence.email.bridge import SuppressionList, send_email
    from runtime_contracts.protocol import EmailDeliveryReceipt, EmailDeliveryStatus, EmailMessageRef, EmailSendRequest

    class Prov:
        provider_id = "fake"
        sent = 0

        def send(self, req):
            Prov.sent += 1
            return EmailDeliveryReceipt(provider="fake", tenant=req.tenant, idempotency_key=req.idempotency_key, status=EmailDeliveryStatus.ACCEPTED,
                                        provider_message_id="m1", raw_response_digest="d")

    req = EmailSendRequest(tenant=T, campaign_id="c", idempotency_key="e1",
                           message=EmailMessageRef(recipient="p@example.org", sender_domain="mg.example.org", subject_ref="s", body_ref="b"))
    gate = ConsentGate(w.consent, "email", "marketing")
    assert send_email(Prov(), req, consent_gate=gate).status is EmailDeliveryStatus.DROPPED and Prov.sent == 0          # no consent record: nothing sent
    w.consent.grant(T, "p@example.org", "email", "marketing", source="web_form", evidence_ref="f1")
    from agentic_os.intelligence.email.bridge import send_email as se
    assert se(Prov(), req, consent_gate=gate).status is EmailDeliveryStatus.ACCEPTED and Prov.sent == 1
    req2 = EmailSendRequest(tenant=T, campaign_id="c", idempotency_key="e2",
                            message=EmailMessageRef(recipient="p@example.org", sender_domain="mg.example.org", subject_ref="s", body_ref="b"))
    w.consent.revoke(T, "p@example.org", "email", "marketing", source="unsubscribe_link")                              # opt-out after approval
    r = se(Prov(), req2, consent_gate=gate)
    assert r.status is EmailDeliveryStatus.DROPPED and "revoked" in r.reason and Prov.sent == 1


# ═══ the effect outbox ═══════════════════════════════════════════════════════════════════════════════
def test_an_unknown_outcome_is_never_retried_automatically(w):
    w.consented()
    eid = w.outbox.enqueue(w.effect())
    p = Provider("timeout")
    assert w.outbox.execute(eid, p.send, w.guard) == UNKNOWN
    for _ in range(3):
        w.outbox.run_pending({"whatsapp_business": p.send}, w.guard)
        assert w.outbox.execute(eid, p.send, w.guard) == UNKNOWN
    assert len(p.calls) == 1                                             # the provider was called exactly once


def test_a_crash_after_the_claim_leaves_an_unknown_outcome_that_a_restart_does_not_send(tmp_path, w):
    w.consented()
    eid = w.outbox.enqueue(w.effect())

    def die(effect, token):
        raise KeyboardInterrupt                                          # the process is killed mid-call: not an Exception
    with pytest.raises(KeyboardInterrupt):
        w.outbox.execute(eid, die, w.guard)
    reopened = EffectOutbox(str(tmp_path / "outbox.db"), clock=w.clock)
    p = Provider()
    assert reopened.get(eid)["state"] == UNKNOWN
    assert reopened.run_pending({"whatsapp_business": p.send}, w.guard)[SENT] == 0 and p.calls == []


def test_reconcile_asks_the_provider_once_and_records_the_answer(w):
    w.consented()
    eid = w.outbox.enqueue(w.effect())
    w.outbox.execute(eid, Provider("timeout").send, w.guard)
    looked = []

    def lookup(effect):
        looked.append(effect.idempotency_key)
        return LookupResult(True, provider_ref="pm-77")
    assert w.outbox.reconcile(eid, lookup) == CONFIRMED
    assert w.outbox.reconcile(eid, lookup) == CONFIRMED and looked == ["k1"]       # terminal: not looked up again
    assert w.outbox.get(eid)["provider_ref"] == "pm-77"


def test_reconcile_that_finds_nothing_fails_the_effect_without_resending_and_a_person_may_release_it(w):
    w.consented()
    eid = w.outbox.enqueue(w.effect())
    p = Provider("timeout")
    w.outbox.execute(eid, p.send, w.guard)
    assert w.outbox.reconcile(eid, lambda e: LookupResult(False)) == FAILED
    assert w.outbox.get(eid)["failure_code"] == "absent_at_reconcile"
    w.outbox.run_pending({"whatsapp_business": p.send}, w.guard)
    assert len(p.calls) == 1                                             # still nothing resent
    with pytest.raises(ValueError):
        w.outbox.release_for_retry(eid, actor="", reason="")
    assert w.outbox.release_for_retry(eid, actor="owner", reason="checked the provider dashboard") is True
    assert w.outbox.get(eid)["state"] == PENDING and w.outbox.get(eid)["releases"] == 1
    p.answer = "sent"
    assert w.outbox.execute(eid, p.send, w.guard) == FAILED               # the first attempt took the per-recipient slot: the guard still applies
    assert w.outbox.release_for_retry(eid, actor="owner", reason="checked again") is False        # a refused release is not repeatable: it needs a reconcile first
    w2 = w.outbox.enqueue(w.effect("k2"))
    w.clock.t += 7
    assert w.outbox.execute(w2, p.send, w.guard) == SENT and len(p.calls) == 2


def test_an_inconclusive_lookup_leaves_the_effect_unknown(w):
    w.consented()
    eid = w.outbox.enqueue(w.effect())
    w.outbox.execute(eid, Provider("timeout").send, w.guard)
    assert w.outbox.reconcile(eid, lambda e: LookupResult(None, error="provider 503")) == UNKNOWN

    def boom(e):
        raise ConnectionError("down")
    assert w.outbox.reconcile(eid, boom) == UNKNOWN
    assert w.outbox.get(eid)["reconcile_attempts"] == 2
    assert w.outbox.reconcile_pending({"whatsapp_business": lambda e: LookupResult(True, "pm-9")})[CONFIRMED] == 1


def test_concurrent_reconcilers_look_up_once_per_attempt(w):
    w.consented()
    eid = w.outbox.enqueue(w.effect())
    w.outbox.execute(eid, Provider("timeout").send, w.guard)
    n, gate = [], threading.Barrier(4)

    def lookup(e):
        n.append(1)
        return LookupResult(None)
    def go():
        gate.wait()
        w.outbox.reconcile(eid, lookup)
    ts = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert 1 <= len(n) <= 4 and w.outbox.get(eid)["reconcile_attempts"] == len(n)      # each lookup is one recorded attempt, never a shared one


def test_two_workers_never_send_one_effect_twice(w):
    w.consented()
    eid = w.outbox.enqueue(w.effect())
    p, gate = Provider(), threading.Barrier(6)
    results = []

    def go():
        gate.wait()
        results.append(w.outbox.execute(eid, p.send, w.guard))
    ts = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(p.calls) == 1


def test_a_definite_rejection_is_a_failure_not_an_unknown(w):
    w.consented()
    eid = w.outbox.enqueue(w.effect())
    assert w.outbox.execute(eid, Provider("rejected").send, w.guard) == FAILED
    assert w.outbox.get(eid)["failure_code"] == "rejected"


def test_the_idempotency_key_is_per_effect_scoped_by_binding_and_content(w):
    w.bindings.put(binding("b-other"), actor="owner")
    a = w.outbox.enqueue(w.effect("same"))
    assert w.outbox.enqueue(w.effect("same")) == a                         # same key, same content: the same effect
    assert w.outbox.enqueue(w.effect("same", binding_id="b-other")) != a   # another binding: another effect
    with pytest.raises(IdempotencyConflict):
        w.outbox.enqueue(w.effect("same", payload={"text": "different"}))
    w.consented()
    p = Provider()
    w.outbox.execute(a, p.send, w.guard)
    assert p.calls[0][1].startswith("aos-") and len(p.calls[0][1]) > 20     # the provider is handed a derived token to dedup on too


def test_an_effect_that_contacts_nobody_needs_no_consent(w):
    w.bindings.put(binding("b-crm", provider="hubspot"), actor="o")
    e = Effect(tenant=T, binding_id="b-crm", provider="hubspot", operation="crm.contact.upsert", idempotency_key="u1", payload={"name": "x"})
    assert w.outbox.execute(w.outbox.enqueue(e), Provider().send, w.guard) == SENT
    half = Effect(tenant=T, binding_id="b-crm", provider="hubspot", operation="crm.contact.upsert", idempotency_key="u2", subject="a@example.org")
    assert w.guard.check_for_approval(half).code == "consent_incomplete"


# ═══ provider policy, window and quota ═══════════════════════════════════════════════════════════════
def test_the_policy_table_loads_through_the_shared_contract_and_restricted_providers_exclude_learning():
    pols = {p.provider: p for p in load_provider_policies()}
    assert {"whatsapp_business", "messenger", "instagram", "telegram", "gmail", "stripe", "hubspot"} <= set(pols)
    for p in pols.values():
        assert all(not d.learning_allowed and not d.training_allowed for d in p.data_use)       # excluded by default everywhere
        assert {d.data_class for d in p.data_use} == set(DataClass)
    assert pols["whatsapp_business"].restricted and pols["messenger"].restricted and pols["gmail"].restricted and pols["instagram"].restricted
    raw = yaml.safe_load((ROOT / "agentic_os/integrations/business/connector_capabilities.yaml").read_text())["provider_policies"]
    for name in ("whatsapp_business", "messenger", "instagram", "gmail"):
        assert set(raw[name]["data_use"]) == {c.value for c in DataClass}, name                  # stated in the table, not only defaulted
    assert not pols["telegram"].restricted and not pols["stripe"].restricted


def test_every_policy_operation_is_a_known_capability_of_a_registered_provider():
    audit = load_connector_capabilities()
    for p in load_provider_policies():
        if p.provider in audit["providers"]:
            known = {c.capability for c in provider_capabilities(p.provider)}
            assert set(p.supported_operations) <= known, p.provider


def test_a_restricted_provider_policy_that_allows_training_is_refused_at_load(tmp_path):
    from agentic_os.integration.provider_policy_table import _policy_from_node
    from runtime_contracts.integration import IntegrationContractError
    node = {"policy_version": "1", "restricted": True, "supported_operations": ["chat.message.send"],
            "data_use": {"embeddings": {"learning_allowed": True, "training_allowed": True, "learning_basis": "decision-1"}}}
    with pytest.raises(IntegrationContractError):
        _policy_from_node("x", node)
    node["restricted"] = False
    assert _policy_from_node("x", node).data_use_for(DataClass.EMBEDDINGS).training_allowed is True    # an unrestricted provider may say so explicitly


def pol(w, **kw):
    a = dict(tenant=T, binding_id="b-direct", provider="whatsapp_business", mode=ConnectivityMode.DIRECT, environment=Environment.PRODUCTION,
             operation="chat.message.send", recipient="+15550100", last_inbound_at=w.clock.t - 60)
    a.update(kw)
    return w.policies.evaluate(**a)


def test_inside_the_window_a_free_form_reply_is_allowed(w):
    d = pol(w)
    assert d.allowed and d.in_window is True and d.restricted is True


def test_outside_the_window_only_a_template_may_be_sent_and_its_class_and_cost_are_reported(w):
    stale = w.clock.t - 25 * 3600
    d = pol(w, last_inbound_at=stale)
    assert (d.allowed, d.code, d.in_window) == (False, "template_required", False)
    assert pol(w, last_inbound_at=None).code == "template_required"                  # business-initiated
    ok = pol(w, last_inbound_at=stale, template_class="utility")
    assert ok.allowed and ok.template_class == "utility" and ok.metered_by == "provider"
    assert pol(w, last_inbound_at=stale, template_class="newsletter").code == "unknown_template_class"


def test_a_provider_that_refuses_outside_the_window_refuses(w):
    w.bindings.put(binding("b-m", provider="messenger"), actor="o")
    d = pol(w, binding_id="b-m", provider="messenger", last_inbound_at=w.clock.t - 3 * 86400)
    assert (d.allowed, d.code) == (False, "outside_window")
    assert pol(w, binding_id="b-m", provider="messenger", last_inbound_at=w.clock.t - 60).allowed


def test_an_unsupported_operation_an_unknown_provider_and_a_missing_policy_are_refused(w):
    assert pol(w, operation="chat.broadcast.send").code == "unsupported_operation"
    assert pol(w, provider="nobody").code == "no_policy"


def test_quota_refusal_names_the_rule_and_when_to_retry(w):
    ev = dict(operation="chat.message.send", provider="telegram", binding_id="b-t", recipient="c1", last_inbound_at=None)
    assert pol(w, **ev, reserve=True).allowed
    second = pol(w, **ev, reserve=True)
    assert (second.allowed, second.code) == (False, "quota_exceeded:per_chat")
    assert 0 < second.retry_after_s <= 1.0
    assert pol(w, **{**ev, "recipient": "c2"}, reserve=True).allowed             # another chat has its own budget
    w.clock.t += 1.01
    assert pol(w, **ev, reserve=True).allowed                                     # the window slid


def test_a_check_before_approval_consumes_nothing_and_a_send_takes_the_slot(w):
    ev = dict(provider="telegram", binding_id="b-t", recipient="c1", last_inbound_at=None)
    for _ in range(5):
        assert pol(w, **ev, reserve=False).allowed
    assert pol(w, **ev, reserve=True).allowed and not pol(w, **ev, reserve=False).allowed


def test_concurrent_sends_cannot_both_take_the_last_slot(w):
    ev = dict(provider="telegram", binding_id="b-t", recipient="c9", last_inbound_at=None, reserve=True)
    gate, out = threading.Barrier(6), []

    def go():
        gate.wait()
        out.append(pol(w, **ev).allowed)
    ts = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out.count(True) == 1


def test_the_guard_refuses_a_send_over_quota_and_does_not_call_the_provider(w):
    w.bindings.put(binding("b-t", provider="telegram"), actor="o")
    w.consented(channel="telegram", via="b-t")
    p = Provider()
    mk = lambda k: w.effect(k, binding_id="b-t", provider="telegram", channel="telegram", last_inbound_at=None)
    assert w.outbox.execute(w.outbox.enqueue(mk("a")), p.send, w.guard) == SENT
    eid = w.outbox.enqueue(mk("b"))
    assert w.outbox.execute(eid, p.send, w.guard) == FAILED
    assert len(p.calls) == 1 and w.outbox.get(eid)["failure_code"] == "quota_exceeded:per_chat"


def test_the_guard_refuses_outside_the_window_without_a_template_before_the_call(w):
    w.consented()
    eid = w.outbox.enqueue(w.effect(last_inbound_at=w.clock.t - 30 * 3600))
    p = Provider()
    assert w.outbox.execute(eid, p.send, w.guard) == FAILED and p.calls == []
    assert w.outbox.get(eid)["failure_code"] == "template_required"
    assert w.guard.check_for_approval(w.effect("z", last_inbound_at=w.clock.t - 30 * 3600, template_class="utility")).allowed


def test_sandbox_and_production_are_distinct_environments(w):
    w.bindings.put(binding("b-sbx", environment=Environment.SANDBOX), actor="o")
    assert pol(w, binding_id="b-sbx", environment=Environment.SANDBOX).allowed


# ═══ tier mapping ════════════════════════════════════════════════════════════════════════════════════
def test_one_tier_mapping_for_every_connector_capability():
    assert [int(gateway_tier(t)) for t in range(5)] == [0, 0, 1, 2, 3]
    assert [connector_tier_of(RiskTier(r)) for r in range(4)] == [1, 2, 3, 4]
    assert int(gateway_tier(99)) == 3 and int(gateway_tier(-1)) == 3                  # unknown fails closed to the highest
    assert int(gateway_tier(1, write=True)) == 1                                       # a write is never READ
    for audit_provider in load_connector_capabilities()["providers"]:
        for cap in provider_capabilities(audit_provider):
            assert cap.gateway_tier == gateway_tier(cap.tier, write=cap.write)
            if cap.write:
                assert cap.gateway_tier >= RiskTier.BOUNDED_WRITE
            if not cap.write:
                assert cap.gateway_tier is RiskTier.READ
    refund = connector_capability("stripe", "billing.refund.execute")
    assert refund.gateway_tier is RiskTier.CRITICAL and refund.approval_policy.name == "MANDATORY"
    assert connector_capability("slack", "chat.message.send").gateway_tier is RiskTier.CONSEQUENTIAL
    assert approval_policy_for(2, write=True, human_required=True).name == "MANDATORY"


# ═══ bindings, grants, credentials ═══════════════════════════════════════════════════════════════════
def test_a_binding_id_cannot_become_a_different_provider_mode_or_environment(w):
    for change in ({"provider": "telegram"}, {"mode": ConnectivityMode.SELF_HOSTED}, {"environment": Environment.SANDBOX}):
        with pytest.raises(BindingChangeRefused):
            w.bindings.put(binding(**change), actor="owner")
    assert w.bindings.put(binding(credential_ref="ref/rotated"), actor="owner") is True       # a credential reference may change
    assert len(w.bindings.history(T, "b-direct")) == 2


def grant_terms(w, **kw):
    base = dict(grant_id="g1", operations=("chat.message.send",), spend_limit_minor=500, currency="USD", expires_at="2027-06-01T00:00:00Z",
                granted_by="owner", max_calls=2)
    base.update(kw)
    return StandingGrantTerms.for_binding(w.bindings.get(T, "b-direct"), **base)


def test_a_standing_grant_covers_its_operations_within_its_limits(w):
    w.bindings.grant(grant_terms(w), actor="owner")
    ok = w.bindings.evaluate(T, "g1", operation="chat.message.send", cost_minor=100)
    assert ok.allowed
    assert w.bindings.evaluate(T, "g1", operation="chat.template.send", cost_minor=0).reason.value == "operation_not_granted"
    assert w.bindings.evaluate(T, "g1", operation="chat.message.send", cost_minor=501).reason.value == "spend_limit_exceeded"
    w.bindings.evaluate(T, "g1", operation="chat.message.send", cost_minor=200, charge_effect_id="e1")
    w.bindings.evaluate(T, "g1", operation="chat.message.send", cost_minor=200, charge_effect_id="e2")
    assert w.bindings.evaluate(T, "g1", operation="chat.message.send", cost_minor=1, charge_effect_id="e3").reason.value == "call_limit_exceeded"
    assert w.bindings.usage(T, "g1") == (400, 2)
    w.bindings.revoke_grant(T, "g1", actor="owner", reason="stop")
    assert w.bindings.evaluate(T, "g1", operation="chat.message.send", cost_minor=1).reason.value == "revoked"


def test_a_grant_expires(w):
    w.bindings.grant(grant_terms(w, expires_at="2027-02-01T00:00:00Z"), actor="owner")
    assert w.bindings.evaluate(T, "g1", operation="chat.message.send", cost_minor=1, at=w.clock.t).allowed
    assert w.bindings.evaluate(T, "g1", operation="chat.message.send", cost_minor=1, at=w.clock.t + 30 * 86400).reason.value == "expired"


def test_switching_the_binding_requires_reauthorization_of_grants_and_of_consent(w):
    """The same capability on a new connection carries over neither the standing grant nor the consent captured through the old one."""
    w.bindings.grant(grant_terms(w), actor="owner")
    w.consented(via="b-direct")
    w.bindings.put(binding("b-managed", mode=ConnectivityMode.MANAGED, holder_id="svc"), actor="owner")
    on_old = w.effect("k-old", grant_id="g1")
    assert w.guard.check_for_approval(on_old).allowed
    on_new = w.effect("k-new", binding_id="b-managed", grant_id="g1")
    d = w.guard.check_for_approval(on_new)
    assert not d.allowed and d.code == "consent_binding_changed"                      # consent first: it was captured through the other binding
    w.consent.carry_over(T, "b-direct", "b-managed", actor="owner", evidence_ref="decision-4")
    d = w.guard.check_for_approval(on_new)
    assert not d.allowed and d.code == "grant_binding_changed"                        # the carried consent does not carry the grant
    w.bindings.grant(StandingGrantTerms.for_binding(w.bindings.get(T, "b-managed"), grant_id="g2", operations=("chat.message.send",),
                                                    spend_limit_minor=100, currency="USD", expires_at="2027-06-01T00:00:00Z", granted_by="owner"), actor="owner")
    assert w.guard.check_for_approval(w.effect("k-new2", binding_id="b-managed", grant_id="g2")).allowed          # explicit re-authorization works


def test_a_credential_change_under_the_same_id_voids_the_grant(w):
    w.bindings.grant(grant_terms(w), actor="owner")
    old_terms = grant_terms(w)
    w.bindings.put(binding(credential_ref="ref/other-account"), actor="owner")
    assert w.bindings.evaluate(T, "g1", operation="chat.message.send", cost_minor=1).reason.value == "binding_changed"
    with pytest.raises(BindingChangeRefused):
        w.bindings.grant(StandingGrantTerms(**{**{k: v for k, v in old_terms.canonical_form().items() if k != "version"}, "grant_id": "g-stale"}), actor="owner")


def test_a_revocation_is_never_scoped_to_a_binding(w):
    w.consented(via="b-direct")
    w.bindings.put(binding("b-self", mode=ConnectivityMode.SELF_HOSTED), actor="owner")
    w.consent.revoke(T, "+15550100", "whatsapp", "support", source="inbound_message", evidence_ref="m2")
    w.consent.carry_over(T, "b-direct", "b-self", actor="owner", evidence_ref="d1")
    assert w.consent.check(T, "+15550100", "whatsapp", "support", binding_id="b-self").reason == "revoked"
    w.consent.suppress(T, "+15550200", "whatsapp", source="s")
    assert w.consent.check(T, "+15550200", "whatsapp", "support", binding_id="b-self").reason == "suppressed"


def test_consent_captured_outside_any_binding_holds_for_every_binding(w):
    w.consent.grant(T, "+15550100", "whatsapp", "support", source="owner_entry", evidence_ref="paper-form-7")
    assert w.consent.check(T, "+15550100", "whatsapp", "support", binding_id="b-direct").allowed
    assert w.consent.check(T, "+15550100", "whatsapp", "support", binding_id="b-anything").allowed


def test_a_fresh_grant_through_the_new_binding_stands_on_its_own(w):
    w.consented(via="b-direct")
    w.bindings.put(binding("b-self", mode=ConnectivityMode.SELF_HOSTED), actor="o")
    assert w.consent.check(T, "+15550100", "whatsapp", "support", binding_id="b-self").reason == "binding_changed"
    w.clock.t += 10
    w.consent.grant(T, "+15550100", "whatsapp", "support", source="inbound_message", evidence_ref="msg-9", captured_via="b-self")
    assert w.consent.check(T, "+15550100", "whatsapp", "support", binding_id="b-self").allowed


def test_nothing_chooses_between_modes_for_the_caller(w):
    w.bindings.put(binding("b-managed", mode=ConnectivityMode.MANAGED, holder_id="svc"), actor="o")
    with pytest.raises(AmbiguousBinding):
        select_binding(w.bindings, T, "whatsapp_business")
    assert select_binding(w.bindings, T, "whatsapp_business", binding_id="b-managed").mode is ConnectivityMode.MANAGED
    with pytest.raises(NoBinding):
        select_binding(w.bindings, T, "telegram")
    with pytest.raises(NoBinding):
        select_binding(w.bindings, T, "telegram", binding_id="b-managed")


class Secrets(dict):
    pass


def test_a_missing_credential_never_falls_back_to_another_binding_mode_or_the_environment(w):
    direct = w.bindings.get(T, "b-direct")
    managed = binding("b-managed", mode=ConnectivityMode.MANAGED, holder_id="svc")
    store = Secrets({managed.credential_ref: "managed-credential-value"})                 # only the managed binding has a credential
    env = {"WHATSAPP_TOKEN": "deployment-held-value"}
    with pytest.raises(CredentialUnavailable) as e:
        resolve_credential(direct, store, environ=env)
    assert "b-direct" in str(e.value) and "managed" not in str(e.value).split("no other")[0]
    assert resolve_credential(managed, store) == "managed-credential-value"
    assert resolve_credential(direct, Secrets({direct.credential_ref: "own-credential-value"})) == "own-credential-value"      # and the reverse never happens


def test_an_environment_fallback_is_an_explicit_audited_opt_in(w):
    direct = w.bindings.get(T, "b-direct")
    audit = []
    fb = EnvFallback(env_name="WHATSAPP_TOKEN", authorized_by="owner", reason="migration window")
    got = resolve_credential(direct, Secrets(), env_fallback=fb, audit=audit.append, environ={"WHATSAPP_TOKEN": "deployment-held-value"})
    assert got == "deployment-held-value"
    assert audit and audit[0]["event"] == "credential.env_fallback" and audit[0]["level"] == "warning" and "warning" in audit[0]
    assert audit[0]["binding_id"] == "b-direct" and audit[0]["mode"] == "direct" and audit[0]["authorized_by"] == "owner"
    assert "deployment-held-value" not in str(audit)                                       # the value is never audited
    with pytest.raises(CredentialUnavailable):
        resolve_credential(direct, Secrets(), env_fallback=fb, environ={})              # an opt-in with nothing to read still fails


# ═══ the durable idempotency store ═══════════════════════════════════════════════════════════════════
@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path, clock):
    if request.param == "memory":
        return InMemoryIdempotencyStore(clock=clock)
    return SqliteIdempotencyStore(str(tmp_path / "idem.db"), clock=clock, lease_s=60)


def test_the_claim_protocol_is_the_same_on_both_stores(store):
    assert store.begin("t", "k", "A") == (NEW, None)
    assert store.begin("t", "k", "A") == (IN_PROGRESS, None) and store.begin("t", "k", "B") == (CONFLICT, None)
    store.complete("t", "k", "B", "stolen")
    assert store.begin("t", "k", "A")[0] == IN_PROGRESS
    store.complete("t", "k", "A", {"v": [1, 2], "n": None})
    state, res = store.begin("t", "k", "A")
    assert (state, res) == (REPLAY, {"v": [1, 2], "n": None}) and store.begin("t", "k", "B")[0] == CONFLICT
    assert store.begin("other", "k", "B") == (NEW, None)
    store.abandon("t", "k2", "A")
    assert store.begin("t", "k2", "A") == (NEW, None)
    store.abandon("t", "k2", "A")
    assert store.begin("t", "k2", "A") == (NEW, None)                     # released, so a retry may claim again


def test_ttl_applies_to_completed_entries(store, clock):
    store.begin("t", "k", "A")
    store.complete("t", "k", "A", 1)
    clock.t += store.ttl_s - 1
    assert store.begin("t", "k", "A")[0] == REPLAY
    clock.t += 2
    assert store.begin("t", "k", "A")[0] == NEW


def test_seed_is_a_reconciled_result_and_never_overrides_a_live_call(store):
    store.begin("t", "live", "A")
    store.seed("t", "live", "A", "x")
    assert store.begin("t", "live", "A")[0] == IN_PROGRESS
    store.seed("t", "k", "A", {"r": 1})
    assert store.begin("t", "k", "A") == (REPLAY, {"r": 1}) and store.begin("t", "k", "B")[0] == CONFLICT


def test_a_completed_result_survives_a_restart(tmp_path, clock):
    path = str(tmp_path / "i.db")
    a = SqliteIdempotencyStore(path, clock=clock)
    a.begin("t", "k", "A", write=True)
    a.complete("t", "k", "A", {"sent": True})
    a.close()
    b = SqliteIdempotencyStore(path, clock=clock)                          # a new process
    assert b.begin("t", "k", "A") == (REPLAY, {"sent": True})


def test_a_write_claim_orphaned_by_a_crash_is_never_released_by_time_but_a_read_claim_is(tmp_path, clock):
    path = str(tmp_path / "i.db")
    a = SqliteIdempotencyStore(path, clock=clock, lease_s=60)
    assert a.begin("t", "w", "A", write=True)[0] == NEW and a.begin("t", "r", "A", write=False)[0] == NEW
    a.close()                                                               # the process dies holding both
    b = SqliteIdempotencyStore(path, clock=clock, lease_s=60)
    assert b.begin("t", "w", "A", write=True)[0] == IN_PROGRESS
    clock.t += 3600
    assert b.begin("t", "w", "A", write=True)[0] == IN_PROGRESS            # an hour later the write is STILL not run again
    assert b.begin("t", "r", "A")[0] == NEW                                 # a read can be run again
    b.seed("t", "w", "A", {"reconciled": True})                             # an operator who established what happened settles it
    assert b.begin("t", "w", "A") == (REPLAY, {"reconciled": True})


def test_the_size_bound_never_evicts_a_completed_write_or_an_in_flight_claim(tmp_path, clock):
    from agentic_os.agent_gateway.idempotency import IdempotencyStoreFull
    s = SqliteIdempotencyStore(str(tmp_path / "i.db"), clock=clock, max_entries=2)
    s.begin("t", "w1", "A", write=True)
    s.complete("t", "w1", "A", 1)
    s.begin("t", "r1", "A")
    s.complete("t", "r1", "A", 2)
    s.begin("t", "r2", "A")                                                 # evicts the completed READ, not the write
    assert s.begin("t", "w1", "A")[0] == REPLAY
    with pytest.raises(IdempotencyStoreFull):
        s.begin("t", "r3", "A")                                             # w1 (write) and r2 (in flight) fill it


def test_a_result_that_cannot_be_stored_raises_so_the_gateway_releases_the_claim(tmp_path):
    from agentic_os.agent_gateway.idempotency import IdempotencyError
    s = SqliteIdempotencyStore(str(tmp_path / "i.db"))
    s.begin("t", "k", "A")
    with pytest.raises(IdempotencyError):
        s.complete("t", "k", "A", object())


WRITE = CapabilityManifest("crm.request_outreach_send", "Send outreach", CapabilityKind.DIRECT, permissions=("crm.write",),
                           risk_tier=RiskTier.CONSEQUENTIAL, side_effecting=True, idempotent=True, provider="crm")


class _Approve:
    def is_satisfied(self, request, manifest):
        return True


def _gateway(idem):
    calls = []

    def handler(request, envelope):
        calls.append(1)
        return HandlerResult(ok=True, output={"sent": True}, source_refs=("s",), evidence_refs=("e",))
    reg = CapabilityRegistry().register(WRITE, handler)
    return AgentGateway(registry=reg, authorize=lambda p, perm: perm == "crm.write", approvals=_Approve(), idempotency=idem), calls


def test_a_gateway_retry_after_a_restart_is_a_replay_not_a_second_send(tmp_path):
    gp = GatewayPrincipal(Principal("agent-user", "service", ("crm.write",), "acme"), client_id="c", scopes=())
    path = str(tmp_path / "idem.db")
    gw1, calls1 = _gateway(SqliteIdempotencyStore(path))
    first = gw1.invoke(GatewayRequest(gp, "crm.request_outreach_send", {"to": "x"}, idempotency_key="k1"))
    assert first.status is GatewayStatus.OK and calls1 == [1]
    gw2, calls2 = _gateway(SqliteIdempotencyStore(path))                   # the process restarted (or this is a second replica)
    second = gw2.invoke(GatewayRequest(gp, "crm.request_outreach_send", {"to": "x"}, idempotency_key="k1"))
    assert second.status is GatewayStatus.OK and calls2 == [] and second.request_id == first.request_id
    assert second.output == {"sent": True} and second.decision.risk_tier is RiskTier.CONSEQUENTIAL    # the stored result round-trips with its types
    other = gw2.invoke(GatewayRequest(gp, "crm.request_outreach_send", {"to": "y"}, idempotency_key="k1"))
    assert other.status is not GatewayStatus.OK and calls2 == []           # same key, different arguments: a conflict, never a replay


def test_the_store_is_selected_by_the_environment(tmp_path):
    assert idem_from_env({}) is None and idem_from_env({}, production=False) is None
    s = idem_from_env({"AGENTIC_OS_IDEMPOTENCY_DB": str(tmp_path / "a" / "i.db")})
    assert isinstance(s, SqliteIdempotencyStore)
    prod = idem_from_env({"AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "auth" / "authority.db")}, production=True)
    assert prod is not None and Path(prod._db.path) == tmp_path / "auth" / "idempotency.db"


# ═══ the capability-status file ══════════════════════════════════════════════════════════════════════
def test_the_capability_status_file_uses_the_four_classes_and_promotes_only_on_a_recorded_real_service_run():
    doc = yaml.safe_load((ROOT / "agentic_os/integrations/business/integration_status.yaml").read_text())
    assert doc["classes"] == ["fixture-tested", "real-service-tested", "provider-sandbox-tested", "production-verified"]
    seen = set()
    for it in doc["items"]:
        assert it["class"] in doc["classes"]
        label = f"{it['provider']}/{it['aspect']}"
        if it["class"] != "fixture-tested":
            # a promotion needs a recorded run, never a mock: which real service and version, which operations, which run, and the harness that does it
            assert it["class"] == "real-service-tested", f"{label}: no provider sandbox or production evidence exists"
            assert it.get("service") and it.get("recorded_run") and it.get("recorded_run") != "RUNID", f"{label}: names no service or no recorded run"
            assert it.get("operations") and set(it["operations"]) <= {"read", "write", "webhook"}, f"{label}: must say which operations ran"
            assert any(e.startswith("packaging/acceptance/real_services/") for e in it["evidence"]), f"{label}: the real-service harness is not in its evidence"
        assert it["evidence"] and all((ROOT / e).exists() for e in it["evidence"])
        seen.add((it["provider"], it["aspect"]))
    from agentic_os.integration.webhook_verifiers import PROVIDERS
    for name in PROVIDERS:
        assert (name, "webhook.ingress") in seen, f"{name} has a verifier and no status entry"
    for p in load_provider_policies():
        assert (p.provider, "provider_policy") in seen


def test_the_new_modules_import_nothing_from_the_enterprise_edition():
    import agentic_os.integration as pkg
    for f in ("webhook_verifiers", "durable_inbox", "webhook_route", "consent_store", "outbox", "bindings", "provider_policy_table", "tiers", "_sqlite"):
        text = (Path(pkg.__file__).parent / f"{f}.py").read_text()
        assert "agentic_os_enterprise" not in text
