"""Integration phase I-3: the standing-authorization compiler and its enforcement at execution.

FIXTURE-TESTED. Providers are in-test fakes, nothing is sent, no network is used. Identifiers are synthetic.
"""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import replace

import pytest

from agentic_os.integration.bindings import BindingStore
from agentic_os.integration.consent_store import ConsentStore
from agentic_os.integration.outbox import (
    CONFIRMED, FAILED, SENT, UNKNOWN, DefiniteFailure, Effect, EffectOutbox, LookupResult, OutboundGuard, SendOutcome,
)
from agentic_os.integration.provider_policy_table import PolicyEnforcer, QuotaLedger, load_provider_policies
from agentic_os.integration.standing_authorization import (
    NEVER_AUTOMATIC, ROUTINE_CLASSES, MODE_ENFORCE, MODE_SHADOW, OperationInfo, PolicyRefused, QuietHours, StandingAuthorizer, StandingPolicy,
    StandingStore, StaticDirectory, compile_policy, detect_never_automatic, registry_operation,
)
from agentic_os.mission.authority import AuthorityGuard, SqliteEnvelopeStore, SqliteLedger
from runtime_contracts.integration import ConnectivityBinding, ConnectivityMode, Environment, HolderKind
from runtime_contracts.integration._common import IntegrationContractError

T = "acme"
PEOPLE = [f"+1555010{n:04d}" for n in range(60)]
EXPIRY = "2027-03-01T00:00:00Z"            # about six weeks after the fixed clock below


class Clock:
    def __init__(self, t=1_800_000_000.0):          # 2027-01-15T08:00:00Z
        self.t = t

    def __call__(self):
        return self.t


def binding(bid="b-direct", provider="whatsapp_business", mode=ConnectivityMode.DIRECT, **kw):
    base = dict(binding_id=bid, tenant=T, provider=provider, mode=mode, credential_ref=f"ref/{bid}",
                holder_kind=HolderKind.CUSTOMER if mode is not ConnectivityMode.MANAGED else HolderKind.MANAGED_SERVICE, holder_id="holder-1")
    base.update(kw)
    return ConnectivityBinding(**base)


class World:
    def __init__(self, tmp, clock, *, operations=registry_operation):
        self.tmp, self.clock = tmp, clock
        self.consent = ConsentStore(str(tmp / "consent.db"), clock=clock)
        self.bindings = BindingStore(str(tmp / "bindings.db"), clock=clock)
        self.quota = QuotaLedger(str(tmp / "quota.db"))
        self.policies = PolicyEnforcer(load_provider_policies(), self.quota, clock=clock)
        self.authority = AuthorityGuard(SqliteEnvelopeStore(str(tmp / "authority.db")), SqliteLedger(str(tmp / "authority.db.usage")), clock=clock)
        self.store = StandingStore(str(tmp / "standing.db"), clock=clock)
        self.directory = StaticDirectory({"existing_customers": PEOPLE})
        self.standing = StandingAuthorizer(self.store, self.authority, self.bindings, directory=self.directory, operations=operations, clock=clock)
        self.guard = OutboundGuard(bindings=self.bindings, policies=self.policies, consent=self.consent, clock=clock, standing=self.standing)
        self.outbox = EffectOutbox(str(tmp / "outbox.db"), clock=clock)
        self.bindings.put(binding(), actor="owner")
        self.n = 0

    def policy(self, pid="p1", **kw):
        b = self.bindings.get(T, kw.pop("binding_id", "b-direct"))
        base = dict(policy_id=pid, channel="whatsapp", recipient_selector="existing_customers", message_classes=("appointment_reminder",),
                    operations=("chat.message.send",), max_calls=10, spend_limit_minor=100, currency="USD", expires_at=EXPIRY, granted_by="owner")
        base.update(kw)
        return StandingPolicy.for_binding(b, **base)

    def register(self, pid="p1", **kw):
        p = self.policy(pid, **kw)
        self.standing.register(p, actor="owner")
        return p

    def person(self, purpose="appointment"):
        self.n += 1
        who = PEOPLE[self.n]
        self.consent.grant(T, who, "whatsapp", purpose, source="inbound_message", evidence_ref=f"msg-{self.n}", captured_via="b-direct")
        return who

    def effect(self, key=None, *, pid="p1", subject=None, cost=25, **kw):
        subject = subject or self.person(kw.get("purpose", "appointment"))
        base = dict(tenant=T, binding_id="b-direct", provider="whatsapp_business", operation="chat.message.send", idempotency_key=key or f"k{self.n}-{subject}",
                    payload={"text": "Your appointment is tomorrow at 10:00."}, subject=subject, channel="whatsapp", purpose="appointment",
                    last_inbound_at=self.clock.t - 60, grant_id=pid, message_class="appointment_reminder", cost_minor=cost, cost_declared=True)
        base.update(kw)
        return Effect(**base)

    def run(self, effect, provider):
        eid = self.outbox.enqueue(effect)
        return eid, self.outbox.execute(eid, provider.send, self.guard)


class Provider:
    def __init__(self, answer="sent"):
        self.calls, self.answer = [], answer
        self.lock = threading.Lock()

    def send(self, effect, token):
        with self.lock:
            self.calls.append(effect.idempotency_key)
        if self.answer == "sent":
            return SendOutcome("sent", provider_ref="pm-1")
        if self.answer == "rejected":
            raise DefiniteFailure("invalid recipient")
        raise TimeoutError("read timed out after the request was written")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def w(tmp_path, clock):
    return World(tmp_path, clock)


def code(w, eid):
    return w.outbox.get(eid)["failure_code"]


def spent(w, pid="p1"):
    used = w.authority.ledger.used(f"standing/{T}/{pid}")
    return int(used.get("g0:amount", 0)), int(used.get("g0:calls", 0))


# ═══ the policy and its compilation ══════════════════════════════════════════════════════════════════
def test_a_policy_compiles_into_an_authority_envelope_with_the_binding_fingerprint_as_a_selector(w):
    p = w.policy(rate_calls=3, rate_window_s=60, per_action_cap_minor=40)
    env = compile_policy(p, w.bindings.get(T, "b-direct"))
    g = env.grants[0]
    res = dict(g.resources)
    assert g.capability == "chat.message.send" and g.max_calls == 10 and g.max_total_amount == 100.0 and g.max_amount == 40.0
    assert g.rate_calls == 3 and g.rate_window_s == 60.0 and g.amount_param == "cost_minor"
    assert res["binding_fingerprint"] == (w.bindings.get(T, "b-direct").authority_fingerprint(),)
    assert res["message_class"] == ("appointment_reminder",) and res["channel"] == ("whatsapp",) and res["recipient_selector"] == ("existing_customers",)
    assert env.tenant == T and env.may_delegate is False and env.expires_at > 1_800_000_000 and env.mission_id == f"standing/{T}/p1"
    assert env.digest() == compile_policy(p, w.bindings.get(T, "b-direct")).digest()          # deterministic


def test_the_eligible_routine_classes_are_one_table_and_never_automatic_classes_are_not_in_it():
    assert set(ROUTINE_CLASSES) == {"acknowledgement", "appointment_confirmation", "appointment_reminder", "approved_quote_followup", "missing_info_request",
                                    "agreed_action_reminder"}
    assert set(NEVER_AUTOMATIC) == {"custom_pricing", "discount", "contractual_commitment", "dispute", "sensitive_financial", "unusual_promise"}
    assert not set(ROUTINE_CLASSES) & set(NEVER_AUTOMATIC)


@pytest.mark.parametrize("cls", NEVER_AUTOMATIC)
def test_a_policy_naming_a_never_automatic_class_cannot_be_written(w, cls):
    with pytest.raises(IntegrationContractError, match="never automatic"):
        w.policy(message_classes=(cls,))


@pytest.mark.parametrize("kw,match", [
    (dict(message_classes=("newsletter",)), "not an eligible routine class"),
    (dict(message_classes=()), "message classes"),
    (dict(operations=()), "operations"),
    (dict(operations=("chat.*",)), "identifier"),
    (dict(max_calls=0), "total bound"),
    (dict(expires_at="never"), "ISO 8601"),
    (dict(expires_at="2027-03-01T00:00:00"), "UTC offset"),
    (dict(recipient_selector="everyone"), "recipient_selector"),
    (dict(spend_limit_minor=-1), "minor units"),
    (dict(mode="whenever"), "mode"),
])
def test_a_policy_must_be_bounded_explicit_and_expiring(w, kw, match):
    with pytest.raises(IntegrationContractError, match=match):
        w.policy(**kw)


def test_an_operation_the_registry_does_not_know_is_refused_not_assumed(tmp_path, clock):
    w = World(tmp_path, clock)
    w.bindings.put(binding("b-tg", "telegram"), actor="owner")
    with pytest.raises(PolicyRefused) as e:
        w.standing.register(w.policy("p-tg", binding_id="b-tg"), actor="owner")
    assert e.value.code == "operation_not_registered"


def test_a_mandatory_tier_operation_can_never_be_standing(w):
    w.bindings.put(binding("b-stripe", "stripe", credential_ref="ref/stripe"), actor="owner")
    with pytest.raises(PolicyRefused) as e:
        w.standing.register(w.policy("p-refund", binding_id="b-stripe", operations=("billing.refund.execute",), channel="api"), actor="owner")
    assert e.value.code == "mandatory_tier"
    w.bindings.put(binding("b-apollo", "apollo", credential_ref="ref/apollo"), actor="owner")
    with pytest.raises(PolicyRefused) as e:                           # human_required in the registry
        w.standing.register(w.policy("p-act", binding_id="b-apollo", operations=("outreach.sequence.activate",), channel="email"), actor="owner")
    assert e.value.code == "mandatory_tier"


def test_a_read_needs_no_standing_grant(w):
    w.bindings.put(binding("b-slack", "slack", credential_ref="ref/slack"), actor="owner")
    with pytest.raises(PolicyRefused) as e:
        w.standing.register(w.policy("p-read", binding_id="b-slack", operations=("chat.message.read",), channel="slack"), actor="owner")
    assert e.value.code == "not_a_write"


def test_a_policy_written_against_a_stale_binding_or_in_the_past_is_refused(w, clock):
    p = w.policy()
    w.bindings.put(binding(credential_ref="ref/rotated"), actor="owner")                 # the binding changed after the owner read it
    with pytest.raises(PolicyRefused) as e:
        w.standing.register(p, actor="owner")
    assert e.value.code == "binding_changed"
    clock.t = 1_900_000_000.0
    with pytest.raises(PolicyRefused) as e:
        w.standing.register(w.policy("p-late"), actor="owner")
    assert e.value.code == "already_expired"


def test_a_changed_policy_is_a_new_policy(w):
    w.register()
    with pytest.raises(PolicyRefused) as e:
        w.register(spend_limit_minor=9999)
    assert e.value.code == "policy_exists"


# ═══ enforcement at execution ════════════════════════════════════════════════════════════════════════
def test_a_covered_routine_send_goes_out_and_is_accounted(w):
    w.register()
    p = Provider()
    eid, st = w.run(w.effect(), p)
    assert st == SENT and len(p.calls) == 1
    assert spent(w) == (25, 1)
    assert w.authority.ledger.lease_state(eid) == "settled"
    assert [r["outcome"] for r in w.store.decisions(T, "p1")] == ["allow"]


def test_consent_is_checked_at_execution_whatever_the_standing_policy_says(w):
    w.register()
    p = Provider()
    e = w.effect(subject=PEOPLE[50])                                  # nobody recorded this person's consent
    eid, st = w.run(e, p)
    assert st == FAILED and code(w, eid) == "consent_no_record" and p.calls == []
    assert spent(w) == (0, 0)


def test_opt_out_after_approval_blocks_the_standing_send(w):
    w.register()
    e = w.effect()
    assert w.guard.check_for_approval(e).allowed                       # approved while consent held
    eid = w.outbox.enqueue(e)
    w.consent.suppress(T, e.subject, "whatsapp", reason="STOP", source="inbound_message", evidence_ref="msg-stop")
    p = Provider()
    assert w.outbox.execute(eid, p.send, w.guard) == FAILED
    assert code(w, eid) == "consent_suppressed" and p.calls == [] and spent(w) == (0, 0)


def test_revoke_after_approval_blocks_the_send_at_once_and_is_audited(w):
    w.register()
    e = w.effect()
    assert w.guard.check_for_approval(e).allowed
    eid = w.outbox.enqueue(e)
    w.standing.revoke(T, "p1", actor="owner", reason="changed my mind")
    p = Provider()
    assert w.outbox.execute(eid, p.send, w.guard) == FAILED
    assert code(w, eid) == "standing_revoked" and p.calls == []
    ev = [(x["event"], x["actor"], x["reason"]) for x in w.store.events(T, "p1")]
    assert ("revoked", "owner", "changed my mind") in ev and w.store.verify_chain()
    assert w.standing.status(T, "p1")["state"] == "revoked"


def test_a_revocation_between_the_reservation_and_the_call_returns_the_allowance(w):
    """The last-moment re-read: revoke after the guard reserved but before dispatch."""
    w.register()
    e = w.effect()
    eid = w.outbox.enqueue(e)
    verdict = w.guard.check_before_send(w.outbox.effect_of(eid))
    assert verdict.allowed and verdict.lease_id and spent(w) == (25, 1)
    w.standing.revoke(T, "p1", actor="owner")
    after = w.guard.begin_dispatch(e, verdict)
    assert not after.allowed and after.code == "standing_revoked"
    assert spent(w) == (0, 0) and w.authority.ledger.lease_state(eid) == "released"


def test_the_kill_switch_is_immediate_audited_and_reversible_only_by_resume(w):
    w.register()
    p = Provider()
    assert w.run(w.effect(), p)[1] == SENT
    w.standing.kill(T, "p1", actor="owner", reason="incident")
    eid, st = w.run(w.effect(), p)
    assert st == FAILED and code(w, eid) == "standing_killed" and len(p.calls) == 1
    assert w.standing.status(T, "p1")["state"] == "killed"
    w.standing.resume(T, "p1", actor="owner", reason="all clear")
    assert w.run(w.effect(), p)[1] == SENT
    assert [x["event"] for x in w.store.events(T, "p1")] == ["registered", "killed", "resumed"]


def test_the_tenant_kill_switch_stops_every_policy(w):
    w.register("p1")
    w.register("p2", message_classes=("acknowledgement",))
    w.standing.kill(T, actor="owner")
    p = Provider()
    eid, st = w.run(w.effect(pid="p1"), p)
    eid2, st2 = w.run(w.effect(pid="p2", message_class="acknowledgement", purpose="service"), p)
    assert (st, st2) == (FAILED, FAILED) and code(w, eid) == code(w, eid2) == "standing_killed" and p.calls == []


def test_an_expired_policy_authorizes_nothing(w, clock):
    w.register(expires_at="2027-01-16T00:00:00Z")
    e = w.effect(template_class="utility")                 # a template may be sent outside the provider window, so only the policy's expiry is in question
    assert w.guard.check_for_approval(e).allowed
    clock.t += 24 * 3600
    eid, st = w.run(e, Provider())
    assert st == FAILED and code(w, eid) == "standing_expired"
    assert w.standing.status(T, "p1")["state"] == "expired"


def test_spend_is_limited_persisted_and_exhaustion_denies(w, tmp_path, clock):
    w.register(spend_limit_minor=100, per_action_cap_minor=40)
    p = Provider()
    results = [w.run(w.effect(cost=40), p) for _ in range(3)]
    assert [s for _, s in results] == [SENT, SENT, FAILED] and code(w, results[2][0]) == "standing_spend_exhausted"
    assert spent(w) == (80, 2)
    assert w.run(w.effect(cost=20), p)[1] == SENT                      # exactly the rest fits
    assert w.run(w.effect(cost=1), p)[1] == FAILED
    # the accounting is in the durable ledger: a new process sees it
    again = World(tmp_path, clock)
    again.n = 40                                                   # other recipients than the ones already sent to
    assert again.authority.ledger.used(f"standing/{T}/p1")["g0:amount"] == 100.0
    eid, st = again.run(again.effect(cost=1, key="after-restart"), Provider())
    assert st == FAILED and code(again, eid) == "standing_spend_exhausted"
    assert again.standing.status(T, "p1")["spend_left_minor"] == 0


def test_the_per_action_cost_cap_is_enforced(w):
    w.register(spend_limit_minor=1000, per_action_cap_minor=50)
    eid, st = w.run(w.effect(cost=60), Provider())
    assert st == FAILED and code(w, eid) == "standing_cost_cap_exceeded"


def test_call_limit_and_rate_limit(w, clock):
    w.register(max_calls=2, spend_limit_minor=0, rate_calls=1, rate_window_s=3600)
    p = Provider()
    assert w.run(w.effect(cost=0), p)[1] == SENT
    eid, st = w.run(w.effect(cost=0), p)
    assert st == FAILED and code(w, eid) == "standing_rate_limit"
    clock.t += 3601
    assert w.run(w.effect(cost=0), p)[1] == SENT
    clock.t += 3601
    eid, st = w.run(w.effect(cost=0), p)
    assert st == FAILED and code(w, eid) == "standing_call_limit"


def test_concurrent_use_cannot_overspend(tmp_path, clock):
    w = World(tmp_path, clock)
    w.register(spend_limit_minor=100, per_action_cap_minor=20, max_calls=50)
    p = Provider()
    efx = [w.effect(cost=20) for _ in range(14)]
    ids = [w.outbox.enqueue(e) for e in efx]
    out, barrier = [], threading.Barrier(len(ids))

    def go(eid):
        barrier.wait()
        out.append(w.outbox.execute(eid, p.send, w.guard))

    ts = [threading.Thread(target=go, args=(i,)) for i in ids]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out.count(SENT) == 5 and out.count(FAILED) == 9 and len(p.calls) == 5
    assert spent(w) == (100, 5)


def test_a_provider_refusal_returns_the_allowance_and_an_unknown_outcome_keeps_it(w):
    w.register(spend_limit_minor=100)
    eid, st = w.run(w.effect(cost=30), Provider("rejected"))
    assert st == FAILED and spent(w) == (0, 0) and w.authority.ledger.lease_state(eid) == "released"
    eid2, st2 = w.run(w.effect(cost=30), Provider("timeout"))
    assert st2 == UNKNOWN and spent(w) == (30, 1) and w.authority.ledger.lease_state(eid2) == "unknown"


def test_reconcile_settles_or_returns_the_unknown_allowance(w):
    w.register(spend_limit_minor=100)
    e1, e2 = w.effect(cost=30), w.effect(cost=30)
    i1, _ = w.run(e1, Provider("timeout"))
    i2, _ = w.run(e2, Provider("timeout"))
    assert spent(w) == (60, 2)
    assert w.outbox.reconcile(i1, lambda e: LookupResult(True, "pm-9"), w.guard) == CONFIRMED
    assert w.outbox.reconcile(i2, lambda e: LookupResult(False), w.guard) == FAILED
    assert spent(w) == (30, 1)
    assert w.authority.ledger.lease_state(i1) == "settled" and w.authority.ledger.lease_state(i2) == "released"


def test_a_reservation_has_one_dispatch_door(w):
    w.register()
    e = w.effect()
    eid = w.outbox.enqueue(e)
    v = w.guard.check_before_send(w.outbox.effect_of(eid))
    assert w.guard.begin_dispatch(e, v).allowed
    again = w.guard.begin_dispatch(e, v)
    assert not again.allowed and again.code == "standing_lease_unavailable"


# ── the binding ──────────────────────────────────────────────────────────────────────────────────────
def test_switching_the_binding_voids_the_grant_and_needs_a_fresh_authorization(w):
    w.register(spend_limit_minor=100)
    p = Provider()
    assert w.run(w.effect(cost=30), p)[1] == SENT
    # the same provider through a managed connection: another binding, another authority
    w.bindings.put(binding("b-managed", mode=ConnectivityMode.MANAGED), actor="owner")
    w.consent.carry_over(T, "b-direct", "b-managed", actor="owner", evidence_ref="decision-1")           # consent carried explicitly; the grant is NOT
    eid, st = w.run(w.effect(binding_id="b-managed", cost=30), p)
    assert st == FAILED and code(w, eid) == "standing_binding_changed"
    # a changed credential reference on the SAME binding id is a changed fingerprint too
    w.bindings.put(binding(credential_ref="ref/rotated"), actor="owner")
    eid2, st2 = w.run(w.effect(cost=30), p)
    assert st2 == FAILED and code(w, eid2) == "standing_binding_changed"
    assert w.standing.status(T, "p1")["state"] == "needs_reauthorization"
    # fresh authorization: a new policy against the binding as it is now; the old spend does not transfer, nor does the old policy revive
    w.register("p-new")
    e3 = w.effect(pid="p-new", cost=30)
    assert w.run(e3, p)[1] == SENT and spent(w, "p-new") == (30, 1) and spent(w, "p1") == (30, 1)
    assert w.run(w.effect(pid="p1", cost=30), p)[1] == FAILED


def test_the_environment_is_part_of_the_authority(w):
    w.bindings.put(binding("b-sbx", environment=Environment.SANDBOX), actor="owner")
    w.register("p-sbx", binding_id="b-sbx")
    w.bindings.put(binding("b-sbx", environment=Environment.PRODUCTION), actor="owner") if False else None   # environment cannot change under one id
    from agentic_os.integration.bindings import BindingChangeRefused
    with pytest.raises(BindingChangeRefused):
        w.bindings.put(binding("b-sbx", environment=Environment.PRODUCTION), actor="owner")


# ── what a standing policy can never cover ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("cls", NEVER_AUTOMATIC)
def test_a_never_automatic_class_is_refused_at_execution_however_it_is_declared(w, cls):
    w.register(message_classes=("appointment_reminder", "acknowledgement"))
    p = Provider()
    eid, st = w.run(w.effect(message_class=cls), p)
    assert st == FAILED and code(w, eid) == "standing_never_automatic" and p.calls == []
    eid, st = w.run(w.effect(content_flags=(cls,)), p)                            # a routine class that carries a never-automatic flag
    assert st == FAILED and code(w, eid) == "standing_never_automatic" and p.calls == [] and spent(w) == (0, 0)


@pytest.mark.parametrize("text", [
    "As a thank you, here is a discount of 15% off your next visit.",
    "We can offer a custom pricing arrangement for you.",
    "We guarantee delivery by Friday no matter what.",
    "Your invoice is overdue and will go to collections.",
    "Regarding your chargeback dispute,",
    "We promise a lifetime warranty.",
])
def test_a_routine_label_does_not_launder_a_never_automatic_text(w, text):
    w.register()
    eid, st = w.run(w.effect(payload={"text": text}), Provider())
    assert st == FAILED and code(w, eid) == "standing_never_automatic"
    assert detect_never_automatic({"text": text})


def test_the_content_scan_only_adds_refusals(w):
    assert detect_never_automatic({"text": "Your appointment is tomorrow at 10:00."}) == ()
    assert detect_never_automatic({"nested": {"deep": ["see you soon", "10% off"]}}) == ("discount",)


def test_a_standing_send_must_declare_an_eligible_granted_class_and_a_routine_purpose(w):
    w.register(message_classes=("appointment_reminder",))
    p = Provider()
    for kw, want in [(dict(message_class=""), "standing_message_class_required"),
                     (dict(message_class="newsletter"), "standing_class_not_eligible"),
                     (dict(message_class="acknowledgement", purpose="service"), "standing_class_not_granted"),
                     (dict(purpose="marketing"), "standing_purpose_not_routine")]:
        eid, st = w.run(w.effect(**kw), p)
        assert st == FAILED and code(w, eid) == want, (kw, code(w, eid))
    # the consent for a marketing purpose exists, and the standing policy still refuses it
    who = PEOPLE[55]
    w.consent.grant(T, who, "whatsapp", "marketing", source="form", evidence_ref="form-1")
    eid, st = w.run(w.effect(subject=who, purpose="marketing"), p)
    assert st == FAILED and code(w, eid) == "standing_purpose_not_routine" and p.calls == []


def test_an_operation_that_became_mandatory_after_the_policy_was_written_is_refused(tmp_path, clock):
    flip = {"human": False}

    def ops(provider, op):
        i = registry_operation(provider, op)
        return replace(i, human_required=flip["human"]) if i else None

    w = World(tmp_path, clock, operations=ops)
    w.register()
    flip["human"] = True
    eid, st = w.run(w.effect(), Provider())
    assert st == FAILED and code(w, eid) == "standing_mandatory_tier"


def test_the_recipient_must_be_in_the_selector_and_there_must_be_a_directory(w, tmp_path, clock):
    w.register()
    stranger = "+15559990000"
    w.consent.grant(T, stranger, "whatsapp", "appointment", source="inbound_message", evidence_ref="m")
    eid, st = w.run(w.effect(subject=stranger), Provider())
    assert st == FAILED and code(w, eid) == "standing_recipient_not_selected"
    w.standing.directory = None
    eid, st = w.run(w.effect(), Provider())
    assert st == FAILED and code(w, eid) == "standing_recipient_not_selected"          # no registry of customers: nothing is authorized


def test_the_channel_and_operation_are_the_policys(w):
    w.register()
    w.consent.grant(T, PEOPLE[51], "sms", "appointment", source="form", evidence_ref="f")
    eid, st = w.run(w.effect(subject=PEOPLE[51], channel="sms"), Provider())
    assert st == FAILED and code(w, eid) == "standing_channel_not_granted"
    d = w.standing.authorize(w.effect(operation="chat.message.broadcast"), cost_minor=0, execution=False)        # (the provider policy would refuse it first in the guard)
    assert d.code == "standing_operation_not_granted"


def test_quiet_hours_refuse_inside_and_allow_outside(w, clock):
    w.register(quiet_hours=QuietHours("07:30", "09:00", "UTC"))                          # the fixed clock is 08:00 UTC
    p = Provider()
    eid, st = w.run(w.effect(), p)
    assert st == FAILED and code(w, eid) == "standing_quiet_hours"
    clock.t += 2 * 3600                                                                   # 10:00
    assert w.run(w.effect(), p)[1] == SENT
    assert QuietHours("22:00", "07:00", "UTC").contains(1_800_000_000 - 9 * 3600)         # an overnight window: 23:00
    assert not QuietHours("22:00", "07:00", "UTC").contains(1_800_000_000)               # 08:00
    with pytest.raises(IntegrationContractError):
        QuietHours("22:00", "07:00", "Not/AZone")


# ── provider restrictions apply in addition to the grant ─────────────────────────────────────────────
def test_the_provider_window_applies_to_a_standing_send_too(w):
    w.register()
    eid, st = w.run(w.effect(last_inbound_at=w.clock.t - 3 * 24 * 3600), Provider())
    assert st == FAILED and code(w, eid) == "template_required" and spent(w) == (0, 0)


def test_a_provider_quota_refusal_returns_the_standing_allowance(w):
    w.register(spend_limit_minor=100)
    p = Provider()
    who = w.person()
    assert w.run(w.effect(subject=who, cost=20), p)[1] == SENT
    eid, st = w.run(w.effect(subject=who, cost=20, idempotency_key="again"), p)           # WhatsApp: one message per recipient per 6 s
    assert st == FAILED and code(w, eid).startswith("quota_exceeded")
    assert spent(w) == (20, 1) and w.authority.ledger.lease_state(eid) is None             # refused in the read-only pass: nothing was reserved
    # a quota that fills up between the read-only pass and the reservation (another sender took the slot) returns the standing allowance
    real = w.policies.evaluate

    def racing(**kw):
        return real(**kw) if not kw.get("reserve") else replace(real(**kw), allowed=False, code="quota_exceeded:race", reason="another sender took the slot")

    w.policies.evaluate = racing
    eid2, st2 = w.run(w.effect(cost=20), p)
    assert st2 == FAILED and code(w, eid2) == "quota_exceeded:race"
    assert spent(w) == (20, 1) and w.authority.ledger.lease_state(eid2) == "released"


def test_a_metered_provider_with_an_unknown_price_cannot_be_held_to_a_spend_limit(w):
    w.register()
    eid, st = w.run(w.effect(cost=0, cost_declared=False), Provider())
    assert st == FAILED and code(w, eid) == "standing_cost_unknown"
    assert w.run(w.effect(cost=0, cost_declared=True), Provider())[1] == SENT              # an explicit zero is the sender's statement


def test_a_currency_mismatch_is_refused(w):
    w.register(currency="EUR")
    eid, st = w.run(w.effect(cost=10), Provider())
    assert st == FAILED and code(w, eid) == "standing_currency_mismatch"


# ── shadow mode ──────────────────────────────────────────────────────────────────────────────────────
def test_a_shadow_policy_records_what_it_would_allow_and_authorizes_nothing(w):
    w.register(mode=MODE_SHADOW)
    p = Provider()
    eid, st = w.run(w.effect(), p)
    assert st == FAILED and code(w, eid) == "standing_shadow" and p.calls == [] and spent(w) == (0, 0)
    for _ in range(2):                                                                     # the approval path asks what the policy would have done
        w.standing.shadow_evaluate(w.effect(cost=30), cost_minor=30)
    w.standing.shadow_evaluate(w.effect(message_class="discount"), cost_minor=0)
    rep = w.standing.shadow_report(T, "p1")
    assert rep["evaluated"] == 4 and rep["would_allow"] == 3 and rep["would_spend_minor"] == 85 and rep["by_code"].get("standing_never_automatic") == 1
    assert w.standing.status(T, "p1")["state"] == "shadow"
    w.standing.set_mode(T, "p1", MODE_ENFORCE, actor="owner", reason="reviewed the shadow report")
    assert w.run(w.effect(), p)[1] == SENT and w.standing.status(T, "p1")["state"] == "active"


def test_a_revoked_shadow_policy_still_says_revoked(w):
    w.register(mode=MODE_SHADOW)
    w.standing.revoke(T, "p1", actor="owner")
    d = w.standing.authorize(w.effect(), cost_minor=0, execution=True)
    assert d.code == "standing_revoked" and not d.shadow


# ── approval-time check is read only ─────────────────────────────────────────────────────────────────
def test_the_approval_check_reserves_nothing_but_sees_exhaustion(w):
    w.register(spend_limit_minor=30)
    e = w.effect(cost=20)
    for _ in range(5):
        assert w.guard.check_for_approval(e).allowed
    assert spent(w) == (0, 0)
    assert w.run(w.effect(cost=20), Provider())[1] == SENT
    d = w.guard.check_for_approval(w.effect(cost=20))
    assert not d.allowed and d.code == "standing_spend_exhausted"


# ── isolation, audit, independence ───────────────────────────────────────────────────────────────────
def test_another_tenants_policy_is_not_visible(w):
    w.register()
    other = replace(w.effect(), tenant="other-tenant")
    d = w.standing.authorize(other, cost_minor=0, execution=False)
    assert d.code == "standing_no_policy"
    assert w.store.policy("other-tenant", "p1") is None


def test_control_events_are_append_only_and_hash_chained(w):
    w.register()
    w.standing.kill(T, "p1", actor="owner")
    w.standing.resume(T, "p1", actor="owner")
    w.run(w.effect(), Provider())
    assert w.store.verify_chain()
    c = sqlite3.connect(str(w.tmp / "standing.db"))
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        c.execute("UPDATE standing_events SET actor='someone-else'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        c.execute("DELETE FROM standing_decisions")
    c.close()


def test_every_decision_is_audited_with_its_code(w):
    w.register()
    p = Provider()
    w.run(w.effect(), p)
    w.run(w.effect(message_class="discount"), p)
    rows = w.store.decisions(T, "p1")
    assert [(r["outcome"], r["code"]) for r in rows if r["phase"] == "execution"] == [("allow", "ok"), ("deny", "standing_never_automatic")]


def test_standing_authorization_takes_no_context_input(w):
    import inspect
    for fn in (w.standing.authorize, w.standing.shadow_evaluate, w.guard.check):
        assert not [n for n in inspect.signature(fn).parameters if "context" in n or "preference" in n], fn


def test_an_effect_without_a_grant_is_unchanged_by_the_standing_layer(w):
    p = Provider()
    e = w.effect(pid="")
    eid, st = w.run(e, p)
    assert st == SENT and spent(w) == (0, 0) and w.store.decisions(T, "p1") == []


def test_the_status_of_a_policy_for_an_owner(w):
    w.register(spend_limit_minor=100, max_calls=4)
    w.run(w.effect(cost=30), Provider())
    s = w.standing.status(T, "p1")
    assert s["state"] == "active" and s["calls_left"] == 3 and s["spend_left_minor"] == 70 and s["needs_reauthorization"] is False
    assert s["recipient_selector"] == "existing_customers" and s["message_classes"] == ["appointment_reminder"]
    assert w.standing.status(T, "missing") is None
