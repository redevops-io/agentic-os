"""Durable duplicate prevention by business key (EA07, EA08, EA13): the same claim is submitted once, whichever agent, channel or mission
sends it, across restarts; only a tenant person or the workflow's decision seal ends an open one; only a tenant person with evidence moves
an UNKNOWN one on; partial overlap is the workflow's per-line ledger's.

Synthetic: fake principals and in-process capabilities on no network; customer, order and line ids are invented.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

import pytest

from agentic_os.agent_gateway import (
    AgentGateway, CapabilityKind, CapabilityManifest, GatewayPrincipal, GatewayRequest, GatewayStatus, HandlerResult, RiskTier)
from agentic_os.agent_gateway import delegation_extensions as ext
from agentic_os.agent_gateway.agent_tokens import envelope_key, envelope_key_of
from agentic_os.agent_gateway.business_keys import (
    DUPLICATE, BusinessKeyError, BusinessKeys, business_digest, ledger_key, person_verifier_from_roles)
from agentic_os.agent_gateway.delegation import DelegationService
from agentic_os.agent_gateway.delegation_ports import PersonRolePort
from agentic_os.agent_gateway.registry import PUBLIC_ERROR_CODES, CapabilityRegistry
from agentic_os.mission.authority import (
    AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant, MemoryEnvelopeStore, MemoryLedger, SqliteEnvelopeStore, SqliteLedger)
from agentic_os.overlays import Principal
from tests._delegation_golden import ceiling as make_ceiling
from tests._delegation_golden import grant as make_grant

NOW = datetime(2026, 12, 12, tzinfo=timezone.utc).timestamp()
SUBMIT = "retail.claim.submit"
KEY = ("order_id", "claim_type", "line_ids")
SCHEMA = {"type": "object", "additionalProperties": False,
          "required": ["customer_ref", "order_id", "claim_type", "line_ids", "amount_minor"],
          "properties": {"customer_ref": {"type": "string"}, "order_id": {"type": "string"}, "claim_type": {"type": "string"},
                         "line_ids": {"type": "array", "items": {"type": "string"}}, "narrative": {"type": "string"},
                         "amount_minor": {"type": "integer"}}}
ROLES = {("person-ops-1", "shop-1"): "merchant_admin"}


def roles(pid, tenant):
    return ROLES.get((pid, tenant), "")


def seal_for(lease_id, outcome):
    """The fake workflow's decision seal: over the lease id and the outcome (a low-entropy test value, not a secret)."""
    return f"seal|{lease_id}|{outcome}"


def _seal(seal, tenant, capability, digest, lease_id, outcome):
    return tenant == "shop-1" and capability == SUBMIT and seal == seal_for(lease_id, outcome)


#: the fake evidence store: evidence ref -> what a read-back of the provider shows
EVIDENCE = {"prov-ref-applied": "applied", "prov-ref-absent": "not_applied", "prov-ref-unclear": "maybe"}


def _evidence(evidence_ref, tenant, capability, digest, lease_id):
    return EVIDENCE.get(evidence_ref, "")


@pytest.fixture(autouse=True)
def _isolation():
    ext._reset_for_tests()
    yield
    ext._reset_for_tests()


class Shop:
    """One tenant; a customer's agent (delegated), the retailer's own agent, and a second channel of the same customer; the claim
    capability declares its business key."""

    def __init__(self, tmp_path=None, *, durable=False, handler=None, evidence=_evidence, seal=_seal):
        if durable:
            self.envelopes = SqliteEnvelopeStore(str(tmp_path / "authority.db"))
            ledger, path = SqliteLedger(str(tmp_path / "authority.db.usage")), str(tmp_path / "delegations.db")
        else:
            self.envelopes, ledger, path = MemoryEnvelopeStore(), MemoryLedger(), ":memory:"
        self.guard = AuthorityGuard(self.envelopes, ledger, clock=lambda: NOW)
        self.service = DelegationService(path, self.envelopes, clock=lambda: NOW, ledger=ledger, roles=roles).install()
        self.t = NOW                                                            # the business keys' clock; a test moves it on
        self.keys = BusinessKeys(self.guard, seal_verifier=seal, person_verifier=person_verifier_from_roles(PersonRolePort(roles)),
                                 evidence_verifier=evidence, clock=lambda: self.t)
        self.sent = []
        self.handler = handler or self._submit
        reg = CapabilityRegistry()
        reg.register(CapabilityManifest(SUBMIT, "submit a claim", CapabilityKind.DIRECT, permissions=(SUBMIT,), risk_tier=RiskTier.BOUNDED_WRITE,
                                        side_effecting=True, input_schema=SCHEMA, business_key=KEY), lambda r, e: self.handler(r, e))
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
        body = {"customer_ref": "cust-42", "order_id": "ord-1001", "claim_type": "damaged", "line_ids": ["l1", "l2"], "amount_minor": 0,
                **args}
        return self.gateway.invoke(GatewayRequest(gp, SUBMIT, body, idempotency_key=key))

    def states(self):
        return sorted(r["state"] for r in self.guard.ledger.leases_matching(ledger_key("shop-1"), None, kind="business"))

    def open_lease(self, **args):
        return self.keys.open_lease("shop-1", SUBMIT, _digest(**args))


def _digest(**args):
    body = {"order_id": "ord-1001", "claim_type": "damaged", "line_ids": ["l1", "l2"], **args}
    return business_digest(SUBMIT, body, KEY)


def _resolve(s, outcome, decided_by="person-ops-1", seal=""):
    return s.keys.resolve(tenant="shop-1", capability=SUBMIT, digest=_digest(), outcome=outcome, decided_by=decided_by, seal=seal)


def _reconcile(s, evidence_ref, decided_by="person-ops-1"):
    return s.keys.reconcile_unknown(tenant="shop-1", capability=SUBMIT, digest=_digest(), evidence_ref=evidence_ref, decided_by=decided_by)


def _failing_shop():
    def boom(request, envelope):
        raise ConnectionResetError("reset after send")
    return Shop(handler=boom)


# ── the business key itself ──────────────────────────────────────────────────────────────────────────────────
def test_the_business_digest_is_canonical():
    a = business_digest(SUBMIT, {"order_id": "o", "claim_type": "c", "line_ids": ["2", "1"]}, KEY)
    b = business_digest(SUBMIT, {"line_ids": ["1", "2"], "claim_type": "c", "order_id": "o", "narrative": "ignored"}, KEY)
    assert a == b and a.startswith("bk-")
    assert a != business_digest(SUBMIT, {"order_id": "o", "claim_type": "c", "line_ids": ["1"]}, KEY)
    for bad in ({"order_id": "o", "claim_type": "c"}, {"order_id": "o", "claim_type": "c", "line_ids": []},
                {"order_id": "o", "claim_type": "c", "line_ids": ["1", "1"]}, {"order_id": " o", "claim_type": "c", "line_ids": ["1"]},
                {"order_id": {"x": 1}, "claim_type": "c", "line_ids": ["1"]}, {"order_id": "o", "claim_type": "c", "line_ids": [["1"]]},
                {"order_id": "o", "claim_type": "c", "line_ids": ["l1", "L1"]}, {"order_id": True, "claim_type": "c", "line_ids": ["1"]},
                {"order_id": 1.5, "claim_type": "c", "line_ids": ["1"]}, {"order_id": "", "claim_type": "c", "line_ids": ["1"]}):
        with pytest.raises(BusinessKeyError):
            business_digest(SUBMIT, bad, KEY)
    with pytest.raises(BusinessKeyError):
        business_digest(SUBMIT, {}, ())


def test_b23_the_digest_binds_the_capability():
    args = {"order_id": "o", "claim_type": "c", "line_ids": ["1"]}
    assert business_digest(SUBMIT, args, KEY) != business_digest("retail.claim.add_evidence", args, KEY)


def test_m10_case_and_width_variants_are_one_business_action():
    base = _digest()
    for variant in ({"order_id": "ORD-1001"}, {"order_id": "Ord-1001"}, {"claim_type": "DAMAGED"},
                    {"order_id": "ｏｒｄ-１００１"}, {"line_ids": ["L2", "L1"]}):
        assert _digest(**variant) == base, variant
    nfd = "café"
    assert business_digest(SUBMIT, {"order_id": nfd, "claim_type": "c", "line_ids": ["1"]}, KEY) == \
        business_digest(SUBMIT, {"order_id": "café", "claim_type": "c", "line_ids": ["1"]}, KEY)


def test_m10_a_scalar_and_its_one_element_list_and_an_int_and_its_text_are_one_action():
    one = business_digest(SUBMIT, {"order_id": "1001", "claim_type": "c", "line_ids": ["l1"]}, KEY)
    assert one == business_digest(SUBMIT, {"order_id": 1001, "claim_type": "c", "line_ids": "l1"}, KEY)
    assert one == business_digest(SUBMIT, {"order_id": ["1001"], "claim_type": ("c",), "line_ids": ("l1",)}, KEY)


def test_m10_a_lone_surrogate_is_refused_as_invalid_not_raised():
    with pytest.raises(BusinessKeyError) as e:
        business_digest(SUBMIT, {"order_id": "ord-\ud800", "claim_type": "c", "line_ids": ["1"]}, KEY)
    assert e.value.code == "business_key_invalid"
    s = Shop()
    res = s.submit(s.retailer_agent(), "r-1", order_id="ord-\ud800")
    assert res.status is GatewayStatus.ERROR and res.error == "invalid_arguments: business_key_invalid" and s.sent == []


def test_m10_case_variant_of_order_id_by_a_tenant_agent_is_a_duplicate():
    s = Shop()
    assert s.submit(s.customer_agent(), "k-1").ok
    for i, variant in enumerate(({"order_id": "ORD-1001"}, {"claim_type": "Damaged"}, {"line_ids": ["L1", "l2"]})):
        res = s.submit(s.retailer_agent(), f"r-{i}", **variant)
        assert res.status is GatewayStatus.DENIED and res.decision.reason == f"authority:{DUPLICATE}", variant
    assert len(s.sent) == 1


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
    s = _failing_shop()
    assert s.submit(s.customer_agent(), "k-1").status is GatewayStatus.ERROR
    held = s.submit(s.retailer_agent(), "r-1")
    assert held.status is GatewayStatus.DENIED and held.decision.reason == f"authority:{DUPLICATE}"
    assert s.states() == ["unknown"]


def test_ea07_a_call_refused_before_send_returns_the_business_key():
    s = Shop()
    bad = s.submit(s.customer_agent(), "k-1", customer_ref="cust-99")          # outside the grant: refused before anything is sent
    assert bad.status is GatewayStatus.DENIED
    missing = s.gateway.invoke(GatewayRequest(s.customer_agent(), SUBMIT, {"customer_ref": "cust-42", "order_id": "ord-1001"},
                                              idempotency_key="k-0"))
    assert missing.status is not GatewayStatus.OK
    assert s.submit(s.customer_agent(), "k-2").ok and len(s.sent) == 1


def test_b17_a_seam_fault_after_the_claim_and_before_the_send_returns_the_business_key(monkeypatch):
    """The business key is claimed, then a gateway seam raises before the handler: nothing was sent, so the key is returned and the
    same claim goes through on the next call."""
    s = Shop()
    real = s.guard.annotate
    calls = {"n": 0}

    def failing_annotate(lease_id, **fields):
        if "dispatched_at" in fields and calls["n"] == 0:
            calls["n"] += 1
            raise OSError("ledger write failed")
        return real(lease_id, **fields)
    monkeypatch.setattr(s.guard, "annotate", failing_annotate)
    assert s.submit(s.retailer_agent(), "r-1").status is GatewayStatus.ERROR and s.sent == []
    assert s.states() == ["released"]
    assert s.submit(s.retailer_agent(), "r-2").ok and len(s.sent) == 1


def test_b17_give_back_of_an_unsent_lease_releases_it():
    s = Shop()
    lease, held = s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-1", subject="agent:retailer-bot")
    assert lease and held is None
    assert s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-2", subject="agent:retailer-bot")[0] == ""
    s.keys.give_back(lease, False)
    assert s.guard.lease(lease)["state"] == "released"
    assert s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-3", subject="agent:retailer-bot")[0]


# ── M2: a handler that says nothing was applied returns the key ─────────────────────────────────────────────────
def test_m2_handler_refusal_not_applied_returns_the_business_key():
    s = Shop()
    s.handler = lambda request, envelope: HandlerResult(False, error="claim window closed", not_applied=True)
    res = s.submit(s.customer_agent(), "k-1")
    assert res.status is GatewayStatus.ERROR
    assert s.states() == ["released"]                    # dispatched, then returned (reconciled as not executed)
    s.handler = s._submit
    assert s.submit(s.customer_agent(), "k-2").ok and len(s.sent) == 1


@pytest.mark.parametrize("flag", [False, 1, "yes"])
def test_m2_a_handler_failure_without_an_explicit_not_applied_stays_unknown(flag):
    s = Shop()
    s.handler = lambda request, envelope: HandlerResult(False, error="failed", not_applied=flag)
    assert s.submit(s.customer_agent(), "k-1").status is GatewayStatus.ERROR
    assert s.states() == ["unknown"]
    assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}"


def test_m2_not_applied_on_a_successful_result_changes_nothing():
    s = Shop()
    s.handler = lambda request, envelope: HandlerResult(True, {"accepted": True}, not_applied=True)
    assert s.submit(s.customer_agent(), "k-1").ok
    assert s.states() == ["dispatched"]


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
    lease = s.open_lease()
    for who, seal in (("agent:dlg:g-1", ""), ("agent:retailer-bot", seal_for(lease, "denied")), ("cust-42", ""), ("person-unknown", ""),
                      ("person-ops-1", "forged"), ("", ""), (None, "")):
        with pytest.raises(BusinessKeyError):
            _resolve(s, "denied", decided_by=who, seal=seal)
    with pytest.raises(BusinessKeyError, match="outcome_not_terminal"):
        _resolve(s, "approved")
    with pytest.raises(BusinessKeyError, match="seal_invalid"):          # a seal for another outcome
        _resolve(s, "denied", decided_by="workflow:claims", seal=seal_for(lease, "paid"))
    assert not s.submit(s.retailer_agent(), "r-1").ok                           # still open
    assert s.states() == ["dispatched"]


@pytest.mark.parametrize("outcome", ["denied", "withdrawn", "needs_more_evidence"])
def test_a_terminal_non_paid_outcome_returns_it(outcome):
    s = Shop()
    assert s.submit(s.customer_agent(), "k-1").ok
    assert _resolve(s, outcome) == "released"
    assert s.submit(s.customer_agent(), "k-2").ok and len(s.sent) == 2


def test_paid_settles_it_for_good():
    s = Shop()
    assert s.submit(s.customer_agent(), "k-1").ok
    lease = s.open_lease()
    assert _resolve(s, "paid", decided_by="workflow:claims", seal=seal_for(lease, "paid")) == "settled"
    assert not s.submit(s.retailer_agent(), "r-1").ok
    with pytest.raises(BusinessKeyError, match="no_open_action"):
        _resolve(s, "denied")


def test_b14_resolve_refuses_a_reserved_released_or_settled_lease():
    s = Shop()
    lease, _ = s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-1", subject="agent:retailer-bot")
    assert s.guard.lease(lease)["state"] == "reserved" and s.open_lease() == ""
    with pytest.raises(BusinessKeyError, match="no_open_action"):
        _resolve(s, "denied")
    assert s.guard.lease(lease)["state"] == "reserved"
    s.keys.give_back(lease, False)
    with pytest.raises(BusinessKeyError, match="no_open_action"):
        _resolve(s, "paid", decided_by="workflow:claims", seal=seal_for(lease, "paid"))
    assert s.guard.lease(lease)["state"] == "released"


def test_m9_stale_seal_replay_does_not_end_the_resubmitted_claim():
    s = Shop()
    assert s.submit(s.customer_agent(), "k-1").ok
    first = s.open_lease()
    stale = seal_for(first, "denied")
    assert _resolve(s, "denied", decided_by="workflow:claims", seal=stale) == "released"
    assert s.submit(s.customer_agent(), "k-2").ok                               # resubmitted: a new lease
    second = s.open_lease()
    assert second and second != first
    with pytest.raises(BusinessKeyError, match="seal_invalid"):
        _resolve(s, "denied", decided_by="workflow:claims", seal=stale)
    assert s.states() == ["dispatched", "released"]
    assert _resolve(s, "denied", decided_by="workflow:claims", seal=seal_for(second, "denied")) == "released"


# ── H2: UNKNOWN is moved on only by a person with evidence ─────────────────────────────────────────────────────
def test_h2_resolve_unknown_lease_requires_evidence_not_just_a_person():
    s = _failing_shop()
    s.submit(s.customer_agent(), "k-1")
    assert s.states() == ["unknown"]
    for outcome in ("denied", "withdrawn", "needs_more_evidence"):
        with pytest.raises(BusinessKeyError, match="outcome_unknown"):
            _resolve(s, outcome)
    assert s.states() == ["unknown"]
    assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}"


def test_h2_paid_on_unknown_is_refused_even_with_a_seal():
    s = _failing_shop()
    s.submit(s.customer_agent(), "k-1")
    lease = s.guard.ledger.leases_matching(ledger_key("shop-1"), "unknown", kind="business")[0]["lease_id"]
    with pytest.raises(BusinessKeyError, match="outcome_unknown"):
        _resolve(s, "paid", decided_by="workflow:claims", seal=seal_for(lease, "paid"))
    assert s.states() == ["unknown"]


def test_h2_evidence_that_nothing_was_applied_returns_it():
    s = _failing_shop()
    s.submit(s.customer_agent(), "k-1")
    assert _reconcile(s, "prov-ref-absent") == "released"
    s.handler = s._submit
    assert s.submit(s.customer_agent(), "k-2").ok and len(s.sent) == 1


def test_h2_evidence_that_it_was_applied_opens_it_for_a_decision():
    s = _failing_shop()
    s.submit(s.customer_agent(), "k-1")
    assert _reconcile(s, "prov-ref-applied") == "open"
    assert s.states() == ["unknown"]
    assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}"
    with pytest.raises(BusinessKeyError, match="no_unknown_action"):        # already reconciled
        _reconcile(s, "prov-ref-absent")
    lease = s.open_lease()
    assert lease
    assert _resolve(s, "denied", decided_by="workflow:claims", seal=seal_for(lease, "denied")) == "released"
    s.handler = s._submit
    assert s.submit(s.customer_agent(), "k-2").ok


@pytest.mark.parametrize("who", ["agent:dlg:g-1", "agent:retailer-bot", "cust-42", "person-unknown", "", None, "workflow:claims"])
def test_h2_only_a_verified_person_reconciles(who):
    s = _failing_shop()
    s.submit(s.customer_agent(), "k-1")
    with pytest.raises(BusinessKeyError):
        _reconcile(s, "prov-ref-absent", decided_by=who)
    assert s.states() == ["unknown"]


@pytest.mark.parametrize("ref", ["", "   ", None, "prov-ref-unclear", "prov-ref-missing"])
def test_h2_no_or_inconclusive_evidence_changes_nothing(ref):
    s = _failing_shop()
    s.submit(s.customer_agent(), "k-1")
    with pytest.raises(BusinessKeyError):
        _reconcile(s, ref)
    assert s.states() == ["unknown"]


@pytest.mark.parametrize("verifier", [None, lambda *a: (_ for _ in ()).throw(RuntimeError("down")), lambda *a: True,
                                      lambda *a: type("S", (str,), {})("not_applied")])
def test_h2_a_missing_failing_or_odd_evidence_verifier_changes_nothing(verifier):
    def boom(request, envelope):
        raise ConnectionResetError("reset after send")
    s = Shop(handler=boom, evidence=verifier)
    s.submit(s.customer_agent(), "k-1")
    with pytest.raises(BusinessKeyError):
        _reconcile(s, "prov-ref-absent")
    assert s.states() == ["unknown"]


@pytest.mark.parametrize("ref", ["", "  ", None, 7])
def test_h2_evidence_must_be_named_even_for_a_lax_verifier(ref):
    def boom(request, envelope):
        raise ConnectionResetError("reset after send")
    s = Shop(handler=boom, evidence=lambda *a: "not_applied")
    s.submit(s.customer_agent(), "k-1")
    with pytest.raises(BusinessKeyError, match="evidence_required"):
        _reconcile(s, ref)
    assert s.states() == ["unknown"]


def test_h2_reconcile_needs_an_unknown_action():
    s = Shop()
    assert s.submit(s.customer_agent(), "k-1").ok
    with pytest.raises(BusinessKeyError, match="no_unknown_action"):
        _reconcile(s, "prov-ref-absent")
    assert s.states() == ["dispatched"]


# ── verifiers are installed once ────────────────────────────────────────────────────────────────────────────────
def test_verifiers_are_installed_once_and_never_replaced():
    guard = AuthorityGuard(MemoryEnvelopeStore(), MemoryLedger(), clock=lambda: NOW)
    keys = BusinessKeys(guard, person_verifier=lambda p, t: True)
    with pytest.raises(BusinessKeyError, match="verifier_already_set"):
        keys.configure(person_verifier=lambda p, t: True)
    with pytest.raises(TypeError):
        keys.configure(seal_verifier="not callable")
    with pytest.raises(TypeError):
        keys.configure(approver=lambda *a: True)
    with pytest.raises(BusinessKeyError, match="verifier_already_set"):        # all or nothing
        keys.configure(seal_verifier=_seal, person_verifier=lambda p, t: True)
    assert keys.seal_verifier is None
    keys.configure(seal_verifier=_seal, evidence_verifier=_evidence)
    assert keys.seal_verifier is _seal and keys.evidence_verifier is _evidence
    with pytest.raises(BusinessKeyError, match="verifier_already_set"):
        keys.configure(evidence_verifier=_evidence)


def test_a_person_verifier_from_roles_holds_only_tenant_people_with_a_role():
    verify = person_verifier_from_roles(PersonRolePort(roles))
    assert verify("person-ops-1", "shop-1") is True
    for pid, tenant in (("person-ops-1", "shop-2"), ("cust-42", "shop-1"), ("agent:retailer-bot", "shop-1"), ("", "shop-1")):
        assert verify(pid, tenant) is False
    assert person_verifier_from_roles(PersonRolePort(None))("person-ops-1", "shop-1") is False


def test_without_business_keys_configured_a_keyed_capability_is_refused():
    s = Shop()
    gw = AgentGateway(registry=s.gateway.registry, authorize=s._authorize, authority=s.guard, authority_key=envelope_key_of,
                      delegations=s.service)
    res = gw.invoke(GatewayRequest(s.customer_agent(), SUBMIT, {"customer_ref": "cust-42", "order_id": "ord-1001", "claim_type": "damaged",
                                                                "line_ids": ["l1"], "amount_minor": 0}, idempotency_key="k-1"))
    assert res.status is GatewayStatus.DENIED and res.decision.reason == "authority:business_key_unavailable" and s.sent == []


# ── M11: the Projects API wires a person verifier from the role registry ───────────────────────────────────────
_API_ENV = ("AGENTIC_OS_PROFILE", "AGENT_GATEWAY_TOKEN", "AGENT_GATEWAY_AGENTS_FILE", "AGENT_GATEWAY_AUDIT_PATH", "AGENT_GATEWAY_MCP",
            "PROJECTS_OPERATOR_GATE", "OPERATOR_BASIC_AUTH", "OPERATOR_BASIC_AUTH_USER", "OPERATOR_BASIC_AUTH_PASS", "OUTREACH_BASIC_AUTH",
            "AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_TENANT_TOKENS", "AGENTIC_OS_APPROVER_TOKENS", "AGENTIC_OS_PRODUCTS",
            "AGENTIC_OS_DASHBOARDS", "PROJECTS_CORS_ORIGINS", "AGENTIC_OS_AUTHORITY_DB", "AGENT_GATEWAY_DELEGATIONS_DB",
            "AGENT_GATEWAY_DELEGATION_ROLES_FILE", "AGENTIC_OS_REQUIRE_AUTHORITY")


@pytest.mark.parametrize("with_delegations", [True, False])
def test_m11_the_projects_api_verifies_people_from_the_role_registry(tmp_path, monkeypatch, with_delegations):
    from agentic_os.projects_api import SampleProjectionProvider, create_app
    for k in _API_ENV:
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "roles.json").write_text(json.dumps({"shop-1": {"person-ops-1": "merchant_admin"}}), encoding="utf-8")
    (tmp_path / "roles.json").chmod(0o600)
    env = {"AGENT_GATEWAY_TOKEN": "shared-demo-bearer", "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
           "AGENT_GATEWAY_DELEGATION_ROLES_FILE": str(tmp_path / "roles.json")}
    if with_delegations:
        env["AGENT_GATEWAY_DELEGATIONS_DB"] = str(tmp_path / "delegations.db")
    else:                                   # durable authority without delegation: the production profile
        env.update(AGENTIC_OS_PROFILE="production", AGENTIC_OS_REPLAY_DB=str(tmp_path / "replay.db"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    app = create_app(SampleProjectionProvider())
    keys = app.state.agent_gateway_business_keys
    assert isinstance(keys, BusinessKeys) and keys.person_verifier is not None
    assert keys.person_verifier("person-ops-1", "shop-1") is True
    for pid in ("cust-42", "agent:retailer-bot", "person-ops-2"):
        assert keys.person_verifier(pid, "shop-1") is False
    assert keys.seal_verifier is None and keys.evidence_verifier is None
    keys.configure(seal_verifier=_seal, evidence_verifier=_evidence)             # the workflow installs its own, once
    with pytest.raises(BusinessKeyError, match="verifier_already_set"):
        keys.configure(person_verifier=lambda p, t: True)


# ── EA08: restart ───────────────────────────────────────────────────────────────────────────────────────────────
def test_ea08_the_open_claim_survives_a_restart(tmp_path):
    s = Shop(tmp_path, durable=True)
    assert s.submit(s.customer_agent(), "k-1").ok
    token = s.token
    del s
    ext._reset_for_tests()
    s2 = Shop(tmp_path, durable=True)
    res = s2.submit(s2.customer_agent(token), "k-2")
    assert res.status is GatewayStatus.DENIED and res.decision.reason == f"authority:{DUPLICATE}" and s2.sent == []
    assert _resolve(s2, "denied") == "released"
    assert s2.submit(s2.customer_agent(token), "k-3").ok


# ── NEW-1: a dispatched action with no answer yet counts as unknown ─────────────────────────────────────────────
def _dispatched_lease(s):
    rows = s.guard.ledger.leases_matching(ledger_key("shop-1"), "dispatched", kind="business")
    assert len(rows) == 1
    return rows[0]["lease_id"]


def test_new1_resolve_is_refused_while_the_handler_runs_and_the_handler_runs_once():
    entered, release = threading.Event(), threading.Event()
    s = Shop()

    def slow(request, envelope):
        s.sent.append(dict(request.arguments))
        entered.set()
        assert release.wait(20)
        return HandlerResult(True, {"accepted": True})
    s.handler = slow
    out = []
    t = threading.Thread(target=lambda: out.append(s.submit(s.customer_agent(), "k-1")))
    t.start()
    try:
        assert entered.wait(20)
        lease = _dispatched_lease(s)
        assert s.open_lease() == ""
        with pytest.raises(BusinessKeyError, match="outcome_unknown"):
            _resolve(s, "denied")
        with pytest.raises(BusinessKeyError, match="outcome_unknown"):
            _resolve(s, "paid", decided_by="workflow:claims", seal=seal_for(lease, "paid"))
        assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}"
    finally:
        release.set()
        t.join(20)
    assert out and out[0].ok and len(s.sent) == 1
    assert s.open_lease() == lease                                              # answered now: open for a decision
    assert s.submit(s.retailer_agent(), "r-2").decision.reason == f"authority:{DUPLICATE}"
    assert len(s.sent) == 1


_CRASH_WORKER = '''
import os, pathlib, sys
sys.path.insert(0, sys.argv[2])
from tests.test_gateway_business_key import Shop
s = Shop(pathlib.Path(sys.argv[1]), durable=True, handler=lambda request, envelope: os._exit(3))
s.submit(s.customer_agent(), "k-1")
sys.exit(0)
'''


def test_new1_a_process_that_dies_inside_the_handler_leaves_an_action_only_evidence_releases(tmp_path):
    import os
    import pathlib
    import subprocess
    import sys
    root = pathlib.Path(__file__).resolve().parents[1]
    worker = tmp_path / "crash_worker.py"
    worker.write_text(_CRASH_WORKER, encoding="utf-8")
    proc = subprocess.run([sys.executable, str(worker), str(tmp_path), str(root)], cwd=str(root), env=dict(os.environ),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 3, proc.stderr[-2000:]
    ext._reset_for_tests()
    s = Shop(tmp_path, durable=True)                                            # the restart
    assert s.states() == ["dispatched"] and s.open_lease() == ""
    lease = _dispatched_lease(s)
    with pytest.raises(BusinessKeyError, match="outcome_unknown"):
        _resolve(s, "denied")
    with pytest.raises(BusinessKeyError, match="outcome_unknown"):
        _resolve(s, "withdrawn", decided_by="workflow:claims", seal=seal_for(lease, "withdrawn"))
    assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}" and s.sent == []
    with pytest.raises(BusinessKeyError, match="handler_may_be_running"):     # R-1: not before the handler deadline
        _reconcile(s, "prov-ref-absent")
    s.t = NOW + s.keys.handler_deadline_s
    assert _reconcile(s, "prov-ref-absent") == "released"
    assert s.submit(s.retailer_agent(), "r-2").ok and len(s.sent) == 1


def test_new1_a_crashed_action_shown_applied_is_opened_not_released():
    s = Shop()
    lease, _ = s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-1", subject="agent:retailer-bot")
    assert s.keys.dispatch(lease)                                               # dispatched, and the process "died" here
    s.t = NOW + s.keys.handler_deadline_s                                       # R-1: past the handler deadline
    assert _reconcile(s, "prov-ref-applied") == "open"
    assert s.open_lease() == lease
    assert _resolve(s, "denied") == "released"


# ── NEW-2: the evidence verdict is written once ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("first", ["applied", "not_applied"])
def test_new2_two_concurrent_reconciliations_one_verdict_wins(first):
    import time as _time
    refs = {"applied": "prov-ref-applied", "not_applied": "prov-ref-absent"}
    second = "not_applied" if first == "applied" else "applied"
    both = threading.Barrier(2)
    box = {}

    def verifier(ref, tenant, capability, digest, lease_id):
        both.wait(10)                                                           # both have selected the same unknown lease
        verdict = EVIDENCE[ref]
        if verdict == second:                                                   # the second waits until the first has written
            deadline = _time.time() + 10
            while _time.time() < deadline:
                row = box["s"].guard.lease(lease_id)
                if "evidence_verdict" in (row.get("meta") or {}) or row["state"] == "released":
                    break
                _time.sleep(0.01)
        return verdict

    def boom(request, envelope):
        raise ConnectionResetError("reset after send")
    s = box["s"] = Shop(handler=boom, evidence=verifier)
    s.submit(s.customer_agent(), "k-1")
    assert s.states() == ["unknown"]
    results = {}

    def go(kind):
        try:
            results[kind] = _reconcile(s, refs[kind])
        except BusinessKeyError as e:
            results[kind] = e.code
    threads = [threading.Thread(target=go, args=(k,)) for k in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert results[second] == "reconcile_conflict"
    if first == "applied":
        assert results["applied"] == "open" and s.states() == ["unknown"] and s.open_lease()
        assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}"
    else:
        assert results["not_applied"] == "released" and s.states() == ["released"]


def test_new2_applied_is_never_downgraded():
    s = _failing_shop()
    s.submit(s.customer_agent(), "k-1")
    assert _reconcile(s, "prov-ref-applied") == "open"
    with pytest.raises(BusinessKeyError, match="no_unknown_action"):
        _reconcile(s, "prov-ref-absent")
    lease = s.guard.ledger.leases_matching(ledger_key("shop-1"), "unknown", kind="business")[0]["lease_id"]
    assert not s.guard.annotate_if(lease, ("unknown",), ("evidence_verdict",), evidence_verdict="not_applied")
    assert s.guard.lease(lease)["meta"]["evidence_verdict"] == "applied" and s.states() == ["unknown"]


def test_new2_without_an_atomic_ledger_nothing_is_reconciled_or_resolved(monkeypatch):
    s = _failing_shop()
    s.submit(s.customer_agent(), "k-1")
    monkeypatch.delattr(type(s.guard.ledger), "lease_annotate_if")
    monkeypatch.delattr(type(s.guard.ledger), "lease_transition_if")
    with pytest.raises(BusinessKeyError, match="reconcile_conflict"):
        _reconcile(s, "prov-ref-absent")
    with pytest.raises(BusinessKeyError, match="reconcile_conflict"):
        _reconcile(s, "prov-ref-applied")
    assert s.states() == ["unknown"]


# ── NEW-3: an evidence reference names one action ───────────────────────────────────────────────────────────────
def test_new3_the_same_evidence_cannot_release_the_next_unknown_action():
    def boom(request, envelope):
        raise ConnectionResetError("reset after send")
    s = Shop(handler=boom, evidence=lambda ref, *a: "not_applied")             # a verifier that checks only the reference
    s.submit(s.customer_agent(), "k-1")
    assert _reconcile(s, "prov-ref-1") == "released"
    s.submit(s.customer_agent(), "k-2")                                         # resubmitted, fails again: a new unknown lease
    assert s.states() == ["released", "unknown"]
    with pytest.raises(BusinessKeyError, match="evidence_reused"):
        _reconcile(s, "prov-ref-1")
    assert s.states() == ["released", "unknown"]
    assert _reconcile(s, "prov-ref-2") == "released"


def test_new3_the_same_evidence_may_be_named_again_for_the_same_action():
    answers = iter(["maybe", "not_applied"])

    def boom(request, envelope):
        raise ConnectionResetError("reset after send")
    s = Shop(handler=boom, evidence=lambda *a: next(answers))
    s.submit(s.customer_agent(), "k-1")
    with pytest.raises(BusinessKeyError, match="evidence_inconclusive"):
        _reconcile(s, "prov-ref-1")
    assert _reconcile(s, "prov-ref-1") == "released"


def test_new3_evidence_is_bound_per_tenant_durably(tmp_path):
    def boom(request, envelope):
        raise ConnectionResetError("reset after send")
    s = Shop(tmp_path, durable=True, handler=boom, evidence=lambda ref, *a: "not_applied")
    s.submit(s.customer_agent(), "k-1")
    assert _reconcile(s, "prov-ref-1") == "released"
    token = s.token
    del s
    ext._reset_for_tests()
    s2 = Shop(tmp_path, durable=True, handler=boom, evidence=lambda ref, *a: "not_applied")
    s2.submit(s2.customer_agent(token), "k-2")
    with pytest.raises(BusinessKeyError, match="evidence_reused"):
        _reconcile(s2, "prov-ref-1")


# ── NEW-4: invisible characters are refused, casefold collisions are the safe direction ─────────────────────────
@pytest.mark.parametrize("value", ["ord-​1001", "ord-‎1001", "ord-⁠1001", "ord-10­01", "﻿ord-1001", "ord-\x071001",
                                   "ord-1001‍"])
def test_new4_a_control_or_format_character_is_refused(value):
    with pytest.raises(BusinessKeyError) as e:
        business_digest(SUBMIT, {"order_id": value, "claim_type": "c", "line_ids": ["1"]}, KEY)
    assert e.value.code == "business_key_invisible_character"
    s = Shop()
    assert s.submit(s.retailer_agent(), "r-0").ok
    res = s.submit(s.retailer_agent(), "r-1", order_id=value)
    assert res.status is GatewayStatus.ERROR and res.error == "invalid_arguments: business_key_invisible_character"
    assert len(s.sent) == 1


def test_new4_casefold_collisions_are_one_action_the_safe_direction():
    def d(v):
        return business_digest(SUBMIT, {"order_id": v, "claim_type": "c", "line_ids": ["1"]}, KEY)
    assert d("straße") == d("STRASSE")
    assert d("σ") == d("ς")


def test_new6_an_integer_too_long_to_write_out_is_refused_typed():
    with pytest.raises(BusinessKeyError) as e:
        business_digest(SUBMIT, {"order_id": 10 ** 5000, "claim_type": "c", "line_ids": ["1"]}, KEY)
    assert e.value.code == "business_key_invalid"


def test_new2_a_reconciliation_that_races_the_handlers_answer_is_refused():
    """The verdict is selected for an unanswered dispatched action; the handler answers before the verdict is written: the answer wins
    and the action stays open (the verdict would otherwise release an action whose effect exists)."""
    entered, release = threading.Event(), threading.Event()
    box = {}

    def slow(request, envelope):
        box["s"].sent.append(1)
        entered.set()
        assert release.wait(20)
        return HandlerResult(True, {"accepted": True})

    def verifier(ref, tenant, capability, digest, lease_id):
        release.set()                                                           # the handler answers while the verdict is pending
        box["t"].join(20)
        assert (box["s"].guard.lease(lease_id)["meta"] or {}).get("answered") is True
        return "not_applied"
    s = box["s"] = Shop(evidence=verifier)
    s.handler = slow
    box["t"] = threading.Thread(target=lambda: s.submit(s.customer_agent(), "k-1"))
    box["t"].start()
    assert entered.wait(20)
    s.t = NOW + s.keys.handler_deadline_s                                       # a handler past its deadline (R-1), still answering
    with pytest.raises(BusinessKeyError, match="reconcile_conflict"):
        _reconcile(s, "prov-ref-absent")
    assert s.states() == ["dispatched"] and s.open_lease()
    assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}" and len(s.sent) == 1


def test_new3_an_operator_sweep_does_not_free_used_evidence():
    def boom(request, envelope):
        raise ConnectionResetError("reset after send")
    s = Shop(handler=boom, evidence=lambda ref, *a: "not_applied")
    s.submit(s.customer_agent(), "k-1")
    assert _reconcile(s, "prov-ref-1") == "released"
    s.guard.sweep_undispatched(0)
    s.submit(s.customer_agent(), "k-2")
    with pytest.raises(BusinessKeyError, match="evidence_reused"):
        _reconcile(s, "prov-ref-1")
