import csv
import hashlib
import json
import os
from copy import deepcopy
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from agentic_os.integrations.erpnext import ErpnextClient
from agentic_os.integrations.file_formats import file_format_adapter
from agentic_os.integrations.google_app import GoogleDocsSheetsHttpClient, GoogleWorkspaceDocsAdapter
from agentic_os.integrations.microsoft_app import MicrosoftGraphHttpClient, MicrosoftWorkbookDocsAdapter
from agentic_os.integrations.purchase_review import review_purchase

ORG = "Fixture Tools"
TERMS = [
    [ORG, "Fixture Parts", "PART-42", "Nos", "USD", "2025-01-01", "2025-12-31", "original", "12.00"],
    [ORG, "Fixture Parts", "PART-42", "Nos", "USD", "2026-01-01", "2026-12-31", "amendment", "11.25"],
]


def sheets(rows):
    def request(method, url, headers, body=None):
        assert method == "GET" and body is None
        assert url == "https://sheets.googleapis.com/v4/spreadsheets/fixture/values/Rates%21A1%3AI100?valueRenderOption=UNFORMATTED_VALUE"
        assert headers["Authorization"] == "Bearer synthetic"
        return 200, {"values": rows, "range": "Rates!A1:I100"}

    resolver = Mock()
    resolver.resolve.return_value = {"access_token": "synthetic"}
    return GoogleWorkspaceDocsAdapter(
        resolver=resolver, credential_ref="fixture",
        client_factory=lambda token: GoogleDocsSheetsHttpClient(token, http_request=request),
    )


def workbook(rows, *, address="Rates!A1:I100", formula=False, truncate=False):
    def request(method, url, headers, body=None):
        base = "https://graph.microsoft.com/v1.0/drives/drive/items/fixture/workbook/"
        assert headers["Authorization"] == "Bearer synthetic"
        if method == "POST" and url == base + "createSession":
            assert json.loads(body) == {"persistChanges": False}
            return 201, {"id": "test"}
        assert headers["workbook-session-id"] == "test"
        if method == "POST" and url == base + "closeSession":
            return 200, {}
        assert method == "GET" and url == base + "worksheets/Rates/range(address='A1%3AI100')"
        cells = deepcopy(rows) + [[""] * 9 for _ in range(100 - len(rows))]
        if truncate:
            cells.pop()
        formulas = deepcopy(cells)
        if formula:
            formulas[1][-1] = "=A1"
        return 200, {"address": address, "values": cells, "formulas": formulas}

    resolver = Mock()
    resolver.resolve.return_value = {"access_token": "synthetic"}
    return MicrosoftWorkbookDocsAdapter(
        resolver=resolver, credential_ref="fixture",
        client_factory=lambda token: MicrosoftGraphHttpClient(token, http_request=request),
    )


@pytest.fixture
def docs():
    records = {}
    for kind, name, qty in [("Purchase Order", "PO", 10), ("Purchase Receipt", "PR", 8), ("Purchase Invoice", "PI", 6)]:
        line = dict(name=name + "1", item_code="PART-42", qty=qty, uom="Nos", conversion_factor=1,
                    purchase_order="PO", purchase_order_item="PO1", purchase_receipt="PR", po_detail="PO1",
                    pr_detail="PR1", rate=12, net_rate=12, discount_amount=0, discount_percentage=0,
                    amount=12 * qty, net_amount=12 * qty)
        records[name] = dict(doctype=kind, name=name, company=ORG, supplier="Fixture Parts", docstatus=1, is_return=0,
                             modified="2026-02-10", transaction_date="2026-01-01", posting_date="2026-02-02",
                             currency="USD", total_taxes_and_charges=0, discount_amount=0, items=[line])
    return records


def compare(monkeypatch, docs, terms=TERMS, change=None, *, book=None, drive_id="", sheet_id="fixture"):
    calls = []

    def send(self, request, **kwargs):
        assert request.method == "GET"
        key = request.url.path.split("/")[-1]
        calls.append(key)
        if change and len(calls) == 4:
            change()
        return httpx.Response(200, json={"data": docs[key]})

    monkeypatch.setattr(httpx.Client, "send", send)
    return review_purchase(ErpnextClient("https://erp.invalid", "fixture", "fixture"), book or sheets(terms),
                           company=ORG, invoice="PI", sheet_id=sheet_id, drive_id=drive_id)


def check_amendment(review, prefix="sheet:fixture:Rates!A1:I100#"):
    assert review.status == "exception", review.reason
    assert review.reason == "invoice differs from agreement"
    assert review.agreement_revision == "amendment"
    assert (review.ordered, review.received, review.billed, review.price_variance_minor) == (10, 8, 6, 450)
    assert len(review.prov.evidence_refs) == 4
    assert review.prov.evidence_refs[-1].startswith(prefix)


def test_amendment_and_partial_invoice(monkeypatch, docs):
    check_amendment(compare(monkeypatch, docs))
    rows = deepcopy(TERMS)
    rows[1][-1] = "12"
    assert compare(monkeypatch, docs, rows).status == "line_match"
    docs["PI"]["items"][0].update(qty=9, amount=108, net_amount=108)
    assert compare(monkeypatch, docs, rows).reason == "quantity exceeds receipt"


@pytest.mark.parametrize("bad", ["wrong_company", "wrong_line", "return", "tax", "fraction", "multiple", "overlap",
                                "stale", "missing", "currency", "discount", "stale_sheet", "unsubmitted", "uom"])
def test_ambiguous_inputs_abstain(monkeypatch, docs, bad):
    terms = deepcopy(TERMS)
    change = None
    row = docs["PR"]
    item = row["items"][0]
    if bad == "wrong_company":
        row["company"] = "Other"
    elif bad == "wrong_line":
        item["purchase_order_item"] = "PO2"
    elif bad == "return":
        row["is_return"] = 1
    elif bad == "tax":
        row["total_taxes_and_charges"] = 1
    elif bad == "fraction":
        terms[1][-1] = "11.251"
    elif bad == "multiple":
        row["items"].append(item)
    elif bad == "overlap":
        terms[0][6] = "2026-12-31"
    elif bad == "stale":
        def change():
            row.update(modified="later")
    elif bad == "stale_sheet":
        def change():
            terms[1][-1] = "11.99"
    elif bad == "missing":
        del docs["PO"]
    elif bad == "currency":
        row["currency"] = "EUR"
    elif bad == "discount":
        item["discount_amount"] = 1
    elif bad == "unsubmitted":
        row["docstatus"] = 0
    elif bad == "uom":
        item["uom"] = "Case"
    result = compare(monkeypatch, docs, terms, change)
    assert result.status == "unknown"
    assert result.price_variance_minor is None and not result.prov.evidence_refs


@pytest.mark.parametrize("price", [11.25, 11.251, 12, "11.251", "1" * 1000])
def test_no_formatted_or_rounded_rate(monkeypatch, docs, price):
    rows = deepcopy(TERMS)
    rows[1][-1] = price
    with localcontext() as ctx:
        ctx.prec = 4
        check_amendment(compare(monkeypatch, docs))
        result = compare(monkeypatch, docs, rows)
    assert result.status == "unknown" and result.price_variance_minor is None


@pytest.mark.parametrize("doc", ["PI", "PO", "PR"])
@pytest.mark.parametrize("field", ["discount_percentage", "amount"])
def test_conflicting_line_evidence(monkeypatch, docs, doc, field):
    docs[doc]["items"][0][field] = 1
    result = compare(monkeypatch, docs)
    assert result.status == "unknown" and result.price_variance_minor is None


@pytest.mark.parametrize("status", [302, 403, 429, 500])
def test_failed_read_does_not_use_agreement_or_leak_response(monkeypatch, status):
    def fail(self, request, **kwargs):
        return httpx.Response(status, text="private upstream body")

    monkeypatch.setattr(httpx.Client, "send", fail)
    adapter = Mock()
    result = review_purchase(ErpnextClient("https://erp.invalid", "fixture", "fixture"), adapter,
                             company=ORG, invoice="PI", sheet_id="fixture")
    assert result.reason == "ERP read unavailable"
    assert result.status == "unknown"
    adapter.execute.assert_not_called()


@pytest.mark.parametrize("fault", ["missing_drive", "wrong_address", "short", "formula", "numeric", "fraction",
                                    "overlap", "blank_gap", "full", "scope"])
def test_graph_rejects_untrusted_schedule(monkeypatch, docs, fault):
    rows = deepcopy(TERMS)
    if fault == "numeric":
        rows[1][-1] = Decimal("11.25")
    elif fault == "fraction":
        rows[1][-1] = "11.251"
    elif fault == "overlap":
        rows[0][6] = "2026-12-31"
    elif fault == "blank_gap":
        rows.insert(1, [""] * 9)
    elif fault == "full":
        rows *= 50
    elif fault == "scope":
        rows[1][0] = "Other"
    book = workbook(rows, address="Elsewhere!A1:I100" if fault == "wrong_address" else "Rates!A1:I100",
                    formula=fault == "formula", truncate=fault == "short")
    result = compare(monkeypatch, docs, book=book, drive_id="" if fault == "missing_drive" else "drive")
    assert result.status == "unknown" and result.price_variance_minor is None


def test_graph_exact_text_schedule(monkeypatch, docs):
    result = compare(monkeypatch, docs, book=workbook(TERMS), drive_id="drive")
    check_amendment(result, "sheetd:drive:fixture:Rates:A1:I100#")


@pytest.mark.skipif(os.environ.get("NRERP_DISPOSABLE") != "1", reason="isolated synthetic site only")
def test_disposable_erpnext_with_fixture_sheet():
    key, secret, invoice = json.loads(Path("/run/synthetic.json").read_text())
    erp = ErpnextClient("http://127.0.0.1:8000", key, secret)
    check_amendment(review_purchase(erp, sheets(TERMS), company=ORG, invoice=invoice, sheet_id="fixture"))
    check_amendment(review_purchase(erp, workbook(TERMS), company=ORG, invoice=invoice,
                                    sheet_id="fixture", drive_id="drive"), "sheetd:drive:fixture:Rates:A1:I100#")
    assert review_purchase(erp, sheets(TERMS), company="Other", invoice=invoice, sheet_id="fixture").status == "unknown"


def csv_schedule(tmp_path):
    schedule = tmp_path / "Rates.csv"
    with schedule.open("w", newline="", encoding="utf-8") as output:
        csv.writer(output).writerows(TERMS)
    approved = hashlib.sha256(json.dumps(TERMS, separators=(",", ":")).encode()).hexdigest()
    return file_format_adapter().execute("sheet.read", {"path": str(schedule)}, None), approved


def test_csv_snapshot_bound_to_reviewed_rows(monkeypatch, docs, tmp_path):
    source, digest = csv_schedule(tmp_path)
    review = compare(monkeypatch, docs, book=source, sheet_id=digest)
    check_amendment(review, "csv:Rates#" + digest)
    assert str(tmp_path) not in repr(review)
    source.data["values"][1][-1] = "12.00"
    changed = compare(monkeypatch, docs, book=source, sheet_id=digest)
    assert changed.status == "unknown" and changed.price_variance_minor is None


@pytest.mark.skipif(os.environ.get("NRERP_DISPOSABLE") != "1", reason="isolated synthetic site only")
def test_disposable_erpnext_against_csv(tmp_path):
    key, secret, invoice = json.loads(Path("/run/synthetic.json").read_text())
    erp = ErpnextClient("http://127.0.0.1:8000", key, secret)
    source, digest = csv_schedule(tmp_path)
    check_amendment(review_purchase(erp, source, company=ORG, invoice=invoice, sheet_id=digest),
                    "csv:Rates#" + digest)


@pytest.fixture
def sales(docs):
    for key, kind in zip(("PO", "PR", "PI"), ("Sales Order", "Delivery Note", "Sales Invoice")):
        docs[key].update(doctype=kind, customer="Fixture Buyer", update_stock=0,
                         status={"PO": "To Deliver and Bill", "PR": "To Bill", "PI": "Unpaid"}[key])
        docs[key]["items"][0].update(returned_qty=0, warehouse="Main", sales_order="PO", against_sales_order="PO",
                                     so_detail="PO1", delivery_note="PR", dn_detail="PR1")
    return docs


def fulfillment(monkeypatch, sales, mutate=None):
    from agentic_os.integrations.purchase_review import review_fulfillment

    calls = []

    def send(self, request, **kwargs):
        assert request.method == "GET"
        key = request.url.path.split("/")[-1]
        calls.append(key)
        if mutate and len(calls) == 4:
            mutate()
        assert request.url.path == f"/api/resource/{sales[key]['doctype']}/{key}"
        return httpx.Response(200, json={"data": sales[key]})

    monkeypatch.setattr(httpx.Client, "send", send)
    return review_fulfillment(ErpnextClient("https://erp.invalid", "fixture", "fixture"), company=ORG, invoice="PI")


@pytest.mark.parametrize("state", ["To Bill", "Partially Billed"])
def test_partial_delivery(monkeypatch, sales, state):
    sales["PR"]["status"] = state
    review = fulfillment(monkeypatch, sales)
    assert review.status == "line_match"
    assert (review.ordered, review.delivered, review.invoiced) == (10, 8, 6)
    assert not review.actions and review.price_variance_usd_cents == 0


def test_fulfillment_exceptions(monkeypatch, sales):
    sales["PR"]["items"][0].update(warehouse="Other", qty=11, amount=132, net_amount=132)
    sales["PI"]["items"][0].update(rate=13, net_rate=13, qty=12, amount=156, net_amount=156)
    review = fulfillment(monkeypatch, sales)
    assert review.status == "exception" and review.price_variance_usd_cents == 1200
    assert len(review.actions) == 4


@pytest.mark.parametrize("key,field,value", [
    ("PO", "company", "other"), ("PR", "customer", "other"), ("PI", "update_stock", 1),
    ("PR", "status", "Return Issued"), ("PI", "status", "Credit Note Issued"),
    ("PR", "is_return", 1), ("PO", "docstatus", 0), ("PR", "posting_date", "2027-01-01"),
    ("PR", "so_detail", "wrong"), ("PI", "dn_detail", "wrong"), ("PO", "warehouse", ""),
    ("PI", "net_amount", 0), ("PR", "returned_qty", 1), ("PO", "returned_qty", 1), ("PR", "returned_qty", None), ("PI", "currency", "EUR"),
])
def test_unsupported_fulfillment(monkeypatch, sales, key, field, value):
    row = sales[key]
    (row if field in row else row["items"][0])[field] = value
    review = fulfillment(monkeypatch, sales)
    assert review.status == "unknown" and not review.actions


def test_changed_dispatch(monkeypatch, sales):
    review = fulfillment(monkeypatch, sales, lambda: sales["PR"].update(modified="changed"))
    assert review.status == "unknown" and review.reason == "source changed"


@pytest.mark.skipif(os.environ.get("NRERP_DISPOSABLE") != "1" or not os.environ.get("NRERP_SALES_INVOICE"),
                    reason="isolated sales fixture only")
def test_submitted_partial_sales_invoice():
    """Six ordered at USD 16, five delivered, four invoiced at USD 17."""
    from agentic_os.integrations.purchase_review import review_fulfillment

    key, secret, _ = json.loads(Path("/run/synthetic.json").read_text())
    erp = ErpnextClient("http://127.0.0.1:8000", key, secret)
    invoice = os.environ["NRERP_SALES_INVOICE"]
    result = review_fulfillment(erp, company=ORG, invoice=invoice)
    assert result.status == "exception" and result.reason == "price differs from order"
    assert (result.ordered, result.delivered, result.invoiced, result.price_variance_usd_cents) == (6, 5, 4, 400)
    assert review_fulfillment(erp, company="Other", invoice=invoice).status == "unknown"
