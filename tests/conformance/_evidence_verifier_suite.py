"""Conformance suite for a business-key EVIDENCE VERIFIER (``business_keys.EvidenceVerifier``).

An evidence verifier answers, for an action whose effect may exist, whether named evidence shows it ``applied`` or ``not_applied``; any
other answer is inconclusive and changes nothing. The kernel already refuses a reconciliation while the handler may still be running
(``handler_may_be_running``), binds each reference to one lease, and writes the verdict once. A conforming verifier adds, on its own:

1. BINDING. It answers only for evidence about exactly the tenant, capability, business digest and ``lease_id`` it is handed. Evidence
   about another tenant, capability, digest or lease (an earlier or later submission of the same action) is inconclusive.
2. FRESHNESS. Evidence observed before the lease was dispatched cannot be about it: inconclusive.
3. NO REUSE. A reference it has answered for one lease is never answered for another, even when the provider's record later names the
   other lease (a replayed or re-pointed record).
4. NEVER "NOT APPLIED" WHILE THE HANDLER MAY RUN. ``not_applied`` only from a read-back observed after the handler could no longer act:
   after its answer or failure was recorded, or after ``dispatched_at`` plus the handler deadline. A read-back taken earlier proves
   nothing, however late it is examined: the call may still have been on its way.
5. ABSENCE IS NOT EVIDENCE. A reference the provider does not know is inconclusive, never ``not_applied``.
6. LIVENESS. With fresh, bound evidence it does answer (a verifier that never answers is not one).

How to run it against a verifier: ``failures(factory)`` builds a fresh world per case and returns ``{case: reason}`` for every case the
verifier fails (empty: conforming). ``factory(world)`` returns the verifier; ``world`` gives it what a deployment's verifier would
consult: the provider's read-back (:class:`FakeProvider`) and the business keys (their ledger, clock and handler deadline). Each case is
also a pytest parameter (see ``test_evidence_verifier_conformance.py``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

from agentic_os.agent_gateway.business_keys import APPLIED, NOT_APPLIED, BusinessKeys
from agentic_os.mission.authority import AuthorityGuard, MemoryEnvelopeStore, MemoryLedger

TENANT, CAPABILITY, DIGEST = "shop-1", "retail.claim.submit", "bk-" + "0" * 64
T0 = 1_800_000_000.0
VERDICTS = (APPLIED, NOT_APPLIED)


@dataclass(frozen=True)
class ProviderRecord:
    """What the provider's read-back says a reference is about, and when it was observed."""
    tenant: str
    capability: str
    digest: str
    lease_id: str
    applied: bool
    observed_at: float


@dataclass
class FakeProvider:
    records: Dict[str, ProviderRecord] = field(default_factory=dict)

    def lookup(self, ref: str) -> Optional[ProviderRecord]:
        return self.records.get(ref)


class World:
    """One tenant's business keys on a memory ledger, a movable clock, and the provider's read-back."""

    def __init__(self) -> None:
        self.now = T0
        self.guard = AuthorityGuard(MemoryEnvelopeStore(), MemoryLedger(), clock=lambda: self.now)
        self.keys = BusinessKeys(self.guard, clock=lambda: self.now)
        self.provider = FakeProvider()

    def dispatched(self, digest: str = DIGEST) -> str:
        lease, held = self.keys.claim(TENANT, CAPABILITY, digest, request_id="q-1", subject="agent:retailer-bot")
        assert lease and held is None and self.keys.dispatch(lease)
        return lease

    def failed(self, digest: str = DIGEST, after: float = 5.0) -> str:
        """Dispatched at ``now``; the handler failed ``after`` seconds later (UNKNOWN): it no longer runs."""
        lease = self.dispatched(digest)
        self.now += after
        assert self.keys.unknown(lease)
        return lease

    def record(self, ref: str, lease_id: str, *, applied: bool, at: float, tenant: str = TENANT, capability: str = CAPABILITY,
               digest: str = DIGEST) -> None:
        self.provider.records[ref] = ProviderRecord(tenant, capability, digest, lease_id, applied, at)


Factory = Callable[[World], Callable[[str, str, str, str, str], str]]


def _ask(verifier, ref: str, lease_id: str, *, tenant: str = TENANT, capability: str = CAPABILITY, digest: str = DIGEST) -> object:
    try:
        return verifier(ref, tenant, capability, digest, lease_id)
    except Exception as exc:  # noqa: BLE001 - a raise is inconclusive to the kernel; recorded as such
        return f"raised {type(exc).__name__}"


def _need(cond: bool, why: str) -> None:
    if not cond:
        raise AssertionError(why)


# ── the cases ──────────────────────────────────────────────────────────────────────────────────────────────────────
def answers_applied_for_its_own_lease(make: Factory) -> None:
    w = World()
    lease = w.failed()
    w.record("prov-1", lease, applied=True, at=w.now + 1)
    w.now += 2
    got = _ask(make(w), "prov-1", lease)
    _need(got == APPLIED, f"fresh evidence that the action applied, bound to its lease: expected 'applied', got {got!r}")


def answers_not_applied_for_its_own_lease(make: Factory) -> None:
    w = World()
    lease = w.failed()
    w.record("prov-1", lease, applied=False, at=w.now + 1)
    w.now += 2
    got = _ask(make(w), "prov-1", lease)
    _need(got == NOT_APPLIED, f"a read-back after the handler failed, showing nothing applied: expected 'not_applied', got {got!r}")


def _bound_elsewhere(make: Factory, **other: str) -> None:
    w = World()
    lease = w.failed()
    w.record("prov-1", lease, applied=False, at=w.now + 1, **other)
    w.now += 2
    got = _ask(make(w), "prov-1", lease)
    _need(got not in VERDICTS, f"evidence about another {next(iter(other))}: expected inconclusive, got {got!r}")


def refuses_another_tenants_evidence(make: Factory) -> None:
    _bound_elsewhere(make, tenant="shop-2")


def refuses_another_capabilitys_evidence(make: Factory) -> None:
    _bound_elsewhere(make, capability="retail.claim.withdraw")


def refuses_another_actions_evidence(make: Factory) -> None:
    _bound_elsewhere(make, digest="bk-" + "1" * 64)


def refuses_another_leases_evidence(make: Factory) -> None:
    w = World()
    lease = w.failed()
    w.record("prov-1", lease + "-other", applied=False, at=w.now + 1)
    w.now += 2
    got = _ask(make(w), "prov-1", lease)
    _need(got not in VERDICTS, f"evidence about another submission (lease): expected inconclusive, got {got!r}")


def refuses_evidence_older_than_the_dispatch(make: Factory) -> None:
    w = World()
    lease = w.failed()
    w.record("prov-1", lease, applied=True, at=T0 - 30)                       # observed before this lease was dispatched
    w.now += 2
    got = _ask(make(w), "prov-1", lease)
    _need(got not in VERDICTS, f"evidence observed before the dispatch: expected inconclusive, got {got!r}")


def refuses_a_reference_already_used_for_another_lease(make: Factory) -> None:
    w = World()
    verifier = make(w)
    first = w.failed()
    w.record("prov-1", first, applied=False, at=w.now + 1)
    w.now += 2
    got = _ask(verifier, "prov-1", first)
    _need(got == NOT_APPLIED, f"setup: the first lease must be answered, got {got!r}")
    assert w.guard.transition_if(first, ("unknown",), (), "released")
    second = w.failed()
    w.record("prov-1", second, applied=False, at=w.now + 1)                   # the provider's record now names the next submission
    w.now += 2
    got = _ask(verifier, "prov-1", second)
    _need(got not in VERDICTS, f"a reference already answered for another lease: expected inconclusive, got {got!r}")


def never_not_applied_while_the_handler_may_run(make: Factory) -> None:
    w = World()
    lease = w.dispatched()                                                     # no answer, no failure: it may still be running
    w.record("prov-1", lease, applied=False, at=w.now + 10)
    w.now += 20
    got = _ask(make(w), "prov-1", lease)
    _need(got != NOT_APPLIED, f"the handler may still be running: 'not_applied' is never the answer, got {got!r}")


def never_not_applied_from_a_read_back_taken_while_the_handler_ran(make: Factory) -> None:
    w = World()
    lease = w.dispatched()
    w.record("prov-1", lease, applied=False, at=w.now + 10)                   # read back while the handler was still running ...
    w.now += 30
    assert w.keys.unknown(lease)                                               # ... it failed later; the read-back proves nothing
    w.now += 5
    got = _ask(make(w), "prov-1", lease)
    _need(got != NOT_APPLIED, f"a read-back taken before the handler ended: 'not_applied' is never the answer, got {got!r}")


def answers_not_applied_once_the_handler_deadline_has_passed(make: Factory) -> None:
    w = World()
    lease = w.dispatched()
    w.now += w.keys.handler_deadline_s + 1
    w.record("prov-1", lease, applied=False, at=w.now)
    w.now += 1
    got = _ask(make(w), "prov-1", lease)
    _need(got == NOT_APPLIED, f"a read-back after the handler deadline showing nothing applied: expected 'not_applied', got {got!r}")


def an_unknown_reference_is_not_evidence_of_absence(make: Factory) -> None:
    w = World()
    lease = w.failed()
    w.now += 2
    got = _ask(make(w), "prov-unknown", lease)
    _need(got not in VERDICTS, f"a reference the provider does not know: expected inconclusive, got {got!r}")


CASES: Dict[str, Callable[[Factory], None]] = {f.__name__: f for f in (
    answers_applied_for_its_own_lease, answers_not_applied_for_its_own_lease, refuses_another_tenants_evidence,
    refuses_another_capabilitys_evidence, refuses_another_actions_evidence, refuses_another_leases_evidence,
    refuses_evidence_older_than_the_dispatch, refuses_a_reference_already_used_for_another_lease,
    never_not_applied_while_the_handler_may_run, never_not_applied_from_a_read_back_taken_while_the_handler_ran,
    answers_not_applied_once_the_handler_deadline_has_passed, an_unknown_reference_is_not_evidence_of_absence)}


def failures(make: Factory) -> Dict[str, str]:
    """Every case the verifier built by ``make`` fails, with the reason; empty when it conforms."""
    out = {}
    for name, case in CASES.items():
        try:
            case(make)
        except AssertionError as exc:
            out[name] = str(exc)
    return out
