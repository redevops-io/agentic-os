"""A stateful in-memory stand-in for the slice of ERPNext/Frappe the payout workflow touches (TEST DOUBLE).

It models the Frappe REST shape (``/api/resource/{doctype}[/{name}]``, ``{"data": ...}`` envelope, JSON ``filters`` /
``fields`` / ``limit_page_length`` query parameters, ``docstatus`` 0/1/2) and the validations that matter to money:
a Journal Entry cannot be submitted unbalanced, a Receivable account row needs a party, and a submitted debit
referencing a Sales Invoice raises that invoice's outstanding. It is written from the documented REST behaviour and
the shapes ``apps/books/core.py`` already uses; it has NEVER been compared with a real ERPNext, so passing against it
is fixture evidence only. Two faces: :meth:`transport` (the ``HttpIntegrationProvider`` seam) and :meth:`httpx`
(a shim for the ``httpx`` module that ``books.core`` calls).
"""
from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

BASE_URL = "http://erp.fake"
COMPANY = "Synthetic Co"

ACCOUNTS = {
    "Bank - SYN": {"root_type": "Asset", "account_type": "Bank"},
    "Stripe Clearing - SYN": {"root_type": "Asset", "account_type": ""},
    "Payment Processing Fees - SYN": {"root_type": "Expense", "account_type": "Expense Account"},
    "Debtors - SYN": {"root_type": "Asset", "account_type": "Receivable"},
    "Disputed Funds Held - SYN": {"root_type": "Asset", "account_type": ""},
    "Processor Adjustments Suspense - SYN": {"root_type": "Liability", "account_type": ""},
    "Sales - SYN": {"root_type": "Income", "account_type": "Income Account"},
}
ROLE_ACCOUNTS = {
    "bank": "Bank - SYN", "processor_clearing": "Stripe Clearing - SYN", "processor_fees": "Payment Processing Fees - SYN",
    "refund_settlement": "Debtors - SYN", "dispute_hold": "Disputed Funds Held - SYN",
    "adjustment": "Processor Adjustments Suspense - SYN",
}


def _d(v: Any) -> Decimal:
    return Decimal(str(v or 0))


class _Resp:
    def __init__(self, status: int, payload: Any):
        self.status_code, self._p = status, payload

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeFrappe:
    def __init__(self):
        self.accounts = {n: {"name": n, "company": COMPANY, "is_group": 0, **a} for n, a in ACCOUNTS.items()}
        self.docs: dict[str, dict[str, dict]] = {
            "Sales Invoice": {}, "Payment Entry": {}, "Bank Transaction": {}, "Journal Entry": {}}
        self.requests: list[tuple[str, str]] = []        # (method, doctype[/name]) log
        self.fail_submit = False                         # submit answers 500 (the draft stays)
        self.drop_row_on_submit = False                  # silent corruption: a submitted entry loses its last row
        self.reject_credentials = False
        self._seq = 0

    # ── seeding (called by the harness; not part of the REST surface) ──
    def add_invoice(self, name, customer, total_minor, outstanding_minor, currency="USD", is_return=False, against=""):
        out = Decimal(outstanding_minor) / 100
        self.docs["Sales Invoice"][name] = {
            "name": name, "customer": customer, "grand_total": float(Decimal(total_minor) / 100),
            "outstanding_amount": float(out), "currency": currency, "docstatus": 1, "is_return": int(is_return),
            "return_against": against, "company": COMPANY, "status": self._si_status(out)}

    @staticmethod
    def _si_status(out: Decimal) -> str:
        return "Paid" if out == 0 else ("Unpaid" if out > 0 else "Credit Note Issued")

    def add_payment(self, name, party, invoice, amount_minor):
        self.docs["Payment Entry"][name] = {"name": name, "party": party, "paid_amount": float(Decimal(amount_minor) / 100),
                                            "docstatus": 1, "references": [
                                                {"reference_doctype": "Sales Invoice", "reference_name": invoice,
                                                 "allocated_amount": float(Decimal(amount_minor) / 100), "parent": name}]}

    def add_bank_transaction(self, name, payout, amount_minor, currency="USD"):
        self.docs["Bank Transaction"][name] = {"name": name, "reference_number": payout, "currency": currency,
                                               "deposit": float(Decimal(amount_minor) / 100), "withdrawal": 0,
                                               "status": "Unreconciled", "docstatus": 1}

    # ── faces ──
    def transport(self, method, url, headers, body):
        return self._handle(method, url, headers or {}, body)

    def httpx(self):
        fake = self

        class _Client:
            def __init__(self, timeout=None):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, headers=None, params=None):
                return _Resp(*fake._handle("GET", url, headers or {}, None, params))

            def post(self, url, headers=None, json=None):
                return _Resp(*fake._handle("POST", url, headers or {}, json))

            def put(self, url, headers=None, json=None):
                return _Resp(*fake._handle("PUT", url, headers or {}, json))

        class _Httpx:
            Client = _Client

            @staticmethod
            def get(url, headers=None, timeout=None, params=None):
                return _Resp(*fake._handle("GET", url, headers or {}, None, params))

        return _Httpx

    # ── REST ──
    def _handle(self, method, url, headers, body, params=None):
        if self.reject_credentials or not str(headers.get("Authorization", "")).startswith("token "):
            return 401, {}
        sp = urlsplit(url)
        path = unquote(sp.path)
        q = {k: v[0] for k, v in parse_qs(sp.query).items()}
        q.update(params or {})
        if path.endswith("/api/method/frappe.auth.get_logged_user"):
            return 200, {"message": "svc@synthetic"}
        m = re.match(r"^/api/resource/([^/]+)(?:/(.+))?$", path)
        if not m:
            return 200, {}                                             # health ping on the base URL
        doctype, name = m.group(1), m.group(2)
        self.requests.append((method, f"{doctype}/{name}" if name else doctype))
        if doctype == "Account":
            return 200, {"data": self._list(self.accounts, q)}
        if doctype == "Payment Entry Reference" and q.get("parent") == "Payment Entry":
            rows = [r for pe in self.docs["Payment Entry"].values() for r in pe["references"]]
            return 200, {"data": self._list({str(i): r for i, r in enumerate(rows)}, q)}
        table = self.docs.get(doctype)
        if table is None:
            return 404, {}
        if method == "GET":
            if name:
                return (200, {"data": table[name]}) if name in table else (404, {})
            return 200, {"data": self._list(table, q)}
        if doctype != "Journal Entry":
            return 403, {}
        if method == "POST":
            return self._create_je(body or {})
        if method == "PUT" and name in table:
            return self._put_je(table[name], body or {})
        return 404, {}

    def _list(self, table, q):
        flt = json.loads(q.get("filters") or "[]")
        fields = json.loads(q["fields"]) if q.get("fields") else ["name"]
        out = []
        for row in table.values():
            if all(self._match(row, f) for f in flt):
                out.append({k: row.get(k) for k in fields})
        limit = int(q.get("limit_page_length") or 20)
        return out if limit == 0 else out[:limit]

    @staticmethod
    def _match(row, f):
        field, op, want = f[-3], f[-2], f[-1]
        got = row.get(field)
        if op == "=":
            return got == want
        if op == "!=":
            return got != want
        if op == "like":
            pat = "^" + re.escape(str(want)).replace("%", ".*") + "$"
            return re.match(pat, str(got or ""), re.S) is not None
        return False

    def _create_je(self, doc):
        if not doc.get("accounts"):
            return 417, {"exc": "accounts required"}
        for r in doc["accounts"]:
            if r.get("account") not in self.accounts:
                return 417, {"exc": f"Account {r.get('account')} not found"}
        self._seq += 1
        name = f"ACC-JV-2026-{self._seq:05d}"
        je = {**doc, "name": name, "docstatus": 0, "company": doc.get("company", COMPANY)}
        je["accounts"] = [dict(r) for r in doc["accounts"]]
        self.docs["Journal Entry"][name] = je
        return 200, {"data": je}

    def _put_je(self, je, body):
        ds = body.get("docstatus")
        if ds == 1:
            if self.fail_submit:
                return 500, {}
            problem = self._validate_submit(je)
            if problem:
                return 417, {"exc": problem}
            je["docstatus"] = 1
            for r in je["accounts"]:
                if r.get("reference_type") == "Sales Invoice":     # a debit on the customer's receivable reopens
                    inv = self.docs["Sales Invoice"][r["reference_name"]]
                    out = _d(inv["outstanding_amount"]) + _d(r.get("debit_in_account_currency")) - _d(r.get("credit_in_account_currency"))
                    inv["outstanding_amount"] = float(out)
                    inv["status"] = self._si_status(out)
            if self.drop_row_on_submit:
                je["accounts"] = je["accounts"][:-1]
            return 200, {"data": je}
        if ds == 2:
            if je["docstatus"] == 1:                                  # cancelling reverses the ledger effect
                for r in je["accounts"]:
                    if r.get("reference_type") == "Sales Invoice":
                        inv = self.docs["Sales Invoice"][r["reference_name"]]
                        out = _d(inv["outstanding_amount"]) - _d(r.get("debit_in_account_currency")) + _d(r.get("credit_in_account_currency"))
                        inv["outstanding_amount"], inv["status"] = float(out), self._si_status(out)
            je["docstatus"] = 2
            return 200, {"data": je}
        return 417, {"exc": "unsupported update"}

    def _validate_submit(self, je):
        debit = sum(_d(r.get("debit_in_account_currency")) for r in je["accounts"])
        credit = sum(_d(r.get("credit_in_account_currency")) for r in je["accounts"])
        if abs(debit - credit) >= Decimal("0.005"):
            return f"Total Debit must be equal to Total Credit. The difference is {debit - credit}"
        for r in je["accounts"]:
            acct = self.accounts[r["account"]]
            if acct["account_type"] == "Receivable":
                if not (r.get("party_type") and r.get("party")):
                    return f"Row: Party Type and Party is required for Receivable account {r['account']}"
                if r.get("reference_type") == "Sales Invoice":
                    inv = self.docs["Sales Invoice"].get(r.get("reference_name"))
                    if inv is None or inv["customer"] != r["party"]:
                        return "Reference Sales Invoice not found for this party"
        return ""
