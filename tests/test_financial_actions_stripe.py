"""The kernel's financial path against the REAL hardened connectors ``StripeAdapter`` (redevops-connectors #32, merge 5d1a411), talking
through the REAL ``UrllibTransport`` to a fake Stripe served on loopback (tests/_loopback_stripe.py). No PaperAdapter, no real key, no
network beyond 127.0.0.1.

Skipped (loudly) when the installed redevops-connectors predates the hardened refund path. The kernel's pin is still v0.1.2 until the
release that contains #32 is tagged, so CI runs this file in its own job against the pinned connectors commit
(.github/workflows/financial-actions-real-adapter.yml); the kernel's guards also run connector-free in tests/test_financial_actions.py.
A prefix such as ``F1`` / ``M46`` in a test name is a stable label for the failure that test pins against the real adapter.
"""
from __future__ import annotations

import json
import threading

import pytest

pytest.importorskip("redevops_connectors.providers.stripe_refund_pins",
                    reason="needs a redevops-connectors release containing the Stripe refund hardening (#32, 5d1a411)")

from redevops_connectors.providers import StripeAdapter  # noqa: E402
from redevops_connectors.providers.stripe_refund_pins import SqlitePinStore  # noqa: E402

from agentic_os.integrations import financial as F  # noqa: E402
from agentic_os.integrations.business.receipts import VerificationState  # noqa: E402
from agentic_os.integrations.financial import (  # noqa: E402
    FinancialActionLedger, FinancialActionRefused, FinancialActions, FinancialOutcome, FinancialReceipt, build_refund_request,
    financial_actions_for, initialise_refund_state, shared_action_ledger, shared_refund_pin_store)
from agentic_os.integrations.live import _stripe_builder  # noqa: E402

from tests._fake_hardened_refund import ENV, PLAN, SUPERVISOR, Approvals, authority, operator  # noqa: E402
from tests._loopback_stripe import LoopbackStripe, LoopbackTransport, fake_resolver  # noqa: E402

OPS = operator("ops-operator")
PLAN_C, PLAN_E = "sha256:" + "c" * 64, "sha256:" + "e" * 64        # superseding plans (new digests)
EVID = {"kind": "provider_record", "reference": "dashboard refunds list for ch_TEST123, none"}


@pytest.fixture()
def stripe():
    with LoopbackStripe() as s:
        yield s


@pytest.fixture()
def store_path(tmp_path):
    return initialise_refund_state(path=str(tmp_path / "state" / "refund_pins.sqlite3"))


@pytest.fixture()
def appr():
    return Approvals()


def _adapter(stripe, store_path, *, timeout=5.0, pins=None):
    return StripeAdapter(transport=LoopbackTransport(stripe.port, timeout=timeout), resolver=fake_resolver(), credential_ref="stripe:token",
                         pin_store=pins if pins is not None else shared_refund_pin_store(path=store_path))


def _fa(stripe, store_path, appr, events=None, adapter=None, **kw):
    ad = adapter or _adapter(stripe, store_path)
    kw.setdefault("retry_min_age_s", 0.0)
    kw.setdefault("operator_min_age_s", 0.0)
    return FinancialActions(ad, ledger=shared_action_ledger(path=store_path), approvals=appr.verifier(), authority=authority(),
                            on_event=(events.append if events is not None else None), **kw), ad


def _req(action="refund-1", mission="mission-1", **kw):
    base = dict(mission_id=mission, action_id=action, currency="usd", plan_digest=PLAN, approval_ref=f"approval-{mission}-{action}",
                amount=400, charge="ch_TEST123")
    base.update(kw)
    if kw.get("full_refund"):
        base.pop("amount", None)
    return build_refund_request(**base)


def run(fa, appr, r):
    appr.for_request(r)
    return fa.execute(r, ENV)


def _refunds(stripe):
    return list(stripe.state.refunds)


# ── refused before anything is sent ────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("bad, reason", [
    (dict(amount=None), "amount_required"),
    (dict(currency=""), "currency_required"),
    (dict(charge="", payment_intent=""), "target_required"),
    (dict(mission=""), "mission_id_required"),
    (dict(plan_digest=""), "plan_digest_required"),
    (dict(approval_ref=""), "approval_ref_required"),
])
def test_missing_fields_are_refused_with_no_request_reaching_stripe(stripe, store_path, appr, bad, reason):
    _fa(stripe, store_path, appr)
    with pytest.raises(FinancialActionRefused) as e:
        _req(**bad)
    assert e.value.reason == reason
    assert stripe.state.requests == []


def test_the_old_kernel_request_shape_never_reaches_stripe_through_the_test_mission(stripe, store_path, appr):
    from agentic_os.integrations.execution import _financial_step
    ms = type("MS", (), {"capability": "billing.refund.execute", "provider": "stripe"})()
    fa, ad = _fa(stripe, store_path, appr)
    step = _financial_step(ms, ad, 4, {"charge": "ch_TEST123"}, ENV, mission_id="m", action_id="a", plan_digest=PLAN, financial=lambda a: fa)
    assert step.outcome == "not_applied" and not step.ok and "amount_required" in step.error
    assert stripe.state.requests == []


def test_an_unapproved_refund_never_reaches_stripe(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    assert fa.execute(_req(), ENV).reason == "approval_not_found"
    assert stripe.state.requests == []


def test_an_expired_approval_never_reaches_stripe_and_a_retry_is_not_re_issued(stripe, store_path, appr):
    import time as _time
    fa, _ = _fa(stripe, store_path, appr)
    r = _req()
    appr.for_request(r)
    now = _time.time()
    appr.records[r.approval_ref].update(issued_at=now - 31 * 86400, expires_at=now - 86400)
    assert fa.execute(r, ENV).reason == "approval_expired" and stripe.state.requests == []
    r2 = _req("refund-2", charge="ch_OTHER456")
    appr.for_request(r2)
    stripe.state.script = ["drop_before"]
    rc = fa.execute(r2, ENV)
    assert rc.outcome is FinancialOutcome.UNKNOWN
    appr.records[r2.approval_ref]["expires_at"] = _time.time() - 1                 # the decision lapses before the reconcile
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.UNKNOWN and out.reason == "approval_expired" and len(stripe.state.posts()) == 1


# ── applied, verified ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_refund_is_applied_with_the_derived_key_and_verified_by_a_get(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    req = _req()
    rc = run(fa, appr, req)
    assert rc.outcome is FinancialOutcome.APPLIED and rc.terminal and not rc.retryable
    assert rc.verification is VerificationState.VERIFIED and rc.provider_object_id.startswith("re_")
    post = stripe.state.posts()
    assert len(post) == 1 and post[0]["headers"]["Idempotency-Key"] == req.idempotency_key
    assert post[0]["form"]["amount"] == "400" and post[0]["form"]["metadata[agentic_idempotency_key]"] == req.idempotency_key
    assert any(r["method"] == "GET" and r["path"] == f"/v1/refunds/{rc.provider_object_id}" for r in stripe.state.requests)
    ar = rc.to_action_receipt()
    assert ar.status == "SUCCEEDED" and ar.external_id == rc.provider_object_id and ar.outcome == "applied"


def test_a_full_refund_is_sent_as_an_explicit_amount(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    rc = run(fa, appr, _req(full_refund=True))
    assert rc.outcome is FinancialOutcome.APPLIED
    assert stripe.state.posts()[0]["form"]["amount"] == "1099"


def test_a_rerun_of_a_finished_action_returns_the_record_and_calls_nothing(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    first = run(fa, appr, _req())
    n = len(stripe.state.requests)
    again = fa.execute(_req(), ENV)
    assert again.outcome is FinancialOutcome.APPLIED and again.resolved_by == "ledger"
    assert again.provider_object_id == first.provider_object_id and len(stripe.state.requests) == n


# ── UNKNOWN and PENDING: recorded non-terminal, never retried by a caller ──────────────────────────────────────────────────────────
def test_a_lost_answer_is_unknown_non_terminal_and_not_retryable(stripe, store_path, appr):
    events = []
    fa, _ = _fa(stripe, store_path, appr, events)
    stripe.state.script = ["drop_after"]
    rc = run(fa, appr, _req())
    assert rc.outcome is FinancialOutcome.UNKNOWN and not rc.terminal and not rc.retryable and rc.needs == "reconcile"
    assert rc.to_action_receipt().status == "HELD" and rc.to_action_receipt().outcome == "unknown"
    assert shared_action_ledger(path=store_path).get(rc.idempotency_key)["state"] == "unknown"
    assert any(e["type"] == "FinancialOutcomeUnresolved" for e in events)
    n = len(stripe.state.posts())
    again = fa.execute(_req(), ENV)
    assert again.outcome is FinancialOutcome.UNKNOWN and len(stripe.state.posts()) == n
    assert len(_refunds(stripe)) == 1


def test_a_pending_refund_is_held_with_its_id_observed_and_settles_without_a_second_post(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.default_refund_status = "pending"
    rc = run(fa, appr, _req())
    assert rc.outcome is FinancialOutcome.PENDING and not rc.terminal and rc.needs == "observe"
    assert rc.verification is VerificationState.PENDING and rc.provider_object_id.startswith("re_")
    assert fa.observe(rc, trigger=SUPERVISOR).outcome is FinancialOutcome.PENDING
    stripe.state.settle("succeeded")
    done = fa.observe(rc, trigger=SUPERVISOR)
    assert done.outcome is FinancialOutcome.APPLIED and done.resolved_by == "probe" and done.verification is VerificationState.VERIFIED
    assert len(stripe.state.posts()) == 1 and len(_refunds(stripe)) == 1


def test_M46_reconcile_never_resends_after_pending_even_when_the_list_lags(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.default_refund_status = "pending"
    rc = run(fa, appr, _req())
    stripe.state.hidden = {r["id"] for r in stripe.state.refunds}
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.PENDING and out.reason == "absent_after_pending"
    assert len(stripe.state.posts()) == 1


# ── probe-then-retry through the kernel ────────────────────────────────────────────────────────────────────────────────────────────
def test_probe_then_retry_after_a_send_that_never_arrived(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_before"]
    rc = run(fa, appr, _req())
    assert rc.outcome is FinancialOutcome.UNKNOWN and _refunds(stripe) == []
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.APPLIED and out.resolved_by == "probe_retry" and out.verification is VerificationState.VERIFIED
    posts = stripe.state.posts()
    assert len(posts) == 2 and posts[0]["form"] == posts[1]["form"]
    assert posts[0]["headers"]["Idempotency-Key"] == posts[1]["headers"]["Idempotency-Key"]
    assert len(_refunds(stripe)) == 1
    assert shared_action_ledger(path=store_path).get(rc.idempotency_key)["state"] == "applied"


def test_probe_finds_an_applied_refund_whose_answer_was_lost(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_after"]
    rc = run(fa, appr, _req())
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.APPLIED and out.resolved_by == "probe"
    assert len(stripe.state.posts()) == 1 and len(_refunds(stripe)) == 1


def test_lagging_list_after_an_applied_refund_the_retry_is_replayed_by_the_same_key(stripe, store_path, appr):
    """The retry relies on Stripe's same-key replay (modelled here; NOT verified against Stripe: OPEN_MONEY_SAFETY_GATES)."""
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_after"]
    rc = run(fa, appr, _req())
    stripe.state.hidden = {r["id"] for r in stripe.state.refunds}
    out = fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.APPLIED and out.resolved_by == "probe_retry"
    assert len(stripe.state.posts()) == 2 and len(_refunds(stripe)) == 1


# ── F1: the ledger row decides, against the real adapter ───────────────────────────────────────────────────────────────────────────
def test_F1a_a_forged_receipt_for_an_action_never_claimed_sends_nothing(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    forged = FinancialReceipt(request=_req("never"), outcome=FinancialOutcome.UNKNOWN, reason="made_up", provider="stripe")
    for call in (lambda: fa.reconcile(forged, ENV, trigger=SUPERVISOR), lambda: fa.observe(forged, trigger=SUPERVISOR)):
        with pytest.raises(FinancialActionRefused) as e:
            call()
        assert e.value.reason == "action_not_on_record"
    assert stripe.state.requests == []


def test_F1b_an_operator_closed_generation_is_never_resent_and_its_pin_is_retired(stripe, store_path, appr):
    fa, ad = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_before"]
    g1 = _req("refund-1")
    rc1 = run(fa, appr, g1)
    closed = fa.resolve_by_operator(rc1, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert closed.outcome is FinancialOutcome.NOT_APPLIED and closed.resolution["pin_retired"] is True
    assert shared_refund_pin_store(path=store_path).get(g1.idempotency_key)["state"] == "retired"
    g2 = run(fa, appr, _req("refund-2", generation=2, supersedes=g1.idempotency_key, plan_digest=PLAN_C))
    assert g2.outcome is FinancialOutcome.APPLIED
    n = len(stripe.state.posts())
    again = fa.reconcile(rc1, ENV, trigger=SUPERVISOR)                       # the OLD receipt, worked from the queue later
    assert again.outcome is FinancialOutcome.NOT_APPLIED and again.resolved_by == "ledger" and len(stripe.state.posts()) == n
    tok = ad.execute("billing.refund.probe", g1.to_adapter_request(), None).data.get("probe_token")
    direct = ad.execute("billing.refund.execute", {**g1.to_adapter_request(), "probe_token": tok}, ENV)
    assert direct.data["outcome"] == "unknown" and len(stripe.state.posts()) == n                   # the tombstone holds at the adapter
    assert len(_refunds(stripe)) == 1


# ── F2: an operator closing an action while a retry is on the wire ─────────────────────────────────────────────────────────────────
def test_F2b_operator_not_applied_is_refused_during_a_slow_retry(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_before"]
    g1 = _req()
    rc = run(fa, appr, g1)
    started, release, seen = threading.Event(), threading.Event(), {}
    real = stripe.state.on_post

    def slow(*a, **k):
        started.set()
        release.wait(5)
    stripe.state.on_post = slow
    t = threading.Thread(target=lambda: seen.__setitem__("retry", fa.reconcile(rc, ENV, trigger=SUPERVISOR)))
    t.start()
    assert started.wait(5)
    op, _ = _fa(stripe, store_path, appr)
    with pytest.raises(FinancialActionRefused) as e:
        op.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert e.value.reason == "action_busy"
    release.set()
    t.join(10)
    stripe.state.on_post = real
    assert seen["retry"].outcome is FinancialOutcome.APPLIED and len(_refunds(stripe)) == 1
    assert shared_action_ledger(path=store_path).get(g1.idempotency_key)["state"] == "applied"


# ── restart, state loss, one durable store ─────────────────────────────────────────────────────────────────────────────────────────
def test_restart_between_attempts_the_durable_store_blocks_a_blind_resend_and_reconcile_completes(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_before"]
    rc = run(fa, appr, _req())
    assert rc.outcome is FinancialOutcome.UNKNOWN
    # "restart": new store objects of the exact registered class on the same file, a new ledger object, a new adapter
    pins2, ledger2 = SqlitePinStore(store_path), FinancialActionLedger(store_path)
    ad2 = StripeAdapter(transport=LoopbackTransport(stripe.port), resolver=fake_resolver(), credential_ref="stripe:token", pin_store=pins2)
    fa2 = FinancialActions(ad2, ledger=ledger2, approvals=appr.verifier(), authority=authority(), retry_min_age_s=0.0)
    n = len(stripe.state.posts())
    assert fa2.execute(_req(), ENV).outcome is FinancialOutcome.UNKNOWN and len(stripe.state.posts()) == n
    direct = ad2.execute("billing.refund.execute", _req().to_adapter_request(), ENV)
    assert direct.data["outcome"] == "unknown" and direct.data["reason"] == "probe_required" and len(stripe.state.posts()) == n
    out = fa2.reconcile(rc.idempotency_key, ENV, trigger=SUPERVISOR)
    assert out.outcome is FinancialOutcome.APPLIED and len(_refunds(stripe)) == 1


def test_F5b_lost_state_is_refused_never_re_created_and_the_action_stays_unresolved(stripe, store_path, appr, tmp_path):
    import os
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_after"]
    rc = run(fa, appr, _req())
    assert rc.outcome is FinancialOutcome.UNKNOWN and len(_refunds(stripe)) == 1
    os.remove(store_path)                                                    # the state volume is lost
    F._STORES.clear(), F._LEDGERS.clear()
    ad = _stripe_builder(StripeAdapter, LoopbackTransport(stripe.port), fake_resolver(), lambda p: f"{p}:token",
                         env={"AGENTIC_OS_REFUND_PIN_STORE": store_path})()
    fresh = financial_actions_for(ad, env={"AGENTIC_OS_REFUND_PIN_STORE": store_path}, approvals=appr.verifier(), authority=authority())
    again = fresh.execute(_req(), ENV)
    assert again.outcome is FinancialOutcome.NOT_APPLIED and again.reason == "refund_pin_store_unconfigured"
    assert not os.path.exists(store_path) and len(stripe.state.posts()) == 1 and len(_refunds(stripe)) == 1


def test_F7_an_adapter_with_its_own_store_is_refused(stripe, store_path, appr, tmp_path):
    own = SqlitePinStore(str(tmp_path / "elsewhere.sqlite3"))
    fa, _ = _fa(stripe, store_path, appr, adapter=_adapter(stripe, store_path, pins=own))
    assert run(fa, appr, _req()).reason == "refund_pin_store_mismatch" and stripe.state.requests == []
    same_file = SqlitePinStore(store_path)                                      # another object of the exact class on the same file is fine
    fa2, _ = _fa(stripe, store_path, appr, adapter=_adapter(stripe, store_path, pins=same_file))
    assert fa2.execute(_req(), ENV).outcome is FinancialOutcome.APPLIED


def test_M1_the_registry_adapter_cannot_refund_and_the_kernel_uses_the_armed_twin(stripe, store_path, appr):
    env = {"AGENTIC_OS_REFUND_PIN_STORE": store_path}
    build = _stripe_builder(StripeAdapter, LoopbackTransport(stripe.port), fake_resolver(), lambda p: f"{p}:token", env=env)
    raw = build()
    assert getattr(raw, "_pins", None) is None
    res = raw.execute("billing.refund.execute", _req().to_adapter_request(), ENV)            # W1/W2: a raw refund through the registry
    assert res.data["outcome"] == "not_applied" and res.data["reason"] == "pin_store_required" and stripe.state.posts() == []
    res = raw.execute("billing.refund.execute", _req().to_adapter_request(), object())       # an object() envelope changes nothing
    assert res.data["reason"] == "pin_store_required" and stripe.state.posts() == []
    fa = financial_actions_for(raw, env=env, approvals=appr.verifier(), authority=authority())
    assert fa._adapter is not raw and fa._adapter._pins is shared_refund_pin_store(path=store_path)
    assert run(fa, appr, _req()).outcome is FinancialOutcome.APPLIED and len(_refunds(stripe)) == 1


def test_two_armed_twins_share_one_store_and_tokens_stay_per_instance(stripe, store_path, appr):
    env = {"AGENTIC_OS_REFUND_PIN_STORE": store_path}
    build = _stripe_builder(StripeAdapter, LoopbackTransport(stripe.port), fake_resolver(), lambda p: f"{p}:token", env=env)
    f1 = FinancialActions(build(), ledger=shared_action_ledger(path=store_path), approvals=appr.verifier(), authority=authority(),
                          retry_min_age_s=0.0)
    a2 = financial_actions_for(build(), env=env)._adapter
    a1 = f1._adapter
    assert a1 is not a2 and a1._pins is a2._pins and type(a1._pins) is SqlitePinStore
    stripe.state.script = ["drop_before"]
    rc = run(f1, appr, _req())
    assert rc.outcome is FinancialOutcome.UNKNOWN
    assert a2.execute("billing.refund.execute", _req().to_adapter_request(), ENV).data["outcome"] == "unknown"
    tok = a2.execute("billing.refund.probe", _req().to_adapter_request(), None).data.get("probe_token")
    stolen = a1.execute("billing.refund.execute", {**_req().to_adapter_request(), "probe_token": tok}, ENV)
    assert stolen.data["outcome"] == "unknown" and len(stripe.state.posts()) == 1
    assert f1.reconcile(rc, ENV, trigger=SUPERVISOR).outcome is FinancialOutcome.APPLIED and len(_refunds(stripe)) == 1


def test_an_armed_adapter_in_the_registry_is_wrapped_and_the_kernel_still_refunds_through_it(stripe, store_path, appr):
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter
    got = AdapterRegistry().register(_adapter(stripe, store_path)).get("stripe")       # exact class, armed with the shared store
    assert isinstance(got, RefundRefusingAdapter)
    res = got.execute("billing.refund.execute", _req().to_adapter_request(), ENV)       # a raw refund: no ledger, approval or plan
    assert res.ok is False and res.data["reason"] == "provider_not_hardened"
    assert stripe.state.posts() == [] and stripe.state.requests == []
    fa, _ = _fa(stripe, store_path, appr, adapter=got)                                # the kernel uses the armed adapter inside
    assert run(fa, appr, _req()).outcome is FinancialOutcome.APPLIED
    assert len(stripe.state.posts()) == 1 and len(_refunds(stripe)) == 1


def test_an_adapter_on_a_subclass_of_the_durable_store_is_wrapped_and_refused_by_the_kernel(stripe, store_path, appr):
    from agentic_os.integrations.execution import AdapterRegistry, RefundRefusingAdapter

    class Lookalike(SqlitePinStore):                                   # same file, same behaviour, not the registered class
        pass
    ad = _adapter(stripe, store_path, pins=Lookalike(store_path))
    got = AdapterRegistry().register(ad).get("stripe")
    assert isinstance(got, RefundRefusingAdapter)
    assert got.execute("billing.refund.execute", _req().to_adapter_request(), ENV).data["reason"] == "provider_not_hardened"
    fa, _ = _fa(stripe, store_path, appr, adapter=ad)
    assert run(fa, appr, _req()).reason == "refund_pin_store_mismatch" and stripe.state.requests == []


def test_live_builder_without_a_location_builds_an_adapter_that_refuses_refunds(stripe, appr):
    ad = _stripe_builder(StripeAdapter, LoopbackTransport(stripe.port), fake_resolver(), lambda p: f"{p}:token", env={})()
    res = ad.execute("billing.refund.execute", _req().to_adapter_request(), ENV)
    assert res.data["outcome"] == "not_applied" and res.data["reason"] == "pin_store_required"
    assert financial_actions_for(ad, env={}, approvals=appr.verifier()).execute(_req(), ENV).reason == "refund_pin_store_unconfigured"
    assert stripe.state.posts() == []


# ── a different request for the same action after UNKNOWN ──────────────────────────────────────────────────────────────────────────
def test_a_different_charge_after_unknown_is_refused_by_the_kernel_and_by_the_adapter(stripe, store_path, appr):
    fa, ad = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_before"]
    rc = run(fa, appr, _req())
    other = _req(charge="ch_OTHER456")
    n = len(stripe.state.requests)
    forged = FinancialReceipt(request=other, outcome=FinancialOutcome.UNKNOWN, reason="x", provider="stripe")
    with pytest.raises(FinancialActionRefused) as e:
        fa.reconcile(forged, ENV, trigger=SUPERVISOR)
    assert e.value.reason == "request_changed" and len(stripe.state.requests) == n
    again = fa.execute(other, ENV)
    assert again.outcome is FinancialOutcome.NOT_APPLIED and again.reason == "request_changed" and len(stripe.state.requests) == n
    tok = ad.execute("billing.refund.probe", other.to_adapter_request(), None).data["probe_token"]
    res = ad.execute("billing.refund.execute", {**other.to_adapter_request(), "probe_token": tok}, ENV)
    assert res.data["outcome"] == "unknown" and res.data["reason"] == "request_changed"
    assert len(stripe.state.posts()) == 1 and _refunds(stripe) == []
    assert rc.outcome is FinancialOutcome.UNKNOWN


# ── the action ledger: one action per payment at a time, supersedes chain ──────────────────────────────────────────────────────────
def test_two_action_ids_can_never_be_in_flight_for_one_payment(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_before"]
    assert run(fa, appr, _req("refund-1")).outcome is FinancialOutcome.UNKNOWN
    second = run(fa, appr, _req("refund-2", amount=300))
    assert second.outcome is FinancialOutcome.NOT_APPLIED and second.reason == "target_has_unresolved_action"
    assert len(stripe.state.posts()) == 1
    assert run(fa, appr, _req("refund-3", charge="ch_OTHER456")).outcome is FinancialOutcome.APPLIED


def test_F4_a_payment_intent_target_is_refused_before_anything_is_sent(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_after"]
    assert run(fa, appr, _req("A")).outcome is FinancialOutcome.UNKNOWN
    n = len(stripe.state.requests)
    b = run(fa, appr, _req("B", charge="", payment_intent="pi_TEST789"))
    assert b.reason == "payment_intent_target_unsupported" and len(stripe.state.requests) == n and len(_refunds(stripe)) == 1


def test_F3_a_new_action_after_a_failed_one_must_supersede_it_once_with_a_new_plan(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.charges["ch_TEST123"]["disputed"] = True                # the adapter refuses: NOT_APPLIED after the claim
    first = run(fa, appr, _req("refund-1"))
    assert first.outcome is FinancialOutcome.NOT_APPLIED and first.resolved_by == "provider"
    assert shared_action_ledger(path=store_path).reserved_on_target("stripe:charge:ch_TEST123")["actions"] == []
    stripe.state.charges["ch_TEST123"]["disputed"] = False
    new_plan = "sha256:" + "c" * 64
    assert run(fa, appr, _req("refund-2")).reason == "supersedes_required"
    assert run(fa, appr, _req("refund-2", generation=3, supersedes=first.idempotency_key, plan_digest=new_plan)).reason == "supersedes_invalid"
    assert run(fa, appr, _req("refund-2", generation=2, supersedes=first.idempotency_key)).reason == "supersedes_needs_new_plan"
    ok = run(fa, appr, _req("refund-2", generation=2, supersedes=first.idempotency_key, plan_digest=new_plan))
    assert ok.outcome is FinancialOutcome.APPLIED
    assert run(fa, appr, _req("refund-3", generation=2, supersedes=first.idempotency_key,
                              plan_digest="sha256:" + "d" * 64)).reason == "supersedes_invalid"
    n = len(stripe.state.requests)
    assert fa.execute(_req("refund-1"), ENV).outcome is FinancialOutcome.NOT_APPLIED and len(stripe.state.requests) == n
    assert len(_refunds(stripe)) == 1


# ── who may reconcile; the ask; operator resolution ────────────────────────────────────────────────────────────────────────────────
def test_F3_only_the_supervisor_capability_or_a_verified_operator_may_reconcile_and_anyone_may_ask(stripe, store_path, appr):
    events = []
    fa, _ = _fa(stripe, store_path, appr, events)
    stripe.state.script = ["drop_before"]
    rc = run(fa, appr, _req())
    n = len(stripe.state.requests)
    for t in ("supervisor", F.Trigger("operator", "ops-operator"), F.SupervisorCapability(), operator("ops-operator", roles=())):
        with pytest.raises(FinancialActionRefused) as e:
            fa.reconcile(rc, ENV, trigger=t)
        assert e.value.reason == "trigger_not_permitted"
    ask = fa.request_reconciliation(rc, requested_by="retail-workflow")
    assert ask is not None and ask.type == "FinancialReconciliationRequested"
    assert any(e["type"] == "FinancialReconciliationRequested" for e in events)
    assert len(stripe.state.requests) == n
    assert shared_action_ledger(path=store_path).awaiting_reconciliation()[0]["reconcile_requested_by"] == "retail-workflow"
    assert fa.reconcile(rc, ENV, trigger=OPS).outcome is FinancialOutcome.APPLIED


def test_operator_not_applied_needs_an_absent_probe_and_evidence_and_closes_the_action(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_before"]
    rc = run(fa, appr, _req())
    with pytest.raises(FinancialActionRefused):
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence={"kind": "screenshot", "reference": "img-1234"})
    done = fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert done.outcome is FinancialOutcome.NOT_APPLIED and done.resolved_by == "operator" and done.resolution["actor"] == "ops-operator"
    n = len(stripe.state.requests)
    assert fa.execute(_req(), ENV).outcome is FinancialOutcome.NOT_APPLIED and len(stripe.state.requests) == n
    assert fa.reconcile(done, ENV, trigger=SUPERVISOR).outcome is FinancialOutcome.NOT_APPLIED and len(stripe.state.requests) == n
    assert shared_refund_pin_store(path=store_path).get(rc.idempotency_key)["state"] == "retired"


def test_operator_not_applied_is_refused_when_the_refund_exists(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_after"]
    rc = run(fa, appr, _req())
    with pytest.raises(FinancialActionRefused) as e:
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.NOT_APPLIED, trigger=OPS, evidence=EVID)
    assert e.value.reason == "probe_not_absent"


def test_M48_operator_applied_needs_a_get_verified_refund_of_this_action(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_after"]
    rc = run(fa, appr, _req())
    rid = stripe.state.refunds[0]["id"]
    with pytest.raises(FinancialActionRefused):
        fa.resolve_by_operator(rc, outcome=FinancialOutcome.APPLIED, trigger=OPS, provider_object_id="re_NOPE0001",
                               evidence={"kind": "provider_record", "reference": "dashboard refund page"})
    done = fa.resolve_by_operator(rc, outcome=FinancialOutcome.APPLIED, trigger=OPS, provider_object_id=rid,
                                  evidence={"kind": "provider_record", "reference": f"dashboard refund {rid}"})
    assert done.outcome is FinancialOutcome.APPLIED and done.verification is VerificationState.VERIFIED and done.resolved_by == "operator"
    assert len(stripe.state.posts()) == 1


# ── the shared pin-record layout ─────────────────────────────────────────────────────────────────────────
PIN_FIELDS = {"sent_at", "sig_hash", "charge_id", "reason", "attempt", "target_kind", "target_id", "amount"}
COMPLETED_FIELDS = {"state", "sig_hash", "charge_id", "refund_id", "refund_status", "sent_at", "reason", "fields"}


def test_the_connectors_adapter_writes_the_layout_the_contract_fixes(stripe, store_path, appr):
    fa, _ = _fa(stripe, store_path, appr)
    stripe.state.script = ["drop_before"]
    rc = run(fa, appr, _req())
    pins = shared_refund_pin_store(path=store_path)
    pin = pins.get(rc.idempotency_key)
    assert set(pin) == PIN_FIELDS
    assert pin["sig_hash"] == "77ac21cf48989813005de2951ab147d9" and pin["charge_id"] == "ch_TEST123" and pin["amount"] == 400
    assert pin["attempt"] == 1 and pin["target_kind"] == "charge" and pin["reason"] == ""
    fa.reconcile(rc, ENV, trigger=SUPERVISOR)
    done = pins.get(rc.idempotency_key)
    assert set(done) == COMPLETED_FIELDS and done["state"] == "completed" and done["refund_status"] == "succeeded"
    assert done["sig_hash"] == "77ac21cf48989813005de2951ab147d9" and set(done["fields"]) == {"amount", "currency", "charge", "action_id"}
    assert done["fields"] == {"amount": 400, "currency": "usd", "charge": "ch_TEST123", "action_id": "refund-1"}


def test_the_retired_tombstone_blocks_the_real_adapter(stripe, store_path, appr):
    fa, ad = _fa(stripe, store_path, appr)
    req = _req()
    shared_refund_pin_store(path=store_path).put(req.idempotency_key, {"state": "retired", "reason": "operator_not_applied", "at": 1.0})
    res = ad.execute("billing.refund.execute", req.to_adapter_request(), ENV)
    assert res.data["outcome"] == "unknown" and stripe.state.posts() == []


def test_a_record_in_another_layout_is_never_a_clean_answer(stripe, store_path, appr):
    """A completed record without the layout's fields (for example an older or foreign implementation's) is UNKNOWN and nothing is sent."""
    fa, _ = _fa(stripe, store_path, appr)
    req = _req()
    shared_refund_pin_store(path=store_path).put(req.idempotency_key, {
        "state": "completed", "sig_hash": "77ac21cf48989813005de2951ab147d9", "charge_id": "ch_TEST123", "refund_id": "re_X0001",
        "refund_status": "succeeded", "sent_at": 1.0})
    rc = run(fa, appr, req)
    assert rc.outcome is FinancialOutcome.UNKNOWN and rc.reason == "completed_record_corrupt"
    assert stripe.state.posts() == []
    assert json.loads(shared_action_ledger(path=store_path).get(req.idempotency_key)["receipt"])["outcome"] == "unknown"
