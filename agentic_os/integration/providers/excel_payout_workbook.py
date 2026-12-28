"""Builder: the accountant's payout-reconciliation working paper as a three-sheet .xlsx (openpyxl, optional extra).

Sheets: ``Invoice Register``, ``Payout Reconciliation``, ``Exceptions & Close``. Every derived figure is a
FORMULA (SUM / SUMIF / SUMIFS / ROUND to 2 dp / IF) over input cells that carry source identifiers: invoice
numbers, receipt ids, processor balance-transaction ids, the payout id and the accounting entry id. Inputs are
exact decimals derived from integer minor units (``Decimal``), never float arithmetic.

This workbook is a WORKING PAPER for an accountant. It is not an authoritative source for processor events (the
processor's balance transactions and the accounting ledger are); do not edit the source columns to force a
tie-out. It is a file export, not a live link to anything. openpyxl does not compute formulas, so a file written
by it shows no values until opened in Excel/LibreOffice (see ``excel_workbook`` and ``excel_formula_eval``).
The accounting policy shown (``payout-clearing-policy-v1``) is a proposal for review by a competent accountant.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from ..accounting_contract import from_minor
from ..accounting_fixture import POLICY_ID, AccountingScenario, sample_scenario
from .excel_workbook import _openpyxl

IR, PR, EC = "Invoice Register", "Payout Reconciliation", "Exceptions & Close"
_Q = {IR: "'Invoice Register'", PR: "'Payout Reconciliation'", EC: "'Exceptions & Close'"}
MONEY = "#,##0.00"
STATEMENT = ("This workbook is the accountant's working paper. It is NOT an authoritative source for processor events: "
             "the processor's balance transactions and the accounting system's ledger are. Do not edit source "
             "columns to force a tie-out.")
POLICY_NOTE = (f"Accounting policy {POLICY_ID} was chosen by the software authors, not by an accountant. It must be "
               "reviewed by a competent accountant before this entry is relied on.")


def _money(minor: int, currency: str) -> Decimal:
    return from_minor(minor, currency)


def _text(ws, ref: str, value: Any, *, bold: bool = False, wrap: bool = False) -> None:
    from openpyxl.styles import Alignment, Font  # noqa: PLC0415
    if value == "":
        return                                  # openpyxl does not round-trip an empty string; leave the cell empty
    c = ws[ref]
    c.value = value
    if isinstance(value, str):
        c.data_type = "s"                       # source text is never evaluated, even if it starts with '='
    if bold:
        c.font = Font(bold=True)
    if wrap:
        c.alignment = Alignment(wrap_text=True, vertical="top")


def _num(ws, ref: str, value: Decimal, *, input_cell: bool = False) -> None:
    from openpyxl.styles import PatternFill  # noqa: PLC0415
    ws[ref].value = value
    ws[ref].number_format = MONEY
    if input_cell:
        ws[ref].fill = PatternFill("solid", fgColor="FFF2CC")


def _f(ws, ref: str, formula: str, *, money: bool = True) -> None:
    ws[ref].value = formula
    if money:
        ws[ref].number_format = MONEY


def _header(ws, row: int, labels: "list[str]") -> None:
    from openpyxl.styles import Font, PatternFill  # noqa: PLC0415
    for i, lab in enumerate(labels):
        c = ws.cell(row=row, column=i + 1, value=lab)
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="D9E1F2")


def build_payout_workbook(scenario: Optional[AccountingScenario] = None, outcome: Any = None):
    """Return an in-memory openpyxl Workbook. ``outcome`` (optional): a ``PayoutReconOutcome`` from
    ``run_payout_reconciliation``; supplies the accounting entry id and posting status."""
    openpyxl = _openpyxl()
    from openpyxl.workbook.defined_name import DefinedName  # noqa: PLC0415
    sc = scenario or sample_scenario()
    cur = sc.currency
    wb = openpyxl.Workbook()
    ir, pr, ec = wb.active, wb.create_sheet(PR), wb.create_sheet(EC)
    ir.title = IR
    txns = list(sc.payout.txns)
    n_inv, n_tx = len(sc.invoices), len(txns)

    # ── Payout Reconciliation: layout first (the other sheets refer into it) ──
    t0 = 11                                     # first component row
    t1 = t0 + n_tx - 1                          # last component row
    s = t1 + 2                                  # "Summary" header row
    r = {k: s + i for i, k in enumerate(
        ["gross", "fees", "refunds", "disputes", "adjust", "unclass", "computed", "signed", "reported", "deposit",
         "diff", "cvar", "dvar", "signedtie", "invgross", "tie"], start=1)}
    types, amts = f"$B${t0}:$B${t1}", f"$D${t0}:$D${t1}"

    # ── Invoice Register ──
    _text(ir, "A1", "Invoice Register - working paper (synthetic sample data)" if sc.name.startswith(("deck", "reference", "sample", "stripe_sandbox"))
          else "Invoice Register - working paper", bold=True)
    _text(ir, "A2", STATEMENT, wrap=True)
    _text(ir, "A3", "Source: accounting system invoices and customer receipts (ids in columns A and F); processor "
                    "columns are looked up from 'Payout Reconciliation' by invoice ref.")
    _header(ir, 4, ["Invoice ref", "Customer", "Issued", "Due", "Invoice amount", "Receipt id", "Receipt amount",
                    "Outstanding", "Charged (processor)", "Refunded", "Dispute hold", "Net of refund and dispute",
                    "Status"])
    pays: dict = {}                              # an invoice may be settled by SEVERAL receipts (split payment)
    for p in sc.payments:
        pays.setdefault(p.invoice_ref, []).append(p)
    first = 5
    for i, inv in enumerate(sc.invoices):
        row = first + i
        _text(ir, f"A{row}", inv.ref)
        _text(ir, f"B{row}", inv.customer)
        _text(ir, f"C{row}", inv.issued)
        _text(ir, f"D{row}", inv.due)
        _num(ir, f"E{row}", _money(inv.amount, cur), input_cell=True)
        got = pays.get(inv.ref, [])
        _text(ir, f"F{row}", ", ".join(p.id for p in got))
        _num(ir, f"G{row}", _money(sum(p.amount for p in got), cur), input_cell=True)
        _f(ir, f"H{row}", f"=ROUND(E{row}-G{row},2)")
        for col, typ in (("I", "charge"), ("J", "refund"), ("K", "dispute")):
            _f(ir, f"{col}{row}", f"=SUMIFS({_Q[PR]}!{amts},{_Q[PR]}!{types},\"{typ}\",{_Q[PR]}!$C${t0}:$C${t1},A{row})")
        _f(ir, f"L{row}", f"=ROUND(I{row}-J{row}-K{row},2)")
        _f(ir, f"M{row}", f'=IF(H{row}=0,"Paid","Open")', money=False)
    last = first + n_inv - 1
    tot = last + 1
    _text(ir, f"A{tot}", "Total", bold=True)
    for col in "EGHIJKL":
        _f(ir, f"{col}{tot}", f"=SUM({col}{first}:{col}{last})")
    for col, w in zip("ABCDEFGHIJKLM", (18, 26, 12, 12, 16, 16, 16, 14, 18, 14, 14, 24, 10)):
        ir.column_dimensions[col].width = w
    ir.freeze_panes = "A5"

    # ── Payout Reconciliation ──
    _text(pr, "A1", "Payout reconciliation - working paper", bold=True)
    _text(pr, "A2", STATEMENT, wrap=True)
    _text(pr, "A4", "Payout id")
    _text(pr, "B4", sc.payout_id)
    _text(pr, "A5", "Payout date")
    _text(pr, "B5", sc.payout_date)
    _text(pr, "A6", "Currency")
    _text(pr, "B6", cur.upper())
    _text(pr, "A7", "Accounting entry id")
    entry_id, status = "(not posted)", "NOT POSTED"
    if outcome is not None:
        if outcome.ok:
            je = outcome.discharge.receipt.observed_state.get("journal_entry", {})
            entry_id, status = str(je.get("id", "")), "POSTED AND VERIFIED BY READ-BACK"
        else:
            status = "NOT POSTED: " + (outcome.exception.detail if outcome.exception else "obligation not satisfied")
    _text(pr, "B7", entry_id)
    _text(pr, "A8", "Posting status")
    _text(pr, "B8", status)
    _header(pr, 10, ["Balance txn id", "Type", "Invoice ref", "Amount (as reported)", "Signed effect on payout"])
    for i, t in enumerate(txns):
        row = t0 + i
        _text(pr, f"A{row}", t.id)
        _text(pr, f"B{row}", t.type)
        _text(pr, f"C{row}", t.invoice_ref)
        _num(pr, f"D{row}", _money(t.amount, cur), input_cell=True)
        _f(pr, f"E{row}", f'=IF(OR(B{row}="charge",B{row}="adjustment"),D{row},'
                          f'IF(OR(B{row}="fee",B{row}="refund",B{row}="dispute"),-D{row},0))')
    _text(pr, f"A{s}", "Summary", bold=True)
    labels = {"gross": "Gross charges", "fees": "Processor fees", "refunds": "Refunds", "disputes": "Dispute holds",
              "adjust": "Adjustments (net)", "unclass": "Unclassified components",
              "computed": "Computed net payout", "signed": "Sum of signed column",
              "reported": "Reported payout (input, from processor)", "deposit": "Bank deposit (input, from books/bank)",
              "diff": "Difference: gross charges less net payout", "cvar": "Component variance (reported - computed)",
              "dvar": "Deposit variance (reported - deposit)", "signedtie": "Signed column vs computed",
              "invgross": "Invoices total vs gross charges", "tie": "Tie-out"}
    for k, row in r.items():
        _text(pr, f"A{row}", labels[k])
    for k, typ in (("gross", "charge"), ("fees", "fee"), ("refunds", "refund"), ("disputes", "dispute"),
                   ("adjust", "adjustment")):
        _f(pr, f"B{r[k]}", f'=SUMIF({types},"{typ}",{amts})')
    B = lambda k: f"B{r[k]}"                    # noqa: E731
    _f(pr, B("unclass"), f"=ROUND(SUM({amts})-({B('gross')}+{B('fees')}+{B('refunds')}+{B('disputes')}+{B('adjust')}),2)")
    _f(pr, B("computed"), f"=ROUND({B('gross')}-{B('fees')}-{B('refunds')}-{B('disputes')}+{B('adjust')},2)")
    _f(pr, B("signed"), f"=ROUND(SUM($E${t0}:$E${t1}),2)")
    _num(pr, B("reported"), _money(sc.payout.net_amount, cur), input_cell=True)
    _num(pr, B("deposit"), _money(sc.payout.bank_deposit, cur), input_cell=True)
    _f(pr, B("diff"), f"=ROUND({B('gross')}-{B('reported')},2)")
    _f(pr, B("cvar"), f"=ROUND({B('reported')}-{B('computed')},2)")
    _f(pr, B("dvar"), f"=ROUND({B('reported')}-{B('deposit')},2)")
    _f(pr, B("signedtie"), f"=ROUND({B('signed')}-{B('computed')},2)")
    _f(pr, B("invgross"), f"=ROUND({_Q[IR]}!E{tot}-{B('gross')},2)")
    _f(pr, B("tie"), f'=IF(AND({B("cvar")}=0,{B("dvar")}=0,{B("unclass")}=0,{B("signedtie")}=0),"TIED","VARIANCE")',
       money=False)
    # proposed clearing entry
    c0 = r["tie"] + 2
    _text(pr, f"A{c0}", f"Proposed clearing entry (policy {POLICY_ID}) - for accountant review", bold=True)
    _header(pr, c0 + 1, ["Role", "Debit", "Credit", "Reference"])
    lines = [("Bank (net payout)", f"={B('reported')}", None, "bank deposit"),
             ("Processor fees (expense)", f"={B('fees')}", None, "fee balance transactions"),
             ("Refund settlement", f"={B('refunds')}", None, "settles the credit note; see Exceptions & Close"),
             ("Dispute hold (open item, receivable from processor)", f"={B('disputes')}", None,
              "not a write-off; see Exceptions & Close"),
             ("Adjustments (suspense)", f"=IF({B('adjust')}<0,-{B('adjust')},0)", f"=IF({B('adjust')}>0,{B('adjust')},0)",
              "for review"),
             ("Processor clearing", None, f"={B('gross')}", "gross charges")]
    for i, (role, dr, cr, ref) in enumerate(lines):
        row = c0 + 2 + i
        _text(pr, f"A{row}", role)
        if dr:
            _f(pr, f"B{row}", dr)
        if cr:
            _f(pr, f"C{row}", cr)
        _text(pr, f"D{row}", ref)
    ce0, ce1 = c0 + 2, c0 + 1 + len(lines)
    ct = ce1 + 1
    _text(pr, f"A{ct}", "Total", bold=True)
    _f(pr, f"B{ct}", f"=SUM(B{ce0}:B{ce1})")
    _f(pr, f"C{ct}", f"=SUM(C{ce0}:C{ce1})")
    _f(pr, f"D{ct}", f'=IF(ROUND(B{ct}-C{ct},2)=0,"BALANCED","UNBALANCED")', money=False)
    for col, w in zip("ABCDE", (46, 22, 22, 26, 24)):
        pr.column_dimensions[col].width = w
    pr.freeze_panes = "A11"

    # ── Exceptions & Close ──
    _text(ec, "A1", "Exceptions and close - working paper", bold=True)
    _text(ec, "A2", STATEMENT, wrap=True)
    _text(ec, "A3", POLICY_NOTE, wrap=True)
    _header(ec, 5, ["Item", "Type", "Invoice ref", "Source id", "Amount", "Proposed treatment", "Status",
                    "Accountant resolution"])
    items = []
    for i, t in enumerate(txns):
        if t.type == "refund":
            items.append((t, "Refund", f"Refund settles the credit note raised against {t.invoice_ref or 'the invoice'}. "
                          "The revenue reduction is recognised once, by that credit note, not by this entry; no "
                          "expense is booked. Confirm the credit note exists and equals this amount."))
        elif t.type == "dispute":
            items.append((t, "Dispute hold", "Funds withheld by the processor pending the dispute outcome. Carried as "
                          "an open item (receivable from the processor): not a write-off and not an unpaid invoice; "
                          f"{t.invoice_ref or 'the invoice'} stays paid. Resolve in a separate entry when it closes."))
        elif t.type == "adjustment" and t.amount:
            items.append((t, "Adjustment", "Processor adjustment posted to suspense; classify before closing."))
        elif t.type not in ("charge", "fee", "adjustment"):
            items.append((t, "Unclassified", "Unknown component type from the processor: investigate; nothing is posted."))
    i0 = 6
    for k, (t, kind, treatment) in enumerate(items):
        row = i0 + k
        src_row = t0 + txns.index(t)
        _text(ec, f"A{row}", f"{kind} {k + 1}")
        _text(ec, f"B{row}", kind)
        _text(ec, f"C{row}", t.invoice_ref)
        _text(ec, f"D{row}", t.id)
        _f(ec, f"E{row}", f"={_Q[PR]}!D{src_row}")
        _text(ec, f"F{row}", treatment, wrap=True)
        _text(ec, f"G{row}", "OPEN")
        _text(ec, f"H{row}", "")
    i1 = i0 + max(len(items), 1) - 1
    oc = i1 + 2
    _text(ec, f"A{oc}", "Open items (count)")
    _f(ec, f"B{oc}", f'=COUNTIF(G{i0}:G{i1},"OPEN")', money=False)
    _text(ec, f"A{oc + 1}", "Open items (amount)")
    _f(ec, f"B{oc + 1}", f"=SUM(E{i0}:E{i1})")
    k0 = oc + 3
    _text(ec, f"A{k0}", "Close checklist", bold=True)
    _header(ec, k0 + 1, ["Check", "Result"])
    P = lambda k: f"{_Q[PR]}!{B(k)}"           # noqa: E731
    checks = [("Components rebuild the reported payout", f'=IF({P("cvar")}=0,"PASS","FAIL")'),
              ("Reported payout equals bank deposit", f'=IF({P("dvar")}=0,"PASS","FAIL")'),
              ("No unclassified components", f'=IF({P("unclass")}=0,"PASS","FAIL")'),
              ("Invoices total equals gross charges", f'=IF({P("invgross")}=0,"PASS","FAIL")'),
              ("Proposed clearing entry balances", f'=IF({_Q[PR]}!D{ct}="BALANCED","PASS","FAIL")'),
              ("Open items reviewed", f'=IF(B{oc}=0,"PASS","REVIEW")')]
    for i, (lab, fml) in enumerate(checks):
        _text(ec, f"A{k0 + 2 + i}", lab)
        _f(ec, f"B{k0 + 2 + i}", fml, money=False)
    c_first, c_last = k0 + 2, k0 + 2 + len(checks) - 1
    rd = c_last + 1
    _text(ec, f"A{rd}", "Ready to close", bold=True)
    hard = ",".join(f'B{x}="PASS"' for x in range(c_first, c_last))
    _f(ec, f"B{rd}", f'=IF(AND({hard}),IF(B{c_last}="PASS","READY","READY WITH OPEN ITEMS - REVIEW"),"NOT READY")',
       money=False)
    so = rd + 2
    _text(ec, f"A{so}", "Sign-off (to be completed by a competent accountant)", bold=True)
    _header(ec, so + 1, ["Role", "Name", "Date"])
    for i, role in enumerate(("Prepared by", "Reviewed by (accountant)", "Policy approved by")):
        _text(ec, f"A{so + 2 + i}", role)
        for col in "BC":
            from openpyxl.styles import PatternFill  # noqa: PLC0415
            ec[f"{col}{so + 2 + i}"].fill = PatternFill("solid", fgColor="FFF2CC")
    for col, w in zip("ABCDEFGH", (44, 18, 16, 30, 14, 70, 10, 30)):
        ec.column_dimensions[col].width = w

    for name, ref in (("PayoutId", f"{_Q[PR]}!$B$4"), ("GrossCharges", f"{_Q[PR]}!${B('gross')[0]}${r['gross']}"),
                      ("TieOut", f"{_Q[PR]}!$B${r['tie']}"), ("ReadyToClose", f"{_Q[EC]}!$B${rd}")):
        wb.defined_names[name] = DefinedName(name, attr_text=ref)
    wb.properties.creator = "agentic-os excel connector"
    wb.properties.title = f"Payout reconciliation {sc.payout_id}"
    return wb
