"""Durable duplicate prevention by business key (EA07, EA08, EA13): the same claim is submitted once, whichever agent, channel or mission
sends it, across restarts; only a tenant person or the workflow's decision seal ends it; partial overlap is the workflow's per-line ledger's.

Synthetic: fake principals and in-process capabilities on no network; customer, order and line ids are invented.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest

from agentic_os.agent_gateway import (
    AgentGateway, CapabilityKind, CapabilityManifest, GatewayPrincipal, GatewayRequest, GatewayStatus, HandlerResult, RiskTier)
from agentic_os.agent_gateway.agent_tokens import envelope_key, envelope_key_of
from agentic_os.agent_gateway.business_keys import (
    DUPLICATE, BusinessKeyError, BusinessKeys, business_digest, ledger_key)
from agentic_os.agent_gateway.delegation import DelegationService
from agentic_os.agent_gateway.registry import PUBLIC_ERROR_CODES, CapabilityRegistry
from agentic_os.mission.authority import (
    AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant, MemoryEnvelopeStore, MemoryLedger, SqliteEnvelopeStore, SqliteLedger)
from agentic_os.overlays import Principal
from tests._delegation_golden import ceiling as make_ceiling
from tests._delegation_golden import grant as make_grant

NOW = datetime(2026, 12, 12, tzinfo=timezone.utc).timestamp()
SUBMIT = "retail.claim.submit"
KEY = ("order_id", "claim_type", "line_ids")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["customer_ref", "order_id", "claim_type", "line_ids"],
          "properties": {"customer_ref": {"type": "string"}, "order_id": {"type": "string"}, "claim_type": {"type": "string"},
                         "line_ids": {"type": "array", "items": {"type": "string"}}, "narrative": {"type": "string"}}}
PEOPLE = {"person-ops-1"}
SEAL = "seal-ok"


def _seal(seal, tenant, capability, digest, outcome):
    return seal == SEAL and tenant == "shop-1"


def _person(pid, tenant):
    return pid in PEOPLE and tenant == "shop-1"


class Shop:
    """One tenant; a customer's agent (delegated), the retailer's own agent, and a second channel of the same customer; the claim
    capability declares its business key."""

    def __init__(self, tmp_path=None, *, durable=False, handler=None):
        if durable:
            self.envelopes = SqliteEnvelopeStore(str(tmp_path / "authority.db"))
            ledger, path = SqliteLedger(str(tmp_path / "authority.db.usage")), str(tmp_path / "delegations.db")
        else:
            self.envelopes, ledger, path = MemoryEnvelopeStore(), MemoryLedger(), ":memory:"
        self.guard = AuthorityGuard(self.envelopes, ledger, clock=lambda: NOW)
        self.service = DelegationService(path, self.envelopes, clock=lambda: NOW).install()
        self.keys = BusinessKeys(self.guard, seal_verifier=_seal, person_verifier=_person, clock=lambda: NOW)
        self.sent = []
        reg = CapabilityRegistry()
        reg.register(CapabilityManifest(SUBMIT, "submit a claim", CapabilityKind.DIRECT, permissions=(SUBMIT,), risk_tier=RiskTier.BOUNDED_WRITE,
                                        side_effecting=True, input_schema=SCHEMA, business_key=KEY), handler or self._submit)
        self.gateway = AgentGateway(registry=reg, authorize=self._authorize, authority=self.guard, authority_key=envelope_key_of,
                                    delegations=self.service, business_keys=self.keys)
        if self.envelopes.get(envelope_key("retailer-bot")) is None:
            self.envelopes.put(AuthorityEnvelope(tenant="shop-1", principal="person-ops-1", mission_id=envelope_key("retailer-bot"),
                                                 grants=(Grant(SUBMIT, max_tier=4),), budget=AutonomyBudget(max_actions=100),
                                                 issued_at=NOW, expires_at=NOW + 86400))
        self.ceiling = make_ceiling()
        self.token = ""
        if self.service.ceiling_state("shop-1", "ceil-1")[0] is None:
            self.service.set_ceiling(self.ceiling)
            self.token = self.service.mint(make_grant(self.ceiling), requested_by="cust-42")

    def _authorize(self, p, perm):
        if str(p.id).startswith("agent:dlg:"):
            return self.service.authorize(p, perm)
        return True

    def _submit(self, request, envelope):
        self.sent.append(dict(request.arguments))
        return HandlerResult(True, {"accepted": True})

    def customer_agent(self, token=None):
        return self.service.verify(token or self.token)

    @staticmethod
    def retailer_agent():
        return GatewayPrincipal(Principal("agent:retailer-bot", "service", (), "shop-1"), client_id="retailer-bot")

    def submit(self, gp, key, **args):
        body = {"customer_ref": "cust-42", "order_id": "ord-1001", "claim_type": "damaged", "line_ids": ["l1", "l2"], **args}
        return self.gateway.invoke(GatewayRequest(gp, SUBMIT, body, idempotency_key=key))


def _digest(**args):
    body = {"order_id": "ord-1001", "claim_type": "damaged", "line_ids": ["l1", "l2"], **args}
    return business_digest(SUBMIT, body, KEY)


# ── the business key itself ──────────────────────────────────────────────────────────────────────────────────
def test_the_business_digest_is_canonical():
    a = business_digest(SUBMIT, {"order_id": "o", "claim_type": "c", "line_ids": ["2", "1"]}, KEY)
    b = business_digest(SUBMIT, {"line_ids": ["1", "2"], "claim_type": "c", "order_id": "o", "narrative": "ignored"}, KEY)
    assert a == b and a.startswith("bk-")
    assert a != business_digest(SUBMIT, {"order_id": "o", "claim_type": "c", "line_ids": ["1"]}, KEY)
    for bad in ({"order_id": "o", "claim_type": "c"}, {"order_id": "o", "claim_type": "c", "line_ids": []},
                {"order_id": "o", "claim_type": "c", "line_ids": ["1", "1"]}, {"order_id": " o", "claim_type": "c", "line_ids": ["1"]},
                {"order_id": {"x": 1}, "claim_type": "c", "line_ids": ["1"]}):
        with pytest.raises(BusinessKeyError):
            business_digest(SUBMIT, bad, KEY)


def test_duplicate_action_is_a_public_code():
    assert DUPLICATE in PUBLIC_ERROR_CODES


def test_a_business_key_needs_a_side_effecting_direct_capability():
    with pytest.raises(ValueError):
        CapabilityManifest("x.read", "read", CapabilityKind.DIRECT, business_key=("order_id",))


# ── EA07: the same claim from another agent, channel or key is refused ─────────────────────────────────────────
def test_ea07_the_same_claim_is_sent_once_whoever_submits_it():
    s = Shop()
    first = s.submit(s.customer_agent(), "k-1")
    assert first.status is GatewayStatus.OK
    again_other_key = s.submit(s.customer_agent(), "k-2")                       # the same customer agent, a new key (another channel)
    by_retailer = s.submit(s.retailer_agent(), "r-1")                           # the retailer's agent, same claim
    reordered = s.submit(s.retailer_agent(), "r-2", line_ids=["l2", "l1"])      # the same set of lines in another order
    for res in (again_other_key, by_retailer, reordered):
        assert res.status is GatewayStatus.DENIED and res.decision.reason == f"authority:{DUPLICATE}"
        assert "ord-1001" not in repr(res.output) and res.error in ("", None)
    assert len(s.sent) == 1


def test_ea07_a_different_claim_on_the_same_order_is_not_the_kernels_to_refuse():
    """Partial overlap ({l1,l2} then {l2,l3}) is a different business key: the kernel lets it through; the workflow's per-line ledger
    decides (division of duties)."""
    s = Shop()
    assert s.submit(s.customer_agent(), "k-1").ok
    assert s.submit(s.customer_agent(), "k-2", line_ids=["l2", "l3"]).ok
    assert s.submit(s.customer_agent(), "k-3", claim_type="missing").ok
    assert len(s.sent) == 3


def test_ea07_a_handler_failure_after_send_keeps_it_unknown():
    def boom(request, envelope):
        raise TimeoutError("upstream timed out")
    s = Shop(handler=boom)
    assert s.submit(s.customer_agent(), "k-1").status is GatewayStatus.ERROR
    held = s.submit(s.retailer_agent(), "r-1")
    assert held.status is GatewayStatus.DENIED and held.decision.reason == f"authority:{DUPLICATE}"
    rows = s.guard.ledger.leases_matching(ledger_key("shop-1"), "unknown", kind="business")
    assert len(rows) == 1


def test_ea07_a_call_refused_before_send_returns_the_business_key():
    s = Shop()
    bad = s.submit(s.customer_agent(), "k-1", customer_ref="cust-99")          # outside the grant: refused before anything is sent
    assert bad.status is GatewayStatus.DENIED
    missing = s.gateway.invoke(GatewayRequest(s.customer_agent(), SUBMIT, {"customer_ref": "cust-42", "order_id": "ord-1001"},
                                              idempotency_key="k-0"))
    assert missing.status is not GatewayStatus.OK
    assert s.submit(s.customer_agent(), "k-2").ok and len(s.sent) == 1


# ── EA13: concurrent submissions of the same claim -> one ───────────────────────────────────────────────────────
def test_ea13_concurrent_submissions_send_one():
    s = Shop()
    gate = threading.Barrier(8)
    out = []

    def go(i):
        gate.wait()
        gp = s.customer_agent() if i % 2 else s.retailer_agent()
        out.append(s.submit(gp, f"k-{i}").status)
    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert out.count(GatewayStatus.OK) == 1 and len(s.sent) == 1


# ── resolution: only a person or a seal; terminal non-paid returns it, paid settles it ─────────────────────────────
def test_only_a_person_or_a_seal_resolves_it():
    s = Shop()
    assert s.submit(s.customer_agent(), "k-1").ok
    d = _digest()
    for who, seal in (("agent:dlg:g-1", ""), ("agent:retailer-bot", SEAL), ("cust-42", ""), ("person-unknown", ""), ("person-ops-1", "forged")):
        with pytest.raises(BusinessKeyError):
            s.keys.resolve(tenant="shop-1", capability=SUBMIT, digest=d, outcome="denied", decided_by=who, seal=seal)
    with pytest.raises(BusinessKeyError, match="outcome_not_terminal"):
        s.keys.resolve(tenant="shop-1", capability=SUBMIT, digest=d, outcome="approved", decided_by="person-ops-1")
    assert not s.submit(s.retailer_agent(), "r-1").ok                           # still open


@pytest.mark.parametrize("outcome", ["denied", "withdrawn", "needs_more_evidence"])
def test_a_terminal_non_paid_outcome_returns_it(outcome):
    s = Shop()
    assert s.submit(s.customer_agent(), "k-1").ok
    assert s.keys.resolve(tenant="shop-1", capability=SUBMIT, digest=_digest(), outcome=outcome, decided_by="person-ops-1") == "released"
    assert s.submit(s.customer_agent(), "k-2").ok and len(s.sent) == 2


def test_paid_settles_it_for_good():
    s = Shop()
    assert s.submit(s.customer_agent(), "k-1").ok
    assert s.keys.resolve(tenant="shop-1", capability=SUBMIT, digest=_digest(), outcome="paid", decided_by="workflow:claims",
                          seal=SEAL) == "settled"
    assert not s.submit(s.retailer_agent(), "r-1").ok
    with pytest.raises(BusinessKeyError, match="no_open_action"):
        s.keys.resolve(tenant="shop-1", capability=SUBMIT, digest=_digest(), outcome="denied", decided_by="person-ops-1")


def test_an_unknown_outcome_is_resolved_only_by_a_person_or_seal():
    def boom(request, envelope):
        raise ConnectionResetError("reset")
    s = Shop(handler=boom)
    s.submit(s.customer_agent(), "k-1")
    with pytest.raises(BusinessKeyError):
        s.keys.resolve(tenant="shop-1", capability=SUBMIT, digest=_digest(), outcome="withdrawn", decided_by="agent:dlg:g-1")
    assert s.keys.resolve(tenant="shop-1", capability=SUBMIT, digest=_digest(), outcome="withdrawn", decided_by="person-ops-1") == "released"


def test_without_business_keys_configured_a_keyed_capability_is_refused():
    s = Shop()
    gw = AgentGateway(registry=s.gateway.registry, authorize=s._authorize, authority=s.guard, authority_key=envelope_key_of,
                      delegations=s.service)
    res = gw.invoke(GatewayRequest(s.customer_agent(), SUBMIT, {"customer_ref": "cust-42", "order_id": "ord-1001", "claim_type": "damaged",
                                                                "line_ids": ["l1"]}, idempotency_key="k-1"))
    assert res.status is GatewayStatus.DENIED and res.decision.reason == "authority:business_key_unavailable" and s.sent == []


# ── EA08: restart ───────────────────────────────────────────────────────────────────────────────────────────────
def test_ea08_the_open_claim_survives_a_restart(tmp_path):
    s = Shop(tmp_path, durable=True)
    assert s.submit(s.customer_agent(), "k-1").ok
    token = s.token
    del s
    s2 = Shop(tmp_path, durable=True)
    res = s2.submit(s2.customer_agent(token), "k-2")
    assert res.status is GatewayStatus.DENIED and res.decision.reason == f"authority:{DUPLICATE}" and s2.sent == []
    assert s2.keys.resolve(tenant="shop-1", capability=SUBMIT, digest=_digest(), outcome="denied", decided_by="person-ops-1") == "released"
    assert s2.submit(s2.customer_agent(token), "k-3").ok
