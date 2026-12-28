"""Cross-system acceptance harness — the P0 gate for the Agentic Apps remake.

The user-level test, in one run:

    "Use the customer records in my database and the policies in my Drive to handle refund
    requests from WhatsApp, ask me on Slack before issuing a refund, and refund the original
    payment."

The refund leg's provider is a parameter (default Stripe) and the refund runs only through the
kernel's financial path (:mod:`.financial`). Polar refunds are refused until Polar's own refund
hardening lands in redevops-connectors (it has no derived idempotency key, pin store or probe).

It composes everything built: **actions** (Apps, via the same ``AdapterPort`` duck-type as
``execution.py``) + **evidence** (Sources) + a **governed approval gate** + **verification**
+ a **Projects projection**. It is a harness, not a hard-coded demo — every external leg is
injected, so it runs deterministically with fakes *and* live by injecting real
adapters/connectors.

Two invariants make it the freeze gate:

* **The money leg cannot move without approval.** ``billing.refund.execute`` runs only when a
  human ``approved`` decision is True *and* ``execute_writes`` is on (a sandbox); otherwise it
  is WITHHELD or halts AWAITING_APPROVAL — never executed. Safe by default. A pending or
  unknown refund outcome is HELD, never reported as executed or failed, and the run does not pass.
* **A missing provider/source ABSTAINS, it does not fail.** So the harness is green today on
  the connected legs (Slack action, Postgres evidence) and becomes fully live as Google Drive
  and WhatsApp are provisioned, with no change to the harness.

``run_acceptance`` returns an :class:`AcceptanceReport` whose ``to_projection`` renders the
Mission the way Projects does (steps + evidence + verdict), closing the loop.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple


class LegStatus(str, Enum):
    EXECUTED = "executed"          # an action ran and returned ok
    VERIFIED = "verified"          # a write was re-observed successfully
    RETRIEVED = "retrieved"        # evidence was gathered from a source
    AWAITING_APPROVAL = "awaiting_approval"   # halted at the human gate
    WITHHELD = "withheld"          # approved, but not executed (safe mode — would move money)
    REJECTED = "rejected"          # a human declined (a correct outcome, not a failure)
    ABSTAINED = "abstained"        # provider/source not connected — skipped cleanly
    HELD = "held"                  # the money leg's outcome is pending or unknown: not failed, never re-run; reconciled by the kernel
    REFUSED = "refused"            # an unexpected failure (the only status that fails the gate)


@dataclass(frozen=True)
class LegResult:
    name: str
    kind: str              # "action" | "evidence"
    status: LegStatus
    provider: str = ""
    capability: str = ""
    tier: int = 0
    detail: str = ""
    why: str = ""
    object_id: str = ""
    refs: Tuple[dict, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "status": self.status.value,
                "provider": self.provider, "capability": self.capability, "tier": self.tier,
                "detail": self.detail, "why": self.why, "object_id": self.object_id,
                "refs": list(self.refs)}


@dataclass(frozen=True)
class AcceptanceReport:
    legs: Tuple[LegResult, ...]
    evidence: Tuple[dict, ...]
    goal: str = ""
    approved: Optional[bool] = None

    # ── verdict: the P0 predicate ────────────────────────────────────────────────
    @property
    def refused(self) -> Tuple[LegResult, ...]:
        return tuple(l for l in self.legs if l.status is LegStatus.REFUSED)

    @property
    def gate_enforced(self) -> bool:
        """The money leg never executed without an explicit human approval."""
        refund = next((l for l in self.legs if l.capability == "billing.refund.execute"), None)
        if refund is None:
            return True
        return refund.status not in (LegStatus.EXECUTED, LegStatus.HELD) or self.approved is True

    @property
    def held(self) -> Tuple[LegResult, ...]:
        return tuple(l for l in self.legs if l.status is LegStatus.HELD)

    @property
    def passed(self) -> bool:
        # The composition holds: nothing refused unexpectedly, nothing left with an unresolved money outcome, and the gate held.
        return not self.refused and not self.held and self.gate_enforced

    def to_projection(self) -> Dict[str, Any]:
        """Render like the Projects Mission detail (steps + context_used + verdict)."""
        return {
            "goal": self.goal,
            "steps": [l.to_dict() for l in self.legs if l.kind == "action"],
            "context_used": [l.to_dict() for l in self.legs if l.kind == "evidence"],
            "evidence": list(self.evidence),
            "verdict": {"passed": self.passed, "gate_enforced": self.gate_enforced,
                        "refused": [l.name for l in self.refused],
                        "held": [l.name for l in self.held],
                        "abstained": [l.name for l in self.legs if l.status is LegStatus.ABSTAINED],
                        "evidence_count": sum(int(r.get("record_count", len(r.get("refs", []))) or 0)
                                              for r in self.evidence)},
        }


def _ok(res: Any) -> bool:
    return bool(getattr(res, "ok", False))


def run_acceptance(
    *,
    actions: Mapping[str, Any],
    evidence: Optional[Mapping[str, Any]] = None,
    approved: Optional[bool] = None,
    envelope: Optional[object] = None,
    execute_writes: bool = False,
    requests: Optional[Mapping[str, Mapping[str, Any]]] = None,
    goal: str = ("Use DB customer records + Drive policies to handle WhatsApp refund requests, "
                 "ask on Slack before refunding, refund the original payment."),
    refund_provider: str = "stripe",
    mission_id: Optional[str] = None,
    financial: Optional[Callable[[Any], Any]] = None,
    approvals: Optional[Any] = None,
) -> AcceptanceReport:
    """Run the refund Mission across whatever is connected.

    - ``actions``: provider id → an ``AdapterPort`` (``.execute``/``.observe``). Absent = not
      connected → that leg ABSTAINS.
    - ``evidence``: source name → an object exposing ``.refs`` (and optionally ``.record_count``
      / ``.observed_at`` / ``.label``). Absent = not connected → that evidence leg ABSTAINS.
    - ``approved``: the SIMULATED human decision at the Slack gate (None halts; False rejects; True lets
      the refund leg proceed to the financial path). It authorises no money: the refund also needs
      an approval record that ``approvals`` (an :class:`.financial.ApprovalVerifier`) confirms for
      exactly this refund; the Slack approval REQUEST's message id is never an approval.
    - ``execute_writes``: safety switch — the refund is WITHHELD unless this is True (a sandbox).
    - ``envelope``: the GovernedEnvelope every write runs under.
    - ``refund_provider``: the provider the refund leg uses (default ``stripe``). The refund runs ONLY through the kernel's financial path
      (:mod:`.financial`): identity from ``mission_id`` (REQUIRED for the refund leg: the caller's mission/run id, never a constant) +
      the action ``issue-refund``, explicit amount / currency / original charge / ``plan_digest`` / ``approval_ref`` from
      ``requests["billing.refund.execute"]``. A pending or unknown outcome, or a failure of the financial path itself, is HELD (the run
      does not pass). Polar refunds are REFUSED until Polar's own refund hardening lands.
    - ``financial(adapter)``: builds the financial path (default: the deployment's shared ledger, with ``approvals``).
    """
    ev = dict(evidence or {})
    req = dict(requests or {})
    legs: List[LegResult] = []
    evidence_out: List[dict] = []

    def request_for(cap: str, default: Dict[str, Any]) -> Dict[str, Any]:
        return dict(req.get(cap, default))

    def action_leg(name: str, provider: str, capability: str, tier: int, write: bool,
                   why: str, request: Dict[str, Any]) -> LegResult:
        adapter = actions.get(provider)
        if adapter is None:
            return LegResult(name, "action", LegStatus.ABSTAINED, provider, capability, tier,
                             f"{provider} not connected — abstained", why)
        try:
            res = adapter.execute(capability, request, envelope if write else None)
        except Exception as e:  # a live adapter blew up — a real failure
            return LegResult(name, "action", LegStatus.REFUSED, provider, capability, tier,
                             f"error: {type(e).__name__}: {e}", why)
        if _ok(res):
            return LegResult(name, "action", LegStatus.EXECUTED, provider, capability, tier,
                             "ok", why, object_id=str(getattr(res, "provider_object_id", "") or ""))
        return LegResult(name, "action", LegStatus.REFUSED, provider, capability, tier,
                         f"not ok: {getattr(res, 'error', '') or 'unknown'}", why)

    # 1. intake — read the request on the channel it arrived
    legs.append(action_leg("Intake WhatsApp message", "whatsapp_business", "chat.message.read", 2,
                           False, "read the customer's message on the channel it arrived",
                           request_for("chat.message.read", {"limit": 1})))
    # 2. identify — record/find the customer in the CRM
    legs.append(action_leg("Identify customer", "hubspot", "crm.contact.upsert", 2, True,
                           "identify and record the customer in the CRM",
                           request_for("crm.contact.upsert", {"email": "sarah@example.com"})))
    # 3. find the order to refund (read-only)
    lookup = _ORDER_LOOKUP.get(refund_provider, ("Find order", "billing.order.find"))
    legs.append(action_leg(lookup[0], refund_provider, lookup[1], 1, False,
                           "find the payment that will be refunded",
                           request_for(lookup[1], {})))

    # 4. evidence — the Sources half (DB customer records + Drive policy)
    for name, src_key, why in (("Customer records (DB)", "db",
                                "scoped SQL against the live source — query in place, no ingest"),
                               ("Refund policy (Drive)", "policy",
                                "vector retrieval over indexed policy files")):
        src = ev.get(src_key)
        if src is None:
            legs.append(LegResult(name, "evidence", LegStatus.ABSTAINED, detail=f"{src_key} source not connected", why=why))
            continue
        refs = tuple(dict(r) for r in getattr(src, "refs", ()) or ())
        rec = {"source": src_key, "provider": getattr(src, "provider", ""), "refs": [r for r in refs]}
        if getattr(src, "record_count", None) is not None:
            rec["record_count"] = src.record_count
        if getattr(src, "observed_at", None):
            rec["observed_at"] = src.observed_at
        evidence_out.append(rec)
        legs.append(LegResult(name, "evidence", LegStatus.RETRIEVED, provider=getattr(src, "provider", ""),
                              detail=(f"{src.record_count} records retrieved" if getattr(src, "record_count", None) is not None
                                      else f"{len(refs)} items"), why=why, refs=refs))

    # 5. approval — the governed human gate
    approval_req = request_for("approval.request", {"channel": "#first-project",
                                                    "text": "Approve refund for Sarah Chen ($129)?"})
    approval_leg = action_leg("Request approval", "slack", "approval.request", 3, True,
                              "policy requires a human to approve before money moves", approval_req)
    legs.append(approval_leg)

    # 6. refund — the money move, gated on approval, safe by default, and only through the kernel's financial path
    refund_leg, receipt = _refund_leg(actions, refund_provider, approved, execute_writes, envelope,
                                      dict(req.get("billing.refund.execute", {})), mission_id=mission_id,
                                      financial=financial, approvals=approvals)
    legs.append(refund_leg)

    # 7. verify — the financial path re-read the refund by id (a GET); report what it found
    if refund_leg.status is LegStatus.EXECUTED and receipt is not None:
        from .business.receipts import VerificationState  # noqa: PLC0415
        verified = receipt.verification is VerificationState.VERIFIED
        legs.append(LegResult("Verify refund", "action",
                              LegStatus.VERIFIED if verified else LegStatus.REFUSED, refund_provider,
                              "billing.refund.observe", 1,
                              "re-read the refund to confirm it landed" if verified else f"could not verify ({receipt.verification.value})",
                              why="verification — a write is not done until re-observed", object_id=receipt.provider_object_id))

    # 8. reply — tell the customer
    legs.append(action_leg("Reply to customer", "whatsapp_business", "chat.message.send", 3, True,
                           "close the loop with the customer",
                           request_for("chat.message.send", {"channel": "sarah", "text": "Your refund is on its way."})))

    return AcceptanceReport(legs=tuple(legs), evidence=tuple(evidence_out), goal=goal, approved=approved)


#: the read-only lookup of the payment a refund will return money to, per refund provider
_ORDER_LOOKUP = {"stripe": ("Find charge", "billing.charge.find"), "polar": ("Find order", "billing.order.find")}
REFUND_ACTION_ID = "issue-refund"


def _refund_leg(actions: Mapping[str, Any], provider: str, approved: Optional[bool], execute_writes: bool,
                envelope: Optional[object], inputs: Dict[str, Any], *, mission_id: Optional[str],
                financial: Optional[Callable[[Any], Any]], approvals: Optional[Any]) -> Tuple[LegResult, Any]:
    from .financial import (FinancialActionRefused, FinancialOutcome, RefundRequest, UNHARDENED_REFUND_PROVIDERS,  # noqa: PLC0415
                            financial_actions_for)
    name, cap, tier, why = ("Issue refund", "billing.refund.execute", 4,
                            "move money — runs only after approval, through the kernel's financial path, then verified")
    if provider not in actions:
        return LegResult(name, "action", LegStatus.ABSTAINED, provider, cap, tier,
                         f"{provider} not connected — abstained", why), None
    if provider in UNHARDENED_REFUND_PROVIDERS:
        return LegResult(name, "action", LegStatus.REFUSED, provider, cap, tier,
                         f"refused: provider_not_hardened: {UNHARDENED_REFUND_PROVIDERS[provider]}", why), None
    if approved is None:
        return LegResult(name, "action", LegStatus.AWAITING_APPROVAL, provider, cap, tier,
                         "halted — waiting for human approval in Slack", why), None
    if approved is False:
        return LegResult(name, "action", LegStatus.REJECTED, provider, cap, tier,
                         "a human declined — no money moved", why), None
    if not execute_writes:
        return LegResult(name, "action", LegStatus.WITHHELD, provider, cap, tier,
                         "approved, but withheld — real money; set execute_writes (sandbox) to run", why), None
    adapter = actions[provider]
    if not mission_id:
        return LegResult(name, "action", LegStatus.REFUSED, provider, cap, tier,
                         "refused: mission_id_required: the refund leg needs the caller's mission id (a constant would give every refund one key)",
                         why), None
    try:
        request = RefundRequest.from_inputs(inputs, mission_id=mission_id, action_id=REFUND_ACTION_ID, provider=provider)
    except FinancialActionRefused as e:
        return LegResult(name, "action", LegStatus.REFUSED, provider, cap, tier, f"refused: {e.reason}: {e.detail}", why), None
    try:
        build = financial or (lambda a: financial_actions_for(a, approvals=approvals))
        receipt = build(adapter).execute(request, envelope)
    except Exception as e:  # noqa: BLE001 - the financial path itself failed: the refund may have been sent, so it is HELD, never failed
        return LegResult(name, "action", LegStatus.HELD, provider, cap, tier,
                         f"held: outcome unknown, the financial path raised {type(e).__name__} — do not refund again; reconcile", why), None
    oid = receipt.provider_object_id
    if receipt.outcome is FinancialOutcome.APPLIED:
        return LegResult(name, "action", LegStatus.EXECUTED, provider, cap, tier, "refund applied", why, object_id=oid), receipt
    if not receipt.terminal:
        return LegResult(name, "action", LegStatus.HELD, provider, cap, tier,
                         f"held: {receipt.outcome.value} ({receipt.reason}): {receipt.needs} — do not refund again", why,
                         object_id=oid), receipt
    return LegResult(name, "action", LegStatus.REFUSED, provider, cap, tier,
                     f"refund {receipt.outcome.value}: {receipt.reason or receipt.error or 'unknown'}", why, object_id=oid), receipt
