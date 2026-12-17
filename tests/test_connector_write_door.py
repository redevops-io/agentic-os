"""The connector write door: a money-moving connector write is sent only under an authority reservation, once.

Every bypass the review found used the same move: a generic path held a live adapter and sent a refund under a ``GovernedEnvelope`` it
built itself (the adapters only check that one is present). These tests drive each such path with a fake adapter on no network and
prove it is refused with nothing sent; then the door itself: reserve -> execute -> settle, a definite provider refusal, an unknown
outcome kept until reconciled, never sent twice (also across a restart with the durable ledger), a lapsed authority, and unsupported
operations refused and reported.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Tuple

import pytest

from agentic_os.integrations.execution import AdapterRegistry, GovernedEnvelope
from agentic_os.integrations.write_door import (
    REFUSED, UNSUPPORTED, ConnectorWriteDoor, DoorEnvelope, GuardedAdapter, action_key, classify, guard_adapter,
)
from agentic_os.mission.authority import (
    AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant, MemoryEnvelopeStore, MemoryLedger, SqliteEnvelopeStore,
    SqliteLedger,
)

NOW = 1_800_000_000.0
REFUND = "billing.refund.execute"
REQ = {"charge": "ch_test1", "amount": 1299, "currency": "usd"}


@dataclass(frozen=True)
class _Cap:
    name: str
    tier: int
    write: bool


@dataclass
class _Result:
    ok: bool
    provider_object_id: str = ""
    error: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class FakeStripe:
    """A connector double on no network: records every send; answers as told."""
    provider: str = "stripe"
    answer: Any = None
    sent: list = field(default_factory=list)
    caps: Tuple[_Cap, ...] = (_Cap(REFUND, 4, True), _Cap("billing.charge.read", 1, False), _Cap("crm.note.create", 2, True))

    def capabilities(self):
        return self.caps

    def execute(self, capability: str, request: Mapping[str, Any], envelope: Optional[object]):
        self.sent.append((capability, dict(request), envelope))
        if callable(self.answer):
            return self.answer()
        return self.answer or _Result(ok=True, provider_object_id="re_test1", data={"outcome": "applied"})

    def observe(self, ref):
        return None


def _guard(store=None, ledger=None, *, max_tier=4, max_calls=5, clock=lambda: NOW):
    store = store if store is not None else MemoryEnvelopeStore()
    if store.get("m-refunds") is None:
        store.put(AuthorityEnvelope(tenant="t1", principal="owner", mission_id="m-refunds",
                                    grants=(Grant(REFUND, max_tier=max_tier, max_calls=max_calls),),
                                    budget=AutonomyBudget(max_actions=20), issued_at=NOW, expires_at=NOW + 3600))
    return AuthorityGuard(store, ledger if ledger is not None else MemoryLedger(), clock=clock)


def _reserve(door, request=REQ, action_id="act-1", approved=False):
    return door.reserve(authority_key="m-refunds", tenant="t1", provider="stripe", capability=REFUND, request=request,
                        mission_id="mission-1", action_id=action_id, approved=approved)


# ── the bypass paths: a self-made envelope is refused, nothing sent ────────────────────────────────────────
def test_registry_adapter_refuses_a_refund_under_a_self_made_envelope():
    fake = FakeStripe()
    reg = AdapterRegistry().register(fake)
    res = reg.get("stripe").execute(REFUND, REQ, GovernedEnvelope("h", REFUND, "stripe", 4))
    assert res.ok is False and res.error.startswith(REFUSED) and res.retryable is False
    assert res.data["outcome"] == "not_applied" and fake.sent == []


def test_a_forged_door_envelope_is_refused():
    fake = FakeStripe()
    adapter = guard_adapter(fake)
    forged = DoorEnvelope(intent_hash="x", capability=REFUND, provider="stripe", tier=4, door_token="0" * 32, lease_id="l")
    assert adapter.execute(REFUND, REQ, forged).error.startswith(REFUSED)

    class Sub(DoorEnvelope):        # a subclass is not the door's envelope either
        pass
    sub = Sub(intent_hash="x", capability=REFUND, provider="stripe", tier=4, door_token="0" * 32)
    assert adapter.execute(REFUND, REQ, sub).error.startswith(REFUSED)
    assert fake.sent == []


def test_run_test_mission_cannot_move_money():
    from agentic_os.integrations import (
        CapabilityDimension, IntegrationManifest, KeywordReader, Support, plan_from_request, run_test_mission,
    )
    manifest = IntegrationManifest(dimensions=(CapabilityDimension(REFUND, "stripe", Support.EXECUTED, tier=4),))
    plan = plan_from_request("refund via stripe", reader=KeywordReader.default(), manifest=manifest, confirmed_by="a",
                             confirmed_at="2026-12-17T00:00:00Z", answers={"Who is allowed to approve refunds?": "Finance team"})
    fake = FakeStripe()
    run = run_test_mission(plan, AdapterRegistry().register(fake), requests={REFUND: REQ})
    step = next(s for s in run.steps if s.capability == REFUND)
    assert step.write and not step.ok and step.error.startswith(REFUSED) and fake.sent == []


def test_live_builders_are_guarded(monkeypatch):
    import sys
    import types
    from agentic_os.integrations import live
    if "redevops_connectors" not in sys.modules:          # the connectors extra is optional: a stand-in for the import only
        stub = types.ModuleType("redevops_connectors")
        stub.UrllibTransport = object
        monkeypatch.setitem(sys.modules, "redevops_connectors", stub)
        providers = types.ModuleType("redevops_connectors.providers")
        for name in ("AyrshareAdapter", "BlotatoAdapter", "GmailAdapter", "GoogleCalendarAdapter", "HubSpotAdapter", "KlaviyoAdapter",
                     "PostizAdapter", "SlackAdapter", "StripeAdapter", "WhatsAppAdapter"):
            setattr(providers, name, object)
        monkeypatch.setitem(sys.modules, "redevops_connectors.providers", providers)
    fake = FakeStripe()
    monkeypatch.setattr(live, "_core_builders", lambda tp, resolver, ref: {"stripe": lambda: fake})
    monkeypatch.setattr(live, "_quickbooks_builder", lambda *a, **k: None)
    monkeypatch.setattr(live, "_shopify_builder", lambda *a, **k: None)
    builders = live.default_adapter_factory(object(), transport=object())
    adapter = builders["stripe"]()
    assert isinstance(adapter, GuardedAdapter)
    assert adapter.execute(REFUND, REQ, GovernedEnvelope("h", REFUND, "stripe", 4)).error.startswith(REFUSED)
    assert fake.sent == []


def test_reads_and_ordinary_writes_pass_through():
    fake = FakeStripe(answer=lambda: _Result(ok=True, provider_object_id="x"))
    adapter = guard_adapter(fake)
    assert classify(fake, "billing.charge.read") == "read"
    assert adapter.execute("billing.charge.read", {}, None).ok
    crm = FakeStripe(provider="hubspot", caps=(_Cap("crm.contact.upsert", 2, True),),
                     answer=lambda: _Result(ok=True, provider_object_id="c1"))
    assert classify(crm, "crm.contact.upsert") == "write"            # a tier-2 write the table knows: unchanged in this version
    assert guard_adapter(crm).execute("crm.contact.upsert", {"email": "a@example.invalid"},
                                      GovernedEnvelope("h", "crm.contact.upsert", "hubspot", 2)).ok
    assert len(fake.sent) == 1 and len(crm.sent) == 1


def test_an_unsupported_operation_is_refused_and_reported(caplog):
    fake = FakeStripe()
    adapter = guard_adapter(fake)
    with caplog.at_level("WARNING", logger="agentic_os.integrations.write_door"):
        res = adapter.execute("payments.wire.send", {"to": "x"}, GovernedEnvelope("h", "payments.wire.send", "stripe", 4))
    assert res.ok is False and res.error.startswith(UNSUPPORTED) and fake.sent == []
    assert any("code=unsupported_operation" in r.getMessage() for r in caplog.records)


def test_a_write_the_table_does_not_know_is_money():
    fake = FakeStripe(caps=(_Cap("ledger.adjust.post", 2, True),))
    assert classify(fake, "ledger.adjust.post") == "money"
    assert guard_adapter(fake).execute("ledger.adjust.post", {}, GovernedEnvelope("h", "x", "stripe", 2)).error.startswith(REFUSED)


def test_money_names_are_money_whatever_the_adapter_says():
    fake = FakeStripe(caps=(_Cap("billing.payout.create", 1, True),))
    assert classify(fake, "billing.payout.create") == "money"


# ── the durable action identity is the financial-action contract's ─────────────────────────────────────────
def test_action_key_matches_the_contract_vector():
    assert action_key("m", "a") == "refund-5db0040dce527dd27c5198c163b43b2f79b2aac0"
    with pytest.raises(ValueError, match="mission_id_required"):
        action_key("", "a")
    with pytest.raises(ValueError, match="action_id_required"):
        action_key("m", "a/b")


# ── the door ─────────────────────────────────────────────────────────────────────────────────────────────
def test_reserve_execute_settle():
    guard, fake = _guard(), FakeStripe()
    door = ConnectorWriteDoor(guard)
    dec = _reserve(door)
    assert dec.allowed and dec.lease_id
    out = door.execute(fake, REFUND, REQ, lease_id=dec.lease_id)
    assert out.state == "executed" and out.provider_object_id == "re_test1"
    assert len(fake.sent) == 1 and type(fake.sent[0][2]) is DoorEnvelope
    assert guard.lease(dec.lease_id)["state"] == "settled"
    assert guard.lease(dec.lease_id)["meta"]["idempotency_key"] == action_key("mission-1", "act-1")


def test_the_same_action_is_never_sent_twice():
    guard, fake = _guard(), FakeStripe()
    door = ConnectorWriteDoor(guard)
    first = _reserve(door)
    door.execute(fake, REFUND, REQ, lease_id=first.lease_id)
    again = _reserve(door)
    assert not again.allowed and again.rule == "already_executed"
    changed = _reserve(door, request={**REQ, "amount": 1300})
    assert not changed.allowed and changed.rule == "idempotency_conflict"
    assert door.execute(fake, REFUND, REQ, lease_id=first.lease_id).state == "refused"   # a used reservation
    assert len(fake.sent) == 1


def test_a_reservation_is_bound_to_its_exact_request():
    guard, fake = _guard(), FakeStripe()
    door = ConnectorWriteDoor(guard)
    dec = _reserve(door)
    out = door.execute(fake, REFUND, {**REQ, "amount": 99999}, lease_id=dec.lease_id)
    assert out.state == "refused" and fake.sent == []
    other = FakeStripe(provider="polar")
    assert door.execute(other, REFUND, REQ, lease_id=dec.lease_id).state == "refused" and other.sent == []


def test_an_exception_after_send_is_unknown_and_blocks_a_resend():
    def boom():
        raise TimeoutError("read timed out")
    guard, fake = _guard(), FakeStripe(answer=boom)
    door = ConnectorWriteDoor(guard)
    dec = _reserve(door)
    out = door.execute(fake, REFUND, REQ, lease_id=dec.lease_id)
    assert out.state == "unknown" and guard.lease(dec.lease_id)["state"] == "unknown"
    again = _reserve(door)
    assert not again.allowed and again.rule == "outcome_unknown"
    assert len(fake.sent) == 1


@pytest.mark.parametrize("answer", [
    _Result(ok=True, provider_object_id="re_1"),                                   # ok without an outcome
    _Result(ok=True, provider_object_id="re_1", data={"outcome": "pending"}),
    _Result(ok=False, error="timeout"),                                            # a failure that does not say not_applied
    _Result(ok=True, data={"outcome": "not_applied"}),                             # ok disagreeing with the outcome
])
def test_anything_but_applied_or_not_applied_is_unknown(answer):
    guard, fake = _guard(), FakeStripe(answer=answer)
    door = ConnectorWriteDoor(guard)
    dec = _reserve(door)
    assert door.execute(fake, REFUND, REQ, lease_id=dec.lease_id).state == "unknown"
    assert guard.lease(dec.lease_id)["state"] == "unknown"


def test_a_definite_provider_refusal_returns_the_reservation():
    guard = _guard()
    fake = FakeStripe(answer=_Result(ok=False, error="card_declined", data={"outcome": "not_applied"}))
    door = ConnectorWriteDoor(guard)
    dec = _reserve(door)
    out = door.execute(fake, REFUND, REQ, lease_id=dec.lease_id)
    assert out.state == "not_executed" and guard.lease(dec.lease_id)["state"] == "released"
    assert _reserve(door).allowed                 # the same approved action may be tried again under a new reservation


def test_a_revoked_authority_is_refused_before_send():
    store = MemoryEnvelopeStore()
    guard, fake = _guard(store), FakeStripe()
    door = ConnectorWriteDoor(guard)
    dec = _reserve(door)
    store.revoke("m-refunds")
    out = door.execute(fake, REFUND, REQ, lease_id=dec.lease_id)
    assert out.state == "refused" and out.reason.startswith("authority:") and fake.sent == []
    assert guard.lease(dec.lease_id)["state"] == "released"


def test_over_tier_needs_a_persons_approval():
    guard, fake = _guard(max_tier=3), FakeStripe()
    door = ConnectorWriteDoor(guard)
    refused = _reserve(door)
    assert not refused.allowed and refused.rule == "tier_over_grant"
    dec = _reserve(door, approved=True)
    assert dec.allowed and door.execute(fake, REFUND, REQ, lease_id=dec.lease_id).state == "executed"


def test_no_door_without_an_authority_guard():
    with pytest.raises(ValueError):
        ConnectorWriteDoor(None)


def test_restart_keeps_the_action_identity(tmp_path):
    """EA08-style: the outcome of a sent refund survives a restart; the rebuilt door refuses to send it again."""
    def boom():
        raise ConnectionResetError("reset")
    db = tmp_path / "authority.sqlite3"
    store = SqliteEnvelopeStore(str(db))
    fake = FakeStripe(answer=boom)
    door = ConnectorWriteDoor(_guard(store, SqliteLedger(str(tmp_path / "ledger.sqlite3"))))
    dec = _reserve(door)
    assert door.execute(fake, REFUND, REQ, lease_id=dec.lease_id).state == "unknown"
    del door
    store2 = SqliteEnvelopeStore(str(db))
    door2 = ConnectorWriteDoor(_guard(store2, SqliteLedger(str(tmp_path / "ledger.sqlite3"))))
    again = _reserve(door2)
    assert not again.allowed and again.rule == "outcome_unknown" and len(fake.sent) == 1


def test_no_secret_or_request_body_in_the_refusal_log(caplog):
    canary = "sk_test_CANARY_9f3a"
    fake = FakeStripe()
    with caplog.at_level("DEBUG"):
        res = guard_adapter(fake).execute(REFUND, {**REQ, "api_key": canary}, GovernedEnvelope("h", REFUND, "stripe", 4))
    assert canary not in res.error and canary not in str(res.data)
    assert all(canary not in r.getMessage() for r in caplog.records)
