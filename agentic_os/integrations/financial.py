"""Financial actions (refunds): the one kernel path through which a mission moves money back to a customer.

The retail claims workflow, the Integration-Plane test mission (:mod:`.execution`) and the acceptance harness (:mod:`.acceptance`) all
refund through THIS module; none of them calls a provider's refund capability directly. The contract this implements is
``CONTRACT_financial_actions.md`` (v2); its rules, in short:

* **Request.** :class:`RefundRequest` is built by the kernel. The idempotency key is DERIVED from ``(mission_id, action_id)`` (the same
  formula as the hardened connectors ``StripeAdapter`` and any other implementation sharing the store), never supplied. The amount is explicit (integer minor
  units) or the request says ``full_refund=True``; the currency is explicit; the target is the ORIGINAL payment (a charge or a payment
  intent), nothing else. Every refund names the sealed plan it executes (``plan_digest``) and the approval that allowed it
  (``approval_ref``). Anything missing or malformed is refused before any provider call.
* **Outcomes.** ``APPLIED``, ``NOT_APPLIED``, ``PENDING``, ``UNKNOWN``, ``FAILED``. ``PENDING`` and ``UNKNOWN`` are NOT terminal and are
  never retried by a caller: a pending refund is observed, an unknown one is reconciled (probe-then-retry) by the supervisor or an operator.
  ``retryable`` is False on every receipt.
* **Durable state.** One location per deployment (:func:`refund_pin_store_path`) holds the connectors adapter's pin store (exactly its
  registered ``SqlitePinStore``, one object per path per process: :func:`shared_refund_pin_store`) and this module's action ledger
  (:class:`FinancialActionLedger`): which action holds which target, its outcome, and the generation / ``supersedes`` chain. The ledger
  refuses a second action on a target while an earlier one is not terminal, keeps APPLIED / PENDING / UNKNOWN amounts reserved and releases
  NOT_APPLIED / FAILED ones, and closes an action for good once it is terminal (a re-run returns the recorded receipt, with no call).

Not verified: the reconciliation retry relies on Stripe replaying a same-key, same-body request inside its 24 hour key window. That has only
been exercised against fakes; :data:`OPEN_MONEY_SAFETY_GATES` names the Stripe test-mode check that must pass before any money-safety claim.
"""
from __future__ import annotations

import contextlib
import enum
import hashlib
import json as _json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.request import pathname2url

from runtime_contracts.canonical import content_hash

from .business.receipts import VerificationState

REFUND_CAPABILITY = "billing.refund.execute"
REFUND_PROBE_CAPABILITY = "billing.refund.probe"
FINANCIAL_CAPABILITIES = frozenset({REFUND_CAPABILITY})

#: providers whose refund path is hardened (derived key, durable pin store, probe). Everything else is refused.
HARDENED_REFUND_PROVIDERS = frozenset({"stripe"})
#: providers that offer a refund capability but are refused until their own hardening lands
UNHARDENED_REFUND_PROVIDERS: Mapping[str, str] = {
    "polar": "Polar refunds are refused until its refund hardening (derived idempotency key, durable pin store, probe) lands in redevops-connectors",
}

ENV_PIN_STORE = "AGENTIC_OS_REFUND_PIN_STORE"
ENV_AUTHORITY_DB = "AGENTIC_OS_AUTHORITY_DB"
PIN_STORE_FILENAME = "refund_pins.sqlite3"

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
        if self.supersedes:
            if not (isinstance(self.supersedes, str) and _KEY.fullmatch(self.supersedes)):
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
                   full_refund=inputs.get("full_refund", False), reason=inputs.get("reason") or "",
                   generation=inputs.get("generation", 1), supersedes=inputs.get("supersedes") or "", provider=provider)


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


def mission_disposition(receipt: FinancialReceipt) -> Dict[str, Any]:
    """How Mission Runtime records this receipt (contract section 5). Pure: the runtime's operator dispatch applies it."""
    o = receipt.outcome
    if o is FinancialOutcome.APPLIED:
        return {"event": "NodeSucceeded", "mission_state": None, "lease": "settle", "reconciliation": None}
    if o is FinancialOutcome.NOT_APPLIED:
        return {"event": "NodeFailed", "mission_state": None, "lease": "release", "reconciliation": None}
    if o is FinancialOutcome.FAILED:
        return {"event": "NodeFailed", "mission_state": None, "lease": "release", "reconciliation": None, "flag": "person_decides"}
    return {"event": "ReconciliationRequired", "mission_state": "WAITING_RECONCILIATION", "lease": "unknown",
            "reconciliation": {"kind": receipt.needs, "idempotency_key": receipt.idempotency_key, "outcome": o.value,
                               "reason": receipt.reason, "provider_object_id": receipt.provider_object_id}}


# ── the durable location: pin store + action ledger ─────────────────────────────────────────────────────────────────────────────────────
def refund_pin_store_path(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The ONE refund state file of this deployment: ``$AGENTIC_OS_REFUND_PIN_STORE`` (absolute), else ``refund_pins.sqlite3`` beside the
    durable authority ledger (``$AGENTIC_OS_AUTHORITY_DB``), else ``None`` (refunds are then refused; there is no temporary default)."""
    e = os.environ if env is None else env
    p = (e.get(ENV_PIN_STORE) or "").strip()
    if p:
        if not os.path.isabs(p):
            raise FinancialActionRefused("refund_pin_store_unconfigured", f"${ENV_PIN_STORE} must be an absolute path")
        return p
    a = (e.get(ENV_AUTHORITY_DB) or "").strip()
    if a and os.path.isabs(a):
        return os.path.join(os.path.dirname(a), PIN_STORE_FILENAME)
    return None


def _prepare_file(path: str) -> str:
    real = os.path.realpath(path)
    d = os.path.dirname(real)
    if not os.path.isdir(d):
        os.makedirs(d, mode=0o700, exist_ok=True)
    if not os.path.exists(real):
        fd = os.open(real, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
    return real


_STORES: Dict[str, Any] = {}
_LEDGERS: Dict[str, "FinancialActionLedger"] = {}
_LOCK = threading.Lock()


def hardened_stripe_available() -> bool:
    """Is the installed connectors package one whose Stripe refund path is hardened (pin store, probe)?"""
    try:
        from redevops_connectors.providers import stripe_refund_pins  # noqa: F401, PLC0415
    except ImportError:
        return False
    return True


def shared_refund_pin_store(env: Optional[Mapping[str, str]] = None, *, path: str = "") -> Any:
    """The process-wide pin store for this deployment's location: EXACTLY ``redevops_connectors``'s ``SqlitePinStore`` (its registered
    durable class), one object per resolved path. Every Stripe adapter the kernel builds gets this object."""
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
        real = _prepare_file(path)
        s = _STORES.get(real)
        if s is None:
            s = SqlitePinStore(real)
            _STORES[real] = s
        return s


def shared_action_ledger(env: Optional[Mapping[str, str]] = None, *, path: str = "") -> "FinancialActionLedger":
    """The process-wide :class:`FinancialActionLedger` at the same location as the pin store."""
    path = path or refund_pin_store_path(env) or ""
    if not path:
        raise FinancialActionRefused("refund_pin_store_unconfigured",
                                     f"no refund state location: set ${ENV_PIN_STORE} or ${ENV_AUTHORITY_DB} (refunds are refused without one)")
    with _LOCK:
        real = _prepare_file(path)
        led = _LEDGERS.get(real)
        if led is None:
            led = FinancialActionLedger(real)
            _LEDGERS[real] = led
        return led


_ACTIVE = ("reserved", "pending", "unknown")
_RELEASED = ("not_applied", "failed")


class FinancialActionLedger:
    """Which financial action holds which target, durably (sqlite, its own table in the deployment's refund state file).

    * a new action on a target is refused while any other action on that target is not terminal (``target_has_unresolved_action``);
    * an action whose earlier sibling on the target ended NOT_APPLIED / FAILED (and is not yet superseded) must supersede it, with
      generation + 1 (``supersedes_required`` / ``supersedes_invalid``); an action can be superseded once;
    * the same action with a different request is refused (``request_changed``);
    * APPLIED / PENDING / UNKNOWN keep their amount reserved, NOT_APPLIED / FAILED release it;
    * a terminal action is closed: the kernel returns its recorded receipt and never calls the provider for it again.
    Every check-and-claim is one ``BEGIN IMMEDIATE`` transaction, so two processes cannot both claim one target."""

    def __init__(self, path: str) -> None:
        self.path = path
        with contextlib.closing(self._conn()) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS financial_actions (
                key TEXT PRIMARY KEY, mission_id TEXT NOT NULL, action_id TEXT NOT NULL, provider TEXT NOT NULL, target TEXT NOT NULL,
                request_digest TEXT NOT NULL, amount INTEGER, full_refund INTEGER NOT NULL, currency TEXT NOT NULL, plan_digest TEXT NOT NULL,
                approval_ref TEXT NOT NULL, generation INTEGER NOT NULL, supersedes TEXT, superseded_by TEXT, state TEXT NOT NULL,
                receipt TEXT, reconcile_requested_at REAL, reconcile_requested_by TEXT, created REAL NOT NULL, updated REAL NOT NULL)""")
            c.execute("CREATE INDEX IF NOT EXISTS financial_actions_target ON financial_actions (target)")

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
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

    def _ro(self) -> sqlite3.Connection:
        """A READ-ONLY connection (SQLite ``mode=ro``): reads take only a shared lock, can never write, and never create the file."""
        c = sqlite3.connect(f"file:{pathname2url(os.path.abspath(self.path))}?mode=ro", uri=True, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        with contextlib.closing(self._ro()) as c:
            r = c.execute("SELECT * FROM financial_actions WHERE key = ?", (key,)).fetchone()
        return dict(r) if r else None

    def on_target(self, target: str) -> List[Dict[str, Any]]:
        with contextlib.closing(self._ro()) as c:
            rows = c.execute("SELECT * FROM financial_actions WHERE target = ? ORDER BY created", (target,)).fetchall()
        return [dict(r) for r in rows]

    def reserved_on_target(self, target: str) -> Dict[str, Any]:
        """What the target's actions keep reserved: the sum of explicit amounts and whether a full refund is held.

        Read-only, cheap and authoritative: one indexed SELECT on a read-only connection over the durable ledger (shared lock only, no
        write, no side effect), reflecting every committed claim and outcome from any process. A ``reserved`` row (claimed, not yet
        answered) counts: money may be on its way."""
        with contextlib.closing(self._ro()) as c:
            rows = c.execute("SELECT key, amount, full_refund FROM financial_actions WHERE target = ? AND state IN "
                             "('reserved', 'applied', 'pending', 'unknown') ORDER BY created", (target,)).fetchall()
        return {"amount": sum(int(r["amount"] or 0) for r in rows if not r["full_refund"]), "full_refund": any(bool(r["full_refund"]) for r in rows),
                "actions": [r["key"] for r in rows]}

    def claim(self, req: RefundRequest, *, now: Optional[float] = None) -> Tuple[str, Dict[str, Any]]:
        """``("claimed", row)`` for a new action now holding its target, ``("existing", row)`` for this same action. Raises
        :class:`FinancialActionRefused` for everything the rules above refuse."""
        t = time.time() if now is None else now
        key = req.idempotency_key

        def run(c: sqlite3.Connection):
            row = c.execute("SELECT * FROM financial_actions WHERE key = ?", (key,)).fetchone()
            if row is not None:
                row = dict(row)
                if row["request_digest"] != req.digest:
                    raise FinancialActionRefused("request_changed", "this action is on record with a different request; a new refund needs a new approved action")
                return "existing", row
            others = [dict(r) for r in c.execute("SELECT * FROM financial_actions WHERE target = ?", (req.target,)).fetchall()]
            busy = [o for o in others if o["state"] in _ACTIVE]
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
                c.execute("UPDATE financial_actions SET superseded_by = ?, updated = ? WHERE key = ?", (key, t, sup["key"]))
            elif open_failed:
                raise FinancialActionRefused("supersedes_required",
                                             f"action {open_failed[0]['key']} on this payment ended {open_failed[0]['state']}: a new action must supersede it (new approved plan, generation + 1)")
            rec = {"key": key, "mission_id": req.mission_id, "action_id": req.action_id, "provider": req.provider, "target": req.target,
                   "request_digest": req.digest, "amount": req.amount, "full_refund": int(req.full_refund), "currency": req.currency,
                   "plan_digest": req.plan_digest, "approval_ref": req.approval_ref, "generation": req.generation,
                   "supersedes": req.supersedes or None, "superseded_by": None, "state": "reserved", "receipt": None,
                   "reconcile_requested_at": None, "reconcile_requested_by": None, "created": t, "updated": t}
            c.execute(f"INSERT INTO financial_actions ({', '.join(rec)}) VALUES ({', '.join('?' for _ in rec)})", tuple(rec.values()))
            return "claimed", rec

        return self._tx(run)

    def record(self, key: str, receipt: FinancialReceipt, *, now: Optional[float] = None) -> None:
        """Write the action's current outcome. A terminal action is never rewritten (first terminal record wins)."""
        t = time.time() if now is None else now

        def run(c: sqlite3.Connection):
            row = c.execute("SELECT state FROM financial_actions WHERE key = ?", (key,)).fetchone()
            if row is None or row["state"] in ("applied", "not_applied", "failed"):
                return False
            c.execute("UPDATE financial_actions SET state = ?, receipt = ?, updated = ? WHERE key = ?",
                      (receipt.outcome.value, _json.dumps(receipt.to_dict(), default=str), t, key))
            return True

        self._tx(run)

    def request_reconciliation(self, key: str, *, requested_by: str, now: Optional[float] = None) -> bool:
        t = time.time() if now is None else now
        return bool(self._tx(lambda c: c.execute(
            "UPDATE financial_actions SET reconcile_requested_at = ?, reconcile_requested_by = ?, updated = ? WHERE key = ? AND state IN ('pending', 'unknown')",
            (t, requested_by[:200], t, key)).rowcount))

    def awaiting_reconciliation(self) -> List[Dict[str, Any]]:
        with contextlib.closing(self._ro()) as c:
            rows = c.execute("SELECT * FROM financial_actions WHERE state IN ('pending', 'unknown') ORDER BY updated").fetchall()
        return [dict(r) for r in rows]


# ── the kernel path ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Trigger:
    """Who runs a reconciliation or observation: the Mission Runtime reconciliation supervisor, or an authenticated, named operator."""
    kind: str                # "supervisor" | "operator"
    actor: str = ""

    def check(self) -> None:
        if self.kind == "supervisor":
            return
        if self.kind == "operator" and isinstance(self.actor, str) and len(self.actor.strip()) >= 2:
            return
        raise FinancialActionRefused("trigger_not_permitted",
                                     "reconciliation is run by the reconciliation supervisor or a named operator; anyone else may only request it (request_reconciliation)")


SUPERVISOR = Trigger("supervisor")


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


def _num(v: Any) -> Optional[int]:
    return v if _is_int(v) else None


class FinancialActions:
    """The kernel's refund path over ONE adapter instance (the probe token of a reconciliation lives in that instance)."""

    def __init__(self, adapter: Any, *, ledger: Optional[FinancialActionLedger] = None, provider: str = "",
                 on_event: Optional[Callable[[Dict[str, Any]], None]] = None, clock: Callable[[], float] = time.time) -> None:
        self._adapter = adapter
        self.provider = provider or str(getattr(adapter, "provider", ""))
        self._ledger = ledger
        self._on_event = on_event or (lambda ev: None)
        self._clock = clock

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

    def _refused(self, req: Optional[RefundRequest], reason: str, detail: str) -> FinancialReceipt:
        return FinancialReceipt(request=req, outcome=FinancialOutcome.NOT_APPLIED, reason=reason, provider=self.provider,
                                resolved_by="kernel", error=f"refused: {reason}: {detail}")

    def _ledger_or_refuse(self) -> FinancialActionLedger:
        if self._ledger is None:
            raise FinancialActionRefused("refund_pin_store_unconfigured", "no financial action ledger: the deployment's refund state location is not configured")
        return self._ledger

    # -- result mapping --
    def _classify(self, req: RefundRequest, res: Any, resolved_by: str) -> FinancialReceipt:
        ok = bool(getattr(res, "ok", False))
        data = getattr(res, "data", None)
        data = dict(data) if isinstance(data, Mapping) else {}
        raw = data.get("outcome")
        po = raw if isinstance(raw, str) else ""
        out = _OUTCOMES.get(po)
        reason = str(data.get("reason") or "")
        if out is None:
            out, reason = FinancialOutcome.UNKNOWN, f"unrecognised_provider_outcome:{po or 'none'}"
        elif (out is FinancialOutcome.APPLIED) != ok:
            out, reason = FinancialOutcome.UNKNOWN, f"inconsistent_provider_result:{po}"
        status = data.get("refund_status") or data.get("status") or ""
        return FinancialReceipt(request=req, outcome=out, reason=reason or po, provider=self.provider, provider_outcome=po,
                                provider_object_id=str(getattr(res, "provider_object_id", "") or ""),
                                refund_status=status if isinstance(status, str) else "", amount=_num(data.get("amount")),
                                currency=str(data.get("currency") or ""),
                                charge=data.get("charge") if isinstance(data.get("charge"), str) else "", resolved_by=resolved_by, error=str(getattr(res, "error", "") or ""),
                                verification=(VerificationState.PENDING if out is FinancialOutcome.PENDING else
                                              VerificationState.UNKNOWN if out is FinancialOutcome.UNKNOWN else VerificationState.NOT_APPLICABLE))

    def _read_refund(self, req: RefundRequest, refund_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """GET the refund by id (the adapter's ``observe``) and check it is OUR refund: id, key metadata, currency, amount (partial)."""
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

    def _finish(self, rc: FinancialReceipt) -> FinancialReceipt:
        if self._ledger is not None and rc.request is not None:
            self._ledger.record(rc.request.idempotency_key, rc, now=self._clock())
        if not rc.terminal:
            self._emit("FinancialOutcomeUnresolved", rc, needs=rc.needs)
        return rc

    # -- execute --
    def execute(self, request: RefundRequest, envelope: Optional[object]) -> FinancialReceipt:
        """Run the refund once. A refusal before the call is NOT_APPLIED (``resolved_by="kernel"``). An action already on record is NOT
        sent again: a terminal one returns its recorded receipt, a PENDING / UNKNOWN one returns its receipt (reconcile it instead)."""
        if not isinstance(request, RefundRequest):
            return self._refused(None, "invalid_request", "a RefundRequest built by the kernel is required")
        if request.provider != self.provider:
            return self._refused(request, "provider_mismatch", f"the request is for {request.provider}, the adapter is {self.provider}")
        bad = self._not_hardened()
        if bad:
            return self._refused(request, *bad)
        if envelope is None:
            return self._refused(request, "envelope_required", "a governed envelope is required for a refund")
        try:
            ledger = self._ledger_or_refuse()
            state, row = ledger.claim(request, now=self._clock())
        except FinancialActionRefused as e:
            return self._refused(request, e.reason, e.detail)
        if state == "existing" and row["state"] != "reserved":
            if row.get("receipt"):
                rc = FinancialReceipt.from_dict(_json.loads(row["receipt"]))
                return replace(rc, resolved_by="ledger") if rc.terminal else rc
            return FinancialReceipt(request=request, outcome=FinancialOutcome.UNKNOWN, reason="ledger_record_incomplete",
                                    provider=self.provider, resolved_by="ledger", verification=VerificationState.UNKNOWN)
        try:
            res = self._adapter.execute(REFUND_CAPABILITY, request.to_adapter_request(), envelope)
        except Exception as e:  # noqa: BLE001 - bytes may have left: never a clean refusal
            rc = FinancialReceipt(request=request, outcome=FinancialOutcome.UNKNOWN, reason="adapter_raised", provider=self.provider,
                                  error=f"outcome_unknown: the adapter raised {type(e).__name__}", verification=VerificationState.UNKNOWN)
            return self._finish(rc)
        return self._finish(self._verify(self._classify(request, res, "provider")))

    # -- the ask --
    def request_reconciliation(self, receipt: FinancialReceipt, *, requested_by: str) -> Optional[ReconciliationRequest]:
        """Anyone holding a PENDING / UNKNOWN receipt (an agent, the workflow) asks for reconciliation. Records the ask on the action and emits
        ``FinancialReconciliationRequested`` for the supervisor. Nothing is probed or sent here. ``None`` for a terminal receipt."""
        if receipt.terminal or receipt.request is None:
            return None
        who = str(requested_by or "").strip()[:200] or "unnamed"
        if self._ledger is not None:
            self._ledger.request_reconciliation(receipt.idempotency_key, requested_by=who, now=self._clock())
        ev = ReconciliationRequest("FinancialReconciliationRequested", receipt.idempotency_key, receipt.request.mission_id,
                                   receipt.request.action_id, receipt.outcome.value, receipt.reason, receipt.provider_object_id, who,
                                   self._clock())
        try:
            self._on_event(ev.to_dict())
        except Exception:  # noqa: BLE001
            pass
        return ev

    # -- supervisor / operator --
    def _same_request(self, receipt: FinancialReceipt, request: Optional[RefundRequest]) -> RefundRequest:
        req = receipt.request
        if req is None:
            raise FinancialActionRefused("invalid_receipt", "the receipt carries no request")
        if request is not None and request.digest != req.digest:
            raise FinancialActionRefused("request_changed", "reconciliation runs only for the receipt's own request")
        if self._ledger is not None:
            row = self._ledger.get(req.idempotency_key)
            if row is not None and row["request_digest"] != req.digest:
                raise FinancialActionRefused("request_changed", "the receipt's request differs from the one on record")
        return req

    def _probe(self, req: RefundRequest) -> Tuple[str, Any]:
        try:
            res = self._adapter.execute(REFUND_PROBE_CAPABILITY, req.to_adapter_request(), None)
        except Exception as e:  # noqa: BLE001
            return "inconclusive", f"probe_raised:{type(e).__name__}"
        data = getattr(res, "data", None)
        data = dict(data) if isinstance(data, Mapping) else {}
        return str(data.get("verdict") or "inconclusive"), res

    def _still(self, receipt: FinancialReceipt, reason: str) -> FinancialReceipt:
        return self._finish(replace(receipt, reason=reason, resolved_by=receipt.resolved_by))

    def observe(self, receipt: FinancialReceipt, *, trigger: Trigger = SUPERVISOR) -> FinancialReceipt:
        """Read-only (probe, GET only). A found refund gives its outcome; anything else leaves the receipt as it is. Never sends."""
        trigger.check()
        if receipt.terminal:
            return receipt
        req = self._same_request(receipt, None)
        verdict, res = self._probe(req)
        if verdict == "found":
            rc = self._classify(req, res, "probe")
            if rc.outcome is not FinancialOutcome.UNKNOWN:
                return self._finish(self._verify(rc))
            return self._still(receipt, rc.reason or "probe_found_unknown")
        return self._still(receipt, f"probe_{verdict}" if isinstance(verdict, str) else "probe_inconclusive")

    def reconcile(self, receipt: FinancialReceipt, envelope: Optional[object], *, trigger: Trigger = SUPERVISOR,
                  request: Optional[RefundRequest] = None) -> FinancialReceipt:
        """Probe-then-retry for an UNKNOWN receipt (contract section 3); a PENDING one is only observed. One adapter instance, one call."""
        trigger.check()
        if receipt.terminal:
            return receipt
        req = self._same_request(receipt, request)
        bad = self._not_hardened()
        if bad:
            return self._still(receipt, bad[0])
        verdict, res = self._probe(req)
        if verdict == "found":
            rc = self._classify(req, res, "probe")
            if rc.outcome is not FinancialOutcome.UNKNOWN:
                return self._finish(self._verify(rc))
            return self._still(receipt, rc.reason or "probe_found_unknown")
        if verdict != "absent":
            return self._still(receipt, f"probe_{verdict}")
        if receipt.outcome is FinancialOutcome.PENDING:
            return self._still(receipt, "absent_after_pending")       # the refund existed: absence is lag, never a reason to send
        token = (getattr(res, "data", None) or {}).get("probe_token")
        if not (isinstance(token, str) and token):
            return self._still(receipt, "probe_gave_no_token")
        if envelope is None:
            return self._still(receipt, "envelope_required")
        try:
            out = self._adapter.execute(REFUND_CAPABILITY, {**req.to_adapter_request(), "probe_token": token}, envelope)
        except Exception as e:  # noqa: BLE001
            return self._still(receipt, f"retry_raised:{type(e).__name__}")
        rc = self._classify(req, out, "probe_retry")
        self._emit("FinancialReconciliationRetried", rc, trigger=trigger.kind, actor=trigger.actor)
        return self._finish(self._verify(rc))

    def resolve_by_operator(self, receipt: FinancialReceipt, *, outcome: FinancialOutcome, actor: str, evidence: Mapping[str, Any],
                            provider_object_id: str = "") -> FinancialReceipt:
        """A named operator closes a PENDING / UNKNOWN action.

        * ``NOT_APPLIED`` needs a probe taken NOW that says ``absent`` and evidence of a provider-side check the operator attests to
          (kind ``provider_record`` / ``provider_log`` / ``bank_statement`` and a reference). The action is then closed for good: the pin
          stays, the ledger never runs this action_id again. A new refund goes through a new approved, superseding action.
        * ``APPLIED`` needs the refund's id, and a GET of that refund must show it is this action's SUCCEEDED refund.
        Anything else is refused (:class:`FinancialActionRefused`), and nothing changes."""
        Trigger("operator", actor).check()
        if receipt.terminal:
            raise FinancialActionRefused("already_terminal", "this action already has a final outcome")
        req = self._same_request(receipt, None)
        from agentic_os.mission.reconcile import ReconciliationError, validate_evidence  # noqa: PLC0415
        try:
            ev = validate_evidence(dict(evidence) if isinstance(evidence, Mapping) else evidence)
        except ReconciliationError as e:
            raise FinancialActionRefused("evidence_required", str(e)) from None
        who = actor.strip()[:200]
        if outcome is FinancialOutcome.NOT_APPLIED:
            if ev["kind"] not in _EVIDENCE_KINDS_FOR_NOT_APPLIED:
                raise FinancialActionRefused("evidence_required", f"a provider-side check is required (kind one of {list(_EVIDENCE_KINDS_FOR_NOT_APPLIED)})")
            verdict, _ = self._probe(req)
            if verdict != "absent":
                raise FinancialActionRefused("probe_not_absent", f"a probe now says {verdict!r}: not applied cannot be recorded")
            rc = FinancialReceipt(request=req, outcome=FinancialOutcome.NOT_APPLIED, reason="resolved_by_operator", provider=self.provider,
                                  provider_object_id=receipt.provider_object_id, resolved_by="operator",
                                  resolution={"actor": who, "evidence": ev, "probe": "absent", "at": self._clock(), "closed": True})
            return self._finish(rc)
        if outcome is FinancialOutcome.APPLIED:
            d, why = self._read_refund(req, provider_object_id)
            if d is None or d.get("status") != "succeeded":
                raise FinancialActionRefused("refund_not_verified", why or f"the refund's status is {d.get('status') if d else 'unknown'}")
            rc = FinancialReceipt(request=req, outcome=FinancialOutcome.APPLIED, reason="resolved_by_operator", provider=self.provider,
                                  provider_object_id=provider_object_id, refund_status="succeeded", amount=_num(d.get("amount")),
                                  currency=str(d.get("currency") or ""), verification=VerificationState.VERIFIED, resolved_by="operator",
                                  resolution={"actor": who, "evidence": ev, "verified_by": "GET refund", "at": self._clock()})
            return self._finish(rc)
        raise FinancialActionRefused("invalid_resolution", "an operator resolves to applied or not_applied")


def financial_actions_for(adapter: Any, *, env: Optional[Mapping[str, str]] = None,
                          on_event: Optional[Callable[[Dict[str, Any]], None]] = None) -> FinancialActions:
    """:class:`FinancialActions` over ``adapter`` with the deployment's shared ledger (``None`` ledger when no location is configured: every
    refund is then refused ``refund_pin_store_unconfigured``)."""
    try:
        ledger: Optional[FinancialActionLedger] = shared_action_ledger(env)
    except FinancialActionRefused:
        ledger = None
    return FinancialActions(adapter, ledger=ledger, on_event=on_event)
