"""ERPNext as an ACCOUNTING BACKEND for the payout-reconciliation workflow (the second supported backend).

Implements :mod:`agentic_os.integration.accounting_contract` over Frappe's REST API:

  reads   invoice      Sales Invoice (by name == the business document number)          -> exact minor units
          payment      Payment Entry Reference rows allocating to an invoice
          deposit      Bank Transaction whose ``reference_number`` is the payout id
          journal_entry the clearing Journal Entry, found by its ``[je:<id>]`` tag, read back from the STORED
                       document (docstatus, rows), never from the write reply
  writes  journal_entry through an injected ``poster`` ONLY. The poster is the governed ``books.post_payment_entry``
                       capability (apps/books/core.py), which stages without an approval, is idempotent and reads
                       the posted entry back. This provider holds no write path of its own, so it cannot post
                       around the approval gate. Nothing here is told to run against a real ERPNext.

The shared, pure pieces (account-role validation, Journal Entry row building, ledger-line extraction) live in this
module and are imported by apps/books/core.py, so the posted document and the read-back use one mapping.

Status: fixture-tested against :mod:`erpnext_fake` only. No real ERPNext (and no recorded real response) has been
used; field names follow ``apps/books/core.py`` and Frappe's documented REST shape and are unconfirmed against a
live site (see docs/connectors/erpnext-accounting-backend.md).
"""
from __future__ import annotations

import json as _json
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional
from urllib.parse import quote, urlencode

from ..accounting_contract import (
    ADJUSTMENT, BANK, CREDIT, DEBIT, DISPUTE_HOLD, OTHER, PROCESSOR_CLEARING, PROCESSOR_FEES, REFUND_SETTLEMENT,
    BackendHarness, BackendUnderTest, ClearingEntry, LedgerLine, build_clearing_entry, journal_observation_fields,
    to_minor, decimal_str,
)
from ..contracts import Observation
from ..provider import ActionResult, IntegrationError, IntegrationErrorCode
from .erpnext import ErpnextIntegrationProvider
from .http import http_json, status_to_error

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,139}$")
_ROW_TAG = re.compile(r"\[(role|inv|src)=([^\]]*)\]")
_MAX_ROWS = 200


def valid_name(value: Any) -> bool:
    return isinstance(value, str) and bool(_NAME.fullmatch(value)) and ".." not in value


# ── account roles -> this company's chart of accounts ───────────────────────────────────────────────────
@dataclass(frozen=True)
class PayoutAccounts:
    """role -> ERPNext account name. Configuration, never caller input: a mission must not be able to redirect a
    payout entry to an arbitrary account."""
    by_role: Mapping[str, str]

    @classmethod
    def from_json(cls, text: str) -> "PayoutAccounts":
        data = _json.loads(text) if text else {}
        if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            raise ValueError("payout accounts must be a JSON object of role -> account name")
        return cls(data)

    def role_of(self, account: str) -> str:
        return next((r for r, a in self.by_role.items() if a == account), OTHER)

    def problems(self, chart: Mapping[str, Mapping], roles_used: "set[str]") -> list:
        """Why this mapping must not be used for an entry that touches ``roles_used`` (empty list = usable)."""
        out: list[str] = []
        names = [self.by_role.get(r) for r in roles_used]
        for r in sorted(roles_used):
            acct = self.by_role.get(r)
            info = chart.get(acct or "")
            if not acct:
                out.append(f"no account configured for role {r!r}")
            elif info is None:
                out.append(f"{r}: account {acct!r} not in the chart of accounts")
            elif int(info.get("is_group") or 0):
                out.append(f"{r}: account {acct!r} is a group account")
            else:
                root, atype = info.get("root_type"), info.get("account_type")
                if r == PROCESSOR_FEES and root != "Expense":
                    out.append(f"{r}: {acct!r} must be an Expense account")
                if r != PROCESSOR_FEES and root in ("Income", "Expense"):
                    out.append(f"{r}: {acct!r} is {root}; the payout entry may recognise only processor fees as P&L")
                if atype in ("Receivable", "Payable") and r != REFUND_SETTLEMENT:
                    out.append(f"{r}: {acct!r} is a party account ({atype}); only refund_settlement may use one")
                if r == REFUND_SETTLEMENT and atype != "Receivable":
                    out.append(f"{r}: {acct!r} must be the Receivable account the credit note sits on")
                if r == BANK and atype not in ("Bank", "Cash"):
                    out.append(f"{r}: {acct!r} is not a Bank/Cash account")
        if len({n for n in names if n}) != len([n for n in names if n]):
            out.append("two roles map to the same account; read-back could not tell them apart")
        return out


def row_remark(line: LedgerLine) -> str:
    return f"[role={line.role}]" + (f"[inv={line.invoice_ref}]" if line.invoice_ref else "") + \
        (f"[src={line.source_id}]" if line.source_id else "")


def entry_remark(entry: ClearingEntry, token: str = "", req_hash: str = "") -> str:
    return f"Payout clearing {entry.payout_id} [je:{entry.entry_id}]" + \
        (f"[{token}][req:{req_hash}]" if token else "")


def journal_rows(entry: ClearingEntry, accounts: PayoutAccounts, chart: Mapping[str, Mapping],
                 invoice_customers: Mapping[str, str]) -> list:
    """The Journal Entry ``accounts`` child rows for ``entry``. Amounts are exact Decimals rendered as JSON numbers
    (<= 2 dp, so they round-trip). A refund settlement row carries party + Sales Invoice reference so it settles
    that invoice's credit note; every row carries a ``[role=..][inv=..][src=..]`` tag for read-back."""
    rows = []
    for ln in entry.lines:
        acct = accounts.by_role[ln.role]
        amount = float(decimal_str(ln.amount, entry.currency))
        row: dict[str, Any] = {"account": acct,
                               "debit_in_account_currency": amount if ln.side == DEBIT else 0,
                               "credit_in_account_currency": amount if ln.side == CREDIT else 0,
                               "user_remark": row_remark(ln)}
        if (chart.get(acct) or {}).get("account_type") == "Receivable":
            cust = invoice_customers.get(ln.invoice_ref)
            if not cust:
                raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED,
                                       f"invoice {ln.invoice_ref!r} for the refund settlement was not found")
            row.update(party_type="Customer", party=cust, reference_type="Sales Invoice", reference_name=ln.invoice_ref)
        rows.append(row)
    return rows


def ledger_lines(doc: Mapping, accounts: PayoutAccounts, currency: str) -> list:
    """Stored Journal Entry document -> contract ledger lines (exact minor units)."""
    out = []
    for row in (doc.get("accounts") or [])[:_MAX_ROWS]:
        tags = dict(_ROW_TAG.findall(str(row.get("user_remark") or "")))
        debit = to_minor(row.get("debit_in_account_currency") or 0, currency)
        credit = to_minor(row.get("credit_in_account_currency") or 0, currency)
        for side, amt in ((DEBIT, debit), (CREDIT, credit)):
            if amt:
                out.append(LedgerLine(accounts.role_of(str(row.get("account"))), side, amt,
                                      str(row.get("reference_name") or tags.get("inv", "")), tags.get("src", "")))
    return out


# ── the provider ────────────────────────────────────────────────────────────────────────────────────────
Poster = Callable[[dict], Mapping]


class ErpnextAccountingProvider(ErpnextIntegrationProvider):
    """Accounting-contract reads over Frappe REST; posting only through the injected governed ``poster``."""
    provider = "erpnext"
    _caps = ("billing.invoice.read", "billing.payment.read", "accounting.journal.create", "accounting.ledger.read",
             "object.read")

    def __init__(self, base_url: str, *, token: str = "", transport=http_json, accounts: PayoutAccounts,
                 poster: Optional[Poster] = None, currency: str = "usd"):
        super().__init__(base_url, token=token, transport=transport)
        self._accounts = accounts
        self._currency = currency.lower()           # the company (ledger) currency; entries are single-currency
        self._poster = poster

    # -- transport helpers (untrusted responses: shape-checked, bounded) --
    def _get(self, doctype: str, name: str = "", params: Optional[dict] = None) -> Any:
        path = f"/api/resource/{quote(doctype, safe='')}" + (f"/{quote(name, safe='')}" if name else "")
        if params:
            path += "?" + urlencode({k: (v if isinstance(v, str) else _json.dumps(v)) for k, v in params.items()})
        status, resp = self._t("GET", f"{self._base}{path}", self._headers(), None)
        if status == 404:
            return None
        err = status_to_error(status)
        if err:
            raise IntegrationError(err, f"erpnext read {doctype} (http {status})")
        data = resp.get("data") if isinstance(resp, dict) else None
        if name:
            if not isinstance(data, dict):
                raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, f"erpnext {doctype} body is not an object")
            return data
        if not isinstance(data, list) or len(data) > 5000:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, f"erpnext {doctype} list is not a bounded list")
        return [r for r in data if isinstance(r, dict)]

    def _minor(self, value: Any, currency: str) -> int:
        try:
            return to_minor(value or 0, currency)
        except ValueError as e:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, f"erpnext amount unusable: {e}") from None

    # -- contract reads --
    def read_object(self, object_type: str, external_id: str) -> Optional[Observation]:
        if object_type == "journal_entry":
            return self._read_entry(external_id)
        if object_type == "invoice":
            if not valid_name(external_id):
                return None
            doc = self._get("Sales Invoice", external_id)
            if doc is None or int(doc.get("docstatus") or 0) == 2:
                return None
            cur = str(doc.get("currency") or "").lower()
            return self._obs("invoice", {
                "id": str(doc.get("name", external_id)), "customer": str(doc.get("customer") or ""), "currency": cur,
                "amount": self._minor(doc.get("grand_total"), cur), "outstanding": self._minor(doc.get("outstanding_amount"), cur),
                "status": str(doc.get("status") or "")})
        return super().read_object(object_type, external_id)

    def search_objects(self, object_type: str, query: dict) -> list:
        if object_type == "deposit":
            ref = str(query.get("payout_ref") or "")
            if not valid_name(ref):
                return []
            rows = self._get("Bank Transaction", params={
                "fields": ["name", "reference_number", "deposit", "currency", "docstatus"],
                "filters": [["reference_number", "=", ref], ["docstatus", "=", 1]], "limit_page_length": 0})
            return [self._obs("deposit", {
                "id": str(r.get("name", "")), "payout_ref": ref, "currency": str(r.get("currency") or "").lower(),
                "amount": self._minor(r.get("deposit"), str(r.get("currency") or "usd"))}) for r in rows
                if r.get("reference_number") == ref]
        if object_type == "payment":
            ref = str(query.get("invoice_ref") or "")
            if not valid_name(ref):
                return []
            kids = self._get("Payment Entry Reference", params={
                "parent": "Payment Entry", "fields": ["parent", "reference_name", "allocated_amount"],
                "filters": [["reference_name", "=", ref]], "limit_page_length": 0})
            out = []
            for k in kids:
                pe = self._get("Payment Entry", str(k.get("parent", ""))) if valid_name(k.get("parent")) else None
                if pe is None or int(pe.get("docstatus") or 0) != 1:
                    continue
                out.append(self._obs("payment", {"id": str(pe.get("name")), "invoice_ref": ref,
                                                 "currency": "", "amount": self._minor(k.get("allocated_amount"), "usd")}))
            return out
        return super().search_objects(object_type, query)

    def _read_entry(self, entry_id: str) -> Optional[Observation]:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,140}", str(entry_id)):
            return None
        tag = f"[je:{entry_id}]"
        rows = self._get("Journal Entry", params={
            "fields": ["name", "docstatus", "user_remark"],
            "filters": [["user_remark", "like", f"%{tag}%"], ["docstatus", "!=", 2]], "limit_page_length": 0})
        rows = [r for r in rows if tag in str(r.get("user_remark") or "")]      # SQL LIKE treats '_' as a wildcard
        if not rows:
            return None
        if len(rows) > 1:
            raise IntegrationError(IntegrationErrorCode.CONFLICT, f"more than one live Journal Entry carries {tag}")
        doc = self._get("Journal Entry", str(rows[0]["name"]))
        if doc is None:
            return None
        m = re.search(r"Payout clearing (\S+) ", str(doc.get("user_remark") or ""))
        cur = self._currency
        return self._obs("journal_entry", {
            **journal_observation_fields(entry_id, m.group(1) if m else "", cur, ledger_lines(doc, self._accounts, cur),
                                         posted=int(doc.get("docstatus") or 0) == 1),
            "erpnext_name": str(doc.get("name"))})

    # -- the one write: through the governed capability --
    def create_object(self, object_type: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        if object_type != "journal_entry":
            raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED,
                                   f"erpnext accounting backend does not create {object_type!r}")
        entry = build_clearing_entry(fields)               # refuses anything that is not a safe balanced entry
        if self._poster is None:
            raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED,
                                   "no governed poster configured (books.post_payment_entry)")
        res = self._poster({"entry": dict(fields), "idempotency_key": idempotency_key or entry.payout_id})
        status = str((res or {}).get("status", ""))
        if status != "done":
            code = (IntegrationErrorCode.PERMISSION_DENIED if status in ("pending_approval", "denied")
                    else IntegrationErrorCode.VALIDATION_FAILED)
            raise IntegrationError(code, f"books.post_payment_entry {status or 'failed'}: {str((res or {}).get('error', ''))[:200]} {str((res or {}).get('reason', ''))[:200]}".rstrip())
        return ActionResult(ok=True, external_id=entry.entry_id, idempotency_key=idempotency_key)

    def update_object(self, *a, **k):
        raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED, "erpnext accounting backend is read + governed-post only")

    def execute_action(self, *a, **k):
        raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED, "erpnext accounting backend is read + governed-post only")


# ── parity harness (fake ERPNext + the real governed books capability) ──────────────────────────────────
def parity_backend() -> BackendHarness:
    from . import erpnext_fake as fk
    import books.operator as _books_operator                         # ImportError -> reported as skipped

    def make() -> BackendUnderTest:
        # resolved per call, through the operator module: another test may have re-imported ``books`` since, and the
        # operator must be built from, and patched through, the SAME core module object
        import importlib
        _bop = importlib.import_module("books.operator")
        core, build_books_operator = _bop.core, _bop.build_books_operator
        fake = fk.FakeFrappe()
        accounts = PayoutAccounts(fk.ROLE_ACCOUNTS)
        saved = {k: getattr(core, k) for k in ("httpx", "ERPNEXT_URL", "ERPNEXT_API_KEY", "ERPNEXT_API_SECRET",
                                                "COMPANY", "COMPANY_CURRENCY", "PAYOUT_ACCOUNTS")}
        core.httpx, core.ERPNEXT_URL, core.ERPNEXT_API_KEY, core.ERPNEXT_API_SECRET = fake.httpx(), fk.BASE_URL, "k", "s"
        core.COMPANY, core.COMPANY_CURRENCY, core.PAYOUT_ACCOUNTS = fk.COMPANY, "USD", dict(fk.ROLE_ACCOUNTS)
        op = build_books_operator()
        # inputs carry the idempotency key (the core dedupes on it); the runtime-delivered approval is simulated
        poster = lambda body: op.invoke("books.post_payment_entry", {**body, "_approval": {"approved": True}})   # noqa: E731
        provider = ErpnextAccountingProvider(fk.BASE_URL, token="k:s", transport=fake.transport, accounts=accounts,
                                             poster=poster)

        def seed(sc) -> None:
            paid = {i.ref: 0 for i in sc.invoices}
            for p in sc.payments:
                fake.add_payment(p.id, f"Customer of {p.invoice_ref}", p.invoice_ref, p.amount)
                paid[p.invoice_ref] += p.amount
            for i in sc.invoices:
                fake.add_invoice(i.ref, f"Customer of {i.ref}", i.amount, i.amount - paid[i.ref])
            for cn in sc.credit_notes:
                inv = fake.docs["Sales Invoice"][cn["invoice_ref"]]
                out = fk._d(inv["outstanding_amount"]) - fk._d(cn["amount"]) / 100
                inv["outstanding_amount"], inv["status"] = float(out), fake._si_status(out)
                fake.add_invoice(cn["ref"], inv["customer"], -cn["amount"], 0, is_return=True, against=cn["invoice_ref"])
            fake.add_bank_transaction(f"BT-{sc.payout_id}", sc.payout_id, sc.payout.bank_deposit)

        def live(pid):
            return [je for je in fake.docs["Journal Entry"].values()
                    if je["docstatus"] != 2 and f"Payout clearing {pid} " in je.get("user_remark", "")]

        def lines(pid):
            return [ln for je in live(pid) for ln in ledger_lines(je, accounts, "usd")]

        def close() -> None:
            for k, v in saved.items():
                setattr(core, k, v)

        return BackendUnderTest(
            accounting=provider, seed=seed, ledger_lines=lines, entry_count=lambda pid: len(live(pid)),
            invoice_outstanding=lambda ref: to_minor(fake.docs["Sales Invoice"][ref]["outstanding_amount"], "usd"),
            pnl_roles=lambda pid: {ln.role for ln in lines(pid)
                                   if fake.accounts[accounts.by_role[ln.role]]["root_type"] in ("Income", "Expense")},
            close=close, extras={"fake": fake, "core": core, "op": op})

    return BackendHarness("erpnext", make, live_verified=False,
                          notes="fixture-tested against a stateful fake Frappe; never run against a real ERPNext")
