"""SYNTHETIC, fixture-grade simulation of the Intuit token endpoint + QuickBooks Online API, and the parity harness for
the accounting-backend contract (agentic_os.integration.accounting_contract).

It lives in the package (like ``accounting_reference``) because ``quickbooks.parity_backend()`` builds on it. It is
written from the public API documentation and is NOT a recording of any account: it enforces the protocol rules the
provider must honour (refresh-token ROTATION, Basic client auth, Bearer on API calls, pinned ``minorversion``,
``requestid`` replay, DocNumber uniqueness, balanced entries) and proves nothing about live behaviour.
"""
from __future__ import annotations

import base64
import copy
import json
import re
import urllib.parse
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import quickbooks_core as qc

_CREATABLE = {"account": "Account", "customer": "Customer", "item": "Item", "invoice": "Invoice", "payment": "Payment",
              "creditmemo": "CreditMemo", "deposit": "Deposit"}


class FakeQuickBooks:
    """Stateful QBO + Intuit token endpoint. Enforces: Basic auth on the token endpoint, refresh-token ROTATION (the
    previous refresh token is dead the moment a new one is issued), Bearer on API calls (401 for an unknown access
    token), ``minorversion`` and realm in the URL, ``requestid`` replay, duplicate DocNumber refusal."""

    def __init__(self, *, realm: str = "9130350000000001", environment: str = "sandbox", client_id: str = "FIXTURE-CLIENT-ID",
                 client_secret: str = "FIXTURE-CLIENT-SECRET", refresh_token: str = "FIXTURE-REFRESH-TOKEN-0"):
        self.realm, self.env, self.client_id, self.client_secret = realm, environment, client_id, client_secret
        self.valid_refresh = refresh_token
        self.company_name = "Synthetic Sandbox Company"
        self.valid_access: set = set()
        self.refresh_count = 0
        self.entities: Dict[str, Dict[str, dict]] = {}
        self._id = 100
        self.requests: Dict[str, Tuple[int, Any]] = {}
        self.calls: List[Tuple[str, str, Dict[str, str], Optional[bytes]]] = []
        self.posts: List[dict] = []              # journal entries received
        self.creates: List[dict] = []            # every other entity the books-seeding tool created
        self.drop_writes = False                  # 200 but nothing stored (the silent failure)
        self.timeout_after_commit = 0             # commit the next N POSTs, then time out (unknown outcome)
        self.script: List[int] = []               # forced statuses for the next API calls (429/500/401)

    # token endpoint
    def token(self, url: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Any]:
        self.calls.append(("POST", url, dict(headers), body))
        want = "Basic " + base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        if headers.get("Authorization") != want:
            return 401, {"error": "invalid_client"}
        form = dict(urllib.parse.parse_qsl(body.decode()))
        if form.get("grant_type") != "refresh_token" or form.get("refresh_token") != self.valid_refresh:
            return 400, {"error": "invalid_grant"}
        self.refresh_count += 1
        self.valid_refresh = f"FIXTURE-REFRESH-TOKEN-{self.refresh_count}"          # ROTATION
        access = f"FIXTURE-ACCESS-TOKEN-{self.refresh_count}"
        self.valid_access.add(access)
        return 200, {"token_type": "bearer", "access_token": access, "refresh_token": self.valid_refresh,
                     "expires_in": 3600, "x_refresh_token_expires_in": 8640000}

    # API
    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
        self.calls.append((method, url, dict(headers), body))
        if self.script:
            st = self.script.pop(0)
            if st != 200:
                return st, {"Fault": {"Error": [{"Message": "scripted", "code": "0"}], "type": "SERVICE"}}
        host = qc.API_HOSTS[self.env]
        assert url.startswith(f"{host}/v3/company/{self.realm}/"), url
        sp = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(sp.query))
        assert q.get("minorversion") == str(qc.MINOR_VERSION), "minorversion must be pinned on every call"
        tok = headers.get("Authorization", "")
        if not tok.startswith("Bearer ") or tok[7:] not in self.valid_access:
            return 401, {"Fault": {"Error": [{"Message": "message=AuthenticationFailed", "code": "3200"}], "type": "AUTHENTICATION"}}
        resource = sp.path.rsplit("/", 1)[1]
        if method == "GET" and sp.path.endswith(f"/companyinfo/{self.realm}"):
            return 200, {"CompanyInfo": {"Id": self.realm, "CompanyName": self.company_name, "Country": "US"},
                         "time": "2026-12-02T09:00:00.000-08:00"}
        if method == "GET" and resource == "query":
            return 200, self._query(q["query"])
        if method == "POST" and resource == "journalentry":
            return self._post_je(q.get("requestid", ""), body or b"")
        if method == "POST" and resource in _CREATABLE:
            return self._post_entity(resource, q.get("requestid", ""), body or b"")
        return 404, {}

    def _fault(self, message: str, code: str = "0") -> Tuple[int, Any]:
        return 400, {"Fault": {"Error": [{"Message": message, "code": code}], "type": "ValidationFault"}}

    def _post_entity(self, resource: str, requestid: str, body: bytes) -> Tuple[int, Any]:
        """Creates for the books-seeding tool (customers, accounts, items, invoices, payments, credit memos, deposits). Rules
        enforced here are the documented ones the seeding tool must honour: a ``requestid`` on every write (replayed, not
        re-created), unique names and DocNumbers, references to things that exist, a payment that does not exceed the
        invoice's balance. Synthetic: it proves nothing about how a live company answers."""
        if not requestid:
            return self._fault("requestid missing (test rule)")
        key = f"{resource}:{requestid}"
        if key in self.requests:
            return self.requests[key]
        entity = _CREATABLE[resource]
        obj = json.loads(body.decode(), parse_float=Decimal)
        rows = self.entities.setdefault(entity, {})

        def ref_ok(kind: str, ref: Any) -> bool:
            return isinstance(ref, dict) and str(ref.get("value", "")) in self.entities.get(kind, {})
        for field, kind in (("CustomerRef", "Customer"), ("DepositToAccountRef", "Account"), ("IncomeAccountRef", "Account")):
            if field in obj and not ref_ok(kind, obj[field]):
                return self._fault(f"Invalid Reference Id: {field}", "2500")
        if entity == "Account":
            if not obj.get("Name") or not obj.get("AccountType"):
                return self._fault("Name and AccountType are required", "2020")
            if any(r.get("Name") == obj["Name"] for r in rows.values()):
                return self._fault("Duplicate Name Exists Error", "6240")
        elif entity == "Customer":
            if not obj.get("DisplayName"):
                return self._fault("DisplayName is required", "2020")
            if any(r.get("DisplayName") == obj["DisplayName"] for r in rows.values()):
                return self._fault("Duplicate Name Exists Error", "6240")
        elif entity == "Item":
            if not obj.get("Name") or not obj.get("Type") or not ref_ok("Account", obj.get("IncomeAccountRef")):
                return self._fault("Name, Type and IncomeAccountRef are required", "2020")
            if any(r.get("Name") == obj["Name"] for r in rows.values()):
                return self._fault("Duplicate Name Exists Error", "6240")
        elif entity in ("Invoice", "CreditMemo"):
            if "CustomerRef" not in obj or not obj.get("Line"):
                return self._fault("CustomerRef and at least one Line are required", "2020")
            if obj.get("DocNumber") and any(r.get("DocNumber") == obj["DocNumber"] for r in rows.values()):
                return self._fault("Duplicate Document Number Error", "6140")
            for ln in obj["Line"]:
                item = (ln.get("SalesItemLineDetail") or {}).get("ItemRef")
                if not ref_ok("Item", item):
                    return self._fault("Invalid Reference Id: ItemRef", "2500")
            total = sum(ln["Amount"] for ln in obj["Line"])
            obj["TotalAmt"] = total
            if entity == "Invoice":
                obj["Balance"] = total
            else:
                obj["RemainingCredit"] = total
        elif entity == "Payment":
            if "CustomerRef" not in obj or not obj.get("Line"):
                return self._fault("CustomerRef and at least one Line are required", "2020")
            applied = Decimal(0)
            for ln in obj["Line"]:
                for lt in ln.get("LinkedTxn", []):
                    inv = self.entities.get("Invoice", {}).get(str(lt.get("TxnId")))
                    if lt.get("TxnType") != "Invoice" or inv is None:
                        return self._fault("Invalid Reference Id: LinkedTxn", "2500")
                    if inv["CustomerRef"]["value"] != obj["CustomerRef"]["value"] or ln["Amount"] > inv["Balance"]:
                        return self._fault("Payment does not match the invoice's customer or exceeds its balance", "6000")
                applied += ln["Amount"]
            if obj.get("TotalAmt") != applied:
                return self._fault("TotalAmt must equal the applied lines (test rule)", "6000")
            for ln in obj["Line"]:
                for lt in ln.get("LinkedTxn", []):
                    self.entities["Invoice"][str(lt["TxnId"])]["Balance"] -= ln["Amount"]
        elif entity == "Deposit":
            if "DepositToAccountRef" not in obj or not obj.get("Line"):
                return self._fault("DepositToAccountRef and at least one Line are required", "2020")
            obj["TotalAmt"] = sum(ln["Amount"] for ln in obj["Line"])
        self._id += 1
        stored = {**obj, "Id": str(self._id), "SyncToken": "0", "domain": "QBO"}
        resp: Tuple[int, Any] = (200, {entity: copy.deepcopy(stored), "time": "2026-12-02T09:00:00.000-08:00"})
        self.creates.append({"_resource": resource, **obj})
        rows[stored["Id"]] = stored
        self.requests[key] = resp
        return resp

    def _query(self, text: str) -> dict:
        m = re.fullmatch(r"select \* from (\w+)(?: where (.+?))? startposition (\d+) maxresults (\d+)", text)
        assert m, f"unparseable query {text!r}"
        entity, where, start, maxr = m.group(1), m.group(2), int(m.group(3)), int(m.group(4))
        rows = list(self.entities.get(entity, {}).values())
        for cond in (where.split(" and ") if where else []):
            cm = re.fullmatch(r"([\w.]+) (=|>=|<=|<|>|like) '((?:[^'\\]|\\.)*)'", cond)
            assert cm, f"unparseable condition {cond!r}"
            field, op = cm.group(1), cm.group(2)
            val = cm.group(3).replace("\\'", "'").replace("\\\\", "\\")
            rows = [r for r in rows if self._test(self._get(r, field), op, val)]
        page = rows[start - 1:start - 1 + maxr]
        return {"QueryResponse": ({entity: copy.deepcopy(page), "startPosition": start, "maxResults": len(page)} if page else {}),
                "time": "2026-12-02T09:00:00.000-08:00"}

    @staticmethod
    def _get(row: Mapping[str, Any], field: str) -> Any:
        cur: Any = row
        for part in field.split("."):
            cur = cur.get(part) if isinstance(cur, Mapping) else None
        if isinstance(cur, Mapping) and "value" in cur:          # a *Ref filters on its value, as QBO does
            return cur["value"]
        return cur

    @staticmethod
    def _test(have: Any, op: str, want: str) -> bool:
        if have is None:
            return False
        h = str(have)
        if op == "=":
            return h == want
        if op == "like":
            return re.fullmatch(".*".join(re.escape(p) for p in want.split("%")), h) is not None
        return {">=": h >= want, "<=": h <= want, ">": h > want, "<": h < want}[op]

    def _post_je(self, requestid: str, body: bytes) -> Tuple[int, Any]:
        if not requestid:
            return 400, {"Fault": {"Error": [{"Message": "requestid missing (test rule)", "code": "0"}], "type": "ValidationFault"}}
        if requestid in self.requests:
            return self.requests[requestid]                                      # replay of the original answer
        entry = json.loads(body.decode(), parse_float=Decimal)
        self.posts.append(entry)
        je = self.entities.setdefault("JournalEntry", {})
        if any(r.get("DocNumber") == entry.get("DocNumber") for r in je.values()):
            return 400, {"Fault": {"Error": [{"Message": "Duplicate Document Number Error", "code": "6140"}], "type": "ValidationFault"}}
        deb = sum(l["Amount"] for l in entry["Line"] if l["JournalEntryLineDetail"]["PostingType"] == "Debit")
        cre = sum(l["Amount"] for l in entry["Line"] if l["JournalEntryLineDetail"]["PostingType"] == "Credit")
        if deb != cre:
            return 400, {"Fault": {"Error": [{"Message": "Transaction is not balanced", "code": "6000"}], "type": "ValidationFault"}}
        self._id += 1
        stored = {**entry, "Id": str(self._id), "SyncToken": "0", "domain": "QBO"}
        resp: Tuple[int, Any] = (200, {"JournalEntry": copy.deepcopy(stored), "time": "2026-12-02T09:00:00.000-08:00"})
        if not self.drop_writes:
            je[stored["Id"]] = stored
            self.requests[requestid] = resp
        if self.timeout_after_commit > 0:
            self.timeout_after_commit -= 1
            raise TimeoutError("read timed out after the server committed")
        return resp

    # test helpers
    def bearer_tokens_used(self) -> List[str]:
        return [h["Authorization"][7:] for _, _, h, _ in self.calls if h.get("Authorization", "").startswith("Bearer ")]


# ── parity harness views (read the fake's STORE directly, never through the provider) ──────────────────────
_ACCOUNT_TYPES = {"35": ("Stripe Checking", "Bank"), "36": ("Stripe Clearing", "Other Current Asset"),
                  "80": ("Stripe Fees", "Expense"), "81": ("Customer Refund Settlement", "Accounts Receivable"),
                  "82": ("Stripe Dispute Hold", "Other Current Asset"), "83": ("Stripe Adjustment Suspense", "Other Current Liability")}
_PNL_TYPES = frozenset({"Income", "Other Income", "Expense", "Other Expense", "Cost of Goods Sold"})


def parity_accounts() -> "qc.Accounts":
    return qc.Accounts(bank="35", clearing="36", fees="80", refunds="81", dispute_hold="82", adjustment="83")


def parity_store_views(fake: "FakeQuickBooks", acct: "qc.Accounts") -> Dict[str, Any]:
    from .. import accounting_contract as ac
    from decimal import Decimal as D

    def money(minor: int) -> D:
        return qc.minor_to_dec(minor)

    def minor(d: Any) -> int:
        return qc.dec_to_minor(qc.to_decimal(d))

    def seed(sc: Any) -> None:
        for aid, (name, typ) in _ACCOUNT_TYPES.items():
            fake.entities.setdefault("Account", {})[aid] = {"Id": aid, "SyncToken": "0", "Name": name, "AccountType": typ}
        paid: Dict[str, int] = {}
        for p in sc.payments:
            paid[p.invoice_ref] = paid.get(p.invoice_ref, 0) + p.amount
        cust_ids: Dict[str, str] = {}
        for n, i in enumerate(sc.invoices, 1):
            cid = cust_ids.setdefault(i.customer, str(900 + len(cust_ids)))
            fake.entities.setdefault("Customer", {})[cid] = {"Id": cid, "SyncToken": "0", "DisplayName": i.customer}
            fake.entities.setdefault("Invoice", {})[str(10 + n)] = {
                "Id": str(10 + n), "SyncToken": "0", "DocNumber": i.ref, "TxnDate": i.issued, "TotalAmt": money(i.amount),
                "Balance": money(i.amount - paid.get(i.ref, 0)), "CustomerRef": {"value": cid, "name": i.customer},
                "CurrencyRef": {"value": sc.currency.upper()}, "Line": []}
        inv_by_ref = {r["DocNumber"]: r for r in fake.entities.get("Invoice", {}).values()}
        for n, p in enumerate(sc.payments, 1):
            inv = inv_by_ref[p.invoice_ref]
            fake.entities.setdefault("Payment", {})[str(500 + n)] = {
                "Id": str(500 + n), "SyncToken": "0", "PaymentRefNum": p.id, "TxnDate": p.received, "TotalAmt": money(p.amount),
                "CustomerRef": inv["CustomerRef"], "CurrencyRef": {"value": sc.currency.upper()},
                "Line": [{"Amount": money(p.amount), "LinkedTxn": [{"TxnId": inv["Id"], "TxnType": "Invoice"}]}]}
        for n, cn in enumerate(sc.credit_notes, 1):
            inv = inv_by_ref[cn["invoice_ref"]]
            fake.entities.setdefault("CreditMemo", {})[str(700 + n)] = {
                "Id": str(700 + n), "SyncToken": "0", "DocNumber": cn["ref"], "TxnDate": cn["issued"], "TotalAmt": money(cn["amount"]),
                "RemainingCredit": money(cn["amount"]), "CustomerRef": inv["CustomerRef"],
                "PrivateNote": f"redevops:credit-for={cn['invoice_ref']};", "Line": []}
        fake.entities.setdefault("Deposit", {})["900"] = {
            "Id": "900", "SyncToken": "0", "TxnDate": sc.payout_date, "TotalAmt": money(sc.payout.bank_deposit),
            "PrivateNote": f"redevops:payout={sc.payout_id};", "CurrencyRef": {"value": sc.currency.upper()}, "Line": []}

    def entries(payout_id: str) -> List[dict]:
        return [e for e in fake.entities.get("JournalEntry", {}).values() if f"redevops:payout={payout_id};" in e.get("PrivateNote", "")]

    def lines_of(e: dict) -> List["ac.LedgerLine"]:
        out = []
        for l in e["Line"]:
            d = l["JournalEntryLineDetail"]
            m = re.search(r"\[inv=([^\]\s]*) src=([^\]\s]*)\]", l.get("Description", ""))
            out.append(ac.LedgerLine(acct.role_of(d["AccountRef"]["value"]), ac.DEBIT if d["PostingType"] == "Debit" else ac.CREDIT,
                                     minor(l["Amount"]), m.group(1) if m else "", m.group(2) if m else ""))
        return out

    def ledger_lines(payout_id: str) -> List["ac.LedgerLine"]:
        return [ln for e in entries(payout_id) for ln in lines_of(e)]

    def invoice_outstanding(ref: str) -> int:
        inv = next(r for r in fake.entities["Invoice"].values() if r["DocNumber"] == ref)
        credit = sum(minor(c["RemainingCredit"]) for c in fake.entities.get("CreditMemo", {}).values()
                     if f"redevops:credit-for={ref};" in c.get("PrivateNote", ""))
        settled = sum(ln.amount for e in fake.entities.get("JournalEntry", {}).values() for ln in lines_of(e)
                      if ln.role == ac.REFUND_SETTLEMENT and ln.side == ac.DEBIT and ln.invoice_ref == ref)
        return minor(inv["Balance"]) - credit + settled

    def pnl_roles(payout_id: str) -> set:
        return {ln.role for ln in ledger_lines(payout_id)
                if _ACCOUNT_TYPES.get(acct.account_for(ln.role), ("", ""))[1] in _PNL_TYPES}

    return {"seed": seed, "ledger_lines": ledger_lines, "entry_count": lambda pid: len(entries(pid)),
            "invoice_outstanding": invoice_outstanding, "pnl_roles": pnl_roles}
