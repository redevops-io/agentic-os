"""Deal-to-cash — the cross-system Mission: closed-won deal -> invoice -> payment status -> follow-up or exception.

Provider-neutral and deterministic, like the Receivables Mission it extends (:mod:`.missions`): it reasons over canonical objects only
(:class:`Deal`, :class:`InvoiceRecord`, :class:`~.contracts.Payment`, :class:`~.contracts.Contact`) and never touches provider JSON, so
the same Mission runs over HubSpot + Stripe / QuickBooks / Xero (or HubSpot's own invoices and commerce payments). The normalizers at
the bottom turn each provider's payload into those objects; they are checked against SYNTHETIC payloads written from the public API
references, not against any live account.

What it does, in order
  1. :func:`reconcile_deals` classifies every closed-won deal (``WON_NOT_BILLED``, ``LINK_UNCONFIRMED``, ``AMOUNT_MISMATCH``,
     ``PAYMENT_RECORD_MISMATCH``, ``OVERDUE``, ``BILLED_NOT_DUE``, ``PAID_DEAL_NOT_UPDATED``, ``PAID_RECONCILED``, ...) with the evidence
     digests behind the verdict. Linking a deal to an invoice needs an EXPLICIT reference (the deal id in the invoice's reference field,
     or HubSpot's own deal-invoice association). A look-alike (same customer, same amount) is only ever ``LINK_UNCONFIRMED``: it is
     surfaced for a person to confirm and is never written back.
  2. :func:`propose_writebacks` turns findings into proposals: a deal-property update, a task, optionally a draft invoice, plus the
     existing Receivables follow-up draft for overdue balances. Each proposal binds its exact content (``content_digest``) and carries a
     stable ``idempotency_key``. Nothing is executed here: execution is :mod:`.deal_to_cash_run`, behind approval.

Ranking is arithmetic on amounts and ages (materiality = outstanding x days overdue), exactly like the Receivables Mission. There is NO
learned ranking and no outcome feedback: HubSpot's Developer Terms (B.8) bar using Customer Data to "calibrate model behavior, or improve
model performance", so ``runtime_adaptive_learning`` for HubSpot is PROHIBITED in ``provider_data_use.yaml`` and the gate denies it.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, ClassVar, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from agentic_os.integration.accounting_contract import to_minor

from .contracts import BusinessObject, Contact, Opportunity, Payment, Provenance, Receivable, Invoice
from .normalize import register_normalizer

# ── closed vocabularies ────────────────────────────────────────────────────────────────────────────────
WON_NOT_BILLED = "WON_NOT_BILLED"
WON_WITHIN_GRACE = "WON_WITHIN_GRACE"
LINK_UNCONFIRMED = "LINK_UNCONFIRMED"
AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
PAYMENT_RECORD_MISMATCH = "PAYMENT_RECORD_MISMATCH"
OVERDUE = "OVERDUE"
BILLED_NOT_DUE = "BILLED_NOT_DUE"
PAID_DEAL_NOT_UPDATED = "PAID_DEAL_NOT_UPDATED"
PAID_RECONCILED = "PAID_RECONCILED"
CATEGORIES = (LINK_UNCONFIRMED, WON_NOT_BILLED, AMOUNT_MISMATCH, PAYMENT_RECORD_MISMATCH, OVERDUE, BILLED_NOT_DUE,
              PAID_DEAL_NOT_UPDATED, PAID_RECONCILED, WON_WITHIN_GRACE)      # precedence order: the first that applies is primary
#: Categories that need a person (an exception), as opposed to informational states.
EXCEPTIONS = frozenset({LINK_UNCONFIRMED, WON_NOT_BILLED, AMOUNT_MISMATCH, PAYMENT_RECORD_MISMATCH, OVERDUE})

#: ``redevops_payment_status`` values written to the deal.
STATUS_NOT_BILLED, STATUS_BILLED, STATUS_PARTIAL, STATUS_PAID, STATUS_OVERDUE, STATUS_REVIEW = (
    "not_billed", "billed", "partially_paid", "paid", "overdue", "needs_review")

_PAID_PAYMENT_STATUSES = frozenset({"succeeded", "paid", "completed", "settled"})
_DEAL_REF = re.compile(r"(?:hubspot[\s:/_-]*deal[\s:/_-]*|hs-deal-)(\d{1,20})", re.I)


# ── canonical objects this Mission adds ─────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Deal(Opportunity):
    """A CRM deal. ``Opportunity`` already has stage, amount, currency and close date; this adds what deal-to-cash needs."""
    KIND: ClassVar[str] = "crm.deal"
    pipeline: str = ""
    owner_ref: str = ""
    is_closed_won: bool = False
    contact_refs: Tuple[str, ...] = ()
    company_refs: Tuple[str, ...] = ()
    line_item_count: int = 0
    line_item_total_cents: int = 0
    payment_status_marker: str = ""                 # the value of the write-back property as read (what a write is checked against)
    invoice_ref_marker: str = ""
    exception_marker: str = ""
    crm_invoice_refs: Tuple[str, ...] = ()          # invoices the CRM itself associates to the deal


@dataclass(frozen=True)
class InvoiceRecord(Invoice):
    """An invoice from any billing system, plus the facts needed to link and judge it."""
    amount_known: bool = True                       # False: the provider did not give a usable total (never treated as zero)
    deal_refs: Tuple[str, ...] = ()                 # CRM deal ids this invoice EXPLICITLY references
    reference: str = ""                             # the free-text reference the deal id was read from


# ── findings ───────────────────────────────────────────────────────────────────────────────────────────
def _digest(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(obj, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()[:24]


@dataclass(frozen=True)
class DealFinding:
    deal: Deal
    category: str
    flags: Tuple[str, ...]                          # every category that applies, primary first
    invoices: Tuple[InvoiceRecord, ...]
    payments: Tuple[Payment, ...]
    candidates: Tuple[InvoiceRecord, ...]           # look-alike invoices (never linked automatically)
    billed_cents: int
    paid_cents: int
    outstanding_cents: int
    days_overdue: int
    materiality_cents: int
    desired_status: str
    reasons: Tuple[str, ...]

    @property
    def deal_ref(self) -> str:
        return self.deal.prov.provider_ref

    @property
    def evidence_refs(self) -> Tuple[str, ...]:
        return tuple([self.deal.digest()] + [i.digest() for i in self.invoices] + [p.digest() for p in self.payments]
                     + [c.digest() for c in self.candidates])

    @property
    def needs_attention(self) -> bool:
        return bool(set(self.flags) & EXCEPTIONS)

    def explain(self) -> dict:
        return {"deal": self.deal_ref, "category": self.category, "flags": list(self.flags), "currency": self.deal.currency,
                "deal_amount_cents": self.deal.amount_cents, "billed_cents": self.billed_cents, "paid_cents": self.paid_cents,
                "outstanding_cents": self.outstanding_cents, "days_overdue": self.days_overdue,
                "materiality_cents": self.materiality_cents, "desired_status": self.desired_status, "reasons": list(self.reasons),
                "invoices": [i.prov.provider_ref for i in self.invoices], "candidates": [c.prov.provider_ref for c in self.candidates],
                "evidence_refs": list(self.evidence_refs)}


def _day(text: str) -> Optional[date]:
    try:
        return datetime.strptime(str(text or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _days_between(later: str, earlier: str) -> int:
    a, b = _day(later), _day(earlier)
    return (a - b).days if a and b else 0


def _email_domain(email: str) -> str:
    return email.split("@", 1)[1].lower() if "@" in email else ""


def reconcile_deals(
    evidence: Sequence[BusinessObject], *, today: str, grace_days: int = 7, tolerance_cents: int = 0,
) -> Tuple[DealFinding, ...]:
    """Classify each closed-won deal. ``today`` is an ISO date (no clock is read, so a run is reproducible from its inputs).

    Order of the result: attention-needing findings first by materiality (descending), then the rest, ties by deal id."""
    deals = [o for o in evidence if isinstance(o, Deal) and o.is_closed_won]
    invoices = [o for o in evidence if isinstance(o, InvoiceRecord)]
    payments = [o for o in evidence if isinstance(o, Payment)]
    contacts = {o.prov.provider_ref: o for o in evidence if isinstance(o, Contact)}
    pay_by_invoice: Dict[str, List[Payment]] = {}
    for p in payments:
        pay_by_invoice.setdefault(p.invoice_ref, []).append(p)

    out: List[DealFinding] = []
    for deal in deals:
        ref = deal.prov.provider_ref
        linked = [i for i in invoices if ref in i.deal_refs or (i.prov.provider == "hubspot" and i.prov.provider_ref in deal.crm_invoice_refs)]
        drafts = [i for i in linked if i.status == "draft"]
        live = [i for i in linked if i.status not in ("void", "draft")]      # a draft is not billing: nothing was sent
        reasons: List[str] = []
        flags: List[str] = []
        cands: List[InvoiceRecord] = []
        age = _days_between(today, deal.close_date)
        billed = paid = outstanding = days_over = 0
        all_pay: List[Payment] = []

        if not live:
            emails = {contacts[c].email.lower() for c in deal.contact_refs if c in contacts and contacts[c].email}
            domains = {_email_domain(e) for e in emails} - {""}
            for i in invoices:
                if i.deal_refs or i.status in ("void", "draft") or i in linked:
                    continue
                same_money = (i.amount_known and i.currency.lower() == deal.currency.lower()
                              and abs(i.amount_cents - deal.amount_cents) <= tolerance_cents)
                who = (i.customer_ref or "").lower()
                if same_money and (who in emails or (who and _email_domain(who) in domains)):
                    cands.append(i)
            if cands:
                flags.append(LINK_UNCONFIRMED)
                reasons.append(f"{len(cands)} invoice(s) look like this deal (same customer, amount and currency) but none references it: "
                               "a person must confirm")
            elif age > grace_days:
                flags.append(WON_NOT_BILLED)
                why = " (only a draft invoice does)" if drafts else (" (only void invoice(s) do)" if linked else "")
                reasons.append(f"closed won {age} days ago and no sent invoice references this deal{why}")
            else:
                flags.append(WON_WITHIN_GRACE)
                reasons.append(f"closed won {age} day(s) ago, inside the {grace_days}-day billing grace")
        else:
            unknown = [i for i in live if not i.amount_known]
            billed = sum(i.amount_cents for i in live if i.amount_known)
            if unknown:
                flags.append(AMOUNT_MISMATCH)
                reasons.append(f"{len(unknown)} invoice(s) have no usable total: the billed amount cannot be checked against the deal")
            elif deal.currency == "" or any(i.currency.lower() != deal.currency.lower() for i in live):
                flags.append(AMOUNT_MISMATCH)
                reasons.append("invoice currency differs from the deal's (or the deal has none): amounts are not compared")
            elif deal.amount_cents and abs(billed - deal.amount_cents) > tolerance_cents:
                flags.append(AMOUNT_MISMATCH)
                reasons.append(f"billed {billed} differs from the deal amount {deal.amount_cents} {deal.currency} by {billed - deal.amount_cents}")
            for i in live:
                label = i.number or i.prov.provider_ref
                pays = [p for p in pay_by_invoice.get(i.prov.provider_ref, []) if p.status.lower() in _PAID_PAYMENT_STATUSES]
                all_pay += pays
                psum = sum(p.amount_cents for p in pays)
                eff = psum if pays else i.amount_paid_cents
                if pays and psum != i.amount_paid_cents:
                    flags.append(PAYMENT_RECORD_MISMATCH)
                    reasons.append(f"invoice {label}: payment records total {psum} but the invoice reports {i.amount_paid_cents} paid")
                if i.amount_known and i.status == "paid" and eff < i.amount_cents:
                    flags.append(PAYMENT_RECORD_MISMATCH)
                    reasons.append(f"invoice {label} is marked paid but only {eff} of {i.amount_cents} is evidenced")
                if i.amount_known and i.status == "open" and i.amount_cents and eff >= i.amount_cents:
                    flags.append(PAYMENT_RECORD_MISMATCH)
                    reasons.append(f"invoice {label} is still open but {eff} of {i.amount_cents} has been received")
                if i.amount_known and eff > i.amount_cents:
                    flags.append(PAYMENT_RECORD_MISMATCH)
                    reasons.append(f"invoice {label} shows {eff} received against a total of {i.amount_cents}")
                if not i.status:
                    flags.append(PAYMENT_RECORD_MISMATCH)
                    reasons.append(f"invoice {label} has a status this Mission does not recognise")
                paid += eff
                owed = max(i.amount_cents - eff, 0) if i.amount_known and i.status in ("open", "uncollectible") else 0
                outstanding += owed
                if owed and i.due_date and _days_between(today, i.due_date) > 0:
                    days_over = max(days_over, _days_between(today, i.due_date))
            if outstanding and days_over:
                flags.append(OVERDUE)
                reasons.append(f"{outstanding} {deal.currency} outstanding, {days_over} days past due")
            elif outstanding:
                flags.append(BILLED_NOT_DUE)
                reasons.append(f"{outstanding} {deal.currency} outstanding, not yet due")
            if not outstanding and all(i.status == "paid" for i in live) and not ({AMOUNT_MISMATCH, PAYMENT_RECORD_MISMATCH} & set(flags)):
                if deal.payment_status_marker != STATUS_PAID:
                    flags.append(PAID_DEAL_NOT_UPDATED)
                    reasons.append(f"paid in full ({paid} {deal.currency}) but the deal still says {deal.payment_status_marker or 'nothing'}")
                else:
                    flags.append(PAID_RECONCILED)
            if outstanding and deal.payment_status_marker == STATUS_PAID:
                reasons.append("the deal says paid but a balance is outstanding: the marker is stale")

        flags = list(dict.fromkeys(sorted(flags, key=CATEGORIES.index)))
        if not flags:                                  # nothing positively established: never report "reconciled" by default
            flags = [PAYMENT_RECORD_MISMATCH]
            reasons.append("the invoices could not be classified")
        category = flags[0]
        desired = _desired_status(category, flags, billed, paid, outstanding)
        weight = outstanding if outstanding else (deal.amount_cents if category in (WON_NOT_BILLED, LINK_UNCONFIRMED) else 0)
        out.append(DealFinding(deal=deal, category=category, flags=tuple(flags), invoices=tuple(live), payments=tuple(all_pay),
                               candidates=tuple(cands), billed_cents=billed, paid_cents=paid, outstanding_cents=outstanding,
                               days_overdue=days_over, materiality_cents=weight * max(days_over or age, 1), desired_status=desired,
                               reasons=tuple(reasons)))
    out.sort(key=lambda f: (not f.needs_attention, -f.materiality_cents, f.deal_ref))
    return tuple(out)


def _desired_status(category: str, flags: Sequence[str], billed: int, paid: int, outstanding: int) -> str:
    if category in (LINK_UNCONFIRMED, AMOUNT_MISMATCH, PAYMENT_RECORD_MISMATCH):
        return STATUS_REVIEW
    if category in (WON_NOT_BILLED, WON_WITHIN_GRACE):
        return STATUS_NOT_BILLED
    if OVERDUE in flags:
        return STATUS_OVERDUE
    if category in (PAID_DEAL_NOT_UPDATED, PAID_RECONCILED):
        return STATUS_PAID
    return STATUS_PARTIAL if paid and outstanding else STATUS_BILLED


def receivables_from_findings(findings: Sequence[DealFinding], *, today: str) -> Tuple[Receivable, ...]:
    """The canonical Receivables of overdue deals, so the existing Receivables Mission (``investigate_receivables`` /
    ``propose_followups``) can rank them and draft the follow-up e-mail. ``customer_ref`` is the deal's CRM contact id, which is how
    that Mission links a receivable to its Contact."""
    out: List[Receivable] = []
    for f in findings:
        if OVERDUE not in f.flags:
            continue
        for i in f.invoices:
            eff = sum(p.amount_cents for p in f.payments if p.invoice_ref == i.prov.provider_ref) or i.amount_paid_cents
            owed = max(i.amount_cents - eff, 0)
            late = _days_between(today, i.due_date) if i.due_date else 0
            if i.status == "open" and i.amount_known and owed and late > 0:
                out.append(Receivable(prov=Provenance(i.prov.provider, i.prov.provider_ref, i.prov.evidence_refs, i.prov.observed_at, i.prov.known_at),
                                      invoice_ref=i.prov.provider_ref,
                                      customer_ref=(f.deal.contact_refs[0] if f.deal.contact_refs else i.customer_ref),
                                      amount_outstanding_cents=owed, currency=i.currency, days_overdue=late))
    return tuple(out)


# ── proposals ──────────────────────────────────────────────────────────────────────────────────────────
KIND_DEAL_UPDATE, KIND_TASK, KIND_NOTE, KIND_INVOICE_DRAFT = "deal_update", "task", "note", "invoice_draft"
_CAPABILITY_FOR = {KIND_DEAL_UPDATE: "crm.deal.update", KIND_TASK: "crm.task.create", KIND_NOTE: "crm.note.create",
                   KIND_INVOICE_DRAFT: "commerce.invoice.draft.create"}
_TIER_FOR = {KIND_DEAL_UPDATE: 3, KIND_TASK: 2, KIND_NOTE: 2, KIND_INVOICE_DRAFT: 3}


@dataclass(frozen=True)
class WritebackProposal:
    """One governed write, drafted and NOT executed. Approval binds ``content_digest()``: editing ``request`` (or anything it is made of)
    changes the digest and the approval no longer applies. ``idempotency_key`` is stable across re-runs of the same finding, so a second
    run proposes the same key and the executor and the provider can recognise it as the same write."""
    deal_ref: str
    kind: str
    category: str
    request: Mapping[str, Any]
    reasons: Tuple[str, ...] = ()
    evidence_refs: Tuple[str, ...] = ()
    provider: str = "hubspot"

    @property
    def capability(self) -> str:
        return _CAPABILITY_FOR[self.kind]

    @property
    def tier(self) -> int:
        return _TIER_FOR[self.kind]

    def content_digest(self) -> str:
        return _digest({"provider": self.provider, "capability": self.capability, "request": self.request})

    @property
    def idempotency_key(self) -> str:
        return "rdo-" + hashlib.sha256(f"{self.provider}|{self.deal_ref}|{self.kind}|{self.category}|{self.content_digest()}".encode()).hexdigest()[:24]

    @property
    def proposal_id(self) -> str:
        return "wbp_" + self.idempotency_key[4:16]

    def as_request(self) -> dict:
        """What the adapter receives: the request plus the idempotency key (kinds that use one)."""
        req = dict(self.request)
        if self.kind in (KIND_TASK, KIND_NOTE):
            req["idempotency_key"] = self.idempotency_key
        return req

    def describe(self) -> dict:
        return {"proposal_id": self.proposal_id, "deal": self.deal_ref, "kind": self.kind, "capability": self.capability, "tier": self.tier,
                "category": self.category, "request": dict(self.request), "reasons": list(self.reasons),
                "content_digest": self.content_digest(), "idempotency_key": self.idempotency_key, "requires_approval": True}


@dataclass(frozen=True)
class ProposalConfig:
    engagement_writes: bool = False     # propose tasks (HubSpot's task scope is not confirmed on the official scopes page)
    hubspot_invoicing: bool = False     # propose a DRAFT invoice for a won-and-unbilled deal (only if billing is done in HubSpot)
    mark_informational: bool = False    # also write the status marker for informational states (BILLED_NOT_DUE ...)


def propose_writebacks(findings: Sequence[DealFinding], *, config: ProposalConfig = ProposalConfig()) -> Tuple[WritebackProposal, ...]:
    out: List[WritebackProposal] = []
    for f in findings:
        d = f.deal
        ref = f.deal_ref
        # 1. the deal's status marker (the write-back that makes HubSpot reflect reality). Skipped when it already does.
        wanted: Dict[str, str] = {"redevops_payment_status": f.desired_status,
                                  "redevops_invoice_ref": ",".join(sorted(i.number or i.prov.provider_ref for i in f.invoices)),
                                  "redevops_exception": f.category if f.needs_attention else ""}
        current = {"redevops_payment_status": d.payment_status_marker, "redevops_invoice_ref": d.invoice_ref_marker,
                   "redevops_exception": d.exception_marker}
        changed = {k: v for k, v in wanted.items() if v != current[k]}
        informational = not f.needs_attention and f.category not in (PAID_DEAL_NOT_UPDATED,)
        if changed and (not informational or config.mark_informational) and not (f.category == WON_WITHIN_GRACE):
            out.append(WritebackProposal(ref, KIND_DEAL_UPDATE, f.category,
                                         {"deal_id": ref, "properties": changed, "expected": {k: current[k] for k in changed}},
                                         reasons=f.reasons, evidence_refs=f.evidence_refs))
        # 2. the follow-up a person acts on
        if config.engagement_writes and f.needs_attention:
            subject, body = _task_text(f)
            out.append(WritebackProposal(ref, KIND_TASK, f.category,
                                         {"deal_id": ref, "subject": subject, "body": body, "priority": "HIGH" if OVERDUE in f.flags else "MEDIUM",
                                          **({"owner_id": d.owner_ref} if d.owner_ref else {})},
                                         reasons=f.reasons, evidence_refs=f.evidence_refs))
        # 3. a draft invoice, only where billing happens in HubSpot and only for a deal nothing references
        if config.hubspot_invoicing and f.category == WON_NOT_BILLED and d.currency and not f.invoices:
            out.append(WritebackProposal(ref, KIND_INVOICE_DRAFT, f.category,
                                         {"deal_id": ref, "currency": d.currency, **({"contact_id": d.contact_refs[0]} if d.contact_refs else {})},
                                         reasons=("a DRAFT invoice only: opening and sending it stays a person's decision",), evidence_refs=f.evidence_refs))
    return tuple(out)


def _task_text(f: DealFinding) -> Tuple[str, str]:
    name = f.deal.name or f.deal_ref
    subject = {WON_NOT_BILLED: f"Invoice this won deal: {name}", LINK_UNCONFIRMED: f"Confirm the invoice for: {name}",
               AMOUNT_MISMATCH: f"Billed amount differs from the deal: {name}", PAYMENT_RECORD_MISMATCH: f"Payment records disagree: {name}",
               OVERDUE: f"Collect overdue invoice: {name}"}.get(f.category, f"Review: {name}")
    return subject, " ".join(f.reasons)


def followups_for_overdue(findings: Sequence[DealFinding], evidence: Sequence[BusinessObject], *, today: str):
    """The existing Receivables Mission over this Mission's overdue deals: ranked candidates and drafted (NOT sent) follow-up e-mails."""
    from .missions import investigate_receivables, propose_followups
    recv = receivables_from_findings(findings, today=today)
    cands = investigate_receivables(list(recv) + [o for o in evidence if isinstance(o, Contact)] +
                                    [o for o in evidence if o.KIND == "comms.message"])
    return cands, propose_followups(cands)


# ═══ normalizers: provider payloads -> canonical objects (synthetic-fixture verified only) ═══════════════════
def _money(value: Any, currency: str) -> Optional[int]:
    try:
        return to_minor(value, currency or "usd")
    except (ValueError, TypeError):
        return None


def _iso_day(value: Any) -> str:
    text = str(value or "")
    if text.isdigit():                                    # epoch seconds (Stripe) or milliseconds (HubSpot)
        n = int(text)
        try:
            return datetime.fromtimestamp(n / 1000 if n > 10**11 else n, timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""
    m = re.match(r"^/Date\((\d+)", text)                  # Xero's legacy "/Date(ms+0000)/"
    if m:
        return datetime.fromtimestamp(int(m.group(1)) / 1000, timezone.utc).strftime("%Y-%m-%d")
    return text[:10] if _day(text) else ""


def deal_refs_in(*texts: Any) -> Tuple[str, ...]:
    """CRM deal ids a billing record names in its reference fields (``hubspot:deal:502``, ``HS-DEAL-502``)."""
    return tuple(dict.fromkeys(m.group(1) for t in texts for m in _DEAL_REF.finditer(str(t or ""))))


def _props(d: Mapping[str, Any]) -> Mapping[str, Any]:
    return d.get("properties") or {}


def _hubspot_deal(d: Mapping[str, Any], prov: Provenance) -> Deal:
    p = _props(d)
    cur = str(p.get("deal_currency_code") or d.get("default_currency") or "").lower()
    assoc = d.get("associations") or {}
    amount = _money(p.get("amount"), cur) if p.get("amount") not in (None, "") else 0
    li_total, li_n = 0, 0
    for li in d.get("line_items") or ():
        lp = _props(li)
        li_n += 1
        li_total += _money(lp.get("amount"), cur) or 0 if lp.get("amount") not in (None, "") else 0
    won = str(p.get("hs_is_closed_won", "")).lower() == "true" or (
        "hs_is_closed_won" not in p and str(p.get("dealstage", "")) in set(d.get("won_stage_ids") or ()))
    return Deal(prov=prov, name=str(p.get("dealname", "")), account_ref=(assoc.get("companies") or [""])[0], stage=str(p.get("dealstage", "")),
                amount_cents=amount or 0, currency=cur, close_date=_iso_day(p.get("closedate")), pipeline=str(p.get("pipeline", "")),
                owner_ref=str(p.get("hubspot_owner_id", "") or ""), is_closed_won=won, contact_refs=tuple(assoc.get("contacts") or ()),
                company_refs=tuple(assoc.get("companies") or ()), line_item_count=li_n, line_item_total_cents=li_total,
                payment_status_marker=str(p.get("redevops_payment_status", "") or ""),
                invoice_ref_marker=str(p.get("redevops_invoice_ref", "") or ""), exception_marker=str(p.get("redevops_exception", "") or ""),
                crm_invoice_refs=tuple(assoc.get("invoices") or ()))


_HS_INVOICE_STATUS = {"draft": "draft", "open": "open", "paid": "paid", "voided": "void"}


def _hubspot_invoice(d: Mapping[str, Any], prov: Provenance) -> InvoiceRecord:
    p = _props(d)
    cur = str(p.get("hs_currency", "")).lower()
    total = _money(p.get("hs_amount_billed"), cur) if p.get("hs_amount_billed") not in (None, "") else None
    balance = _money(p.get("hs_balance_due"), cur) if p.get("hs_balance_due") not in (None, "") else None
    status = _HS_INVOICE_STATUS.get(str(p.get("hs_invoice_status", "")).lower(), "")
    reported = _money(p.get("hs_amount_paid"), cur) if p.get("hs_amount_paid") not in (None, "") else None    # a calculated property: filled in once a payment is associated
    if total is not None and balance is not None:
        paid = total - balance                      # the outstanding balance is the primary evidence (checked against payment records in reconcile)
    elif reported is not None:
        paid = reported                             # live 2026-12-12: hs_amount_paid agrees with billed - balance on partly paid and paid invoices
    else:
        paid = total if (status == "paid" and total is not None) else 0
    return InvoiceRecord(prov=prov, number=str(p.get("hs_number", "") or prov.provider_ref), customer_ref=str(d.get("customer_ref", "")),
                         amount_cents=total or 0, amount_paid_cents=paid or 0, currency=cur, status=status,
                         issued_date=_iso_day(p.get("hs_invoice_date")), due_date=_iso_day(p.get("hs_due_date")),
                         amount_known=total is not None, deal_refs=tuple(d.get("deal_refs") or ()))


def _hubspot_payment(d: Mapping[str, Any], prov: Provenance) -> Payment:
    p = _props(d)
    cur = str(d.get("currency") or "").lower()
    return Payment(prov=prov, invoice_ref=str(d.get("invoice_ref", "")), amount_cents=_money(p.get("hs_initial_amount"), cur) or 0, currency=cur,
                   method=str(p.get("hs_processor_type", "")), status=str(p.get("hs_latest_status", "")).lower())


_STRIPE_STATUS = {"draft": "draft", "open": "open", "paid": "paid", "void": "void", "uncollectible": "uncollectible"}


def _stripe_invoice(d: Mapping[str, Any], prov: Provenance) -> InvoiceRecord:
    cur = str(d.get("currency", "")).lower()
    meta = d.get("metadata") or {}
    refs = deal_refs_in(meta.get("hubspot_deal_id") and f"hubspot:deal:{meta['hubspot_deal_id']}", meta.get("deal"), d.get("description"))
    total = d.get("total", d.get("amount_due"))
    return InvoiceRecord(prov=prov, number=str(d.get("number") or prov.provider_ref), customer_ref=str(d.get("customer_email") or d.get("customer") or ""),
                         amount_cents=int(total) if isinstance(total, int) else 0, amount_paid_cents=int(d.get("amount_paid") or 0), currency=cur,
                         status=_STRIPE_STATUS.get(str(d.get("status", "")), ""), issued_date=_iso_day(d.get("created")),
                         due_date=_iso_day(d.get("due_date")), amount_known=isinstance(total, int), deal_refs=refs,
                         reference=str(meta.get("hubspot_deal_id") or d.get("description") or ""))


def _qbo_invoice(d: Mapping[str, Any], prov: Provenance) -> InvoiceRecord:
    cur = str((d.get("CurrencyRef") or {}).get("value", "")).lower()
    total = _money(d.get("TotalAmt"), cur) if d.get("TotalAmt") is not None else None
    bal = _money(d.get("Balance"), cur) if d.get("Balance") is not None else None
    voided = "void" in str(d.get("PrivateNote", "")).lower() and (total == 0)
    status = "void" if voided else ("paid" if bal == 0 and total else "open")
    ref = " ".join(str(x) for x in (d.get("PrivateNote"), d.get("CustomerMemo", {}).get("value") if isinstance(d.get("CustomerMemo"), dict) else ""))
    return InvoiceRecord(prov=prov, number=str(d.get("DocNumber") or prov.provider_ref), customer_ref=str((d.get("BillEmail") or {}).get("Address") or
                         (d.get("CustomerRef") or {}).get("value", "")), amount_cents=total or 0,
                         amount_paid_cents=((total - bal) if (total is not None and bal is not None) else 0), currency=cur, status=status,
                         issued_date=_iso_day(d.get("TxnDate")), due_date=_iso_day(d.get("DueDate")), amount_known=total is not None,
                         deal_refs=deal_refs_in(ref), reference=ref.strip())


def _qbo_payment(d: Mapping[str, Any], prov: Provenance) -> Payment:
    cur = str((d.get("CurrencyRef") or {}).get("value", "")).lower()
    for line in d.get("Line") or ():
        for tx in line.get("LinkedTxn") or ():
            if tx.get("TxnType") == "Invoice":
                return Payment(prov=prov, invoice_ref=str(tx.get("TxnId", "")), amount_cents=_money(line.get("Amount"), cur) or 0,
                               currency=cur, method="quickbooks", status="succeeded")
    return Payment(prov=prov, invoice_ref="", amount_cents=_money(d.get("TotalAmt"), cur) or 0, currency=cur, method="quickbooks", status="unapplied")


_XERO_STATUS = {"DRAFT": "draft", "SUBMITTED": "draft", "AUTHORISED": "open", "PAID": "paid", "VOIDED": "void", "DELETED": "void"}


def _xero_invoice(d: Mapping[str, Any], prov: Provenance) -> InvoiceRecord:
    cur = str(d.get("CurrencyCode", "")).lower()
    total = _money(d.get("Total"), cur) if d.get("Total") is not None else None
    paid = _money(d.get("AmountPaid"), cur) if d.get("AmountPaid") is not None else 0
    ref = " ".join(str(x) for x in (d.get("Reference"),))
    return InvoiceRecord(prov=prov, number=str(d.get("InvoiceNumber") or prov.provider_ref), customer_ref=str((d.get("Contact") or {}).get("EmailAddress") or
                         (d.get("Contact") or {}).get("ContactID", "")), amount_cents=total or 0, amount_paid_cents=paid or 0, currency=cur,
                         status=_XERO_STATUS.get(str(d.get("Status", "")).upper(), ""), issued_date=_iso_day(d.get("DateString") or d.get("Date")),
                         due_date=_iso_day(d.get("DueDateString") or d.get("DueDate")), amount_known=total is not None,
                         deal_refs=deal_refs_in(ref), reference=ref.strip())


def xero_invoice_payments(d: Mapping[str, Any]) -> Tuple[Payment, ...]:
    """The payments Xero embeds in an invoice (``Payments[]``) as canonical Payments applied to that invoice."""
    cur = str(d.get("CurrencyCode", "")).lower()
    return tuple(Payment(prov=Provenance("xero", str(p.get("PaymentID", "")), known_at=0), invoice_ref=str(d.get("InvoiceID", "")),
                         amount_cents=_money(p.get("Amount"), cur) or 0, currency=cur, method="xero", status="succeeded")
                 for p in d.get("Payments") or ())


def stripe_charge_as_payment(charge: Any, invoice_ref: str) -> Payment:
    """A processor Charge (already canonical) applied to an invoice as a Payment record."""
    return Payment(prov=charge.prov, invoice_ref=invoice_ref, amount_cents=charge.amount_cents - charge.amount_refunded_cents,
                   currency=charge.currency, method="card", status=("succeeded" if charge.status == "succeeded" else charge.status))


for _p, _t, _fn in (("hubspot", "deal", _hubspot_deal), ("hubspot", "invoice", _hubspot_invoice),
                    ("hubspot", "commerce_payment", _hubspot_payment), ("stripe", "invoice", _stripe_invoice),
                    ("quickbooks", "invoice", _qbo_invoice), ("quickbooks", "payment", _qbo_payment), ("xero", "invoice", _xero_invoice)):
    register_normalizer(_p, _t, _fn)
