"""Local Excel (.xlsx) connector, payout workbook builder and the exact formula evaluator.

Fixture-tested only: every test runs on files created in a temp directory with synthetic data. Nothing here opens
Excel, talks to Microsoft Graph, or touches a real workbook. The LibreOffice recalculation test runs only where
``soffice`` is installed (it is skipped, by name, otherwise). openpyxl is an optional extra (``agentic-os[excel]``).
"""
from __future__ import annotations

import os
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

openpyxl = pytest.importorskip("openpyxl", reason="optional extra: agentic-os[excel]")

from agentic_os.integration.accounting_fixture import (  # noqa: E402
    PAYOUT_ID, broken_scenario, manifest, sample_scenario,
)
from agentic_os.integration.accounting_reference import parity_backend  # noqa: E402
from agentic_os.integration.experiments.payout_reconciliation import run_payout_reconciliation  # noqa: E402
from agentic_os.integration.providers import excel_workbook as xw  # noqa: E402
from agentic_os.integration.providers.excel_formula_eval import (  # noqa: E402
    UnsupportedFormula, evaluate_workbook,
)
from agentic_os.integration.providers.excel_payout_workbook import (  # noqa: E402
    EC, IR, PR, build_payout_workbook,
)
from agentic_os.integration.testkit import seed_providers  # noqa: E402
from agentic_os.integrations.execution import GovernedEnvelope  # noqa: E402

ENV = GovernedEnvelope(intent_hash="h" * 16, capability="sheet.write", provider="excel", tier=2)


@pytest.fixture()
def root(tmp_path):
    d = tmp_path / "allowed"
    d.mkdir()
    return d


@pytest.fixture()
def conn(root):
    return xw.ExcelWorkbookConnector(root)


def _make(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Data"
    ws["A1"], ws["A2"], ws["A3"] = Decimal("10.50"), Decimal("2.25"), "=SUM(A1:A2)"
    ws["B3"] = '=ROUND(A3*1.1,2)'
    for ref in ("A1", "A2", "A3"):
        ws[ref].number_format = "#,##0.00"
    ws["C1"], ws["C1"].number_format = 0.075, "0.0%"
    ws["D1"] = "Label"
    ws.column_dimensions["A"].width = 21.5
    ws.column_dimensions["D"].width = 40
    ws.merge_cells("E1:F1")
    ws.freeze_panes = "A2"
    other = wb.create_sheet("Other")
    other["A1"], other["B1"] = "=Data!A3*2", "keep me"
    wb.defined_names["Total"] = openpyxl.workbook.defined_name.DefinedName("Total", attr_text="Data!$A$3")
    wb.save(path)


def _sha(p: Path) -> str:
    return xw._sha256(p)


# ── allow-list ──────────────────────────────────────────────────────────────────────────────────────────
def test_paths_outside_the_allow_list_or_of_the_wrong_kind_are_refused(conn, root, tmp_path):
    _make(root / "ok.xlsx")
    outside = tmp_path / "outside.xlsx"
    _make(outside)
    (root / "link.xlsx").symlink_to(outside)
    (root / "macro.xlsm").write_bytes(b"x")
    (root / "notes.csv").write_text("a,b")
    (root / "broken.xlsx").write_bytes(b"not a zip, e.g. an encrypted workbook")
    assert conn.read("ok.xlsx")["sheets"]["Data"]["cells"]["A3"]["v"] == "=SUM(A1:A2)"
    for bad in ("../outside.xlsx", str(outside), "link.xlsx", "macro.xlsm", "notes.csv", "sub/../../outside.xlsx",
                "missing.xlsx"):
        with pytest.raises(xw.ExcelPathRefused):
            conn.read(bad)
    with pytest.raises(xw.ExcelPathRefused):
        conn.read("broken.xlsx")
    with pytest.raises(xw.ExcelPathRefused):
        xw.ExcelWorkbookConnector(root, max_bytes=100).read("ok.xlsx")
    with pytest.raises(xw.ExcelPathRefused):
        xw.ExcelWorkbookConnector(root / "nope")
    with pytest.raises(xw.ExcelPathRefused):          # a symlinked workbook is never written through
        conn.write_cells("link.xlsx", [xw.CellEdit("Data", "A1", "number", 1)], envelope=ENV)


# ── writes are governed ─────────────────────────────────────────────────────────────────────────────────
def test_write_without_an_envelope_is_refused_and_touches_nothing(conn, root):
    _make(root / "w.xlsx")
    before = _sha(root / "w.xlsx")
    with pytest.raises(xw.ExcelWriteRefused):
        conn.write_cells("w.xlsx", [xw.CellEdit("Data", "A1", "number", 5)], envelope=None)
    with pytest.raises(xw.ExcelWriteRefused):
        conn.save_new("new.xlsx", openpyxl.Workbook(), envelope=None)
    assert _sha(root / "w.xlsx") == before and not (root / "new.xlsx").exists()
    ad = xw.ExcelWorkbookAdapter(conn)
    res = ad.execute("sheet.write", {"path": "w.xlsx", "edits": [
        {"sheet": "Data", "cell": "A1", "kind": "number", "value": 5}]}, None)
    assert not res.ok and "envelope" in res.error and _sha(root / "w.xlsx") == before
    assert {c.name: (c.write, c.tier) for c in ad.capabilities()} == \
        {n: (d["write"], d["tier"]) for n, d in xw.CAPABILITY_DECLARATIONS.items()}      # one declaration site
    assert {n for n, d in xw.CAPABILITY_DECLARATIONS.items() if d["write"]} == {"sheet.write", "table.write"}


# ── formula preservation + verified write-back ──────────────────────────────────────────────────────────
def test_editing_one_cell_preserves_formulas_formats_widths_names_and_other_sheets(conn, root):
    p = root / "keep.xlsx"
    _make(p)
    rep = conn.write_cells("keep.xlsx", [xw.CellEdit("Data", "A1", "number", "20.10")], envelope=ENV)
    assert rep.ok and rep.mismatches == [] and rep.edits_applied == 1 and rep.sha256_before != rep.sha256_after
    # checked with a FRESH, independent openpyxl load, not through the connector
    wb = openpyxl.load_workbook(p)               # formulas, not data_only
    d, o = wb["Data"], wb["Other"]
    assert d["A1"].value == Decimal("20.1") or float(d["A1"].value) == 20.1
    assert d["A3"].value == "=SUM(A1:A2)" and d["B3"].value == "=ROUND(A3*1.1,2)" and o["A1"].value == "=Data!A3*2"
    assert o["B1"].value == "keep me" and wb.sheetnames == ["Data", "Other"]
    assert d["A1"].number_format == "#,##0.00" and d["C1"].number_format == "0.0%"
    assert d.column_dimensions["A"].width == 21.5 and d.column_dimensions["D"].width == 40
    assert [str(r) for r in d.merged_cells.ranges] == ["E1:F1"] and d.freeze_panes == "A2"
    assert wb.defined_names["Total"].attr_text == "Data!$A$3"
    # a verified backup of the previous bytes exists
    assert rep.backup and (root / rep.backup).is_file() and _sha(root / rep.backup) == rep.sha256_before
    assert not [x for x in root.iterdir() if ".tmp-" in x.name]


def test_formula_edit_number_format_edit_and_text_that_looks_like_a_formula(conn, root):
    _make(root / "e.xlsx")
    conn.write_cells("e.xlsx", [
        xw.CellEdit("Data", "A4", "formula", "=A1+A2", "0.00"),
        xw.CellEdit("Data", "D2", "text", "=HYPERLINK(\"http://evil\")"),
        xw.CellEdit("Other", "B1", "text", "changed")], envelope=ENV)
    wb = openpyxl.load_workbook(root / "e.xlsx")
    assert wb["Data"]["A4"].value == "=A1+A2" and wb["Data"]["A4"].data_type == "f"
    assert wb["Data"]["D2"].data_type == "s" and wb["Data"]["D2"].value.startswith("=HYPERLINK")   # text, not a formula
    with pytest.raises(ValueError):
        conn.write_cells("e.xlsx", [xw.CellEdit("Data", "A5", "formula", "no equals")], envelope=ENV)
    with pytest.raises(xw.ExcelWriteRefused):
        conn.write_cells("e.xlsx", [xw.CellEdit("Nope", "A1", "text", "x")], envelope=ENV)


def test_read_returns_formulas_and_reports_that_openpyxl_left_no_cached_values(conn, root):
    _make(root / "r.xlsx")
    got = conn.read("r.xlsx", "Data", "A1:A3", values=True)
    assert got["sheets"]["Data"]["cells"]["A3"]["v"] == "=SUM(A1:A2)"
    assert got["sheets"]["Data"]["cells"]["A1"]["v"] == Decimal("10.5")
    assert got["sheets"]["Data"]["cached"].get("A3") is None
    assert "Data!A3" in got["formula_cells_without_cached_value"]       # the stated limitation, made visible
    rep = conn.write_cells("r.xlsx", [xw.CellEdit("Data", "A1", "number", 1)], envelope=ENV)
    assert rep.formula_cells >= 3 and rep.formula_cells_without_cached_value == rep.formula_cells
    assert any("does not compute" in n for n in rep.notes)


def test_verification_detects_an_out_of_band_change(conn, root):
    _make(root / "v.xlsx")
    rep = conn.write_cells("v.xlsx", [xw.CellEdit("Data", "A1", "number", 7)], envelope=ENV)
    assert conn.verify("v.xlsx", rep.snapshot) == []
    wb = openpyxl.load_workbook(root / "v.xlsx")                         # somebody else edits the file afterwards
    wb["Data"]["A3"] = 999                                               # overwrites a formula with a constant
    wb["Data"]["A2"].number_format = "0"
    wb["Data"].column_dimensions["A"].width = 5
    wb.save(root / "v.xlsx")
    diffs = conn.verify("v.xlsx", rep.snapshot)
    assert any("A3" in d for d in diffs) and any("A2" in d for d in diffs) and any("widths" in d for d in diffs)


def test_failed_write_leaves_the_original_byte_identical_and_no_temp_file(conn, root, monkeypatch):
    _make(root / "a.xlsx")
    before = (root / "a.xlsx").read_bytes()
    monkeypatch.setattr(conn, "_replace", lambda s, d: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        conn.write_cells("a.xlsx", [xw.CellEdit("Data", "A1", "number", 3)], envelope=ENV)
    assert (root / "a.xlsx").read_bytes() == before
    assert not [x for x in root.iterdir() if ".tmp-" in x.name]
    monkeypatch.undo()

    class Corrupting(xw.ExcelWorkbookConnector):                         # the saved temp file differs from intent
        def _save(self, wb, tmp):
            super()._save(wb, tmp)
            w2 = openpyxl.load_workbook(tmp)
            w2["Other"]["B1"] = "silently changed"
            w2.save(tmp)
    with pytest.raises(xw.ExcelVerificationFailed) as e:
        Corrupting(root).write_cells("a.xlsx", [xw.CellEdit("Data", "A1", "number", 3)], envelope=ENV)
    assert any("Other!B1" in m for m in e.value.mismatches)
    assert (root / "a.xlsx").read_bytes() == before and not [x for x in root.iterdir() if ".tmp-" in x.name]


def test_workbooks_with_parts_openpyxl_may_drop_are_refused_unless_accepted(conn, root):
    from openpyxl.chart import BarChart, Reference
    wb = openpyxl.Workbook()
    ws = wb.active
    for i in range(1, 4):
        ws.append([i, i * 2])
    ch = BarChart()
    ch.add_data(Reference(ws, min_col=2, min_row=1, max_row=3))
    ws.add_chart(ch, "D2")
    wb.save(root / "chart.xlsx")
    assert conn.inspect("chart.xlsx")["lossy_parts"]
    before = _sha(root / "chart.xlsx")
    with pytest.raises(xw.ExcelLossyWorkbook):
        conn.write_cells("chart.xlsx", [xw.CellEdit("Sheet", "A1", "number", 9)], envelope=ENV)
    assert _sha(root / "chart.xlsx") == before
    assert conn.write_cells("chart.xlsx", [xw.CellEdit("Sheet", "A1", "number", 9)], envelope=ENV,
                            allow_lossy=True).ok


def test_adapter_reads_writes_and_observes(conn, root):
    _make(root / "ad.xlsx")
    ad = xw.ExcelWorkbookAdapter(conn)
    assert ad.connect({}).connected and ad.health().healthy
    r = ad.execute("sheet.read", {"path": "ad.xlsx", "sheet": "Data", "range": "A3:A3"}, None)
    assert r.ok and r.data["sheets"]["Data"]["cells"]["A3"]["v"] == "=SUM(A1:A2)"
    w = ad.execute("sheet.write", {"path": "ad.xlsx", "edits": [
        {"sheet": "Data", "cell": "D1", "kind": "text", "value": "new"}]}, ENV)
    assert w.ok and w.data["edits"] == 1
    assert ad.observe(w.provider_object_id).found and not ad.observe("xlsx:nope.xlsx:Data").found
    assert not ad.execute("sheet.write", {"path": "../x.xlsx", "edits": [
        {"sheet": "Data", "cell": "A1", "kind": "text", "value": "x"}]}, ENV).ok
    assert not ad.execute("document.edit", {}, ENV).ok


# ── payout workbook builder ─────────────────────────────────────────────────────────────────────────────
def _evaluated(conn, name="payout.xlsx"):
    snap = conn.snapshot(name)
    return snap, evaluate_workbook(xw.formulas_for_evaluator(snap))


def _find(values, sheet, label):
    """Value in column B next to the label in column A of ``sheet``."""
    for ref, v in values[sheet].items():
        if ref.startswith("A") and v == label:
            return values[sheet].get("B" + ref[1:])
    raise AssertionError(label)


def test_builder_sheets_formulas_ids_and_exact_decimals(conn, root):
    wb = build_payout_workbook()
    assert wb.sheetnames == [IR, PR, EC] == ["Invoice Register", "Payout Reconciliation", "Exceptions & Close"]
    assert isinstance(wb[PR]["D11"].value, Decimal) and isinstance(wb[IR]["E5"].value, Decimal)   # never float
    rep = conn.save_new("payout.xlsx", wb, envelope=ENV)
    assert rep.ok and rep.formula_cells > 40 and rep.formula_cells_without_cached_value == rep.formula_cells
    snap = conn.snapshot("payout.xlsx")
    cells = {(s, r): c for s, d in snap["cells"].items() for r, c in d.items()}
    formulas = [c["v"] for c in cells.values() if c["t"] == "f"]
    assert any(f.startswith("=SUMIF(") for f in formulas) and any(f.startswith("=SUMIFS(") for f in formulas)
    assert any("ROUND(" in f for f in formulas) and any(f.startswith("=SUM(") for f in formulas)
    ids = {c["v"] for c in cells.values() if c["t"] == "s"}
    assert {"SYN-INV-A", "SYN-INV-B", "SYN-INV-C", PAYOUT_ID, f"txn_{PAYOUT_ID}_re_B", f"txn_{PAYOUT_ID}_dp_C",
            "pay_synth_A"} <= ids
    assert any("NOT an authoritative source for processor events" in v for v in ids)
    assert openpyxl.load_workbook(root / "payout.xlsx").defined_names["TieOut"].attr_text.startswith("'Payout Reconciliation'!")
    with pytest.raises(xw.ExcelWriteRefused):                       # no silent overwrite
        conn.save_new("payout.xlsx", wb, envelope=ENV)
    assert conn.save_new("payout.xlsx", wb, envelope=ENV, overwrite=True).backup


def test_builder_formulas_compute_the_deck_sample_and_match_the_manifest(conn):
    conn.save_new("payout.xlsx", build_payout_workbook(), envelope=ENV)
    _snap, v = _evaluated(conn)
    t = manifest()["totals"]
    D = Decimal
    assert _find(v, PR, "Gross charges") == D(t["gross_charges"]) == D("10000.00")
    assert _find(v, PR, "Processor fees") == D("329.30")
    assert _find(v, PR, "Refunds") == D("250.00") and _find(v, PR, "Dispute holds") == D("180.00")
    assert _find(v, PR, "Computed net payout") == D("9240.70") == D(t["net_payout"])
    assert _find(v, PR, "Reported payout (input, from processor)") == _find(v, PR, "Bank deposit (input, from books/bank)")
    assert _find(v, PR, "Difference: gross charges less net payout") == D("759.30") == D(t["difference"])
    assert _find(v, PR, "Component variance (reported - computed)") == 0 and _find(v, PR, "Deposit variance (reported - deposit)") == 0
    assert _find(v, PR, "Invoices total vs gross charges") == 0 and _find(v, PR, "Tie-out") == "TIED"
    # invoice register: per-invoice processor columns pick up the refund on B and the dispute hold on C
    ir = v[IR]
    assert [ir[f"E{r}"] for r in (5, 6, 7)] == [D("4200.00"), D("3550.00"), D("2250.00")] and ir["E8"] == D("10000.00")
    assert (ir["J6"], ir["K7"], ir["J5"], ir["K5"]) == (D("250.00"), D("180.00"), 0, 0)
    assert ir["H8"] == 0 and {ir["M5"], ir["M6"], ir["M7"]} == {"Paid"}      # the dispute does not reopen invoice C
    # clearing entry table balances at 10,000.00 and exceptions sheet lists the open items
    pr = v[PR]
    bal = [k for k, x in pr.items() if x in ("BALANCED", "UNBALANCED")]
    assert [pr[k] for k in bal] == ["BALANCED"]
    ec = v[EC]
    assert _find(v, EC, "Open items (count)") == 2 and _find(v, EC, "Open items (amount)") == D("430.00")
    assert _find(v, EC, "Ready to close") == "READY WITH OPEN ITEMS - REVIEW"
    assert {ec[k] for k in ec if k.startswith("G") and ec[k] == "OPEN"} == {"OPEN"}


@pytest.mark.parametrize("mode", ["deposit_short", "missing_fee", "unknown_type"])
def test_a_broken_payout_shows_as_variance_and_not_ready(conn, mode):
    conn.save_new("b.xlsx", build_payout_workbook(broken_scenario(mode)), envelope=ENV)
    _s, v = _evaluated(conn, "b.xlsx")
    assert _find(v, PR, "Tie-out") == "VARIANCE" and _find(v, EC, "Ready to close") == "NOT READY"


def test_builder_takes_the_accounting_entry_id_from_a_verified_run(conn):
    sc = sample_scenario()
    b = parity_backend().make()
    b.seed(sc)
    stripe, _bank, _acct = seed_providers(sc.payout)
    out = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    conn.save_new("o.xlsx", build_payout_workbook(sc, out), envelope=ENV)
    snap = conn.snapshot("o.xlsx")
    texts = {c["v"] for c in snap["cells"][PR].values() if c["t"] == "s"}
    assert f"je_{PAYOUT_ID}" in texts and "POSTED AND VERIFIED BY READ-BACK" in texts


# ── evaluator ───────────────────────────────────────────────────────────────────────────────────────────
def test_evaluator_is_exact_and_refuses_what_it_does_not_support():
    v = evaluate_workbook({"S": {"A1": Decimal("0.1"), "A2": Decimal("0.2"), "A3": "=A1+A2", "A4": "=ROUND(A3*3,2)",
                                 "A5": '=IF(A3=0.3,"exact","float-drift")'}})
    assert v["S"]["A3"] == Decimal("0.3") and v["S"]["A5"] == "exact" and v["S"]["A4"] == Decimal("0.90")
    for bad in ('=VLOOKUP(A1,A1:A2,1)', "=A1^2", '=INDIRECT("A1")'):
        with pytest.raises(UnsupportedFormula):
            evaluate_workbook({"S": {"A1": Decimal(1), "A2": bad}})
    with pytest.raises(UnsupportedFormula, match="circular"):
        evaluate_workbook({"S": {"A1": "=A2", "A2": "=A1"}})


# ── recalculation (verification only) ───────────────────────────────────────────────────────────────────
def test_recalculate_reports_unavailability_instead_of_guessing(conn, root, monkeypatch):
    _make(root / "c.xlsx")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    res = conn.recalculate("c.xlsx")
    assert res.available is False and "not installed" in res.reason
    failing = xw.ExcelWorkbookConnector(root, soffice_runner=lambda cmd: 1)
    assert failing.recalculate("c.xlsx").available is False


@pytest.mark.skipif(shutil.which("soffice") is None and shutil.which("libreoffice") is None,
                    reason="LibreOffice (soffice) not installed: recalculation cannot run here")
def test_libreoffice_recalculation_agrees_with_the_exact_evaluator(conn):
    conn.save_new("payout.xlsx", build_payout_workbook(), envelope=ENV)
    before = _sha(conn.root / "payout.xlsx")
    res = conn.recalculate("payout.xlsx")
    assert res.available, res.reason
    assert _sha(conn.root / "payout.xlsx") == before                 # the user's file is never replaced
    _s, mine = _evaluated(conn)
    for sheet, cells in mine.items():
        for ref, val in cells.items():
            got = res.values.get(sheet, {}).get(ref)
            if isinstance(val, Decimal):
                assert Decimal(str(got)) == val, (sheet, ref, got, val)
            elif isinstance(val, str):
                assert got == val, (sheet, ref, got, val)


# ═══ existing workbooks with structured tables, validations and conditional formats ════════════════════════
def _make_tables(path: Path, *, totals: bool = True) -> None:
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    from openpyxl.worksheet.filters import AutoFilter
    from openpyxl.worksheet.table import Table, TableFormula, TableStyleInfo
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["Item", "Qty", "Price", "Amount"])
    for r, (item, q, pr) in enumerate((("Widget", 2, "3.50"), ("Gadget", 1, "10.00"), ("Doohickey", 4, "1.25")), start=2):
        ws.append([item, q, Decimal(pr), f"=Sales[[#This Row],[Qty]]*Sales[[#This Row],[Price]]"])
        ws[f"C{r}"].number_format = "0.00"
        ws[f"D{r}"].number_format = "#,##0.00"
    last = 4
    if totals:
        ws["A5"], ws["D5"] = "Total", "=SUBTOTAL(109,Sales[Amount])"
        ws["D5"].number_format = "#,##0.00"
        last = 5
    t = Table(displayName="Sales", ref=f"A1:D{last}")
    t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium9", showRowStripes=True)
    t.autoFilter = AutoFilter(ref="A1:D4")
    t._initialise_columns()
    for c, n in zip(t.tableColumns, ("Item", "Qty", "Price", "Amount")):
        c.name = n
    t.tableColumns[3].calculatedColumnFormula = TableFormula(attr_text="Sales[[#This Row],[Qty]]*Sales[[#This Row],[Price]]")
    if totals:
        t.totalsRowCount = 1
        t.tableColumns[3].totalsRowFunction = "sum"
        t.tableColumns[0].totalsRowLabel = "Total"
    ws.add_table(t)
    ws["A9"], ws["B9"] = "Ref", "Note"                                 # a second table further down
    ws["A10"], ws["B10"] = "x", "y"
    b = Table(displayName="Below", ref="A9:B10")
    b.tableStyleInfo = TableStyleInfo(name="TableStyleLight1")
    ws.add_table(b)
    ws.column_dimensions["A"].width = 18
    ws.conditional_formatting.add("D2:D4", CellIsRule(operator="greaterThan", formula=["5"],
                                                     fill=PatternFill("solid", bgColor="FFC7CE")))
    summ = wb.create_sheet("Summary")
    summ["B1"], summ["B2"] = "=SUM(Sales[Amount])", "=Sales[[#Totals],[Amount]]"
    summ["B3"] = "=ROUND(B1*1.1,2)"
    dv = DataValidation(type="list", formula1='"open,closed"', allow_blank=True)
    summ.add_data_validation(dv)
    dv.add("C1:C5")
    wb.defined_names["SalesAmount"] = openpyxl.workbook.defined_name.DefinedName("SalesAmount", attr_text="Sales[Amount]")
    wb.save(path)


def test_existing_workbook_is_modified_in_place_keeping_tables_validations_formats_and_names(conn, root):
    _make_tables(root / "t.xlsx")
    before = conn.snapshot("t.xlsx")
    assert before["validations"]["Summary"] and before["condfmt"]["Sales"] and set(before["tables"]["Sales"]) == {"Sales", "Below"}
    rep = conn.write_cells("t.xlsx", [xw.CellEdit("Summary", "B3", "formula", "=ROUND(B1*1.2,2)")], envelope=ENV)
    assert rep.ok and rep.mismatches == []
    wb = openpyxl.load_workbook(root / "t.xlsx")                      # fresh, independent
    s, sm = wb["Sales"], wb["Summary"]
    assert sm["B3"].value == "=ROUND(B1*1.2,2)" and sm["B1"].value == "=SUM(Sales[Amount])"
    assert s["D2"].value == "=Sales[[#This Row],[Qty]]*Sales[[#This Row],[Price]]" and s["D5"].value == "=SUBTOTAL(109,Sales[Amount])"
    t = s.tables["Sales"]
    assert (t.ref, t.autoFilter.ref, t.tableStyleInfo.name, t.totalsRowCount) == ("A1:D5", "A1:D4", "TableStyleMedium9", 1)
    assert [c.name for c in t.tableColumns] == ["Item", "Qty", "Price", "Amount"]
    assert sm.data_validations.dataValidation[0].formula1 == '"open,closed"'
    assert [str(c.sqref) for c in s.conditional_formatting] == ["D2:D4"]
    assert wb.defined_names["SalesAmount"].attr_text == "Sales[Amount]"
    after = conn.snapshot("t.xlsx")
    assert after["tables"] == before["tables"] and after["validations"] == before["validations"]


def test_list_and_read_tables(conn, root):
    _make_tables(root / "t.xlsx")
    tabs = {t["name"]: t for t in conn.list_tables("t.xlsx")}
    assert tabs["Sales"] == {"name": "Sales", "sheet": "Sales", "ref": "A1:D5", "columns": ["Item", "Qty", "Price", "Amount"],
                             "header_row": True, "totals_row": True, "autofilter": "A1:D4",
                             "style": ["TableStyleMedium9", None, None, True, None]}
    assert tabs["Below"]["ref"] == "A9:B10" and tabs["Below"]["totals_row"] is False
    t = conn.read_table("t.xlsx", "Sales")
    assert [r["Item"] for r in t["rows"]] == ["Widget", "Gadget", "Doohickey"] and t["rows"][0]["Price"] == Decimal("3.5")
    assert t["rows"][0]["Amount"].startswith("=Sales[[#This Row]") and t["totals"]["Amount"] == "=SUBTOTAL(109,Sales[Amount])"
    with pytest.raises(xw.ExcelWriteRefused):
        conn.read_table("t.xlsx", "Nope")


def test_append_row_extends_table_and_autofilter_and_moves_the_totals_row(conn, root):
    _make_tables(root / "t.xlsx")
    rep = conn.write_table_rows("t.xlsx", "Sales", [{"Item": "Gizmo", "Qty": 2, "Price": Decimal("5.50")}], envelope=ENV)
    assert rep.ok and rep.mismatches == []
    wb = openpyxl.load_workbook(root / "t.xlsx")
    s = wb["Sales"]
    t = s.tables["Sales"]
    assert t.ref == "A1:D6" and t.autoFilter.ref == "A1:D5" and t.totalsRowCount == 1       # extended, totals kept below
    assert t.tableStyleInfo.name == "TableStyleMedium9" and t.tableStyleInfo.showRowStripes is True
    assert [c.name for c in t.tableColumns] == ["Item", "Qty", "Price", "Amount"] and t.tableColumns[3].totalsRowFunction == "sum"
    assert [s.cell(1, c).value for c in range(1, 5)] == ["Item", "Qty", "Price", "Amount"]    # header cells untouched
    assert [s.cell(5, c).value for c in range(1, 4)] == ["Gizmo", 2, 5.5]
    assert s["D5"].value == "=Sales[[#This Row],[Qty]]*Sales[[#This Row],[Price]]"            # calculated column filled
    assert s["C5"].number_format == "0.00" and s["D5"].number_format == "#,##0.00"            # style carried from the row above
    assert s["A6"].value == "Total" and s["D6"].value == "=SUBTOTAL(109,Sales[Amount])" and s["D6"].number_format == "#,##0.00"
    assert s["D6"].value != s["D5"].value and s["A7"].value is None
    assert wb["Summary"]["B1"].value == "=SUM(Sales[Amount])" and wb.defined_names["SalesAmount"].attr_text == "Sales[Amount]"
    assert wb["Sales"].tables["Below"].ref == "A9:B10"
    assert [r["Item"] for r in conn.read_table("t.xlsx", "Sales")["rows"]] == ["Widget", "Gadget", "Doohickey", "Gizmo"]


def test_append_to_a_table_without_totals_and_overwrite_by_index(conn, root):
    _make_tables(root / "p.xlsx", totals=False)
    conn.write_table_rows("p.xlsx", "Sales", [{"Item": "A", "Qty": 1, "Price": Decimal("1.00")},
                                              {"Item": "B", "Qty": 2, "Price": Decimal("2.00")}], envelope=ENV)
    t = openpyxl.load_workbook(root / "p.xlsx")["Sales"].tables["Sales"]
    assert t.ref == "A1:D6" and t.autoFilter.ref == "A1:D6" and not t.totalsRowCount
    conn.write_table_rows("p.xlsx", "Sales", [{"Item": "Gadget2"}], start=1, envelope=ENV)         # in place, no growth
    t2 = openpyxl.load_workbook(root / "p.xlsx")["Sales"]
    assert t2.tables["Sales"].ref == "A1:D6" and t2["A3"].value == "Gadget2" and t2["B3"].value == 1    # other cells kept
    with pytest.raises(xw.ExcelWriteRefused):
        conn.write_table_rows("p.xlsx", "Sales", [{"Item": "x"}], start=99, envelope=ENV)


def test_unsafe_table_writes_are_refused_and_leave_the_file_untouched(conn, root):
    _make_tables(root / "u.xlsx")
    before = _sha(root / "u.xlsx")
    big = [{"Item": f"r{i}", "Qty": 1, "Price": Decimal(1)} for i in range(4)]     # 4 rows would run into table "Below"
    with pytest.raises(xw.ExcelWriteRefused, match="overlap table Below"):
        conn.write_table_rows("u.xlsx", "Sales", big, envelope=ENV)
    wb = openpyxl.load_workbook(root / "u.xlsx")
    wb["Sales"]["B7"] = "occupied"                                               # a non-empty cell in the way
    wb.save(root / "u.xlsx")
    before = _sha(root / "u.xlsx")
    with pytest.raises(xw.ExcelWriteRefused, match="non-empty cell"):
        conn.write_table_rows("u.xlsx", "Sales", big[:2], envelope=ENV)
    with pytest.raises(xw.ExcelWriteRefused, match="unknown column"):
        conn.write_table_rows("u.xlsx", "Sales", [{"Nope": 1}], envelope=ENV)
    with pytest.raises(xw.ExcelWriteRefused):
        conn.write_table_rows("u.xlsx", "Sales", [{"Item": "x"}], envelope=None)
    with pytest.raises(xw.ExcelWriteRefused):                                   # editing a header cell directly
        conn.write_cells("u.xlsx", [xw.CellEdit("Sales", "B1", "text", "Quantity")], envelope=ENV)
    assert _sha(root / "u.xlsx") == before


def test_header_rename_is_refused_when_structured_references_use_it(conn, root):
    _make_tables(root / "h.xlsx")
    before = _sha(root / "h.xlsx")
    for col in ("Amount", "Qty", "Price"):          # used by Summary!B1, the defined name, and the calculated column
        with pytest.raises(xw.ExcelWriteRefused, match="structured references"):
            conn.rename_table_column("h.xlsx", "Sales", col, col + "2", envelope=ENV)
    for bad in ("Qty", "", "Item"):
        with pytest.raises(xw.ExcelWriteRefused):
            conn.rename_table_column("h.xlsx", "Sales", "Item", bad, envelope=ENV)
    assert _sha(root / "h.xlsx") == before
    rep = conn.rename_table_column("h.xlsx", "Sales", "Item", "Product", envelope=ENV)      # unreferenced: allowed
    assert rep.ok
    t = openpyxl.load_workbook(root / "h.xlsx")["Sales"].tables["Sales"]
    assert [c.name for c in t.tableColumns][0] == "Product" and t.ref == "A1:D5"
    assert openpyxl.load_workbook(root / "h.xlsx")["Sales"]["A1"].value == "Product"


def test_table_verification_detects_a_tampered_table_ref(conn, root):
    _make_tables(root / "v.xlsx")
    rep = conn.write_table_rows("v.xlsx", "Sales", [{"Item": "G", "Qty": 1, "Price": Decimal(1)}], envelope=ENV)
    assert conn.verify("v.xlsx", rep.snapshot) == []
    wb = openpyxl.load_workbook(root / "v.xlsx")
    wb["Sales"].tables["Sales"].ref = "A1:D5"
    wb["Sales"].tables["Sales"].tableColumns[1].name = "Quantity"
    wb.save(root / "v.xlsx")
    diffs = conn.verify("v.xlsx", rep.snapshot)
    assert any("tables" in d for d in diffs) and any("header cells" in d for d in diffs)


def test_adapter_table_capabilities_are_gated(conn, root):
    _make_tables(root / "ad.xlsx")
    ad = xw.ExcelWorkbookAdapter(conn)
    assert ad.execute("table.list", {"path": "ad.xlsx"}, None).data["tables"][0]["name"] == "Sales"
    assert ad.execute("table.read", {"path": "ad.xlsx", "table": "Sales"}, None).ok
    req = {"path": "ad.xlsx", "table": "Sales", "rows": [{"Item": "Z", "Qty": {"number": "3"}, "Price": {"number": "2.50"}}]}
    assert not ad.execute("table.write", req, None).ok
    ok = ad.execute("table.write", req, ENV)
    assert ok.ok and ok.data["calculation"].startswith("not verified")
    assert conn.read_table("ad.xlsx", "Sales")["rows"][-1]["Qty"] == 3


# ═══ calculation check: preservation is not calculation ═════════════════════════════════════════════════
def _fake_libreoffice(values: dict, sheet_xml="xl/worksheets/sheet1.xml"):
    """A stand-in `soffice` runner: copies the input to --outdir with cached values injected into the formula cells,
    as a real recalculation would. Used to test our comparison logic only; it is NOT LibreOffice."""
    import re
    import zipfile

    def run(cmd):
        src, outdir = Path(cmd[-1]), Path(cmd[cmd.index("--outdir") + 1])
        with zipfile.ZipFile(src) as zin, zipfile.ZipFile(outdir / src.name, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == sheet_xml:
                    text = data.decode()
                    for ref, val in values.items():
                        isstr = isinstance(val, str)
                        text = re.sub(rf'<c r="{ref}"([^>]*)>(<f>.*?</f>)(?:<v\s*/>|<v></v>)?</c>',
                                      lambda m, v=val, st=isstr: f'<c r="{ref}"{m.group(1)}{" t=\"str\"" if st else ""}>'
                                      f'{m.group(2)}<v>{v}</v></c>', text)
                    data = text.encode()
                zout.writestr(item, data)
        return 0
    return run


def _calc_book(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "S"
    ws["A1"], ws["A2"] = Decimal("10.10"), Decimal("20.20")
    ws["A3"], ws["A4"], ws["A5"] = "=A1+A2", "=ROUND(A3*3,2)", '=IF(A3=30.3,"ok","bad")'
    ws["A6"] = "=SUM(Sales[Amount])"                      # a structured reference: the evaluator cannot check it
    wb.save(path)


def test_without_libreoffice_the_calculation_is_not_verified_and_never_passes_silently(root, monkeypatch):
    _calc_book(root / "c.xlsx")
    monkeypatch.setattr(shutil, "which", lambda n: None)
    rep = xw.ExcelWorkbookConnector(root).verify_calculation("c.xlsx")
    assert rep.status == "not_verified" and "not installed" in rep.reason
    assert {c.calculation for c in rep.cells} == {"not_verified"} and rep.count("verified") == 0
    assert all(c.formula_preserved and c.cached_value == "absent" for c in rep.cells)     # three separate facts
    w = xw.ExcelWorkbookConnector(root).write_cells("c.xlsx", [xw.CellEdit("S", "A1", "number", "10.10")], envelope=ENV)
    assert w.calculation is None and any("calculation not verified" in n for n in w.notes)


def test_calculation_check_compares_a_recalculated_copy_with_exact_decimals_per_cell(root):
    _calc_book(root / "c.xlsx")
    good = {"A3": Decimal("30.3"), "A4": Decimal("90.9"), "A5": "ok"}
    c = xw.ExcelWorkbookConnector(root, soffice_runner=_fake_libreoffice(good))
    before = _sha(root / "c.xlsx")
    rep = c.verify_calculation("c.xlsx")
    by = {x.ref: x for x in rep.cells}
    assert [by[r].calculation for r in ("A3", "A4", "A5")] == ["verified"] * 3
    assert by["A3"].expected == Decimal("30.30") and by["A3"].calculated == Decimal("30.3") and by["A3"].cached_value == "absent"
    assert by["A6"].calculation == "not_checked" and "Sales[Amount]" in by["A6"].detail   # the evaluator refuses structured refs
    assert rep.status == "partially_verified" and "libreoffice" in rep.mechanism and _sha(root / "c.xlsx") == before
    # a wrong recalculated value is reported against the exact cell
    bad = xw.ExcelWorkbookConnector(root, soffice_runner=_fake_libreoffice({**good, "A4": Decimal("90.99")})).verify_calculation("c.xlsx")
    assert bad.status == "mismatch" and {x.ref: x.calculation for x in bad.cells}["A4"] == "mismatch"
    assert "90.99" in [x for x in bad.cells if x.ref == "A4"][0].detail
    # caller-supplied expected values (e.g. from a manifest) replace the evaluator, and can cover the unchecked cell
    full = xw.ExcelWorkbookConnector(root, soffice_runner=_fake_libreoffice({**good, "A6": Decimal("7")}))
    rep2 = full.verify_calculation("c.xlsx", expected={"S": {"A3": Decimal("30.3"), "A4": Decimal("90.9"), "A5": "ok",
                                                            "A6": Decimal("7")}})
    assert rep2.status == "verified" and "caller-supplied" in rep2.mechanism
    # the write report attaches the check only when asked, and says what it is
    w = full.write_cells("c.xlsx", [xw.CellEdit("S", "A1", "number", "10.10")], envelope=ENV, calc_check=True)
    assert w.calculation is not None and w.calculation.count("verified") == 3
    assert any(n.startswith("calculation check:") for n in w.notes)


def test_adapter_exposes_the_calculation_check_without_overstating_it(root, monkeypatch):
    _calc_book(root / "c.xlsx")
    monkeypatch.setattr(shutil, "which", lambda n: None)
    res = xw.ExcelWorkbookAdapter(xw.ExcelWorkbookConnector(root)).execute("workbook.verify_calculation", {"path": "c.xlsx"}, None)
    assert not res.ok and res.data["status"] == "not_verified" and "not installed" in res.data["reason"]
