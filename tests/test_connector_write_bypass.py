"""The connector-write bypasses, driven only through entry points that existed before the write door (so this file runs, and fails, on
the base): each generic path that holds a live adapter sent a refund under a ``GovernedEnvelope`` it built itself, and the generic HTTP
provider spliced any object type into the request path. After the door: refused, nothing sent, the refusal reported.

Fake adapters and transports only; no network.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from agentic_os.integrations import (
    AdapterRegistry, CapabilityDimension, IntegrationManifest, KeywordReader, Support, plan_from_request, run_test_mission,
)
from agentic_os.integrations.acceptance import LegStatus, run_acceptance
from agentic_os.integrations.execution import GovernedEnvelope

REFUND = "billing.refund.execute"
REQ = {"charge": "ch_test1", "amount": 1299, "currency": "usd"}


@dataclass(frozen=True)
class _Cap:
    name: str
    tier: int
    write: bool


@dataclass
class _Result:
    ok: bool = True
    provider_object_id: str = "re_test1"
    error: str = ""
    data: Mapping[str, Any] = field(default_factory=lambda: {"outcome": "applied"})


@dataclass
class FakeMoney:
    provider: str = "stripe"
    sent: list = field(default_factory=list)

    def capabilities(self):
        return (_Cap(REFUND, 4, True),)

    def connect(self, config, ref):
        return None

    def execute(self, capability: str, request: Mapping[str, Any], envelope: Optional[object]):
        self.sent.append((capability, dict(request)))
        return _Result()

    def observe(self, ref):
        return None


def test_ea05_a_registered_adapter_does_not_send_a_refund_under_a_self_made_envelope():
    fake = FakeMoney()
    res = AdapterRegistry().register(fake).get("stripe").execute(REFUND, REQ, GovernedEnvelope("h", REFUND, "stripe", 4))
    assert res.ok is False and "write_not_authorized" in res.error
    assert fake.sent == []


def test_ea05_the_test_mission_does_not_move_money():
    manifest = IntegrationManifest(dimensions=(CapabilityDimension(REFUND, "stripe", Support.EXECUTED, tier=4),))
    plan = plan_from_request("refund via stripe", reader=KeywordReader.default(), manifest=manifest, confirmed_by="a",
                             confirmed_at="2026-12-17T00:00:00Z", answers={"Who is allowed to approve refunds?": "Finance team"})
    fake = FakeMoney()
    run = run_test_mission(plan, AdapterRegistry().register(fake), requests={REFUND: REQ})
    assert not next(s for s in run.steps if s.capability == REFUND).ok
    assert fake.sent == []


def test_ea05_the_acceptance_refund_leg_needs_more_than_a_caller_envelope():
    fake = FakeMoney(provider="polar")
    rep = run_acceptance(actions={"polar": fake}, approved=True, envelope=object(), execute_writes=True)
    refund = next(l for l in rep.legs if l.capability == REFUND)
    assert refund.status is not LegStatus.EXECUTED
    assert [c for c in fake.sent if c[0] == REFUND] == []


def test_ea11_the_http_provider_never_splices_an_undeclared_object_type_into_the_path():
    from agentic_os.integration.providers import ErpnextIntegrationProvider
    urls = []

    def transport(method, url, headers, body):
        urls.append((method, url))
        return 200, {"data": {"name": "x"}}
    p = ErpnextIntegrationProvider("https://erp.example.invalid", token="k:s", transport=transport)
    assert p.create_object("Journal Entry", {"amount": 1}).ok is False
    assert p.update_object("invoice", "../User/Administrator", {"x": 1}).ok is False
    assert p.execute_action("object.create", {"object_type": "Payment Request", "fields": {}}).ok is False
    assert urls == []
