"""Read-only review of visible ERPNext inventory and journal postings.

Requires an already authorized, company-scoped reporting client. Supports
one stock line, a separate movement voucher and a two-entry USD invoice
journal. No claim about stock balance, collection or payment clearance.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import ClassVar
from urllib.parse import quote, urlsplit

import httpx

from .business.contracts import BusinessObject, Provenance
from .erpnext import ErpnextClient
from .purchase_review import _line, _number, _read, _require, _Unsupported


@dataclass(frozen=True)
class PostingReview(BusinessObject):
    KIND: ClassVar[str] = "finance.posting_review.v1"
    status: str = "unknown"
    reason: str = ""
    invoice_type: str = ""
    invoice_ref: str = ""
    movement_ref: str = ""
    invoice_usd_cents: int | None = None
    stock_delta: int | None = None
    debit_usd_cents: int | None = None
    credit_usd_cents: int | None = None


def _entries(client, erp, doc, ledger, fields, count):
    scope = dict(company=doc["company"], voucher_type=doc["doctype"], voucher_no=doc["name"])
    columns = ["name", "modified", "docstatus", "is_cancelled", "posting_date", *scope, *fields]
    response = client.get(f"{erp.base_url.rstrip('/')}/api/resource/{quote(ledger)}",
                          params={"fields": json.dumps(columns), "filters": json.dumps(scope),
                                  "order_by": "name asc", "limit_page_length": count + 1})
    _require(response.status_code == 200, "ledger unavailable")
    rows = json.loads(response.content, parse_float=Decimal)["data"]
    _require(isinstance(rows, list) and len(rows) == count, "missing or unsupported posting count")
    for row in rows:
        _require(all(k in row for k in columns) and all(row[k] == v for k, v in scope.items())
                 and row["name"] and row["modified"] and row["posting_date"] == doc["posting_date"]
                 and _number(row["docstatus"]) == 1 and _number(row["is_cancelled"]) == 0,
                 "posting scope or state mismatch")
    _require(len({r["name"] for r in rows}) == count, "duplicate posting")
    return rows


def review_postings(erp: ErpnextClient, *, company: str, invoice_type: str, invoice: str) -> PostingReview:
    """Compare successive reads of the invoice, its movement and their visible postings."""
    try:
        url = urlsplit(erp.base_url)
        _require(url.hostname and not url.username and not url.password and not url.query and not url.fragment
                 and (url.scheme == "https" or (url.scheme == "http" and url.hostname == "127.0.0.1")))
        _require(isinstance(company, str) and company.strip() and invoice_type in ("Sales Invoice", "Purchase Invoice"))
        sale = invoice_type == "Sales Invoice"
        movement, ref, detail, party = (("Delivery Note", "delivery_note", "dn_detail", "Customer") if sale
                                        else ("Purchase Receipt", "purchase_receipt", "pr_detail", "Supplier"))

        def snapshot(client):
            bill = _read(client, erp, invoice_type, invoice, company)
            note = _read(client, erp, movement, bill["items"][0][ref], company)
            stock = _entries(client, erp, note, "Stock Ledger Entry",
                             ["voucher_detail_no", "warehouse", "item_code", "stock_uom", "actual_qty"], 1)[0]
            journal = _entries(client, erp, bill, "GL Entry",
                               ["account", "account_currency", "party_type", "party", "debit", "credit"], 2)
            return bill, note, stock, journal

        with httpx.Client(headers=erp._headers(), timeout=erp.timeout, trust_env=False, follow_redirects=False) as client:
            first = snapshot(client)
            _require(first == snapshot(client), "source changed")
        bill, note, stock, journal = first
        line, moved = bill["items"][0], note["items"][0]
        moved_on = date.fromisoformat(note["posting_date"])
        billed_on = date.fromisoformat(bill["posting_date"])
        _require(moved_on <= billed_on and moved_on.isoformat() == note["posting_date"]
                 and billed_on.isoformat() == bill["posting_date"], "unsupported posting dates")
        qty, price = _line(bill)
        units, _ = _line(note)
        amount = qty * price
        _require(bill["status"] in ("Paid", "Unpaid", "Overdue", "Partly Paid")
                 and note["status"] in ("Completed", "To Bill", "Partially Billed" if sale else "Partly Billed")
                 and _number(bill["update_stock"]) == 0 and _number(moved["returned_qty"]) == 0
                 and not moved.get("rejected_qty") and _number(bill["conversion_rate"]) == 1
                 and _number(bill["grand_total"], 100) == _number(bill["base_grand_total"], 100) == amount
                 and _number(bill["write_off_amount"], 100) == 0 and _number(bill["rounded_total"], 100) in (0, amount), "unsupported document state or totals")
        _require(bill[party.lower()] and bill[party.lower()] == note[party.lower()]
                 and line[detail] == moved["name"] == stock["voucher_detail_no"]
                 and line["item_code"] == moved["item_code"] == stock["item_code"]
                 and line["uom"] == moved["uom"] == stock["stock_uom"]
                 and stock["warehouse"] and stock["warehouse"] == moved["warehouse"], "movement identity mismatch")
        _require(type(stock["actual_qty"]) in (str, int, Decimal))
        raw = str(stock["actual_qty"])
        delta = -_number(raw[1:]) if raw.startswith("-") else _number(raw)
        account = bill["debit_to" if sale else "credit_to"]
        offset = line["income_account" if sale else "expense_account"]
        _require(account and offset and account != offset and {r["account"] for r in journal} == {account, offset}
                 and all(r["account"] and r["account_currency"] == "USD" for r in journal), "unsupported accounts")
        counter = [r for r in journal if r["account"] == account and r["party_type"] == party
                   and r["party"] == bill[party.lower()]]
        _require(len(counter) == 1 and all(not r["party"] and not r["party_type"] for r in journal if r["account"] != account),
                 "unsupported counterparty posting")
        debit, credit = (sum(_number(r[k], 100) for r in journal) for k in ("debit", "credit"))
        issues = []
        if delta != (-units if sale else units):
            issues.append("stock movement differs from voucher")
        if qty > units:
            issues.append("invoice exceeds movement")
        if (debit != credit or debit != amount or _number(counter[0]["debit" if sale else "credit"], 100) != amount
                or _number(counter[0]["credit" if sale else "debit"], 100) != 0):
            issues.append("journal differs from invoice")
        refs = tuple(f"erpnext:{kind}:{row['name']}@{row['modified']}" for kind, row in
                     [(invoice_type, bill), (movement, note), ("Stock Ledger Entry", stock),
                      ("GL Entry", journal[0]), ("GL Entry", journal[1])])
        return PostingReview(Provenance("erpnext", invoice, refs), "exception" if issues else "posting_match",
                             ", ".join(issues), invoice_type, invoice, note["name"], amount, delta, debit, credit)
    except _Unsupported as exc:
        return PostingReview(Provenance("erpnext"), reason=str(exc))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return PostingReview(Provenance("erpnext"), reason="unavailable or malformed source")
