"""A REFERENCE evidence verifier for the conformance suite, and deliberately broken variants of it. Test code only: the kernel installs
no evidence verifier, and this one reads a fake provider. A deployment's verifier does the same checks against its real provider."""
from __future__ import annotations

import threading
from typing import Any, Dict

from agentic_os.agent_gateway.business_keys import ANSWERED, APPLIED, DISPATCHED_AT, NOT_APPLIED, evidence_key

INCONCLUSIVE = "inconclusive"


def handler_ended_at(row: Dict[str, Any], deadline_s: float) -> float:
    """The earliest time from which no handler of this lease can act: when its answer or failure was recorded, else its dispatch plus
    the handler deadline."""
    meta = row.get("meta") or {}
    for name in ("answered_at", "unknown_at", "returned_at"):
        if isinstance(meta.get(name), (int, float)) and not isinstance(meta.get(name), bool):
            return float(meta[name])
    if row.get("state") == "unknown":
        return float(row.get("updated") or 0.0)
    at = meta.get(DISPATCHED_AT)
    at = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else float(row.get("updated") or 0.0)
    return at + deadline_s


class ReferenceVerifier:
    """Each ``check_*`` flag is one rule of the conformance suite; a broken variant turns one off."""

    def __init__(self, world: Any, *, check_tenant: bool = True, check_capability: bool = True, check_digest: bool = True,
                 check_lease: bool = True, check_fresh: bool = True, check_reuse: bool = True, check_handler: bool = True,
                 missing_is_not_applied: bool = False, never_answers: bool = False) -> None:
        self.world = world
        self.flags = dict(tenant=check_tenant, capability=check_capability, digest=check_digest, lease=check_lease, fresh=check_fresh,
                          reuse=check_reuse, handler=check_handler)
        self.missing_is_not_applied = missing_is_not_applied
        self.never_answers = never_answers
        self._used: Dict[str, str] = {}
        self._lock = threading.Lock()

    def __call__(self, evidence_ref: str, tenant: str, capability: str, digest: str, lease_id: str) -> str:
        if self.never_answers:
            return INCONCLUSIVE
        rec = self.world.provider.lookup(evidence_ref)
        if rec is None:
            return NOT_APPLIED if self.missing_is_not_applied else INCONCLUSIVE
        f = self.flags
        if ((f["tenant"] and rec.tenant != tenant) or (f["capability"] and rec.capability != capability)
                or (f["digest"] and rec.digest != digest) or (f["lease"] and rec.lease_id != lease_id)):
            return INCONCLUSIVE
        row = self.world.guard.lease(lease_id)
        if row is None:
            return INCONCLUSIVE
        meta = row.get("meta") or {}
        dispatched = meta.get(DISPATCHED_AT, row.get("created"))
        if f["fresh"] and not rec.observed_at >= float(dispatched):
            return INCONCLUSIVE
        if not rec.applied and f["handler"]:
            if row.get("state") == "dispatched" and meta.get(ANSWERED) is not True and self.world.keys.may_still_run(row):
                return INCONCLUSIVE
            if rec.observed_at < handler_ended_at(row, self.world.keys.handler_deadline_s):
                return INCONCLUSIVE
        key = evidence_key(evidence_ref)
        with self._lock:
            if f["reuse"] and self._used.setdefault(key, lease_id) != lease_id:
                return INCONCLUSIVE
        return APPLIED if rec.applied else NOT_APPLIED


def reference(world: Any) -> ReferenceVerifier:
    return ReferenceVerifier(world)


#: deliberately broken verifiers: name -> (factory, the conformance cases it must fail)
BROKEN = {
    "ignores_tenant": (lambda w: ReferenceVerifier(w, check_tenant=False), {"refuses_another_tenants_evidence"}),
    "ignores_capability": (lambda w: ReferenceVerifier(w, check_capability=False), {"refuses_another_capabilitys_evidence"}),
    "ignores_digest": (lambda w: ReferenceVerifier(w, check_digest=False), {"refuses_another_actions_evidence"}),
    "ignores_lease": (lambda w: ReferenceVerifier(w, check_lease=False), {"refuses_another_leases_evidence"}),
    "accepts_stale_evidence": (lambda w: ReferenceVerifier(w, check_fresh=False), {"refuses_evidence_older_than_the_dispatch"}),
    "forgets_used_references": (lambda w: ReferenceVerifier(w, check_reuse=False), {"refuses_a_reference_already_used_for_another_lease"}),
    "ignores_a_running_handler": (lambda w: ReferenceVerifier(w, check_handler=False),
                                  {"never_not_applied_while_the_handler_may_run",
                                   "never_not_applied_from_a_read_back_taken_while_the_handler_ran"}),
    "reads_absence_as_not_applied": (lambda w: ReferenceVerifier(w, missing_is_not_applied=True),
                                     {"an_unknown_reference_is_not_evidence_of_absence"}),
    "never_answers": (lambda w: ReferenceVerifier(w, never_answers=True),
                      {"answers_applied_for_its_own_lease", "answers_not_applied_for_its_own_lease",
                       "answers_not_applied_once_the_handler_deadline_has_passed"}),
}
