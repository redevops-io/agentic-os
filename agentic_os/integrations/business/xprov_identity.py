"""Cross-provider identity for deal-to-cash: HubSpot deal / line item / company  <->  Stripe customer / charge / refund / dispute  <->
accounting customer / invoice (DocNumber) / payment.

This is the thin mapping layer in front of the existing engines (:func:`~.deal_to_cash.reconcile_deals` and the payout-reconciliation core
``agentic_os.integration.experiments.payout_reconciliation``). It decides ONE thing: which record in one system IS the counterpart of which
record in another. It is pure (no I/O) and FAIL-CLOSED.

The rules, all of them:

  1. Identity comes from an EXPLICIT reference only: ``redevops:deal=<hubspot deal id>``, ``redevops:line=<hubspot line item id>``,
     ``redevops:invoice=<accounting DocNumber>``, ``redevops:company=<hubspot company id>``, written in a Stripe ``metadata`` mapping, an
     accounting memo/private-note/reference text, or (deal only) the legacy ``hubspot:deal:<id>`` / ``HS-DEAL-<id>`` forms the Mission already
     reads. Several values are separated by ``|``.
  2. Amounts, currencies and dates are CORROBORATION. They can name a look-alike (listed in an exception's detail) and can expose a
     disagreement; they never create a link.
  3. A record that claims two deals, two records that claim the same deal line, an explicit reference to something that does not exist, or
     two explicit sources that disagree is an EXCEPTION. The resolver never picks one of several candidates and never links "the likely one".
  4. An exception is ``blocking`` unless it only reports a state the books already explain (a refund, an open dispute, a part payment).
     A payout whose components touch a blocking exception is not posted (see ``experiments/deal_to_cash_xprov.py``).

Money is integer minor units everywhere. Nothing here reads a clock, a network or a credential.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ── exception vocabulary ─────────────────────────────────────────────────────────────────────────────────
AMBIGUOUS_REF = "AMBIGUOUS_REF"                              # one record names several deals (or a charge several invoices)
MALFORMED_REF = "MALFORMED_REF"                              # a redevops: tag whose value is not a plain id
ORPHAN_REF = "ORPHAN_REF"                                    # names a deal / charge / invoice that the other system does not have
LINK_CONFLICT = "LINK_CONFLICT"                              # two explicit sources disagree about the counterpart
UNLINKED_CHARGE = "UNLINKED_CHARGE"                          # a charge in the payout with no explicit deal reference
UNCONFIRMED_CANDIDATE = "UNCONFIRMED_CANDIDATE"              # look-alike by amount/currency/date only: surfaced, never linked
DUPLICATE_ACCOUNTING_INVOICE = "DUPLICATE_ACCOUNTING_INVOICE"
DUPLICATE_DOCNUMBER = "DUPLICATE_DOCNUMBER"                  # the accounting system returned one DocNumber twice
DUPLICATE_CHARGE = "DUPLICATE_CHARGE"
AMBIGUOUS_SCOPE = "AMBIGUOUS_SCOPE"                          # a deal is billed both as a whole and per line
UNKNOWN_LINE = "UNKNOWN_LINE"                                # redevops:line names a line item the deal does not have
MISSING_ACCOUNTING_INVOICE = "MISSING_ACCOUNTING_INVOICE"    # money was received for a deal that has no accounting invoice
CUSTOMER_CONFLICT = "CUSTOMER_CONFLICT"                      # the Stripe customer belongs to another HubSpot company
CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
AMOUNT_MISMATCH = "AMOUNT_MISMATCH"                          # deal amount / line-item sum / invoice total disagree
OVERPAYMENT = "OVERPAYMENT"
PAYMENT_RECORD_MISMATCH = "PAYMENT_RECORD_MISMATCH"          # Stripe charges vs the payments recorded against the invoice
CREDIT_NOTE_MISMATCH = "CREDIT_NOTE_MISMATCH"                # refund without the credit note (or vice versa) the books should show
REFUND_EXCEEDS_CHARGE = "REFUND_EXCEEDS_CHARGE"
UNRESOLVED_COMPONENT = "UNRESOLVED_COMPONENT"                # a payout line whose source is not a record we resolved
# informational (never blocking): the books explain them
PARTIAL_PAYMENT = "PARTIAL_PAYMENT"
REFUNDED = "REFUNDED"
DISPUTE_OPEN = "DISPUTE_OPEN"
NO_PROCESSOR_EVIDENCE = "NO_PROCESSOR_EVIDENCE"              # paid in the books with no Stripe charge: bank transfer, or evidence missing
LINES_UNVERIFIED = "LINES_UNVERIFIED"                        # line item ids were not read, so redevops:line cannot be checked

_STRUCTURAL = frozenset({AMBIGUOUS_REF, DUPLICATE_ACCOUNTING_INVOICE, DUPLICATE_CHARGE, AMBIGUOUS_SCOPE, LINK_CONFLICT, UNKNOWN_LINE, MISSING_ACCOUNTING_INVOICE,
                         MALFORMED_REF})
INFORMATIONAL = frozenset({PARTIAL_PAYMENT, REFUNDED, DISPUTE_OPEN, NO_PROCESSOR_EVIDENCE, LINES_UNVERIFIED, UNCONFIRMED_CANDIDATE})

# ── tags ─────────────────────────────────────────────────────────────────────────────────────────────────
TAG_KEYS = ("deal", "line", "invoice", "company")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_TEXT_TAG = re.compile(r"redevops:(deal|line|invoice|company)\s*=\s*([^;\s]*)", re.I)
_LEGACY_DEAL = re.compile(r"(?:hubspot[\s:/_-]*deal[\s:/_-]*|hs-deal-)(\d{1,20})", re.I)
_META_KEY = re.compile(r"^redevops[:_.](deal|line|invoice|company)$", re.I)


@dataclass(frozen=True)
class Tags:
    """The explicit references a record carries. ``values`` maps a key to its (de-duplicated, ordered) ids; ``malformed`` lists tag texts that
    were present but are not plain ids (a malformed tag blocks: it is never repaired)."""
    values: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    malformed: Tuple[str, ...] = ()

    def get(self, key: str) -> Tuple[str, ...]:
        return dict(self.values).get(key, ())

    def as_dict(self) -> dict:
        return {k: list(v) for k, v in self.values}


def _split(raw: str) -> List[str]:
    return [p.strip() for p in re.split(r"[|,]", str(raw)) if p.strip()]


def parse_tags(*sources: Any) -> Tags:
    """Collect explicit references from metadata mappings and memo texts. Unknown keys and free prose are ignored; they are not references."""
    found: Dict[str, List[str]] = {}
    bad: List[str] = []

    def add(key: str, raw: Any) -> None:
        for v in _split(raw):
            if _ID.match(v):
                if v not in found.setdefault(key, []):
                    found[key].append(v)
            else:
                bad.append(f"{key}={v[:40]!r}")

    for src in sources:
        if src is None or src == "":
            continue
        if isinstance(src, Mapping):
            for k, v in src.items():
                m = _META_KEY.match(str(k))
                if m and v not in (None, ""):
                    add(m.group(1).lower(), v)
        else:
            text = str(src)
            for m in _TEXT_TAG.finditer(text):
                add(m.group(1).lower(), m.group(2))
            for m in _LEGACY_DEAL.finditer(text):
                add("deal", m.group(1))
    return Tags(tuple((k, tuple(found[k])) for k in TAG_KEYS if k in found), tuple(bad))


# ── inputs ───────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Rec:
    """One record from one system, reduced to what identity needs. ``kind``: charge | refund | dispute | customer | invoice | payment."""
    provider: str
    kind: str
    id: str
    tags: Tags = Tags()
    amount: Optional[int] = None
    currency: str = ""
    date: str = ""
    customer: str = ""
    parent: str = ""                    # refund/dispute -> charge id; payment -> invoice DocNumber
    status: str = ""
    outstanding: Optional[int] = None   # accounting invoice only: open balance net of credit notes (negative = customer credit)

    def digest(self) -> str:
        body = {"p": self.provider, "k": self.kind, "id": self.id, "tags": self.tags.as_dict(), "a": self.amount, "c": self.currency,
                "parent": self.parent}
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]


@dataclass(frozen=True)
class DealView:
    id: str
    name: str
    amount: int
    currency: str
    close_date: str
    company_ids: Tuple[str, ...] = ()
    lines: Optional[Tuple[Tuple[str, int], ...]] = None     # (line item id, amount); None when the line item ids were not read
    line_total: int = 0
    line_count: int = 0
    digest: str = ""                                        # the canonical Deal's own content digest (changes when the CRM record does)


@dataclass(frozen=True)
class Evidence:
    deals: Tuple[DealView, ...] = ()
    charges: Tuple[Rec, ...] = ()
    refunds: Tuple[Rec, ...] = ()
    disputes: Tuple[Rec, ...] = ()
    customers: Tuple[Rec, ...] = ()
    invoices: Tuple[Rec, ...] = ()          # accounting invoices
    payments: Tuple[Rec, ...] = ()          # accounting payments (parent = DocNumber)
    settled: Mapping[str, int] = field(default_factory=dict)    # DocNumber -> refund settlement ALREADY posted by our own clearing entry
    register_available: bool = True         # False: the accounting side could not list invoices carrying a deal reference


# ── outputs ──────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class XException:
    code: str
    deal: str                               # deal id, or "" when no deal could be named
    subject: Tuple[str, ...]                # record ids involved (sorted)
    detail: str
    blocking: bool = True

    def as_dict(self) -> dict:
        return {"code": self.code, "deal": self.deal, "subject": list(self.subject), "detail": self.detail, "blocking": self.blocking}


def _exc(code: str, deal: str, subject: Iterable[str], detail: str, *, blocking: Optional[bool] = None) -> XException:
    return XException(code, deal, tuple(sorted(set(subject))), detail, (code not in INFORMATIONAL) if blocking is None else blocking)


@dataclass(frozen=True)
class DealLink:
    deal: DealView
    charges: Tuple[Rec, ...] = ()
    refunds: Tuple[Rec, ...] = ()
    disputes: Tuple[Rec, ...] = ()
    invoices: Tuple[Rec, ...] = ()
    payments: Tuple[Rec, ...] = ()
    exceptions: Tuple[XException, ...] = ()
    invoice_of_charge: Mapping[str, str] = field(default_factory=dict)   # charge id -> DocNumber, only where exactly one invoice can be meant

    @property
    def blocking(self) -> Tuple[XException, ...]:
        return tuple(e for e in self.exceptions if e.blocking)

    @property
    def clean(self) -> bool:
        return not self.blocking


@dataclass(frozen=True)
class Resolution:
    links: Tuple[DealLink, ...]
    global_exceptions: Tuple[XException, ...]       # exceptions no deal could own (orphans, unlinked charges)
    candidates: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)

    def exceptions(self) -> Tuple[XException, ...]:
        return tuple(self.global_exceptions) + tuple(e for l in self.links for e in l.exceptions)

    def invoice_refs(self) -> Dict[str, str]:
        """Stripe source id (charge, refund, dispute) -> accounting DocNumber, for every component whose invoice is unambiguous. This is what
        the payout provider is given (``StripePayoutsProvider(invoice_refs=...)``): a refund with no entry here is REFUSED by the accounting
        contract (R6b), never guessed."""
        out: Dict[str, str] = {}
        for l in self.links:
            for cid, inv in l.invoice_of_charge.items():
                out[cid] = inv
                for r in l.refunds:
                    if r.parent == cid:
                        out[r.id] = inv
                for d in l.disputes:
                    if d.parent == cid:
                        out[d.id] = inv
        return out

    def link_for(self, deal_id: str) -> Optional[DealLink]:
        return next((l for l in self.links if l.deal.id == deal_id), None)


# ── resolution ───────────────────────────────────────────────────────────────────────────────────────────
def _unit(rec: Rec) -> Tuple[Optional[str], str]:
    """(billing unit, problem). ``*`` = the whole deal; otherwise one line item id."""
    lines = rec.tags.get("line")
    if len(lines) > 1:
        return None, f"{rec.provider} {rec.kind} {rec.id} names several line items {list(lines)}"
    return (lines[0] if lines else "*"), ""


def resolve(ev: Evidence) -> Resolution:
    deals = {d.id: d for d in ev.deals}
    glob: List[XException] = []
    per: Dict[str, Dict[str, list]] = {i: {"charges": [], "refunds": [], "disputes": [], "invoices": [], "exc": []} for i in deals}
    charge_by_id = {c.id: c for c in ev.charges}

    def claim(rec: Rec, label: str) -> Optional[str]:
        """The one deal a record explicitly names, or None (with the exception recorded) when it names none, several or an unknown one."""
        if rec.tags.malformed:
            glob.append(_exc(MALFORMED_REF, "", [rec.id], f"{label} {rec.id}: reference(s) {list(rec.tags.malformed)} are not plain ids"))
        ds = rec.tags.get("deal")
        if len(ds) > 1:
            glob.append(_exc(AMBIGUOUS_REF, "", [rec.id], f"{label} {rec.id} names {len(ds)} deals {list(ds)}: not linked"))
            for d in ds:
                if d in per:
                    per[d]["exc"].append(_exc(AMBIGUOUS_REF, d, [rec.id], f"{label} {rec.id} also names other deals {[x for x in ds if x != d]}"))
            return None
        if not ds:
            return ""
        if ds[0] not in deals:
            glob.append(_exc(ORPHAN_REF, "", [rec.id], f"{label} {rec.id} names deal {ds[0]}, which the CRM read does not contain"))
            return None
        return ds[0]

    # accounting invoices first: their own tag, then what a charge says about them
    inv_by_id: Dict[str, Rec] = {}
    for inv in ev.invoices:
        if inv.id in inv_by_id:
            glob.append(_exc(DUPLICATE_DOCNUMBER, "", [inv.id], f"the accounting system returned DocNumber {inv.id} more than once"))
        inv_by_id.setdefault(inv.id, inv)
    inv_deal: Dict[str, str] = {}           # DocNumber -> deal id (explicit)
    unlinked_invoices: List[Rec] = []
    for inv in inv_by_id.values():
        d = claim(inv, "invoice")
        if d:
            inv_deal[inv.id] = d
        elif d == "":
            unlinked_invoices.append(inv)

    unlinked_charges: List[Rec] = []
    charge_deal: Dict[str, str] = {}
    for c in ev.charges:
        d = claim(c, "charge")
        if d:
            charge_deal[c.id] = d
            per[d]["charges"].append(c)
        elif d == "":
            unlinked_charges.append(c)

    for c in ev.charges:                                    # charge -> invoice (explicit) must agree with invoice -> deal
        d = charge_deal.get(c.id)
        named = c.tags.get("invoice")
        if len(named) > 1:
            glob.append(_exc(AMBIGUOUS_REF, "", [c.id], f"charge {c.id} names {len(named)} invoices {list(named)}: not linked"))
            continue
        if not d or not named:
            continue
        n = named[0]
        if n not in inv_by_id:
            per[d]["exc"].append(_exc(MISSING_ACCOUNTING_INVOICE, d, [c.id, n], f"charge {c.id} names invoice {n}, which the accounting system does not have"))
        elif n in inv_deal and inv_deal[n] != d:
            per[d]["exc"].append(_exc(LINK_CONFLICT, d, [c.id, n], f"charge {c.id} says deal {d} / invoice {n}, but invoice {n} says deal {inv_deal[n]}"))
        elif n not in inv_deal:
            inv_deal[n] = d                                  # an explicit statement by the charge; the invoice carries no contrary one

    for inv_id, d in inv_deal.items():
        per[d]["invoices"].append(inv_by_id[inv_id])

    # refunds and disputes belong to the deal of their charge; an own deal tag must agree
    for kind, recs in (("refunds", ev.refunds), ("disputes", ev.disputes)):
        for r in recs:
            ch = charge_by_id.get(r.parent)
            own = claim(r, kind[:-1])
            if ch is None:
                glob.append(_exc(ORPHAN_REF, "", [r.id, r.parent], f"{kind[:-1]} {r.id} belongs to charge {r.parent}, which was not read"))
                continue
            d = charge_deal.get(ch.id)
            if not d:
                glob.append(_exc(UNRESOLVED_COMPONENT, "", [r.id, ch.id], f"{kind[:-1]} {r.id}: its charge {ch.id} is not linked to a deal"))
                continue
            if own and own != d:
                per[d]["exc"].append(_exc(LINK_CONFLICT, d, [r.id, ch.id], f"{kind[:-1]} {r.id} says deal {own}, its charge {ch.id} says deal {d}"))
                continue
            per[d][kind].append(r)

    cust_company = {c.id: c.tags.get("company") for c in ev.customers}
    pay_by_inv: Dict[str, List[Rec]] = {}
    for p in ev.payments:
        pay_by_inv.setdefault(p.parent, []).append(p)

    cand_map: Dict[str, Tuple[str, ...]] = {}
    links: List[DealLink] = []
    for did, deal in deals.items():
        b = per[did]
        exc: List[XException] = list(b["exc"])
        charges, invoices = list(b["charges"]), list(b["invoices"])

        # line scoping: every record is whole-deal ("*") or names one line item
        known_lines = {l for l, _ in deal.lines} if deal.lines is not None else None
        scopes: Dict[str, Dict[str, List[Rec]]] = {"inv": {}, "chg": {}}
        for tag, recs in (("inv", invoices), ("chg", charges)):
            for r in recs:
                u, problem = _unit(r)
                if u is None:
                    exc.append(_exc(AMBIGUOUS_REF, did, [r.id], problem))
                    continue
                if u != "*" and known_lines is not None and u not in known_lines:
                    exc.append(_exc(UNKNOWN_LINE, did, [r.id], f"{r.kind} {r.id} names line item {u}, which deal {did} does not have"))
                    continue
                if u != "*" and known_lines is None:
                    exc.append(_exc(LINES_UNVERIFIED, did, [r.id], f"line item ids were not read: {r.kind} {r.id} names line {u} unchecked"))
                scopes[tag].setdefault(u, []).append(r)
        for tag in ("inv", "chg"):
            if "*" in scopes[tag] and len(scopes[tag]) > 1:
                ids = [r.id for rs in scopes[tag].values() for r in rs]
                exc.append(_exc(AMBIGUOUS_SCOPE, did, ids, f"deal {did} has {'invoices' if tag == 'inv' else 'charges'} for the whole deal and for single lines"))
        for u, rs in scopes["inv"].items():
            if len(rs) > 1:
                exc.append(_exc(DUPLICATE_ACCOUNTING_INVOICE, did, [r.id for r in rs],
                                f"{len(rs)} accounting invoices {sorted(r.id for r in rs)} reference deal {did}"
                                + ("" if u == "*" else f" line {u}") + ": none is chosen"))
        for u, rs in scopes["chg"].items():
            seen: Dict[Tuple[Optional[int], str], List[Rec]] = {}
            for r in rs:
                seen.setdefault((r.amount, r.currency), []).append(r)
            for (amt, cur), same in seen.items():
                if len(same) > 1:
                    exc.append(_exc(DUPLICATE_CHARGE, did, [r.id for r in same],
                                    f"{len(same)} Stripe charges {sorted(r.id for r in same)} of {amt} {cur} reference deal {did}"
                                    + ("" if u == "*" else f" line {u}") + ": none is chosen"))

        # customer: a Stripe customer that explicitly belongs to another company is a conflict
        for c in charges:
            comp = cust_company.get(c.customer, ())
            if comp and deal.company_ids and not set(comp) & set(deal.company_ids):
                exc.append(_exc(CUSTOMER_CONFLICT, did, [c.id, c.customer],
                                f"charge {c.id} is for Stripe customer {c.customer}, which names company {list(comp)}; the deal's company is {list(deal.company_ids)}"))

        # which invoice a charge pays: only where exactly one is possible (explicit charge->invoice, else the single invoice of its unit)
        ioc: Dict[str, str] = {}
        dup_units = {u for u, rs in scopes["inv"].items() if len(rs) > 1}
        for u, rs in scopes["chg"].items():
            inv_here = scopes["inv"].get(u, []) if u != "*" else scopes["inv"].get("*", [])
            for c in rs:
                named = c.tags.get("invoice")
                if len(named) == 1 and named[0] in {i.id for i in invoices}:
                    ioc[c.id] = named[0]
                elif not named and len(inv_here) == 1 and u not in dup_units:
                    ioc[c.id] = inv_here[0].id
        pays = [p for i in invoices for p in pay_by_inv.get(i.id, [])]
        if not ({e.code for e in exc} & _STRUCTURAL):       # amounts over an ambiguous set of records would be meaningless: report the ambiguity only
            exc += _consistency(deal, scopes, charges, b["refunds"], b["disputes"], invoices, pays, ev, ioc)

        # corroboration only: look-alikes for a deal with money or no invoice, never linked
        if not invoices:
            looks = [i for i in unlinked_invoices if i.currency == deal.currency and i.amount == deal.amount and _near(i.date, deal.close_date)]
            if looks:
                cand_map[did] = tuple(sorted(i.id for i in looks))
                exc.append(_exc(UNCONFIRMED_CANDIDATE, did, [i.id for i in looks],
                                f"invoice(s) {sorted(i.id for i in looks)} look like deal {did} (amount, currency, date) but reference no deal: a person must confirm"))
        links.append(DealLink(deal, tuple(charges), tuple(b["refunds"]), tuple(b["disputes"]), tuple(invoices), tuple(pays), tuple(exc), ioc))

    for c in unlinked_charges:                               # a charge no explicit reference ties to a deal
        looks = [d.id for d in ev.deals if d.currency == c.currency and d.amount == c.amount and _near(c.date, d.close_date)]
        if looks:
            cand_map[c.id] = tuple(sorted(looks))
        glob.append(_exc(UNLINKED_CHARGE, "", [c.id] + looks,
                         f"charge {c.id} carries no redevops:deal reference" + (f"; deal(s) {sorted(looks)} look like it (amount, currency, date) but are not linked" if looks else "")))
    return Resolution(tuple(links), tuple(glob), cand_map)


def _near(a: str, b: str, days: int = 45) -> bool:
    from datetime import datetime
    try:
        return abs((datetime.strptime(a[:10], "%Y-%m-%d") - datetime.strptime(b[:10], "%Y-%m-%d")).days) <= days
    except ValueError:
        return False


def _consistency(deal: DealView, scopes: Mapping[str, Mapping[str, Sequence[Rec]]], charges: Sequence[Rec], refunds: Sequence[Rec],
                 disputes: Sequence[Rec], invoices: Sequence[Rec], pays: Sequence[Rec], ev: Evidence, ioc: Mapping[str, str]) -> List[XException]:
    """The amount, currency, payment and credit-note checks for ONE deal whose records are linked. Corroboration, not identity."""
    out: List[XException] = []
    did = deal.id
    currencies = {x for x in [deal.currency] + [r.currency for r in list(invoices) + list(charges) + list(refunds)] if x}
    if len(currencies) > 1:
        out.append(_exc(CURRENCY_MISMATCH, did, [r.id for r in list(invoices) + list(charges)],
                        f"deal {did} / invoice / charge currencies differ {sorted(currencies)}: amounts are not compared"))
        return out
    inv_total = sum(i.amount or 0 for i in invoices)
    gross = sum(c.amount or 0 for c in charges)
    refunded = sum(r.amount or 0 for r in refunds)

    pairs: List[str] = []
    if deal.line_count and deal.amount != deal.line_total:
        pairs.append(f"deal {deal.amount} != line items {deal.line_total}")
    if invoices:
        if "*" in scopes["inv"] and len(scopes["inv"]) == 1:
            if inv_total != deal.amount:
                pairs.append(f"deal {deal.amount} != invoice {inv_total}")
            if deal.line_count and deal.line_total != inv_total and deal.amount == deal.line_total:
                pairs.append(f"line items {deal.line_total} != invoice {inv_total}")
        elif deal.lines is not None:
            amounts = dict(deal.lines)
            for u, rs in scopes["inv"].items():
                if u != "*" and len(rs) == 1 and u in amounts and (rs[0].amount or 0) != amounts[u]:
                    pairs.append(f"line {u} {amounts[u]} != invoice {rs[0].id} {rs[0].amount}")
    if pairs:
        out.append(_exc(AMOUNT_MISMATCH, did, [i.id for i in invoices], "; ".join(pairs)))

    if charges and not invoices:
        out.append(_exc(MISSING_ACCOUNTING_INVOICE, did, [c.id for c in charges],
                        f"{gross} {deal.currency} was received for deal {did} but no accounting invoice references it"))
    if invoices and charges:
        if gross > inv_total:
            out.append(_exc(OVERPAYMENT, did, [c.id for c in charges] + [i.id for i in invoices],
                            f"Stripe received {gross} against invoice total {inv_total} ({gross - inv_total} too much): refund or apply is a person's decision"))
        elif gross < inv_total:
            out.append(_exc(PARTIAL_PAYMENT, did, [c.id for c in charges], f"{gross} of {inv_total} received; {inv_total - gross} remains due", blocking=False))
        pay_total = sum(p.amount or 0 for p in pays)
        if pay_total != gross:
            out.append(_exc(PAYMENT_RECORD_MISMATCH, did, [c.id for c in charges] + [p.id for p in pays],
                            f"Stripe charges total {gross} but the accounting payments applied to the invoice total {pay_total}"))
    elif invoices and not charges and pays:
        out.append(_exc(NO_PROCESSOR_EVIDENCE, did, [p.id for p in pays], f"invoice paid in the books ({sum(p.amount or 0 for p in pays)}) with no Stripe charge: bank transfer, or evidence missing"))

    for r in refunds:
        if (r.amount or 0) > gross:
            out.append(_exc(REFUND_EXCEEDS_CHARGE, did, [r.id], f"refund {r.id} of {r.amount} exceeds the charges received ({gross})"))
    if refunds:
        out.append(_exc(REFUNDED, did, [r.id for r in refunds], f"{refunded} refunded of {gross}: net {gross - refunded}", blocking=False))
    for d in disputes:
        out.append(_exc(DISPUTE_OPEN, did, [d.id], f"dispute {d.id} holds {d.amount} ({d.status or 'open'}): an open item, not a write-off", blocking=False))

    # credit notes: the books should already hold what Stripe refunded, net of what our own clearing entry has settled
    if invoices and charges and all(i.outstanding is not None for i in invoices):
        pay_total = sum(p.amount or 0 for p in pays)
        settled = sum(ev.settled.get(i.id, 0) for i in invoices)
        want = inv_total - pay_total - refunded + settled
        have = sum(i.outstanding or 0 for i in invoices)
        if want != have:
            out.append(_exc(CREDIT_NOTE_MISMATCH, did, [i.id for i in invoices],
                            f"invoice outstanding is {have}, expected {want} (invoice {inv_total} - payments {pay_total} - refunds {refunded}"
                            + (f" + settled {settled}" if settled else "") + "): the credit note for a refund is missing or different"))
    return out
