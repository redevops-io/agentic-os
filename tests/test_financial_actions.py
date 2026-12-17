"""The kernel's financial-action contract, unit level (no connectors import): the request rules, the derived key, the outcome mapping, the
receipt mapping, the Mission Runtime disposition, the deployment location of the refund state and the action ledger's rules. The same
path against the REAL hardened Stripe adapter is tests/test_financial_actions_stripe.py."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping

import pytest

from agentic_os.integrations.business.receipts import VerificationState, to_action_receipt, verify_step
from agentic_os.integrations.execution import GovernedEnvelope, MissionRun, StepRun
from agentic_os.integrations.financial import (
    OPEN_MONEY_SAFETY_GATES, FinancialActionLedger, FinancialActionRefused, FinancialActions, FinancialOutcome, FinancialReceipt,
    RefundRequest, Trigger, build_refund_request, mission_disposition, refund_idempotency_key, refund_pin_store_path)

ENV = GovernedEnvelope("sha256:" + "0" * 64, "billing.refund.execute", "stripe", 4)
PLAN = "sha256:" + "b" * 64


def _req(**kw):
    base = dict(mission_id="mission-1", action_id="refund-1", currency="usd", plan_digest=PLAN, approval_ref="approval-0001",
                amount=400, charge="ch_TEST123")
    base.update(kw)
    return build_refund_request(**base)


# ── the request ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_key_formula_matches_the_shared_test_vector():
    assert refund_idempotency_key("m", "a") == "refund-5db0040dce527dd27c5198c163b43b2f79b2aac0"
    assert _req().idempotency_key == refund_idempotency_key("mission-1", "refund-1")


def test_the_key_is_stable_and_independent_of_the_attempt():
    a, b = _req(), _req()
    assert a.idempotency_key == b.idempotency_key and a.digest == b.digest
    assert _req(action_id="refund-2").idempotency_key != a.idempotency_key


@pytest.mark.parametrize("kw, reason", [
    (dict(amount=None), "amount_required"),
    (dict(amount=400, full_refund=True), "amount_and_full_refund"),
    (dict(amount=0), "invalid_amount"), (dict(amount=-1), "invalid_amount"), (dict(amount=True), "invalid_amount"),
    (dict(amount=4.0), "invalid_amount"), (dict(amount="400"), "invalid_amount"), (dict(amount=10 ** 14), "invalid_amount"),
    (dict(amount=None, full_refund="yes"), "invalid_full_refund"),
    (dict(currency=""), "currency_required"), (dict(currency="usdd"), "currency_required"),
    (dict(currency="kwd", amount=405), "amount_not_valid_for_currency"),
    (dict(charge=""), "target_required"), (dict(charge="ch_1/refund"), "invalid_charge_id"), (dict(charge="ch_1\n"), "invalid_charge_id"),
    (dict(charge="", payment_intent="pi_x/../"), "invalid_payment_intent_id"),
    (dict(charge="ch_1", payment_intent="pi_1"), "target_ambiguous"),
    (dict(reason="because"), "invalid_reason"),
    (dict(mission_id=""), "mission_id_required"), (dict(action_id="a b"), "action_id_required"),
    (dict(plan_digest=""), "plan_digest_required"), (dict(plan_digest="short"), "plan_digest_required"),
    (dict(approval_ref=""), "approval_ref_required"),
    (dict(generation=2), "supersedes_required"),
    (dict(supersedes="refund-" + "0" * 40), "invalid_generation"),
    (dict(supersedes="not-a-key", generation=2), "invalid_supersedes"),
    (dict(provider="polar"), "provider_not_hardened"), (dict(provider="acme"), "provider_not_hardened"),
])
def test_every_malformed_request_is_refused(kw, reason):
    with pytest.raises(FinancialActionRefused) as e:
        _req(**kw)
    assert e.value.reason == reason


def test_a_hand_built_request_is_validated_too():
    with pytest.raises(FinancialActionRefused):
        RefundRequest(mission_id="m", action_id="a", target_kind="charge", target_id="ch_1", currency="usd", plan_digest=PLAN,
                      approval_ref="approval-0001")                      # no amount, no full_refund


def test_the_currency_is_lower_cased_and_a_full_refund_carries_no_amount():
    r = _req(amount=None, full_refund=True, currency="USD")
    assert r.currency == "usd"
    body = r.to_adapter_request()
    assert body["full_refund"] is True and "amount" not in body and body["idempotency_key"] == r.idempotency_key
    assert "probe_token" not in body and "plan_digest" not in body


@pytest.mark.parametrize("inputs, reason", [
    ({"amount": 1, "currency": "usd", "charge": "ch_1", "mission_id": "x"}, "identity_supplied_by_caller"),
    ({"amount": 1, "currency": "usd", "charge": "ch_1", "idempotency_key": "refund-" + "0" * 40}, "identity_supplied_by_caller"),
    ({"amount": 1, "currency": "usd", "charge": "ch_1", "probe_token": "0" * 32}, "probe_token_kernel_only"),
    ({"amount": 1, "currency": "usd", "charge": "ch_1", "claim_id": "c-1"}, "unknown_field"),
    ({"amount": 1, "currency": "usd", "charge": "ch_1", "order_id": "ord_1"}, "unknown_field"),
    ({"amount": 1, "currency": "usd", "charge": "ch_1", "plan_digest": "sha256:" + "c" * 64}, "plan_digest_mismatch"),
])
def test_business_inputs_cannot_carry_identity_tokens_or_unknown_fields(inputs, reason):
    with pytest.raises(FinancialActionRefused) as e:
        RefundRequest.from_inputs(inputs, mission_id="m", action_id="a", plan_digest=PLAN, approval_ref="approval-0001")
    assert e.value.reason == reason


def test_the_digest_binds_plan_and_approval():
    assert _req().digest != _req(approval_ref="approval-0002").digest
    assert _req().digest != _req(plan_digest="sha256:" + "c" * 64).digest
    rc = FinancialReceipt(request=_req(), outcome=FinancialOutcome.APPLIED, reason="x")
    d = rc.to_dict()
    assert d["plan_digest"] == PLAN and d["approval_ref"] == "approval-0001" and d["request_digest"] == _req().digest
    assert FinancialReceipt.from_dict(json.loads(json.dumps(d))).request_digest == d["request_digest"]


# ── a hardened-adapter double (shape of the connectors StripeAdapter results) ────────────────────────────────────────────────────────
@dataclass(frozen=True)
class _Cap:
    name: str
    tier: int = 0
    write: bool = False


@dataclass(frozen=True)
class _Res:
    ok: bool
    data: Mapping[str, Any] = field(default_factory=dict)
    provider_object_id: str = ""
    error: str = ""


@dataclass(frozen=True)
class _Obs:
    found: bool
    data: Mapping[str, Any] = field(default_factory=dict)


class Hardened:
    provider = "stripe"

    def __init__(self, result=None, probe=None, raises=None, caps=None):
        self.result, self.probe, self.raises, self.calls = result, probe, raises, []
        self.caps = caps if caps is not None else (_Cap("billing.refund.execute", 4, True), _Cap("billing.refund.probe", 1, False))
        self.refund = {}

    def capabilities(self):
        return self.caps

    def execute(self, capability, request, envelope):
        self.calls.append((capability, dict(request), envelope is not None))
        if self.raises:
            raise self.raises
        if capability == "billing.refund.probe":
            return self.probe or _Res(False, {"verdict": "inconclusive"})
        return self.result

    def observe(self, ref):
        return _Obs(bool(self.refund), self.refund)


def _fa(adapter, tmp_path):
    return FinancialActions(adapter, ledger=FinancialActionLedger(str(tmp_path / "s.sqlite3")))


@pytest.mark.parametrize("ok, outcome, expected", [
    (True, "applied", FinancialOutcome.APPLIED),
    (False, "not_applied", FinancialOutcome.NOT_APPLIED),
    (False, "pending", FinancialOutcome.PENDING),
    (False, "unknown", FinancialOutcome.UNKNOWN),
    (False, "failed", FinancialOutcome.FAILED),
    (False, "applied", FinancialOutcome.UNKNOWN),           # ok and outcome disagree: never a clean answer
    (True, "not_applied", FinancialOutcome.UNKNOWN),
    (True, "pending", FinancialOutcome.UNKNOWN),
    (False, "", FinancialOutcome.UNKNOWN),                  # no outcome reported
    (False, "inconclusive", FinancialOutcome.UNKNOWN),
    (True, None, FinancialOutcome.UNKNOWN),
])
def test_adapter_results_map_to_outcomes_without_ever_inventing_a_clean_answer(tmp_path, ok, outcome, expected):
    ad = Hardened(_Res(ok, {"outcome": outcome} if outcome is not None else {}, "re_1" if ok else ""))
    ad.refund = {"id": "re_1", "status": "succeeded", "metadata": {"agentic_idempotency_key": _req().idempotency_key},
                 "currency": "usd", "amount": 400, "charge": "ch_TEST123"}
    rc = _fa(ad, tmp_path).execute(_req(), ENV)
    assert rc.outcome is expected and rc.retryable is False


def test_an_adapter_exception_is_unknown_never_not_applied(tmp_path):
    rc = _fa(Hardened(raises=TimeoutError("x")), tmp_path).execute(_req(), ENV)
    assert rc.outcome is FinancialOutcome.UNKNOWN and rc.reason == "adapter_raised" and not rc.terminal


@pytest.mark.parametrize("caps", [
    (),
    (_Cap("billing.refund.execute", 4, True),),                                    # v0.1.2 shape: no probe
    (_Cap("billing.refund.execute", 4, True), _Cap("billing.refund.probe", 1, True)),   # a "probe" that writes
])
def test_an_adapter_without_the_hardened_path_is_refused_with_no_call(tmp_path, caps):
    ad = Hardened(_Res(True, {"outcome": "applied"}, "re_1"), caps=caps)
    rc = _fa(ad, tmp_path).execute(_req(), ENV)
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason == "refund_adapter_not_hardened" and ad.calls == []


def test_no_envelope_no_ledger_and_a_polar_adapter_are_refused_with_no_call(tmp_path):
    ad = Hardened(_Res(True, {"outcome": "applied"}, "re_1"))
    assert _fa(ad, tmp_path).execute(_req(), None).reason == "envelope_required"
    assert FinancialActions(ad).execute(_req(), ENV).reason == "refund_pin_store_unconfigured"
    polar = Hardened(_Res(True, {"outcome": "applied"}, "re_1"))
    polar.provider = "polar"
    assert _fa(polar, tmp_path).execute(_req(), ENV).reason in ("provider_mismatch", "provider_not_hardened")
    assert ad.calls == [] and polar.calls == []


def test_applied_but_not_found_on_reread_is_refuted_and_held(tmp_path):
    ad = Hardened(_Res(True, {"outcome": "applied"}, "re_1"))
    rc = _fa(ad, tmp_path).execute(_req(), ENV)
    assert rc.outcome is FinancialOutcome.APPLIED and rc.verification is VerificationState.REFUTED
    assert rc.to_action_receipt().status == "HELD"


# ── receipts: pending / unknown are HELD, never FAILED; the id and the outcome are kept ────────────────────────────────────────────
def test_receipts_keep_the_outcome_and_object_id_and_never_collapse_unknown_or_pending_to_failed():
    assert verify_step(False, None, "pending") is VerificationState.PENDING
    assert verify_step(False, None, "unknown") is VerificationState.UNKNOWN
    assert verify_step(False, None, "not_applied") is VerificationState.NOT_APPLICABLE
    r, v = to_action_receipt(capability="billing.refund.execute", provider="stripe", ok=False, provider_object_id="re_9", outcome="pending")
    assert r.status == "HELD" and r.external_id == "re_9" and r.outcome == "pending" and v is VerificationState.PENDING
    r, v = to_action_receipt(capability="billing.refund.execute", provider="stripe", ok=False, outcome="unknown", error="outcome_unknown: x")
    assert r.status == "HELD" and r.outcome == "unknown" and v is VerificationState.UNKNOWN
    r, _ = to_action_receipt(capability="billing.refund.execute", provider="stripe", ok=False, outcome="failed", provider_object_id="re_8")
    assert r.status == "FAILED" and r.external_id == "re_8"
    # legacy callers (no outcome) are unchanged
    r, v = to_action_receipt(capability="billing.refund.execute", provider="stripe", ok=False, error="card_declined")
    assert r.status == "FAILED" and v is VerificationState.NOT_APPLICABLE


def test_a_run_with_an_unknown_step_reports_it_awaiting_reconciliation():
    from agentic_os.integrations.business import receipts_for_run
    run = MissionRun("ih", (StepRun("billing.refund.execute", "stripe", 4, ok=False, write=True, outcome="unknown",
                                    data={"outcome": "unknown"}),
                            StepRun("billing.refund.execute", "stripe", 4, ok=False, provider_object_id="re_2", write=True,
                                    data={"outcome": "pending"}, outcome="pending")))
    assert len(run.awaiting_reconciliation) == 2
    statuses = [g.receipt.status for g in receipts_for_run(run)]
    assert statuses == ["HELD", "HELD"]
    assert receipts_for_run(run)[1].receipt.external_id == "re_2"


@pytest.mark.parametrize("outcome, event, lease", [
    (FinancialOutcome.APPLIED, "NodeSucceeded", "settle"),
    (FinancialOutcome.NOT_APPLIED, "NodeFailed", "release"),
    (FinancialOutcome.FAILED, "NodeFailed", "release"),
    (FinancialOutcome.PENDING, "ReconciliationRequired", "unknown"),
    (FinancialOutcome.UNKNOWN, "ReconciliationRequired", "unknown"),
])
def test_mission_disposition(outcome, event, lease):
    d = mission_disposition(FinancialReceipt(request=_req(), outcome=outcome, reason="r"))
    assert d["event"] == event and d["lease"] == lease
    if not outcome.terminal:
        assert d["mission_state"] == "WAITING_RECONCILIATION" and d["reconciliation"]["idempotency_key"] == _req().idempotency_key


def test_reservation_follows_the_outcome():
    assert [o.value for o in FinancialOutcome if o.keeps_reservation] == ["applied", "pending", "unknown"]


# ── the deployment location ────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_one_refund_state_location_per_deployment(tmp_path):
    assert refund_pin_store_path({"AGENTIC_OS_REFUND_PIN_STORE": "/srv/x/pins.sqlite3"}) == "/srv/x/pins.sqlite3"
    assert refund_pin_store_path({"AGENTIC_OS_AUTHORITY_DB": "/srv/a/authority.db"}) == "/srv/a/refund_pins.sqlite3"
    assert refund_pin_store_path({}) is None                                        # no temporary default
    assert refund_pin_store_path({"AGENTIC_OS_AUTHORITY_DB": "rel/authority.db"}) is None
    with pytest.raises(FinancialActionRefused):
        refund_pin_store_path({"AGENTIC_OS_REFUND_PIN_STORE": "relative.sqlite3"})


def test_the_ledger_refuses_a_second_action_on_a_busy_payment_and_a_changed_request(tmp_path):
    led = FinancialActionLedger(str(tmp_path / "l.sqlite3"))
    assert led.claim(_req())[0] == "claimed"
    assert led.claim(_req())[0] == "existing"
    with pytest.raises(FinancialActionRefused) as e:
        led.claim(_req(amount=500))
    assert e.value.reason == "request_changed"
    with pytest.raises(FinancialActionRefused) as e:
        led.claim(_req(action_id="refund-2"))
    assert e.value.reason == "target_has_unresolved_action"
    assert led.claim(_req(action_id="refund-3", charge="ch_OTHER1"))[0] == "claimed"
    assert led.reserved_on_target("stripe:charge:ch_TEST123")["amount"] == 400


def test_reserved_on_target_is_read_only_cheap_and_authoritative(tmp_path):
    """The pay-time remaining-refundable check: a read that changes nothing, does not wait on a writer, and sees only committed state."""
    import hashlib
    import os
    import sqlite3
    import time as _time

    path = str(tmp_path / "l.sqlite3")
    led = FinancialActionLedger(path)
    led.claim(_req())                                                                     # reserved 400
    led.claim(_req(action_id="refund-2", charge="ch_OTHER1"))
    led.record(_req(action_id="refund-2", charge="ch_OTHER1").idempotency_key,
               FinancialReceipt(request=_req(action_id="refund-2", charge="ch_OTHER1"), outcome=FinancialOutcome.NOT_APPLIED, reason="x"))
    target = "stripe:charge:ch_TEST123"

    def snapshot():
        st = os.stat(path)
        return (hashlib.sha256(open(path, "rb").read()).hexdigest(), st.st_mtime_ns, st.st_size, sorted(os.listdir(tmp_path)))

    before = snapshot()
    _time.sleep(0.01)
    results = [led.reserved_on_target(target) for _ in range(50)]
    assert all(r == {"amount": 400, "full_refund": False, "actions": [_req().idempotency_key]} for r in results)
    assert led.reserved_on_target("stripe:charge:ch_OTHER1") == {"amount": 0, "full_refund": False, "actions": []}   # released
    assert snapshot() == before                                                           # no write, no journal, no new file

    # it never needs write access: it works on a read-only file
    os.chmod(path, 0o400)
    try:
        assert led.reserved_on_target(target)["amount"] == 400
    finally:
        os.chmod(path, 0o600)

    # a writer holding the write lock with an uncommitted claim neither blocks the read nor leaks into it
    w = sqlite3.connect(path, isolation_level=None)
    try:
        w.execute("BEGIN IMMEDIATE")
        w.execute("UPDATE financial_actions SET amount = 999 WHERE key = ?", (_req().idempotency_key,))
        t0 = _time.monotonic()
        assert led.reserved_on_target(target)["amount"] == 400
        assert _time.monotonic() - t0 < 1.0
        w.execute("ROLLBACK")
    finally:
        w.close()
    assert snapshot()[0] == before[0]


def test_a_terminal_record_is_never_rewritten(tmp_path):
    led = FinancialActionLedger(str(tmp_path / "l.sqlite3"))
    led.claim(_req())
    led.record(_req().idempotency_key, FinancialReceipt(request=_req(), outcome=FinancialOutcome.APPLIED, reason="x"))
    led.record(_req().idempotency_key, FinancialReceipt(request=_req(), outcome=FinancialOutcome.UNKNOWN, reason="y"))
    assert led.get(_req().idempotency_key)["state"] == "applied"


def test_reconcile_trigger_rules():
    Trigger("supervisor").check()
    Trigger("operator", "ops-alex").check()
    for t in (Trigger("operator"), Trigger("agent", "x"), Trigger("workflow", "retail")):
        with pytest.raises(FinancialActionRefused):
            t.check()


def test_the_unverified_replay_assumption_is_a_named_open_gate():
    assert any(g.startswith("stripe_test_mode_same_key_replay") for g in OPEN_MONEY_SAFETY_GATES)


# ── acceptance: the refund leg is no longer polar, and polar refunds are refused ───────────────────────────────────────────────────
def test_acceptance_refuses_a_polar_refund_leg_before_asking_anyone():
    from agentic_os.integrations.acceptance import LegStatus, run_acceptance
    polar = Hardened(_Res(True, {"outcome": "applied"}, "re_1"))
    polar.provider = "polar"
    rep = run_acceptance(actions={"polar": polar}, approved=True, execute_writes=True, envelope=ENV, refund_provider="polar")
    refund = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    assert refund.status is LegStatus.REFUSED and "provider_not_hardened" in refund.detail and not rep.passed
    assert not any(c[0] == "billing.refund.execute" for c in polar.calls)
