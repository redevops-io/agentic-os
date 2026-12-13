"""The combined Stripe -> QuickBooks -> Excel workflow up to the payout-dependent step, with every step labelled by what it really touched.

    STRIPE_ALLOW_TEST_SECRET_KEY=1 STRIPE_API_KEY=... INTUIT_CLIENT_ID=... INTUIT_CLIENT_SECRET=... \\
        python -m agentic_os.integration.experiments.prepayout_workflow

Until Stripe's automatic payout exists (2026-12-20) and its itemised balance transactions are read back, the payout-dependent steps cannot
be live. This run therefore separates what is evidence from what is stand-in:

  LIVE      Stripe TEST account: livemode=false proof, balance transactions compared with the seeded figures (GET only).
  LIVE      QuickBooks SANDBOX: invoices SYN-INV-A/B/C, their payments and the credit memo read back and compared with Stripe (reads only).
  LIVE      The reconciliation engine run against the live QuickBooks sandbox with a stand-in payout: it must stop (no deposit exists in
            the books yet, and no approval exists) and write NOTHING. The count of POSTs to the company is checked.
  HYBRID    The same figures, taken from the live reads, run through the full control path against a synthetic QuickBooks: proposal,
            refusal without approval, a wrong fingerprint declined, approval bound to the fingerprint, one write, independent read-back,
            receipt, idempotent re-run, plus the exceptions (variance, missing fee, deposit missing) that must post nothing.
  FIXTURE   Nothing else. The payout id is synthetic and the bank deposit is synthetic; both are labelled.
  FILE      The three-sheet Excel working paper: governed save, read-back, independent Decimal calculation, LibreOffice recalculation
            when installed, approved edits (:mod:`.excel_working_paper_check`).

The net of the live balance transactions is the "expected payout (unverified)"; it stays that until the real payout is verified. No
clearing entry and no bank deposit is written to the live sandbox by this module, ever.
"""
from __future__ import annotations

import copy
import datetime
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .. import stripe_sandbox_actual as sbx
from .. import stripe_sandbox_readcheck as rc
from ..accounting_contract import decimal_str
from ..accounting_fixture import AccountingScenario, InvoiceSpec, PaymentSpec
from ..provider import IntegrationError
from ..providers import quickbooks_seed as qs
from ..providers._wire import http_request
from ..providers.quickbooks import QuickBooksIntegrationProvider, deny_all
from ..providers.stripe_payouts import StripePayoutsProvider
from ..reconciliation import BalanceTxn
from ..testkit import PayoutFixture
from . import payout_reconciliation_demo as demo
from .payout_reconciliation import run_payout_reconciliation

Out = Callable[[str], None]
PREPAYOUT_ID = "po_PREPAYOUT_SYNTHETIC"
BOOKS = tuple(ref for ref, _ in sbx.INVOICES)


@dataclass
class Step:
    label: str          # LIVE | LIVE-REFUSAL | HYBRID | FIXTURE | FILE
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Report:
    steps: List[Step] = field(default_factory=list)
    net_minor: int = 0
    qbo_writes: int = 0
    stripe_non_get: int = 0

    def add(self, label: str, name: str, ok: bool, detail: str = "") -> bool:
        self.steps.append(Step(label, name, bool(ok), detail))
        return bool(ok)

    @property
    def ok(self) -> bool:
        return bool(self.steps) and all(s.ok for s in self.steps)


class Recorder:
    """Wraps the HTTP function: keeps the raw Stripe balance-transaction pages (in memory only) and counts every write to either
    system, so "nothing was written" is a measured fact."""

    def __init__(self, inner: Optional[Callable] = None):
        self.inner = inner or http_request
        self.raw_txns: List[dict] = []
        self.qbo_writes: List[str] = []
        self.stripe_non_get: List[str] = []

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
        status, data = self.inner(method, url, headers, body)
        if "stripe.com" in url:
            if method != "GET":
                self.stripe_non_get.append(method)
            elif "/v1/balance_transactions" in url and "payout=" not in url and isinstance(data, Mapping) \
                    and isinstance(data.get("data"), list):
                have = {t["id"] for t in self.raw_txns if isinstance(t, Mapping)}
                self.raw_txns.extend(copy.deepcopy(t) for t in data["data"] if isinstance(t, Mapping) and t.get("id") not in have)
        elif method != "GET" and "/v3/company/" in url:
            self.qbo_writes.append(f"{method} {url.split('/v3/company/')[1].split('?')[0].split('/', 1)[-1]}")
        return status, data


def derive_invoice_refs(lines: List[Mapping[str, Any]]) -> Dict[str, str]:
    """Stripe names no accounting document, so the link is derived from the seeded amounts, and only if each amount is unambiguous:
    payments 4,200.00 -> A, 3,550.00 -> B, 2,070.00 and 180.00 -> C; the 250.00 refund -> B; the 180.00 dispute -> C."""
    by_amount = {p[2]: p[1] for p in sbx.PAYMENTS}
    refs: Dict[str, str] = {}
    for ln in lines:
        typ, amt, src = ln["type"], int(ln["amount"]), ln.get("source", "")
        ref = by_amount.get(amt) if typ == "charge" else sbx.REFUND[1] if (typ == "refund" and amt == sbx.REFUND[2]) \
            else sbx.DISPUTE[1] if (typ == "dispute" and amt == sbx.DISPUTE[2]) else None
        if ref and src:
            if refs.get(src, ref) != ref:
                raise ValueError("ambiguous invoice link")
            refs[src] = ref
    return refs


def _scenario(lines: List[Mapping[str, Any]], books_view: Mapping[str, Any], net: int) -> AccountingScenario:
    """The accounting scenario from the LIVE reads; payout id and bank deposit are the labelled stand-ins."""
    txns = [BalanceTxn(ln["id"], ln["type"], int(ln["amount"]), ln["currency"], ln.get("description", ""), ln.get("invoice_ref", ""))
            for ln in lines]
    invs = [InvoiceSpec(r, str(books_view[r]["customer"]), int(books_view[r]["amount"]), "", "") for r in BOOKS]
    pays = [PaymentSpec(p["id"], r, int(p["amount"]), "") for r in BOOKS for p in books_view[r]["payments"]]
    cn = [{"ref": sbx.CREDIT_NOTE_REF, "invoice_ref": sbx.REFUND[1], "amount": int(books_view[sbx.REFUND[1]]["credit_held"]), "issued": ""}]
    disputes = [{"id": ln["source"], "invoice_ref": ln["invoice_ref"], "amount": int(ln["amount"]), "status": "needs_response"}
                for ln in lines if ln["type"] == "dispute"]
    return AccountingScenario(name="stripe_sandbox_prepayout_hybrid",
                              payout=PayoutFixture(PREPAYOUT_ID, "usd", net_amount=net, bank_deposit=net, txns=txns),
                              invoices=invs, payments=pays, credit_notes=cn, disputes=disputes, payout_date=sbx.FUNDS_MATURE)


def run(env: Optional[Mapping[str, str]] = None, *, request: Optional[Callable] = None, out: Out = print,
        workbook_dir: str = "", excel: bool = True) -> Report:
    e = qs.with_connection_config(qs.with_env_aliases(dict(os.environ if env is None else env)))
    rec = Recorder(request)
    rep = Report()
    say = lambda s="": out(s)      # noqa: E731

    # LIVE: Stripe -----------------------------------------------------------------------------------------
    say("PRE-PAYOUT WORKFLOW (the payout-dependent steps are stand-ins until the payout exists and is verified)")
    try:
        stripe = StripePayoutsProvider(e.get("STRIPE_API_KEY", ""), request=rec,
                                       allow_test_secret_key=str(e.get("STRIPE_ALLOW_TEST_SECRET_KEY", "")).strip() in ("1", "true", "yes"))
        payouts = stripe.search_objects("payout", {})
        lines = [o.normalized_fields for o in stripe.search_objects("balance_transaction", {"scope": "account"})]
    except IntegrationError as ex:
        rep.add("LIVE", "Stripe read", False, f"{ex.code.value}: {str(ex)[:160]}")
        say(f"[LIVE] Stripe read FAILED: {ex.code.value}")
        return rep
    rows = rc.compare(rc.summarise(lines))
    rep.add("LIVE", "Stripe TEST account: livemode=false proof passed", bool(stripe.warnings), "GET /v1/balance was the first call")
    rep.add("LIVE", "Stripe balance transactions equal the seeded figures", all(r["match"] for r in rows),
            "; ".join(f"{r['item']}: {rc._fmt(r['found'])}" for r in rows if not r["match"]) or f"{len(lines)} lines, all items match")
    auto = [p for p in payouts if p.normalized_fields.get("automatic")]
    rep.add("LIVE", "no automatic payout yet, so the net stays 'expected payout (unverified)'", not auto,
            f"{len(payouts)} payout(s) found, {len(auto)} automatic")
    t = rc.summarise(lines)
    net = int(t["net"])
    rep.net_minor = net
    say(f"[LIVE] Stripe: {len(lines)} lines; gross {decimal_str(sum(t['charges']), 'usd')}, card fees {decimal_str(t['card_fees'], 'usd')}, "
        f"dispute fee {decimal_str(t['dispute_fee'], 'usd')}, refund {decimal_str(sum(t['refunds']), 'usd')}, dispute "
        f"{decimal_str(sum(t['disputes']), 'usd')}; net {decimal_str(net, 'usd')} = {sbx.PAYOUT_LABEL_UNVERIFIED}")
    try:
        refs = derive_invoice_refs(lines)
    except ValueError:
        rep.add("LIVE", "invoice link derivable from the amounts", False, "ambiguous")
        return rep
    linked = StripePayoutsProvider(e.get("STRIPE_API_KEY", ""), request=rec, invoice_refs=refs,
                                   allow_test_secret_key=bool(stripe.warnings))
    lines = [o.normalized_fields for o in linked.search_objects("balance_transaction", {"scope": "account"})]
    rep.add("LIVE", "every charge, refund, dispute and dispute fee is linked to an invoice",
            all(ln.get("invoice_ref") for ln in lines if ln["type"] in ("charge", "refund", "dispute")
                or (ln["type"] == "fee" and ln["reporting_category"] == "dispute")))

    # LIVE: QuickBooks sandbox (reads) --------------------------------------------------------------------------
    try:
        books = QuickBooksIntegrationProvider.from_env(env=e, approval=deny_all, request=rec)
        view: Dict[str, Dict[str, Any]] = {}
        for ref in BOOKS:
            o = books.read_object("invoice", ref)
            if o is None:
                view[ref] = {}
                continue
            f = dict(o.normalized_fields)
            f["payments"] = [p.normalized_fields for p in books.search_objects("payment", {"invoice_ref": ref})]
            view[ref] = f
        entries = books.search_objects("journal_entry", {"DocNumber": ("like", "RDO-%")})
        deposits = books.search_objects("deposit", {"payout_ref": PREPAYOUT_ID})
    except IntegrationError as ex:
        rep.add("LIVE", "QuickBooks sandbox read", False, f"{ex.code.value}: {str(ex)[:160]}")
        say(f"[LIVE] QuickBooks read FAILED: {ex.code.value}")
        return rep
    exp_inv = dict(sbx.INVOICES)
    exp_pay = {"SYN-INV-A": [420000], "SYN-INV-B": [355000], "SYN-INV-C": sorted([207000, 18000])}
    ok_books = all(view[r] and int(view[r]["amount"]) == exp_inv[r] and int(view[r]["balance"]) == 0
                   and sorted(int(p["amount"]) for p in view[r]["payments"]) == exp_pay[r] for r in BOOKS)
    rep.add("LIVE", "QuickBooks sandbox invoices and payments equal Stripe's charges (all three paid)", ok_books,
            "; ".join(f"{r}: amount {decimal_str(int(view[r].get('amount', 0)), 'usd')}, paid by "
                      f"{[decimal_str(int(p['amount']), 'usd') for p in view[r].get('payments', [])]}" for r in BOOKS))
    rep.add("LIVE", "credit memo for the 250.00 refund is held against SYN-INV-B", int(view[sbx.REFUND[1]].get("credit_held", 0)) == sbx.REFUND[2],
            f"credit held {decimal_str(int(view[sbx.REFUND[1]].get('credit_held', 0)), 'usd')}")
    rep.add("LIVE", "the books hold no clearing entry and no deposit for the payout yet", not entries and not deposits,
            f"{len(entries)} clearing entries, {len(deposits)} deposits")
    say("[LIVE] QuickBooks sandbox: " + "; ".join(f"{r} {decimal_str(int(view[r].get('amount', 0)), 'usd')}" for r in BOOKS)
        + f"; credit memo {decimal_str(int(view[sbx.REFUND[1]].get('credit_held', 0)), 'usd')}")
    if not ok_books:
        return rep

    # the stand-in payout, built from the live Stripe lines --------------------------------------------------------------
    payout_raw = {"id": PREPAYOUT_ID, "object": "payout", "amount": net, "currency": "usd", "automatic": True, "status": "pending",
                  "livemode": False, "arrival_date": 0, "created": 0, "method": "standard", "type": "bank_account"}
    sc = _scenario(lines, view, net)
    synth_req = sbx.fixture_stripe_request(payout_raw, copy.deepcopy(rec.raw_txns))
    synth_stripe = StripePayoutsProvider("rk_test_FIXTURE_SYNTHETIC_KEY", request=synth_req, sleep=lambda s: None, invoice_refs=refs)

    # LIVE refusal: engine against the live sandbox books ---------------------------------------------------------------
    before = len(rec.qbo_writes)
    outcome = run_payout_reconciliation(synth_stripe, books, books, PREPAYOUT_ID)
    stopped = (not outcome.ok) and len(rec.qbo_writes) == before
    rep.add("LIVE-REFUSAL", "engine against the live sandbox with the stand-in payout stops and writes nothing", stopped,
            f"reconciled={outcome.reconciliation.reconciled}; POSTs to the company: {len(rec.qbo_writes) - before}; "
            + ((outcome.exception.detail if outcome.exception else "") or
               (outcome.discharge.exception.detail if outcome.discharge and outcome.discharge.exception else ""))[:140])
    say(f"[LIVE-REFUSAL] engine vs live sandbox: {'stopped, nothing written' if stopped else 'DID NOT STOP'}; "
        f"reconciled={outcome.reconciliation.reconciled}")

    # HYBRID: the full control path with the live-derived figures ------------------------------------------------------------
    banner = ("HYBRID RUN: Stripe lines and QuickBooks invoices/payments were read LIVE; the payout id and the bank deposit are SYNTHETIC "
              "and the QuickBooks write goes to a synthetic fake. Not live-verified.")
    kw = dict(mode="fixture", fixture_scenario=sc, fixture_stripe_request=synth_req, fixture_refs=refs, banner=banner,
              write_workbook=False, out=lambda s: None)
    plan = demo.run_demo(**kw)
    rep.add("HYBRID", "proposal: balanced entry, fingerprint, nothing written, labelled 'expected payout (unverified)'",
            plan.status == "awaiting_approval" and bool(plan.fingerprint) and plan.writes_before_approval == 0
            and any(sbx.PAYOUT_LABEL_UNVERIFIED in x for x in plan.transcript), plan.fingerprint[:12])
    lines_by_role: Dict[str, int] = {}
    for ln in plan.plan_lines:
        lines_by_role[ln["role"]] = lines_by_role.get(ln["role"], 0) + int(ln["amount"])
    rep.add("HYBRID", "proposal carries the refund on SYN-INV-B and the dispute hold plus fee on SYN-INV-C",
            lines_by_role.get("refund_settlement") == sbx.REFUND[2] and lines_by_role.get("dispute_hold") == sbx.DISPUTE[2]
            and any(l["role"] == "refund_settlement" and l.get("invoice_ref") == "SYN-INV-B" for l in plan.plan_lines)
            and any(l["role"] == "dispute_hold" and l.get("invoice_ref") == "SYN-INV-C" for l in plan.plan_lines)
            and any(l["role"] == "processor_fees" and l.get("invoice_ref") == "SYN-INV-C" and int(l["amount"]) == sbx.DISPUTE_FEE
                    for l in plan.plan_lines))
    wrong = demo.run_demo(approve="0" * 32, **kw)
    rep.add("HYBRID", "an approval that is not this proposal's fingerprint is declined; nothing is written",
            wrong.status == "declined" and wrong.writes_total == 0)
    done = demo.run_demo(approve=plan.fingerprint, **kw)
    rb = done.read_back
    rep.add("HYBRID", "approval bound to the fingerprint: one write, independent read-back equals the approved lines, balanced",
            done.status == "completed" and done.writes_total == 1 and rb.get("lines_equal_plan") is True and rb.get("balanced") is True)
    rec_ok = bool(done.outcome and done.outcome.discharge and done.outcome.discharge.satisfied
                  and done.outcome.discharge.receipt and done.outcome.discharge.receipt.observed_state)
    rep.add("HYBRID", "audit receipt: obligation SATISFIED only after the read-back saw the entry", rec_ok,
            (done.outcome.discharge.receipt.trigger if rec_ok else ""))
    rep.add("HYBRID", "idempotency: the re-run finds its own entry and writes nothing twice",
            any("same entry observed, no second entry: YES" in x for x in done.transcript) and done.writes_total == 1)
    oi = rb.get("open_items") or []
    rep.add("HYBRID", "exception handling: the 180.00 dispute stays an open hold on SYN-INV-C (not a write-off)",
            len(oi) == 1 and int(oi[0]["amount"]) == sbx.DISPUTE[2] and oi[0]["invoice_ref"] == "SYN-INV-C")
    # variance: the reported payout is 1.37 short of its components -> nothing may be posted
    short = dict(payout_raw, amount=net - 137)
    v = demo.run_demo(**{**kw, "fixture_stripe_request": sbx.fixture_stripe_request(short, copy.deepcopy(rec.raw_txns))}, approve="x")
    rep.add("HYBRID", "exception: a payout that does not rebuild from its lines is a variance; nothing is proposed or written",
            v.status == "variance" and v.writes_total == 0)
    miss = [t_ for t_ in rec.raw_txns if not (t_.get("reporting_category") == "charge" and int(t_.get("amount", 0)) == 420000)]
    m = demo.run_demo(**{**kw, "fixture_stripe_request": sbx.fixture_stripe_request(dict(payout_raw, amount=sum(int(t_["net"]) for t_ in miss)),
                                                                                    copy.deepcopy(miss))}, approve="x")
    rep.add("HYBRID", "exception: a payout missing a charge leaves invoice SYN-INV-A unmatched; nothing is written",
            m.status != "completed" and m.writes_total == 0 and m.read_back == {}, m.status)
    say(f"[HYBRID] proposal {plan.fingerprint[:12]}..., wrong fingerprint {wrong.status}, approved {done.status}, writes {done.writes_total}")

    # FILE: the Excel working paper ------------------------------------------------------------------------------------------
    if excel and done.outcome is not None:
        from . import excel_working_paper_check as wp
        try:
            wr = wp.verify_working_paper(sc, done.outcome, plan.fingerprint, workbook_dir, out=lambda s: None)
            for c in wr.checks:
                rep.add("FILE", "Excel: " + c.name, c.passed, c.detail)
            say(f"[FILE] working paper: {sum(c.passed for c in wr.checks)}/{len(wr.checks)} checks; LibreOffice {wr.calculation_status}")
        except Exception as ex:                                  # noqa: BLE001 - openpyxl is an optional extra
            rep.add("FILE", "Excel working paper verification", False, f"{type(ex).__name__}: {str(ex)[:120]}")

    rep.qbo_writes, rep.stripe_non_get = len(rec.qbo_writes), len(rec.stripe_non_get)
    rep.add("LIVE", "no write was sent to Stripe or to the QuickBooks company by this run", not rec.qbo_writes and not rec.stripe_non_get,
            f"QuickBooks writes {len(rec.qbo_writes)}, Stripe non-GET {len(rec.stripe_non_get)}")
    return rep


def main(argv: Optional[List[str]] = None, out: Out = print) -> int:
    rep = run(out=out)
    out("")
    for s in rep.steps:
        out(f"  {'PASS' if s.ok else 'FAIL'}  [{s.label}] {s.name}" + (f"  ({s.detail})" if s.detail and (not s.ok or s.label in ('LIVE', 'LIVE-REFUSAL')) else ""))
    out(f"\nRESULT: {'all steps passed' if rep.ok else 'FAILED'}. The net {decimal_str(rep.net_minor, 'usd')} is the "
        f"{sbx.PAYOUT_LABEL_UNVERIFIED}; no payout was verified and nothing was written to a live system.")
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
