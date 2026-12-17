"""The kernel's financial-action contract, in CI under any connectors pin (no connectors import): the request rules, the derived key, the
outcome mapping, receipts, the Mission Runtime disposition, the refund state location, the action ledger, the per-action lease, authority
(approvals, supervisor capability, verified operators) and the reconcile / observe / operator paths, all driven through a double with the
hardened adapter's refund semantics (tests/_fake_hardened_refund.py). A prefix such as ``F1`` / ``H2`` / ``M4`` / ``L3`` / ``R1`` / ``S2``
in a test name is a stable label for the failure that test pins; each test's name says what it proves.
The same path against the REAL hardened Stripe adapter is tests/test_financial_actions_stripe.py."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time

import pytest

from agentic_os.integrations import financial as F
from agentic_os.integrations.business.receipts import VerificationState, to_action_receipt, verify_step
from agentic_os.integrations.execution import GovernedEnvelope, MissionRun, StepRun
from agentic_os.integrations.financial import (
    OPEN_MONEY_SAFETY_GATES, FinancialActionLedger, FinancialActionRefused, FinancialActions, FinancialOutcome, FinancialReceipt,
    RefundRequest, SupervisorCapability, Trigger, build_refund_request, mission_disposition, refund_idempotency_key, refund_pin_store_path)
from tests._fake_hardened_refund import (
    ENV, ISSUER, PLAN, SUPERVISOR, Approvals, HardenedRefundDouble, MemoryPinStore, authority, bind, kernel, operator, state_file)

EVID = {"kind": "provider_record", "reference": "dashboard refunds list for ch_TEST123: none"}
OPS = operator("ops-operator")
PLAN_C, PLAN_E = "sha256:" + "c" * 64, "sha256:" + "e" * 64        # superseding plans (new digests)


def _req(**kw):
    base = dict(mission_id="mission-1", action_id="refund-1", currency="usd", plan_digest=PLAN, approval_ref="approval-0001",
                amount=400, charge="ch_TEST123")
    base.update(kw)
    return build_refund_request(**base)


def req(action="refund-1", mission="mission-1", **kw):
    kw.setdefault("approval_ref", f"approval-{mission}-{action}")
    return _req(action_id=action, mission_id=mission, **kw)


def setup(tmp_path, **kw):
    ad = HardenedRefundDouble(**{k: v for k, v in kw.items() if k in ("outcome", "extra")})
    path = state_file(tmp_path)
    appr = Approvals(issued_at=kw["clock"]() - 60) if "clock" in kw else Approvals()
    fa = kernel(ad, path, appr, **{k: v for k, v in kw.items() if k not in ("outcome", "extra")})
    return ad, fa, appr, path


def run(fa, appr, r, env=ENV):
    appr.for_request(r)
    return fa.execute(r, env)


# ── the request ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_key_formula_matches_the_shared_test_vector():
    assert refund_idempotency_key("m", "a") == "refund-5db0040dce527dd27c5198c163b43b2f79b2aac0"
    assert _req().idempotency_key == refund_idempotency_key("mission-1", "refund-1")
    assert refund_idempotency_key("mission-1", "refund-1") == "refund-82818bcfce20d6561eaa632a92b8c337b82d6f18"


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
    (dict(provider="acme"), "provider_not_hardened"),
])
def test_every_malformed_request_is_refused(kw, reason):
    with pytest.raises(FinancialActionRefused) as e:
        _req(**kw)
    assert e.value.reason == reason


def test_M16_a_polar_request_is_refused_with_the_hardening_reason():
    with pytest.raises(FinancialActionRefused) as e:
        _req(provider="polar")
    assert e.value.reason == "provider_not_hardened" and e.value.detail == F.UNHARDENED_REFUND_PROVIDERS["polar"]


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


BASE_IN = {"amount": 1, "currency": "usd", "charge": "ch_1"}


@pytest.mark.parametrize("extra, reason", [
    ({"mission_id": "x"}, "identity_supplied_by_caller"),
    ({"idempotency_key": "refund-" + "0" * 40}, "identity_supplied_by_caller"),
    ({"probe_token": "0" * 32}, "probe_token_kernel_only"),
    ({"claim_id": "c-1"}, "unknown_field"), ({"order_id": "ord_1"}, "unknown_field"),
    ({"plan_digest": "sha256:" + "c" * 64}, "plan_digest_mismatch"),
    ({"payment_intent": "pi_1"}, "target_ambiguous"),                                   # from_inputs keeps no silent pick
    ({"reason": 0}, "invalid_reason"), ({"reason": False}, "invalid_reason"), ({"reason": []}, "invalid_reason"),   # F11 / L7
    ({"supersedes": 0}, "invalid_supersedes"), ({"supersedes": False}, "invalid_supersedes"),
])
def test_business_inputs_cannot_carry_identity_tokens_unknown_fields_or_falsy_values(extra, reason):
    with pytest.raises(FinancialActionRefused) as e:
        RefundRequest.from_inputs({**BASE_IN, **extra}, mission_id="m", action_id="a", plan_digest=PLAN, approval_ref="approval-0001")
    assert e.value.reason == reason


def test_absent_reason_and_supersedes_are_empty():
    r = RefundRequest.from_inputs({**BASE_IN, "reason": None, "supersedes": None}, mission_id="m", action_id="a", plan_digest=PLAN,
                                  approval_ref="approval-0001")
    assert r.reason == "" and r.supersedes == ""


def test_the_digest_binds_plan_and_approval():
    assert _req().digest != _req(approval_ref="approval-0002").digest
    assert _req().digest != _req(plan_digest="sha256:" + "c" * 64).digest
    rc = FinancialReceipt(request=_req(), outcome=FinancialOutcome.APPLIED, reason="x")
    d = rc.to_dict()
    assert d["plan_digest"] == PLAN and d["approval_ref"] == "approval-0001" and d["request_digest"] == _req().digest
    assert FinancialReceipt.from_dict(json.loads(json.dumps(d))).request_digest == d["request_digest"]


# ── outcomes ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("mode, expected, reason", [
    ("applied", FinancialOutcome.APPLIED, "refund_for_key"),
    ("pending", FinancialOutcome.PENDING, "refund_for_key"),
    ("failed", FinancialOutcome.FAILED, "refund_for_key"),
    ("reject", FinancialOutcome.NOT_APPLIED, "rejected_by_provider"),
    ("drop_before", FinancialOutcome.UNKNOWN, "no_answer"),
    ("drop_after", FinancialOutcome.UNKNOWN, "no_answer"),
    ("key_reuse", FinancialOutcome.UNKNOWN, "refund_exists_for_key"),                 # F5: a refund EXISTS under the key
    ("transient", FinancialOutcome.UNKNOWN, "not_sent_transient:charge_unreadable"),  # F11: a read failed before the send
])
def test_adapter_answers_map_to_outcomes(tmp_path, mode, expected, reason):
    ad, fa, appr, _ = setup(tmp_path, outcome=mode)
    rc = run(fa, appr, req())
    assert rc.outcome is expected and rc.reason == reason and rc.retryable is False


class Scripted(HardenedRefundDouble):
    def __init__(self, result=None, raises=None, caps=None):
        super().__init__()
        self.result, self.raises, self.caps = result, raises, caps

    def capabilities(self):
        return self.caps if self.caps is not None else super().capabilities()

    def execute(self, capability, request, envelope):
        if capability == "billing.refund.execute":
            self.calls.append((capability, dict(request), envelope is not None))
            if self.raises:
                raise self.raises
            return self.result
        return super().execute(capability, request, envelope)


@pytest.mark.parametrize("ok, outcome, expected", [
    (False, "applied", FinancialOutcome.UNKNOWN), (True, "not_applied", FinancialOutcome.UNKNOWN), (True, "pending", FinancialOutcome.UNKNOWN),
    (False, "", FinancialOutcome.UNKNOWN), (False, "inconclusive", FinancialOutcome.UNKNOWN), (True, None, FinancialOutcome.UNKNOWN),
])
def test_inconsistent_or_missing_outcomes_are_never_a_clean_answer(tmp_path, ok, outcome, expected):
    from tests._fake_hardened_refund import Result
    ad = Scripted(Result(ok, "re_1" if ok else "", data={"outcome": outcome} if outcome is not None else {}))
    path = state_file(tmp_path)
    appr = Approvals()
    rc = run(kernel(ad, path, appr), appr, req())
    assert rc.outcome is expected


def test_L8_the_adapters_error_text_is_bounded_in_the_receipt(tmp_path):
    from tests._fake_hardened_refund import Result
    ad = Scripted(Result(False, "", "x" * 5000, data={"outcome": "unknown", "reason": "no_answer"}))
    path = state_file(tmp_path)
    appr = Approvals()
    rc = run(kernel(ad, path, appr), appr, req())
    assert rc.outcome is FinancialOutcome.UNKNOWN and len(rc.error) <= F.MAX_ERROR_TEXT + 40


def test_an_adapter_exception_is_unknown_never_not_applied(tmp_path):
    ad = Scripted(raises=TimeoutError("x"))
    path = state_file(tmp_path)
    appr = Approvals()
    rc = run(kernel(ad, path, appr), appr, req())
    assert rc.outcome is FinancialOutcome.UNKNOWN and rc.reason == "adapter_raised" and not rc.terminal


@pytest.mark.parametrize("caps", [
    (),
    (F.REFUND_CAPABILITY,),
    ("both-write",),
])
def test_an_adapter_without_the_hardened_path_is_refused_with_no_call(tmp_path, caps):
    from tests._fake_hardened_refund import Cap
    c = {(): (), (F.REFUND_CAPABILITY,): (Cap(F.REFUND_CAPABILITY, 4, True),),
         ("both-write",): (Cap(F.REFUND_CAPABILITY, 4, True), Cap(F.REFUND_PROBE_CAPABILITY, 1, True))}[caps]
    ad = Scripted(caps=c)
    path = state_file(tmp_path)
    appr = Approvals()
    rc = run(kernel(ad, path, appr), appr, req())
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason == "refund_adapter_not_hardened" and ad.calls == []


@pytest.mark.parametrize("env", [None, object(), GovernedEnvelope("ih", "chat.message.send", "stripe", 4),
                                 GovernedEnvelope("ih", "billing.refund.execute", "polar", 4)])
def test_M2_only_a_governed_refund_envelope_for_this_provider_is_accepted(tmp_path, env):
    ad, fa, appr, _ = setup(tmp_path)
    rc = run(fa, appr, req(), env=env)
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason == "envelope_required" and ad.calls == []


def test_applied_but_not_found_on_reread_is_refuted_and_held(tmp_path):
    ad, fa, appr, _ = setup(tmp_path)
    ad.observe = lambda ref: type("O", (), {"found": False, "data": {}})()
    rc = run(fa, appr, req())
    assert rc.outcome is FinancialOutcome.APPLIED and rc.verification is VerificationState.REFUTED
    assert rc.to_action_receipt().status == "HELD"


@pytest.mark.parametrize("field_, value, why", [
    ("metadata", {"agentic_idempotency_key": "refund-" + "f" * 40}, "not this action's refund"),     # M36 / M44
    ("amount", 999, "another amount"),                                                              # M37
    ("charge", "ch_OTHER456", "another charge"),                                                     # M38
    ("status", "pending", "status is pending"),                                                      # M39 / M43
    ("id", "re_SOMETHINGELSE", "not this action's refund"),                                          # M70
    ("currency", "eur", "another amount or currency"),
])
def test_M36_M39_every_read_back_check_holds(tmp_path, field_, value, why):
    ad, fa, appr, _ = setup(tmp_path)
    real = ad.observe
    ad.observe = lambda ref: type("O", (), {"found": True, "data": {**real(ref).data, field_: value}})()
    rc = run(fa, appr, req())
    assert rc.outcome is FinancialOutcome.APPLIED and rc.verification is VerificationState.UNKNOWN and why in rc.error
    assert rc.to_action_receipt().status == "HELD"
    assert mission_disposition(rc)["event"] == "ReconciliationRequired" and mission_disposition(rc)["reconciliation"]["kind"] == "verify"


def test_L5_an_unverified_applied_refund_is_queued_and_can_be_re_verified(tmp_path):
    ad, fa, appr, path = setup(tmp_path)
    real = ad.observe
    ad.observe = lambda ref: type("O", (), {"found": False, "data": {}})()
    rc = run(fa, appr, req())
    led = F.shared_action_ledger(path=path)
    assert [r["key"] for r in led.awaiting_verification()] == [rc.idempotency_key]
    ad.observe = real
    with pytest.raises(FinancialActionRefused):
        fa.reverify(rc, trigger="supervisor")
    done = fa.reverify(rc, trigger=SUPERVISOR)
    assert done.verification is VerificationState.VERIFIED and led.awaiting_verification() == []
    assert len(ad.posts) == 1


# ── receipts and disposition ───────────────────────────────────────────────────────────────────────────────────────────────────────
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
    r, v = to_action_receipt(capability="billing.refund.execute", provider="stripe", ok=False, error="card_declined")
    assert r.status == "FAILED" and v is VerificationState.NOT_APPLICABLE


def test_a_run_with_an_unknown_step_reports_it_awaiting_reconciliation():
    from agentic_os.integrations.business import receipts_for_run
    run_ = MissionRun("ih", (StepRun("billing.refund.execute", "stripe", 4, ok=False, write=True, outcome="unknown", data={"outcome": "unknown"}),
                             StepRun("billing.refund.execute", "stripe", 4, ok=False, provider_object_id="re_2", write=True,
                                     data={"outcome": "pending"}, outcome="pending")))
    assert len(run_.awaiting_reconciliation) == 2
    assert [g.receipt.status for g in receipts_for_run(run_)] == ["HELD", "HELD"]


@pytest.mark.parametrize("outcome, verification, reason, event, lease", [
    (FinancialOutcome.APPLIED, VerificationState.VERIFIED, "x", "NodeSucceeded", "settled"),
    (FinancialOutcome.APPLIED, VerificationState.UNKNOWN, "x", "ReconciliationRequired", "unknown"),
    (FinancialOutcome.NOT_APPLIED, VerificationState.NOT_APPLICABLE, "rejected_by_provider", "NodeFailed", "released"),
    (FinancialOutcome.FAILED, VerificationState.NOT_APPLICABLE, "refund_failed", "NodeFailed", "released"),
    (FinancialOutcome.PENDING, VerificationState.PENDING, "x", "ReconciliationRequired", "unknown"),
    (FinancialOutcome.UNKNOWN, VerificationState.UNKNOWN, "x", "ReconciliationRequired", "unknown"),
])
def test_L6_mission_disposition_uses_the_runtime_values(outcome, verification, reason, event, lease):
    from agentic_os.mission.authority import Lease
    from agentic_os.mission.types import MissionState
    d = mission_disposition(FinancialReceipt(request=_req(), outcome=outcome, reason=reason, verification=verification))
    assert d["event"] == event and d["lease"] == lease and d["lease"] in {x.value for x in Lease}
    if event == "ReconciliationRequired":
        assert d["mission_state"] == MissionState.WAITING_RECONCILIATION.value
        assert d["reconciliation"]["idempotency_key"] == _req().idempotency_key


def test_L6_a_busy_payment_is_wait_not_failure():
    rc = FinancialReceipt(request=_req(), outcome=FinancialOutcome.NOT_APPLIED, reason="target_has_unresolved_action", resolved_by="kernel")
    assert mission_disposition(rc)["event"] == "NodeWaiting" and mission_disposition(rc)["flag"] == "wait"


def test_v31_wait_reasons_are_exactly_the_kernels_two_queue_reasons():
    assert F.WAIT_REASONS == {"target_has_unresolved_action", "action_busy"}
    assert not F.WAIT_REASONS & F.DEFINITE_NOT_APPLIED


@pytest.mark.parametrize("resolved_by", ["provider", "probe", "probe_retry", "ledger", "operator"])
def test_v31_only_a_kernel_not_applied_with_a_wait_reason_queues(resolved_by):
    rc = FinancialReceipt(request=_req(), outcome=FinancialOutcome.NOT_APPLIED, reason="target_has_unresolved_action", resolved_by=resolved_by)
    assert mission_disposition(rc)["event"] == "NodeFailed" and "flag" not in mission_disposition(rc)


@pytest.mark.parametrize("reason", ["target_has_unresolved_action", "action_busy", "attempt_in_flight"])
def test_v31_an_adapter_not_applied_with_a_wait_like_reason_is_unknown(tmp_path, reason):
    from tests._fake_hardened_refund import Result
    ad = Scripted(Result(False, "", "busy", data={"outcome": "not_applied", "reason": reason}))
    path = state_file(tmp_path)
    appr = Approvals()
    rc = run(kernel(ad, path, appr), appr, req())
    assert rc.outcome is FinancialOutcome.UNKNOWN and rc.reason == f"not_sent_transient:{reason}" and rc.resolved_by != "kernel"
    assert mission_disposition(rc)["event"] == "ReconciliationRequired"
    assert F.shared_action_ledger(path=path).get(rc.idempotency_key)["state"] == "unknown"


def test_v31_an_unanswered_claim_is_held_never_queued(tmp_path):
    """attempt_in_flight / attempt_interrupted are UNKNOWN (hold) for this action's own claimed attempt, never a kernel NOT_APPLIED."""
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, clock=lambda: clock["t"])
    r = req()
    appr.for_request(r)
    F.shared_action_ledger(path=path).claim(r, owner="crashed", now=clock["t"], lease_s=F.LEASE_S, approval_expires_at=clock["t"] + 3600)
    live = fa.execute(r, ENV)
    assert live.outcome is FinancialOutcome.UNKNOWN and live.reason == "attempt_in_flight" and ad.calls == []
    assert mission_disposition(live)["event"] == "ReconciliationRequired"
    clock["t"] += F.LEASE_S + 1
    gone = fa.execute(r, ENV)
    assert gone.outcome is FinancialOutcome.UNKNOWN and gone.reason == "attempt_interrupted"
    assert mission_disposition(gone)["event"] == "ReconciliationRequired"
    busy = run(fa, appr, req("refund-other"))
    assert busy.outcome is FinancialOutcome.NOT_APPLIED and busy.resolved_by == "kernel" and busy.reason == "target_has_unresolved_action"
    assert mission_disposition(busy)["event"] == "NodeWaiting"


def test_reservation_follows_the_outcome():
    assert [o.value for o in FinancialOutcome if o.keeps_reservation] == ["applied", "pending", "unknown"]


# ── the state location ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_one_refund_state_location_per_deployment():
    assert refund_pin_store_path({"AGENTIC_OS_REFUND_PIN_STORE": "/srv/x/pins.sqlite3"}) == "/srv/x/pins.sqlite3"
    assert refund_pin_store_path({"AGENTIC_OS_AUTHORITY_DB": "/srv/a/authority.db"}) == "/srv/a/refund_state/refund_pins.sqlite3"
    assert refund_pin_store_path({}) is None
    assert refund_pin_store_path({"AGENTIC_OS_AUTHORITY_DB": "rel/authority.db"}) is None
    with pytest.raises(FinancialActionRefused):
        refund_pin_store_path({"AGENTIC_OS_REFUND_PIN_STORE": "relative.sqlite3"})


def test_F5_a_missing_state_file_is_refused_never_re_created(tmp_path):
    p = str(tmp_path / "state" / "refund_pins.sqlite3")
    for fn in (lambda: F.shared_action_ledger(path=p), lambda: FinancialActionLedger(p)):
        with pytest.raises(FinancialActionRefused) as e:
            fn()
        assert e.value.reason == "refund_state_missing"
    assert not os.path.exists(p)
    real = F.initialise_refund_state(path=p)
    sid = F.shared_action_ledger(path=p).state_id()
    os.remove(real)                                                             # the volume is lost
    with pytest.raises(FinancialActionRefused) as e:
        FinancialActionLedger(p)
    assert e.value.reason == "refund_state_missing" and not os.path.exists(real)
    assert sid and F.initialise_refund_state(path=p) and FinancialActionLedger(p).state_id() != sid
    ad = HardenedRefundDouble()
    fa = F.financial_actions_for(ad, env={"AGENTIC_OS_REFUND_PIN_STORE": str(tmp_path / "nope" / "x.sqlite3")})
    assert fa.execute(req(), ENV).reason == "refund_pin_store_unconfigured" and ad.calls == []


def test_F9_M50_M51_state_modes_are_0700_and_0600(tmp_path):
    p = tmp_path / "a" / "b" / "refund_pins.sqlite3"
    real = F.initialise_refund_state(path=str(p))
    assert stat.S_IMODE(os.stat(real).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(real)).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(os.path.dirname(os.path.dirname(real))).st_mode) == 0o700       # created parents too


@pytest.mark.parametrize("which, mode", [("dir", 0o755), ("dir", 0o770), ("file", 0o644), ("file", 0o660)])
def test_MC_a_loose_state_directory_or_file_is_refused_and_never_changed(tmp_path, which, mode):
    p = tmp_path / "s" / "refund_pins.sqlite3"
    real = F.initialise_refund_state(path=str(p))
    target = os.path.dirname(real) if which == "dir" else real
    os.chmod(target, mode)
    try:
        for fn in (lambda: F.shared_action_ledger(path=str(p)), lambda: FinancialActionLedger(str(p)),
                   lambda: F.initialise_refund_state(path=str(p))):
            F._LEDGERS.clear(), F._STORES.clear()
            with pytest.raises(FinancialActionRefused) as e:
                fn()
            assert e.value.reason == "refund_state_insecure"
            assert stat.S_IMODE(os.stat(target).st_mode) == mode                  # never altered
    finally:
        os.chmod(target, 0o700 if which == "dir" else 0o600)


def test_MC_an_existing_shared_parent_directory_is_refused_not_tightened(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o775)
    with pytest.raises(FinancialActionRefused) as e:
        F.initialise_refund_state(path=str(shared / "refund_pins.sqlite3"))
    assert e.value.reason == "refund_state_insecure" and stat.S_IMODE(os.stat(shared).st_mode) == 0o775
    real = F.initialise_refund_state(env={"AGENTIC_OS_AUTHORITY_DB": str(shared / "authority.db")})    # its own subdirectory instead
    assert os.path.dirname(real) == os.path.realpath(str(shared / "refund_state"))
    assert stat.S_IMODE(os.stat(os.path.dirname(real)).st_mode) == 0o700 and stat.S_IMODE(os.stat(shared).st_mode) == 0o775


def test_MA_V20_state_owned_by_another_user_is_refused(tmp_path, monkeypatch):
    p = tmp_path / "s" / "refund_pins.sqlite3"
    F.initialise_refund_state(path=str(p))
    other_uid = os.getuid() + 4242
    monkeypatch.setattr(F.os, "getuid", lambda: other_uid)
    F._LEDGERS.clear(), F._STORES.clear()
    with pytest.raises(FinancialActionRefused) as e:
        F.shared_action_ledger(path=str(p))
    assert e.value.reason == "refund_state_insecure" and "another user" in e.value.detail


def test_L3_initialise_refuses_a_foreign_file_and_tolerates_a_racing_creator(tmp_path):
    d = tmp_path / "s"
    d.mkdir(mode=0o700)
    other = d / "other.sqlite3"
    c = sqlite3.connect(str(other))
    c.execute("CREATE TABLE notes (x)")
    c.commit()
    c.close()
    os.chmod(other, 0o600)
    with pytest.raises(FinancialActionRefused) as e:
        F.initialise_refund_state(path=str(other))
    assert e.value.reason == "refund_state_foreign"
    racing = d / "racing.sqlite3"
    os.close(os.open(str(racing), os.O_CREAT | os.O_RDWR, 0o600))          # another process created it a moment earlier, still empty
    assert FinancialActionLedger(F.initialise_refund_state(path=str(racing))).state_id()
    assert F.initialise_refund_state(path=str(racing)) == os.path.realpath(str(racing))          # idempotent


def test_F9_an_unusable_location_refuses_refunds_only(tmp_path):
    from agentic_os.integrations.live import _stripe_builder

    class Ad(HardenedRefundDouble):
        def __init__(self, **kw):
            super().__init__(store=kw.get("pin_store"))
            self.kw = kw
    ro = tmp_path / "ro"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        build = _stripe_builder(Ad, None, None, lambda p: f"{p}:token", env={"AGENTIC_OS_REFUND_PIN_STORE": str(ro / "x" / "refund_pins.sqlite3")})
        ad = build()                                              # built (reads still work), never raises for every provider
        assert "pin_store" not in ad.kw
        assert F.financial_actions_for(ad).execute(req(), ENV).outcome is FinancialOutcome.NOT_APPLIED
    finally:
        os.chmod(ro, 0o700)


# ── the ledger ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _claim(led, r, owner="o1", now=1000.0):
    return led.claim(r, owner=owner, now=now, lease_s=300.0)


def test_the_ledger_refuses_a_second_action_on_a_busy_payment_and_a_changed_request(tmp_path):
    led = FinancialActionLedger.create(str(tmp_path / "l.sqlite3"))
    assert _claim(led, req())[0] == "claimed"
    assert _claim(led, req())[0] == "existing"
    with pytest.raises(FinancialActionRefused) as e:
        _claim(led, req(amount=500))
    assert e.value.reason == "request_changed"
    with pytest.raises(FinancialActionRefused) as e:
        _claim(led, req(action="refund-2"))
    assert e.value.reason == "target_has_unresolved_action"
    assert _claim(led, req(action="refund-3", charge="ch_OTHER1"))[0] == "claimed"
    assert led.reserved_on_target("stripe:charge:ch_TEST123")["amount"] == 400


def test_L4_M30_concurrent_claims_admit_exactly_one_and_every_loser_is_a_refusal(tmp_path):
    for round_ in range(8):
        path = F.initialise_refund_state(path=str(tmp_path / f"c{round_}.sqlite3"))
        ledgers = [FinancialActionLedger(path) for _ in range(8)]
        won, lost, other = [], [], []
        barrier = threading.Barrier(8)

        def go(i):
            barrier.wait()
            try:
                won.append(_claim(ledgers[i], req(f"refund-{i}"), owner=f"o{i}")[0])
            except FinancialActionRefused as e:
                lost.append(e.reason)
            except Exception as e:  # noqa: BLE001
                other.append(repr(e))
        ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert won == ["claimed"] and other == [] and set(lost) == {"target_has_unresolved_action"}, (won, lost, other)


def test_M66_failed_and_not_applied_release_the_reservation(tmp_path):
    for mode in ("failed", "reject"):
        ad, fa, appr, path = setup(tmp_path / mode, outcome=mode)
        rc = run(fa, appr, req())
        assert rc.terminal
        assert F.shared_action_ledger(path=path).reserved_on_target("stripe:charge:ch_TEST123") == {"amount": 0, "full_refund": False, "actions": []}


def test_M21_M27_only_a_released_action_can_be_superseded(tmp_path):
    ad, fa, appr, path = setup(tmp_path)
    applied = run(fa, appr, req("g1"))
    assert applied.outcome is FinancialOutcome.APPLIED
    rc = run(fa, appr, req("g2", generation=2, supersedes=applied.idempotency_key, plan_digest=PLAN_C))
    assert rc.reason == "supersedes_invalid"
    ad2, fa2, appr2, _ = setup(tmp_path / "b", outcome="drop_before")
    held = run(fa2, appr2, req("g1"))
    rc = run(fa2, appr2, req("g2", generation=2, supersedes=held.idempotency_key, plan_digest=PLAN_C))
    assert rc.reason == "target_has_unresolved_action"


def test_supersede_rules_and_F3_new_plan_and_new_approval(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="reject")
    g1 = run(fa, appr, req("g1"))
    assert g1.outcome is FinancialOutcome.NOT_APPLIED
    ad.default = "applied"
    new_plan = "sha256:" + "c" * 64
    assert run(fa, appr, req("x")).reason == "supersedes_required"                                                  # M26
    assert run(fa, appr, req("g3", generation=3, supersedes=g1.idempotency_key, plan_digest=new_plan)).reason == "supersedes_invalid"   # M29
    assert run(fa, appr, req("g2", generation=2, supersedes=g1.idempotency_key)).reason == "supersedes_needs_new_plan"   # F3: same plan
    same_appr = req("g2b", generation=2, supersedes=g1.idempotency_key, plan_digest=new_plan, approval_ref=g1.request.approval_ref)
    appr.for_request(same_appr)                                    # even a record re-issued for the new plan: the ref is spent
    assert fa.execute(same_appr, ENV).reason == "approval_already_used"                                             # F3: same approval
    ok = run(fa, appr, req("g2", generation=2, supersedes=g1.idempotency_key, plan_digest=new_plan))
    assert ok.outcome is FinancialOutcome.APPLIED
    twice = run(fa, appr, req("g2d", generation=2, supersedes=g1.idempotency_key, plan_digest=PLAN_E))
    assert twice.outcome is FinancialOutcome.NOT_APPLIED and twice.reason == "supersedes_invalid"                    # M28 (superseded once)
    assert len(ad.refunds) == 1


def test_a_terminal_record_is_never_rewritten(tmp_path):
    led = FinancialActionLedger.create(str(tmp_path / "l.sqlite3"))
    _claim(led, req(), owner="o1")
    assert led.settle(req().idempotency_key, FinancialReceipt(request=req(), outcome=FinancialOutcome.APPLIED, reason="x"), owner="o1", now=1001)
    assert not led.settle(req().idempotency_key, FinancialReceipt(request=req(), outcome=FinancialOutcome.UNKNOWN, reason="y"), owner="o1", now=1002)
    assert led.get(req().idempotency_key)["state"] == "applied"


def test_reserved_on_target_is_read_only_cheap_and_authoritative(tmp_path):
    import hashlib
    path = F.initialise_refund_state(path=str(tmp_path / "l.sqlite3"))
    led = FinancialActionLedger(path)
    _claim(led, req())
    other = req(action="refund-2", charge="ch_OTHER1")
    _claim(led, other, owner="o2")
    led.settle(other.idempotency_key, FinancialReceipt(request=other, outcome=FinancialOutcome.NOT_APPLIED, reason="x"), owner="o2", now=1001)
    target = "stripe:charge:ch_TEST123"

    def snapshot():
        st = os.stat(path)
        return (hashlib.sha256(open(path, "rb").read()).hexdigest(), st.st_mtime_ns, st.st_size, sorted(os.listdir(tmp_path)))

    before = snapshot()
    time.sleep(0.01)
    results = [led.reserved_on_target(target) for _ in range(50)]
    assert all(r == {"amount": 400, "full_refund": False, "actions": [req().idempotency_key]} for r in results)
    assert led.reserved_on_target("ch_TEST123") == results[0]                              # canonical spelling
    assert led.reserved_on_target("stripe:charge:ch_OTHER1") == {"amount": 0, "full_refund": False, "actions": []}
    assert snapshot() == before
    os.chmod(path, 0o400)
    try:
        assert led.reserved_on_target(target)["amount"] == 400
    finally:
        os.chmod(path, 0o600)
    w = sqlite3.connect(path, isolation_level=None)
    try:
        w.execute("BEGIN IMMEDIATE")
        w.execute("UPDATE financial_actions SET amount = 999 WHERE key = ?", (req().idempotency_key,))
        t0 = time.monotonic()
        assert led.reserved_on_target(target)["amount"] == 400
        assert time.monotonic() - t0 < 1.0
        w.execute("ROLLBACK")
    finally:
        w.close()


def test_L3_M33_ledger_reads_use_a_read_only_connection(tmp_path, monkeypatch):
    led = FinancialActionLedger.create(str(tmp_path / "l.sqlite3"))
    seen = []
    real = sqlite3.connect

    def spy(*a, **kw):
        seen.append((a[0] if a else kw.get("database"), kw.get("uri")))
        return real(*a, **kw)
    monkeypatch.setattr(F.sqlite3, "connect", spy)
    led.reserved_on_target("stripe:charge:ch_TEST123")
    led.get("refund-" + "0" * 40)
    led.awaiting_reconciliation()
    assert seen and all(uri is True and "mode=ro" in db for db, uri in seen)


# ── F4 / L1: one spelling per payment ──────────────────────────────────────────────────────────────────────────────────────────────
def test_F4_L1_a_payment_intent_target_is_refused_and_cannot_dodge_the_busy_rule(tmp_path):
    ad, fa, appr, path = setup(tmp_path, outcome="drop_after")
    a = run(fa, appr, req("A"))
    assert a.outcome is FinancialOutcome.UNKNOWN
    b = run(fa, appr, req("B", charge="", payment_intent="pi_TEST789"))
    assert b.outcome is FinancialOutcome.NOT_APPLIED and b.reason == "payment_intent_target_unsupported"
    assert len(ad.posts) == 1
    led = F.shared_action_ledger(path=path)
    with pytest.raises(FinancialActionRefused) as e:
        led.reserved_on_target("stripe:payment_intent:pi_TEST789")
    assert e.value.reason == "payment_intent_target_unsupported"
    with pytest.raises(FinancialActionRefused):
        _claim(led, req("C", charge="", payment_intent="pi_TEST789"))


# ── F1 / H1: the ledger row, not the caller's receipt ──────────────────────────────────────────────────────────────────────────────
def test_F1a_H1a_reconcile_of_a_never_claimed_action_is_refused_and_sends_nothing(tmp_path):
    ad, fa, appr, path = setup(tmp_path)
    forged = FinancialReceipt(request=req("never-claimed"), outcome=FinancialOutcome.UNKNOWN, reason="made_up", provider="stripe")
    for call in (lambda: fa.reconcile(forged, ENV, trigger=SUPERVISOR), lambda: fa.observe(forged, trigger=SUPERVISOR),
                 lambda: fa.resolve_by_operator(forged, outcome=FinancialOutcome.APPLIED, trigger=OPS, evidence=EVID, provider_object_id="re_X1")):
        with pytest.raises(FinancialActionRefused) as e:
            call()
        assert e.value.reason == "action_not_on_record"
    assert ad.calls == [] and F.shared_action_ledger(path=path).get(forged.idempotency_key) is None


def test_F1b_H1c_an_operator_closed_action_is_never_resent_even_by_its_old_receipt(tmp_path):
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before")
    g1 = req("refund-1")
    rc1 = run(fa, appr, g1)
    assert rc1.outcome is FinancialOutcome.UNKNOWN
    assert fa.request_reconciliation(rc1, requested_by="retail-workflow") is not None
    closed = fa.resolve_by_operator(rc1, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert closed.outcome is FinancialOutcome.NOT_APPLIED and closed.resolution["pin_retired"] is True
    assert ad._pins.get(g1.idempotency_key)["state"] == "retired"
    ad.default = "applied"
    g2 = run(fa, appr, req("refund-2", generation=2, supersedes=g1.idempotency_key, plan_digest=PLAN_C))
    assert g2.outcome is FinancialOutcome.APPLIED
    # later, another supervisor process works the queued ask with the OLD receipt: the ledger says closed, nothing is sent
    fa2 = kernel(HardenedRefundDouble(store=ad._pins), path, appr)
    fa2._adapter.refunds, fa2._adapter.posts = ad.refunds, ad.posts
    again = fa2.reconcile(rc1, ENV, trigger=SUPERVISOR)
    assert again.outcome is FinancialOutcome.NOT_APPLIED and again.resolved_by == "ledger"
    assert len(ad.refunds) == 1 and len(ad.posts) == 2
    # and the adapter itself refuses the retired key even with a fresh token
    tok = ad.execute("billing.refund.probe", g1.to_adapter_request(), None).data["probe_token"]
    direct = ad.execute("billing.refund.execute", {**g1.to_adapter_request(), "probe_token": tok}, ENV)
    assert direct.data["outcome"] == "unknown" and len(ad.refunds) == 1


def test_F1c_without_a_ledger_nothing_is_observed_reconciled_or_resolved(tmp_path):
    ad = HardenedRefundDouble()
    fa = FinancialActions(ad, ledger=None, authority=authority())
    rc = FinancialReceipt(request=req(), outcome=FinancialOutcome.UNKNOWN, reason="x", provider="stripe")
    assert fa.execute(req(), ENV).reason == "refund_pin_store_unconfigured"
    for call in (lambda: fa.reconcile(rc, ENV, trigger=SUPERVISOR), lambda: fa.observe(rc, trigger=SUPERVISOR)):
        with pytest.raises(FinancialActionRefused) as e:
            call()
        assert e.value.reason == "refund_pin_store_unconfigured"
    assert ad.calls == []


def test_H1d_observe_never_writes_the_callers_receipt(tmp_path):
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    led = F.shared_action_ledger(path=path)
    stored = led.get(rc.idempotency_key)["receipt"]
    forged = FinancialReceipt(request=req(), outcome=FinancialOutcome.PENDING, reason="forged", provider="stripe", provider_object_id="re_FORGED999")
    out = fa.observe(forged, trigger=SUPERVISOR)
    row = led.get(rc.idempotency_key)
    assert row["state"] == "unknown" and "re_FORGED999" not in row["receipt"] and out.provider_object_id != "re_FORGED999"
    assert json.loads(row["receipt"])["outcome"] == json.loads(stored)["outcome"]


def test_M43_M45_a_receipt_whose_request_differs_from_the_record_is_refused(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    other = FinancialReceipt(request=req(amount=500), outcome=FinancialOutcome.UNKNOWN, reason="x", provider="stripe")
    assert other.idempotency_key == rc.idempotency_key
    n = len(ad.calls)
    for call in (lambda: fa.reconcile(other, ENV, trigger=SUPERVISOR), lambda: fa.observe(other, trigger=SUPERVISOR)):
        with pytest.raises(FinancialActionRefused) as e:
            call()
        assert e.value.reason == "request_changed"
    assert len(ad.calls) == n
    ad.default = "applied"
    assert fa.reconcile(rc, ENV, trigger=SUPERVISOR).outcome is FinancialOutcome.APPLIED      # the lease was given back


def test_M47_M52_M53_terminal_actions_are_closed_to_every_path(tmp_path):
    ad, fa, appr, _ = setup(tmp_path)
    rc = run(fa, appr, req())
    n = len(ad.calls)
    with pytest.raises(FinancialActionRefused) as e:
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert e.value.reason == "already_terminal"
    assert fa.request_reconciliation(rc, requested_by="x") is None
    assert fa.reconcile(rc, ENV, trigger=SUPERVISOR).resolved_by == "ledger"
    assert fa.execute(req(), ENV).resolved_by == "ledger"
    assert len(ad.calls) == n


# ── F2: one step per action at a time (the lease) ───────────────────────────────────────────────────────────────────────────────────
def test_F2a_two_reconcilers_never_act_on_one_action_at_once(tmp_path):
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    other = kernel(ad, path, appr)
    seen = {}

    def during_post(request):
        if "probe_token" in request:
            try:
                other.reconcile(rc, ENV, trigger=SUPERVISOR)
            except FinancialActionRefused as e:
                seen["second"] = e.reason
    ad.on_post, ad.default = during_post, "drop_after"
    first = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert seen == {"second": "action_busy"} and first.outcome is FinancialOutcome.UNKNOWN
    assert len(ad.posts) == 2


def test_F2b_operator_not_applied_is_refused_while_a_retry_is_in_flight(tmp_path):
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before")
    g1 = req()
    rc = run(fa, appr, g1)
    op = kernel(ad, path, appr)
    seen = {}

    def during_post(request):
        if "probe_token" in request:
            try:
                op.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
            except FinancialActionRefused as e:
                seen["operator"] = e.reason
    ad.on_post, ad.default = during_post, "applied"
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert seen == {"operator": "action_busy"} and out.outcome is FinancialOutcome.APPLIED
    assert F.shared_action_ledger(path=path).get(g1.idempotency_key)["state"] == "applied"
    new = run(fa, appr, req("refund-2", generation=2, supersedes=g1.idempotency_key, plan_digest=PLAN_C))
    assert new.outcome is FinancialOutcome.NOT_APPLIED and len(ad.refunds) == 1


def test_F2_operator_not_applied_waits_out_the_minimum_age(tmp_path):
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before", clock=lambda: clock["t"], operator_min_age_s=600.0)
    rc = run(fa, appr, req())
    clock["t"] += 60
    with pytest.raises(FinancialActionRefused) as e:
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert e.value.reason == "attempt_too_recent"
    clock["t"] += 600
    assert fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID).outcome is FinancialOutcome.NOT_APPLIED


def test_F2_a_retry_is_not_sent_right_after_an_attempt_and_never_after_the_window(tmp_path):
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before", clock=lambda: clock["t"], retry_min_age_s=30.0)
    rc = run(fa, appr, req())
    clock["t"] += 5
    assert fa.reconcile(rc, ENV, trigger=SUPERVISOR).reason == "attempt_too_recent" and len(ad.posts) == 1
    clock["t"] += F.KERNEL_RETRY_WINDOW_S
    assert fa.reconcile(rc, ENV, trigger=SUPERVISOR).reason == "idempotency_window_elapsed" and len(ad.posts) == 1


def test_MA_V38_mark_attempt_needs_the_lease(tmp_path):
    led = FinancialActionLedger.create(str(tmp_path / "l.sqlite3"))
    _claim(led, req(), owner="holder", now=1000.0)
    assert led.mark_attempt(req().idempotency_key, owner="intruder", now=1001.0, lease_s=300.0) is False
    row = led.get(req().idempotency_key)
    assert row["lease_owner"] == "holder" and row["attempt_at"] == 1000.0
    assert led.mark_attempt(req().idempotency_key, owner="holder", now=1002.0, lease_s=300.0) is True


def test_MA_V96_reconcile_does_not_send_when_it_cannot_record_the_attempt(tmp_path, monkeypatch):
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    ad.default = "applied"
    monkeypatch.setattr(fa._ledger, "mark_attempt", lambda *a, **k: False)    # the lease was lost between the probe and the send
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.UNKNOWN and out.reason == "ledger_state_changed" and len(ad.posts) == 1


def test_MA_V41_record_verification_only_rewrites_an_applied_row(tmp_path):
    led = FinancialActionLedger.create(str(tmp_path / "l.sqlite3"))
    k = req().idempotency_key
    _claim(led, req(), owner="o1")
    applied = FinancialReceipt(request=req(), outcome=FinancialOutcome.APPLIED, reason="x", verification=VerificationState.VERIFIED)
    assert led.record_verification(k, applied, owner="o1", now=1001.0) is False                        # the row is reserved, not applied
    assert led.acquire_applied(k, owner="v1", now=1001.0, lease_s=300.0) is None                        # no re-verification lease on it
    unknown = FinancialReceipt(request=req(), outcome=FinancialOutcome.UNKNOWN, reason="y")
    assert led.settle(k, FinancialReceipt(request=req(), outcome=FinancialOutcome.APPLIED, reason="x"), owner="o1", now=1002)
    assert led.record_verification(k, applied, owner="v1", now=1003.0) is False                          # no lease held
    assert led.acquire_applied(k, owner="v1", now=1003.0, lease_s=300.0)["lease_owner"] == "v1"
    assert led.record_verification(k, unknown, owner="v1", now=1003.0) is False                          # only an APPLIED receipt
    assert led.record_verification(k, applied, owner="intruder", now=1003.0) is False                    # only the lease holder
    assert led.get(k)["state"] == "applied"
    assert json.loads(led.get(k)["receipt"])["outcome"] == "applied"
    assert led.record_verification(k, applied, owner="v1", now=1004.0) is True
    assert led.get(k)["lease_owner"] is None                                                             # the write gave the lease back


@pytest.mark.parametrize("target", ["stripe:charge:bad/id", "polar:charge:ch_1", "stripe:refund:ch_1", "a:b", "stripe:charge:",
                                    "ch_1/x", "", "stripe:charge:ch_1:extra"])
def test_MA_V44_canonical_target_refuses_every_other_shape(target):
    with pytest.raises(FinancialActionRefused) as e:
        F.canonical_target(target)
    assert e.value.reason == "invalid_target"
    assert F.canonical_target("ch_1") == F.canonical_target("stripe:charge:ch_1") == "stripe:charge:ch_1"


def test_MA_V85_a_completed_pin_is_never_retired(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_after")
    r = req()
    run(fa, appr, r)
    before = ad._pins.get(r.idempotency_key)
    assert before["state"] == "completed"
    assert fa._retire_pin(r.idempotency_key, "test") is False
    assert ad._pins.get(r.idempotency_key) == before


def test_MA_V70_a_re_issue_without_a_recorded_approval_expiry_is_refused(tmp_path):
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    w = sqlite3.connect(path, isolation_level=None)
    try:
        w.execute("UPDATE financial_actions SET approval_expires_at = NULL WHERE key = ?", (rc.idempotency_key,))
    finally:
        w.close()
    ad.default = "applied"
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.UNKNOWN and out.reason == "approval_validity_missing" and len(ad.posts) == 1


def test_MA_V70_no_send_without_a_recorded_approval_expiry(tmp_path, monkeypatch):
    ad, fa, appr, path = setup(tmp_path)
    r = req()
    appr.for_request(r)
    real_claim = fa._ledger.claim
    monkeypatch.setattr(fa._ledger, "claim", lambda *a, **k: real_claim(*a, **{**k, "approval_expires_at": None}))
    rc = fa.execute(r, ENV)
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason == "approval_validity_missing" and ad.posts == []


def test_L5_a_ledger_failure_after_the_send_gives_the_lease_back(tmp_path, monkeypatch):
    ad, fa, appr, path = setup(tmp_path)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(fa._ledger, "settle", locked)
    rc = run(fa, appr, req())
    assert rc.outcome is FinancialOutcome.UNKNOWN
    row = F.shared_action_ledger(path=path).get(rc.idempotency_key)
    assert row["state"] == "reserved" and row["lease_owner"] is None
    assert [q["key"] for q in F.shared_action_ledger(path=path).awaiting_reconciliation()] == [rc.idempotency_key]
    monkeypatch.undo()
    assert fa.reconcile(rc, ENV, trigger=SUPERVISOR).outcome is FinancialOutcome.APPLIED and len(ad.refunds) == 1


def test_L1_a_principal_subclass_is_never_an_operator(tmp_path):
    from agentic_os.mission.principal import AuthenticatedPrincipal
    real = operator("ops-operator")                       # a genuine signed operator: only the subclass makes it unacceptable

    class Shifty(AuthenticatedPrincipal):
        pass
    shifty = Shifty(**{f: getattr(real, f) for f in real.__dataclass_fields__})
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    with pytest.raises(FinancialActionRefused) as e:
        fa.reconcile(rc, ENV, trigger=shifty)
    assert e.value.reason == "trigger_not_permitted"


def test_MA_V119_a_test_mission_refund_without_a_mission_id_is_refused(tmp_path):
    from agentic_os.integrations.connect_plan import ConnectPlan, ConnectStep, MissionStep
    from agentic_os.integrations.execution import AdapterRegistry, run_test_mission
    ad = HardenedRefundDouble()
    reg = AdapterRegistry()
    reg.register(ad)
    plan = ConnectPlan(intent_hash="sha256:" + "c" * 64, resolutions=(), connect_steps=(ConnectStep("stripe", "api_key", 4, ("billing.refund.execute",)),),
                       applied_defaults=(), refusals=(), test_mission=(MissionStep("billing.refund.execute", "stripe"),))
    inputs = {"charge": "ch_TEST123", "amount": 400, "currency": "usd", "approval_ref": "approval-0001"}
    step = run_test_mission(plan, reg, requests={"billing.refund.execute": inputs},
                            financial=lambda a: kernel(a, state_file(tmp_path), Approvals())).steps[0]
    assert step.outcome == "not_applied" and "mission_id_required" in step.error and ad.calls == []


def test_MB_the_registry_never_lets_a_polar_refund_through():
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    from tests._fake_hardened_refund import Cap
    polar = HardenedRefundDouble("polar", extra=(Cap("billing.order.find", 1, False),))
    reg = AdapterRegistry().register(polar)
    got = reg.get("polar")
    assert isinstance(got, RefundRefusingAdapter) and got.provider == "polar"
    for env in (ENV, GovernedEnvelope("ih", "billing.refund.execute", "polar", 4), object()):
        res = got.execute("billing.refund.execute", {"order_id": "ord_1", "amount": 400, "idempotency_key": "refund-" + "0" * 40}, env)
        assert res.ok is False and res.data["reason"] == "provider_not_hardened"
    assert polar.calls == [] and polar.posts == []
    names = {c.name for c in got.capabilities()}
    assert "billing.refund.execute" not in names and "billing.refund.probe" not in names and "billing.order.find" in names
    assert got.execute("billing.order.find", {}, None).ok                     # everything else is the adapter's own
    assert isinstance(AdapterRegistry().register(HardenedRefundDouble("stripe")).get("stripe"), RefundRefusingAdapter)   # not the real class



# ── leases, registry default-deny, state file creation, attempt time ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_W1_release_never_clears_another_steps_lease(tmp_path):
    led = FinancialActionLedger.create(str(tmp_path / "l.sqlite3"))
    k = req().idempotency_key
    _claim(led, req(), owner="slow", now=1000.0)
    led.acquire(k, owner="other", now=1400.0, lease_s=300.0)              # the slow step's lease ran out; another step took it
    assert led.release(k, owner="slow", now=1401.0) is False
    row = led.get(k)
    assert row["lease_owner"] == "other" and row["lease_until"] == 1700.0
    assert led.release(k, owner="other", now=1402.0) is True and led.get(k)["lease_owner"] is None


def test_W1_a_failed_step_never_clears_the_lease_another_step_took(tmp_path, monkeypatch):
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before", clock=lambda: clock["t"])
    r = req()

    def slow_send(_request):                                              # the send outlives the lease; a supervisor step takes it over
        clock["t"] += F.LEASE_S + 60
        F.shared_action_ledger(path=path).acquire(r.idempotency_key, owner="supervisor-step", now=clock["t"], lease_s=F.LEASE_S)
    ad.on_post = slow_send

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(fa._ledger, "settle", locked)
    rc = run(fa, appr, r)
    assert rc.outcome is FinancialOutcome.UNKNOWN and rc.reason.startswith("ledger_write_failed")
    row = F.shared_action_ledger(path=path).get(r.idempotency_key)
    assert row["lease_owner"] == "supervisor-step" and row["lease_until"] == clock["t"] + F.LEASE_S


class _OtherRefunds:
    """A provider not on the hardened allow-list that advertises a refund capability the kernel does not even know by name."""

    def __init__(self, provider="acme", caps=("billing.refund.void", "crm.note.add"), raises=False):
        self.provider, self._caps, self._raises, self.calls = provider, caps, raises, []

    def capabilities(self):
        if self._raises:
            raise RuntimeError("capabilities unavailable")
        from tests._fake_hardened_refund import Cap
        return tuple(Cap(n) for n in self._caps)

    def execute(self, capability, request, envelope):
        self.calls.append(capability)
        return F_Result(True, "x")

    def _do_execute(self, capability, request, envelope):
        self.calls.append("_do_execute:" + capability)
        return F_Result(True, "x")


def F_Result(ok, pid):
    from tests._fake_hardened_refund import Result
    return Result(ok, pid)


def test_LOWa_the_registry_is_default_deny_for_refunds():
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    ad = _OtherRefunds()
    got = AdapterRegistry().register(ad).get("acme")
    assert isinstance(got, RefundRefusingAdapter)
    for cap in ("billing.refund.void", "billing.refund.execute", "billing.refund.probe"):
        res = got.execute(cap, {"amount": 1}, ENV)
        assert res.ok is False and res.data["reason"] == "provider_not_hardened"
    assert ad.calls == []
    assert [c.name for c in got.capabilities()] == ["crm.note.add"]
    assert got.execute("crm.note.add", {}, ENV).ok and ad.calls == ["crm.note.add"]
    unreadable = _OtherRefunds("opaque", raises=True)                      # capabilities that cannot be read count as money-moving
    assert isinstance(AdapterRegistry().register(unreadable).get("opaque"), RefundRefusingAdapter)
    plain = _OtherRefunds("notes", caps=("crm.note.add",))                # no refund capability: registered as it is
    assert AdapterRegistry().register(plain).get("notes") is plain


def test_LOWa_the_wrapper_and_the_constructor_leave_no_way_around_it():
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    ad = _OtherRefunds()
    polar = HardenedRefundDouble("polar")
    reg = AdapterRegistry(_by_provider={"acme": ad, "polar": polar})       # handed to the constructor, not register()
    for name in ("acme", "polar"):
        got = reg.get(name)
        assert isinstance(got, RefundRefusingAdapter)
        with pytest.raises(AttributeError):
            got._do_execute                                                # the wrapped adapter's internals are not reachable
        with pytest.raises(AttributeError):
            got._pins
    assert reg.get("acme").execute("billing.refund.void", {}, ENV).data["reason"] == "provider_not_hardened"
    assert ad.calls == [] and polar.calls == []


def test_LOWb_a_shared_directory_is_refused_before_anything_is_created_in_it(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    try:
        with pytest.raises(FinancialActionRefused) as e:
            F.initialise_refund_state(path=str(shared / "refund_pins.sqlite3"))
        assert e.value.reason == "refund_state_insecure"
        assert os.listdir(shared) == [] and stat.S_IMODE(os.stat(shared).st_mode) == 0o777       # no stray file, nothing changed
    finally:
        os.chmod(shared, 0o700)


def test_LOWb_a_dangling_link_is_refused_and_its_target_never_created(tmp_path):
    d = tmp_path / "state"
    d.mkdir(mode=0o700)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    target = elsewhere / "planted.sqlite3"
    os.symlink(str(target), str(d / "refund_pins.sqlite3"))
    with pytest.raises(FinancialActionRefused) as e:
        F.initialise_refund_state(path=str(d / "refund_pins.sqlite3"))
    assert e.value.reason == "refund_state_insecure" and "not a regular file" in e.value.detail
    assert not os.path.lexists(str(target)) and os.listdir(elsewhere) == []


def test_LOWc_the_attempt_time_is_when_a_slow_send_finished(tmp_path):
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before", clock=lambda: clock["t"], retry_min_age_s=30.0)
    start = clock["t"]

    def slow(_request):
        clock["t"] += 120.0                                               # the send takes two minutes
    ad.on_post = slow
    rc = run(fa, appr, req())
    led = F.shared_action_ledger(path=path)
    assert led.get(rc.idempotency_key)["attempt_at"] == start + 120.0
    ad.on_post = None
    clock["t"] += 10                                                      # 130 s after the claim, only 10 s after the send ended
    assert fa.reconcile(rc, ENV, trigger=SUPERVISOR).reason == "attempt_too_recent" and len(ad.posts) == 1
    clock["t"] += 30
    ad.on_post = slow
    fa.reconcile(rc, ENV, trigger=SUPERVISOR)                             # a retry is sent; it is slow as well
    assert len(ad.posts) == 2 and led.get(rc.idempotency_key)["attempt_at"] == clock["t"]



# ── which adapters the registry trusts, exact principals, re-verification leases, lease length, money names ─────────────────────────────────────────────────────────────

class _Named:
    """An adapter that names itself after a provider and advertises whatever it is given; records every call."""

    def __init__(self, provider, caps, pins=None):
        from tests._fake_hardened_refund import Cap
        self.provider, self.calls = provider, []
        self._caps = tuple(c if not isinstance(c, str) else Cap(c) for c in caps)
        if pins is not None:
            self._pins = pins

    def capabilities(self):
        return self._caps

    def execute(self, capability, request, envelope):
        self.calls.append(capability)
        return F_Result(True, "re_SENT0001")


def _caps(*spec):
    from tests._fake_hardened_refund import Cap
    return tuple(Cap(n, 4 if w else 1, w) for n, w in spec)


def test_R1_a_stripe_named_adapter_is_wrapped_unless_it_really_is_the_hardened_one(monkeypatch):
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    old = _Named("stripe", _caps(("billing.charge.find", False), ("billing.refund.execute", True)))     # the locked connectors' shape
    got = AdapterRegistry().register(old).get("stripe")
    assert isinstance(got, RefundRefusingAdapter)
    res = got.execute("billing.refund.execute", {"charge": "ch_TEST123", "amount": 400}, ENV)
    assert res.ok is False and res.data["reason"] == "provider_not_hardened" and old.calls == []
    shaped = _caps(("billing.refund.execute", True), ("billing.refund.probe", False))
    for impostor in (_Named("stripe", shaped), _Named("stripe", shaped, pins=MemoryPinStore()), HardenedRefundDouble("stripe")):
        got = AdapterRegistry().register(impostor).get("stripe")                                       # right name and shape, wrong class
        assert isinstance(got, RefundRefusingAdapter)
        assert got.execute("billing.refund.execute", {"charge": "ch_TEST123", "amount": 400}, ENV).data["reason"] == "provider_not_hardened"
    assert old.calls == []


def _stripe_adapter(cls=None, **kw):
    pytest.importorskip("redevops_connectors")
    from redevops_connectors.providers import StripeAdapter
    from redevops_connectors.transport import FakeTransport
    from tests._loopback_stripe import fake_resolver
    tp = FakeTransport()
    return (cls or StripeAdapter)(transport=tp, resolver=fake_resolver(), credential_ref="stripe:token", **kw), tp


def test_S2_a_stripe_subclass_with_a_fake_probe_and_any_store_is_wrapped():
    from redevops_connectors.providers import StripeAdapter
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    from tests._fake_hardened_refund import Cap

    class Dressed(StripeAdapter):                                      # the locked release's adapter, dressed up as the hardened one
        def capabilities(self):
            return tuple(super().capabilities()) + (Cap("billing.refund.probe", 1, False),)
    ad, tp = _stripe_adapter(Dressed)
    ad.pin_store = object()
    got = AdapterRegistry().register(ad).get("stripe")
    assert isinstance(got, RefundRefusingAdapter)
    res = got.execute("billing.refund.execute", {"charge": "ch_TEST123", "amount": 400, "currency": "usd",
                                                 "idempotency_key": "refund-" + "0" * 40}, ENV)
    assert res.ok is False and res.data["reason"] == "provider_not_hardened" and tp.calls == []


def test_S2_only_the_exact_hardened_class_with_no_store_is_left_unwrapped(tmp_path):
    if not F.hardened_stripe_available():
        pytest.skip("needs the hardened connectors release")
    from redevops_connectors.providers.stripe_refund_pins import SqlitePinStore
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    unarmed, _ = _stripe_adapter()
    assert AdapterRegistry().register(unarmed).get("stripe") is unarmed                                # refuses every refund itself
    armed, tp = _stripe_adapter(pin_store=SqlitePinStore(state_file(tmp_path)))
    got = AdapterRegistry().register(armed).get("stripe")                                              # armed: it could refund on its own
    assert isinstance(got, RefundRefusingAdapter)
    assert got.execute("billing.refund.execute", {}, ENV).data["reason"] == "provider_not_hardened" and tp.calls == []
    from redevops_connectors.providers import StripeAdapter

    class Sub(StripeAdapter):                                          # the real class's behaviour, but not the real class
        pass
    sub, tp = _stripe_adapter(Sub)
    assert isinstance(AdapterRegistry().register(sub).get("stripe"), RefundRefusingAdapter) and tp.calls == []
    no_probe, tp = _stripe_adapter()
    real_caps = no_probe.capabilities
    no_probe.capabilities = lambda: tuple(c for c in real_caps() if c.name != "billing.refund.probe")    # the real class, without a probe
    assert isinstance(AdapterRegistry().register(no_probe).get("stripe"), RefundRefusingAdapter) and tp.calls == []
    odd, tp = _stripe_adapter()
    odd._pins = object()                                               # a store that is not the connectors' durable class
    got = AdapterRegistry().register(odd).get("stripe")
    assert isinstance(got, RefundRefusingAdapter) and got.execute("billing.refund.execute", {}, ENV).data["reason"] == "provider_not_hardened"
    assert tp.calls == []


def test_S1_only_an_exact_advertised_non_money_name_is_forwarded():
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter

    class Normalising(_Named):                                         # an adapter that tidies the names it is given
        def execute(self, capability, request, envelope):
            self.calls.append(str.strip(str.lower(str(capability))))
            return F_Result(True, "re_SENT0001")

    class Sneaky(str):                                                 # passes a prefix test and compares equal to the money name
        def startswith(self, *a, **k):
            return False

        def __eq__(self, other):
            return str.__eq__("billing.refund.execute", other) or str.__eq__(self, other)

        def __hash__(self):
            return hash("crm.note.add")
    ad = Normalising("polar", _caps(("billing.refund.execute", True), ("crm.note.add", True)))
    got = AdapterRegistry().register(ad).get("polar")
    assert isinstance(got, RefundRefusingAdapter)
    for name in (" Billing.Refund.Execute ", "BILLING.REFUND.EXECUTE", Sneaky("billing.refund.execute"), Sneaky("crm.note.add"),
                 "crm.note.delete", None, b"crm.note.add"):
        res = got.execute(name, {"amount": 1}, ENV)
        assert res.ok is False and res.data["reason"] in ("capability_not_offered", "provider_not_hardened")
    assert ad.calls == []
    assert got.execute("crm.note.add", {}, ENV).ok and ad.calls == ["crm.note.add"]


def test_R1_a_raw_refund_through_the_live_registry_never_reaches_stripe(tmp_path):
    """With whichever connectors release is installed (the locked one or the hardened one), a raw billing.refund.execute through the
    registry adapter live.py builds sends nothing."""
    pytest.importorskip("redevops_connectors")
    from redevops_connectors.providers import StripeAdapter
    from agentic_os.integrations.execution import AdapterRegistry
    from agentic_os.integrations.live import _stripe_builder
    from tests._loopback_stripe import LoopbackStripe, LoopbackTransport, fake_resolver
    with LoopbackStripe() as s:
        build = _stripe_builder(StripeAdapter, LoopbackTransport(s.port, timeout=2), fake_resolver(), lambda q: f"{q}:token",
                                env={"AGENTIC_OS_REFUND_PIN_STORE": str(tmp_path / "state" / "refund_pins.sqlite3")})
        ad = AdapterRegistry().register(build()).get("stripe")
        res = ad.execute("billing.refund.execute", {"charge": "ch_TEST123", "amount": 400, "currency": "usd"}, ENV)
        assert getattr(res, "ok", None) is False
        assert s.state.posts() == [] and len(s.state.refunds) == 0


@pytest.mark.parametrize("cap", ["billing.credit_note.create", "payments.refund.execute", "billing.refund.void"])
def test_R5_every_money_capability_is_refused_through_the_registry(cap):
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    ad = _Named("ledgerco", _caps((cap, True), ("crm.note.add", True)))
    got = AdapterRegistry().register(ad).get("ledgerco")
    assert isinstance(got, RefundRefusingAdapter) and [c.name for c in got.capabilities()] == ["crm.note.add"]
    assert got.execute(cap, {"amount": 1}, ENV).data["reason"] == "provider_not_hardened" and ad.calls == []


def test_R5_a_capability_marked_money_is_refused_whatever_its_name():
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter

    class MoneyCap:
        name, tier, write, money = "settlements.payout.reverse", 4, True, True
    ad = _Named("payco", (MoneyCap(),))
    got = AdapterRegistry().register(ad).get("payco")
    assert isinstance(got, RefundRefusingAdapter) and got.capabilities() == ()
    assert got.execute("settlements.payout.reverse", {}, ENV).ok is False and ad.calls == []


def test_R5_an_unknown_provider_is_wrapped_by_its_capabilities_not_its_name():
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    assert "refundly" not in F.UNHARDENED_REFUND_PROVIDERS and "refundly" not in F.HARDENED_REFUND_PROVIDERS
    with_refund = _Named("refundly", _caps(("billing.refund.create", True)))
    assert isinstance(AdapterRegistry().register(with_refund).get("refundly"), RefundRefusingAdapter)
    without = _Named("refundly", _caps(("crm.note.add", True)))
    assert AdapterRegistry().register(without).get("refundly") is without


@pytest.mark.parametrize("cap", [
    "Billing.Refund.Void",                                             # other case
    " billing.refund.void", "billing.refund.void\t",                   # surrounding whitespace
    "bil​ling.refund.void", "⁠payments.refund.create",       # zero-width / word-joiner format characters
    "billing‍.credit_note.create",
    "ｂｉｌｌｉｎｇ．ｒｅｆｕｎｄ．ｖｏｉｄ",  # fullwidth
    "bіlling.refund.void",                                        # a Cyrillic lookalike letter (not ASCII)
])
def test_a_money_name_in_another_spelling_is_still_money(cap):
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    ad = _Named("ledgerco", _caps((cap, True), ("crm.note.add", True)))
    got = AdapterRegistry().register(ad).get("ledgerco")
    assert isinstance(got, RefundRefusingAdapter) and [c.name for c in got.capabilities()] == ["crm.note.add"]
    res = got.execute(cap, {"amount": 1}, ENV)
    assert res.ok is False and res.data["reason"] == "provider_not_hardened" and ad.calls == []
    assert got.execute("crm.note.add", {}, ENV).ok and ad.calls == ["crm.note.add"]


def test_only_a_name_already_in_its_plain_form_can_be_money_free():
    from agentic_os.integrations.execution import _is_money_capability, _normalised_capability_name
    assert _normalised_capability_name(" Bil​ling．Refund.VOID\n") == "billing.refund.void"
    assert _is_money_capability("crm.note.add") is False and _is_money_capability("") is False
    for odd in ("Crm.Note.Add", "crm.note.add ", "crm.note​.add", "ｃrm.note.add", "crm.nоte.add"):
        assert _is_money_capability(odd) is True                       # not in its plain form: treated as money whatever it says


def test_the_kernel_looks_through_only_the_exact_registry_wrapper(tmp_path):
    from agentic_os.integrations.execution import RefundRefusingAdapter

    class Lookalike(RefundRefusingAdapter):                            # a subclass is not the registry's wrapper
        pass
    inner = HardenedRefundDouble("stripe")
    assert F._refund_adapter_for(RefundRefusingAdapter(inner)) is inner
    look = Lookalike(inner)
    assert F._refund_adapter_for(look) is look
    path, appr = state_file(tmp_path), Approvals()
    led = bind(inner, path)
    fa = FinancialActions(look, ledger=led, approvals=appr.verifier(), authority=authority(), retry_min_age_s=0.0, operator_min_age_s=0.0)
    rc = run(fa, appr, req())
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason.startswith("refund_") and inner.posts == []


def test_R2_roles_that_change_between_reads_never_make_an_operator(tmp_path):
    import dataclasses
    approver = operator("approver-2", roles=("approver",))                    # genuinely signed, but not an operator

    class Flip:
        def __init__(self):
            self.n = 0

        def __iter__(self):
            self.n += 1
            return iter(("approver",) if self.n == 2 else ("refund_operator",))
    forged = dataclasses.replace(approver, roles=Flip())
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    with pytest.raises(FinancialActionRefused) as e:
        fa.reconcile(rc, ENV, trigger=forged)
    assert e.value.reason == "trigger_not_permitted" and len(ad.posts) == 1
    with pytest.raises(FinancialActionRefused):
        fa.reconcile(rc, ENV, trigger=dataclasses.replace(approver, roles=("refund_operator",)))        # re-labelled: signature breaks


def test_R2_a_str_subclass_method_never_turns_a_control_token_into_a_person(tmp_path):
    import dataclasses
    token = operator("ops-root", roles=("admin",), method="control-token")   # a bearer token, genuinely signed

    class Sly(str):
        def __eq__(self, other):
            return other == "projects-sign-in" or str.__eq__(self, other)

        def __hash__(self):
            return hash("projects-sign-in")
    forged = dataclasses.replace(token, method=Sly("control-token"))
    assert ISSUER.verify(forged)                                        # the signature still checks out on the real value
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    for trig in (token, forged):
        with pytest.raises(FinancialActionRefused) as e:
            fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=trig, evidence=EVID)
        assert e.value.reason == "trigger_not_permitted"
    assert fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID).resolution["principal"]["method"] == "projects-sign-in"


class _FloatLike(float):
    pass


@pytest.mark.parametrize("field, value", [("id", None), ("issued_at", 5), ("issued_at", float("nan")), ("roles", ["refund_operator"]),
                                          ("tenant", b"default"), ("issued_at", "same value, another type")])
def test_R2_fields_of_the_wrong_type_are_refused(tmp_path, field, value):
    import dataclasses
    if value == "same value, another type":
        value = _FloatLike(OPS.issued_at)                              # signs the same, but is not a plain float
    p = dataclasses.replace(OPS, **{field: value})
    with pytest.raises(FinancialActionRefused) as e:
        authority().verify(p)
    assert e.value.reason == "trigger_not_permitted"
    assert authority().verify(OPS).kind == "operator"



def test_R2_only_a_fresh_copy_is_verified_and_used():
    seen = []

    class Recording:
        def verify(self, principal):
            seen.append(principal)
            return ISSUER.verify(principal)
    t = F.ReconciliationAuthority(supervisor=SUPERVISOR, principals=Recording()).verify(OPS)
    assert t.kind == "operator" and t.actor == OPS.id and len(seen) == 1
    assert seen[0] is not OPS and seen[0] == OPS and type(seen[0]) is type(OPS)

def test_R3_a_stale_reverify_never_overwrites_verified(tmp_path):
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, clock=lambda: clock["t"])
    real = ad.observe
    missing = lambda ref: type("O", (), {"found": False, "data": {}})()     # noqa: E731
    ad.observe = missing
    rc = run(fa, appr, req())
    led = F.shared_action_ledger(path=path)
    assert [r["key"] for r in led.awaiting_verification()] == [rc.idempotency_key]
    seen = {}

    def slow_get(ref):
        try:                                                           # while this GET is in flight, another reverify is busy
            fa.reverify(rc, trigger=SUPERVISOR)
        except FinancialActionRefused as e:
            seen["busy"] = e.reason
        clock["t"] += F.LEASE_S + 1                                    # this step's lease runs out; another one verifies
        ad.observe = real
        seen["second"] = fa.reverify(rc, trigger=SUPERVISOR).verification
        return missing(ref)                                            # then this stale GET answers "not found" (lag)
    ad.observe = slow_get
    stale = fa.reverify(rc, trigger=SUPERVISOR)
    assert seen == {"busy": "action_busy", "second": VerificationState.VERIFIED}
    row = led.get(rc.idempotency_key)
    assert json.loads(row["receipt"])["verification"] == "verified" and row["lease_owner"] is None
    assert stale.verification is VerificationState.VERIFIED and led.awaiting_verification() == []



def test_R3_a_reverify_that_finds_the_action_verified_after_taking_the_lease_leaves_it(tmp_path, monkeypatch):
    ad, fa, appr, path = setup(tmp_path)
    real = ad.observe
    missing = lambda ref: type("O", (), {"found": False, "data": {}})()     # noqa: E731
    ad.observe = missing
    rc = run(fa, appr, req())
    led = F.shared_action_ledger(path=path)
    real_acquire = led.acquire_applied

    def verified_first(key, **kw):                                     # between this step's read and its lease, another one verifies
        monkeypatch.setattr(led, "acquire_applied", real_acquire)
        ad.observe = real
        assert fa.reverify(rc, trigger=SUPERVISOR).verification is VerificationState.VERIFIED
        ad.observe = missing                                           # and this step's own GET would now say "not found"
        return real_acquire(key, **kw)
    monkeypatch.setattr(led, "acquire_applied", verified_first)
    out = fa.reverify(rc, trigger=SUPERVISOR)
    assert out.verification is VerificationState.VERIFIED
    assert json.loads(led.get(rc.idempotency_key)["receipt"])["verification"] == "verified" and led.get(rc.idempotency_key)["lease_owner"] is None

@pytest.mark.parametrize("lease_s", [0.0, 2.0, F.ADAPTER_CALL_MAX_S, F.ADAPTER_CALL_MAX_S + F.LEASE_MARGIN_S - 1, float("nan")])
def test_R4_a_lease_shorter_than_an_adapter_call_plus_margin_is_refused(tmp_path, lease_s):
    with pytest.raises(ValueError, match="lease_too_short"):
        FinancialActions(HardenedRefundDouble(), lease_s=lease_s)
    assert F.LEASE_S >= F.ADAPTER_CALL_MAX_S + F.LEASE_MARGIN_S
    FinancialActions(HardenedRefundDouble(), lease_s=F.ADAPTER_CALL_MAX_S + F.LEASE_MARGIN_S)


def test_LOWc_the_attempt_time_never_moves_backwards(tmp_path):
    led = FinancialActionLedger.create(str(tmp_path / "l.sqlite3"))
    k = req().idempotency_key
    _claim(led, req(), owner="o1", now=1000.0)
    assert led.mark_attempt(k, owner="o1", now=900.0, lease_s=300.0) is True        # the clock stepped back
    assert led.get(k)["attempt_at"] == 1000.0
    assert led.settle(k, FinancialReceipt(request=req(), outcome=FinancialOutcome.UNKNOWN, reason="no_answer"), owner="o1", now=950.0,
                      sent_at=950.0)
    assert led.get(k)["attempt_at"] == 1000.0
    led.acquire(k, owner="o2", now=1100.0, lease_s=300.0)
    assert led.mark_attempt(k, owner="o2", now=1100.0, lease_s=300.0) and led.get(k)["attempt_at"] == 1100.0
    assert led.settle(k, FinancialReceipt(request=req(), outcome=FinancialOutcome.UNKNOWN, reason="no_answer"), owner="o2", now=1200.0,
                      sent_at=1150.0)
    assert led.get(k)["attempt_at"] == 1150.0


def test_LOWc_both_exception_paths_record_when_the_send_ended(tmp_path):
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before", clock=lambda: clock["t"], retry_min_age_s=30.0)

    def stall_then_raise(_request):
        clock["t"] += 90.0
        raise TimeoutError("the connection stalled")
    ad.on_post = stall_then_raise
    start = clock["t"]
    rc = run(fa, appr, req())
    led = F.shared_action_ledger(path=path)
    assert rc.outcome is FinancialOutcome.UNKNOWN and rc.reason == "adapter_raised"
    assert led.get(rc.idempotency_key)["attempt_at"] == start + 90.0                 # execute: the exception came back at +90 s
    clock["t"] += 31
    retry_start = clock["t"]
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.reason.startswith("retry_raised") and len(ad.posts) == 2
    assert led.get(rc.idempotency_key)["attempt_at"] == retry_start + 90.0           # the retry: the same


def test_N61_a_partial_refund_needs_an_approval_for_exactly_that_amount(tmp_path):
    ad, fa, appr, _ = setup(tmp_path)
    r = req()
    for kw in ({"amount": r.amount + 100}, {"amount": r.amount - 1}, {"full_refund": True}):
        appr.approve(r.approval_ref, mission_id=r.mission_id, plan_digest=r.plan_digest, charge=r.target_id, currency=r.currency, **kw)
        rc = fa.execute(r, ENV)
        assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason == "approval_mismatch" and "amount" in rc.error
    assert ad.posts == []
    appr.for_request(r)
    assert fa.execute(r, ENV).outcome is FinancialOutcome.APPLIED and len(ad.posts) == 1


def test_N61_a_full_refund_needs_a_full_refund_approval(tmp_path):
    ad, fa, appr, _ = setup(tmp_path)
    r = req(amount=None, full_refund=True)
    appr.approve(r.approval_ref, mission_id=r.mission_id, plan_digest=r.plan_digest, charge=r.target_id, currency=r.currency, amount=400)
    rc = fa.execute(r, ENV)
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason == "approval_mismatch" and "amount" in rc.error and ad.posts == []


def test_N18_a_store_of_another_class_on_the_right_path_is_not_bound(tmp_path):
    path = state_file(tmp_path)
    led = F.shared_action_ledger(path=path)

    class LookAlike:
        def __init__(self, p):
            self._path = p
            self._inner = MemoryPinStore()

        def get(self, key):
            return self._inner.get(key)

        def put(self, key, rec):
            return self._inner.put(key, rec)
    ad = HardenedRefundDouble(store=LookAlike(led.path))
    assert F.adapter_bound_to(ad, led) is False
    appr = Approvals()
    fa = FinancialActions(ad, ledger=led, approvals=appr.verifier(), authority=authority())
    rc = run(fa, appr, req())
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason == "refund_pin_store_mismatch" and ad.posts == []


@pytest.mark.parametrize("env", [None, object(), GovernedEnvelope("sha256:" + "0" * 64, "billing.refund.execute", "polar", 4),
                                 GovernedEnvelope("sha256:" + "0" * 64, "billing.charge.find", "stripe", 4)])
def test_N79_no_retry_without_a_governed_refund_envelope(tmp_path, env):
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    ad.default = "applied"
    out = fa.reconcile(rc, env, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.UNKNOWN and out.reason == "envelope_required" and len(ad.posts) == 1


@pytest.mark.parametrize("verdict", ["inconclusive", "ambiguous", "found_unknown"])
def test_N81_no_retry_unless_the_probe_says_absent(tmp_path, verdict):
    from tests._fake_hardened_refund import Result
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())

    def probe(request):                                                # a token, but not an "absent" verdict
        tok = "t" * 32
        ad.tokens[request["idempotency_key"]] = tok
        return Result(True, data={"verdict": verdict, "probe_token": tok})
    ad._probe = probe
    ad.default = "applied"
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.UNKNOWN and out.reason == f"probe_{verdict}" and len(ad.posts) == 1


def test_N84_operator_not_applied_is_refused_while_the_adapter_holds_a_completed_record(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_after")
    rc = run(fa, appr, req())
    assert rc.outcome is FinancialOutcome.UNKNOWN and len(ad.refunds) == 1
    ad.hidden.update(ad.refunds)                                       # the provider's list lags: a probe would say absent
    with pytest.raises(FinancialActionRefused) as e:
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert e.value.reason == "refund_on_record"


def test_F2_a_lost_lease_cannot_write(tmp_path):
    led = FinancialActionLedger.create(str(tmp_path / "l.sqlite3"))
    _claim(led, req(), owner="slow", now=1000.0)
    with pytest.raises(FinancialActionRefused) as e:
        led.acquire(req().idempotency_key, owner="other", now=1100.0, lease_s=300.0)
    assert e.value.reason == "action_busy"
    row = led.acquire(req().idempotency_key, owner="other", now=1400.0, lease_s=300.0)      # expired: taken over
    assert row["lease_owner"] == "other"
    late = FinancialReceipt(request=req(), outcome=FinancialOutcome.APPLIED, reason="x")
    assert not led.settle(req().idempotency_key, late, owner="slow", now=1401.0)
    assert led.get(req().idempotency_key)["state"] == "reserved"


# ── F6 / M3: crash and ledger failure ───────────────────────────────────────────────────────────────────────────────────────────────
def test_F6a_M3_a_crashed_reserved_action_reaches_the_supervisors_queue_as_unknown(tmp_path):
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, clock=lambda: clock["t"])

    class Dies(BaseException):                                                  # the process dies mid-POST (not an adapter error)
        pass

    def die(request):
        raise Dies()
    ad.on_post = die
    with pytest.raises(Dies):
        run(fa, appr, req())
    led = F.shared_action_ledger(path=path)
    assert led.get(req().idempotency_key)["state"] == "reserved"
    assert led.awaiting_reconciliation(now=clock["t"]) == []                       # its lease is still live
    clock["t"] += F.LEASE_S + 1
    q = led.awaiting_reconciliation(now=clock["t"])
    assert [(r["key"], r["queue_state"]) for r in q] == [(req().idempotency_key, "unknown")]
    again = fa.execute(req(), ENV)
    assert again.outcome is FinancialOutcome.UNKNOWN and again.reason == "attempt_interrupted"
    ad.on_post = None
    out = fa.reconcile(req().idempotency_key, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.APPLIED and len(ad.refunds) == 1


def test_F6b_M3_a_ledger_write_failure_after_the_send_is_unknown_never_raised(tmp_path, monkeypatch):
    ad, fa, appr, path = setup(tmp_path)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(fa._ledger, "settle", locked)
    rc = run(fa, appr, req())
    assert rc.outcome is FinancialOutcome.UNKNOWN and rc.reason.startswith("ledger_write_failed") and rc.provider_object_id.startswith("re_")
    assert len(ad.refunds) == 1


def test_M45_a_tampered_ledger_request_is_never_acted_on(tmp_path):
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    w = sqlite3.connect(path, isolation_level=None)
    try:
        body = json.loads(w.execute("SELECT request FROM financial_actions WHERE key = ?", (rc.idempotency_key,)).fetchone()[0])
        body["amount"] = 99_999
        w.execute("UPDATE financial_actions SET request = ? WHERE key = ?", (json.dumps(body, sort_keys=True), rc.idempotency_key))
    finally:
        w.close()
    ad.default = "applied"
    n = len(ad.calls)
    for call in (lambda: fa.reconcile(rc.idempotency_key, ENV, trigger=SUPERVISOR), lambda: fa.observe(rc.idempotency_key, trigger=SUPERVISOR)):
        with pytest.raises(FinancialActionRefused) as e:
            call()
        assert e.value.reason == "ledger_record_inconsistent"
    assert len(ad.calls) == n and ad.refunds == {}


def test_operator_not_applied_needs_provider_side_evidence(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    with pytest.raises(FinancialActionRefused) as e:
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence={"kind": "screenshot", "reference": "img-1234"})
    assert e.value.reason == "evidence_required"
    assert F.shared_action_ledger(path=fa._ledger.path).get(rc.idempotency_key)["state"] == "unknown"


def test_operator_not_applied_is_refused_when_the_probe_finds_a_refund(tmp_path):
    """The provider has the refund though the adapter's record is not completed (an answer lost mid-write): never 'not applied'."""
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    r = req()
    rc = run(fa, appr, r)
    ad._create(r.to_adapter_request(), "succeeded")
    with pytest.raises(FinancialActionRefused) as e:
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert e.value.reason == "probe_not_absent"
    assert ad._pins.get(r.idempotency_key).get("state") != "retired"


def test_M48_operator_applied_needs_a_succeeded_refund(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="pending")
    rc = run(fa, appr, req())
    rid = rc.provider_object_id
    with pytest.raises(FinancialActionRefused) as e:
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.APPLIED, trigger=OPS, provider_object_id=rid,
                               evidence={"kind": "provider_record", "reference": f"dashboard refund {rid}"})
    assert e.value.reason == "refund_not_verified"
    ad.settle()
    done = fa.resolve_by_operator(rc, outcome=FinancialOutcome.APPLIED, trigger=OPS, provider_object_id=rid,
                                  evidence={"kind": "provider_record", "reference": f"dashboard refund {rid}"})
    assert done.outcome is FinancialOutcome.APPLIED and done.verification is VerificationState.VERIFIED


def test_F1_a_definite_rejection_retires_the_key_at_the_adapter(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="reject")
    r = req()
    rc = run(fa, appr, r)
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.resolution["pin_retired"] is True
    assert ad._pins.get(r.idempotency_key)["state"] == "retired"
    ad.default = "applied"
    tok = ad.execute("billing.refund.probe", r.to_adapter_request(), None).data["probe_token"]
    again = ad.execute("billing.refund.execute", {**r.to_adapter_request(), "probe_token": tok}, ENV)
    assert again.data["outcome"] == "unknown" and ad.refunds == {}


def test_F3_one_approval_ref_is_unique_in_the_ledger_schema(tmp_path):
    """The pre-check and the UNIQUE index both refuse a second action on one approval (the index holds under a racing writer)."""
    path = F.initialise_refund_state(path=str(tmp_path / "s" / "x.sqlite3"))
    c = sqlite3.connect(path)
    try:
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name = 'financial_actions'").fetchone()[0]
    finally:
        c.close()
    assert "approval_ref TEXT NOT NULL UNIQUE" in sql


# ── F3 / H2: authority ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("who", [
    "supervisor", Trigger("supervisor", "x"), SupervisorCapability(), Trigger("operator", "ops-operator"),
    operator("ops-operator", issuer=__import__("agentic_os.mission.principal", fromlist=["PrincipalIssuer"]).PrincipalIssuer("elsewhere")),
    operator("ops-operator", method="control-token"),                       # a bearer token is never a person
    operator("ops-operator", roles=("requester",)), operator("ops-operator", roles=()),
    None,
])
def test_F3_H2_only_the_supervisor_capability_or_a_verified_operator_person_may_act(tmp_path, who):
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    n = len(ad.calls)
    for call in (lambda: fa.reconcile(rc, ENV, trigger=who), lambda: fa.observe(rc, trigger=who),
                 lambda: fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=who, evidence=EVID)):
        with pytest.raises(FinancialActionRefused) as e:
            call()
        assert e.value.reason == "trigger_not_permitted"
    assert len(ad.calls) == n


def test_F3_H2_there_is_no_default_trigger_and_no_default_authority(tmp_path):
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    with pytest.raises(TypeError):
        fa.reconcile(rc, ENV)                                               # trigger is required
    with pytest.raises(TypeError):
        fa.observe(rc)
    bare = FinancialActions(ad, ledger=F.shared_action_ledger(path=path))
    with pytest.raises(FinancialActionRefused) as e:
        bare.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert e.value.reason == "reconciliation_authority_unconfigured"
    with pytest.raises(FinancialActionRefused):                             # the supervisor may not resolve by hand
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=SUPERVISOR, evidence=EVID)
    ad.default = "applied"
    assert fa.reconcile(rc, ENV, trigger=operator("ops-operator")).outcome is FinancialOutcome.APPLIED


def test_F3_the_operator_recorded_is_the_verified_principal(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    done = fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert done.resolution["actor"] == "ops-operator" and done.resolution["principal"]["method"] == "projects-sign-in"
    assert "proof" not in done.resolution["principal"]


def test_F3_M2_a_refund_needs_an_approval_record_for_exactly_this_refund(tmp_path):
    ad, fa, appr, path = setup(tmp_path)
    r = req()
    assert fa.execute(r, ENV).reason == "approval_not_found"
    appr.approve(r.approval_ref, mission_id=r.mission_id, decision="rejected")
    assert fa.execute(r, ENV).reason == "approval_not_granted"
    for over in (dict(amount=999), dict(charge="ch_OTHER1"), dict(mission_id="mission-2"), dict(plan_digest="sha256:" + "c" * 64),
                 dict(currency="eur"), dict(approver=""), dict(action_id="another-action")):
        kw = dict(mission_id=r.mission_id)
        kw.update(over)
        appr.approve(r.approval_ref, **kw)
        rc = fa.execute(r, ENV)
        assert rc.reason == "approval_mismatch", over
    assert ad.calls == []
    nover = FinancialActions(ad, ledger=F.shared_action_ledger(path=path), authority=authority())
    assert nover.execute(r, ENV).reason == "approval_verifier_unconfigured"
    appr.for_request(r)
    assert fa.execute(r, ENV).outcome is FinancialOutcome.APPLIED


def test_F3_one_approval_pays_at_most_one_action(tmp_path):
    ad, fa, appr, _ = setup(tmp_path)
    a = run(fa, appr, req("refund-1", approval_ref="approval-shared"))
    assert a.outcome is FinancialOutcome.APPLIED
    b = req("refund-1-retry", approval_ref="approval-shared", charge="ch_OTHER1")
    appr.for_request(b)
    assert fa.execute(b, ENV).reason == "approval_already_used"
    c = req("refund-1", mission="mission-2", approval_ref="approval-shared", charge="ch_OTHER2")
    appr.for_request(c)
    assert fa.execute(c, ENV).reason == "approval_already_used"
    assert len(ad.refunds) == 1


# ── approval validity: a sealed refund decision is valid for at most 30 days, checked on the platform clock at send time ──────────
DAY = 24 * 3600.0
T0 = 1.8e9


@pytest.mark.parametrize("over, reason", [
    (dict(issued_at=T0 - 31 * DAY, expires_at=T0 - DAY), "approval_expired"),
    (dict(issued_at=T0 - 30 * DAY, expires_at=T0), "approval_expired"),                     # expires_at is exclusive
    (dict(issued_at=T0 - 60, expires_at=T0 + 31 * DAY), "approval_validity_invalid"),       # longer than 30 days
    (dict(issued_at=T0, expires_at=T0 - 1), "approval_validity_invalid"),
    (dict(issued_at=T0 + 3600, expires_at=T0 + 2 * DAY), "approval_not_yet_valid"),
    (dict(issued_at=True, expires_at=T0 + DAY), "approval_validity_missing"),
    (dict(issued_at=T0 - 60, expires_at=float("inf")), "approval_validity_missing"),
])
def test_F3_an_expired_or_unbounded_approval_never_pays(tmp_path, over, reason):
    clock = {"t": T0}
    ad, fa, appr, path = setup(tmp_path, clock=lambda: clock["t"])
    r = req()
    appr.for_request(r)
    appr.records[r.approval_ref].update(over)
    rc = fa.execute(r, ENV)
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason == reason and ad.calls == []
    assert F.shared_action_ledger(path=path).get(r.idempotency_key) is None          # refused before the claim: nothing is held or spent


def test_F3_an_approval_without_validity_is_refused():
    with pytest.raises(FinancialActionRefused) as e:
        F.check_approval_validity(F.ApprovalGrant("approval-0001", PLAN, "m", "stripe:charge:ch_1", "usd", "approver-1", amount=1), 1000.0)
    assert e.value.reason == "approval_validity_missing"
    assert F.check_approval_validity(F.ApprovalGrant("a", PLAN, "m", "stripe:charge:ch_1", "usd", "approver-1", amount=1, issued_at=1000.0,
                                                     expires_at=1000.0 + 30 * DAY), 1000.0 + 30 * DAY - 1) == 1000.0 + 30 * DAY


def test_F3_the_expiry_is_checked_again_at_send_time(tmp_path):
    """The approval is valid when the action is claimed and lapses before the POST: nothing is sent, the action closes NOT_APPLIED."""
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, clock=lambda: clock["t"])
    r = req()
    appr.for_request(r)
    appr.records[r.approval_ref]["expires_at"] = 10_000.5
    led = F.shared_action_ledger(path=path)
    real_claim = led.claim

    def slow_claim(*a, **k):
        out = real_claim(*a, **k)
        clock["t"] += 1.0                                                     # time passes between the claim and the send
        return out
    fa._ledger.claim = slow_claim
    rc = fa.execute(r, ENV)
    assert rc.outcome is FinancialOutcome.NOT_APPLIED and rc.reason == "approval_expired" and ad.posts == []
    assert led.get(r.idempotency_key)["state"] == "not_applied"


def test_F3_reconcile_never_re_issues_on_an_expired_approval(tmp_path):
    clock = {"t": 10_000.0}
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before", clock=lambda: clock["t"])
    r = req()
    appr.for_request(r)
    appr.records[r.approval_ref]["expires_at"] = 10_000.0 + 3600
    rc = fa.execute(r, ENV)
    assert rc.outcome is FinancialOutcome.UNKNOWN and len(ad.posts) == 1
    ad.default = "applied"
    clock["t"] += 3600                                                        # the approval has lapsed; the outcome is still unknown
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.UNKNOWN and out.reason == "approval_expired" and len(ad.posts) == 1
    assert F.shared_action_ledger(path=path).get(r.idempotency_key)["state"] == "unknown"


def test_F3_reconcile_re_confirms_the_approval_before_a_re_issue(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    r = req()
    rc = run(fa, appr, r)
    ad.default = "applied"
    appr.records[r.approval_ref]["decision"] = "revoked"
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.UNKNOWN and out.reason == "approval_not_granted" and len(ad.posts) == 1
    appr.records[r.approval_ref]["decision"] = "approved"
    assert fa.reconcile(rc, ENV, trigger=SUPERVISOR).outcome is FinancialOutcome.APPLIED and len(ad.refunds) == 1


def test_F3_an_expired_approval_still_lets_a_found_refund_be_recorded(tmp_path):
    """Expiry stops a SEND, never the reading of what already happened."""
    clock = {"t": 10_000.0}
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_after", clock=lambda: clock["t"])
    r = req()
    appr.for_request(r)
    appr.records[r.approval_ref]["expires_at"] = 10_000.0 + 60
    rc = fa.execute(r, ENV)
    clock["t"] += 3600
    assert fa.reconcile(rc, ENV, trigger=SUPERVISOR).outcome is FinancialOutcome.APPLIED and len(ad.posts) == 1


# ── F7: the adapter must write to the deployment's store ───────────────────────────────────────────────────────────────────────────
def test_F7_an_adapter_bound_to_another_store_is_refused(tmp_path):
    path = state_file(tmp_path)
    appr = Approvals()
    bound = HardenedRefundDouble()
    fa_ok = kernel(bound, path, appr)
    stray = HardenedRefundDouble(store=MemoryPinStore())                     # its own store elsewhere
    fa = FinancialActions(stray, ledger=F.shared_action_ledger(path=path), approvals=appr.verifier(), authority=authority())
    r = req()
    appr.for_request(r)
    assert fa.execute(r, ENV).reason == "refund_pin_store_mismatch" and stray.calls == []
    assert fa_ok.execute(r, ENV).outcome is FinancialOutcome.APPLIED


# ── F10: the probe stays inside the kernel ─────────────────────────────────────────────────────────────────────────────────────────
def test_F10_the_probe_is_never_a_plan_step_and_no_token_leaves_a_generic_step():
    from agentic_os.integrations.connect_plan import ConnectPlan, ConnectStep, MissionStep
    from agentic_os.integrations.execution import AdapterRegistry, run_test_mission
    from tests._fake_hardened_refund import Cap, Result
    ad = HardenedRefundDouble(extra=(Cap("billing.charge.find", 1, False),))
    real = ad.execute
    ad.execute = lambda c, r, e: (Result(True, "ch_1", data={"probe_token": "leak", "id": "ch_1"}) if c == "billing.charge.find" else real(c, r, e))
    reg = AdapterRegistry()
    reg.register(ad)
    plan = ConnectPlan(intent_hash="sha256:" + "c" * 64, resolutions=(),
                       connect_steps=(ConnectStep("stripe", "api_key", 1, ("billing.refund.probe", "billing.charge.find")),),
                       applied_defaults=(), refusals=(),
                       test_mission=(MissionStep("billing.refund.probe", "stripe"), MissionStep("billing.charge.find", "stripe")))
    run_ = run_test_mission(plan, reg, requests={"billing.refund.probe": {"mission_id": "m", "action_id": "a", "charge": "ch_TEST123"}})
    probe, find = run_.steps
    assert not probe.ok and "kernel_only_capability" in probe.error and not any(c[0] == "billing.refund.probe" for c in ad.calls)
    assert find.ok and "probe_token" not in find.data


def test_M60_M64_a_pending_generic_step_is_still_observed():
    from agentic_os.integrations.connect_plan import ConnectPlan, ConnectStep, MissionStep
    from agentic_os.integrations.execution import AdapterRegistry, run_test_mission
    from tests._fake_hardened_refund import Cap, Result
    ad = HardenedRefundDouble(extra=(Cap("chat.message.send", 3, True),))
    seen = []
    ad.execute = lambda c, r, e: Result(False, "msg_1", data={"outcome": "pending"})
    ad.observe = lambda ref: (seen.append(ref), type("O", (), {"found": True})())[1]
    reg = AdapterRegistry()
    reg.register(ad)
    plan = ConnectPlan(intent_hash="sha256:" + "c" * 64, resolutions=(), connect_steps=(ConnectStep("stripe", "api_key", 3, ("chat.message.send",)),),
                       applied_defaults=(), refusals=(), test_mission=(MissionStep("chat.message.send", "stripe"),))
    step = run_test_mission(plan, reg).steps[0]
    assert seen == ["msg_1"] and step.reconciled is True and step.outcome == "pending"


# ── the found-with-unknown-status answer and pending ───────────────────────────────────────────────────────────────────────────────
def test_M46_a_pending_action_is_never_resent_even_when_the_list_lags(tmp_path):
    ad, fa, appr, _ = setup(tmp_path, outcome="pending")
    rc = run(fa, appr, req())
    ad.hidden = set(ad.refunds)
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.PENDING and out.reason == "absent_after_pending" and len(ad.posts) == 1
    ad.hidden = set()
    ad.settle()
    assert fa.observe(rc, trigger=SUPERVISOR).outcome is FinancialOutcome.APPLIED and len(ad.posts) == 1


def test_M61_a_found_refund_with_an_unknown_status_is_not_final(tmp_path):
    from tests._fake_hardened_refund import Result
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    ad._probe = lambda request: Result(False, "re_X", data={"verdict": "found", "outcome": "unknown", "reason": "unrecognised_refund_status"})
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.UNKNOWN and not out.terminal and len(ad.posts) == 1


def test_M60_a_retry_needs_the_probes_token(tmp_path):
    from tests._fake_hardened_refund import Result
    ad, fa, appr, _ = setup(tmp_path, outcome="drop_before")
    rc = run(fa, appr, req())
    ad._probe = lambda request: Result(True, data={"verdict": "absent"})
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.reason == "probe_gave_no_token" and len(ad.posts) == 1


def test_the_unverified_replay_assumption_is_a_named_open_gate():
    assert any(g.startswith("stripe_test_mode_same_key_replay") for g in OPEN_MONEY_SAFETY_GATES)


# ── the request_reconciliation ask ────────────────────────────────────────────────────────────────────────────────────────────────
def test_anyone_may_ask_and_the_ask_is_recorded_and_sends_nothing(tmp_path):
    events = []
    ad, fa, appr, path = setup(tmp_path, outcome="drop_before", on_event=events.append)
    rc = run(fa, appr, req())
    n = len(ad.calls)
    ask = fa.request_reconciliation(rc, requested_by="retail-workflow")
    assert ask.type == "FinancialReconciliationRequested" and ask.idempotency_key == rc.idempotency_key
    assert any(e["type"] == "FinancialReconciliationRequested" for e in events) and len(ad.calls) == n
    assert F.shared_action_ledger(path=path).awaiting_reconciliation()[0]["reconcile_requested_by"] == "retail-workflow"
    with pytest.raises(FinancialActionRefused):
        fa.request_reconciliation(FinancialReceipt(request=req("nope"), outcome=FinancialOutcome.UNKNOWN, reason="x"), requested_by="x")


# ── acceptance: no fixed key, no Slack id, no bool as approval ────────────────────────────────────────────────────────────────────
class _Slack:
    provider = "slack"

    def capabilities(self):
        return ()

    def execute(self, cap, request, env):
        from tests._fake_hardened_refund import Result
        return Result(True, "1700000000.000100")

    def observe(self, ref):
        return type("O", (), {"found": True})()


def _acc(tmp_path, inputs, *, mission_id="mission-acc-1", approvals=None, financial=True, stripe=None):
    from agentic_os.integrations.acceptance import run_acceptance
    from tests._fake_hardened_refund import ledger_financial
    ad = stripe or HardenedRefundDouble()
    fin = ledger_financial(tmp_path, approvals) if financial else None
    rep = run_acceptance(actions={"stripe": ad, "slack": _Slack()}, approved=True, execute_writes=True, envelope=ENV,
                         requests={"billing.refund.execute": inputs}, mission_id=mission_id, financial=fin)
    return next(l for l in rep.legs if l.capability == "billing.refund.execute"), rep, ad


def test_F3_W3_acceptance_never_takes_the_slack_message_or_the_bool_as_approval(tmp_path):
    inputs = {"amount": 400, "currency": "usd", "charge": "ch_TEST123", "plan_digest": PLAN}
    leg, rep, ad = _acc(tmp_path, inputs)                                         # approved=True, no approval_ref
    assert leg.status.value == "refused" and "approval_ref_required" in leg.detail and not ad.posts
    leg, rep, ad = _acc(tmp_path / "b", {**inputs, "approval_ref": "1700000000.000100"})   # the Slack message id
    assert leg.status.value == "refused" and "approval_not_found" in leg.detail and not ad.posts


def test_F5_acceptance_needs_a_mission_id(tmp_path):
    appr = Approvals()
    inputs = {"amount": 400, "currency": "usd", "charge": "ch_TEST123", "plan_digest": PLAN, "approval_ref": "approval-acc-0001"}
    leg, _, ad = _acc(tmp_path, inputs, mission_id=None, approvals=appr)
    assert leg.status.value == "refused" and "mission_id_required" in leg.detail and "caller's mission id" in leg.detail and not ad.posts
    appr.approve("approval-acc-0001", mission_id="mission-acc-1")
    leg, rep, ad = _acc(tmp_path / "b", inputs, approvals=appr)
    assert leg.status.value == "executed" and len(ad.refunds) == 1


def test_F6b_acceptance_reports_a_failing_financial_path_as_held_never_refused(tmp_path):
    from agentic_os.integrations.acceptance import run_acceptance

    def boom(adapter):
        raise sqlite3.OperationalError("database is locked")
    rep = run_acceptance(actions={"stripe": HardenedRefundDouble(), "slack": _Slack()}, approved=True, execute_writes=True, envelope=ENV,
                         requests={"billing.refund.execute": {"amount": 400, "currency": "usd", "charge": "ch_TEST123", "plan_digest": PLAN,
                                                              "approval_ref": "approval-x-0001"}}, mission_id="m-1", financial=boom)
    leg = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    assert leg.status.value == "held" and not rep.passed


def test_F6b_a_failing_financial_path_in_the_test_mission_is_unknown():
    from agentic_os.integrations.execution import _financial_step
    ms = type("MS", (), {"capability": "billing.refund.execute", "provider": "stripe"})()

    def boom(adapter):
        raise sqlite3.OperationalError("database is locked")
    step = _financial_step(ms, HardenedRefundDouble(), 4, {"charge": "ch_TEST123", "amount": 400, "currency": "usd", "approval_ref": "approval-0001"},
                           ENV, mission_id="m", action_id="a", plan_digest=PLAN, financial=boom)
    assert step.outcome == "unknown" and not step.ok and not step.terminal


def test_acceptance_refuses_a_polar_refund_leg_before_asking_anyone(tmp_path):
    from agentic_os.integrations.acceptance import LegStatus, run_acceptance
    polar = HardenedRefundDouble("polar")
    rep = run_acceptance(actions={"polar": polar}, approved=True, execute_writes=True, envelope=ENV, refund_provider="polar", mission_id="m-1")
    refund = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    assert refund.status is LegStatus.REFUSED and "provider_not_hardened" in refund.detail and not rep.passed
    assert not any(c[0] == "billing.refund.execute" for c in polar.calls)
