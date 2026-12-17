"""Financial actions: the kernel path for STRIPE REFUNDS.

Scope: Stripe refunds requested by the Integration-Plane test mission (:mod:`.execution`), the acceptance harness (:mod:`.acceptance`)
and the retail claims workflow go through THIS module; none of those calls the Stripe refund capability directly. Other money paths in the
repository do not go through it yet (for example the billing app's Lago refund credit notes). The contract this implements is
``CONTRACT_financial_actions.md`` (v3.2); its rules, in short:

* **Request.** :class:`RefundRequest` is built by the kernel. The idempotency key is DERIVED from ``(mission_id, action_id)`` (the same
  formula as the hardened connectors ``StripeAdapter`` and any other implementation sharing the store), never supplied. The amount is explicit (integer minor
  units) or the request says ``full_refund=True``; the currency is explicit; the target is the ORIGINAL charge, nothing else (a payment
  intent target is refused until it is resolved to its charge before the claim). Every refund names the sealed plan it executes (``plan_digest``) and the approval that allowed it
  (``approval_ref``). Anything missing or malformed is refused before any provider call.
* **Outcomes.** ``APPLIED``, ``NOT_APPLIED``, ``PENDING``, ``UNKNOWN``, ``FAILED``. ``PENDING`` and ``UNKNOWN`` are NOT terminal and are
  never retried by a caller: a pending refund is observed, an unknown one is reconciled (probe-then-retry) by the supervisor or an operator.
  ``retryable`` is False on every receipt.
* **Durable state.** One location per deployment (:func:`refund_pin_store_path`), created once and explicitly
  (:func:`initialise_refund_state`), holds the connectors adapter's pin store (exactly its registered ``SqlitePinStore``:
  :func:`shared_refund_pin_store`; the kernel refuses an adapter bound to any other store) and this module's action ledger
  (:class:`FinancialActionLedger`), which is the ONLY source of truth for an action after its claim. Every state change of an action
  (execute, observe, reconcile, operator resolution) happens under that action's lease in the ledger, by compare-and-set.
* **Authority.** A refund needs an approval record the injected :class:`ApprovalVerifier` confirms for exactly this refund, valid now
  (at most 30 days, checked at the claim, at send time and before any re-issue); one approval pays one action. Observe / reconcile / resolution need a trigger issued by the deployment's :class:`ReconciliationAuthority` (the
  supervisor, or a verified operator); there is no default.

Not verified: the reconciliation retry relies on Stripe replaying a same-key, same-body request inside its 24 hour key window. That has only
been exercised against fakes; :data:`OPEN_MONEY_SAFETY_GATES` names the Stripe test-mode check that must pass before any money-safety claim.
"""
from __future__ import annotations

import contextlib
import enum
import hashlib
import hmac
import json as _json
import math
import os
import re
import secrets as _secrets
import sqlite3
import stat
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Tuple
from urllib.request import pathname2url

from runtime_contracts.canonical import content_hash

from .business.receipts import VerificationState

REFUND_CAPABILITY = "billing.refund.execute"
REFUND_PROBE_CAPABILITY = "billing.refund.probe"
FINANCIAL_CAPABILITIES = frozenset({REFUND_CAPABILITY})
#: capabilities only the kernel's financial path may call (the probe mints a single-use token): never a plan step, never a generic call
KERNEL_ONLY_CAPABILITIES = frozenset({REFUND_PROBE_CAPABILITY})

#: providers whose refund path is hardened (derived key, durable pin store, probe). Everything else is refused.
HARDENED_REFUND_PROVIDERS = frozenset({"stripe"})
#: providers that offer a refund capability but are refused until their own hardening lands
UNHARDENED_REFUND_PROVIDERS: Mapping[str, str] = {
    "polar": "Polar refunds are refused until its refund hardening (derived idempotency key, durable pin store, probe) lands in redevops-connectors",
}

ENV_PIN_STORE = "AGENTIC_OS_REFUND_PIN_STORE"
ENV_AUTHORITY_DB = "AGENTIC_OS_AUTHORITY_DB"
PIN_STORE_FILENAME = "refund_pins.sqlite3"
#: the directory of its own that refund state gets beside the authority ledger (created 0700 by initialise_refund_state)
REFUND_STATE_DIRNAME = "refund_state"
LEDGER_SCHEMA_VERSION = 3
#: provider text kept in a receipt is truncated to this
MAX_ERROR_TEXT = 500

#: an action's lease (every state change holds it); longer than any one adapter call (its transport timeouts included)
LEASE_S = 300.0
#: the longest one refund call to the adapter may take: its requests (charge read, list by key, POST, read-back) each bounded by the
#: connectors transport's 30 s timeout. The lease must exceed it by LEASE_MARGIN_S (a lease is time-bound, not a fence: a send that is
#: still running when its lease expires, e.g. in a paused process, is covered only by the provider's same-key replay, an open gate)
ADAPTER_CALL_MAX_S = 120.0
LEASE_MARGIN_S = 60.0
#: a reconciliation retry is not sent within this many seconds of the last attempt (an absent list right after a send may be lag)
RETRY_MIN_AGE_S = 30.0
#: an operator may record NOT_APPLIED only this long after the last attempt (a request may still be in progress at the provider)
OPERATOR_NOT_APPLIED_MIN_AGE_S = 600.0
#: the kernel's own retry window, from the FIRST attempt (Stripe remembers a key 24 h; the connectors adapter also enforces 23 h)
KERNEL_RETRY_WINDOW_S = 23 * 3600.0

#: gates that must pass before anyone may claim this path is money-safe against the real provider (none has run: fakes only)
OPEN_MONEY_SAFETY_GATES: Tuple[str, ...] = (
    "stripe_test_mode_same_key_replay: a same-key, same-body refund POST after an applied-but-unanswered first POST is replayed by Stripe "
    "(no second refund), verified in Stripe TEST MODE; needs an owner-provided test-mode key",
)

_ID = re.compile(r"[A-Za-z0-9._:\-]{1,200}")
_REF = re.compile(r"[A-Za-z0-9._:\-]{8,200}")
_KEY = re.compile(r"refund-[0-9a-f]{40}")
_CHARGE = re.compile(r"(?:ch|py)_[A-Za-z0-9]{1,64}")
_PAYMENT_INTENT = re.compile(r"pi_[A-Za-z0-9]{1,64}")
_REFUND_ID = re.compile(r"re_[A-Za-z0-9]{1,64}")
_CURRENCY = re.compile(r"[A-Za-z]{3}")
MAX_AMOUNT = 10 ** 13
THREE_DECIMAL = frozenset({"bhd", "jod", "kwd", "omr", "tnd"})
REASONS = frozenset({"duplicate", "fraudulent", "requested_by_customer"})
MAX_GENERATION = 1000

#: business inputs a workflow may pass to :meth:`RefundRequest.from_inputs`; anything else is refused (claim identity travels in the mission
#: log, not in extra fields)
INPUT_FIELDS = frozenset({"amount", "full_refund", "currency", "charge", "payment_intent", "reason", "approval_ref", "plan_digest",
                          "generation", "supersedes"})


def refund_idempotency_key(mission_id: str, action_id: str) -> str:
    """``refund-`` + the first 40 hex characters of ``sha256`` over the compact JSON ``[mission_id, action_id]``. Byte-identical to
    ``redevops_connectors.providers.stripe_refund_core.refund_idempotency_key`` (pinned by a shared test vector:
    ``("m", "a") -> refund-5db0040dce527dd27c5198c163b43b2f79b2aac0``)."""
    for name, v in (("mission_id", mission_id), ("action_id", action_id)):
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{name} is required to derive a refund idempotency key")
    digest = hashlib.sha256(_json.dumps([mission_id, action_id], separators=(",", ":")).encode()).hexdigest()
    return f"refund-{digest[:40]}"


class FinancialActionRefused(ValueError):
    """The kernel refused before any provider call. ``reason`` is a machine-readable code (see the contract)."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail = reason, detail


def _is_int(v: Any) -> bool:
    return type(v) is int


# ── the request ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class RefundRequest:
    """A refund of the ORIGINAL payment, fully specified. Validated on construction (any construction path), so a hand-built request is held
    to the same rules as one from :func:`build_refund_request`."""

    mission_id: str
    action_id: str
    target_kind: str                 # "charge" | "payment_intent"
    target_id: str
    currency: str
    plan_digest: str                 # the sealed ActionPlan this refund executes
    approval_ref: str                # the approval that allowed it
    amount: Optional[int] = None     # integer minor units, or None with full_refund=True
    full_refund: bool = False
    reason: str = ""
    generation: int = 1              # 1 for a first action; superseding action: superseded generation + 1
    supersedes: str = ""             # the idempotency key of the NOT_APPLIED / FAILED action this one replaces
    provider: str = "stripe"

    def __post_init__(self) -> None:
        for name in ("mission_id", "action_id"):
            v = getattr(self, name)
            if not (isinstance(v, str) and _ID.fullmatch(v)):
                raise FinancialActionRefused(f"{name}_required", f"{name} is required (letters, digits and . _ : - only, at most 200 characters)")
        if self.target_kind == "charge":
            if not (isinstance(self.target_id, str) and _CHARGE.fullmatch(self.target_id)):
                raise FinancialActionRefused("invalid_charge_id", "charge must be a Stripe charge id (ch_... or py_...)")
        elif self.target_kind == "payment_intent":
            if not (isinstance(self.target_id, str) and _PAYMENT_INTENT.fullmatch(self.target_id)):
                raise FinancialActionRefused("invalid_payment_intent_id", "payment_intent must be a Stripe payment intent id (pi_...)")
        else:
            raise FinancialActionRefused("target_required", "the refund target is the original payment: a charge or a payment_intent")
        if not isinstance(self.full_refund, bool):
            raise FinancialActionRefused("invalid_full_refund", "full_refund must be True or False")
        if self.amount is not None and self.full_refund:
            raise FinancialActionRefused("amount_and_full_refund", "give an amount OR full_refund=True, not both")
        if self.amount is None and not self.full_refund:
            raise FinancialActionRefused("amount_required", "an explicit amount (integer minor units) or an explicit full_refund=True is required")
        if self.amount is not None and not (_is_int(self.amount) and 0 < self.amount <= MAX_AMOUNT):
            raise FinancialActionRefused("invalid_amount", f"amount must be a positive integer in minor units, at most {MAX_AMOUNT}")
        if not (isinstance(self.currency, str) and _CURRENCY.fullmatch(self.currency)):
            raise FinancialActionRefused("currency_required", "an explicit three-letter currency is required")
        if self.currency != self.currency.lower():
            object.__setattr__(self, "currency", self.currency.lower())
        if self.amount is not None and self.currency in THREE_DECIMAL and self.amount % 10:
            raise FinancialActionRefused("amount_not_valid_for_currency", f"{self.currency} is a three-decimal currency: a multiple of 10 is required")
        if not isinstance(self.reason, str) or (self.reason and self.reason not in REASONS):
            raise FinancialActionRefused("invalid_reason", f"reason must be '' or one of {sorted(REASONS)}")
        if not (isinstance(self.plan_digest, str) and _REF.fullmatch(self.plan_digest)):
            raise FinancialActionRefused("plan_digest_required", "the digest of the sealed plan this refund executes is required")
        if not (isinstance(self.approval_ref, str) and _REF.fullmatch(self.approval_ref)):
            raise FinancialActionRefused("approval_ref_required", "the reference of the approval that allowed this refund is required")
        if not (_is_int(self.generation) and 1 <= self.generation <= MAX_GENERATION):
            raise FinancialActionRefused("invalid_generation", "generation must be an integer from 1")
        if not isinstance(self.supersedes, str):
            raise FinancialActionRefused("invalid_supersedes", "supersedes is the idempotency key (refund-...) of the action this one replaces, or ''")
        if self.supersedes:
            if not _KEY.fullmatch(self.supersedes):
                raise FinancialActionRefused("invalid_supersedes", "supersedes is the idempotency key (refund-...) of the action this one replaces")
            if self.supersedes == self.idempotency_key:
                raise FinancialActionRefused("invalid_supersedes", "an action cannot supersede itself")
            if self.generation < 2:
                raise FinancialActionRefused("invalid_generation", "a superseding action has generation 2 or more")
        elif self.generation != 1:
            raise FinancialActionRefused("supersedes_required", "an action with generation above 1 must name the action it supersedes")
        if self.provider in UNHARDENED_REFUND_PROVIDERS:
            raise FinancialActionRefused("provider_not_hardened", UNHARDENED_REFUND_PROVIDERS[self.provider])
        if self.provider not in HARDENED_REFUND_PROVIDERS:
            raise FinancialActionRefused("provider_not_hardened", f"refunds through {self.provider!r} are not supported")

    @property
    def idempotency_key(self) -> str:
        return refund_idempotency_key(self.mission_id, self.action_id)

    @property
    def target(self) -> str:
        """The ledger's target identity: provider, kind and id of the original payment."""
        return f"{self.provider}:{self.target_kind}:{self.target_id}"

    def canonical_form(self) -> Dict[str, Any]:
        return {"mission_id": self.mission_id, "action_id": self.action_id, "idempotency_key": self.idempotency_key,
                "provider": self.provider, "target_kind": self.target_kind, "target_id": self.target_id,
                "amount": "full" if self.full_refund else self.amount, "currency": self.currency, "reason": self.reason,
                "plan_digest": self.plan_digest, "approval_ref": self.approval_ref, "generation": self.generation,
                "supersedes": self.supersedes}

    @property
    def digest(self) -> str:
        return content_hash(self.canonical_form())

    def to_adapter_request(self) -> Dict[str, Any]:
        """What the hardened adapter receives. Never a probe token (the kernel adds one only inside :meth:`FinancialActions.reconcile`)."""
        out: Dict[str, Any] = {"mission_id": self.mission_id, "action_id": self.action_id, "idempotency_key": self.idempotency_key,
                               self.target_kind: self.target_id, "currency": self.currency}
        if self.full_refund:
            out["full_refund"] = True
        else:
            out["amount"] = self.amount
        if self.reason:
            out["reason"] = self.reason
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {"mission_id": self.mission_id, "action_id": self.action_id, "target_kind": self.target_kind, "target_id": self.target_id,
                "currency": self.currency, "plan_digest": self.plan_digest, "approval_ref": self.approval_ref, "amount": self.amount,
                "full_refund": self.full_refund, "reason": self.reason, "generation": self.generation, "supersedes": self.supersedes,
                "provider": self.provider}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "RefundRequest":
        return cls(**{k: d[k] for k in ("mission_id", "action_id", "target_kind", "target_id", "currency", "plan_digest", "approval_ref",
                                        "amount", "full_refund", "reason", "generation", "supersedes", "provider") if k in d})

    @classmethod
    def from_inputs(cls, inputs: Mapping[str, Any], *, mission_id: str, action_id: str, provider: str = "stripe",
                    plan_digest: str = "", approval_ref: str = "") -> "RefundRequest":
        """Business inputs (amount | full_refund, currency, charge | payment_intent, reason, approval_ref, plan_digest, generation,
        supersedes) plus the identity the KERNEL supplies. An identity, key or probe token inside the inputs, or any unknown field, is
        refused. ``plan_digest`` / ``approval_ref`` given by the kernel win over (and must agree with) the inputs."""
        if not isinstance(inputs, Mapping):
            raise FinancialActionRefused("invalid_inputs", "the refund inputs must be a mapping")
        if "probe_token" in inputs:
            raise FinancialActionRefused("probe_token_kernel_only", "a probe token is issued and used only inside the kernel's reconciliation")
        for k in ("mission_id", "action_id", "idempotency_key"):
            if k in inputs:
                raise FinancialActionRefused("identity_supplied_by_caller", f"{k} is supplied by the kernel, not by the request")
        unknown = sorted(str(k) for k in inputs if k not in INPUT_FIELDS)
        if unknown:
            raise FinancialActionRefused("unknown_field", f"unknown refund input field(s): {', '.join(unknown)}")
        charge, pi = inputs.get("charge"), inputs.get("payment_intent")
        if charge not in (None, "") and pi not in (None, ""):
            raise FinancialActionRefused("target_ambiguous", "give a charge OR a payment_intent, not both")
        kind, target = ("charge", charge) if charge not in (None, "") else ("payment_intent", pi) if pi not in (None, "") else ("", "")
        for name, given in (("plan_digest", plan_digest), ("approval_ref", approval_ref)):
            if given and inputs.get(name) not in (None, "", given):
                raise FinancialActionRefused(f"{name}_mismatch", f"the inputs name another {name} than the kernel's")
        return cls(mission_id=mission_id, action_id=action_id, target_kind=kind, target_id=target if isinstance(target, str) else "",
                   currency=inputs.get("currency"), plan_digest=plan_digest or inputs.get("plan_digest", ""),
                   approval_ref=approval_ref or inputs.get("approval_ref", ""), amount=inputs.get("amount"),
                   full_refund=inputs.get("full_refund", False), reason=_absent_as_empty(inputs.get("reason")),
                   generation=inputs.get("generation", 1), supersedes=_absent_as_empty(inputs.get("supersedes")), provider=provider)


def _absent_as_empty(v: Any) -> Any:
    """``None`` (absent) becomes ``""``; anything else is passed through as is and validated (0, False or [] are refused, not normalised)."""
    return "" if v is None else v


def build_refund_request(*, mission_id: str, action_id: str, currency: str, plan_digest: str, approval_ref: str,
                         amount: Optional[int] = None, full_refund: bool = False, charge: str = "", payment_intent: str = "",
                         reason: str = "", generation: int = 1, supersedes: str = "", provider: str = "stripe") -> RefundRequest:
    """Build a :class:`RefundRequest`. Raises :class:`FinancialActionRefused` (nothing is sent)."""
    if charge and payment_intent:
        raise FinancialActionRefused("target_ambiguous", "give a charge OR a payment_intent, not both")
    kind, target = ("charge", charge) if charge else ("payment_intent", payment_intent) if payment_intent else ("", "")
    return RefundRequest(mission_id=mission_id, action_id=action_id, target_kind=kind, target_id=target, currency=currency,
                         plan_digest=plan_digest, approval_ref=approval_ref, amount=amount, full_refund=full_refund, reason=reason,
                         generation=generation, supersedes=supersedes, provider=provider)


# ── outcome and receipt ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class FinancialOutcome(str, enum.Enum):
    APPLIED = "applied"            # the provider holds a SUCCEEDED refund for this key and this request
    NOT_APPLIED = "not_applied"    # nothing was sent, or the provider definitively rejected the first attempt
    PENDING = "pending"            # a refund EXISTS and is not settled: observe it, never send another
    UNKNOWN = "unknown"            # a request may have reached the provider: reconcile it, never re-send blindly
    FAILED = "failed"              # a refund exists and the provider reports it failed / canceled: a person decides

    @property
    def terminal(self) -> bool:
        return self not in (FinancialOutcome.PENDING, FinancialOutcome.UNKNOWN)

    @property
    def keeps_reservation(self) -> bool:
        """APPLIED, PENDING and UNKNOWN keep the amount reserved; NOT_APPLIED and FAILED release it."""
        return self in (FinancialOutcome.APPLIED, FinancialOutcome.PENDING, FinancialOutcome.UNKNOWN)


_NEEDS = {FinancialOutcome.APPLIED: "nothing", FinancialOutcome.NOT_APPLIED: "decision", FinancialOutcome.FAILED: "person",
          FinancialOutcome.PENDING: "observe", FinancialOutcome.UNKNOWN: "reconcile"}

#: who established the outcome
RESOLVED_BY = ("kernel", "provider", "probe", "probe_retry", "operator", "ledger")


@dataclass(frozen=True)
class FinancialReceipt:
    """What the kernel knows about one financial action. ``retryable`` is always False: no outcome licenses a caller to re-send."""

    request: Optional[RefundRequest]
    outcome: FinancialOutcome
    reason: str
    provider: str = ""
    capability: str = REFUND_CAPABILITY
    provider_outcome: str = ""           # the adapter's raw data["outcome"], verbatim
    provider_object_id: str = ""         # the refund id whenever one exists, for every outcome
    refund_status: str = ""
    amount: Optional[int] = None
    currency: str = ""
    charge: str = ""                     # the charge the refund belongs to (after payment-intent resolution), when the provider says
    verification: VerificationState = VerificationState.NOT_APPLICABLE
    resolved_by: str = "provider"
    error: str = ""
    resolution: Mapping[str, Any] = field(default_factory=dict)   # operator resolutions: actor, evidence, probe

    @property
    def terminal(self) -> bool:
        return self.outcome.terminal

    @property
    def retryable(self) -> bool:
        return False

    @property
    def needs(self) -> str:
        return _NEEDS[self.outcome]

    @property
    def request_digest(self) -> str:
        return self.request.digest if self.request is not None else ""

    @property
    def idempotency_key(self) -> str:
        return self.request.idempotency_key if self.request is not None else ""

    def to_dict(self) -> Dict[str, Any]:
        r = self.request
        return {"outcome": self.outcome.value, "reason": self.reason, "terminal": self.terminal, "retryable": False, "needs": self.needs,
                "provider": self.provider, "capability": self.capability, "provider_outcome": self.provider_outcome,
                "provider_object_id": self.provider_object_id, "refund_status": self.refund_status, "amount": self.amount,
                "currency": self.currency, "charge": self.charge, "verification": self.verification.value, "resolved_by": self.resolved_by, "error": self.error,
                "resolution": dict(self.resolution), "request": r.to_dict() if r is not None else None,
                "request_digest": self.request_digest, "idempotency_key": self.idempotency_key,
                "mission_id": r.mission_id if r else "", "action_id": r.action_id if r else "",
                "plan_digest": r.plan_digest if r else "", "approval_ref": r.approval_ref if r else ""}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "FinancialReceipt":
        req = RefundRequest.from_dict(d["request"]) if d.get("request") else None
        return cls(request=req, outcome=FinancialOutcome(d["outcome"]), reason=str(d.get("reason", "")), provider=str(d.get("provider", "")),
                   capability=str(d.get("capability", REFUND_CAPABILITY)), provider_outcome=str(d.get("provider_outcome", "")),
                   provider_object_id=str(d.get("provider_object_id", "")), refund_status=str(d.get("refund_status") or ""),
                   amount=d.get("amount"), currency=str(d.get("currency") or ""), charge=str(d.get("charge") or ""), verification=VerificationState(d.get("verification", "n/a")),
                   resolved_by=str(d.get("resolved_by", "provider")), error=str(d.get("error", "")), resolution=dict(d.get("resolution") or {}))

    def to_action_receipt(self, *, decision_id: str = "", artifact_id: str = ""):
        """The canonical ``ActionReceipt`` (SUCCEEDED | FAILED | HELD) with the outcome kept and ``external_id`` = the refund id."""
        from .business.receipts import to_action_receipt  # noqa: PLC0415
        receipt, _ = to_action_receipt(capability=self.capability, provider=self.provider, ok=self.outcome is FinancialOutcome.APPLIED,
                                       provider_object_id=self.provider_object_id, outcome=self.outcome.value,
                                       verification=self.verification, decision_id=decision_id, artifact_id=artifact_id,
                                       error=self.error or (f"{self.outcome.value}: {self.reason}" if self.outcome is not FinancialOutcome.APPLIED else ""))
        return receipt


#: kernel refusals that mean "wait, then run this same action again" (another action on the payment, or another step on this action, is
#: still running), not "no": the node waits, nothing is reserved by it. Only a NOT_APPLIED the KERNEL produced (``resolved_by="kernel"``)
#: with one of these reasons means "queue"; the kernel never passes an adapter's NOT_APPLIED through with a reason outside
#: :data:`DEFINITE_NOT_APPLIED` (it becomes UNKNOWN). ``attempt_in_flight`` / ``attempt_interrupted`` are NOT wait reasons: they are
#: only ever UNKNOWN (hold), for this action's own claimed and unanswered attempt.
WAIT_REASONS = frozenset({"target_has_unresolved_action", "action_busy"})


def mission_disposition(receipt: FinancialReceipt) -> Dict[str, Any]:
    """How Mission Runtime records this receipt (contract section 5), in the runtime's own values (``MissionState`` / ``Lease``). Pure:
    the runtime's operator dispatch applies it. An APPLIED refund whose read-back did not verify is held for reconciliation (kind
    ``verify``), not settled."""
    o = receipt.outcome
    waiting = "waiting_reconciliation"            # MissionState.WAITING_RECONCILIATION.value
    if o is FinancialOutcome.APPLIED and receipt.verification is VerificationState.VERIFIED:
        return {"event": "NodeSucceeded", "mission_state": None, "lease": "settled", "reconciliation": None}
    if o is FinancialOutcome.NOT_APPLIED and receipt.resolved_by == "kernel" and receipt.reason in WAIT_REASONS:
        return {"event": "NodeWaiting", "mission_state": None, "lease": "released", "reconciliation": None, "flag": "wait"}
    if o is FinancialOutcome.NOT_APPLIED:
        return {"event": "NodeFailed", "mission_state": None, "lease": "released", "reconciliation": None}
    if o is FinancialOutcome.FAILED:
        return {"event": "NodeFailed", "mission_state": None, "lease": "released", "reconciliation": None, "flag": "person_decides"}
    kind = "verify" if o is FinancialOutcome.APPLIED else receipt.needs
    return {"event": "ReconciliationRequired", "mission_state": waiting, "lease": "unknown",
            "reconciliation": {"kind": kind, "idempotency_key": receipt.idempotency_key, "outcome": o.value,
                               "reason": receipt.reason, "provider_object_id": receipt.provider_object_id}}


# ── the durable location: pin store + action ledger ─────────────────────────────────────────────────────────────────────────────────────
def refund_pin_store_path(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The ONE refund state file of this deployment: ``$AGENTIC_OS_REFUND_PIN_STORE`` (absolute; its directory must be the refund state's
    own, 0700), else ``refund_state/refund_pins.sqlite3`` in a directory of its own beside the durable authority ledger
    (``$AGENTIC_OS_AUTHORITY_DB``), else ``None`` (refunds are then refused; there is no temporary default)."""
    e = os.environ if env is None else env
    p = (e.get(ENV_PIN_STORE) or "").strip()
    if p:
        if not os.path.isabs(p):
            raise FinancialActionRefused("refund_pin_store_unconfigured", f"${ENV_PIN_STORE} must be an absolute path")
        return p
    a = (e.get(ENV_AUTHORITY_DB) or "").strip()
    if a and os.path.isabs(a):
        return os.path.join(os.path.dirname(a), REFUND_STATE_DIRNAME, PIN_STORE_FILENAME)
    return None


def _secure(real: str) -> None:
    """The state file and its directory must be this user's and closed to everyone else (no group / other bits: directory 0700, file
    0600). Anything else is refused (``refund_state_insecure``). Nothing here ever changes a mode or an owner: refund state lives in a
    directory of its own, which :func:`initialise_refund_state` creates 0700; an existing shared directory is refused, never altered."""
    for p in (os.path.dirname(real), real):
        _check_private(p)


def _check_private(p: str) -> None:
    """``p`` is this user's and has no group / other bits; otherwise ``refund_state_insecure``. Never changes anything."""
    uid = os.getuid() if hasattr(os, "getuid") else None
    st = os.stat(p)
    if uid is not None and st.st_uid != uid:
        raise FinancialActionRefused("refund_state_insecure", f"{p} is owned by another user")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise FinancialActionRefused("refund_state_insecure",
                                     f"{p} is open to other users (mode {stat.S_IMODE(st.st_mode):o}): refund state needs a directory of its "
                                     "own (0700) and a 0600 file; give it a new directory (it is never changed here)")


def _existing(path: str) -> str:
    """The real path of an INITIALISED refund state file (permissions checked and tightened). A missing file is refused: refund state is
    created once, explicitly (:func:`initialise_refund_state`), never re-created behind a lost volume, an unmounted path or a changed
    variable (which would look like a first run: every earlier attempt forgotten)."""
    real = os.path.realpath(path)
    if not os.path.isfile(real):
        raise FinancialActionRefused("refund_state_missing",
                                     f"the refund state file {real} does not exist: create it once with initialise_refund_state() "
                                     "(a deployment step); it is never re-created automatically")
    _secure(real)
    return real


def initialise_refund_state(env: Optional[Mapping[str, str]] = None, *, path: str = "") -> str:
    """Create the deployment's refund state file (directory 0700, file 0600, both tables, a state id). Idempotent on an existing, initialised
    file. The ONLY place that creates refund state. Returns the real path."""
    path = path or refund_pin_store_path(env) or ""
    if not path:
        raise FinancialActionRefused("refund_pin_store_unconfigured",
                                     f"no refund state location: set ${ENV_PIN_STORE} or ${ENV_AUTHORITY_DB} (refunds are refused without one)")
    with _LOCK:
        d = os.path.dirname(os.path.abspath(path))
        missing = []
        while d and not os.path.isdir(d):
            missing.append(d)
            d = os.path.dirname(d)
        for p in reversed(missing):
            try:
                os.mkdir(p, 0o700)              # only directories created here, 0700; an existing one is never changed
            except FileExistsError:             # another process of the same deployment step created it first: checked below
                pass
        rdir = os.path.realpath(os.path.dirname(os.path.abspath(path)))
        _check_private(rdir)                    # the directory is checked BEFORE anything is created in it: no stray file in a shared one
        cand = os.path.join(rdir, os.path.basename(path))
        created = False
        try:                                    # never through a link: a dangling link's target is never created
            os.close(os.open(cand, os.O_CREAT | os.O_RDWR | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600))
            created = True
        except FileExistsError:
            pass
        real = os.path.realpath(cand)
        if not os.path.isfile(real):
            raise FinancialActionRefused("refund_state_insecure",
                                         f"{cand} exists and is not a regular file (a dangling link, a directory or a device): refund state is never "
                                         "created through it")
        _secure(real)
        if not created and os.path.getsize(real) > 0 and not _is_refund_state(real):
            raise FinancialActionRefused("refund_state_foreign",
                                         f"{real} exists and is not refund state: refusing to add refund tables to another file")
        FinancialActionLedger._create_schema(real)
        if hardened_stripe_available():
            from redevops_connectors.providers.stripe_refund_pins import SqlitePinStore  # noqa: PLC0415
            SqlitePinStore(real)                                       # its table, in the same file
        return real


def _is_refund_state(real: str) -> bool:
    try:
        with contextlib.closing(sqlite3.connect(f"file:{pathname2url(real)}?mode=ro", uri=True, timeout=30)) as c:
            return c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'refund_state_meta'").fetchone() is not None
    except sqlite3.Error:
        return False


_STORES: Dict[str, Any] = {}
_LEDGERS: Dict[str, "FinancialActionLedger"] = {}
_LOCK = threading.RLock()


def hardened_stripe_available() -> bool:
    """Is the installed connectors package one whose Stripe refund path is hardened (pin store, probe)?"""
    try:
        from redevops_connectors.providers import stripe_refund_pins  # noqa: F401, PLC0415
    except ImportError:
        return False
    return True


def shared_refund_pin_store(env: Optional[Mapping[str, str]] = None, *, path: str = "") -> Any:
    """The process-wide pin store for this deployment's location: EXACTLY ``redevops_connectors``'s ``SqlitePinStore`` (its registered
    durable class), one object per real path. Every Stripe adapter the kernel builds gets this object. The file must exist (initialised)."""
    path = path or refund_pin_store_path(env) or ""
    if not path:
        raise FinancialActionRefused("refund_pin_store_unconfigured",
                                     f"no refund state location: set ${ENV_PIN_STORE} or ${ENV_AUTHORITY_DB} (refunds are refused without one)")
    try:
        from redevops_connectors.providers.stripe_refund_pins import SqlitePinStore  # noqa: PLC0415
    except ImportError:
        raise FinancialActionRefused("refund_adapter_not_hardened",
                                     "the installed redevops-connectors has no durable refund pin store (a release with the Stripe refund hardening is required)") from None
    with _LOCK:
        real = _existing(path)
        s = _STORES.get(real)
        if s is None:
            s = SqlitePinStore(real)
            _STORES[real] = s
        return s


def shared_action_ledger(env: Optional[Mapping[str, str]] = None, *, path: str = "") -> "FinancialActionLedger":
    """The process-wide :class:`FinancialActionLedger` at the same location as the pin store (the file must exist, initialised)."""
    path = path or refund_pin_store_path(env) or ""
    if not path:
        raise FinancialActionRefused("refund_pin_store_unconfigured",
                                     f"no refund state location: set ${ENV_PIN_STORE} or ${ENV_AUTHORITY_DB} (refunds are refused without one)")
    with _LOCK:
        real = _existing(path)
        led = _LEDGERS.get(real)
        if led is None:
            led = FinancialActionLedger(real)
            _LEDGERS[real] = led
        return led


_TWINS: "weakref.WeakKeyDictionary[Any, Callable[[], Any]]" = weakref.WeakKeyDictionary()


def _register_refund_twin(adapter: Any, factory: Callable[[], Any]) -> None:
    """(live.py) ``adapter`` is a registry adapter built WITHOUT the refund pin store, so a raw refund through it is refused by the adapter.
    ``factory`` builds the armed twin (same transport, credential, the shared store) that only :class:`FinancialActions` uses."""
    _TWINS[adapter] = factory


def _refund_adapter_for(adapter: Any) -> Any:
    from .execution import RefundRefusingAdapter  # noqa: PLC0415
    if type(adapter) is RefundRefusingAdapter:     # the registry's wrapper: the kernel applies its own checks to the adapter inside it
        adapter = object.__getattribute__(adapter, "_inner")
    try:
        factory = _TWINS.get(adapter) if adapter is not None else None
    except TypeError:                     # an unhashable / non-weakref-able adapter was never registered
        factory = None
    if factory is None:
        return adapter
    try:
        return factory()
    except Exception:  # noqa: BLE001 - no armed twin: the raw adapter stays, and the kernel refuses it (not bound to the store)
        return adapter


def _adapter_pin_store(adapter: Any) -> Any:
    """The pin store an adapter was built with. The connectors ``StripeAdapter`` keeps it as ``_pins`` (no public accessor yet)."""
    return getattr(adapter, "pin_store", None) or getattr(adapter, "_pins", None)


def adapter_bound_to(adapter: Any, ledger: "FinancialActionLedger") -> bool:
    """Does ``adapter`` write its pins to THIS ledger's file? Either it holds the process's shared store object for that path, or a store of
    the exact registered durable class opened on the same real path (another process, or after a restart). Anything else (its own file
    elsewhere, an in-memory or ephemeral store, none) is not bound."""
    store = _adapter_pin_store(adapter)
    if store is None:
        return False
    with _LOCK:
        if _STORES.get(ledger.path) is store:
            return True
    try:
        from redevops_connectors.providers.stripe_refund_pins import SqlitePinStore  # noqa: PLC0415
    except ImportError:
        return False
    own = getattr(store, "_path", None)
    return type(store) is SqlitePinStore and isinstance(own, str) and os.path.realpath(own) == ledger.path


_TERMINAL_STATES = ("applied", "not_applied", "failed")
_UNRESOLVED_STATES = ("reserved", "pending", "unknown")
_RELEASED = ("not_applied", "failed")
_LEDGER_COLUMNS = ("key", "mission_id", "action_id", "provider", "target", "request", "request_digest", "amount", "full_refund", "currency",
                   "plan_digest", "approval_ref", "approver", "approval_expires_at", "generation", "supersedes", "superseded_by", "state",
                   "receipt", "lease_owner",
                   "lease_until", "first_attempt_at", "attempt_at", "version", "reconcile_requested_at", "reconcile_requested_by", "created",
                   "updated")


def canonical_target(target: str) -> str:
    """The ledger's one spelling of a payment: ``stripe:charge:<ch_/py_ id>``. A payment-intent spelling is refused
    (``payment_intent_target_unsupported``) until the kernel resolves a payment intent to its charge BEFORE claiming: two spellings of one
    payment must never be two targets."""
    if not isinstance(target, str):
        raise FinancialActionRefused("invalid_target", "a target is provider:kind:id")
    parts = target.split(":")
    if len(parts) == 1 and _CHARGE.fullmatch(target):
        return f"stripe:charge:{target}"
    if len(parts) != 3:
        raise FinancialActionRefused("invalid_target", "a target is provider:kind:id")
    provider, kind, tid = parts
    if kind == "payment_intent":
        raise FinancialActionRefused("payment_intent_target_unsupported",
                                     "refund targets are charges: a payment intent is refused until it is resolved to its charge before the claim")
    if provider not in HARDENED_REFUND_PROVIDERS or kind != "charge" or not _CHARGE.fullmatch(tid):
        raise FinancialActionRefused("invalid_target", "a target is stripe:charge:<charge id>")
    return f"{provider}:{kind}:{tid}"


class FinancialActionLedger:
    """Which financial action holds which payment, durably (sqlite, its own table in the deployment's refund state file). It is the ONLY
    source of truth for an action after it is claimed: every later step (execute again, observe, reconcile, operator resolution) reads the
    action from here, never from a receipt a caller hands in.

    * a new action on a payment is refused while any other action on it is unresolved (``target_has_unresolved_action``);
    * one approval pays at most one action (``approval_already_used``);
    * an action whose earlier sibling ended NOT_APPLIED / FAILED (and is not yet superseded) must supersede it, with generation + 1, a NEW
      plan digest and a NEW approval (``supersedes_required`` / ``supersedes_invalid`` / ``supersedes_needs_new_plan``), once;
    * the same action with a different request is refused (``request_changed``);
    * APPLIED / PENDING / UNKNOWN (and a claimed, unanswered ``reserved``) keep their amount reserved, NOT_APPLIED / FAILED release it;
    * every state change of an action happens under that action's LEASE (``lease_owner`` / ``lease_until``), taken and given back by
      compare-and-set in ``BEGIN IMMEDIATE`` transactions: two steps can never act on one action at once (``action_busy``), and a step
      whose lease was taken over cannot write (its settle returns False);
    * a terminal action is closed: it is never written again.
    The file must have been initialised (:func:`initialise_refund_state`)."""

    def __init__(self, path: str) -> None:
        self.path = _existing(path)
        with contextlib.closing(self._ro()) as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(financial_actions)").fetchall()}
        if not cols:
            raise FinancialActionRefused("refund_state_uninitialised", f"{self.path} has no financial_actions table: initialise_refund_state() first")
        if set(_LEDGER_COLUMNS) - cols:
            raise FinancialActionRefused("refund_state_schema_mismatch", f"{self.path} has another financial_actions schema")

    @classmethod
    def create(cls, path: str) -> "FinancialActionLedger":
        """Initialise ``path`` (if needed) and open it: :func:`initialise_refund_state` then the ledger."""
        return cls(initialise_refund_state(path=path))

    @staticmethod
    def _create_schema(real: str) -> None:
        with contextlib.closing(sqlite3.connect(real, timeout=30, isolation_level=None)) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS financial_actions (
                key TEXT PRIMARY KEY, mission_id TEXT NOT NULL, action_id TEXT NOT NULL, provider TEXT NOT NULL, target TEXT NOT NULL,
                request TEXT NOT NULL, request_digest TEXT NOT NULL, amount INTEGER, full_refund INTEGER NOT NULL, currency TEXT NOT NULL,
                plan_digest TEXT NOT NULL, approval_ref TEXT NOT NULL UNIQUE, approver TEXT, approval_expires_at REAL, generation INTEGER NOT NULL,
                supersedes TEXT,
                superseded_by TEXT, state TEXT NOT NULL, receipt TEXT, lease_owner TEXT, lease_until REAL, first_attempt_at REAL,
                attempt_at REAL, version INTEGER NOT NULL, reconcile_requested_at REAL, reconcile_requested_by TEXT, created REAL NOT NULL,
                updated REAL NOT NULL)""")
            c.execute("CREATE INDEX IF NOT EXISTS financial_actions_target ON financial_actions (target)")
            c.execute("CREATE TABLE IF NOT EXISTS refund_state_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            c.execute("INSERT OR IGNORE INTO refund_state_meta (k, v) VALUES ('schema_version', ?)", (str(LEDGER_SCHEMA_VERSION),))
            c.execute("INSERT OR IGNORE INTO refund_state_meta (k, v) VALUES ('state_id', ?)", (uuid.uuid4().hex,))

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    def _ro(self) -> sqlite3.Connection:
        """A READ-ONLY connection (SQLite ``mode=ro``): reads take only a shared lock, can never write, and never create the file."""
        c = sqlite3.connect(f"file:{pathname2url(os.path.abspath(self.path))}?mode=ro", uri=True, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    def _tx(self, fn):
        with contextlib.closing(self._conn()) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                out = fn(c)
                c.execute("COMMIT")
                return out
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def state_id(self) -> str:
        with contextlib.closing(self._ro()) as c:
            r = c.execute("SELECT v FROM refund_state_meta WHERE k = 'state_id'").fetchone()
        return r["v"] if r else ""

    # -- reads (read-only connection) --
    def get(self, key: str) -> Optional[Dict[str, Any]]:
        with contextlib.closing(self._ro()) as c:
            r = c.execute("SELECT * FROM financial_actions WHERE key = ?", (key,)).fetchone()
        return dict(r) if r else None

    def on_target(self, target: str) -> List[Dict[str, Any]]:
        t = canonical_target(target)
        with contextlib.closing(self._ro()) as c:
            rows = c.execute("SELECT * FROM financial_actions WHERE target = ? ORDER BY created", (t,)).fetchall()
        return [dict(r) for r in rows]

    def reserved_on_target(self, target: str) -> Dict[str, Any]:
        """What the payment's actions keep reserved: the sum of explicit amounts, whether a full refund is held, the holding action keys.

        Read-only, cheap and authoritative: one indexed SELECT on a read-only connection over the durable ledger (shared lock only, no
        write, no side effect), reflecting every committed claim and outcome from any process. The target is canonicalised first (a
        payment-intent spelling is refused). A ``reserved`` row (claimed, not yet answered) counts: money may be on its way."""
        t = canonical_target(target)
        with contextlib.closing(self._ro()) as c:
            rows = c.execute("SELECT key, amount, full_refund FROM financial_actions WHERE target = ? AND state IN "
                             "('reserved', 'applied', 'pending', 'unknown') ORDER BY created", (t,)).fetchall()
        return {"amount": sum(int(r["amount"] or 0) for r in rows if not r["full_refund"]), "full_refund": any(bool(r["full_refund"]) for r in rows),
                "actions": [r["key"] for r in rows]}

    def awaiting_reconciliation(self, *, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """The supervisor's work queue: every PENDING / UNKNOWN action, and every ``reserved`` action whose lease has run out (a step that
        claimed it died or lost its lease after the send may have left: UNKNOWN by definition, ``queue_state="unknown"``)."""
        t = time.time() if now is None else now
        with contextlib.closing(self._ro()) as c:
            rows = c.execute("SELECT * FROM financial_actions WHERE state IN ('pending', 'unknown') OR (state = 'reserved' AND "
                             "(lease_until IS NULL OR lease_until <= ?)) ORDER BY updated", (t,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["queue_state"] = "unknown" if d["state"] == "reserved" else d["state"]
            out.append(d)
        return out

    # -- writes (BEGIN IMMEDIATE, compare-and-set) --
    def claim(self, req: RefundRequest, *, owner: str, now: float, lease_s: float, approver: str = "",
              approval_expires_at: Optional[float] = None) -> Tuple[str, Dict[str, Any]]:
        """``("claimed", row)`` for a new action now holding its payment, with ``owner`` holding its lease; ``("existing", row)`` for this
        same action (no lease taken). Raises :class:`FinancialActionRefused` for everything the rules above refuse."""
        key, target = req.idempotency_key, canonical_target(req.target)

        def run(c: sqlite3.Connection):
            row = c.execute("SELECT * FROM financial_actions WHERE key = ?", (key,)).fetchone()
            if row is not None:
                row = dict(row)
                if row["request_digest"] != req.digest:
                    raise FinancialActionRefused("request_changed", "this action is on record with a different request; a new refund needs a new approved action")
                return "existing", row
            used = c.execute("SELECT key FROM financial_actions WHERE approval_ref = ?", (req.approval_ref,)).fetchone()
            if used is not None:
                raise FinancialActionRefused("approval_already_used", f"approval {req.approval_ref} already authorised action {used['key']}: one approval pays at most one action")
            others = [dict(r) for r in c.execute("SELECT * FROM financial_actions WHERE target = ?", (target,)).fetchall()]
            busy = [o for o in others if o["state"] in _UNRESOLVED_STATES]
            if busy:
                raise FinancialActionRefused("target_has_unresolved_action",
                                             f"action {busy[0]['key']} on this payment is not resolved ({busy[0]['state']}); no other refund action may start until it is")
            open_failed = [o for o in others if o["state"] in _RELEASED and not o["superseded_by"]]
            if req.supersedes:
                sup = next((o for o in others if o["key"] == req.supersedes), None)
                if sup is None:
                    raise FinancialActionRefused("supersedes_invalid", "the superseded action is not on record for this payment")
                if sup["state"] not in _RELEASED:
                    raise FinancialActionRefused("supersedes_invalid", f"only a not_applied or failed action can be superseded (it is {sup['state']})")
                if sup["superseded_by"]:
                    raise FinancialActionRefused("supersedes_invalid", f"that action was already superseded by {sup['superseded_by']}")
                if req.generation != int(sup["generation"]) + 1:
                    raise FinancialActionRefused("supersedes_invalid", f"generation must be {int(sup['generation']) + 1}")
                if req.plan_digest == sup["plan_digest"]:
                    raise FinancialActionRefused("supersedes_needs_new_plan", "a superseding action executes a NEW approved plan (another plan_digest)")
                c.execute("UPDATE financial_actions SET superseded_by = ?, version = version + 1, updated = ? WHERE key = ? AND superseded_by IS NULL",
                          (key, now, sup["key"]))
            elif open_failed:
                raise FinancialActionRefused("supersedes_required",
                                             f"action {open_failed[0]['key']} on this payment ended {open_failed[0]['state']}: a new action must supersede it (new approved plan, new approval, generation + 1)")
            rec = {"key": key, "mission_id": req.mission_id, "action_id": req.action_id, "provider": req.provider, "target": target,
                   "request": _json.dumps(req.to_dict(), sort_keys=True), "request_digest": req.digest, "amount": req.amount,
                   "full_refund": int(req.full_refund), "currency": req.currency, "plan_digest": req.plan_digest, "approval_ref": req.approval_ref,
                   "approver": approver[:200] or None, "approval_expires_at": approval_expires_at, "generation": req.generation, "supersedes": req.supersedes or None, "superseded_by": None,
                   "state": "reserved", "receipt": None, "lease_owner": owner, "lease_until": now + lease_s, "first_attempt_at": now,
                   "attempt_at": now, "version": 1, "reconcile_requested_at": None, "reconcile_requested_by": None, "created": now, "updated": now}
            c.execute(f"INSERT INTO financial_actions ({', '.join(rec)}) VALUES ({', '.join('?' for _ in rec)})", tuple(rec.values()))
            return "claimed", rec

        try:
            return self._tx(run)
        except sqlite3.IntegrityError:
            raise FinancialActionRefused("approval_already_used", "this approval already authorised another action") from None

    def acquire(self, key: str, *, owner: str, now: float, lease_s: float) -> Dict[str, Any]:
        """Take the action's lease for one step. Returns the row (``row["terminal"]`` True and NO lease for a terminal action). Refuses
        ``action_not_on_record`` and ``action_busy`` (another step holds a live lease)."""
        def run(c: sqlite3.Connection):
            row = c.execute("SELECT * FROM financial_actions WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise FinancialActionRefused("action_not_on_record", "no financial action with this key is on record: only a claimed action can be observed, reconciled or resolved")
            row = dict(row)
            if row["state"] in _TERMINAL_STATES:
                return dict(row, terminal=True)
            if row["lease_owner"] and row["lease_owner"] != owner and (row["lease_until"] or 0) > now:
                raise FinancialActionRefused("action_busy", "another step is acting on this action right now (an attempt in flight, a reconciliation or a resolution)")
            cur = c.execute("UPDATE financial_actions SET lease_owner = ?, lease_until = ?, version = version + 1, updated = ? "
                            "WHERE key = ? AND version = ?", (owner, now + lease_s, now, key, row["version"]))
            if cur.rowcount != 1:
                raise FinancialActionRefused("action_busy", "the action changed while its lease was being taken")
            return dict(row, lease_owner=owner, lease_until=now + lease_s, version=row["version"] + 1, terminal=False)
        return self._tx(run)

    def mark_attempt(self, key: str, *, owner: str, now: float, lease_s: float) -> bool:
        """Record that a send starts now (and renew the lease), only while ``owner`` still holds the lease."""
        return bool(self._tx(lambda c: c.execute(
            "UPDATE financial_actions SET attempt_at = MAX(?, COALESCE(attempt_at, ?)), lease_until = ?, version = version + 1, updated = ? "
            "WHERE key = ? AND lease_owner = ? AND state IN ('reserved', 'pending', 'unknown')",
            (now, now, now + lease_s, now, key, owner)).rowcount))

    def settle(self, key: str, receipt: FinancialReceipt, *, owner: str, now: float, sent_at: Optional[float] = None) -> bool:
        """Write the action's outcome and give the lease back, only while ``owner`` holds it and the action is unresolved. False when the
        lease was lost (taken over) or the action is already terminal: nothing is written. ``sent_at`` (when a send's answer or exception
        came back) becomes the attempt time, so the minimum age before a retry counts from the END of a slow send, not its start. The
        attempt time never moves backwards (a clock stepped back cannot make an attempt look older than it is)."""
        return bool(self._tx(lambda c: c.execute(
            "UPDATE financial_actions SET state = ?, receipt = ?, attempt_at = MAX(COALESCE(?, attempt_at), COALESCE(attempt_at, ?)), "
            "lease_owner = NULL, lease_until = NULL, version = version + 1, updated = ? "
            "WHERE key = ? AND lease_owner = ? AND state IN ('reserved', 'pending', 'unknown')",
            (receipt.outcome.value, _json.dumps(receipt.to_dict(), default=str), sent_at, sent_at, now, key, owner)).rowcount))

    def release(self, key: str, *, owner: str, now: float) -> bool:
        """Give the lease back without changing the action."""
        return bool(self._tx(lambda c: c.execute(
            "UPDATE financial_actions SET lease_owner = NULL, lease_until = NULL, version = version + 1, updated = ? WHERE key = ? AND lease_owner = ?",
            (now, key, owner)).rowcount))

    def acquire_applied(self, key: str, *, owner: str, now: float, lease_s: float) -> Optional[Dict[str, Any]]:
        """Take the lease of an APPLIED action for a re-verification. ``None`` (no lease) when the action is not applied; refuses
        ``action_not_on_record`` and ``action_busy`` (another re-verification holds a live lease)."""
        def run(c: sqlite3.Connection):
            row = c.execute("SELECT * FROM financial_actions WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise FinancialActionRefused("action_not_on_record", "no financial action with this key is on record")
            row = dict(row)
            if row["state"] != "applied":
                return None
            if row["lease_owner"] and row["lease_owner"] != owner and (row["lease_until"] or 0) > now:
                raise FinancialActionRefused("action_busy", "another step is re-verifying this action right now")
            cur = c.execute("UPDATE financial_actions SET lease_owner = ?, lease_until = ?, version = version + 1, updated = ? "
                            "WHERE key = ? AND version = ?", (owner, now + lease_s, now, key, row["version"]))
            if cur.rowcount != 1:
                raise FinancialActionRefused("action_busy", "the action changed while its lease was being taken")
            return dict(row, lease_owner=owner, lease_until=now + lease_s, version=row["version"] + 1)
        return self._tx(run)

    def record_verification(self, key: str, receipt: FinancialReceipt, *, owner: str, now: float) -> bool:
        """Re-verification of an APPLIED action: replaces its receipt (and gives the lease back) only while ``owner`` holds the lease taken
        by :meth:`acquire_applied` and the action is APPLIED (the one write a terminal row accepts). A stale re-verification whose lease
        was taken over writes nothing."""
        if receipt.outcome is not FinancialOutcome.APPLIED:
            return False
        return bool(self._tx(lambda c: c.execute(
            "UPDATE financial_actions SET receipt = ?, lease_owner = NULL, lease_until = NULL, version = version + 1, updated = ? "
            "WHERE key = ? AND state = 'applied' AND lease_owner = ?",
            (_json.dumps(receipt.to_dict(), default=str), now, key, owner)).rowcount))

    def awaiting_verification(self) -> List[Dict[str, Any]]:
        """APPLIED actions whose read-back did not verify (HELD receipts): the supervisor re-verifies them."""
        with contextlib.closing(self._ro()) as c:
            rows = c.execute("SELECT * FROM financial_actions WHERE state = 'applied' ORDER BY updated").fetchall()
        out = []
        for r in rows:
            rc = _json.loads(r["receipt"]) if r["receipt"] else {}
            if rc.get("verification") != VerificationState.VERIFIED.value:
                out.append(dict(r))
        return out

    def request_reconciliation(self, key: str, *, requested_by: str, now: float) -> bool:
        return bool(self._tx(lambda c: c.execute(
            "UPDATE financial_actions SET reconcile_requested_at = ?, reconcile_requested_by = ?, updated = ? WHERE key = ? AND state IN ('reserved', 'pending', 'unknown')",
            (now, requested_by[:200], now, key)).rowcount))


# ── authority: who may observe, reconcile and resolve ───────────────────────────────────────────────────────────────────────────────────
class SupervisorCapability:
    """The reconciliation supervisor's capability. The Mission Runtime creates ONE, keeps it, and hands the same object to the
    :class:`ReconciliationAuthority` it builds the financial path with. The object IS the authority: it is recognised by identity, so a
    caller that was not handed it cannot produce one (constructing another gives a different object, which is refused). It cannot be
    copied or pickled."""

    __slots__ = ("name", "__weakref__")

    def __init__(self, name: str = "reconciliation-supervisor") -> None:
        self.name = name

    def __copy__(self) -> "SupervisorCapability":
        return self

    def __deepcopy__(self, memo: Any) -> "SupervisorCapability":
        return self

    def __reduce__(self):  # noqa: D105
        raise TypeError("a supervisor capability cannot be pickled")


@dataclass(frozen=True)
class Trigger:
    """The VERIFIED principal behind an observe / reconcile / resolution, as the kernel records it. Produced only by
    :meth:`ReconciliationAuthority.verify`; never accepted as input."""
    kind: str                         # "supervisor" | "operator"
    actor: str
    record: Mapping[str, Any] = field(default_factory=dict)


#: roles that may resolve a refund action by hand (with the person check: a signed-in human, never a token)
OPERATOR_ROLES = frozenset({"refund_operator", "admin"})


class ReconciliationAuthority:
    """Decides who may observe, reconcile and resolve. Accepts exactly two things:

    * the deployment's :class:`SupervisorCapability` object (identity check: only the Mission Runtime holds it);
    * an operator: an ``AuthenticatedPrincipal`` that the injected ``principals`` verifier (``mission.principal.PrincipalIssuer.verify``,
      the person-verifier port) confirms, that is a PERSON (``mission.principal.is_person``: an interactive sign-in, never a bearer token)
      and that holds a role in ``operator_roles``.
    Anything else (a string, a hand-built object, an unverified or token-authenticated principal, a principal without the role) is refused
    ``trigger_not_permitted``. There is no default."""

    def __init__(self, *, supervisor: Optional[SupervisorCapability] = None, principals: Any = None,
                 operator_roles: Any = OPERATOR_ROLES) -> None:
        if supervisor is not None and type(supervisor) is not SupervisorCapability:
            raise TypeError("supervisor must be a SupervisorCapability")
        self._supervisor = supervisor
        self._principals = principals
        self._roles = frozenset(operator_roles)

    def verify(self, by: Any) -> Trigger:
        if self._supervisor is not None and by is self._supervisor:
            return Trigger("supervisor", self._supervisor.name, {"kind": "supervisor", "name": self._supervisor.name})
        from agentic_os.mission.principal import is_person  # noqa: PLC0415
        p = _canonical_principal(by) if self._principals is not None else None
        if p is not None and _verified(self._principals, p) and is_person(p) and any(r in self._roles for r in p.roles):
            return Trigger("operator", p.id, p.record())                # only the canonical copy is verified and used
        raise FinancialActionRefused("trigger_not_permitted",
                                     "observe, reconcile and resolution run only for the Mission Runtime supervisor's capability or a verified, "
                                     "signed-in person with a refund operator role; anyone else may only ask (request_reconciliation)")


_PRINCIPAL_STR_FIELDS = ("id", "kind", "tenant", "method", "issuer", "proof")


def _canonical_principal(by: Any) -> Any:
    """A fresh ``AuthenticatedPrincipal`` built from ``by``'s fields when ``by`` is exactly that type and every field has an exact type
    (plain ``str`` fields, a ``tuple`` of plain ``str`` roles, a finite ``float`` ``issued_at``); otherwise ``None``. Each field is read
    once, so nothing (a subclass, a ``str`` subclass with its own comparison, an iterable that changes between reads) can show the verifier
    one value and the role check another."""
    from agentic_os.mission.principal import AuthenticatedPrincipal  # noqa: PLC0415
    if type(by) is not AuthenticatedPrincipal:
        return None
    try:
        vals = {f: object.__getattribute__(by, f) for f in _PRINCIPAL_STR_FIELDS + ("roles", "issued_at")}
    except AttributeError:
        return None
    if any(type(vals[f]) is not str for f in _PRINCIPAL_STR_FIELDS):
        return None
    roles, at = vals["roles"], vals["issued_at"]
    if type(roles) is not tuple or any(type(r) is not str for r in roles):
        return None
    if type(at) is not float or not math.isfinite(at):
        return None
    return AuthenticatedPrincipal(id=vals["id"], kind=vals["kind"], roles=tuple(roles), tenant=vals["tenant"], method=vals["method"],
                                  issuer=vals["issuer"], issued_at=at, proof=vals["proof"])


def _verified(principals: Any, p: Any) -> bool:
    try:
        return bool(principals.verify(p))
    except Exception:  # noqa: BLE001
        return False


# ── approvals: plan_digest / approval_ref checked against a real approval record ─────────────────────────────────────────────────────────
@dataclass(frozen=True)
class ApprovalGrant:
    """What an approval record says was approved. Every field must match the refund request (``approval_mismatch`` otherwise)."""
    approval_ref: str
    plan_digest: str
    mission_id: str
    target: str                       # canonical: stripe:charge:<id>
    currency: str
    approver: str
    amount: Optional[int] = None
    full_refund: bool = False
    action_id: str = ""               # optional: the plan's action identity, checked when given
    issued_at: Optional[float] = None   # the decision's validity (epoch seconds): REQUIRED, see :func:`check_approval_validity`
    expires_at: Optional[float] = None


class ApprovalVerifier(Protocol):
    """The port behind which the deployment's approval records live (retail: its sealed plan and the human approval of it). ``grant_for``
    returns the approved facts for ``request.approval_ref`` or raises :class:`FinancialActionRefused` (``approval_not_found``,
    ``approval_not_granted``, ``approval_expired``...)."""

    def grant_for(self, request: RefundRequest) -> ApprovalGrant: ...


class RecordApprovalVerifier:
    """An :class:`ApprovalVerifier` over a record lookup: ``lookup(approval_ref)`` returns the approval record (a mapping with ``decision``
    "approved", ``plan_digest``, ``mission_id``, ``target``, ``currency``, ``approver``, ``amount`` | ``full_refund``, optional ``action_id``)
    or None."""

    def __init__(self, lookup: Callable[[str], Optional[Mapping[str, Any]]]) -> None:
        self._lookup = lookup

    def grant_for(self, request: RefundRequest) -> ApprovalGrant:
        rec = self._lookup(request.approval_ref)
        if not isinstance(rec, Mapping):
            raise FinancialActionRefused("approval_not_found", f"no approval record {request.approval_ref}")
        if rec.get("decision") != "approved":
            raise FinancialActionRefused("approval_not_granted", f"approval {request.approval_ref} is not an approval (decision {rec.get('decision')!r})")
        return ApprovalGrant(approval_ref=str(rec.get("approval_ref") or request.approval_ref), plan_digest=str(rec.get("plan_digest") or ""),
                             mission_id=str(rec.get("mission_id") or ""), target=str(rec.get("target") or ""),
                             currency=str(rec.get("currency") or "").lower(), approver=str(rec.get("approver") or ""),
                             amount=rec.get("amount"), full_refund=rec.get("full_refund") is True, action_id=str(rec.get("action_id") or ""),
                             issued_at=rec.get("issued_at"), expires_at=rec.get("expires_at"))


def check_grant(request: RefundRequest, grant: Any) -> ApprovalGrant:
    """The approval must be exactly for this refund: same approval, plan, mission, payment, currency and amount (or full), a named approver."""
    if not isinstance(grant, ApprovalGrant):
        raise FinancialActionRefused("approval_not_found", "the approval verifier returned no grant")
    try:
        target = canonical_target(grant.target)
    except FinancialActionRefused:
        target = ""
    checks = (("approval_ref", grant.approval_ref == request.approval_ref), ("plan_digest", grant.plan_digest == request.plan_digest),
              ("mission_id", grant.mission_id == request.mission_id), ("target", target == request.target),
              ("currency", grant.currency == request.currency),
              ("amount", (grant.full_refund is True and request.full_refund) if request.full_refund
               else (grant.full_refund is not True and _is_int(grant.amount) and grant.amount == request.amount)),
              ("action_id", not grant.action_id or grant.action_id == request.action_id),
              ("approver", isinstance(grant.approver, str) and len(grant.approver.strip()) >= 2))
    bad = [n for n, ok in checks if not ok]
    if bad:
        raise FinancialActionRefused("approval_mismatch", f"the approval record does not authorise this refund ({', '.join(bad)})")
    return grant


#: the longest an approved refund decision stays valid (the owner's rule: a sealed refund decision is valid for 30 days, bounded by the policy
#: window; the verifier returns the decision's own ``expires_at``, which may be earlier)
MAX_APPROVAL_VALIDITY_S = 30 * 24 * 3600.0
#: tolerated clock difference between the approval issuer and this host when checking ``issued_at``
APPROVAL_CLOCK_SKEW_S = 300.0


def _epoch(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) <= 0:
        return None
    return float(v)


def check_approval_validity(grant: Any, now: float) -> float:
    """The approval must carry its validity and be valid NOW (the platform clock): ``issued_at`` <= now < ``expires_at``, with
    ``expires_at - issued_at`` at most :data:`MAX_APPROVAL_VALIDITY_S`. Returns ``expires_at``. Refuses ``approval_validity_missing``,
    ``approval_validity_invalid``, ``approval_not_yet_valid`` and ``approval_expired``."""
    issued, expires = _epoch(getattr(grant, "issued_at", None)), _epoch(getattr(grant, "expires_at", None))
    if issued is None or expires is None:
        raise FinancialActionRefused("approval_validity_missing", "the approval carries no issued_at / expires_at: its validity cannot be checked")
    if expires <= issued or expires - issued > MAX_APPROVAL_VALIDITY_S:
        raise FinancialActionRefused("approval_validity_invalid",
                                     f"the approval's validity must end after it is issued and within {int(MAX_APPROVAL_VALIDITY_S // 86400)} days of it")
    if now + APPROVAL_CLOCK_SKEW_S < issued:
        raise FinancialActionRefused("approval_not_yet_valid", "the approval is issued in the future")
    if now >= expires:
        raise FinancialActionRefused("approval_expired", "the approval expired: a refund needs a new approved decision")
    return expires


@dataclass(frozen=True)
class ReconciliationRequest:
    """The event an agent or the workflow raises to ask for reconciliation; the supervisor consumes it."""
    type: str
    idempotency_key: str
    mission_id: str
    action_id: str
    outcome: str
    reason: str
    provider_object_id: str
    requested_by: str
    at: float

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


_OUTCOMES = {o.value: o for o in FinancialOutcome}
_EVIDENCE_KINDS_FOR_NOT_APPLIED = ("provider_record", "provider_log", "bank_statement")

#: adapter NOT_APPLIED reasons that mean "nothing was sent and, as asked, it will not succeed": the action closes. Every other NOT_APPLIED
#: (a read or a credential that failed before the send, a store hiccup) is UNKNOWN: the action stays open (reserved) for reconciliation, so a
#: transient failure never burns an approval and never releases a reservation.
DEFINITE_NOT_APPLIED = frozenset({
    "rejected_by_provider", "amount_exceeds_remaining", "charge_mismatch", "amount_not_valid_for_currency", "charge_not_refundable",
    "charge_disputed", "fully_refunded", "currency_mismatch", "amount_and_full_refund", "amount_required", "currency_required",
    "idempotency_key_not_derived", "idempotency_key_required", "invalid_amount", "invalid_charge_id", "invalid_full_refund",
    "invalid_payment_intent_id", "invalid_reason", "target_ambiguous", "target_required",
})


def _num(v: Any) -> Optional[int]:
    return v if _is_int(v) else None


class FinancialActions:
    """The kernel's refund path over ONE adapter instance (the probe token of a reconciliation lives in that instance).

    Needs, injected: ``ledger`` (the deployment's :class:`FinancialActionLedger`), ``approvals`` (an :class:`ApprovalVerifier`) for
    :meth:`execute`, and ``authority`` (a :class:`ReconciliationAuthority`) for :meth:`observe` / :meth:`reconcile` /
    :meth:`resolve_by_operator`. Missing ones refuse, they never default."""

    def __init__(self, adapter: Any, *, ledger: Optional[FinancialActionLedger] = None, approvals: Optional[ApprovalVerifier] = None,
                 authority: Optional[ReconciliationAuthority] = None, provider: str = "",
                 on_event: Optional[Callable[[Dict[str, Any]], None]] = None, clock: Callable[[], float] = time.time,
                 lease_s: float = LEASE_S, retry_min_age_s: float = RETRY_MIN_AGE_S,
                 operator_min_age_s: float = OPERATOR_NOT_APPLIED_MIN_AGE_S) -> None:
        self._adapter = _refund_adapter_for(adapter)
        self.provider = provider or str(getattr(self._adapter, "provider", ""))
        self._ledger = ledger
        self._approvals = approvals
        self._authority = authority
        self._on_event = on_event or (lambda ev: None)
        self._clock = clock
        self._lease_s, self._retry_min_age_s, self._operator_min_age_s = float(lease_s), float(retry_min_age_s), float(operator_min_age_s)
        if not (math.isfinite(self._lease_s) and self._lease_s >= ADAPTER_CALL_MAX_S + LEASE_MARGIN_S):
            raise ValueError(f"lease_too_short: lease_s must be at least {ADAPTER_CALL_MAX_S + LEASE_MARGIN_S:.0f} s (the longest adapter call, "
                             f"{ADAPTER_CALL_MAX_S:.0f} s, plus a {LEASE_MARGIN_S:.0f} s margin), got {lease_s!r}")
        self._owner_base = f"{os.getpid()}:{uuid.uuid4().hex[:12]}"

    def _owner(self) -> str:
        return f"{self._owner_base}:{uuid.uuid4().hex[:8]}"

    # -- checks before any provider call --
    def _not_hardened(self) -> Optional[Tuple[str, str]]:
        if self.provider in UNHARDENED_REFUND_PROVIDERS:
            return "provider_not_hardened", UNHARDENED_REFUND_PROVIDERS[self.provider]
        if self.provider not in HARDENED_REFUND_PROVIDERS:
            return "provider_not_hardened", f"refunds through {self.provider!r} are not supported"
        try:
            caps = {getattr(c, "name", ""): c for c in (self._adapter.capabilities() or ())}
        except Exception:  # noqa: BLE001
            caps = {}
        ex, pr = caps.get(REFUND_CAPABILITY), caps.get(REFUND_PROBE_CAPABILITY)
        if ex is None or not getattr(ex, "write", False) or pr is None or getattr(pr, "write", True):
            return "refund_adapter_not_hardened", "the adapter does not offer the hardened refund path (execute + read-only probe)"
        return None

    def _unbound(self) -> Optional[Tuple[str, str]]:
        if self._ledger is None:
            return "refund_pin_store_unconfigured", "no financial action ledger: the deployment's refund state location is not configured"
        if not adapter_bound_to(self._adapter, self._ledger):
            return "refund_pin_store_mismatch", "the adapter does not write its pins to this deployment's refund state file"
        return None

    def _bad_envelope(self, envelope: Any) -> str:
        """'' for a governed envelope of THIS capability and provider; otherwise why not."""
        from .execution import GovernedEnvelope  # noqa: PLC0415
        if not isinstance(envelope, GovernedEnvelope):
            return "a GovernedEnvelope is required for a refund"
        if envelope.capability != REFUND_CAPABILITY or envelope.provider != self.provider:
            return f"the envelope is for {envelope.capability} via {envelope.provider}, not a refund via {self.provider}"
        return ""

    def _refused(self, req: Optional[RefundRequest], reason: str, detail: str) -> FinancialReceipt:
        return FinancialReceipt(request=req, outcome=FinancialOutcome.NOT_APPLIED, reason=reason, provider=self.provider,
                                resolved_by="kernel", error=f"refused: {reason}: {detail}")

    def _require_ledger(self) -> FinancialActionLedger:
        if self._ledger is None:
            raise FinancialActionRefused("refund_pin_store_unconfigured", "no financial action ledger: the deployment's refund state location is not configured")
        return self._ledger

    def _authorise(self, trigger: Any, *, operator_only: bool = False) -> Trigger:
        if self._authority is None:
            raise FinancialActionRefused("reconciliation_authority_unconfigured", "no reconciliation authority: nothing can be observed, reconciled or resolved")
        t = self._authority.verify(trigger)
        if operator_only and t.kind != "operator":
            raise FinancialActionRefused("trigger_not_permitted", "only a verified operator resolves an action by hand")
        return t

    # -- result mapping --
    def _classify(self, req: RefundRequest, res: Any, resolved_by: str) -> FinancialReceipt:
        ok = bool(getattr(res, "ok", False))
        data = getattr(res, "data", None)
        data = dict(data) if isinstance(data, Mapping) else {}
        raw = data.get("outcome")
        po = raw if isinstance(raw, str) else ""
        out = _OUTCOMES.get(po)
        reason = str(data.get("reason") or "")
        oid = str(getattr(res, "provider_object_id", "") or "")
        existing = data.get("existing_refund_id")
        if out is None:
            out, reason = FinancialOutcome.UNKNOWN, f"unrecognised_provider_outcome:{po or 'none'}"
        elif (out is FinancialOutcome.APPLIED) != ok:
            out, reason = FinancialOutcome.UNKNOWN, f"inconsistent_provider_result:{po}"
        elif out is FinancialOutcome.NOT_APPLIED and (oid or existing or reason == "idempotency_key_reuse"):
            out, reason = FinancialOutcome.UNKNOWN, "refund_exists_for_key"          # a refund EXISTS under this key: never "not applied"
            oid = oid or (existing if isinstance(existing, str) else "")
        elif out is FinancialOutcome.NOT_APPLIED and reason not in DEFINITE_NOT_APPLIED:
            out, reason = FinancialOutcome.UNKNOWN, f"not_sent_transient:{reason or 'unspecified'}"
        status = data.get("refund_status") or data.get("status") or ""
        return FinancialReceipt(request=req, outcome=out, reason=reason or po, provider=self.provider, provider_outcome=po,
                                provider_object_id=oid, refund_status=status if isinstance(status, str) else "", amount=_num(data.get("amount")),
                                currency=str(data.get("currency") or ""),
                                charge=data.get("charge") if isinstance(data.get("charge"), str) else "", resolved_by=resolved_by,
                                error=str(getattr(res, "error", "") or "")[:MAX_ERROR_TEXT],
                                verification=(VerificationState.PENDING if out is FinancialOutcome.PENDING else
                                              VerificationState.UNKNOWN if out is FinancialOutcome.UNKNOWN else VerificationState.NOT_APPLICABLE))

    def _read_refund(self, req: RefundRequest, refund_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """GET the refund by id (the adapter's ``observe``) and check it is OUR refund: id, key metadata, currency, amount (partial), charge."""
        if not (isinstance(refund_id, str) and _REFUND_ID.fullmatch(refund_id)):
            return None, "not a refund id"
        try:
            obs = self._adapter.observe(refund_id)
        except Exception as e:  # noqa: BLE001
            return None, f"read failed ({type(e).__name__})"
        if not getattr(obs, "found", False):
            return None, "not found"
        d = getattr(obs, "data", None)
        d = dict(d) if isinstance(d, Mapping) else {}
        md = d.get("metadata") if isinstance(d.get("metadata"), dict) else {}
        if d.get("id") != refund_id or md.get("agentic_idempotency_key") != req.idempotency_key:
            return None, "the refund read back is not this action's refund"
        if str(d.get("currency") or "").lower() != req.currency or (not req.full_refund and d.get("amount") != req.amount):
            return None, "the refund read back has another amount or currency"
        if req.target_kind == "charge" and d.get("charge") != req.target_id:
            return None, "the refund read back belongs to another charge"
        return d, ""

    def _verify(self, rc: FinancialReceipt) -> FinancialReceipt:
        if rc.outcome is not FinancialOutcome.APPLIED or rc.request is None:
            return rc
        d, why = self._read_refund(rc.request, rc.provider_object_id)
        if d is None:
            return replace(rc, verification=VerificationState.REFUTED if why == "not found" else VerificationState.UNKNOWN,
                           error=(rc.error + "; " if rc.error else "") + f"verification: {why}")
        if d.get("status") != "succeeded":
            return replace(rc, verification=VerificationState.UNKNOWN, error=f"verification: refund status is {d.get('status')}")
        return replace(rc, verification=VerificationState.VERIFIED)

    def _emit(self, kind: str, rc: FinancialReceipt, **extra: Any) -> None:
        try:
            self._on_event({"type": kind, "idempotency_key": rc.idempotency_key, "outcome": rc.outcome.value, "reason": rc.reason,
                            "provider_object_id": rc.provider_object_id, "at": self._clock(), **extra})
        except Exception:  # noqa: BLE001 - an observer never changes an outcome
            pass

    def _retire_pin(self, key: str, reason: str) -> bool:
        """Close the KEY at the adapter too: replace its pin (or its absence) with a ``retired`` record. The connectors adapter reads any
        record it did not write as unreadable and never sends under it (UNKNOWN ``pin_store_unreadable``). A completed record (a refund
        exists) is never touched: False."""
        try:
            store = _STORES.get(self._ledger.path) if self._ledger is not None else None
            if store is None and self._ledger is not None and adapter_bound_to(self._adapter, self._ledger):
                store = _adapter_pin_store(self._adapter)
            if store is None:
                return False
            tomb = {"state": "retired", "outcome": "not_applied", "reason": reason, "retired_at": self._clock()}
            for _ in range(3):
                cur = store.get(key)
                if isinstance(cur, dict) and cur.get("state") == "retired":
                    return True
                if isinstance(cur, dict) and cur.get("state") == "completed":
                    return False
                won = store.put_if_absent(key, tomb) if cur is None else store.replace_if(key, cur, tomb)
                if won:
                    return True
            return False
        except Exception:  # noqa: BLE001
            return False

    def _finish(self, key: str, rc: FinancialReceipt, owner: str, sent_at: Optional[float] = None) -> FinancialReceipt:
        """Write the outcome under the lease. A NOT_APPLIED that closes the action also retires the key at the adapter. A ledger write that
        fails or loses the lease after a send is NEVER raised and never a refusal: the receipt becomes UNKNOWN (the action stays reserved,
        and its lease runs out into the supervisor's queue)."""
        if rc.outcome is FinancialOutcome.NOT_APPLIED:
            rc = replace(rc, resolution=dict(rc.resolution, pin_retired=self._retire_pin(key, rc.reason)))
        try:
            ok = self._require_ledger().settle(key, rc, owner=owner, now=self._clock(), sent_at=sent_at)
        except Exception as e:  # noqa: BLE001
            ok, why = False, f"ledger_write_failed:{type(e).__name__}"
            try:                                   # give the lease back so the supervisor's queue gets the action now, not after LEASE_S
                self._require_ledger().release(key, owner=owner, now=self._clock())
            except Exception:  # noqa: BLE001 - the ledger is failing: the lease then runs out on its own
                pass
        else:
            why = "ledger_state_changed"
        if not ok:
            lost = replace(rc, outcome=FinancialOutcome.UNKNOWN, reason=why, verification=VerificationState.UNKNOWN,
                           error=(f"outcome_unknown: the provider answered {rc.outcome.value} ({rc.reason}) but the ledger could not record it; "
                                  "reconcile before anything else"))
            self._emit("FinancialLedgerWriteLost", lost, provider_answer=rc.outcome.value)
            return lost
        if not rc.terminal:
            self._emit("FinancialOutcomeUnresolved", rc, needs=rc.needs)
        return rc

    @staticmethod
    def _recorded(row: Mapping[str, Any], request: Optional[RefundRequest] = None) -> FinancialReceipt:
        if row.get("receipt"):
            rc = FinancialReceipt.from_dict(_json.loads(row["receipt"]))
            return replace(rc, resolved_by="ledger") if rc.terminal else rc
        req = request or RefundRequest.from_dict(_json.loads(row["request"]))
        return FinancialReceipt(request=req, outcome=FinancialOutcome.UNKNOWN, reason="attempt_unrecorded", provider=str(row.get("provider") or ""),
                                resolved_by="ledger", verification=VerificationState.UNKNOWN,
                                error="outcome_unknown: an attempt was claimed and its outcome was never recorded; reconcile it")

    def _approval_lapsed(self, row: Mapping[str, Any], req: Optional[RefundRequest] = None) -> Optional[Tuple[str, str]]:
        """``None`` when the action's approval is valid at this moment on the platform clock; otherwise ``(reason, detail)``. Checks the
        expiry recorded at the claim and, for a re-issue (``req`` given), asks the approval verifier again (revoked, expired, changed)."""
        now = self._clock()
        exp = _epoch(row.get("approval_expires_at"))
        if exp is None:
            return "approval_validity_missing", "no approval expiry is on record for this action"
        if now >= exp:
            return "approval_expired", "the approval expired before the send: a refund needs a new approved decision"
        if req is not None:
            if self._approvals is None:
                return "approval_verifier_unconfigured", "no approval verifier to re-confirm the approval before a re-issue"
            try:
                check_approval_validity(check_grant(req, self._approvals.grant_for(req)), now)
            except FinancialActionRefused as e:
                return e.reason, e.detail
            except Exception as e:  # noqa: BLE001
                return "approval_unverifiable", f"the approval could not be re-confirmed ({type(e).__name__})"
        return None

    # -- execute --
    def execute(self, request: RefundRequest, envelope: Optional[object]) -> FinancialReceipt:
        """Run the refund once. A refusal before the call is NOT_APPLIED (``resolved_by="kernel"``). An action already on record is NOT
        sent again: a terminal one returns its recorded receipt, an unresolved one returns its receipt (reconcile it instead)."""
        if not isinstance(request, RefundRequest):
            return self._refused(None, "invalid_request", "a RefundRequest built by the kernel is required")
        if request.provider != self.provider:
            return self._refused(request, "provider_mismatch", f"the request is for {request.provider}, the adapter is {self.provider}")
        bad = self._not_hardened() or self._unbound()
        if bad:
            return self._refused(request, *bad)
        bad_env = self._bad_envelope(envelope)
        if bad_env:
            return self._refused(request, "envelope_required", bad_env)
        try:
            canonical_target(request.target)
        except FinancialActionRefused as e:
            return self._refused(request, e.reason, e.detail)
        ledger = self._ledger
        now, owner = self._clock(), self._owner()
        try:
            row = ledger.get(request.idempotency_key)
            grant = None
            if row is None:
                if self._approvals is None:
                    raise FinancialActionRefused("approval_verifier_unconfigured", "no approval verifier: a refund needs an approval the kernel can check")
                grant = check_grant(request, self._approvals.grant_for(request))
                check_approval_validity(grant, now)
            state, row = ledger.claim(request, owner=owner, now=now, lease_s=self._lease_s, approver=grant.approver if grant else "",
                                      approval_expires_at=grant.expires_at if grant else None)
        except FinancialActionRefused as e:
            return self._refused(request, e.reason, e.detail)
        except Exception as e:  # noqa: BLE001 - nothing was sent
            return self._refused(request, "refund_state_unavailable", f"the refund state could not be read or written ({type(e).__name__})")
        if state == "existing":
            if row["state"] == "reserved":
                live = row["lease_owner"] and (row["lease_until"] or 0) > now
                return FinancialReceipt(request=request, outcome=FinancialOutcome.UNKNOWN,
                                        reason="attempt_in_flight" if live else "attempt_interrupted", provider=self.provider,
                                        resolved_by="ledger", verification=VerificationState.UNKNOWN,
                                        error="outcome_unknown: an attempt of this action is in flight or was interrupted; nothing was sent by this call")
            return self._recorded(row, request)
        expired = self._approval_lapsed(row)          # the platform clock at send time
        if expired:
            rc = FinancialReceipt(request=request, outcome=FinancialOutcome.NOT_APPLIED, reason=expired[0], provider=self.provider,
                                  resolved_by="kernel", error=f"refused: {expired[1]}")
            return self._finish(request.idempotency_key, rc, owner)
        try:
            res = self._adapter.execute(REFUND_CAPABILITY, request.to_adapter_request(), envelope)
        except Exception as e:  # noqa: BLE001 - bytes may have left: never a clean refusal
            sent_at = self._clock()
            rc = FinancialReceipt(request=request, outcome=FinancialOutcome.UNKNOWN, reason="adapter_raised", provider=self.provider,
                                  error=f"outcome_unknown: the adapter raised {type(e).__name__}", verification=VerificationState.UNKNOWN)
            return self._finish(request.idempotency_key, rc, owner, sent_at=sent_at)
        sent_at = self._clock()                 # when the send's answer came back (before the read-back)
        return self._finish(request.idempotency_key, self._verify(self._classify(request, res, "provider")), owner, sent_at=sent_at)

    # -- the ask --
    def request_reconciliation(self, receipt: Any, *, requested_by: str) -> Optional[ReconciliationRequest]:
        """Anyone holding an unresolved action (an agent, the workflow) asks for reconciliation. Records the ask on the ledger row and emits
        ``FinancialReconciliationRequested`` for the supervisor. Nothing is probed or sent. ``None`` when the action is terminal."""
        ledger = self._require_ledger()
        key = self._key_of(receipt)
        row = ledger.get(key)
        if row is None:
            raise FinancialActionRefused("action_not_on_record", "no financial action with this key is on record")
        if row["state"] in _TERMINAL_STATES:
            return None
        who = str(requested_by or "").strip()[:200] or "unnamed"
        now = self._clock()
        ledger.request_reconciliation(key, requested_by=who, now=now)
        rc = self._recorded(row)
        ev = ReconciliationRequest("FinancialReconciliationRequested", key, row["mission_id"], row["action_id"],
                                   "unknown" if row["state"] == "reserved" else row["state"], rc.reason, rc.provider_object_id, who, now)
        try:
            self._on_event(ev.to_dict())
        except Exception:  # noqa: BLE001
            pass
        return ev

    # -- supervisor / operator: decided from the LEDGER row, under the action's lease --
    @staticmethod
    def _key_of(receipt: Any) -> str:
        if isinstance(receipt, FinancialReceipt):
            return receipt.idempotency_key
        if isinstance(receipt, str) and _KEY.fullmatch(receipt):
            return receipt
        raise FinancialActionRefused("invalid_receipt", "give the action's receipt or its idempotency key")

    def _begin(self, receipt: Any, trigger: Any, *, operator_only: bool = False):
        """Authorise, then load the action FROM THE LEDGER and take its lease. Returns ``(trigger, row, request, owner)``; ``row["terminal"]``
        means no lease was taken. The receipt only names the action (and, when it carries a request, must match the one on record)."""
        t = self._authorise(trigger, operator_only=operator_only)
        ledger = self._require_ledger()
        key = self._key_of(receipt)
        owner = self._owner()
        row = ledger.acquire(key, owner=owner, now=self._clock(), lease_s=self._lease_s)
        try:
            req = RefundRequest.from_dict(_json.loads(row["request"]))
            if req.digest != row["request_digest"] or req.idempotency_key != key:
                raise FinancialActionRefused("ledger_record_inconsistent", "the request on record does not match its digest: a person must reconcile it")
            if isinstance(receipt, FinancialReceipt) and receipt.request is not None and receipt.request_digest != row["request_digest"]:
                raise FinancialActionRefused("request_changed", "the receipt's request differs from the one on record")
        except BaseException:
            if not row["terminal"]:
                ledger.release(key, owner=owner, now=self._clock())
            raise
        return t, row, req, owner

    def _current(self, row: Mapping[str, Any], req: RefundRequest) -> FinancialReceipt:
        rc = self._recorded(row, req)
        if row["state"] == "reserved":                 # claimed and never answered (crash, lost lease): unknown by definition
            rc = replace(rc, outcome=FinancialOutcome.UNKNOWN, reason=rc.reason if rc.outcome is FinancialOutcome.UNKNOWN else "attempt_interrupted",
                         verification=VerificationState.UNKNOWN)
        return rc

    def _probe(self, req: RefundRequest) -> Tuple[str, Any]:
        try:
            res = self._adapter.execute(REFUND_PROBE_CAPABILITY, req.to_adapter_request(), None)
        except Exception as e:  # noqa: BLE001
            return "inconclusive", f"probe_raised:{type(e).__name__}"
        data = getattr(res, "data", None)
        data = dict(data) if isinstance(data, Mapping) else {}
        return str(data.get("verdict") or "inconclusive"), res

    def _still(self, key: str, current: FinancialReceipt, reason: str, owner: str, sent_at: Optional[float] = None) -> FinancialReceipt:
        return self._finish(key, replace(current, reason=reason), owner, sent_at=sent_at)

    def observe(self, receipt: Any, *, trigger: Any) -> FinancialReceipt:
        """Read-only at the provider (probe, GET only), under the action's lease. A found refund gives its outcome; anything else leaves the
        action as it is. Never sends."""
        _t, row, req, owner = self._begin(receipt, trigger)
        if row["terminal"]:
            return self._recorded(row, req)
        cur, key = self._current(row, req), row["key"]
        bad = self._not_hardened() or self._unbound()
        if bad:
            return self._still(key, cur, bad[0], owner)
        verdict, res = self._probe(req)
        if verdict == "found":
            rc = self._classify(req, res, "probe")
            if rc.outcome is not FinancialOutcome.UNKNOWN:
                return self._finish(key, self._verify(rc), owner)
            return self._still(key, cur, rc.reason or "probe_found_unknown", owner)
        return self._still(key, cur, f"probe_{verdict}" if isinstance(verdict, str) else "probe_inconclusive", owner)

    def reconcile(self, receipt: Any, envelope: Optional[object], *, trigger: Any) -> FinancialReceipt:
        """Probe-then-retry for an UNKNOWN action (contract section 3); a PENDING one is only observed. Decided from the ledger row, under the
        action's lease (a second reconciler or an operator is refused ``action_busy`` meanwhile). One adapter instance, one call."""
        t, row, req, owner = self._begin(receipt, trigger)
        if row["terminal"]:
            return self._recorded(row, req)
        cur, key, ledger = self._current(row, req), row["key"], self._require_ledger()
        bad = self._not_hardened() or self._unbound()
        if bad:
            return self._still(key, cur, bad[0], owner)
        verdict, res = self._probe(req)
        if verdict == "found":
            rc = self._classify(req, res, "probe")
            if rc.outcome is not FinancialOutcome.UNKNOWN:
                return self._finish(key, self._verify(rc), owner)
            return self._still(key, cur, rc.reason or "probe_found_unknown", owner)
        if verdict != "absent":
            return self._still(key, cur, f"probe_{verdict}", owner)
        if row["state"] == "pending":
            return self._still(key, cur, "absent_after_pending", owner)    # the refund existed: absence is lag, never a reason to send
        now = self._clock()
        if now - float(row["first_attempt_at"] or row["created"]) >= KERNEL_RETRY_WINDOW_S:
            return self._still(key, cur, "idempotency_window_elapsed", owner)
        if row["attempt_at"] is not None and now - float(row["attempt_at"]) < self._retry_min_age_s:
            return self._still(key, cur, "attempt_too_recent", owner)       # an absent list right after a send may be lag
        token = (getattr(res, "data", None) or {}).get("probe_token")
        if not (isinstance(token, str) and token):
            return self._still(key, cur, "probe_gave_no_token", owner)
        if self._bad_envelope(envelope):
            return self._still(key, cur, "envelope_required", owner)
        lapsed = self._approval_lapsed(row, req)
        if lapsed:                                     # never re-issue on an expired (or no longer confirmed) approval: a person decides
            return self._still(key, cur, lapsed[0], owner)
        if not ledger.mark_attempt(key, owner=owner, now=now, lease_s=self._lease_s):
            return replace(cur, reason="ledger_state_changed")
        try:
            out = self._adapter.execute(REFUND_CAPABILITY, {**req.to_adapter_request(), "probe_token": token}, envelope)
        except Exception as e:  # noqa: BLE001
            return self._still(key, cur, f"retry_raised:{type(e).__name__}", owner, sent_at=self._clock())
        sent_at = self._clock()
        rc = self._classify(req, out, "probe_retry")
        self._emit("FinancialReconciliationRetried", rc, trigger=t.kind, actor=t.actor)
        return self._finish(key, self._verify(rc), owner, sent_at=sent_at)

    def reverify(self, receipt: Any, *, trigger: Any) -> FinancialReceipt:
        """Re-read an APPLIED refund whose read-back did not verify (a HELD receipt) and record the verification, under the action's lease
        (``action_busy`` while another re-verification holds it); a VERIFIED receipt is never replaced. Read-only at the provider. Any
        other action is returned as recorded."""
        self._authorise(trigger)
        ledger = self._require_ledger()
        key = self._key_of(receipt)
        row = ledger.get(key)
        if row is None:
            raise FinancialActionRefused("action_not_on_record", "no financial action with this key is on record")
        rc = self._recorded(row)
        if row["state"] != "applied" or rc.verification is VerificationState.VERIFIED:
            return rc
        owner = self._owner()
        leased = ledger.acquire_applied(key, owner=owner, now=self._clock(), lease_s=self._lease_s)    # action_busy while another holds it
        if leased is None:
            return self._recorded(ledger.get(key) or row)
        try:
            rc = self._recorded(leased)
            if rc.verification is VerificationState.VERIFIED:          # verified meanwhile: never replaced
                return rc
            fresh = self._verify(replace(rc, verification=VerificationState.UNKNOWN, error=""))
            if fresh.verification is not rc.verification or fresh.error != rc.error:
                if not ledger.record_verification(key, replace(fresh, resolved_by=rc.resolved_by if rc.resolved_by != "ledger" else "provider"),
                                                  owner=owner, now=self._clock()):
                    return self._recorded(ledger.get(key) or leased)    # the lease was taken over: what is on record stands
                return fresh
            cur = ledger.get(key) or leased
            return fresh if cur.get("lease_owner") == owner else self._recorded(cur)    # a stale read-back never stands for the record
        finally:
            ledger.release(key, owner=owner, now=self._clock())        # a no-op once record_verification gave the lease back

    def resolve_by_operator(self, receipt: Any, *, outcome: FinancialOutcome, trigger: Any, evidence: Mapping[str, Any],
                            provider_object_id: str = "") -> FinancialReceipt:
        """A verified operator closes an unresolved action, under its lease (refused ``action_busy`` while an attempt or a reconciliation is
        in flight).

        * ``NOT_APPLIED`` needs: the last attempt at least ``operator_min_age_s`` old (``attempt_too_recent``), no refund on record at the
          adapter, a probe taken NOW that says ``absent``, evidence of a provider-side check (kind ``provider_record`` / ``provider_log`` /
          ``bank_statement`` and a reference), and the key retired at the adapter (``pin_retire_failed`` otherwise). Closed for good.
        * ``APPLIED`` needs the refund's id, and a GET of that refund must show it is this action's SUCCEEDED refund.
        Anything else is refused (:class:`FinancialActionRefused`), and nothing changes."""
        t, row, req, owner = self._begin(receipt, trigger, operator_only=True)
        if row["terminal"]:
            raise FinancialActionRefused("already_terminal", "this action already has a final outcome")
        key, ledger = row["key"], self._require_ledger()
        try:
            from agentic_os.mission.reconcile import ReconciliationError, validate_evidence  # noqa: PLC0415
            try:
                ev = validate_evidence(dict(evidence) if isinstance(evidence, Mapping) else evidence)
            except ReconciliationError as e:
                raise FinancialActionRefused("evidence_required", str(e)) from None
            bad = self._not_hardened() or self._unbound()
            if bad:
                raise FinancialActionRefused(*bad)
            now = self._clock()
            if outcome is FinancialOutcome.NOT_APPLIED:
                if ev["kind"] not in _EVIDENCE_KINDS_FOR_NOT_APPLIED:
                    raise FinancialActionRefused("evidence_required", f"a provider-side check is required (kind one of {list(_EVIDENCE_KINDS_FOR_NOT_APPLIED)})")
                last = float(row["attempt_at"] if row["attempt_at"] is not None else row["created"])
                if now - last < self._operator_min_age_s:
                    raise FinancialActionRefused("attempt_too_recent", f"the last attempt is {now - last:.0f}s old: a request may still be in progress at the provider")
                store = _adapter_pin_store(self._adapter)
                rec = store.get(key) if store is not None else None
                if isinstance(rec, dict) and rec.get("state") == "completed":
                    raise FinancialActionRefused("refund_on_record", "the adapter holds a completed record (a refund exists) for this key")
                verdict, _ = self._probe(req)
                if verdict != "absent":
                    raise FinancialActionRefused("probe_not_absent", f"a probe now says {verdict!r}: not applied cannot be recorded")
                if not self._retire_pin(key, "resolved_by_operator"):
                    raise FinancialActionRefused("pin_retire_failed", "the key could not be retired at the adapter: not applied cannot be recorded safely")
                rc = FinancialReceipt(request=req, outcome=FinancialOutcome.NOT_APPLIED, reason="resolved_by_operator", provider=self.provider,
                                      provider_object_id=self._current(row, req).provider_object_id, resolved_by="operator",
                                      resolution={"actor": t.actor, "principal": dict(t.record), "evidence": ev, "probe": "absent", "at": now,
                                                  "closed": True, "pin_retired": True})
            elif outcome is FinancialOutcome.APPLIED:
                d, why = self._read_refund(req, provider_object_id)
                if d is None or d.get("status") != "succeeded":
                    raise FinancialActionRefused("refund_not_verified", why or f"the refund's status is {d.get('status') if d else 'unknown'}")
                rc = FinancialReceipt(request=req, outcome=FinancialOutcome.APPLIED, reason="resolved_by_operator", provider=self.provider,
                                      provider_object_id=provider_object_id, refund_status="succeeded", amount=_num(d.get("amount")),
                                      currency=str(d.get("currency") or ""), charge=str(d.get("charge") or ""),
                                      verification=VerificationState.VERIFIED, resolved_by="operator",
                                      resolution={"actor": t.actor, "principal": dict(t.record), "evidence": ev, "verified_by": "GET refund", "at": now})
            else:
                raise FinancialActionRefused("invalid_resolution", "an operator resolves to applied or not_applied")
        except BaseException:
            ledger.release(key, owner=owner, now=self._clock())
            raise
        if not ledger.settle(key, rc, owner=owner, now=self._clock()):
            raise FinancialActionRefused("ledger_state_changed", "the action changed while it was being resolved; nothing was recorded")
        return rc


def financial_actions_for(adapter: Any, *, env: Optional[Mapping[str, str]] = None,
                          on_event: Optional[Callable[[Dict[str, Any]], None]] = None, approvals: Optional[ApprovalVerifier] = None,
                          authority: Optional[ReconciliationAuthority] = None) -> FinancialActions:
    """:class:`FinancialActions` over ``adapter`` with the deployment's shared ledger. With no usable location (unset, missing, unreadable,
    insecure), the ledger is ``None`` and every refund is refused ``refund_pin_store_unconfigured``; without ``approvals`` every refund is
    refused ``approval_verifier_unconfigured``."""
    try:
        ledger: Optional[FinancialActionLedger] = shared_action_ledger(env)
    except (FinancialActionRefused, OSError, sqlite3.Error):
        ledger = None
    return FinancialActions(adapter, ledger=ledger, approvals=approvals, authority=authority, on_event=on_event)


if __name__ == "__main__":  # pragma: no cover - the deployment step that creates the refund state file once
    print(initialise_refund_state())
