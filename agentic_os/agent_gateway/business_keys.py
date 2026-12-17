"""Durable duplicate prevention by business key: the same business action is sent once, whoever asks.

The gateway's idempotency key stops ONE caller repeating ONE call. It does not stop a second caller (another agent, the same customer through
another channel, another mission) submitting the same business action under its own key. A capability that declares ``business_key`` (the
argument names that identify the action, e.g. a claim's ``order_id``, ``claim_type`` and ``line_ids``) is therefore also reserved under
the TENANT, in the kernel's authority ledger, with the kernel's durable action identity::

    action_id("business:<tenant>", capability, business_digest(capability, arguments, names))

No second identity scheme: it is the same function, ledger and lease lifecycle as every keyed gateway call and the connector write door,
so it survives restarts and is shared by every process on the ledger file.

Lifecycle of a business lease:

* reserved when the call passes authority, schema, budget and approval, and dispatched with it (single use);
* nothing sent (refused before dispatch, a seam fault before the handler) -> returned;
* the handler ran and answered (ok, or parked for approval) -> it stays DISPATCHED: the business action is open, and an exact replay of
  it from any caller is refused ``duplicate_action`` (a public code, no details);
* the handler raised or failed after it was sent -> UNKNOWN: refused the same way until resolved;
* :meth:`BusinessKeys.resolve` ends it: a terminal non-paid outcome (``denied``, ``withdrawn``, ``needs_more_evidence``) returns it, so the
  same business action may be submitted again; ``paid`` settles it for good. Only a tenant PERSON's verified decision or the owning
  workflow's verified decision seal may resolve it; never an agent, never the customer's agent.

Division of duties (retail claims): the kernel refuses an EXACT replay of a business key. Partial overlap between different keys (lines
{1,2}, then {2,3}) is the workflow's per-line ledger's to catch; the kernel does not know what a line is.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any, Callable, Mapping, Optional, Tuple

from .principals import is_agent_principal

_log = logging.getLogger("agentic_os.agent_gateway.business_keys")

DUPLICATE = "duplicate_action"
#: terminal outcomes that return the business lease (the action may be submitted again), and the one that settles it
RELEASING = frozenset({"denied", "withdrawn", "needs_more_evidence"})
SETTLING = frozenset({"paid"})
#: a business lease reserved and never dispatched (its process stopped in between) is reclaimable after this long
UNSENT_S = 60.0


class BusinessKeyError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


def _canonical(value: Any) -> Any:
    """A business-key value in canonical form: a list or tuple is a SET of plain identifiers (sorted, duplicates refused); a scalar is
    a string, an int or a bool. Anything else is refused: it cannot be compared reliably."""
    if isinstance(value, bool) or isinstance(value, int):
        return value
    if isinstance(value, str):
        if not value or value != value.strip():
            raise BusinessKeyError("business_key_invalid", "an empty or padded value")
        return value
    if isinstance(value, (list, tuple)):
        items = [_canonical(v) for v in value]
        if not items or any(isinstance(v, list) for v in items):
            raise BusinessKeyError("business_key_invalid", "an empty or nested list")
        keyed = sorted(items, key=lambda v: (type(v).__name__, v))
        if len(set(json.dumps(v) for v in keyed)) != len(keyed):
            raise BusinessKeyError("business_key_invalid", "a repeated value in a list")
        return keyed
    raise BusinessKeyError("business_key_invalid", f"a value of type {type(value).__name__}")


def business_digest(capability: str, arguments: Mapping[str, Any], names: Tuple[str, ...]) -> str:
    """The digest of one business action: the capability and the named argument values, canonical. A missing name is refused."""
    if not names:
        raise BusinessKeyError("business_key_invalid", "no names")
    body = {}
    for name in names:
        if name not in arguments:
            raise BusinessKeyError("business_key_missing", name)
        body[name] = _canonical(arguments[name])
    raw = json.dumps([capability, body], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "bk-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def ledger_key(tenant: str) -> str:
    return f"business:{tenant}"


#: verifies a decision seal of the owning workflow: (seal, tenant, capability, digest, outcome) -> True only for a valid seal over exactly these
SealVerifier = Callable[[str, str, str, str, str], bool]
#: verifies that a principal id is a tenant PERSON who may decide for this tenant: (principal_id, tenant) -> bool
PersonVerifier = Callable[[str, str], bool]


class BusinessKeys:
    """``guard`` is the gateway's :class:`~agentic_os.mission.authority.AuthorityGuard` (its ledger is the durable one in production)."""

    def __init__(self, guard: Any, *, seal_verifier: Optional[SealVerifier] = None, person_verifier: Optional[PersonVerifier] = None,
                 clock: Callable[[], float] = time.time) -> None:
        if guard is None:
            raise ValueError("business keys need the authority guard")
        self.guard = guard
        self.seal_verifier = seal_verifier
        self.person_verifier = person_verifier
        self.clock = clock

    # ── the gateway's side ──
    def claim(self, tenant: str, capability: str, digest: str, *, request_id: str, subject: str) -> Tuple[str, Optional[dict]]:
        """Reserve this business action. Returns ``(lease_id, None)``, or ``("", held)`` when an earlier submission of it is open,
        unresolved or paid."""
        from agentic_os.mission.authority import Lease, action_id   # noqa: PLC0415
        key = ledger_key(tenant)
        act = action_id(key, capability, digest)
        meta = {"kind": "business", "capability": capability, "tenant": tenant, "business_digest": digest, "request_id": request_id,
                "subject": subject}
        ledger = self.guard.ledger
        now = self.clock()
        _, lease_id, held = ledger.reserve_attempt(act, key, {}, {}, None, now, meta)
        if (held is not None and held["state"] == Lease.RESERVED.value and now - held["updated"] >= UNSENT_S
                and ledger.lease_release(held["lease_id"])):
            _, lease_id, held = ledger.reserve_attempt(act, key, {}, {}, None, now, meta)
        if held is not None:
            return "", held
        return lease_id, None

    def dispatch(self, lease_id: str) -> bool:
        return self.guard.dispatch_once(lease_id)

    def give_back(self, lease_id: str, dispatched: bool) -> None:
        """Nothing was sent under it."""
        self.guard.reconcile(lease_id, executed=False) if dispatched else self.guard.release(lease_id)

    def unknown(self, lease_id: str) -> None:
        self.guard.unknown(lease_id)

    # ── the decision's side ──
    def resolve(self, *, tenant: str, capability: str, digest: str, outcome: str, decided_by: str, seal: str = "") -> str:
        """End an open business action with its terminal outcome. Returns the new lease state. ``decided_by`` is the principal id of the
        person who decided, or the workflow's id when ``seal`` is its verified decision seal. Refused (``BusinessKeyError``): an agent,
        an unverified person, a seal that does not verify, an outcome that is not terminal, no open action under this key."""
        from agentic_os.mission.authority import Lease, action_id   # noqa: PLC0415
        if outcome not in RELEASING | SETTLING:
            raise BusinessKeyError("outcome_not_terminal", outcome)
        if is_agent_principal(decided_by):
            raise BusinessKeyError("decider_is_agent", "an agent never resolves a business action")
        if seal:
            ok = self.seal_verifier is not None and _safe(self.seal_verifier, seal, tenant, capability, digest, outcome)
            if not ok:
                raise BusinessKeyError("seal_invalid")
        else:
            ok = self.person_verifier is not None and _safe(self.person_verifier, decided_by, tenant)
            if not ok:
                raise BusinessKeyError("decider_not_verified", "a tenant person's verified decision or a decision seal is required")
        key = ledger_key(tenant)
        act = action_id(key, capability, digest)
        open_states = (Lease.DISPATCHED.value, Lease.UNKNOWN.value)
        rows = [r for r in self.guard.ledger.leases_matching(key, None, kind="business", capability=capability, business_digest=digest)
                if r["state"] in open_states and str(r["lease_id"]).startswith(act)]
        if not rows:
            raise BusinessKeyError("no_open_action")
        lease_id = rows[-1]["lease_id"]
        executed = outcome in SETTLING
        if not self.guard.reconcile(lease_id, executed=executed):
            raise BusinessKeyError("no_open_action", "it changed state meanwhile")
        self.guard.annotate(lease_id, resolved=outcome, resolved_by=decided_by, resolved_with="seal" if seal else "person",
                            resolved_at=self.clock())
        _log.info("business action resolved: tenant=%s capability=%s outcome=%s", tenant, capability, outcome)
        return Lease.SETTLED.value if executed else Lease.RELEASED.value


def _safe(fn: Callable[..., bool], *args: Any) -> bool:
    try:
        return fn(*args) is True
    except Exception:  # noqa: BLE001 - a verifier that fails verifies nothing
        return False
