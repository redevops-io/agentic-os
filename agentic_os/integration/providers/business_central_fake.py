"""SYNTHETIC, fixture-grade simulation of the Entra token endpoint + Business Central API v2.0 (and the redevops custom
ledger API), and the parity harness for the accounting-backend contract.

It lives in the package (like ``quickbooks_fake``) because ``business_central.parity_backend()`` builds on it. It is written
from the public API reference (Microsoft Learn, API v2.0 resource pages updated 2026-08-24) and is NOT a recording of any
environment. It enforces the protocol rules the provider must honour: client-credentials token per identity, Bearer on every
call, a read-only identity cannot write or post, a journal batch posts EVERY line in it, a document must balance, the invoice's
remaining amount falls only through a posted payment, OData ``$filter`` with eq/ge/le/startswith/contains, ``$top`` and
``@odata.nextLink`` paging. It proves nothing about live behaviour: every UNCONFIRMED point in ``business_central_core`` is a
switch here (``payment_sign``, ``journals_post_covers_payment_batch``, ``drop_writes``) so the failure handling can be tested.
"""
from __future__ import annotations

import copy
import json
import re
import urllib.parse
import uuid
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .. import accounting_contract as ac
from . import business_central_core as core

_NS = uuid.UUID("5f0c1d2e-0000-4000-8000-00000000bc01")


def _gid(*parts: str) -> str:
    return str(uuid.uuid5(_NS, "|".join(parts)))


_COND = re.compile(r"(?:(startswith|contains)\((\w+),('(?:[^']|'')*')\))|(?:(\w+) (eq|ge|le|gt|lt) ('(?:[^']|'')*'|-?\d+(?:\.\d+)?))")


def _lit(tok: str) -> Any:
    if tok.startswith("'"):
        return tok[1:-1].replace("''", "'")
    return Decimal(tok)


def parse_filter(text: str) -> List[Tuple[str, str, Any]]:
    out, pos = [], 0
    for m in _COND.finditer(text):
        if text[pos:m.start()].strip() not in ("", "and"):
            raise AssertionError(f"unparseable filter near {text[pos:m.start()]!r}")
        pos = m.end()
        if m.group(1):
            out.append((m.group(2), m.group(1), _lit(m.group(3))))
        else:
            out.append((m.group(4), m.group(5), _lit(m.group(6))))
    assert text[pos:].strip() == "", f"unparseable filter tail {text[pos:]!r}"
    return out


def _test(have: Any, op: str, want: Any) -> bool:
    if have is None:
        return False
    if op == "startswith":
        return str(have).startswith(str(want))
    if op == "contains":
        return str(want) in str(have)
    if isinstance(have, bool):
        return False
    if isinstance(have, (int, Decimal)) and isinstance(want, (int, Decimal)):
        h, w = Decimal(have), Decimal(want)
    else:
        h, w = str(have), str(want)
    return {"eq": h == w, "ge": h >= w, "le": h <= w, "gt": h > w, "lt": h < w}[op]


class FakeBusinessCentral:
    """Stateful token endpoint + API. Two identities: a writer (read+write) and a reader (read only)."""

    def __init__(self, *, tenant: str = "contoso.onmicrosoft.com", environment: str = "Sandbox", page_size: int = 4,
                 payment_sign: int = 1, journals_post_covers_payment_batch: bool = True):
        self.tenant, self.environment = tenant, environment
        self.api_root = f"{core.SAAS_HOST}/v2.0/{tenant}/{environment}"
        self.company_id = _gid("company")
        self.writer_id, self.reader_id = _gid("app", "writer"), _gid("app", "reader")
        self.writer_secret, self.reader_secret = "FIXTURE-WRITER-SECRET", "FIXTURE-READER-SECRET"
        self.journal_batch_id, self.payment_batch_id = _gid("batch", "general"), _gid("batch", "payments")
        self.page_size = page_size
        self.payment_sign = payment_sign                      # the sign this "BC" accepts for a payment amount
        self.journals_post_covers_payment_batch = journals_post_covers_payment_batch
        self.tokens: Dict[str, str] = {}                      # access token -> identity
        self._n = 0
        self.accounts: Dict[str, Tuple[str, str]] = {         # number -> (name, category)
            "10100": ("Bank", "Assets"), "10200": ("Processor clearing", "Assets"), "60100": ("Processor fees", "Expense"),
            "10300": ("Refund settlement", "Assets"), "10400": ("Dispute hold", "Assets"), "29900": ("Adjustment suspense", "Liabilities"),
            "11000": ("Accounts receivable", "Assets")}
        self.invoices: Dict[str, dict] = {}
        self.cust_ledger: List[dict] = []
        self.bank_ledger: List[dict] = []
        self.gl: List[dict] = []
        self.general_lines: List[dict] = []                   # the dedicated general-journal batch
        self.payment_lines: List[dict] = []                   # the customer payment journal batch
        self.calls: List[Tuple[str, str, Dict[str, str], Optional[bytes]]] = []
        self.posts: List[Tuple[str, dict]] = []
        self.drop_writes = False                              # the post action answers 204 but posts nothing
        self.timeout_after_post = 0                           # post, then time out (unknown outcome)
        self.script: List[int] = []                           # forced statuses for the next API calls
        self.reader_can_write = False                         # misconfigured reader permission set (the Q3 probe must catch it)
        self.apply_wrong = False                              # a payment posts but is NOT applied to the invoice

    # token endpoint ------------------------------------------------------------------------------------
    def token(self, url: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Any]:
        self.calls.append(("POST", url, dict(headers), body))
        assert url == core.TOKEN_URL.format(tenant=self.tenant), url
        form = dict(urllib.parse.parse_qsl(body.decode()))
        ident = {self.writer_id: ("writer", self.writer_secret), self.reader_id: ("reader", self.reader_secret)}.get(form.get("client_id", ""))
        if form.get("grant_type") != "client_credentials" or form.get("scope") != core.SCOPE:
            return 400, {"error": "invalid_request"}
        if not ident or form.get("client_secret") != ident[1]:
            return 401, {"error": "invalid_client"}
        self._n += 1
        tok = f"FIXTURE-ACCESS-{ident[0]}-{self._n}"
        self.tokens[tok] = ident[0]
        return 200, {"token_type": "Bearer", "access_token": tok, "expires_in": 3599}

    # API -----------------------------------------------------------------------------------------------
    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
        self.calls.append((method, url, dict(headers), body))
        if self.script:
            st = self.script.pop(0)
            if st != 200:
                return st, {"error": {"code": "Scripted", "message": "scripted"}}
        assert url.startswith(self.api_root + "/"), f"call left the environment: {url}"
        tok = headers.get("Authorization", "")
        who = self.tokens.get(tok[7:]) if tok.startswith("Bearer ") else None
        if who is None:
            return 401, self._e("Unauthorized", "token not valid")
        sp = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(sp.query))
        rest = sp.path[len(urllib.parse.urlsplit(self.api_root).path):].lstrip("/")
        m = re.fullmatch(r"api/(v2\.0|redevops/ledger/v1\.0)/companies\(([0-9a-f-]{36})\)/(.+)", rest)
        assert m, f"unrouted path {rest}"
        custom, cid, res = m.group(1) != "v2.0", m.group(2), m.group(3)
        if cid != self.company_id:
            return 404, self._e("BadRequest_NotFound", "company not found")
        if method != "GET" and who != "writer" and not self.reader_can_write:
            return 403, self._e("Authorization_RequestDenied", "the identity has no write permission")
        if method == "GET":
            return self._get(custom, res, q)
        if method == "POST":
            return self._post(custom, res, json.loads((body or b"{}").decode(), parse_float=Decimal))
        return 405, {}

    @staticmethod
    def _e(code: str, msg: str) -> dict:
        return {"error": {"code": code, "message": msg}}

    # reads ---------------------------------------------------------------------------------------------
    def _page(self, rows: List[dict], q: Mapping[str, str], res_url: str) -> Tuple[int, Any]:
        rows = list(rows)
        if "$filter" in q:
            for f, op, v in parse_filter(q["$filter"]):
                rows = [r for r in rows if _test(r.get(f), op, v)]
        start = int(q.get("$skiptoken", 0))
        size = min(int(q["$top"]), self.page_size) if "$top" in q else self.page_size
        chunk = rows[start:start + size]
        out: Dict[str, Any] = {"value": copy.deepcopy(chunk)}
        if start + size < len(rows) and "$top" not in q:
            nq = {**q, "$skiptoken": start + size}
            out["@odata.nextLink"] = f"{self.api_root}/{res_url}?" + urllib.parse.urlencode(nq, quote_via=urllib.parse.quote)
        return 200, out

    def _get(self, custom: bool, res: str, q: Mapping[str, str]) -> Tuple[int, Any]:
        base = f"api/{core.CUSTOM_API.split('/', 1)[1] if custom else 'v2.0'}/companies({self.company_id})/{res}"
        if custom:
            if res == "custLedgerEntries":
                return self._page(self.cust_ledger, q, base)
            if res == "bankLedgerEntries":
                return self._page(self.bank_ledger, q, base)
            return 404, self._e("BadRequest_NotFound", "no such custom resource")
        if res == "salesInvoices":
            return self._page(list(self.invoices.values()), q, base)
        m = re.fullmatch(r"salesInvoices\(([0-9a-f-]{36})\)", res)
        if m:
            inv = self.invoices.get(m.group(1))
            return (200, copy.deepcopy(inv)) if inv else (404, self._e("BadRequest_NotFound", "no invoice"))
        if res == "generalLedgerEntries":
            return self._page(self.gl, q, base)
        if res == "journals":
            return self._page([{"id": self.journal_batch_id, "code": "REDEVOPS", "displayName": "ReDevOps clearing"}], q, base)
        m = re.fullmatch(r"journals\(([0-9a-f-]{36})\)/journalLines", res)
        if m and m.group(1) == self.journal_batch_id:
            return self._page(self.general_lines, q, base)
        m = re.fullmatch(r"customerPaymentJournals\(([0-9a-f-]{36})\)/customerPayments", res)
        if m and m.group(1) == self.payment_batch_id:
            return self._page(self.payment_lines, q, base)
        return 404, self._e("BadRequest_NotFound", f"no resource {res}")

    # writes --------------------------------------------------------------------------------------------
    def _post(self, custom: bool, res: str, body: dict) -> Tuple[int, Any]:
        self.posts.append((res, body))
        m = re.fullmatch(r"journals\(([0-9a-f-]{36})\)/journalLines", res)
        if m and m.group(1) == self.journal_batch_id and not custom:
            if body.get("accountNumber") not in self.accounts:
                return 400, self._e("Application_DialogException", f"The account {body.get('accountNumber')} does not exist.")
            self._n += 1
            line = {"id": _gid("line", str(self._n)), "journalId": self.journal_batch_id, "lineNumber": 10000 * (len(self.general_lines) + 1), **body}
            self.general_lines.append(line)
            return 201, copy.deepcopy(line)
        m = re.fullmatch(r"customerPaymentJournals\(([0-9a-f-]{36})\)/customerPayments", res)
        if m and m.group(1) == self.payment_batch_id and not custom:
            if not any(i["customerNumber"] == body.get("customerNumber") for i in self.invoices.values()):
                return 400, self._e("Application_DialogException", "The customer does not exist.")
            self._n += 1
            line = {"id": _gid("pay", str(self._n)), "journalId": self.payment_batch_id, "lineNumber": 10000 * (len(self.payment_lines) + 1), **body}
            self.payment_lines.append(line)
            return 201, copy.deepcopy(line)
        m = re.fullmatch(r"(journals|rdoJournalBatches)\(([0-9a-f-]{36})\)/Microsoft\.NAV\.post", res)
        if m:
            kind, bid = m.group(1), m.group(2)
            if (kind == "journals") == custom:                  # journals is v2.0, rdoJournalBatches is the custom API
                return 404, self._e("BadRequest_NotFound", "no such action")
            if bid == self.journal_batch_id and kind == "journals":
                return self._post_general()
            if bid == self.payment_batch_id and (kind == "rdoJournalBatches" or self.journals_post_covers_payment_batch):
                return self._post_payments()
        return 404, self._e("BadRequest_NotFound", f"no action {res}")

    def _post_general(self) -> Tuple[int, Any]:
        docs: Dict[Tuple[str, str], Decimal] = {}
        for l in self.general_lines:
            k = (l["documentNumber"], l["postingDate"])
            docs[k] = docs.get(k, Decimal(0)) + Decimal(l["amount"])
        if any(v != 0 for v in docs.values()):
            return 400, self._e("Application_DialogException", "Document is out of balance.")
        if not self.general_lines:
            return 400, self._e("Application_DialogException", "There is nothing to post.")
        if not self.drop_writes:
            for l in self.general_lines:
                amt = Decimal(l["amount"])
                self._gl(l["postingDate"], l["documentNumber"], l["accountNumber"], l["description"], max(amt, Decimal(0)), max(-amt, Decimal(0)))
        self.general_lines.clear()
        return self._maybe_timeout()

    def _post_payments(self) -> Tuple[int, Any]:
        if not self.payment_lines:
            return 400, self._e("Application_DialogException", "There is nothing to post.")
        for l in list(self.payment_lines):
            inv = next((i for i in self.invoices.values() if i["number"] == l.get("appliesToInvoiceNumber")), None)
            if inv is None:
                return 400, self._e("Application_DialogException", "The invoice to apply to does not exist.")
            amt = Decimal(l["amount"]) * self.payment_sign       # what this "BC" understands as money received
            if not self.drop_writes:
                self._gl(l["postingDate"], l["documentNumber"], "10100", l.get("description", ""), abs(amt), Decimal(0))
                self._gl(l["postingDate"], l["documentNumber"], "11000", l.get("description", ""), Decimal(0), abs(amt))
                if not self.apply_wrong:
                    new = Decimal(inv["remainingAmount"]) - amt
                    if new < 0:
                        return 400, self._e("Application_DialogException", "The payment exceeds the invoice.")
                    inv["remainingAmount"] = new
                    inv["status"] = "Paid" if new == 0 else "Open"
                    ent = next(e for e in self.cust_ledger if e["documentType"] == "Invoice" and e["documentNumber"] == inv["number"])
                    ent["remainingAmount"], ent["open"] = new, new != 0
                self._n += 1
                self.cust_ledger.append({"id": _gid("cle", str(self._n)), "entryNumber": 5000 + self._n, "customerNumber": inv["customerNumber"],
                                         "documentType": "Payment", "documentNumber": l["documentNumber"], "externalDocumentNumber": l.get("externalDocumentNumber", ""),
                                         "description": l.get("description", ""), "postingDate": l["postingDate"], "amount": -abs(amt),
                                         "remainingAmount": Decimal(0), "open": False, "closedByEntryNo": 0, "appliesToDocNo": ""})
        self.payment_lines.clear()
        return self._maybe_timeout()

    def _maybe_timeout(self) -> Tuple[int, Any]:
        if self.timeout_after_post > 0:
            self.timeout_after_post -= 1
            raise TimeoutError("read timed out after the server committed")
        return 204, {}

    def _gl(self, date: str, doc: str, acct: str, desc: str, debit: Decimal, credit: Decimal) -> None:
        self._n += 1
        self.gl.append({"id": _gid("gl", str(self._n)), "entryNumber": 9000 + self._n, "postingDate": date, "documentNumber": doc,
                        "documentType": "", "accountNumber": acct, "description": desc, "debitAmount": debit, "creditAmount": credit})

    # test helpers --------------------------------------------------------------------------------------
    def add_foreign_line(self, doc: str = "OTHERS-1", amount: str = "5.00", acct: str = "60100") -> None:
        self.general_lines.append({"id": _gid("foreign", doc), "journalId": self.journal_batch_id, "accountType": "G/L Account", "accountNumber": acct,
                                   "postingDate": "2026-03-12", "documentNumber": doc, "amount": Decimal(amount), "description": "someone else's draft"})


# ── parity harness views (read the fake's STORE directly, never through the provider) ─────────────────────
_PNL = frozenset({"Income", "Expense", "Cost of Goods Sold"})


def parity_accounts() -> "core.Accounts":
    return core.Accounts(bank="10100", clearing="10200", fees="60100", refunds="10300", dispute_hold="10400", adjustment="29900")


def parity_store_views(fake: FakeBusinessCentral, acct: "core.Accounts") -> Dict[str, Any]:
    def seed(sc: Any) -> None:
        paid: Dict[str, int] = {}
        for p in sc.payments:
            paid[p.invoice_ref] = paid.get(p.invoice_ref, 0) + p.amount
        custs: Dict[str, str] = {}
        by_ref: Dict[str, dict] = {}
        for n, i in enumerate(sc.invoices, 1):
            cno = custs.setdefault(i.customer, f"C{10000 + len(custs)}")
            remaining = i.amount - paid.get(i.ref, 0)
            inv = {"id": _gid("inv", i.ref), "number": i.ref, "customerNumber": cno, "customerName": i.customer, "currencyCode": "",
                   "invoiceDate": i.issued, "postingDate": i.issued, "totalAmountIncludingTax": core.minor_to_dec(i.amount),
                   "remainingAmount": core.minor_to_dec(remaining), "status": "Paid" if remaining == 0 else "Open"}
            fake.invoices[inv["id"]] = inv
            by_ref[i.ref] = inv
            fake.cust_ledger.append({"id": _gid("cle-inv", i.ref), "entryNumber": 100 + n, "customerNumber": cno, "documentType": "Invoice",
                                     "documentNumber": i.ref, "externalDocumentNumber": "", "description": "", "postingDate": i.issued,
                                     "amount": core.minor_to_dec(i.amount), "remainingAmount": core.minor_to_dec(remaining), "open": remaining != 0,
                                     "closedByEntryNo": 0, "appliesToDocNo": ""})
        for n, p in enumerate(sc.payments, 1):
            inv_entry = next(e for e in fake.cust_ledger if e["documentType"] == "Invoice" and e["documentNumber"] == p.invoice_ref)
            pay_no = 300 + n
            fake.cust_ledger.append({"id": _gid("cle-pay", p.id), "entryNumber": pay_no, "customerNumber": inv_entry["customerNumber"], "documentType": "Payment",
                                     "documentNumber": p.id, "externalDocumentNumber": "", "description": "", "postingDate": p.received,
                                     "amount": -core.minor_to_dec(p.amount), "remainingAmount": Decimal("0.00"), "open": False,
                                     "closedByEntryNo": inv_entry["entryNumber"], "appliesToDocNo": ""})
            if inv_entry["remainingAmount"] == 0:
                inv_entry["closedByEntryNo"] = pay_no
        for n, cn in enumerate(sc.credit_notes, 1):
            inv = by_ref[cn["invoice_ref"]]
            fake.cust_ledger.append({"id": _gid("cle-cm", cn["ref"]), "entryNumber": 700 + n, "customerNumber": inv["customerNumber"], "documentType": "Credit Memo",
                                     "documentNumber": cn["ref"], "externalDocumentNumber": "", "description": f"redevops:credit-for={cn['invoice_ref']};",
                                     "postingDate": cn["issued"], "amount": -core.minor_to_dec(cn["amount"]), "remainingAmount": -core.minor_to_dec(cn["amount"]),
                                     "open": True, "closedByEntryNo": 0, "appliesToDocNo": cn["invoice_ref"]})
        fake.bank_ledger.append({"id": _gid("bank", sc.payout_id), "entryNumber": 40, "bankAccountNumber": "10100", "postingDate": sc.payout_date,
                                 "documentNumber": "BANK-1", "externalDocumentNumber": sc.payout_id, "description": f"Stripe deposit redevops:payout={sc.payout_id};",
                                 "amount": core.minor_to_dec(sc.payout.bank_deposit), "open": False})

    def minor(d: Any) -> int:
        return core.to_minor(d)

    def lines_of(rows: List[dict]) -> List["ac.LedgerLine"]:
        out = []
        for r in rows:
            net = minor(r["debitAmount"]) - minor(r["creditAmount"])
            inv, src = core.parse_tag(r["description"])
            out.append(ac.LedgerLine(acct.role_of(r["accountNumber"]), ac.DEBIT if net > 0 else ac.CREDIT, abs(net), inv, src))
        return out

    def rows_for(payout_id: str) -> List[dict]:
        docno = core.doc_number(core.DOC_PREFIX_CLEARING, payout_id)
        return [r for r in fake.gl if r["documentNumber"] == docno]

    def invoice_outstanding(ref: str) -> int:
        inv = next(i for i in fake.invoices.values() if i["number"] == ref)
        credit = sum(-minor(e["remainingAmount"]) for e in fake.cust_ledger
                     if e["documentType"] == "Credit Memo" and e["open"] and e["appliesToDocNo"] == ref)
        settled = sum(l.amount for l in lines_of([r for r in fake.gl if r["documentNumber"].startswith(core.DOC_PREFIX_CLEARING)])
                      if l.role == ac.REFUND_SETTLEMENT and l.side == ac.DEBIT and l.invoice_ref == ref)
        return minor(inv["remainingAmount"]) - credit + settled

    return {"seed": seed, "ledger_lines": lambda pid: lines_of(rows_for(pid)),
            "entry_count": lambda pid: 1 if rows_for(pid) else 0, "invoice_outstanding": invoice_outstanding,
            "pnl_roles": lambda pid: {l.role for l in lines_of(rows_for(pid)) if fake.accounts[acct.account_for(l.role)][1] in _PNL}}
