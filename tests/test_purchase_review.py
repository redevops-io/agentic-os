import json
import os
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from agentic_os.integrations.erpnext import ErpnextClient
from agentic_os.integrations.google_app import GoogleDocsSheetsHttpClient, GoogleWorkspaceDocsAdapter
from agentic_os.integrations.purchase_review import review_purchase

ORG = "Fixture Tools"
TERMS = [
    [ORG, "Fixture Parts", "PART-42", "Nos", "USD", "2025-01-01", "2025-12-31", "original", "12.00"],
    [ORG, "Fixture Parts", "PART-42", "Nos", "USD", "2026-01-01", "2026-12-31", "amendment", "11.25"],
]


def sheets(rows):
    def request(method, url, headers, body=None):
        assert method == "GET" and body is None
        assert url == "https://sheets.googleapis.com/v4/spreadsheets/fixture/values/Rates%21A1%3AI100"
        assert headers["Authorization"] == "Bearer synthetic"
        return 200, {"values": rows, "range": "Rates!A1:I100"}

    resolver = Mock()
    resolver.resolve.return_value = {"access_token": "synthetic"}
    return GoogleWorkspaceDocsAdapter(
        resolver=resolver, credential_ref="fixture",
        client_factory=lambda token: GoogleDocsSheetsHttpClient(token, http_request=request),
    )


@pytest.fixture
def docs():
    records = {}
    for kind, name, qty in [("Purchase Order", "PO", 10), ("Purchase Receipt", "PR", 8), ("Purchase Invoice", "PI", 6)]:
        line = dict(name=name + "1", item_code="PART-42", qty=qty, uom="Nos", conversion_factor=1,
                    purchase_order="PO", purchase_order_item="PO1", purchase_receipt="PR", po_detail="PO1",
                    pr_detail="PR1", rate=12, net_rate=12, discount_amount=0, net_amount=12 * qty)
        records[name] = dict(doctype=kind, name=name, company=ORG, supplier="Fixture Parts", docstatus=1, is_return=0,
                             modified="2026-02-10", transaction_date="2026-01-01", posting_date="2026-02-02",
                             currency="USD", total_taxes_and_charges=0, discount_amount=0, items=[line])
    return records


def compare(monkeypatch, docs, terms=TERMS, change=None):
    calls = []

    def send(self, request, **kwargs):
        assert request.method == "GET"
        key = request.url.path.split("/")[-1]
        calls.append(key)
        if change and len(calls) == 4:
            change()
        return httpx.Response(200, json={"data": docs[key]})

    monkeypatch.setattr(httpx.Client, "send", send)
    return review_purchase(ErpnextClient("https://erp.invalid", "fixture", "fixture"), sheets(terms),
                           company=ORG, invoice="PI", sheet_id="fixture")


def check_amendment(review):
    assert review.status == "exception", review.reason
    assert review.reason == "invoice differs from agreement"
    assert review.agreement_revision == "amendment"
    assert (review.ordered, review.received, review.billed, review.price_variance_minor) == (10, 8, 6, 450)
    assert len(review.prov.evidence_refs) == 4
    assert review.prov.evidence_refs[-1].startswith("sheet:fixture:Rates!A1:I100#")


def test_amendment_and_partial_invoice(monkeypatch, docs):
    check_amendment(compare(monkeypatch, docs))
    rows = deepcopy(TERMS)
    rows[1][-1] = "12"
    assert compare(monkeypatch, docs, rows).status == "line_match"
    docs["PI"]["items"][0].update(qty=9, net_amount=108)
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


@pytest.mark.skipif(os.environ.get("NRERP_DISPOSABLE") != "1", reason="isolated synthetic site only")
def test_disposable_erpnext_with_fixture_sheet():
    key, secret, invoice = json.loads(Path("/run/synthetic.json").read_text())
    erp = ErpnextClient("http://127.0.0.1:8000", key, secret)
    check_amendment(review_purchase(erp, sheets(TERMS), company=ORG, invoice=invoice, sheet_id="fixture"))
    assert review_purchase(erp, sheets(TERMS), company="Other", invoice=invoice, sheet_id="fixture").status == "unknown"
