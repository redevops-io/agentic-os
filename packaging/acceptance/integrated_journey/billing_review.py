"""Read-only cross-check of the sample suite's expected Lago bills and submitted ERPNext invoices."""
import json
import re
from collections import Counter
from decimal import Decimal
from urllib.parse import quote


def check_origins(manifest):
    tenant = manifest.get("tenant") or {}
    if tenant.get("synthetic") is not True or tenant.get("currency") != "USD":
        raise ValueError("expected synthetic USD tenant")
    for cfg in manifest["apps"].values():
        if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[1-9][0-9]{0,4}", cfg["base_url"]):
            raise ValueError("expected local suite origin")


def review_billing(clients, tenants, dataset):
    billing = clients["lago"]
    erp = clients["erpnext"]
    books = tenants["erpnext"]
    billed = tenants["lago"]
    counts = Counter()
    seen = set()
    for account in dataset["accounts"]:
        expected = [row for row in account.get("invoices", []) if row.get("lago")]
        if account.get('lead_only'):
            continue
        key = account["key"]
        ext = billed["customer_external_ids"][key]
        if ext != "suite-" + key:
            raise ValueError("unexpected billing customer")
        page = billing.ok("/api/v1/invoices", {"external_customer_id": ext, "per_page": 100})
        rows = page["invoices"]
        if page["meta"]["total_count"] != len(rows) or len({r["lago_id"] for r in rows}) != len(rows):
            raise ValueError("incomplete or duplicated billing page")
        if len(rows) > len(expected):
            counts["additional_bills"] += len(rows) - len(expected)
        for row in expected:
            ref = row["ref"]
            if ref in seen:
                raise ValueError("ambiguous sample reference")
            seen.add(ref)
            matches = [r for r in rows if any(item["key"] == "suite_ref" and item["value"] == ref
                                             for item in r.get("metadata", []))]
            if len(matches) != 1:
                counts["duplicate" if matches else "missing"] += 1
                continue
            lid = matches[0]["lago_id"]
            name = books["sales_invoice_ids"][ref]
            bill = billing.ok("/api/v1/invoices/" + quote(lid, safe=""))["invoice"]
            filters = [["company", "=", books["company"]], ["customer", "=", books["customers"][key]],
                       ["remarks", "=", ref + " " + account["name"]], ["docstatus", "=", 1]]
            submitted = erp.ok("/api/resource/Sales%20Invoice", {"filters": json.dumps(filters),
                               "fields": '["name"]', "limit_page_length": 2})["data"]
            if len(submitted) != 1 or submitted[0]["name"] != name:
                counts["identity_review"] += 1
                continue
            invoice = erp.ok("/api/resource/Sales%20Invoice/" + quote(name, safe=""))["data"]
            if (bill["lago_id"] != lid or billed["invoice_ids"][ref] != lid
                    or bill["customer"]["external_id"] != ext
                    or [item["value"] for item in bill["metadata"] if item["key"] == "suite_ref"] != [ref]
                    or invoice["name"] != name or invoice["company"] != books["company"]
                    or invoice["customer"] != books["customers"][key] or type(invoice["docstatus"]) is not int
                    or invoice["docstatus"] != 1
                    or invoice["remarks"] != ref + " " + account["name"]):
                counts["identity_review"] += 1
                continue
            expected_cents = sum(Decimal(str(i["qty"])) * Decimal(str(i["rate"])) * 100 for i in row["lines"])
            if (expected_cents <= 0 or type(bill["total_amount_cents"]) is not int
                    or bill["currency"] != invoice["currency"] or invoice["currency"] != "USD"
                    or expected_cents != bill["total_amount_cents"]
                    or expected_cents != Decimal(str(invoice["grand_total"])) * 100):
                counts["amount_review"] += 1
            elif bill["status"] != "finalized" or bill["payment_status"] not in ("pending", "succeeded"):
                counts["status_review"] += 1
            elif (row.get("payment") or bill["payment_status"] != "pending"
                  or Decimal(str(invoice["outstanding_amount"])) * 100 != expected_cents):
                counts["collection_review"] += 1
            else:
                counts["matched"] += 1
    if not seen:
        raise ValueError("no expected billing records")
    return dict(counts)
