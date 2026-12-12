"""SYNTHETIC, fixture-grade simulation of Xero's identity server and Accounting API, and the parity harness for the
accounting-backend contract (agentic_os.integration.accounting_contract).

It lives in the package (like ``accounting_reference``) because ``xero.parity_backend()`` builds on it. It is written from
Xero's public OpenAPI spec and developer documentation and is NOT a recording of any organisation: it enforces the protocol
rules the provider must honour (refresh-token ROTATION, Basic client auth, Bearer + ``xero-tenant-id`` on API calls,
``Idempotency-Key`` replay, 429 + ``Retry-After``, balanced journals) and proves nothing about live behaviour. Like the real
API (per its spec) it HONOURS ``IsReconciled`` on create, so a test can prove the connector never sends it.
``human_reconcile()`` stands for a person pressing OK on Xero's reconcile screen: the API itself has no such call.
"""
from __future__ import annotations

import base64
import copy
import json
import re
import urllib.parse
import uuid
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import xero_core as xc

NS = uuid.UUID("11111111-2222-3333-4444-555555555555")
TENANT = "7c9d5b56-0c2e-4f6a-9d11-0a0a0a0a0a01"          # synthetic
BANK_ACCT_ID = "b0b0b0b0-0000-4000-8000-000000000001"
_COLL = {"Invoices": "InvoiceID", "Payments": "PaymentID", "BankTransactions": "BankTransactionID", "Accounts": "AccountID",
         "CreditNotes": "CreditNoteID", "ManualJournals": "ManualJournalID"}


def _gid(*parts: Any) -> str:
    return str(uuid.uuid5(NS, "|".join(str(p) for p in parts)))


def _msdate(iso: str) -> str:
    import datetime
    d = datetime.datetime.fromisoformat(iso).replace(tzinfo=datetime.timezone.utc)
    return f"/Date({int(d.timestamp() * 1000)}+0000)/"


class FakeXero:
    def __init__(self, *, tenant: str = TENANT, client_id: str = "FIXTURE-CLIENT-ID", client_secret: str = "FIXTURE-CLIENT-SECRET",
                 refresh_token: str = "FIXTURE-REFRESH-TOKEN-0"):
        self.tenant, self.client_id, self.client_secret = tenant, client_id, client_secret
        self.valid_refresh = refresh_token
        self.valid_access: set = set()
        self.refresh_count = 0
        self.data: Dict[str, Dict[str, dict]] = {k: {} for k in _COLL}
        self.accounts_seed()
        self.idem: Dict[str, Tuple[int, Any]] = {}
        self.calls: List[Tuple[str, str, Dict[str, str], Optional[bytes]]] = []
        self.puts: List[Tuple[str, dict]] = []
        self.drop_writes = False
        self.timeout_after_commit = 0
        self.script: List[Tuple[int, Dict[str, str]]] = []      # forced (status, headers) for the next API calls
        self.min_remaining = 59
        self.day_remaining = 4999
        self._n = 0

    # ── chart of accounts (codes the tests use) ─────────────────────────────────────────────────────────
    def accounts_seed(self) -> None:
        def acct(code: str, name: str, typ: str, cls: str, *, system: str = "", status: str = "ACTIVE", aid: str = "") -> None:
            i = aid or _gid("acct", code)
            self.data["Accounts"][i] = {"AccountID": i, "Code": code, "Name": name, "Type": typ, "Class": cls, "Status": status,
                                        "SystemAccount": system, "EnablePaymentsToAccount": typ == "BANK",
                                        "CurrencyCode": "USD" if typ == "BANK" else None, "UpdatedDateUTC": "/Date(1700000000000+0000)/"}
        acct("090", "Business Bank Account", "BANK", "ASSET", aid=BANK_ACCT_ID)
        acct("610", "Processor Clearing", "CURRENT", "ASSET")
        acct("404", "Processor Fees", "EXPENSE", "EXPENSE")
        acct("611", "Customer Refund Settlement", "CURRENT", "ASSET")
        acct("612", "Processor Dispute Hold", "CURRENT", "ASSET")
        acct("613", "Processor Adjustment Suspense", "CURRLIAB", "LIABILITY")
        acct("200", "Sales", "REVENUE", "REVENUE")
        acct("800", "Accounts Receivable", "CURRENT", "ASSET", system="DEBTORS")
        acct("999", "Closed", "CURRENT", "ASSET", status="ARCHIVED")
        acct("091", "Second Bank", "BANK", "ASSET")

    # ── token endpoint, connections ─────────────────────────────────────────────────────────────────────
    def token(self, url: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Any]:
        self.calls.append(("POST", url, dict(headers), body))
        want = "Basic " + base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        if headers.get("Authorization") != want:
            return 401, {"error": "invalid_client"}
        form = dict(urllib.parse.parse_qsl(body.decode()))
        if form.get("grant_type") == "authorization_code":
            if form.get("code") != "CODE-1":
                return 400, {"error": "invalid_grant"}
        elif form.get("grant_type") != "refresh_token" or form.get("refresh_token") != self.valid_refresh:
            return 400, {"error": "invalid_grant"}
        self.refresh_count += 1
        self.valid_refresh = f"FIXTURE-REFRESH-TOKEN-{self.refresh_count}"                       # ROTATION
        access = f"FIXTURE-ACCESS-TOKEN-{self.refresh_count}"
        self.valid_access.add(access)
        return 200, {"id_token": "FIXTURE-ID-TOKEN", "access_token": access, "refresh_token": self.valid_refresh, "expires_in": 1800,
                     "token_type": "Bearer", "scope": "offline_access accounting.banktransactions"}

    def _hdrs(self, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
        h = {"x-minlimit-remaining": str(self.min_remaining), "x-daylimit-remaining": str(self.day_remaining),
             "x-appminlimit-remaining": "9999", "content-type": "application/json"}
        h.update({k.lower(): v for k, v in (extra or {}).items()})
        return h

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Mapping[str, str], Any]:
        self.calls.append((method, url, dict(headers), body))
        if self.script:
            st, hh = self.script.pop(0)
            if st != 200:
                return st, self._hdrs(hh), {"Type": None, "Title": "scripted", "Detail": "scripted"}
        tok = headers.get("Authorization", "")
        if not tok.startswith("Bearer ") or tok[7:] not in self.valid_access:
            return 401, self._hdrs(), {"Title": "Unauthorized", "Detail": "AuthenticationUnsuccessful"}
        if url == xc.CONNECTIONS_URL:
            return 200, self._hdrs(), [{"id": "c1", "tenantId": self.tenant, "tenantType": "ORGANISATION", "tenantName": "Synthetic Demo Co",
                                         "createdDateUtc": "2026-01-01T00:00:00"}]
        assert url.startswith(xc.API_BASE + "/"), url
        if headers.get("xero-tenant-id") != self.tenant:
            return 403, self._hdrs(), {"Title": "Forbidden", "Detail": "AuthenticationUnsuccessful"}
        sp = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(sp.query))
        parts = sp.path[len("/api.xro/2.0/"):].split("/")
        coll = parts[0]
        if coll not in _COLL:
            return 404, self._hdrs(), {}
        if method == "GET" and len(parts) == 2:
            row = self.data[coll].get(parts[1].lower())
            return (200, self._hdrs(), {coll: [copy.deepcopy(row)]}) if row else (404, self._hdrs(), {"Message": "not found"})
        if method == "GET":
            return 200, self._hdrs(), {coll: self._page(coll, q)}
        if method == "PUT":
            return self._put(coll, headers.get("Idempotency-Key", ""), body or b"")
        return 405, self._hdrs(), {}

    # ── list / where / paging ───────────────────────────────────────────────────────────────────────────
    def _page(self, coll: str, q: Mapping[str, str]) -> List[dict]:
        rows = list(self.data[coll].values())
        for cond in (q["where"].split(" AND ") if q.get("where") else []):
            m = re.fullmatch(r"([\w.]+)(==|!=|>=|<=|>|<)(.+)", cond)
            assert m, f"unparseable condition {cond!r}"
            field, op, raw = m.groups()
            want = self._lit(raw)
            rows = [r for r in rows if self._test(self._get(r, field), op, want)]
        if "page" in q:
            size, pg = int(q.get("pageSize", 100)), int(q["page"])
            rows = rows[(pg - 1) * size: pg * size]
        return copy.deepcopy(rows)

    @staticmethod
    def _lit(raw: str) -> Any:
        if raw.startswith('"') and raw.endswith('"'):
            return raw[1:-1]
        if raw in ("true", "false"):
            return raw == "true"
        m = re.fullmatch(r'Guid\("([^"]+)"\)', raw)
        if m:
            return m.group(1).lower()
        m = re.fullmatch(r"DateTime\((\d+),(\d+),(\d+)\)", raw)
        if m:
            return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        return Decimal(raw)

    @staticmethod
    def _get(row: Mapping[str, Any], field: str) -> Any:
        cur: Any = row
        for part in field.split("."):
            cur = cur.get(part) if isinstance(cur, Mapping) else None
        if field == "Date" and isinstance(row, Mapping):
            return row.get("DateString", "")[:10] or None
        return cur.lower() if isinstance(cur, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", cur) else cur

    @staticmethod
    def _test(have: Any, op: str, want: Any) -> bool:
        if have is None:
            return False
        if isinstance(want, Decimal):
            have = Decimal(str(have))
        return {"==": have == want, "!=": have != want, ">=": have >= want, "<=": have <= want, ">": have > want, "<": have < want}[op]

    # ── writes ──────────────────────────────────────────────────────────────────────────────────────────
    def _err(self, msg: str) -> Tuple[int, Mapping[str, str], Any]:
        return 400, self._hdrs(), {"ErrorNumber": 10, "Type": "ValidationException", "Message": "A validation exception occurred",
                                   "Elements": [{"ValidationErrors": [{"Message": msg}]}]}

    def _put(self, coll: str, key: str, body: bytes) -> Tuple[int, Mapping[str, str], Any]:
        if not key:
            return self._err("Idempotency-Key missing (test rule: every write here carries one)")
        if key in self.idem:
            st, resp = self.idem[key]
            return st, self._hdrs(), copy.deepcopy(resp)                         # replay of the original answer
        obj = json.loads(body.decode(), parse_float=Decimal)[coll][0]
        self.puts.append((coll, obj))
        try:
            stored = getattr(self, f"_make_{coll}")(obj)
        except ValueError as e:
            return self._err(str(e))
        resp: Any = {"Id": _gid("resp", key), "Status": "OK", "ProviderName": "Synthetic", coll: [copy.deepcopy(stored)]}
        if not self.drop_writes:
            self.data[coll][stored[_COLL[coll]]] = stored
            self.idem[key] = (200, resp)
            if coll == "Payments":
                self._apply_payment(stored)
        if self.timeout_after_commit > 0:
            self.timeout_after_commit -= 1
            raise TimeoutError("read timed out after the server committed")
        return 200, self._hdrs(), resp

    def _new_id(self, kind: str) -> str:
        self._n += 1
        return _gid(kind, self._n)

    def _dates(self, obj: Mapping[str, Any]) -> Dict[str, str]:
        d = str(obj.get("Date") or "2026-03-10")[:10]
        return {"Date": _msdate(d), "DateString": d + "T00:00:00"}

    def _account(self, ref: Mapping[str, Any]) -> dict:
        for a in self.data["Accounts"].values():
            if (ref.get("AccountID") and a["AccountID"] == str(ref["AccountID"]).lower()) or (ref.get("Code") and a["Code"] == ref["Code"]):
                return a
        raise ValueError("Account could not be found")

    def _make_BankTransactions(self, o: Mapping[str, Any]) -> dict:
        if o.get("Type") not in ("RECEIVE", "SPEND"):
            raise ValueError("Type is required")
        bank = self._account(o.get("BankAccount") or {})
        if bank["Type"] != "BANK":
            raise ValueError("BankAccount must be a bank account")
        items, total = [], Decimal("0")
        for it in o.get("LineItems") or []:
            acct = next((a for a in self.data["Accounts"].values() if a["Code"] == it.get("AccountCode")), None)
            if acct is None or acct["Status"] != "ACTIVE":
                raise ValueError(f"Account code '{it.get('AccountCode')}' is not a valid code")
            if acct["SystemAccount"]:
                raise ValueError("Account is a system account and cannot be used on a bank transaction")
            amt = (Decimal(str(it["UnitAmount"])) * Decimal(str(it.get("Quantity", 1)))).quantize(Decimal("0.01"))
            total += amt
            items.append({"Description": it.get("Description", ""), "UnitAmount": it["UnitAmount"], "Quantity": it.get("Quantity", 1),
                          "AccountCode": it["AccountCode"], "TaxType": it.get("TaxType", "NONE"), "LineAmount": amt, "TaxAmount": Decimal("0.00")})
        if total <= 0:
            raise ValueError("The total of a bank transaction must be greater than zero")
        i = self._new_id("bt")
        return {"BankTransactionID": i, "Type": o["Type"], "Status": o.get("Status", "AUTHORISED"), "IsReconciled": bool(o.get("IsReconciled", False)),
                "Reference": o.get("Reference", ""), "LineAmountTypes": o.get("LineAmountTypes", "NoTax"), "LineItems": items,
                "SubTotal": total, "TotalTax": Decimal("0.00"), "Total": total, "CurrencyCode": "USD", "Contact": o.get("Contact"),
                "BankAccount": {"AccountID": bank["AccountID"], "Code": bank["Code"], "Name": bank["Name"]},
                "UpdatedDateUTC": "/Date(1800000000000+0000)/", **self._dates(o)}

    def _make_Payments(self, o: Mapping[str, Any]) -> dict:
        inv = self.data["Invoices"].get(str((o.get("Invoice") or {}).get("InvoiceID", "")).lower())
        if inv is None:
            raise ValueError("Invoice could not be found")
        if inv["Status"] != "AUTHORISED":
            raise ValueError("Invoice not of valid status for creating a payment")
        amt = Decimal(str(o["Amount"]))
        if amt > Decimal(str(inv["AmountDue"])):
            raise ValueError("Payment amount exceeds the amount outstanding on the invoice")
        acct = self._account(o.get("Account") or {})
        i = self._new_id("pay")
        return {"PaymentID": i, "Amount": amt, "Reference": o.get("Reference", ""), "Status": "AUTHORISED", "PaymentType": "ACCRECPAYMENT",
                "IsReconciled": bool(o.get("IsReconciled", False)), "CurrencyRate": Decimal("1.0"),
                "Invoice": {"InvoiceID": inv["InvoiceID"], "InvoiceNumber": inv["InvoiceNumber"], "Type": inv["Type"]},
                "Account": {"AccountID": acct["AccountID"], "Code": acct["Code"]}, "UpdatedDateUTC": "/Date(1800000000000+0000)/",
                **self._dates(o)}

    def _apply_payment(self, p: Mapping[str, Any]) -> None:
        inv = self.data["Invoices"][p["Invoice"]["InvoiceID"]]
        inv["AmountPaid"] = Decimal(str(inv["AmountPaid"])) + p["Amount"]
        inv["AmountDue"] = Decimal(str(inv["AmountDue"])) - p["Amount"]
        if inv["AmountDue"] == 0:
            inv["Status"] = "PAID"

    def _make_ManualJournals(self, o: Mapping[str, Any]) -> dict:
        lines = o.get("JournalLines") or []
        if len(lines) < 2 or sum(Decimal(str(l["LineAmount"])) for l in lines) != 0:
            raise ValueError("The total debits must equal total credits")
        if not o.get("Narration"):
            raise ValueError("Narration is required")
        for l in lines:
            if not any(a["Code"] == l["AccountCode"] for a in self.data["Accounts"].values()):
                raise ValueError("Account code is not valid")
        i = self._new_id("mj")
        return {"ManualJournalID": i, "Narration": o["Narration"], "Status": o.get("Status", "DRAFT"), "LineAmountTypes": o.get("LineAmountTypes", "NoTax"),
                "JournalLines": [{"LineAmount": l["LineAmount"], "AccountCode": l["AccountCode"], "Description": l.get("Description", "")} for l in lines],
                "UpdatedDateUTC": "/Date(1800000000000+0000)/", **self._dates(o)}

    def _make_CreditNotes(self, o: Mapping[str, Any]) -> dict:
        total = sum((Decimal(str(it["UnitAmount"])) * Decimal(str(it.get("Quantity", 1))) for it in o.get("LineItems") or []), Decimal("0"))
        if total <= 0 or not (o.get("Contact") or {}).get("ContactID"):
            raise ValueError("A credit note needs a contact and a positive total")
        i = self._new_id("cn")
        st = o.get("Status", "DRAFT")
        return {"CreditNoteID": i, "Type": o["Type"], "Status": st, "Reference": o.get("Reference", ""), "CreditNoteNumber": f"CN-{self._n:04d}",
                "Contact": {"ContactID": o["Contact"]["ContactID"], "Name": "Synthetic Customer"}, "Total": total.quantize(Decimal("0.01")),
                "RemainingCredit": total.quantize(Decimal("0.01")) if st == "AUTHORISED" else Decimal("0.00"), "CurrencyCode": "USD",
                "LineItems": o.get("LineItems"), "UpdatedDateUTC": "/Date(1800000000000+0000)/", **self._dates(o)}

    # ── test helpers ────────────────────────────────────────────────────────────────────────────────────
    def human_reconcile(self, coll: str, rid: str) -> None:
        """A person matching the entry to a bank statement line in Xero's UI. The API has no call for this."""
        self.data[coll][rid]["IsReconciled"] = True

    def bearer_tokens_used(self) -> List[str]:
        return [h["Authorization"][7:] for _, _, h, _ in self.calls if h.get("Authorization", "").startswith("Bearer ")]


def as_request(fake: FakeXero) -> Callable[..., Tuple[int, Mapping[str, str], Any]]:
    """The provider's ``request`` seam over a fake: the token endpoint answers without response headers (as ``post_form`` sees it)."""
    def request(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]):
        if url == xc.TOKEN_URL:
            st, data = fake.token(url, headers, body or b"")
            return st, {}, data
        return fake(method, url, headers, body)
    return request


# ── parity harness views (read the fake's STORE directly, never through the provider) ──────────────────────
def parity_accounts() -> "xc.Accounts":
    return xc.Accounts(bank=BANK_ACCT_ID, clearing="610", fees="404", refunds="611", dispute_hold="612", adjustment="613")


_PNL_CLASSES = frozenset({"REVENUE", "EXPENSE"})


def parity_store_views(fake: FakeXero, acct: "xc.Accounts", deposits: Dict[str, dict]) -> Dict[str, Any]:
    from .. import accounting_contract as ac

    def money(minor: int) -> Decimal:
        return xc.minor_to_dec(minor)

    def minor(d: Any) -> int:
        return xc.dec_to_minor(xc.to_decimal(d))

    def seed(sc: Any) -> None:
        paid: Dict[str, int] = {}
        for p in sc.payments:
            paid[p.invoice_ref] = paid.get(p.invoice_ref, 0) + p.amount
        contacts: Dict[str, str] = {}
        for n, i in enumerate(sc.invoices, 1):
            cid = contacts.setdefault(i.customer, _gid("contact", i.customer))
            iid = _gid("inv", i.ref)
            due = i.amount - paid.get(i.ref, 0)
            fake.data["Invoices"][iid] = {
                "InvoiceID": iid, "InvoiceNumber": i.ref, "Type": "ACCREC", "Status": "AUTHORISED" if due else "PAID",
                "Contact": {"ContactID": cid, "Name": i.customer}, "Total": money(i.amount), "AmountDue": money(due),
                "AmountPaid": money(paid.get(i.ref, 0)), "AmountCredited": Decimal("0.00"), "CurrencyCode": sc.currency.upper(),
                "UpdatedDateUTC": "/Date(1700000000000+0000)/", "DateString": i.issued + "T00:00:00", "Date": _msdate(i.issued)}
        for n, p in enumerate(sc.payments, 1):
            inv = next(r for r in fake.data["Invoices"].values() if r["InvoiceNumber"] == p.invoice_ref)
            pid = _gid("pay-seed", p.id)
            fake.data["Payments"][pid] = {
                "PaymentID": pid, "Amount": money(p.amount), "Reference": p.id, "Status": "AUTHORISED", "IsReconciled": True,
                "Invoice": {"InvoiceID": inv["InvoiceID"], "InvoiceNumber": inv["InvoiceNumber"]}, "Account": {"AccountID": BANK_ACCT_ID, "Code": "090"},
                "UpdatedDateUTC": "/Date(1700000000000+0000)/", "DateString": p.received + "T00:00:00", "Date": _msdate(p.received)}
        for n, cn in enumerate(sc.credit_notes, 1):
            inv = next(r for r in fake.data["Invoices"].values() if r["InvoiceNumber"] == cn["invoice_ref"])
            cid = _gid("cn-seed", cn["ref"])
            fake.data["CreditNotes"][cid] = {
                "CreditNoteID": cid, "Type": "ACCREC", "Status": "AUTHORISED", "CreditNoteNumber": cn["ref"], "Total": money(cn["amount"]),
                "RemainingCredit": money(cn["amount"]), "Reference": f"redevops:credit-for={cn['invoice_ref']};", "Contact": inv["Contact"],
                "CurrencyCode": sc.currency.upper(), "UpdatedDateUTC": "/Date(1700000000000+0000)/", "DateString": cn["issued"] + "T00:00:00",
                "Date": _msdate(cn["issued"])}
        # Xero cannot serve the bank deposit (unreconciled statement lines are not exposed): the accountant supplies it as a file
        deposits[sc.payout_id] = {"id": f"stmt_{sc.payout_id}", "payout_ref": sc.payout_id, "currency": sc.currency.lower(),
                                  "amount": sc.payout.bank_deposit}

    def entries(payout_id: str) -> List[dict]:
        return [e for e in fake.data["BankTransactions"].values()
                if e["Reference"] == xc.payout_reference(payout_id) and e["Status"] != "DELETED"]

    def lines_of(e: dict) -> List["ac.LedgerLine"]:
        out = [ac.LedgerLine(ac.BANK, ac.DEBIT, minor(e["Total"]))]
        for l in e["LineItems"]:
            m = re.search(r"\[inv=([^\]\s]*) src=([^\]\s]*)\]", l.get("Description", ""))
            amt = minor(l["LineAmount"])
            out.append(ac.LedgerLine(acct.role_of(l["AccountCode"]), ac.CREDIT if amt > 0 else ac.DEBIT, abs(amt),
                                     m.group(1) if m else "", m.group(2) if m else ""))
        return out

    def ledger_lines(payout_id: str) -> List["ac.LedgerLine"]:
        return [ln for e in entries(payout_id) for ln in lines_of(e)]

    def invoice_outstanding(ref: str) -> int:
        inv = next(r for r in fake.data["Invoices"].values() if r["InvoiceNumber"] == ref)
        credit = sum(minor(c["RemainingCredit"]) for c in fake.data["CreditNotes"].values()
                     if f"redevops:credit-for={ref};" in c.get("Reference", ""))
        settled = sum(ln.amount for e in fake.data["BankTransactions"].values() if e["Reference"].startswith("redevops:payout=")
                      for ln in lines_of(e) if ln.role == ac.REFUND_SETTLEMENT and ln.side == ac.DEBIT and ln.invoice_ref == ref)
        return minor(inv["AmountDue"]) - credit + settled

    def pnl_roles(payout_id: str) -> set:
        by_code = {a["Code"]: a for a in fake.data["Accounts"].values()}
        return {ln.role for ln in ledger_lines(payout_id)
                if ln.role != ac.BANK and by_code[acct.account_for(ln.role)]["Class"] in _PNL_CLASSES}

    return {"seed": seed, "ledger_lines": ledger_lines, "entry_count": lambda pid: len(entries(pid)),
            "invoice_outstanding": invoice_outstanding, "pnl_roles": pnl_roles}
