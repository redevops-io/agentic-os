"""The one door for connector writes that move money: authority first, sent once, outcome kept until reconciled.

A ``GovernedEnvelope`` is a carrier anyone can construct, and the connector adapters check only that one is present. So until now every
generic path that held a live adapter (a test mission, the acceptance run, a gateway handler, an experiment) could send a refund under an
envelope it made itself, with no authority decision and no record that survives a restart: the class of bypass found in the Stripe adapter
review. This module closes it for money-moving capabilities:

* :func:`guard_adapter` wraps an adapter. Reads pass. A write of a **money-moving** capability (connector tier 4 or more, or a name in the
  money set, or a write the capability table does not know) is refused, and the refusal reported, unless it carries a :class:`DoorEnvelope`
  that THIS door issued for exactly that provider, capability and request, unused. An operation neither the adapter nor the table offers is
  refused as unsupported. Other writes (tier 2-3: CRM notes, invoice drafts, messages) are unchanged in this version.
* :class:`ConnectorWriteDoor` is the only issuer. ``reserve`` asks the kernel's authority (``AuthorityGuard.authorize`` with ``once`` = the
  action's durable key: the same envelope, ledger and rules the gateway and the Mission Runtime use) and returns the reservation;
  ``execute`` re-checks that authority, dispatches the reservation exactly once (``dispatch_once``), sends, and then settles it (executed),
  returns it (the provider refused it definitely: ``ok`` False with outcome ``not_applied``), or keeps it UNKNOWN (anything else: an
  exception, ``pending``, a missing outcome, ``ok`` disagreeing with the outcome; as in the financial-action contract, only an ``ok`` result
  whose outcome is ``applied`` is executed):
  an UNKNOWN action is never sent again until a person reconciles it with evidence (``mission.reconcile`` / ``reconcile_call``).

Every adapter the kernel builds (``AdapterRegistry.register``, ``live.default_adapter_factory``) and the acceptance refund leg are wrapped.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Dict, Mapping, Optional, Tuple

from .execution import GovernedEnvelope

_log = logging.getLogger("agentic_os.integrations.write_door")

#: connector tier at which a write moves money (connector_capabilities.yaml: billing.refund.execute is 4)
MONEY_TIER = 4
#: names that move money whatever a table says (= runtime_contracts.delegation.MONEY_MOVEMENT)
MONEY_PATTERNS: Tuple[str, ...] = ("billing.*", "payments.*", "*.refund*", "*.payout*", "*.transfer*", "*.charge.create*")
REFUSED = "write_not_authorized"
_IDENT = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
UNSUPPORTED = "unsupported_operation"


def action_key(mission_id: str, action_id: str) -> str:
    """The durable identity of one money action: the financial-action contract's derived key, a pure function of the mission and the
    approved action (never supplied by a caller, never the attempt, the lease or a time). Test vector: ``("m", "a")`` ->
    ``refund-5db0040dce527dd27c5198c163b43b2f79b2aac0``."""
    for name, value in (("mission_id", mission_id), ("action_id", action_id)):
        if not (isinstance(value, str) and _IDENT.match(value)):
            raise ValueError(f"{name}_required")
    return "refund-" + hashlib.sha256(json.dumps([mission_id, action_id], separators=(",", ":")).encode("utf-8")).hexdigest()[:40]


def inputs_sha256(request: Mapping[str, Any]) -> str:
    """What a reservation is bound to: the exact request (canonical JSON; a value JSON cannot hold makes the request unusable)."""
    return hashlib.sha256(json.dumps(dict(request), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                     allow_nan=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DoorEnvelope(GovernedEnvelope):
    """Issued only by :meth:`ConnectorWriteDoor.execute`, for one send. Constructing one does not make it valid: the guard accepts only a
    token the door registered for this provider, capability and request, and consumes it."""
    door_token: str = ""
    lease_id: str = ""


@dataclass(frozen=True)
class DoorRefusal:
    """The answer of a guarded adapter that did not send: shaped like a connector result (``ok``, ``error``, ``data``), never retryable."""
    error: str
    ok: bool = False
    provider_object_id: str = ""
    retryable: bool = False
    data: Mapping[str, Any] = field(default_factory=lambda: {"outcome": "not_applied", "refused_by": "connector_write_door"})


class _Issued:
    """Door envelopes issued and not yet used: token -> (provider, capability, inputs digest). In-process and single-use."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: Dict[str, Tuple[str, str, str]] = {}

    def issue(self, provider: str, capability: str, digest: str) -> str:
        token = secrets.token_hex(16)
        with self._lock:
            self._live[token] = (provider, capability, digest)
        return token

    def consume(self, token: str, provider: str, capability: str, digest: str) -> bool:
        with self._lock:
            held = self._live.pop(token, None)
        return held == (provider, capability, digest)

    def discard(self, token: str) -> None:
        with self._lock:
            self._live.pop(token, None)


_ISSUED = _Issued()


def _table_row(provider: str, capability: str):
    try:
        from .business.capabilities import connector_capability   # noqa: PLC0415
        return connector_capability(provider, capability)
    except Exception:  # noqa: BLE001 - a table that cannot be read classifies nothing as safe
        return None


def _declared(adapter: Any, capability: str) -> "Optional[bool]":
    """The adapter's own word: True = it declares a write, False = a read, None = it does not offer the capability (or cannot say)."""
    try:
        caps = adapter.capabilities()
    except Exception:  # noqa: BLE001
        return None
    for c in caps or ():
        if getattr(c, "name", None) == capability:
            return bool(getattr(c, "write", False))
    return None


def classify(adapter: Any, capability: str) -> str:
    """``read`` | ``write`` | ``money`` | ``unsupported`` for this adapter's provider."""
    provider = str(getattr(adapter, "provider", "") or "")
    declared = _declared(adapter, capability)
    row = _table_row(provider, capability)
    status = getattr(getattr(row, "status", None), "value", "")
    known = status in ("VERIFIED", "AVAILABLE_UNVERIFIED")
    if declared is None and not known:
        return UNSUPPORTED
    if status in ("UNSUPPORTED", "POLICY_BLOCKED") and declared is not False:
        return UNSUPPORTED                   # the table says the provider does not offer it (or its terms forbid it): never sent
    write = bool(declared) or bool(known and row.write)
    if not write:
        return "read"
    if any(fnmatchcase(capability, p) for p in MONEY_PATTERNS) or not known or int(getattr(row, "tier", 0) or 0) >= MONEY_TIER:
        return "money"                       # a write the table does not know is treated as money: fail closed
    return "write"


class GuardedAdapter:
    """An adapter whose money-moving writes go only through the door. Everything else is the wrapped adapter's."""

    __slots__ = ("_inner",)

    def __init__(self, inner: Any) -> None:
        object.__setattr__(self, "_inner", inner)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._inner, name, value)

    @property
    def inner(self) -> Any:
        return self._inner

    def execute(self, capability: str, request: Mapping[str, Any], envelope: Optional[object] = None) -> Any:
        kind = classify(self._inner, capability)
        provider = str(getattr(self._inner, "provider", "") or "")
        if kind == UNSUPPORTED:
            return _refuse(provider, capability, UNSUPPORTED, "neither the adapter nor the capability table offers this operation")
        if kind == "money":
            if type(envelope) is not DoorEnvelope:
                return _refuse(provider, capability, REFUSED, "a money-moving write goes only through the connector write door "
                                                              "(an authority reservation sent once); this envelope was not issued by it")
            try:
                digest = inputs_sha256(request)
            except (TypeError, ValueError):
                digest = ""
            if not digest or not _ISSUED.consume(envelope.door_token, provider, capability, digest):
                return _refuse(provider, capability, REFUSED, "this door envelope is used, or was issued for another request")
        return self._inner.execute(capability, request, envelope)


def guard_adapter(adapter: Any) -> Any:
    """Wrap once; ``None`` stays ``None``."""
    if adapter is None or isinstance(adapter, GuardedAdapter):
        return adapter
    return GuardedAdapter(adapter)


def _refuse(provider: str, capability: str, code: str, why: str) -> DoorRefusal:
    _log.warning("connector write refused, nothing sent: provider=%s capability=%s code=%s", provider, capability, code)
    return DoorRefusal(error=f"{code}: {why}")


@dataclass(frozen=True)
class DoorOutcome:
    """``executed`` (settled), ``not_executed`` (the provider refused it definitely; the reservation is returned), ``unknown`` (kept UNKNOWN:
    never resent until reconciled) or ``refused`` (nothing was sent)."""
    state: str
    lease_id: str
    reason: str = ""
    result: Any = None
    provider_object_id: str = ""


class ConnectorWriteDoor:
    """``guard`` is the kernel's :class:`~agentic_os.mission.authority.AuthorityGuard` (durable in production)."""

    def __init__(self, guard: Any) -> None:
        if guard is None:
            raise ValueError("the connector write door needs the authority guard")
        self.guard = guard

    def reserve(self, *, authority_key: str, tenant: str, provider: str, capability: str, request: Mapping[str, Any],
                mission_id: str, action_id: str, risk_tier: int = MONEY_TIER, approved: bool = False):
        """The authority decision for one money action, reserved under its durable key (:func:`action_key` of the mission and the
        approved action). Returns the ``Decision``; its ``lease_id`` is what :meth:`execute` takes. A second reservation of the same
        action is refused while the first is unresolved or after it executed (``outcome_unknown`` / ``already_executed``; a different
        request under the same action: ``idempotency_conflict``), however long ago and across restarts with the durable ledger.
        ``approved`` is a PERSON's approval of this exact action (never an agent's)."""
        from agentic_os.mission.authority import Action   # noqa: PLC0415
        idempotency_key = action_key(mission_id, action_id)
        digest = inputs_sha256(request)
        return self.guard.authorize(authority_key, tenant, Action(capability=capability, arguments=dict(request),
                                                                  risk_tier=max(int(risk_tier), MONEY_TIER), side_effecting=True),
                                    lease_meta={"kind": "connector", "provider": provider, "capability": capability,
                                                "inputs_sha256": digest, "request_fp": digest, "idempotency_key": idempotency_key,
                                                "mission_id": mission_id, "action_id": action_id, "approved": bool(approved)},
                                    once=idempotency_key, approved=approved)

    def execute(self, adapter: Any, capability: str, request: Mapping[str, Any], *, lease_id: str) -> DoorOutcome:
        from agentic_os.mission.authority import Action, Verdict   # noqa: PLC0415
        provider = str(getattr(adapter, "provider", "") or "")
        lease = self.guard.lease(lease_id) if lease_id else None
        meta = (lease or {}).get("meta") or {}
        try:
            digest = inputs_sha256(request)
        except (TypeError, ValueError):
            digest = ""
        if (lease is None or meta.get("kind") != "connector" or meta.get("provider") != provider or meta.get("capability") != capability
                or not digest or meta.get("inputs_sha256") != digest):
            return DoorOutcome("refused", lease_id, "no reservation of this exact action")
        if lease.get("state") != "reserved":
            return DoorOutcome("refused", lease_id, f"the reservation is {lease.get('state')}: it is never sent twice")
        now = self.guard.check(lease["key"], str(meta.get("tenant", "")), Action(capability=capability, arguments=dict(request),
                                                                                 risk_tier=int(meta.get("tier", MONEY_TIER)), side_effecting=True))
        approved_escalation = (meta.get("approved") is True and now.verdict is Verdict.ESCALATE
                               and now.rule in ("amount_over_limit", "tier_over_grant"))
        if now.verdict is not Verdict.ALLOW and not approved_escalation:
            self.guard.release(lease_id)               # nothing was sent: the authority lapsed since it was reserved
            return DoorOutcome("refused", lease_id, f"authority:{now.rule}")
        if not self.guard.dispatch_once(lease_id):
            return DoorOutcome("refused", lease_id, "the reservation was already used")
        self.guard.annotate(lease_id, dispatched_at=time.time())
        token = _ISSUED.issue(provider, capability, digest)
        envelope = DoorEnvelope(intent_hash=f"lease:{lease_id}", capability=capability, provider=provider, tier=int(meta.get("tier", MONEY_TIER)),
                                door_token=token, lease_id=lease_id)
        try:
            res = guard_adapter(adapter).execute(capability, dict(request), envelope)
        except Exception as exc:  # noqa: BLE001 - it may have left: never "failed"
            _ISSUED.discard(token)
            self.guard.unknown(lease_id)
            self.guard.annotate(lease_id, outcome="unknown", reason=f"adapter raised {type(exc).__name__}")
            return DoorOutcome("unknown", lease_id, f"adapter raised {type(exc).__name__}")
        _ISSUED.discard(token)
        ref = str(getattr(res, "provider_object_id", "") or "")
        data = dict(getattr(res, "data", {}) or {})
        outcome = str(data.get("outcome", "") or "")
        if getattr(res, "ok", False) is True and outcome == "applied":     # the financial-action contract: only an explicit "applied"
            self.guard.settle(lease_id)
            self.guard.annotate(lease_id, outcome="executed", provider_ref=ref or None)
            return DoorOutcome("executed", lease_id, "", res, ref)
        if getattr(res, "ok", None) is False and outcome == "not_applied" and not data.get("outcome_unknown"):
            self.guard.reconcile(lease_id, executed=False)  # the provider said definitely not: may be tried again under a NEW decision
            self.guard.annotate(lease_id, outcome="not_executed", reason=str(getattr(res, "error", ""))[:300])
            return DoorOutcome("not_executed", lease_id, str(getattr(res, "error", ""))[:300], res, ref)
        self.guard.unknown(lease_id)          # pending, unknown, a missing or disagreeing outcome, a timeout: kept until reconciled
        self.guard.annotate(lease_id, outcome=outcome or "unknown", provider_ref=ref or None, reason=str(getattr(res, "error", ""))[:300])
        return DoorOutcome("unknown", lease_id, outcome or "unclassified", res, ref)
