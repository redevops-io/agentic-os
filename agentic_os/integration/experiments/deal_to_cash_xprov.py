"""Experiment — cross-provider deal-to-cash: HubSpot deal -> Stripe charge/refund/dispute/payout -> accounting invoice/payment/clearing entry.

This is a Mission entry, not a second orchestrator. It adds ONE thin layer (explicit-reference identity, :mod:`agentic_os.integrations.business.xprov_identity`)
in front of engines that already exist and calls them unchanged:

    HubSpot slot  ->  canonical Deal / Contact                           (HubSpotDealSource normalizers)
    Stripe slot   ->  charges, refunds, disputes, the payout             (StripePayoutsProvider shape)
    accounting    ->  invoices, payments, deposit, journal entry         (the accounting contract; every backend of the parity harness)
    identity      ->  which record IS which (fail-closed; exceptions, never a pick)
    deal engine   ->  ``deal_to_cash.reconcile_deals`` / ``propose_writebacks``   (HubSpot-side findings and write-back proposals)
    payout engine ->  ``run_payout_reconciliation`` (rebuild net, variance exception, balanced clearing entry, obligation read-back, receipt)

``investigate`` reads and decides; it writes nothing. ``propose_clearing`` binds the one write this Mission performs (the payout's clearing
entry) to a content digest of everything the approver saw: the deals' own digests, the linked invoices and charges, the entry lines. ``execute_clearing``
refuses without an approval of that exact digest, refuses when the evidence has changed since (a deal edited after approval), performs the write
through the existing engine exactly once, reads it back independently, and on any outcome it cannot confirm marks the key UNCERTAIN so a replay
READS and never writes again.

Not done here, by design: HubSpot write-backs are proposed (existing :class:`WritebackProposal`s) and executed only by the existing
``DealToCashExecutor``; posting is blocked as a whole when any deal the payout touches has a blocking exception (the clearing entry is one atomic
net deposit and cannot be posted for some deals only).

Run: ``python -m agentic_os.integration.experiments.deal_to_cash_xprov --fixture --backend quickbooks --scenario baseline``.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import sys
import threading
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..._platform.files import append_line
from ...integrations.business import DataUseDenied
from ...integrations.business.contracts import Payment, Provenance
from ...integrations.business.deal_to_cash import (
    Deal, DealFinding, InvoiceRecord, WritebackProposal, propose_writebacks, reconcile_deals)
from ...integrations.business.deal_to_cash_run import Approval
from ...integrations.business.receipts import VerificationState, to_action_receipt
from ...integrations.business.xprov_identity import (
    DealView, Evidence, Rec, Resolution, UNRESOLVED_COMPONENT, XException, parse_tags, resolve)
from ..accounting_contract import ClearingEntry, ClearingEntryError, build_clearing_entry
from ..reconciliation import BalanceTxn, reconcile
from ..xprov_slots import Slots, build_slots, data_use_preview
from ..xprov_world import SCENARIOS, WINDOW, scenario
from .payout_reconciliation import PayoutReconOutcome, run_payout_reconciliation

# ── outcome vocabulary ───────────────────────────────────────────────────────────────────────────────────
EXECUTED_VERIFIED = "EXECUTED_VERIFIED"            # written once AND read back equal to the approved entry
DUPLICATE_SUPPRESSED = "DUPLICATE_SUPPRESSED"      # this approved proposal was already executed and verified: nothing was sent
REPLAY_VERIFIED = "REPLAY_VERIFIED"                # an earlier attempt was uncertain; a read-only check found the entry as approved: no write
UNCERTAIN_HELD = "UNCERTAIN_HELD"                  # the write may or may not have landed; nothing more is written; a person decides
REFUTED = "REFUTED"                                # the read-back differs from the approved entry
NOT_POSTED_VARIANCE = "NOT_POSTED_VARIANCE"        # the payout no longer reconciles: nothing was written
FAILED = "FAILED"                                  # refused by the provider before anything was stored
REFUSED_NO_APPROVAL = "REFUSED_NO_APPROVAL"
REFUSED_BLOCKED = "REFUSED_BLOCKED"
REFUSED_STALE_APPROVAL = "REFUSED_STALE_APPROVAL"
REFUSED_DATA_USE = "REFUSED_DATA_USE"

_SAFE_CODES = ("validation_failed", "permission_denied")        # an IntegrationError with these codes happens before anything is stored


# ── data ─────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class DealVerdict:
    deal_id: str
    category: str                                   # reconcile_deals' primary category
    flags: Tuple[str, ...]
    exceptions: Tuple[XException, ...]
    held: bool                                      # a blocking identity exception: no write-back is proposed for this deal
    billed_cents: int = 0
    paid_cents: int = 0
    outstanding_cents: int = 0
    net_received_cents: int = 0                     # Stripe charges minus refunds (an open dispute is shown, not subtracted)
    disputed_cents: int = 0

    def as_dict(self) -> dict:
        return {"deal": self.deal_id, "category": self.category, "flags": list(self.flags), "held": self.held, "billed": self.billed_cents,
                "paid": self.paid_cents, "outstanding": self.outstanding_cents, "net_received": self.net_received_cents,
                "disputed": self.disputed_cents, "exceptions": [e.as_dict() for e in self.exceptions]}


@dataclass(frozen=True)
class ClearingProposal:
    payout_id: str
    currency: str
    payout_amount: int
    bank_deposit: int
    entry: Optional[ClearingEntry]
    invoice_refs: Mapping[str, str]
    deals: Tuple[Mapping[str, Any], ...]            # what the approver is shown, per deal in the payout
    blocked_by: Tuple[XException, ...]
    variance: str = ""                              # the engine's own explanation when the payout does not reconcile
    digest: str = ""

    @property
    def blocked(self) -> bool:
        return bool(self.blocked_by) or self.entry is None

    @property
    def proposal_id(self) -> str:
        return "xcp_" + self.digest[7:19]

    @property
    def entry_key(self) -> str:
        return f"je_{self.payout_id}"

    def lines(self) -> Tuple[Tuple[str, str, int, str], ...]:
        return tuple(sorted((l.role, l.side, l.amount, l.invoice_ref) for l in (self.entry.lines if self.entry else ())))

    def describe(self) -> dict:
        return {"proposal_id": self.proposal_id, "content_digest": self.digest, "payout": self.payout_id, "blocked": self.blocked,
                "payout_amount": self.payout_amount, "bank_deposit": self.bank_deposit, "variance": self.variance,
                "entry": [list(l) for l in self.lines()], "deals": [dict(d) for d in self.deals],
                "blocked_by": [e.as_dict() for e in self.blocked_by], "requires_approval": True}


@dataclass
class XprovReport:
    slots: List[dict]
    payout_id: str
    today: str
    findings: Tuple[DealFinding, ...]
    verdicts: Tuple[DealVerdict, ...]
    global_exceptions: Tuple[XException, ...]
    proposals: Tuple[WritebackProposal, ...]
    clearing: Optional[ClearingProposal]
    resolution: Resolution
    notes: Tuple[str, ...] = ()
    data_use_preview: Tuple[dict, ...] = ()

    def exceptions(self) -> Tuple[XException, ...]:
        return self.resolution.exceptions()

    def codes(self, deal: Optional[str] = None) -> Tuple[str, ...]:
        return tuple(sorted({e.code for e in self.exceptions() if deal is None or e.deal == deal}))

    def verdict(self, deal_id: str) -> DealVerdict:
        return next(v for v in self.verdicts if v.deal_id == deal_id)

    def to_dict(self, *, redact: bool = False) -> dict:
        """``redact`` (live runs): counts and codes only: no deal ids, names, amounts or record content."""
        if redact:
            cats: Dict[str, int] = {}
            for v in self.verdicts:
                cats[v.category] = cats.get(v.category, 0) + 1
            codes: Dict[str, int] = {}
            for e in self.exceptions():
                codes[e.code] = codes.get(e.code, 0) + 1
            return {"slots": self.slots, "deals": len(self.verdicts), "categories": cats, "exception_codes": codes, "proposals": len(self.proposals),
                    "clearing": None if self.clearing is None else {"blocked": self.clearing.blocked, "blocked_by": len(self.clearing.blocked_by)},
                    "notes": list(self.notes), "data_use_preview": list(self.data_use_preview)}
        return {"slots": self.slots, "payout": self.payout_id, "today": self.today, "deals": [v.as_dict() for v in self.verdicts],
                "global_exceptions": [e.as_dict() for e in self.global_exceptions],
                "writeback_proposals": [p.describe() for p in self.proposals],
                "clearing": None if self.clearing is None else self.clearing.describe(), "notes": list(self.notes),
                "data_use_preview": list(self.data_use_preview)}


@dataclass
class ClearingOutcome:
    status: str
    proposal_id: str
    detail: str = ""
    write_calls: int = 0                            # create calls THIS execution sent to the accounting provider (a replay must report 0)
    entry_id: str = ""
    verification: VerificationState = VerificationState.NOT_APPLICABLE
    receipt: Optional[object] = None                # projects.contracts.ActionReceipt
    integration_receipt: Optional[object] = None    # the payout engine's IntegrationReceipt (observed state)
    changed: Tuple[str, ...] = ()                   # deals whose evidence changed since approval (REFUSED_STALE_APPROVAL)
    data_use: Tuple[Tuple[str, bool, str], ...] = ()

    @property
    def done(self) -> bool:
        return self.status in (EXECUTED_VERIFIED, DUPLICATE_SUPPRESSED, REPLAY_VERIFIED) and self.verification.is_success

    def minimised(self) -> dict:
        return {"proposal_id": self.proposal_id, "status": self.status, "entry_id": self.entry_id, "verification": self.verification.value,
                "write_calls": self.write_calls, "changed_deals": list(self.changed)}


class ExecutionJournal:
    """What was attempted, kept BEFORE the write. A key in STARTED or UNCERTAIN means a write may have been sent: it is never sent again by this
    Mission, only read back. Holds the key, a state and the entry id; no field values. ``path`` makes it survive a restart."""
    STARTED, VERIFIED, UNCERTAIN = "STARTED", "VERIFIED", "UNCERTAIN"

    def __init__(self, path: str = "") -> None:
        self._d: Dict[str, Dict[str, str]] = {}
        self._lock = threading.Lock()
        self._path = path
        if path and os.path.exists(path):
            for line in open(path, encoding="utf-8").read().splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self._d[rec["key"]] = {"state": rec["state"], "ref": rec.get("ref", "")}

    def get(self, key: str) -> Optional[Dict[str, str]]:
        with self._lock:
            return dict(self._d[key]) if key in self._d else None

    def set(self, key: str, state: Optional[str], ref: str = "") -> None:
        with self._lock:
            if state is None:
                self._d.pop(key, None)
            else:
                self._d[key] = {"state": state, "ref": ref}
            if self._path:            # fsync: STARTED must be on disk BEFORE the write it announces is sent
                append_line(self._path, json.dumps({"key": key, "state": state or "ABORTED", "ref": ref}, sort_keys=True), fsync=True)


# ── investigation (reads only) ───────────────────────────────────────────────────────────────────────────
def _view(d: Deal, lines: Optional[Mapping[str, Tuple[Tuple[str, int], ...]]]) -> DealView:
    return DealView(id=d.prov.provider_ref, name=d.name, amount=d.amount_cents, currency=d.currency.lower(), close_date=d.close_date,
                    company_ids=tuple(d.company_refs), lines=None if lines is None else tuple(lines.get(d.prov.provider_ref, ())),
                    line_total=d.line_item_total_cents, line_count=d.line_item_count, digest=d.digest())


def _read_accounting(slot: Any, charges: Sequence[Rec], payout_id: str) -> Tuple[Tuple[Rec, ...], Tuple[Rec, ...], Dict[str, int], bool, List[str]]:
    notes: List[str] = []
    memos: Dict[str, str] = {}
    available = slot.register is not None
    if available:
        memos.update({n: m for n, m in slot.register()})
    else:
        notes.append("the accounting backend cannot list invoice memos: invoices are found only by the DocNumbers Stripe charges name, so a duplicate "
                     "invoice that nothing names cannot be detected")
    named = {v for c in charges for v in c.tags.get("invoice")}
    invoices: List[Rec] = []
    payments: List[Rec] = []
    for n in sorted(set(memos) | named):
        obs = slot.provider.read_object("invoice", n)
        if obs is None:
            continue
        f = obs.normalized_fields
        cur = str(f.get("currency", "")).lower()
        invoices.append(Rec(slot.name, "invoice", n, parse_tags(memos.get(n, "")), amount=int(f["amount"]), currency=cur,
                            customer=str(f.get("customer", "")), outstanding=int(f["outstanding"]), status=str(f.get("status", ""))))
        for p in slot.provider.search_objects("payment", {"invoice_ref": n}):
            pf = p.normalized_fields
            payments.append(Rec(slot.name, "payment", str(pf.get("id", p.external_id)), amount=int(pf["amount"]),
                                currency=str(pf.get("currency", cur)).lower(), parent=n))
    settled: Dict[str, int] = {}
    je = slot.provider.read_object("journal_entry", f"je_{payout_id}")        # our own earlier clearing entry (a replay), if any
    if je is not None:
        for l in je.normalized_fields.get("lines", ()):
            if l.get("role") == "refund_settlement" and l.get("side") == "debit" and l.get("invoice_ref"):
                settled[l["invoice_ref"]] = settled.get(l["invoice_ref"], 0) + int(l["amount"])
    return tuple(invoices), tuple(payments), settled, available, notes


def investigate(slots: Slots, *, today: str, window: Optional[Mapping[str, str]] = None, payout_id: str = "") -> XprovReport:
    """Read every slot, resolve identities, run the existing deal engine, and propose. Nothing is written."""
    window = dict(window or WINDOW)
    payout_id = payout_id or (slots.world.payout_id if slots.world else "")
    if not payout_id:
        raise ValueError("a payout id is required for a live run (--payout po_...)")
    hs = slots.hubspot.fetch(close_date_from=window["close_date_from"], close_date_to=window["close_date_to"])
    st = slots.stripe.evidence(payout_id)
    notes = list(hs.notes) + list(st.notes)
    invoices, payments, settled, available, n2 = _read_accounting(slots.accounting, st.charges, payout_id)
    notes += n2

    won = [d for d in hs.deals if d.is_closed_won]
    ev = Evidence(deals=tuple(_view(d, hs.lines) for d in won), charges=st.charges, refunds=st.refunds, disputes=st.disputes, customers=st.customers,
                  invoices=invoices, payments=payments, settled=settled, register_available=available)
    res = resolve(ev)
    if hs.lines is None:
        notes.append("HubSpot line item ids were not read: redevops:line references are reported unverified")

    # the existing deal engine over canonical objects; an invoice is linked to a deal ONLY where identity resolved it
    deal_of: Dict[str, str] = {i.id: l.deal.id for l in res.links for i in l.invoices}
    pay_total: Dict[str, int] = {}
    for p in payments:
        pay_total[p.parent] = pay_total.get(p.parent, 0) + (p.amount or 0)
    canon: List[Any] = list(hs.deals) + list(hs.contacts)
    for i in invoices:
        paid = pay_total.get(i.id, 0)
        canon.append(InvoiceRecord(prov=Provenance(slots.accounting.name, i.id), number=i.id, customer_ref=i.customer, amount_cents=i.amount or 0,
                                   amount_paid_cents=paid, currency=i.currency, status="paid" if (i.amount and paid >= i.amount) else "open",
                                   amount_known=True, deal_refs=(deal_of[i.id],) if i.id in deal_of else ()))
    for p in payments:
        canon.append(Payment(prov=Provenance(slots.accounting.name, p.id), invoice_ref=p.parent, amount_cents=p.amount or 0, currency=p.currency,
                             method="accounting", status="succeeded"))
    findings = reconcile_deals(canon, today=today)
    held = {l.deal.id for l in res.links if l.blocking}
    proposals = tuple(p for p in propose_writebacks(findings) if p.deal_ref not in held)

    by_deal = {f.deal_ref: f for f in findings}
    verdicts = []
    for l in res.links:
        f = by_deal.get(l.deal.id)
        gross = sum(c.amount or 0 for c in l.charges)
        verdicts.append(DealVerdict(
            l.deal.id, f.category if f else "NOT_CLOSED_WON", tuple(f.flags) if f else (), l.exceptions, l.deal.id in held,
            f.billed_cents if f else 0, f.paid_cents if f else 0, f.outstanding_cents if f else 0,
            gross - sum(r.amount or 0 for r in l.refunds), sum(d.amount or 0 for d in l.disputes)))
    clearing = _propose_clearing(slots, res, payout_id)
    preview = tuple(data_use_preview(slots, customer_authorised=slots.customer_authorised)) if slots.accounting.mode == "fixture" else ()
    return XprovReport(slots.status(), payout_id, today, findings, tuple(sorted(verdicts, key=lambda v: v.deal_id)), res.global_exceptions, proposals,
                       clearing, res, tuple(notes), preview)


def _propose_clearing(slots: Slots, res: Resolution, payout_id: str) -> Optional[ClearingProposal]:
    """Read the payout through the Stripe slot (with the identity layer's invoice links), rebuild the net with the existing ``reconcile``, and
    describe the entry the existing engine would post. Reads only."""
    refs = res.invoice_refs()
    stripe = slots.stripe.payout_provider(refs)
    po = stripe.read_object("payout", payout_id)
    if po is None:
        return None
    amount = int(po.normalized_fields["amount"])
    cur = po.normalized_fields.get("currency", "usd")
    txns, sources = [], {}
    for tid in po.normalized_fields.get("balance_transactions", []):
        t = stripe.read_object("balance_transaction", tid)
        if t is not None:
            f = t.normalized_fields
            txns.append(BalanceTxn(f["id"], f["type"], int(f["amount"]), f.get("currency", cur), f.get("description", ""), f.get("invoice_ref", "")))
            sources[f["id"]] = str(f.get("source", ""))
    dep = slots.accounting.provider.search_objects("deposit", {"payout_ref": payout_id})
    deposit = int(dep[0].normalized_fields["amount"]) if dep else 0
    rec = reconcile(payout_id, amount, txns, deposit, currency=cur)

    # who does the payout touch? every money-moving line must resolve to a linked record; a blocking exception on a touched deal blocks the post
    linked_src = {c.id for l in res.links for c in l.charges} | {r.id for l in res.links for r in l.refunds} | {d.id for l in res.links for d in l.disputes}
    touched = {s for s in sources.values() if s}
    blocked: List[XException] = []
    for t in txns:
        if t.type in ("charge", "refund", "dispute") and sources.get(t.id) not in linked_src:
            blocked.append(XException(UNRESOLVED_COMPONENT, "", (sources.get(t.id) or t.id,),
                                      f"payout line {t.id} ({t.type}) has source {sources.get(t.id) or 'none'}, which is not linked to a deal"))
    seen = {(e.code, e.deal, e.subject) for e in blocked}
    deal_ids = {l.deal.id for l in res.links if ({c.id for c in l.charges} | {r.id for r in l.refunds} | {d.id for d in l.disputes}) & touched}
    for e in res.global_exceptions:
        if e.blocking and set(e.subject) & touched and (e.code, e.deal, e.subject) not in seen:
            blocked.append(e)
            seen.add((e.code, e.deal, e.subject))
    for l in res.links:
        if l.deal.id in deal_ids:
            for e in l.blocking:
                if (e.code, e.deal, e.subject) not in seen:
                    blocked.append(e)
                    seen.add((e.code, e.deal, e.subject))

    entry: Optional[ClearingEntry] = None
    variance = ""
    if rec.reconciled:
        try:
            entry = build_clearing_entry({"id": f"je_{payout_id}", "payout": payout_id, "amount": amount, "currency": cur,
                                          "components": [{"id": t.id, "type": t.type, "amount": t.amount, "invoice_ref": t.invoice_ref} for t in txns]})
        except ClearingEntryError as e:
            variance = f"the clearing entry cannot be built: {e.detail}"
    else:
        variance = rec.explanation

    shown = []
    for l in sorted((x for x in res.links if x.deal.id in deal_ids), key=lambda x: x.deal.id):
        shown.append({"deal": l.deal.id, "deal_digest": l.deal.digest,
                      "invoices": sorted([i.id, i.amount, i.currency] for i in l.invoices),
                      "charges": sorted([c.id, c.amount, c.currency] for c in l.charges),
                      "refunds": sorted([r.id, r.amount] for r in l.refunds), "disputes": sorted([d.id, d.amount] for d in l.disputes),
                      "informational": sorted(e.code for e in l.exceptions if not e.blocking)})
    body = {"payout": payout_id, "currency": cur, "amount": amount, "deposit": deposit, "deals": shown,
            "entry": sorted([l.role, l.side, l.amount, l.invoice_ref] for l in (entry.lines if entry else ())),
            "blocked": sorted([e.code, e.deal, list(e.subject)] for e in blocked), "variance": variance}
    digest = "sha256:" + hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return ClearingProposal(payout_id, cur, amount, deposit, entry, dict(refs), tuple(shown), tuple(blocked), variance, digest)


# ── approval and execution ───────────────────────────────────────────────────────────────────────────────
def approve(proposal: ClearingProposal, approver: str, decision_id: str = "") -> Approval:
    """A person's approval of ONE proposal's exact content. (Building it is the caller's act of approving; this module never approves by itself.)"""
    return Approval(proposal.proposal_id, proposal.digest, approver, decision_id)


def _lines_of(obs: Any) -> Tuple[Tuple[str, str, int, str], ...]:
    return tuple(sorted((l["role"], l["side"], int(l["amount"]), l.get("invoice_ref", "")) for l in obs.normalized_fields.get("lines", ())))


def _read_back(slots: Slots, proposal: ClearingProposal) -> Tuple[Optional[Any], bool]:
    obs = slots.accounting.provider.read_object("journal_entry", proposal.entry_key)
    ok = obs is not None and bool(obs.normalized_fields.get("balanced")) and _lines_of(obs) == proposal.lines()
    return obs, ok


def execute_clearing(slots: Slots, proposal: ClearingProposal, approval: Optional[Approval], *, journal: ExecutionJournal, today: str,
                     window: Optional[Mapping[str, str]] = None) -> ClearingOutcome:
    pid = proposal.proposal_id
    # 1. an approval of THIS content, by a named person
    if (approval is None or not approval.approver or approval.proposal_id != pid or approval.content_digest != proposal.digest):
        return ClearingOutcome(REFUSED_NO_APPROVAL, pid, "no approval for this exact content (an edited or re-read proposal needs a new approval)")
    if proposal.blocked:
        return ClearingOutcome(REFUSED_BLOCKED, pid, "; ".join(f"{e.code}: {e.detail}" for e in proposal.blocked_by) or proposal.variance or "no entry")
    key = f"xprov-clearing:{proposal.digest}"

    # 2. a key already seen is never written again: read back, nothing else
    prior = journal.get(key)
    if prior is not None:
        try:
            obs, ok = _read_back(slots, proposal)
        except DataUseDenied as e:
            return ClearingOutcome(REFUSED_DATA_USE, pid, str(e))
        if ok:
            journal.set(key, ExecutionJournal.VERIFIED, proposal.entry_key)
            st = DUPLICATE_SUPPRESSED if prior["state"] == ExecutionJournal.VERIFIED else REPLAY_VERIFIED
            return ClearingOutcome(st, pid, "found as approved; no write sent", entry_id=proposal.entry_key, verification=VerificationState.VERIFIED)
        return ClearingOutcome(UNCERTAIN_HELD, pid, f"an earlier attempt ({prior['state']}) is not confirmed by a read-back; no write is repeated: "
                               "a person must check the ledger and decide", entry_id=proposal.entry_key, verification=VerificationState.UNKNOWN)

    # 3. the evidence must be what the approver saw
    try:
        fresh = investigate(slots, today=today, window=window, payout_id=proposal.payout_id).clearing
    except DataUseDenied as e:
        return ClearingOutcome(REFUSED_DATA_USE, pid, str(e))
    if fresh is None or fresh.digest != proposal.digest:
        old = {d["deal"]: d for d in proposal.deals}
        new = {d["deal"]: d for d in (fresh.deals if fresh else ())}
        changed = tuple(sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k)))
        return ClearingOutcome(REFUSED_STALE_APPROVAL, pid, "the evidence changed after approval; nothing was written; re-investigate and approve again",
                               changed=changed)

    # 4. the write: journal first, one engine call, independent read-back
    journal.set(key, ExecutionJournal.STARTED)
    acct = slots.accounting
    writes = _count_writes(acct.provider)
    arm = acct.approval if acct.approval is not None else contextlib.nullcontext()
    try:
        with arm:
            out = run_payout_reconciliation(slots.stripe.payout_provider(proposal.invoice_refs), acct.provider, acct.provider, proposal.payout_id)
    except DataUseDenied as e:                       # refused before anything was sent
        journal.set(key, None)
        return ClearingOutcome(REFUSED_DATA_USE, pid, str(e), write_calls=writes())
    except Exception as e:                           # noqa: BLE001 - a timeout or crash after the request may have been sent: UNKNOWN, never retried
        journal.set(key, ExecutionJournal.UNCERTAIN, proposal.entry_key)
        return ClearingOutcome(UNCERTAIN_HELD, pid, f"the write's outcome is unknown ({type(e).__name__}); not repeated", write_calls=writes(),
                               entry_id=proposal.entry_key, verification=VerificationState.UNKNOWN)
    return _finish(slots, proposal, approval, out, journal, key, writes())


def _finish(slots: Slots, proposal: ClearingProposal, approval: Approval, out: PayoutReconOutcome, journal: ExecutionJournal, key: str,
            write_calls: int) -> ClearingOutcome:
    pid = proposal.proposal_id
    if out.exception is not None and out.discharge is None:           # variance: the engine posted nothing
        journal.set(key, None)
        return ClearingOutcome(NOT_POSTED_VARIANCE, pid, out.exception.detail, write_calls=write_calls)
    if out.discharge is not None and out.discharge.exception is not None:
        exc = out.discharge.exception
        if exc.category.value == "action_failed" and any(exc.detail.startswith(c) for c in _SAFE_CODES):
            journal.set(key, None)
            return ClearingOutcome(FAILED, pid, exc.detail, write_calls=write_calls)
        journal.set(key, ExecutionJournal.UNCERTAIN, proposal.entry_key)
        return ClearingOutcome(UNCERTAIN_HELD, pid, f"{exc.category.value}: {exc.detail}", write_calls=write_calls, entry_id=proposal.entry_key,
                               verification=VerificationState.UNKNOWN)
    obs, same = _read_back(slots, proposal)
    receipt, v = to_action_receipt(capability="accounting.journal.create", provider=slots.accounting.registry_name, ok=True,
                                   provider_object_id=proposal.entry_key, reconciled=same, decision_id=approval.decision_id)
    if same:
        journal.set(key, ExecutionJournal.VERIFIED, proposal.entry_key)
        return ClearingOutcome(EXECUTED_VERIFIED, pid, "posted once and read back as approved", write_calls=write_calls, entry_id=proposal.entry_key,
                               verification=v, receipt=receipt, integration_receipt=out.discharge.receipt if out.discharge else None)
    journal.set(key, ExecutionJournal.UNCERTAIN, proposal.entry_key)
    return ClearingOutcome(REFUTED, pid, "the entry read back differs from the approved entry", write_calls=write_calls, entry_id=proposal.entry_key,
                           verification=v, receipt=receipt)


def _count_writes(provider: Any):
    """A callable reporting how many clearing writes ``provider`` (a :class:`CountingProvider`) was sent since now; 0 for a provider that does not count."""
    base = getattr(provider, "write_calls", 0)
    return lambda: getattr(provider, "write_calls", base) - base


@dataclass
class MissionResult:
    report: Optional[XprovReport]
    outcome: Optional[ClearingOutcome] = None
    refused: str = ""


def run_mission(slots: Slots, *, today: str, approver: str = "", approve_digest: str = "", journal: Optional[ExecutionJournal] = None,
                window: Optional[Mapping[str, str]] = None, payout_id: str = "") -> MissionResult:
    """Investigate; and only when a named approver is given AND (if a digest is given) it equals the proposal's digest, execute."""
    try:
        report = investigate(slots, today=today, window=window, payout_id=payout_id)
    except DataUseDenied as e:
        return MissionResult(None, None, f"REFUSED_DATA_USE: {e}")
    if not approver or report.clearing is None:
        return MissionResult(report)
    if approve_digest and approve_digest != report.clearing.digest:
        return MissionResult(report, ClearingOutcome(REFUSED_STALE_APPROVAL, report.clearing.proposal_id, "the approved digest is not this proposal's digest"))
    out = execute_clearing(slots, report.clearing, approve(report.clearing, approver), journal=journal or ExecutionJournal(), today=today, window=window)
    return MissionResult(report, out)


def signature(report: XprovReport, outcome: Optional[ClearingOutcome], backend_lines: Iterable[Tuple[str, str, int, str]] = ()) -> dict:
    """Backend-independent facts of one run: what must be identical for every accounting backend."""
    return {"verdicts": [(v.deal_id, v.category, v.flags, v.held, sorted((e.code, e.blocking) for e in v.exceptions)) for v in report.verdicts],
            "global": sorted((e.code, e.blocking) for e in report.global_exceptions),
            "proposals": sorted((p.deal_ref, p.kind, p.category) for p in report.proposals),
            "clearing": None if report.clearing is None else {"blocked": report.clearing.blocked, "lines": report.clearing.lines(),
                                                              "amount": report.clearing.payout_amount, "digest": report.clearing.digest},
            "outcome": None if outcome is None else (outcome.status, outcome.verification.value, outcome.write_calls),
            "ledger": sorted(backend_lines)}


# ── CLI ──────────────────────────────────────────────────────────────────────────────────────────────────
def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="deal_to_cash_xprov", description="Cross-provider deal-to-cash: HubSpot + Stripe + one accounting backend.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--fixture", action="store_true", help="every slot is the synthetic fixture (default)")
    g.add_argument("--live", action="store_true", help="every slot is live; a missing credential is an error (no fallback to fixtures)")
    g.add_argument("--auto", action="store_true", help="a slot is live when its credentials are in the environment, else fixture")
    ap.add_argument("--backend", default="reference-ledger", help="erpnext | quickbooks | xero | business-central | reference-ledger")
    ap.add_argument("--scenario", default="baseline", help="fixture scenario: " + ", ".join(sorted(SCENARIOS)))
    ap.add_argument("--live-slot", action="append", default=[], choices=["hubspot", "stripe", "accounting"],
                    help="make one slot live and the rest fixture (repeatable); the live slot's credentials are required")
    ap.add_argument("--payout", default="", help="payout id (required for live Stripe)")
    ap.add_argument("--today", default="", help="ISO date used for ageing (default: the fixture's date, or the real date for live)")
    ap.add_argument("--close-from", default="", help="HubSpot close-date window start (live)")
    ap.add_argument("--close-to", default="", help="HubSpot close-date window end (live)")
    ap.add_argument("--approver", default="", help="a person's name: executes the clearing write for --approve-digest (never implied)")
    ap.add_argument("--approve-digest", default="", help="the content digest shown by the dry run; required with --approver on a live run")
    ap.add_argument("--attest-authorised-connection", action="store_true",
                    help="attest that the connected accounts are the operator's own (sets customer_authorised_connection for the data-use gate)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    return ap


def main(argv: Optional[Sequence[str]] = None, *, env: Optional[Mapping[str, str]] = None, out: Any = None) -> int:
    from ..xprov_slots import SlotConfigError
    out = out or sys.stdout
    a = _parser().parse_args(argv)
    e = dict(os.environ if env is None else env)
    mode = "live" if a.live else ("auto" if a.auto else "fixture")
    overrides: Dict[str, str] = {}
    if a.live_slot:
        mode = "fixture"
        overrides = {s: "live" for s in a.live_slot}
    live_any = mode != "fixture" or bool(overrides)
    if live_any and a.approver and not a.approve_digest:
        print("a live run executes only for an explicit --approve-digest copied from a dry run", file=sys.stderr)
        return 2
    world = scenario(a.scenario) if mode != "live" or overrides else None
    try:
        slots = build_slots(mode=mode, backend=a.backend, world=world, env=e, overrides=overrides, customer_authorised=a.attest_authorised_connection)
    except SlotConfigError as err:
        print(f"deal_to_cash_xprov: {err}", file=sys.stderr)
        return 2
    if slots.hubspot.mode == "live" and not (a.close_from and a.close_to):
        slots.close()
        print("deal_to_cash_xprov: a live HubSpot read needs --close-from and --close-to (ISO dates)", file=sys.stderr)
        return 2
    window = {"close_date_from": a.close_from or WINDOW["close_date_from"], "close_date_to": a.close_to or (world.today if world else WINDOW["close_date_to"])}
    today = a.today or (world.today if world else datetime.date.today().isoformat())
    try:
        res = run_mission(slots, today=today, approver=a.approver, approve_digest=a.approve_digest, window=window, payout_id=a.payout)
    except ValueError as err:
        print(f"deal_to_cash_xprov: {err}", file=sys.stderr)
        return 2
    finally:
        slots.close()
    redact = live_any
    if res.report is None:
        print(res.refused, file=sys.stderr)
        return 3
    d = res.report.to_dict(redact=redact)
    if res.outcome is not None:
        d["execution"] = res.outcome.minimised()
    if a.json:
        out.write(json.dumps(d, indent=2, sort_keys=True, default=str) + "\n")
    else:
        out.write(_text(res, redact) + "\n")
    return 0 if (res.outcome is None or res.outcome.done) else 1


def _text(res: MissionResult, redact: bool) -> str:
    r = res.report
    assert r is not None
    L = ["deal-to-cash cross-provider mission"]
    for s in r.slots:
        L.append(f"  slot {s['slot']:<10} {s['provider']:<16} {s['mode']:<8} {s['level']}")
    if redact:
        d = r.to_dict(redact=True)
        L.append(f"  deals {d['deals']}  categories {d['categories']}  exception codes {d['exception_codes']}  write-back proposals {d['proposals']}")
        L.append("  record content is not printed on a live run")
    else:
        for v in r.verdicts:
            L.append(f"  deal {v.deal_id}: {v.category}{' HELD' if v.held else ''}  net received {v.net_received_cents}  exceptions {[e.code for e in v.exceptions]}")
        for e in r.global_exceptions:
            L.append(f"  global: {e.code} {list(e.subject)}")
    c = r.clearing
    if c is not None:
        L.append(f"  clearing {c.payout_id}: {'BLOCKED' if c.blocked else 'ready'}  digest {c.digest}")
    for n in r.notes:
        L.append(f"  note: {n}")
    if res.outcome is not None:
        L.append(f"  execution: {res.outcome.status}  {res.outcome.detail}")
    if not (r.slots and all(s["mode"] == "live" for s in r.slots)):
        L.append("  FIXTURE results are not evidence of live behaviour.")
    return "\n".join(L)


if __name__ == "__main__":
    raise SystemExit(main())
