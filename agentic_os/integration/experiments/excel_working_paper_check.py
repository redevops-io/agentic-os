"""Verification of the payout working paper as a real .xlsx file: formulas, approved changes, independent calculation, read-back.

Steps (each is a named check; nothing is "verified" by default):

  build         the three-sheet workbook (Invoice Register, Payout Reconciliation, Exceptions & Close) from the reconciliation outcome
  governed save a write without an approval envelope is REFUSED and creates nothing; with the envelope it is saved
  read-back     the saved file is re-opened by a fresh load and its snapshot (values, formulas, formats) is compared with what was built
  independent   every figure and status cell is recomputed OUTSIDE the workbook from the scenario with exact ``Decimal`` arithmetic
                (this module's own computation, not the evaluator) and compared with the exact formula evaluator run on the saved file
  recalculation LibreOffice (headless, on a temporary copy; the file is never replaced) recalculates every formula cell and compares it
                with the exact evaluator. Without LibreOffice this is reported ``not_verified``, never passed.
  approved edit a cell change needs the approval envelope: refused without one (file bytes unchanged); with one, the saved file differs
                from the previous one in exactly that cell, and the recomputed tie-out and close checks follow the change; a second
                approved edit puts the original value back and the figures return to TIED.

``python -m agentic_os.integration.experiments.excel_working_paper_check`` runs it on the fixture scenario (fixture-tested, synthetic).
The Excel file is a local export, not a live link to anything.
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional

from .. import stripe_sandbox_actual as sbx
from ..accounting_fixture import AccountingScenario

Out = Callable[[str], None]
PR, IR, EC = "Payout Reconciliation", "Invoice Register", "Exceptions & Close"


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class WorkingPaperReport:
    path: str = ""
    checks: List[Check] = field(default_factory=list)
    calculation_status: str = "not_run"
    figures: Dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c.passed for c in self.checks)

    def add(self, name: str, passed: bool, detail: str = "") -> bool:
        self.checks.append(Check(name, bool(passed), detail))
        return bool(passed)


def _d(v: Any) -> Decimal:
    return Decimal(str(v))


def independent_figures(sc: AccountingScenario, reported: Decimal, deposit: Decimal) -> Dict[str, Any]:
    """The workbook's key outputs, computed from the scenario's balance transactions with plain Decimal arithmetic."""
    from ..accounting_contract import decimal_str
    gross = fees = refunds = disputes = adjust = Decimal(0)
    for t in sc.payout.txns:
        amt = _d(decimal_str(t.amount, sc.payout.currency))
        if t.type == "charge":
            gross += amt
        elif t.type == "fee":
            fees += amt
        elif t.type == "refund":
            refunds += amt
        elif t.type == "dispute":
            disputes += amt
        elif t.type == "adjustment":
            adjust += amt
    net = gross - fees - refunds - disputes + adjust
    comp_var, dep_var = reported - net, reported - deposit
    tied = comp_var == 0 and dep_var == 0
    invoices_total = sum((_d(decimal_str(i.amount, sc.payout.currency)) for i in sc.invoices), Decimal(0))
    close = (tied and invoices_total - gross == 0)
    return {"gross": gross, "fees": fees, "refunds": refunds, "disputes": disputes, "net": net,
            "difference": gross - reported, "component_variance": comp_var, "deposit_variance": dep_var,
            "tie_out": "TIED" if tied else "VARIANCE", "ready": close}


def _value(vals: Dict[str, Dict[str, Any]], sheet: str, label: str) -> Any:
    for ref, v in vals[sheet].items():
        if ref.startswith("A") and v == label:
            return vals[sheet].get("B" + ref[1:])
    return None


def _evaluate(conn, name: str) -> Dict[str, Dict[str, Any]]:
    from ..providers import excel_workbook as xw
    from ..providers.excel_formula_eval import evaluate_workbook
    return evaluate_workbook(xw.formulas_for_evaluator(conn.snapshot(name)))


def _sha(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def verify_working_paper(sc: AccountingScenario, outcome: Any, fingerprint: str, directory: str = "", out: Out = print) -> WorkingPaperReport:
    from ..providers import excel_workbook as xw
    from ..providers.excel_payout_workbook import build_payout_workbook
    from ...integrations.execution import GovernedEnvelope
    xw._openpyxl()
    directory = directory or tempfile.mkdtemp(prefix="redevops-wp-check-")
    rep = WorkingPaperReport()
    conn = xw.ExcelWorkbookConnector(directory)
    name = f"working_paper_{sc.payout_id}.xlsx"
    env = GovernedEnvelope(intent_hash=hashlib.sha256(fingerprint.encode()).hexdigest()[:16], capability="sheet.write",
                           provider="excel", tier=2)
    path = os.path.join(directory, name)
    say = lambda m: out("  " + m)      # noqa: E731

    # governed save -----------------------------------------------------------------------------------
    wb = build_payout_workbook(sc, outcome)
    try:
        conn.save_new(name, wb, envelope=None)
        refused = False
    except xw.ExcelWriteRefused:
        refused = True
    rep.add("governed save: refused without an approval envelope, nothing created", refused and not os.path.exists(path))
    saved = conn.save_new(name, build_payout_workbook(sc, outcome), envelope=env, overwrite=True)
    rep.path = path
    sheets = list(conn.snapshot(name)["cells"].keys())
    rep.add("three sheets", sheets == [IR, PR, EC], ", ".join(sheets))
    rep.add("formulas are real formulas", saved.formula_cells >= 60, f"{saved.formula_cells} formula cells")
    say(f"saved {name}: {saved.formula_cells} formula cells, sheets {sheets}")

    # read-back ------------------------------------------------------------------------------------------
    rb = conn.verify(name, saved.snapshot)
    rep.add("read-back: a fresh load of the saved file equals what was built (values, formulas, formats)", saved.ok and not rb, "; ".join(rb[:3]))

    # independent calculation ----------------------------------------------------------------------------
    vals = _evaluate(conn, name)
    reported = _d(_value(vals, PR, "Reported payout (input, from processor)"))
    deposit = _d(_value(vals, PR, "Bank deposit (input, from books/bank)"))
    exp = independent_figures(sc, reported, deposit)
    got = {"gross": _value(vals, PR, "Gross charges"), "fees": _value(vals, PR, "Processor fees"),
           "refunds": _value(vals, PR, "Refunds"), "disputes": _value(vals, PR, "Dispute holds"),
           "net": _value(vals, PR, "Computed net payout"), "difference": _value(vals, PR, "Difference: gross charges less net payout"),
           "component_variance": _value(vals, PR, "Component variance (reported - computed)"),
           "deposit_variance": _value(vals, PR, "Deposit variance (reported - deposit)"),
           "tie_out": _value(vals, PR, "Tie-out")}
    bad = [k for k, v in got.items() if (_d(v) != exp[k] if k != "tie_out" else v != exp[k])]
    rep.add("independent calculation: Decimal computed outside the workbook equals the formula evaluator on the saved file", not bad,
            "differs: " + ", ".join(bad) if bad else f"{len(got)} figures")
    ready = _value(vals, EC, "Ready to close")
    rep.add("close status follows the figures", (ready in ("READY", "READY WITH OPEN ITEMS - REVIEW")) == bool(exp["ready"]), str(ready))
    rep.figures = {k: str(v) for k, v in got.items()}
    say("figures (exact evaluator on the saved file): " + ", ".join(f"{k} {v}" for k, v in rep.figures.items()))

    # recalculation by a spreadsheet engine ----------------------------------------------------------------
    calc = conn.verify_calculation(name)
    rep.calculation_status = calc.status
    n = len(calc.cells)
    rep.add("recalculation by LibreOffice equals the exact evaluator on every formula cell",
            calc.status == "verified" and calc.count("verified") == n and n > 0, calc.summary())
    say("LibreOffice: " + calc.summary())

    # approved edit ----------------------------------------------------------------------------------------
    before_hash = _sha(path)
    edit = xw.CellEdit(PR, "B33", "number", str(deposit - Decimal("0.01")))
    try:
        conn.write_cells(name, [edit], envelope=None)
        refused = False
    except xw.ExcelWriteRefused:
        refused = True
    rep.add("edit without an approval envelope is refused and the file is byte-identical", refused and _sha(path) == before_hash)
    snap_before = conn.snapshot(name)
    wr = conn.write_cells(name, [edit], envelope=env)
    snap_after = conn.snapshot(name)
    changed = xw.diff_snapshots(snap_before, snap_after)
    rep.add("approved edit changes exactly one cell (read-back diff)", wr.ok and len(changed) == 1 and "B33" in changed[0], "; ".join(changed))
    v2 = _evaluate(conn, name)
    exp2 = independent_figures(sc, reported, deposit - Decimal("0.01"))
    rep.add("figures follow the edit: deposit variance 0.01, VARIANCE, not ready",
            _d(_value(v2, PR, "Deposit variance (reported - deposit)")) == exp2["deposit_variance"] == Decimal("0.01")
            and _value(v2, PR, "Tie-out") == "VARIANCE" and _value(v2, EC, "Ready to close") == "NOT READY")
    calc2 = conn.verify_calculation(name)
    rep.add("recalculation agrees after the edit", calc2.status == "verified" and calc2.count("mismatch") == 0, calc2.summary())
    conn.write_cells(name, [xw.CellEdit(PR, "B33", "number", str(deposit))], envelope=env)
    v3 = _evaluate(conn, name)
    rep.add("a second approved edit restores the original and the paper is TIED again", _value(v3, PR, "Tie-out") == "TIED"
            and _d(_value(v3, PR, "Deposit variance (reported - deposit)")) == 0)
    return rep


def main(argv: Optional[List[str]] = None, out: Out = print) -> int:
    from .payout_reconciliation_demo import run_demo
    quiet = lambda s: None      # noqa: E731
    plan = run_demo(mode="fixture", write_workbook=False, out=quiet)
    done = run_demo(mode="fixture", approve=plan.fingerprint, write_workbook=False, out=quiet)
    out("Excel working paper verification (fixture scenario; a local file, not a live link)")
    rep = verify_working_paper(sbx.sandbox_actual_scenario(), done.outcome, plan.fingerprint, out=out)
    for c in rep.checks:
        out(f"  {'PASS' if c.passed else 'FAIL'}  {c.name}" + (f"  [{c.detail}]" if c.detail and not c.passed else ""))
    out("RESULT: " + ("all checks passed" if rep.ok else "FAILED"))
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
