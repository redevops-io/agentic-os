import json
import os
from pathlib import Path

import httpx
import pytest

from agentic_os.integrations.erpnext import ErpnextClient
from agentic_os.integrations.posting_review import review_postings


def documents(sale):
    party = "Customer" if sale else "Supplier"
    movement = "Delivery Note" if sale else "Purchase Receipt"
    invoice = "Sales Invoice" if sale else "Purchase Invoice"
    common = dict(company="Fixture Tools", modified="rev", posting_date="2026-12-21", docstatus=1)
    line = dict(item_code="Part", warehouse="Main", qty=3, rate=12, amount=36, net_amount=36, net_rate=12,
                uom="Nos", conversion_factor=1, discount_percentage=0, discount_amount=0)
    base = dict(**common, currency="USD", is_return=0, total_taxes_and_charges=0, discount_amount=0)
    base[party.lower()] = "Fixture"
    details = dict(delivery_note="N", dn_detail="row") if sale else dict(purchase_receipt="N", pr_detail="row")
    bill = dict(**base, name="I", doctype=invoice, status="Unpaid", update_stock=0, conversion_rate=1,
                grand_total=36, base_grand_total=36, rounded_total=36, write_off_amount=0, debit_to="AR", credit_to="AP",
                items=[dict(**line, **details, name="inv-line", income_account="Other", expense_account="Other")])
    note = dict(**base, name="N", doctype=movement, status="Partially Billed" if sale else "Partly Billed",
                items=[dict(**line, name="row", returned_qty=0)])
    stock = dict(**common, name="S", voucher_type=movement, voucher_no="N", is_cancelled=0, voucher_detail_no="row",
                 warehouse="Main", item_code="Part", actual_qty=-3 if sale else 3, stock_uom="Nos")
    gl = dict(**common, voucher_type=invoice, voucher_no="I", account_currency="USD", is_cancelled=0)
    journal = [dict(**gl, name="G1", account="AR" if sale else "AP", party_type=party, party="Fixture",
                    debit=36 if sale else 0, credit=0 if sale else 36),
               dict(**gl, name="G2", account="Other", party_type=None, party=None, debit=0 if sale else 36, credit=36 if sale else 0)]
    return bill, note, stock, journal


def review(monkeypatch, docs, change=None):
    bill, note, stock, journal = docs
    reads = []

    def send(self, request, **kwargs):
        assert request.method == "GET" and request.url.host == "fixture.invalid"
        reads.append(request.url.path)
        if len(reads) == 5 and change:
            change()
        kind = request.url.path.split("/")[-1]
        if kind in ("GL Entry", "Stock Ledger Entry"):
            doc = bill if kind == "GL Entry" else note
            assert json.loads(request.url.params["filters"]) == dict(company="Fixture Tools", voucher_type=doc["doctype"],
                                                                      voucher_no=doc["name"])
        return httpx.Response(200, json={"data": {"I": bill, "N": note, "Stock Ledger Entry": [stock], "GL Entry": journal}[kind]})

    monkeypatch.setattr(httpx.Client, "send", send)
    return review_postings(ErpnextClient("https://fixture.invalid", "test", "test"), company="Fixture Tools",
                           invoice_type=bill["doctype"], invoice="I")


@pytest.mark.parametrize("sale", [True, False])
def test_stock_and_journal_agree(monkeypatch, sale):
    docs = documents(sale)
    result = review(monkeypatch, docs)
    assert result.status == "posting_match"
    assert result.stock_delta == (-3 if sale else 3)
    assert result.debit_usd_cents == result.credit_usd_cents == result.invoice_usd_cents == 3600
    docs[2]["actual_qty"] = 2
    docs[3][1]["credit"] = 1
    assert review(monkeypatch, docs).reason == "stock movement differs from voucher, journal differs from invoice"


@pytest.mark.parametrize("field,value", [
    ("company", "different"), ("is_cancelled", 1), ("voucher_detail_no", "other"), ("warehouse", "other"),
    ("voucher_no", "other"), ("posting_date", "2020-01-01"), ("actual_qty", True), ("stock_uom", "Box"),
])
def test_bad_stock_is_unknown(monkeypatch, field, value):
    docs = documents(True)
    docs[2][field] = value
    assert review(monkeypatch, docs).status == "unknown"


@pytest.mark.parametrize("field,value", [
    ("account_currency", "EUR"), ("party", "other"), ("party_type", "Customer"), ("debit", "0.0001"),
    ("voucher_type", "Sales Invoice"), ("account", "wrong"), ("name", "G2"), ("docstatus", 2),
])
def test_bad_journal_is_unknown(monkeypatch, field, value):
    docs = documents(False)
    docs[3][0][field] = value
    assert review(monkeypatch, docs).status == "unknown"


@pytest.mark.parametrize("sale", [True, False])
def test_unknown_offset_or_invalid_movement_date(monkeypatch, sale):
    docs = documents(sale)
    docs[3][1]["account"] = "Unexpected"
    assert review(monkeypatch, docs).status == "unknown"
    docs[3][1]["account"] = "Other"
    for day in (None, "2026-12-22", "not-a-date"):
        docs[1]["posting_date"] = docs[2]["posting_date"] = day
        assert review(monkeypatch, docs).status == "unknown"


def test_incomplete_and_changed_sources(monkeypatch):
    docs = documents(True)
    assert review(monkeypatch, docs, lambda: docs[3][1].update(modified="new")).status == "unknown"
    docs[3].pop()
    assert review(monkeypatch, docs).status == "unknown"


@pytest.mark.skipif(os.environ.get("NRERP_POSTINGS") != "1", reason="isolated ledger fixture required")
def test_live_postings():
    key, secret, purchase = json.loads(Path("/run/synthetic.json").read_text())
    client = ErpnextClient("http://127.0.0.1:8000", key, secret)
    for kind, name, amount, units in [("Sales Invoice", os.environ["NRERP_SALES_INVOICE"], 6800, -5),
                                      ("Purchase Invoice", purchase, 7200, 8)]:
        result = review_postings(client, company="Fixture Tools", invoice_type=kind, invoice=name)
        assert result.status == "posting_match", result.reason
        assert result.invoice_usd_cents == result.debit_usd_cents == result.credit_usd_cents == amount
        assert result.stock_delta == units
