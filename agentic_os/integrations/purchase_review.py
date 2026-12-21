"""Read one submitted purchase line and its approved contract schedule.

Internal read model only. The caller supplies company-scoped ERP and Sheets
clients from the same authorized tenant, plus trusted document bindings.
No credential lookup, gateway registration, writes or payment decisions.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import ClassVar
from urllib.parse import quote, urlsplit

import httpx

from .business.contracts import BusinessObject, Provenance
from .erpnext import ErpnextClient
from .google_app import GoogleWorkspaceDocsAdapter
from .productivity import DocCapability


@dataclass(frozen=True)
class PurchaseReview(BusinessObject):
    KIND: ClassVar[str] = "supply.purchase_review.v1"
    status: str = "unknown"
    reason: str = ""
    currency: str = ""
    agreement_revision: str = ""
    ordered: int | None = None
    received: int | None = None
    billed: int | None = None
    price_variance_minor: int | None = None


class _Unsupported(ValueError):
    pass


def _require(condition, reason="incomplete or unsupported record"):
    if not condition:
        raise _Unsupported(reason)


def _number(value, scale=1):
    _require(type(value) in (int, Decimal, str) and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,9})?", str(value)))
    scaled = Decimal(value) * scale
    _require(scaled == int(scaled))
    return int(scaled)


def _read(client, erp, kind, name, company):
    _require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,140}", name))
    response = client.get(f"{erp.base_url.rstrip('/')}/api/resource/{quote(kind)}/{name}")
    _require(response.status_code == 200, "ERP read unavailable")
    row = json.loads(response.content, parse_float=Decimal)["data"]
    _require(row["doctype"] == kind and row["name"] == name and row["company"] == company
             and type(row["docstatus"]) is int and row["docstatus"] == 1 and row["modified"], "record scope or state mismatch")
    _require(len(row["items"]) == 1 and row["currency"] == "USD"
             and row.get("status") not in ("Closed", "On Hold", "Cancelled", "Return")
             and (kind == "Purchase Order" or row["is_return"] == 0) and not row.get("taxes")
             and _number(row["total_taxes_and_charges"]) == _number(row["discount_amount"]) == 0)
    return row


def _line(row):
    item = row["items"][0]
    qty = _number(item["qty"])
    rate = _number(item["rate"], 100)
    _require(item["name"] and item["item_code"] and item["uom"] and qty and rate
             and _number(item["conversion_factor"]) == 1 and _number(item["discount_amount"]) == 0
             and _number(item["net_rate"], 100) == rate
             and _number(item["net_amount"], 100) == rate * qty)
    return qty, rate


def _terms(sheets, sheet_id, company, supplier, item, on):
    rng = "Rates!A1:I100"
    read = sheets.execute(DocCapability.SHEET_READ.value, {"spreadsheet_id": sheet_id, "range": rng}, None)
    _require(read.ok and read.provider_object_id == f"sheet:{sheet_id}:{rng}" and read.data["range"] == rng,
             "agreement read unavailable")
    rows = read.data["values"]
    _require(0 < len(rows) < 100, "missing or truncated schedule")
    active = []
    versions = set()
    for row in rows:
        _require(isinstance(row, list) and len(row) == 9 and all(isinstance(v, str) and v for v in row))
        org, vendor, sku, unit, currency, start, end, version, price = row
        _require((org, vendor, sku, unit, currency) == (company, supplier, item["item_code"], item["uom"], "USD"),
                 "agreement scope mismatch")
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        _require(first <= last and version not in versions and _number(price, 100) > 0)
        versions.add(version)
        if first <= on <= last:
            active.append((version, _number(price, 100)))
    _require(len(active) == 1, "missing or conflicting effective agreement")
    digest = hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()
    version, price = active[0]
    return version, price, f"{read.provider_object_id}#{digest}"


def review_purchase(erp: ErpnextClient, sheets: GoogleWorkspaceDocsAdapter, *,
                    company: str, invoice: str, sheet_id: str) -> PurchaseReview:
    """Compare the invoice line to linked receipts, PO and posting-date terms.

    Require repeatable observations. Quantity coverage concerns this invoice
    only, not cumulative payments or previously billed quantities.
    """
    try:
        url = urlsplit(erp.base_url)
        _require(url.hostname and not url.username and not url.password and not url.query and not url.fragment
                 and (url.scheme == "https" or (url.scheme == "http" and url.hostname == "127.0.0.1")))
        _require(company and re.fullmatch(r"[A-Za-z0-9_-]+", sheet_id))
        with httpx.Client(headers=erp._headers(), timeout=erp.timeout, trust_env=False, follow_redirects=False) as client:
            bill = _read(client, erp, "Purchase Invoice", invoice, company)
            item = bill["items"][0]
            order = _read(client, erp, "Purchase Order", item["purchase_order"], company)
            receipt = _read(client, erp, "Purchase Receipt", item["purchase_receipt"], company)
            po, pr = order["items"][0], receipt["items"][0]
            _require(bill["supplier"] and bill["supplier"] == order["supplier"] == receipt["supplier"]
                     and po["name"] == item["po_detail"] == pr["purchase_order_item"]
                     and pr["purchase_order"] == order["name"] and pr["name"] == item["pr_detail"]
                     and all(item[k] == po[k] == pr[k] for k in ("item_code", "uom")), "line identity mismatch")
            posted = date.fromisoformat(bill["posting_date"])
            _require(date.fromisoformat(order["transaction_date"]) <= date.fromisoformat(receipt["posting_date"]) <= posted)
            ordered, po_rate = _line(order)
            received, receipt_rate = _line(receipt)
            billed, charged = _line(bill)
            _require(receipt_rate == po_rate and received <= ordered and not pr.get("rejected_qty")
                     and not pr.get("returned_qty"), "conflicting receipt")
            terms = _terms(sheets, sheet_id, company, bill["supplier"], item, posted)
            records = (bill, order, receipt)
            for row in records:
                _require(row == _read(client, erp, row["doctype"], row["name"], company), "ERP changed during review")
            _require(terms == _terms(sheets, sheet_id, company, bill["supplier"], item, posted),
                     "agreement changed during review")
        version, expected, reference = terms
        refs = tuple(f"erpnext:{r['doctype']}:{r['name']}:{r['items'][0]['name']}@{r['modified']}" for r in records)
        reasons = []
        if billed > received:
            reasons.append("quantity exceeds receipt")
        if charged != po_rate:
            reasons.append("invoice differs from order")
        if charged != expected:
            reasons.append("invoice differs from agreement")
        return PurchaseReview(Provenance("erpnext", invoice, (*refs, reference)),
                              "exception" if reasons else "line_match", ", ".join(reasons), "USD", version,
                              ordered, received, billed, billed * (charged - expected))
    except _Unsupported as exc:
        return PurchaseReview(Provenance("erpnext"), reason=str(exc))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return PurchaseReview(Provenance("erpnext"), reason="unavailable or malformed source")
