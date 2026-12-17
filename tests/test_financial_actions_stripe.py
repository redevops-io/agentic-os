"""The kernel's financial path against the REAL hardened connectors ``StripeAdapter`` (redevops-connectors #32, merge 5d1a411), talking
through the REAL ``UrllibTransport`` to a fake Stripe served on loopback (tests/_loopback_stripe.py). No PaperAdapter, no real key, no
network beyond 127.0.0.1.

Skipped (loudly) when the installed redevops-connectors predates the hardened refund path: the kernel's pin is still v0.1.2 until the
release that contains #32 is tagged; these tests then run against that release.
"""
from __future__ import annotations

import os
import threading

import pytest

pytest.importorskip("redevops_connectors.providers.stripe_refund_pins",
                    reason="needs a redevops-connectors release containing the Stripe refund hardening (#32, 5d1a411)")

from redevops_connectors.providers import StripeAdapter  # noqa: E402
from redevops_connectors.providers.stripe_refund_pins import SqlitePinStore  # noqa: E402

from agentic_os.integrations.business.receipts import VerificationState  # noqa: E402
from agentic_os.integrations.execution import GovernedEnvelope  # noqa: E402
from agentic_os.integrations.financial import (  # noqa: E402
    FinancialActionLedger, FinancialActionRefused, FinancialActions, FinancialOutcome, FinancialReceipt, Trigger, build_refund_request,
    shared_action_ledger, shared_refund_pin_store)
from agentic_os.integrations.live import _stripe_builder  # noqa: E402

from tests._loopback_stripe import LoopbackStripe, LoopbackTransport, fake_resolver  # noqa: E402

ENV = GovernedEnvelope("sha256:" + "0" * 64, "billing.refund.execute", "stripe", 4)
PLAN = "sha256:" + "a" * 64
APPROVAL = "approval-0001"


@pytest.fixture()
def stripe():
    with LoopbackStripe() as s:
        yield s


@pytest.fixture()
def store_path(tmp_path):
    return str(tmp_path / "state" / "refund_pins.sqlite3")


def _adapter(stripe, store_path, *, timeout=5.0):
    return StripeAdapter(transport=LoopbackTransport(stripe.port, timeout=timeout), resolver=fake_resolver(), credential_ref="stripe:token",
                         pin_store=shared_refund_pin_store(path=store_path))


def _fa(stripe, store_path, events=None):
    ad = _adapter(stripe, store_path)
    return FinancialActions(ad, ledger=shared_action_ledger(path=store_path), on_event=(events.append if events is not None else None)), ad


def _req(action="refund-1", mission="mission-1", **kw):
    base = dict(mission_id=mission, action_id=action, currency="usd", plan_digest=PLAN, approval_ref=APPROVAL, amount=400,
                charge="ch_TEST123")
    base.update(kw)
    if "full_refund" in kw and kw["full_refund"]:
        base.pop("amount", None)
    return build_refund_request(**base)


def _refunds(stripe):
    return [r for r in stripe.state.refunds]


# ── refused before anything is sent ────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("bad, reason", [
    (dict(amount=None), "amount_required"),
    (dict(currency=""), "currency_required"),
    (dict(charge="", payment_intent=""), "target_required"),
    (dict(mission="", ), "mission_id_required"),
    (dict(plan_digest=""), "plan_digest_required"),
    (dict(approval_ref=""), "approval_ref_required"),
])
def test_missing_fields_are_refused_with_no_request_reaching_stripe(stripe, store_path, bad, reason):
    _fa(stripe, store_path)
    with pytest.raises(FinancialActionRefused) as e:
        _req(**bad)
    assert e.value.reason == reason
    assert stripe.state.requests == []


def test_the_old_kernel_request_shape_never_reaches_stripe_through_the_test_mission(stripe, store_path):
    from agentic_os.integrations.execution import _financial_step
    ms =type("MS", (), {"capability": "billing.refund.execute", "provider": "stripe"})()
    fa, ad = _fa(stripe, store_path)
    step = _financial_step(ms, ad, 4, {"charge": "ch_TEST123"}, ENV, mission_id="m", action_id="a", plan_digest=PLAN,
                           financial=lambda a: fa)
    assert step.outcome == "not_applied" and not step.ok and "amount_required" in step.error
    assert stripe.state.requests == []


# ── applied, verified ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_refund_is_applied_with_the_derived_key_and_verified_by_a_get(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    req = _req()
    rc = fa.execute(req, ENV)
    assert rc.outcome is FinancialOutcome.APPLIED and rc.terminal and not rc.retryable
    assert rc.verification is VerificationState.VERIFIED and rc.provider_object_id.startswith("re_")
    post = stripe.state.posts()
    assert len(post) == 1 and post[0]["headers"]["Idempotency-Key"] == req.idempotency_key
    assert post[0]["form"]["amount"] == "400" and post[0]["form"]["metadata[agentic_idempotency_key]"] == req.idempotency_key
    assert any(r["method"] == "GET" and r["path"] == f"/v1/refunds/{rc.provider_object_id}" for r in stripe.state.requests)
    ar = rc.to_action_receipt()
    assert ar.status == "SUCCEEDED" and ar.external_id == rc.provider_object_id and ar.outcome == "applied"


def test_a_full_refund_is_sent_as_an_explicit_amount(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    rc = fa.execute(_req(full_refund=True), ENV)
    assert rc.outcome is FinancialOutcome.APPLIED
    assert stripe.state.posts()[0]["form"]["amount"] == "1099"


def test_a_rerun_of_a_finished_action_returns_the_record_and_calls_nothing(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    first = fa.execute(_req(), ENV)
    n = len(stripe.state.requests)
    again = fa.execute(_req(), ENV)
    assert again.outcome is FinancialOutcome.APPLIED and again.resolved_by == "ledger"
    assert again.provider_object_id == first.provider_object_id and len(stripe.state.requests) == n


# ── UNKNOWN and PENDING: recorded non-terminal, never retried by a caller ──────────────────────────────────────────────────────────
def test_a_lost_answer_is_unknown_non_terminal_and_not_retryable(stripe, store_path):
    events = []
    fa, _ = _fa(stripe, store_path, events)
    stripe.state.script = ["drop_after"]
    rc = fa.execute(_req(), ENV)
    assert rc.outcome is FinancialOutcome.UNKNOWN and not rc.terminal and not rc.retryable and rc.needs == "reconcile"
    assert rc.verification is VerificationState.UNKNOWN
    ar = rc.to_action_receipt()
    assert ar.status == "HELD" and ar.outcome == "unknown"
    assert shared_action_ledger(path=store_path).get(rc.idempotency_key)["state"] == "unknown"
    assert any(e["type"] == "FinancialOutcomeUnresolved" for e in events)
    # a second execute of the same action is NOT sent: the ledger returns the unresolved receipt
    n = len(stripe.state.posts())
    again = fa.execute(_req(), ENV)
    assert again.outcome is FinancialOutcome.UNKNOWN and len(stripe.state.posts()) == n
    assert len(_refunds(stripe)) == 1


def test_a_pending_refund_is_held_with_its_id_observed_and_settles_without_a_second_post(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.default_refund_status = "pending"
    rc = fa.execute(_req(), ENV)
    assert rc.outcome is FinancialOutcome.PENDING and not rc.terminal and rc.needs == "observe"
    assert rc.verification is VerificationState.PENDING and rc.provider_object_id.startswith("re_")
    assert rc.to_action_receipt().status == "HELD" and rc.to_action_receipt().external_id == rc.provider_object_id
    still = fa.observe(rc)
    assert still.outcome is FinancialOutcome.PENDING
    stripe.state.settle("succeeded")
    done = fa.observe(still)
    assert done.outcome is FinancialOutcome.APPLIED and done.resolved_by == "probe" and done.verification is VerificationState.VERIFIED
    assert len(stripe.state.posts()) == 1 and len(_refunds(stripe)) == 1


def test_reconcile_never_resends_after_pending_even_when_the_list_lags(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.default_refund_status = "pending"
    rc = fa.execute(_req(), ENV)
    stripe.state.hidden = {r["id"] for r in stripe.state.refunds}
    out = fa.reconcile(rc, ENV)
    assert out.outcome is FinancialOutcome.PENDING and out.reason == "absent_after_pending"
    assert len(stripe.state.posts()) == 1


# ── probe-then-retry through the kernel ────────────────────────────────────────────────────────────────────────────────────────────
def test_probe_then_retry_after_a_send_that_never_arrived(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.script = ["drop_before"]
    rc = fa.execute(_req(), ENV)
    assert rc.outcome is FinancialOutcome.UNKNOWN and _refunds(stripe) == []
    out = fa.reconcile(rc, ENV)
    assert out.outcome is FinancialOutcome.APPLIED and out.resolved_by == "probe_retry" and out.verification is VerificationState.VERIFIED
    posts = stripe.state.posts()
    assert len(posts) == 2 and posts[0]["form"] == posts[1]["form"]
    assert posts[0]["headers"]["Idempotency-Key"] == posts[1]["headers"]["Idempotency-Key"]
    assert len(_refunds(stripe)) == 1
    assert shared_action_ledger(path=store_path).get(rc.idempotency_key)["state"] == "applied"


def test_probe_finds_an_applied_refund_whose_answer_was_lost(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.script = ["drop_after"]
    rc = fa.execute(_req(), ENV)
    out = fa.reconcile(rc, ENV)
    assert out.outcome is FinancialOutcome.APPLIED and out.resolved_by == "probe"
    assert len(stripe.state.posts()) == 1 and len(_refunds(stripe)) == 1


def test_lagging_list_after_an_applied_refund_the_retry_is_replayed_by_the_same_key(stripe, store_path):
    """The retry relies on Stripe's same-key replay (modelled here; NOT verified against Stripe: OPEN_MONEY_SAFETY_GATES)."""
    fa, _ = _fa(stripe, store_path)
    stripe.state.script = ["drop_after"]
    rc = fa.execute(_req(), ENV)
    stripe.state.hidden = {r["id"] for r in stripe.state.refunds}
    out = fa.reconcile(rc, ENV)
    assert out.outcome is FinancialOutcome.APPLIED and out.resolved_by == "probe_retry"
    assert len(stripe.state.posts()) == 2 and len(_refunds(stripe)) == 1


# ── restart between attempts, one durable store ────────────────────────────────────────────────────────────────────────────────────
def test_restart_between_attempts_the_durable_store_blocks_a_blind_resend_and_reconcile_completes(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.script = ["drop_before"]
    rc = fa.execute(_req(), ENV)
    assert rc.outcome is FinancialOutcome.UNKNOWN
    # "restart": new store objects of the exact registered class on the same file, a new ledger object, a new adapter
    pins2, ledger2 = SqlitePinStore(store_path), FinancialActionLedger(store_path)
    ad2 = StripeAdapter(transport=LoopbackTransport(stripe.port), resolver=fake_resolver(), credential_ref="stripe:token", pin_store=pins2)
    fa2 = FinancialActions(ad2, ledger=ledger2)
    n = len(stripe.state.posts())
    # the kernel will not send it again ...
    assert fa2.execute(_req(), ENV).outcome is FinancialOutcome.UNKNOWN and len(stripe.state.posts()) == n
    # ... and neither will the adapter if something bypasses the kernel: its pin survived the restart
    direct = ad2.execute("billing.refund.execute", _req().to_adapter_request(), ENV)
    assert direct.data["outcome"] == "unknown" and direct.data["reason"] == "probe_required" and len(stripe.state.posts()) == n
    # the receipt as the ledger holds it after the restart
    stored = FinancialReceipt.from_dict(__import__("json").loads(ledger2.get(rc.idempotency_key)["receipt"]))
    out = fa2.reconcile(stored, ENV)
    assert out.outcome is FinancialOutcome.APPLIED and len(_refunds(stripe)) == 1


def test_two_adapter_instances_and_live_builders_share_one_store(stripe, store_path):
    build = _stripe_builder(StripeAdapter, LoopbackTransport(stripe.port), fake_resolver(), lambda p: f"{p}:token",
                            env={"AGENTIC_OS_REFUND_PIN_STORE": store_path})
    a1, a2 = build(), build()
    assert a1 is not a2 and a1._pins is a2._pins and type(a1._pins) is SqlitePinStore
    assert a1._pins is shared_refund_pin_store(path=store_path)
    fa1 = FinancialActions(a1, ledger=shared_action_ledger(path=store_path))
    stripe.state.script = ["drop_before"]
    rc = fa1.execute(_req(), ENV)
    assert rc.outcome is FinancialOutcome.UNKNOWN
    direct = a2.execute("billing.refund.execute", _req().to_adapter_request(), ENV)
    assert direct.data["outcome"] == "unknown" and len(stripe.state.posts()) == 1
    # a probe on instance 2 does not clear a retry on instance 1 (the token is per instance): instance 1 must probe itself
    tok = a2.execute("billing.refund.probe", _req().to_adapter_request(), None).data.get("probe_token")
    assert tok
    stolen = a1.execute("billing.refund.execute", {**_req().to_adapter_request(), "probe_token": tok}, ENV)
    assert stolen.data["outcome"] == "unknown" and len(stripe.state.posts()) == 1
    assert fa1.reconcile(rc, ENV).outcome is FinancialOutcome.APPLIED and len(_refunds(stripe)) == 1


def test_live_builder_without_a_location_builds_an_adapter_that_refuses_refunds(stripe, monkeypatch):
    build = _stripe_builder(StripeAdapter, LoopbackTransport(stripe.port), fake_resolver(), lambda p: f"{p}:token", env={})
    ad = build()
    res = ad.execute("billing.refund.execute", _req().to_adapter_request(), ENV)
    assert res.data["outcome"] == "not_applied" and res.data["reason"] == "pin_store_required"
    assert stripe.state.posts() == []


# ── a different request for the same action after UNKNOWN ──────────────────────────────────────────────────────────────────────────
def test_a_different_charge_after_unknown_is_refused_by_the_kernel_and_by_the_adapter(stripe, store_path):
    fa, ad = _fa(stripe, store_path)
    stripe.state.script = ["drop_before"]
    rc = fa.execute(_req(), ENV)
    other = _req(charge="ch_OTHER456")
    n = len(stripe.state.requests)
    with pytest.raises(FinancialActionRefused) as e:
        fa.reconcile(rc, ENV, request=other)
    assert e.value.reason == "request_changed" and len(stripe.state.requests) == n
    again = fa.execute(other, ENV)
    assert again.outcome is FinancialOutcome.NOT_APPLIED and again.reason == "request_changed" and len(stripe.state.requests) == n
    # defence in depth at the real adapter: an absent probe on the other charge, then a send there with its token
    tok = ad.execute("billing.refund.probe", other.to_adapter_request(), None).data["probe_token"]
    res = ad.execute("billing.refund.execute", {**other.to_adapter_request(), "probe_token": tok}, ENV)
    assert res.data["outcome"] == "unknown" and res.data["reason"] == "request_changed"
    assert stripe.state.posts().__len__() == 1 and _refunds(stripe) == []


# ── the action ledger: one action per payment at a time, supersedes chain ──────────────────────────────────────────────────────────
def test_two_action_ids_can_never_be_in_flight_for_one_payment(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.script = ["drop_before"]
    first = fa.execute(_req("refund-1"), ENV)
    assert first.outcome is FinancialOutcome.UNKNOWN
    second = fa.execute(_req("refund-2", amount=300), ENV)
    assert second.outcome is FinancialOutcome.NOT_APPLIED and second.reason == "target_has_unresolved_action"
    assert len(stripe.state.posts()) == 1
    # another payment is not blocked
    assert fa.execute(_req("refund-3", charge="ch_OTHER456"), ENV).outcome is FinancialOutcome.APPLIED


def test_concurrent_claims_on_one_payment_admit_exactly_one_action(store_path):
    for round_ in range(10):
        path = store_path + f".{round_}"
        ledgers = [FinancialActionLedger(_touch(path)) for _ in range(8)]
        won, barrier = [], threading.Barrier(8)

        def go(i):
            barrier.wait()
            try:
                state, _ = ledgers[i].claim(_req(f"refund-{i}"))
                won.append(state)
            except FinancialActionRefused:
                pass
        ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert won == ["claimed"], won


def _touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "a").close()
    return path


def test_a_new_action_after_a_failed_one_must_supersede_it_once(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.charges["ch_TEST123"]["disputed"] = True                # the adapter refuses: NOT_APPLIED after the claim
    first = fa.execute(_req("refund-1"), ENV)
    assert first.outcome is FinancialOutcome.NOT_APPLIED and first.resolved_by == "provider"
    assert shared_action_ledger(path=store_path).reserved_on_target("stripe:charge:ch_TEST123")["actions"] == []
    stripe.state.charges["ch_TEST123"]["disputed"] = False
    plain = fa.execute(_req("refund-2"), ENV)
    assert plain.outcome is FinancialOutcome.NOT_APPLIED and plain.reason == "supersedes_required"
    wrong_gen = fa.execute(_req("refund-2", generation=3, supersedes=first.idempotency_key), ENV)
    assert wrong_gen.reason == "supersedes_invalid"
    ok = fa.execute(_req("refund-2", generation=2, supersedes=first.idempotency_key, approval_ref="approval-0002"), ENV)
    assert ok.outcome is FinancialOutcome.APPLIED
    twice = fa.execute(_req("refund-3", generation=2, supersedes=first.idempotency_key), ENV)
    assert twice.reason == "supersedes_invalid"
    # the first action stays closed: re-running it calls nothing
    n = len(stripe.state.requests)
    assert fa.execute(_req("refund-1"), ENV).outcome is FinancialOutcome.NOT_APPLIED and len(stripe.state.requests) == n
    assert len(_refunds(stripe)) == 1


# ── who may reconcile; the ask; operator resolution ────────────────────────────────────────────────────────────────────────────────
def test_only_the_supervisor_or_a_named_operator_may_reconcile_and_anyone_may_ask(stripe, store_path):
    events = []
    fa, _ = _fa(stripe, store_path, events)
    stripe.state.script = ["drop_before"]
    rc = fa.execute(_req(), ENV)
    n = len(stripe.state.requests)
    for t in (Trigger("agent", "customer-agent"), Trigger("operator", ""), Trigger("workflow", "retail")):
        with pytest.raises(FinancialActionRefused) as e:
            fa.reconcile(rc, ENV, trigger=t)
        assert e.value.reason == "trigger_not_permitted"
        with pytest.raises(FinancialActionRefused):
            fa.observe(rc, trigger=t)
    ask = fa.request_reconciliation(rc, requested_by="retail-workflow")
    assert ask is not None and ask.type == "FinancialReconciliationRequested" and ask.idempotency_key == rc.idempotency_key
    assert any(e["type"] == "FinancialReconciliationRequested" for e in events)
    assert len(stripe.state.requests) == n
    row = shared_action_ledger(path=store_path).awaiting_reconciliation()[0]
    assert row["reconcile_requested_by"] == "retail-workflow"
    assert fa.reconcile(rc, ENV, trigger=Trigger("operator", "ops-alex")).outcome is FinancialOutcome.APPLIED


def test_operator_not_applied_needs_an_absent_probe_and_evidence_and_closes_the_action(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.script = ["drop_before"]
    rc = fa.execute(_req(), ENV)
    with pytest.raises(FinancialActionRefused):
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, actor="ops-alex", evidence={"kind": "screenshot", "reference": "img-1234"})
    done = fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, actor="ops-alex",
                                  evidence={"kind": "provider_record", "reference": "dashboard refunds list for ch_TEST123, none"})
    assert done.outcome is FinancialOutcome.NOT_APPLIED and done.resolved_by == "operator" and done.resolution["actor"] == "ops-alex"
    n = len(stripe.state.requests)
    assert fa.execute(_req(), ENV).outcome is FinancialOutcome.NOT_APPLIED and len(stripe.state.requests) == n
    assert fa.reconcile(done, ENV).outcome is FinancialOutcome.NOT_APPLIED and len(stripe.state.requests) == n
    # the adapter's pin stays: even a direct call cannot send this key without a probe
    pin = shared_refund_pin_store(path=store_path).get(rc.idempotency_key)
    assert pin is not None and pin.get("sig_hash")


def test_operator_not_applied_is_refused_when_the_refund_exists(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.script = ["drop_after"]
    rc = fa.execute(_req(), ENV)
    with pytest.raises(FinancialActionRefused) as e:
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, actor="ops-alex",
                               evidence={"kind": "provider_record", "reference": "dashboard refunds list"})
    assert e.value.reason == "probe_not_absent"


def test_operator_applied_needs_a_get_verified_refund_of_this_action(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.script = ["drop_after"]
    rc = fa.execute(_req(), ENV)
    rid = stripe.state.refunds[0]["id"]
    with pytest.raises(FinancialActionRefused):
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.APPLIED, actor="ops-alex", provider_object_id="re_NOPE0001",
                               evidence={"kind": "provider_record", "reference": "dashboard refund page"})
    done = fa.resolve_by_operator(rc, outcome=FinancialOutcome.APPLIED, actor="ops-alex", provider_object_id=rid,
                                  evidence={"kind": "provider_record", "reference": f"dashboard refund {rid}"})
    assert done.outcome is FinancialOutcome.APPLIED and done.verification is VerificationState.VERIFIED and done.resolved_by == "operator"
    assert len(stripe.state.posts()) == 1


# ── the shared pin-record layout (contract v2, section 4b) ─────────────────────────────────────────────────────────────────────────
PIN_FIELDS = {"sent_at", "sig_hash", "charge_id", "reason", "attempt", "target_kind", "target_id", "amount"}
COMPLETED_FIELDS = {"state", "sig_hash", "charge_id", "refund_id", "refund_status", "sent_at", "reason", "fields"}


def test_the_connectors_adapter_writes_the_layout_the_contract_fixes(stripe, store_path):
    fa, _ = _fa(stripe, store_path)
    stripe.state.script = ["drop_before"]
    rc = fa.execute(_req(), ENV)
    pins = shared_refund_pin_store(path=store_path)
    pin = pins.get(rc.idempotency_key)
    assert set(pin) == PIN_FIELDS
    assert pin["sig_hash"] == "77ac21cf48989813005de2951ab147d9" and pin["charge_id"] == "ch_TEST123" and pin["amount"] == 400
    assert pin["attempt"] == 1 and pin["target_kind"] == "charge" and pin["reason"] == ""
    fa.reconcile(rc, ENV)
    done = pins.get(rc.idempotency_key)
    assert set(done) == COMPLETED_FIELDS and done["state"] == "completed" and done["refund_status"] == "succeeded"
    assert done["sig_hash"] == "77ac21cf48989813005de2951ab147d9" and set(done["fields"]) == {"amount", "currency", "charge", "action_id"}
    assert done["fields"] == {"amount": 400, "currency": "usd", "charge": "ch_TEST123", "action_id": "refund-1"}


def test_a_record_in_another_layout_is_never_a_clean_answer(stripe, store_path):
    """A completed record without the layout's fields (for example an older or foreign implementation's) is UNKNOWN and nothing is sent."""
    fa, _ = _fa(stripe, store_path)
    req = _req()
    shared_refund_pin_store(path=store_path).put(req.idempotency_key, {
        "state": "completed", "sig_hash": "77ac21cf48989813005de2951ab147d9", "charge_id": "ch_TEST123", "refund_id": "re_X0001",
        "refund_status": "succeeded", "sent_at": 1.0})
    rc = fa.execute(req, ENV)
    assert rc.outcome is FinancialOutcome.UNKNOWN and rc.reason == "completed_record_corrupt"
    assert stripe.state.posts() == []
