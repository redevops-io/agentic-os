"""Runs the evidence-verifier conformance suite (``_evidence_verifier_suite.py``) against the reference verifier, which must pass every case,
and against each deliberately broken verifier, which must fail the cases for the rule it breaks. Then the reference verifier is wired
into business keys end to end. No production verifier is installed: the Projects API still answers ``evidence_unavailable``."""
from __future__ import annotations

import types

import pytest

from agentic_os.agent_gateway import delegation_extensions as ext
from tests.conformance._evidence_verifier_suite import CASES, FakeProvider, failures
from tests.conformance._evidence_verifier_reference import BROKEN, ReferenceVerifier, reference


@pytest.fixture(autouse=True)
def _isolation():
    ext._reset_for_tests()
    yield
    ext._reset_for_tests()


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_reference_verifier_passes(case):
    CASES[case](reference)


def test_the_reference_verifier_passes_the_whole_suite():
    assert failures(reference) == {}


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_a_broken_verifier_fails_the_suite(name):
    make, must_fail = BROKEN[name]
    failed = failures(make)
    assert failed, f"{name} passed the conformance suite"
    assert must_fail <= set(failed), f"{name} should fail {sorted(must_fail - set(failed))}"


def test_every_case_is_needed_by_some_broken_verifier():
    covered = set().union(*(must for _, must in BROKEN.values()))
    assert covered == set(CASES)


def test_the_reference_verifier_reconciles_through_business_keys():
    from tests.test_gateway_business_key import NOW, Shop, _digest, _reconcile, ledger_key

    def boom(request, envelope):
        raise ConnectionResetError("reset after send")
    world = types.SimpleNamespace(provider=FakeProvider())
    s = Shop(handler=boom, evidence=lambda *a: verifier(*a))
    world.guard, world.keys = s.guard, s.keys
    verifier = ReferenceVerifier(world)
    s.submit(s.customer_agent(), "k-1")
    lease = s.guard.ledger.leases_matching(ledger_key("shop-1"), "unknown", kind="business")[0]["lease_id"]
    from tests.conformance._evidence_verifier_suite import ProviderRecord
    world.provider.records["prov-1"] = ProviderRecord("shop-1", "retail.claim.submit", _digest(), lease, False, NOW + 1)
    world.provider.records["prov-other"] = ProviderRecord("shop-1", "retail.claim.submit", _digest(), lease + "x", False, NOW + 1)
    s.t = NOW + 2
    with pytest.raises(Exception, match="evidence_inconclusive"):
        _reconcile(s, "prov-other")
    assert _reconcile(s, "prov-1") == "released"


def test_the_projects_api_installs_no_evidence_verifier():
    from agentic_os.agent_gateway.business_keys import BusinessKeys
    from agentic_os.mission.authority import AuthorityGuard, MemoryEnvelopeStore, MemoryLedger
    keys = BusinessKeys(AuthorityGuard(MemoryEnvelopeStore(), MemoryLedger()))
    assert keys.evidence_verifier is None
    import inspect

    import agentic_os.projects_api as api
    src = inspect.getsource(api)
    assert "evidence_verifier=" not in src
