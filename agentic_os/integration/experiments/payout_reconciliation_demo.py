"""Demo run of the Stripe -> QuickBooks -> Excel payout reconciliation on the stripe-sandbox ACTUAL scenario.

It reuses :func:`.payout_reconciliation.run_payout_reconciliation` and the approval-gated QuickBooks write unchanged, and walks the
sequence the demo video shows:

    1 evidence      Stripe payout + balance transactions (read-only)         -> the figures, labelled
    2 proposal      the exact clearing entry that WOULD be written           -> fingerprint, nothing written
    3 refusal       the same run without an approval                         -> refused, 0 writes
    4 approval      a human approves the EXACT content (types the fingerprint, or ``--approve <fingerprint>``)
    5 write         QuickBooks journal entry, once
    6 read-back     a FRESH QuickBooks client queries the entry back (not the write reply) and compares line by line
    7 receipt       the obligation is SATISFIED only because step 6 saw the entry
    8 working paper the .xlsx written and re-read: every figure recomputed by the exact formula evaluator
    9 re-run        finds its own entry, writes nothing

LABELLING RULE. ``9,263.80`` is shown as "expected payout (unverified)" everywhere, in both modes, until a REAL automatic payout
has been read back from Stripe (``--mode live --payout-id po_...``: status ``paid``, automatic). ``--mode fixture`` can never say
"verified": its payout id is synthetic and its QuickBooks is a synthetic fake. Fixture-tested is not live-verified.

    python -m agentic_os.integration.experiments.payout_reconciliation_demo                 # fixture mode: proposal, then stops
    python -m agentic_os.integration.experiments.payout_reconciliation_demo --approve <fingerprint>   # the reviewed fingerprint
    python -m agentic_os.integration.experiments.payout_reconciliation_demo --mode live --payout-id po_... \\
        --invoice-refs refs.json                                                # needs sandbox credentials, see the runbook

Live mode reads Stripe with the agentic-os Stripe provider. A full ``sk_`` key is refused unless the explicit opt-in
``STRIPE_ALLOW_TEST_SECRET_KEY=1`` is set, which accepts only ``sk_test_`` after ``GET /v1/balance`` says ``livemode: false``. Environment
names: ``STRIPE_API_KEY``, ``QUICKBOOKS_*`` (the client pair may also come as ``INTUIT_CLIENT_ID`` / ``INTUIT_CLIENT_SECRET``); the realm id,
the six account ids and the token-file path are read from the record ``python -m agentic_os.integrations.quickbooks_connect`` wrote, so
nobody types them. The rotated QuickBooks refresh token is written to the owner-only token file (``QUICKBOOKS_TOKEN_STORE_PATH``) under a
lock with a sequence check, or to Vault when ``QUICKBOOKS_TOKEN_STORE=vault`` (see ``quickbooks_token_coord``).
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .. import accounting_contract as ac
from .. import stripe_sandbox_actual as sbx
from ..accounting_fixture import AccountingScenario, InvoiceSpec, PaymentSpec
from ..provider import IntegrationError
from ..providers import quickbooks_core as qc
from ..providers.quickbooks import QuickBooksIntegrationProvider
from ..providers.quickbooks_seed import with_connection_config, with_env_aliases
from ..providers.stripe_payouts import StripePayoutsProvider
from ..testkit import PayoutFixture
from ..reconciliation import BalanceTxn
from .payout_reconciliation import PayoutReconOutcome, run_payout_reconciliation

_FP = re.compile(r"fingerprint ([0-9a-f]{32})")
Out = Callable[[str], None]


@dataclass
class DemoResult:
    status: str                          # completed | awaiting_approval | declined | variance | refused | failed
    mode: str
    payout_id: str
    payout_verified: bool = False
    fingerprint: str = ""
    detail: str = ""
    outcome: Optional[PayoutReconOutcome] = None
    plan_lines: List[dict] = field(default_factory=list)
    read_back: Dict[str, Any] = field(default_factory=dict)
    workbook: Dict[str, Any] = field(default_factory=dict)
    writes_before_approval: int = 0
    writes_total: int = 0
    transcript: List[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return {"completed": 0, "awaiting_approval": 3, "declined": 3, "variance": 1, "refused": 2, "failed": 1}[self.status]


class ApprovalGate:
    """``approval(action, fingerprint)`` for the QuickBooks provider: denies everything until a human has approved one exact
    fingerprint, then approves only that one."""

    def __init__(self) -> None:
        self.approved = ""
        self.asked: List[Tuple[str, str]] = []

    def __call__(self, action: str, fingerprint: str) -> bool:
        self.asked.append((action, fingerprint))
        return bool(self.approved) and action == "accounting.journal.create" and fingerprint == self.approved


def _money(minor: int) -> str:
    return f"{ac.from_minor(minor):,.2f}"


def _line_key(ln: Mapping[str, Any]) -> Tuple[str, str, int, str]:
    return (ln["role"], ln["side"], int(ln["amount"]), ln.get("invoice_ref", ""))


def _proposal(stripe: StripePayoutsProvider, payout_id: str, accounts_currency: str = "usd") -> Tuple[dict, qc.ClearingPlan, int]:
    """The payload the engine posts, rebuilt from the same Stripe reads, and the QuickBooks plan it becomes."""
    payout = stripe.read_object("payout", payout_id).normalized_fields
    comps = []
    for t in stripe.search_objects("balance_transaction", {"payout": payout_id}):
        f = t.normalized_fields
        comps.append({"id": f["id"], "type": f["type"], "amount": int(f["amount"]), "invoice_ref": f.get("invoice_ref", "")})
    fields = {"id": f"je_{payout_id}", "payout": payout_id, "amount": int(payout["amount"]),
              "currency": payout.get("currency", accounts_currency), "components": comps}
    return payout, qc.plan_from_fields(fields, home_currency=accounts_currency), len(comps)


# ── fixture wiring ──────────────────────────────────────────────────────────────────────────────────────
def _fixture_world(gate: ApprovalGate, sc: AccountingScenario, stripe_req: Optional[Callable] = None,
                   refs: Optional[Mapping[str, str]] = None):
    from ..providers.quickbooks_fake import FakeQuickBooks, parity_accounts, parity_store_views
    fake = FakeQuickBooks()
    acct = parity_accounts()
    parity_store_views(fake, acct)["seed"](sc)
    stripe_req = stripe_req or sbx.fixture_stripe_request()
    stripe = StripePayoutsProvider("rk_test_FIXTURE_SYNTHETIC_KEY", request=stripe_req, sleep=lambda s: None,
                                   invoice_refs=sbx.invoice_refs() if refs is None else refs)
    env = {"QUICKBOOKS_REALM_ID": fake.realm, "QUICKBOOKS_ENVIRONMENT": "sandbox", "QUICKBOOKS_CLIENT_ID": fake.client_id,
           "QUICKBOOKS_CLIENT_SECRET": fake.client_secret}

    def request(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
        return fake.token(url, headers, body or b"") if url == qc.TOKEN_URL else fake(method, url, headers, body)

    def books(approval: Callable[[str, str], bool]) -> QuickBooksIntegrationProvider:
        store = qc.MemoryTokenStore({"refresh_token": fake.valid_refresh, "realm_id": fake.realm})
        return QuickBooksIntegrationProvider.from_env(accounts=acct, approval=approval, store=store, request=request, env=env,
                                                      sleep=lambda s: None, clock=lambda: 1_800_000_000.0, today=lambda: "2026-12-21")
    return stripe, books, (lambda: len(fake.posts)), stripe_req


# ── the working paper ───────────────────────────────────────────────────────────────────────────────────
def _scenario_from_books(stripe: StripePayoutsProvider, books: Any, payout_id: str, refs: List[str]) -> AccountingScenario:
    """Live mode: the workbook's scenario rebuilt from what Stripe and QuickBooks returned (no fixture data)."""
    payout = stripe.read_object("payout", payout_id).normalized_fields
    txns = [BalanceTxn(f["id"], f["type"], int(f["amount"]), f["currency"], f.get("description", ""), f.get("invoice_ref", ""))
            for f in (o.normalized_fields for o in stripe.search_objects("balance_transaction", {"payout": payout_id}))]
    invs, pays = [], []
    for ref in refs:
        o = books.read_object("invoice", ref)
        if o is None:
            continue
        f = o.normalized_fields
        invs.append(InvoiceSpec(ref, str(f.get("customer", "")), int(f["amount"]), "", ""))
        for p in books.search_objects("payment", {"invoice_ref": ref}):
            pays.append(PaymentSpec(str(p.normalized_fields.get("reference") or p.normalized_fields["id"]), ref,
                                    int(p.normalized_fields["amount"]), ""))
    deposit = books.search_objects("deposit", {"payout_ref": payout_id})
    arrival = payout.get("arrival_date") or 0
    return AccountingScenario(
        name="stripe_sandbox_live", payout=PayoutFixture(payout_id, payout["currency"], int(payout["amount"]),
                                                         int(deposit[0].normalized_fields["amount"]) if deposit else 0, txns),
        invoices=invs, payments=pays,
        payout_date=datetime.datetime.fromtimestamp(arrival, datetime.timezone.utc).date().isoformat() if arrival else "")


def _working_paper(sc: AccountingScenario, outcome: PayoutReconOutcome, fingerprint: str, directory: str,
                   out: Out) -> Dict[str, Any]:
    try:
        from ..providers import excel_workbook as xw
        from ..providers.excel_formula_eval import evaluate_workbook
        from ..providers.excel_payout_workbook import EC, IR, PR, build_payout_workbook
        from ...integrations.execution import GovernedEnvelope
        xw._openpyxl()
    except Exception as e:                                  # openpyxl is the optional `excel` extra
        out(f"  working paper: skipped ({type(e).__name__}: install the optional extra agentic-os[excel])")
        return {"status": "skipped", "reason": str(e)}
    os.makedirs(directory, exist_ok=True)
    name = f"payout_{sc.payout_id}.xlsx"
    conn = xw.ExcelWorkbookConnector(directory)
    # the write is governed by the same approval: the envelope is bound to the approved clearing fingerprint
    env = GovernedEnvelope(intent_hash=hashlib.sha256(fingerprint.encode()).hexdigest()[:16], capability="sheet.write",
                           provider="excel", tier=2)
    rep = conn.save_new(name, build_payout_workbook(sc, outcome), envelope=env, overwrite=True)
    snap = conn.snapshot(name)                               # a fresh read of the saved file
    vals = evaluate_workbook(xw.formulas_for_evaluator(snap))

    def find(sheet: str, label: str) -> Any:
        for ref, v in vals[sheet].items():
            if ref.startswith("A") and v == label:
                return vals[sheet].get("B" + ref[1:])
        return None
    two = lambda v: f"{v:,.2f}" if isinstance(v, Decimal) and not isinstance(v, bool) else v      # noqa: E731
    find0 = find
    find = lambda sheet, label: two(find0(sheet, label))                                         # noqa: E731
    got = {"gross": find(PR, "Gross charges"), "fees": find(PR, "Processor fees"), "refunds": find(PR, "Refunds"),
           "disputes": find(PR, "Dispute holds"), "net": find(PR, "Computed net payout"),
           "difference": find(PR, "Difference: gross charges less net payout"),
           "tie_out": find(PR, "Tie-out"), "ready": find(EC, "Ready to close")}
    calc = conn.verify_calculation(name)
    result = {"status": "ok", "path": str(conn.root / name), "formula_cells": rep.formula_cells, "figures": {k: str(v) for k, v in got.items()},
              "sheets": [IR, PR, EC], "calculation": calc.summary(), "write_verified": bool(rep.ok)}
    out(f"  saved {result['path']} ({rep.formula_cells} formula cells, re-opened and compared: {'identical' if rep.ok else 'DIFFERS'})")
    out(f"  recomputed from the saved file: gross {got['gross']}  processor fees {got['fees']}  refunds {got['refunds']}  "
        f"dispute holds {got['disputes']}  computed net {got['net']}  difference {got['difference']}  tie-out {got['tie_out']}")
    out(f"  LibreOffice recalculation: {calc.summary()}")
    return result


# ── the run ─────────────────────────────────────────────────────────────────────────────────────────────
def run_demo(*, mode: str = "fixture", approve: str = "", payout_id: str = "", invoice_refs: Optional[Mapping[str, str]] = None,
             env: Optional[Mapping[str, str]] = None, request: Optional[Callable] = None, out: Out = print,
             input_fn: Optional[Callable[[str], str]] = None, workbook_dir: str = "", write_workbook: bool = True,
             fixture_scenario: Optional[AccountingScenario] = None, fixture_stripe_request: Optional[Callable] = None,
             fixture_refs: Optional[Mapping[str, str]] = None, banner: str = "") -> DemoResult:
    log: List[str] = []

    def say(s: str = "") -> None:
        log.append(s)
        out(s)
    res = DemoResult(status="failed", mode=mode, payout_id=payout_id or sbx.PAYOUT_ID, transcript=log)
    gate = ApprovalGate()
    f = sbx.figures()
    sc: Optional[AccountingScenario] = None
    try:
        if mode == "fixture":
            sc = fixture_scenario or sbx.sandbox_actual_scenario()
            res.payout_id = sc.payout_id
            stripe, make_books, write_count, _req = _fixture_world(gate, sc, fixture_stripe_request, fixture_refs)
            say(banner or "FIXTURE MODE: synthetic Stripe payload and a synthetic QuickBooks fake. Nothing live is contacted; nothing "
                "here is live-verified.")
        elif mode == "live":
            if not payout_id:
                raise _Refused("live mode needs --payout-id po_... (a payout that exists in Stripe); without it the figure stays "
                               f"an {sbx.PAYOUT_LABEL_UNVERIFIED} and nothing is written")
            e = with_connection_config(with_env_aliases(os.environ if env is None else env))
            if (e.get("QUICKBOOKS_ENVIRONMENT") or "sandbox") != "sandbox":
                raise _Refused("QUICKBOOKS_ENVIRONMENT is not sandbox: this demo writes to a QuickBooks SANDBOX company only")
            kw = {"request": request} if request is not None else {}
            from ...integrations.live import live_reconciliation_providers
            try:
                stripe, _ = live_reconciliation_providers(env=e, approval=gate, invoice_refs=invoice_refs or {}, **kw)
            except IntegrationError as ex:
                raise _Refused(f"Stripe provider refused the configuration ({ex.code.value}): {ex}") from None

            def make_books(approval: Callable[[str, str], bool]) -> QuickBooksIntegrationProvider:
                return QuickBooksIntegrationProvider.from_env(env=e, approval=approval, **kw)
            write_count = lambda: -1                         # noqa: E731  (the live count is read back from QuickBooks instead)
            say("LIVE MODE: Stripe is read (GET only); the write goes to the QuickBooks SANDBOX company named in the environment.")
        else:
            raise _Refused(f"unknown mode {mode!r}")

        # 1 evidence -----------------------------------------------------------------------------------------
        say("\n== 1. Evidence: Stripe payout and its balance transactions (read-only)")
        books = make_books(gate)
        payout_obs = stripe.read_object("payout", res.payout_id)
        if payout_obs is None:
            raise _Refused(f"Stripe has no payout {res.payout_id}")
        pf = payout_obs.normalized_fields
        for w in getattr(stripe, "warnings", []):
            say(f"  {w}")
        res.payout_verified = (mode == "live" and bool(pf.get("automatic")) and pf.get("status") == "paid")
        label = f"{sbx.PAYOUT_LABEL_VERIFIED} {res.payout_id}" if res.payout_verified else sbx.PAYOUT_LABEL_UNVERIFIED
        if mode == "fixture":
            say(f"  payout id {res.payout_id} is SYNTHETIC; the real sandbox has no automatic payout until its funds mature "
                f"({sbx.FUNDS_MATURE}).")
        else:
            say(f"  payout {res.payout_id}: status {pf.get('status')}, automatic {pf.get('automatic')}, amount {_money(int(pf['amount']))}")
            if not res.payout_verified:
                raise _Refused(f"payout {res.payout_id} is not a PAID AUTOMATIC payout (status {pf.get('status')!r}): its amount stays an "
                               f"{sbx.PAYOUT_LABEL_UNVERIFIED}; nothing is written and no deposit may be booked")
        try:
            payout, plan, n = _proposal(stripe, res.payout_id)
        except qc.QboError as ex:                           # the components do not rebuild the payout: a variance, nothing proposed
            res.status, res.detail = "variance", f"{ex.code}: {ex.detail}"
            say(f"  NOT RECONCILED: {ex.detail}")
            say("  Nothing proposed, nothing written. A variance exception is raised for a human.")
            return res
        t = {}
        for ln in plan.lines:
            t.setdefault((ln.role, ln.side), 0)
            t[(ln.role, ln.side)] += ln.amount
        gross = t.get(("processor_clearing", "credit"), 0)
        fees = t.get(("processor_fees", "debit"), 0)
        refund = t.get(("refund_settlement", "debit"), 0)
        dispute = t.get(("dispute_hold", "debit"), 0)
        net = int(payout["amount"])
        say(f"  {n} lines (charge + fee per payment, refund, dispute withdrawal + dispute fee)")
        say(f"  gross {_money(gross)} | processor fees {_money(fees)} (card + dispute fee) | refund {_money(refund)} | dispute {_money(dispute)}")
        say(f"  {label}: {_money(net)} | total discrepancy {_money(gross - net)}  (= fees + refund + dispute)")
        if mode == "fixture" or not res.payout_verified:
            say(f"  NOTE: {_money(net)} is the {sbx.PAYOUT_LABEL_UNVERIFIED}, not a verified deposit.")

        # 2 proposal + 3 refusal ----------------------------------------------------------------------------
        say("\n== 2. Proposal: the exact entry that would be written (NOT written)")
        first = run_payout_reconciliation(stripe, books, books, res.payout_id)
        res.outcome = first
        if not first.reconciliation.reconciled:
            res.status, res.detail = "variance", first.reconciliation.explanation
            say(f"  NOT RECONCILED: {first.reconciliation.explanation}")
            say("  Nothing proposed, nothing written. A variance exception is raised for a human.")
            return res
        m = _FP.search(first.discharge.exception.detail if first.discharge and first.discharge.exception else "")
        fp = plan.fingerprint()
        if not m or m.group(1) != fp:
            raise _Refused("the provider's fingerprint does not match the proposal: refusing to continue")
        res.fingerprint = fp
        res.plan_lines = [l.as_dict() for l in plan.lines]
        for ln in plan.lines:
            tag = f"  <- {label}" if ln.role == "bank" else ""
            say(f"  {ln.side.upper():<6} {ln.role:<18} {_money(ln.amount):>12}  {ln.invoice_ref or '':<10} {ln.source_id}{tag}")
        say(f"  total debit {_money(sum(l.amount for l in plan.lines if l.side == 'debit'))} = total credit "
            f"{_money(sum(l.amount for l in plan.lines if l.side == 'credit'))}")
        say(f"  fingerprint {fp}")
        res.writes_before_approval = max(write_count(), 0) if mode == "fixture" else 0
        say("\n== 3. Without an approval the write is refused")
        say(f"  attempted by the engine with no approval: REFUSED (approval asked for fingerprint {fp[:12]}...). Writes so far: "
            f"{res.writes_before_approval if mode == 'fixture' else 0}")

        # 4 approval ---------------------------------------------------------------------------------------
        say("\n== 4. Human approval of the exact content")
        typed = approve
        if not typed and input_fn is not None:
            typed = input_fn("Type the fingerprint above to approve EXACTLY this entry (anything else declines): ").strip()
        if not typed:
            res.status = "awaiting_approval"
            say("  AWAITING APPROVAL. Nothing was written. Review the lines, then re-run with  --approve " + fp)
            return res
        if typed != fp:
            res.status, res.detail = "declined", "the approval does not match the proposal"
            say("  DECLINED: what was typed is not this proposal's fingerprint. Nothing was written.")
            return res
        gate.approved = fp
        say(f"  approved fingerprint {fp}")

        # 5 write -------------------------------------------------------------------------------------------
        say("\n== 5. Write to QuickBooks (once, idempotent)")
        out_run = run_payout_reconciliation(stripe, books, books, res.payout_id)
        res.outcome = out_run
        if not out_run.ok:
            res.status = "failed"
            res.detail = (out_run.discharge.exception.detail if out_run.discharge and out_run.discharge.exception else "write failed")
            say(f"  FAILED: {res.detail}")
            return res
        res.writes_total = write_count() if mode == "fixture" else -1
        say(f"  journal entry posted ({'1 write received by the fake' if mode == 'fixture' else 'see QuickBooks'})")

        # 6 independent read-back ---------------------------------------------------------------------------
        say("\n== 6. Independent read-back from QuickBooks (a fresh client queries the stored entry, not the write reply)")
        fresh = make_books(lambda a, f_: False)                 # a new client that cannot write
        obs = fresh.verify_action("journal_entry", f"je_{res.payout_id}")
        if obs is None:
            raise _Refused("read-back found no entry")
        je = obs.normalized_fields
        same = sorted(_line_key(l) for l in je["lines"]) == sorted(_line_key(l) for l in res.plan_lines)
        res.read_back = {"entry": je["id"], "balanced": je["balanced"], "lines_equal_plan": same, "total_debit": je["total_debit"],
                         "total_credit": je["total_credit"], "open_items": je["open_items"], "bank_amount": je["amount"]}
        say(f"  entry {je['id']}: {len(je['lines'])} lines, debit {_money(je['total_debit'])} = credit {_money(je['total_credit'])}, "
            f"balanced {je['balanced']}")
        say(f"  lines equal the approved proposal: {'YES' if same else 'NO'} | bank debit {_money(je['amount'])} "
            f"({label})")
        for oi in je["open_items"]:
            say(f"  open item: dispute hold {_money(oi['amount'])} on {oi['invoice_ref']} (an asset, not a write-off; the invoice stays paid)")
        if not same or not je["balanced"]:
            res.status, res.detail = "failed", "read-back differs from the proposal"
            return res

        # 7 receipt -----------------------------------------------------------------------------------------
        say("\n== 7. Receipt")
        r = out_run.discharge.receipt
        say(f"  obligation {r.obligation_id} {out_run.discharge.obligation.status.value.upper()} | trigger {r.trigger} | authority {r.authority}")
        for w in getattr(stripe, "warnings", []):
            say(f"  receipt note: {w}")
        say(f"  observed in QuickBooks: payout {r.observed_state['journal_entry']['payout']}, bank {_money(r.observed_state['journal_entry']['amount'])}, "
            f"balanced {r.observed_state['journal_entry']['balanced']}")

        # 8 working paper -----------------------------------------------------------------------------------
        say("\n== 8. Excel working paper (a local .xlsx; a file export, not a live link)")
        if write_workbook:
            scen = sc if mode == "fixture" else _scenario_from_books(stripe, books, res.payout_id, [i for i, _ in sbx.INVOICES])
            res.workbook = _working_paper(scen, out_run, fp, workbook_dir or os.path.join(tempfile.gettempdir(), "redevops-payout-demo"), say)
        else:
            say("  skipped (--no-workbook)")

        # 9 re-run ------------------------------------------------------------------------------------------
        say("\n== 9. Re-run: finds its own entry, writes nothing")
        again = run_payout_reconciliation(stripe, books, books, res.payout_id)
        same_obs = again.ok and again.discharge.receipt.observed_state == out_run.discharge.receipt.observed_state
        if mode == "fixture":
            say(f"  writes received in total: {write_count()} (still one)")
            same_obs = same_obs and write_count() == 1
        say(f"  same entry observed, no second entry: {'YES' if same_obs else 'NO'}")
        res.status = "completed" if same_obs else "failed"
        say("\nDONE" + (" (fixture-tested only; not live-verified)" if mode == "fixture" else ""))
        return res
    except _Refused as ex:
        res.status, res.detail = "refused", str(ex)
        say(f"REFUSED: {ex}")
        return res
    except IntegrationError as ex:
        res.status, res.detail = "failed", f"{ex.code.value}: {ex}"
        say(f"FAILED: {ex.code.value}: {ex}")
        return res


class _Refused(Exception):
    pass


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--mode", choices=("fixture", "live"), default="fixture")
    ap.add_argument("--approve", default="", help="the fingerprint of the proposal you reviewed (approves exactly that content)")
    ap.add_argument("--payout-id", default="", help="live mode: the Stripe automatic payout id (po_...)")
    ap.add_argument("--invoice-refs", default="", help="live mode: JSON file mapping Stripe ch_/re_/du_ ids to invoice DocNumbers")
    ap.add_argument("--workbook-dir", default="", help="directory for the .xlsx (default: a temp directory)")
    ap.add_argument("--no-workbook", action="store_true")
    a = ap.parse_args(argv)
    refs = json.load(open(a.invoice_refs)) if a.invoice_refs else None
    interactive = sys.stdin.isatty() and not a.approve
    r = run_demo(mode=a.mode, approve=a.approve, payout_id=a.payout_id, invoice_refs=refs, workbook_dir=a.workbook_dir,
                 write_workbook=not a.no_workbook, input_fn=input if interactive else None)
    return r.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
