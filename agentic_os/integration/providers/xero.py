"""Xero — an IntegrationProvider for accountants: reads, plus RECONCILIATION-READY writes behind an approval gate.

    run_payout_reconciliation(stripe, bank=<statement-file provider>, accounting=XeroIntegrationProvider(...), payout_id)

WHAT XERO CANNOT DO, AND WHAT THIS DOES INSTEAD (verified against Xero's own OpenAPI spec; see docs/XERO_INTEGRATION.md)
  * The Accounting API has no call to reconcile, match or mark a bank statement line, and does not expose unreconciled statement
    lines. So this provider never reconciles. It posts entries a person can match in Xero's reconcile screen, proves they exist
    and balance, and later READS ``IsReconciled`` to show that the person did it. It refuses to send ``IsReconciled`` itself
    (Xero lets conversion apps set it; that would mark entries "reconciled" with no bank line behind them). Xero's terms (cl. 29)
    also ban bots that simulate user actions, so nothing automates the reconcile screen.

Where this provider cannot conform to :mod:`agentic_os.integration.accounting_contract`, and how:
  ``deposit``        NOT SERVED by Xero (unreconciled statement lines are not in the API). ``search_objects("deposit")`` answers from
                     an injected ``deposit_source`` (the accountant's bank file / a bank provider); without one it refuses loudly. The
                     workflow already takes ``bank`` separately; pass the statement-file provider there.
  ``journal_entry``  is a RECEIVE **bank transaction** on the bank account, not a manual journal: Xero cannot match a manual-journal
                     bank line to a statement line, and a bank transaction is what Find & Match offers. Same lines, same roles, same
                     read-back (bank debit = the transaction total; positive lines credit their account; negative lines debit it).
  ``invoice``        ``outstanding`` = Xero ``AmountDue`` net of the remaining credit on credit notes tagged
                     ``redevops:credit-for=<invoice number>;`` in their Reference, plus refund settlements this provider posted.
  Every created object carries ``reconciliation: {state: awaiting_human_reconciliation, human_action_required: true}`` until Xero
  reports ``IsReconciled``.

Writes (tier 3, each needs ``approval(action, fingerprint)`` covering exactly that content; the default denies everything):
  ``accounting.bank_transaction.create`` (the payout entry, also via ``create_object("journal_entry")``),
  ``accounting.payment.create`` (an AUTHORISED invoice paid from a bank account), ``accounting.manual_journal.create`` (non-bank
  accounts only), ``accounting.credit_note.create``. All idempotent (``Idempotency-Key`` + a deterministic Reference looked up before
  and after), all read back by a fresh GET and a second list. There is no update, delete, void, write-off or reconcile path.

Auth: OAuth2 authorization code with ``offline_access``; refresh tokens ROTATE (persisted before use, never printed); the tenant id
comes from ``GET /connections``. Custom Connections (client credentials, one organisation) are a Xero alternative and are not needed.
Environment: ``XERO_CLIENT_ID``/``_SECRET``, ``XERO_TENANT_ID``, ``XERO_REFRESH_TOKEN`` (first-run bootstrap only),
``XERO_TOKEN_STORE_PATH``, ``XERO_ACCOUNT_BANK|CLEARING|FEES|REFUNDS|DISPUTE_HOLD|ADJUSTMENT``, optional ``XERO_CONTACT_ID`` (the
processor as a Xero contact), ``XERO_BASE_CURRENCY`` (default usd).

FIXTURE-VERIFIED ONLY. Tested against synthetic fixtures and a stateful fake of Xero's documented protocol; nothing here has been
run against a live Xero organisation or the Demo Company.
"""
from __future__ import annotations

import datetime
import os
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .. import accounting_contract as ac
from ..contracts import Observation, _now
from ..provider import ActionResult, IntegrationError, IntegrationErrorCode, ProviderHealth
from . import xero_core as core
from .xero_wire import http_request

Approval = Callable[[str, str], bool]
DepositSource = Callable[[str], List[Dict[str, Any]]]
_CREDIT_TAG = "redevops:credit-for="

ACT_BANK_TXN, ACT_PAYMENT, ACT_JOURNAL, ACT_CREDIT_NOTE = (
    "accounting.bank_transaction.create", "accounting.payment.create", "accounting.manual_journal.create", "accounting.credit_note.create")
READ_CAPS = tuple(f"accounting.{k}.read" for k in core.READ_ENTITIES) + ("accounting.reconciliation.status.read",)
WRITE_CAPS = (ACT_BANK_TXN, ACT_PAYMENT, ACT_JOURNAL, ACT_CREDIT_NOTE)


def deny_all(action: str, fingerprint: str) -> bool:
    return False


def approve_fingerprints(*fingerprints: str) -> Approval:
    """An approval covering exactly the listed fingerprints (what a signed approval token resolves to)."""
    allowed = frozenset(fingerprints)
    return lambda action, fp: action in WRITE_CAPS and fp in allowed


def _err(e: core.XeroError) -> IntegrationError:
    try:
        code = IntegrationErrorCode(e.code)
    except ValueError:
        code = IntegrationErrorCode.UNKNOWN
    return IntegrationError(code, e.detail)


def _post_form(request: Callable) -> core.PostForm:
    def post(url: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Any]:
        try:
            st, _h, data = request("POST", url, headers, body)
            return st, data
        except TimeoutError:
            return 0, {}
    return post


def _today() -> str:
    return datetime.date.today().isoformat()


class XeroIntegrationProvider:
    provider = "xero"

    def __init__(self, *, client: core.XeroClient, accounts: core.Accounts, approval: Approval = deny_all, txn_date: str = "",
                 contact_id: str = "", deposit_source: Optional[DepositSource] = None, today: Callable[[], str] = _today):
        self._c, self._acc, self._approval = client, accounts, approval
        self._txn_date, self._contact, self._deposits, self._today = txn_date, contact_id, deposit_source, today

    @classmethod
    def from_env(cls, *, accounts: Optional[core.Accounts] = None, approval: Approval = deny_all,
                 store: Optional[core.TokenStore] = None, request: Callable = http_request, env: Optional[Mapping[str, str]] = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time,
                 deposit_source: Optional[DepositSource] = None, today: Callable[[], str] = _today) -> "XeroIntegrationProvider":
        e = os.environ if env is None else env
        try:
            tenant = core.check_guid(e.get("XERO_TENANT_ID", ""), "XERO_TENANT_ID")
            client_id, secret = e.get("XERO_CLIENT_ID", ""), e.get("XERO_CLIENT_SECRET", "")
            if not client_id or not secret:
                raise core.XeroError("auth_revoked", "set XERO_CLIENT_ID and XERO_CLIENT_SECRET")
            if accounts is None:
                accounts = core.Accounts(
                    bank=e.get("XERO_ACCOUNT_BANK", ""), clearing=e.get("XERO_ACCOUNT_CLEARING", ""), fees=e.get("XERO_ACCOUNT_FEES", ""),
                    refunds=e.get("XERO_ACCOUNT_REFUNDS", ""), dispute_hold=e.get("XERO_ACCOUNT_DISPUTE_HOLD", ""),
                    adjustment=e.get("XERO_ACCOUNT_ADJUSTMENT", ""), home_currency=e.get("XERO_BASE_CURRENCY", "usd"))
        except core.XeroError as err:
            raise _err(err) from None
        if store is None:
            default = os.path.join(os.path.expanduser("~"), ".config", "redevops", f"xero-{tenant}.json")
            store = core.FileTokenStore(e.get("XERO_TOKEN_STORE_PATH") or default)
        tokens = core.XeroTokenManager(client_id=client_id, client_secret=lambda: secret, store=store, post_form=_post_form(request),
                                       bootstrap_refresh_token=lambda: e.get("XERO_REFRESH_TOKEN", ""), clock=clock)
        client = core.XeroClient(tokens=tokens, request=request, tenant_id=tenant, sleep=sleep)
        return cls(client=client, accounts=accounts, approval=approval, contact_id=e.get("XERO_CONTACT_ID", ""),
                   deposit_source=deposit_source, today=today)

    # ── contract ────────────────────────────────────────────────────────────────────────────────────────
    def describe_capabilities(self) -> Tuple[str, ...]:
        """Vendor-neutral names only where honest: Xero has no ``accounting.journal.create`` here (the payout entry is a bank
        transaction) and no deposit read. Xero-specific names are in :data:`READ_CAPS` / :data:`WRITE_CAPS`."""
        return ("accounting.ledger.read", "billing.invoice.read", "billing.payment.read", "object.read", "object.create")

    def health(self) -> ProviderHealth:
        try:
            self._c.list("account")
            return ProviderHealth(self.provider, healthy=True, auth_ok=True)
        except core.XeroError as e:
            return ProviderHealth(self.provider, healthy=e.code not in ("provider_unavailable", "timeout", "rate_limited"),
                                  auth_ok=e.code not in ("auth_expired", "auth_revoked", "permission_denied"), detail=e.code)

    def read_object(self, object_type: str, external_id: str) -> Optional[Observation]:
        ref = str(external_id)
        try:
            if object_type == "invoice":
                raw = self._find_invoice(ref)
                return None if raw is None else self._obs(object_type, self._invoice_view(raw))
            if object_type == "journal_entry" and ref.startswith("je_"):
                rows = core._find_payout_entries(self._c, self._acc, ref[3:])
                live = [r for r in rows if r.get("Status") != "DELETED"]
                if len(live) > 1:
                    raise core.XeroError("conflict", "more than one bank transaction carries this payout's Reference")
                return self._obs(object_type, core.normalise_bank_transaction(live[0], accounts=self._acc)) if live else None
            kind = self._kind(object_type)
            raw = self._c.get(kind, ref[3:] if ref.startswith("id:") else ref)
            return None if raw is None else self._obs(object_type, self._norm(kind, raw))
        except core.XeroError as e:
            raise _err(e) from None

    def search_objects(self, object_type: str, query: Mapping[str, Any]) -> List[Observation]:
        q = dict(query)
        try:
            if object_type == "deposit":
                if self._deposits is None:
                    raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED,
                                           "Xero does not expose bank statement lines or deposits; supply a deposit_source "
                                           "(the accountant's bank file) and pass it as the workflow's bank provider")
                return [self._obs("deposit", d) for d in self._deposits(str(q.get("payout_ref", "")))]
            kind = self._kind(object_type)
            if object_type == "payment" and "invoice_ref" in q:
                return [self._obs("payment", f) for f in self._payments_for(str(q["invoice_ref"]))]
            where = {k: v for k, v in q.items() if k != "invoice_ref"}
            return [self._obs(object_type, self._norm(kind, r)) for r in self._c.list(kind, where, all_pages=True)]
        except core.XeroError as e:
            raise _err(e) from None

    def create_object(self, object_type: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        """Post the payout entry (``journal_entry``): ONE balanced, reconciliation-ready RECEIVE bank transaction. A refused or
        failed write RAISES (the Obligation engine records a durable ACTION_FAILED exception and nothing is claimed)."""
        if object_type != "journal_entry":
            return ActionResult(ok=False, error=IntegrationErrorCode.PERMISSION_DENIED,
                                detail=f"xero provider creates only the payout entry via create_object, not {object_type!r}; "
                                       "use execute_action for payments, manual journals and credit notes")
        try:
            plan = core.plan_from_fields(fields, home_currency=self._acc.home_currency, txn_date=self._txn_date, contact_id=self._contact)
            contract = ac.build_clearing_entry(fields)                       # R1: exactly the entry the contract describes
            if sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in contract.lines) != \
                    sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in plan.lines):
                raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, "connector policy has drifted from the accounting contract")
            fp = plan.fingerprint(self._acc)
            self._require_approval(ACT_BANK_TXN, fp)
            res = core.post_ready_entry(self._c, self._acc, plan)
        except core.XeroError as e:
            raise _err(e) from None
        return ActionResult(ok=True, external_id=res["id"], fields={**res["entry"], "created": res["created"], "fingerprint": fp},
                            idempotency_key=idempotency_key)

    def update_object(self, object_type: str, external_id: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        return ActionResult(ok=False, error=IntegrationErrorCode.PERMISSION_DENIED,
                            detail="xero provider has no update, delete, void, write-off or reconcile path")

    def execute_action(self, capability: str, inputs: dict, *, idempotency_key: str = "") -> ActionResult:
        f = dict(inputs.get("fields", inputs))
        try:
            if capability == ACT_BANK_TXN:
                return self.create_object("journal_entry", f, idempotency_key=idempotency_key)
            if capability == ACT_PAYMENT:
                plan = core.payment_plan_from_fields(f)
                self._require_approval(capability, plan.fingerprint())
                res = core.post_payment(self._c, plan)
                return ActionResult(ok=True, external_id=res["id"], fields={**res["payment"], "created": res["created"], "fingerprint": plan.fingerprint()},
                                    idempotency_key=idempotency_key)
            if capability == ACT_JOURNAL:
                jp = core.journal_plan_from_fields(f)
                self._require_approval(capability, jp.fingerprint())
                res = core.post_manual_journal(self._c, jp)
                return ActionResult(ok=True, external_id=res["id"], fields={**res["journal"], "created": res["created"], "fingerprint": jp.fingerprint()},
                                    idempotency_key=idempotency_key)
            if capability == ACT_CREDIT_NOTE:
                cp = core.credit_note_plan_from_fields(f)
                self._require_approval(capability, cp.fingerprint())
                res = core.post_credit_note(self._c, cp)
                return ActionResult(ok=True, external_id=res["id"], fields={**res["credit_note"], "created": res["created"], "fingerprint": cp.fingerprint()},
                                    idempotency_key=idempotency_key)
            if capability == "accounting.reconciliation.status.read":
                return ActionResult(ok=True, fields=self.reconciliation_status(str(f.get("bank_transaction_id", "")), confirmed_by=str(f.get("confirmed_by", "")),
                                                                                  note=str(f.get("note", ""))))
        except core.XeroError as e:
            raise _err(e) from None
        return ActionResult(ok=False, error=IntegrationErrorCode.VALIDATION_FAILED, detail=f"unsupported capability {capability!r}")

    def verify_action(self, object_type: str, external_id: str) -> Optional[Observation]:
        """Independent read-back: a fresh GET of the entity, never the write response."""
        return self.read_object(object_type, external_id)

    # ── the human-confirmation read ─────────────────────────────────────────────────────────────────────
    def reconciliation_status(self, bank_transaction_id: str, *, confirmed_by: str = "", note: str = "",
                              plan: Optional[core.ClearingPlan] = None) -> Dict[str, Any]:
        """READ ONLY. ``reconciled_in_xero`` only when Xero reports ``IsReconciled``; a person's say-so without it stays
        ``awaiting_human_reconciliation``. Never writes to Xero."""
        try:
            return core.confirm_human_reconciliation(self._c, self._acc, bank_transaction_id, plan=plan, confirmed_by=confirmed_by, note=note)
        except core.XeroError as e:
            raise _err(e) from None

    # ── contract-shaped views ───────────────────────────────────────────────────────────────────────────
    def _require_approval(self, action: str, fingerprint: str) -> None:
        if not self._approval(action, fingerprint):
            raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED, f"approval required for {action} fingerprint {fingerprint}")

    def _find_invoice(self, ref: str) -> Optional[Dict[str, Any]]:
        if ref.startswith("id:"):
            return self._c.get("invoice", ref[3:])
        rows = self._c.list("invoice", {"InvoiceNumber": ref})
        rows = [r for r in rows if core.clean_text(r.get("InvoiceNumber"), 100) == ref]
        if len(rows) > 1:
            raise core.XeroError("conflict", f"invoice number {ref!r} is ambiguous")
        return rows[0] if rows else None

    def _invoice_view(self, raw: Mapping[str, Any]) -> Dict[str, Any]:
        base = core.normalise_entity("invoice", raw)
        ref = base.get("number") or base["id"]
        cust = base.get("contact", "")
        credit = 0
        if cust and base.get("number"):
            for cn in self._c.list("credit_note", {"Contact.ContactID": core.Guid(cust)}, all_pages=True):
                if cn.get("Status") in ("AUTHORISED", "PAID") and f"{_CREDIT_TAG}{ref};" in core.clean_text(cn.get("Reference"), 400):
                    credit += core.normalise_entity("credit_note", cn).get("remaining_credit", 0)
        settled = sum(l["amount"] for je in self._our_entries() for l in je["lines"]
                      if l["role"] == core.REFUND_SETTLEMENT and l["side"] == core.DEBIT and l["invoice_ref"] == ref)
        due = base.get("amount_due", 0)
        outstanding = due - credit + settled
        return {"id": ref, "xero_id": base["id"], "customer": cust, "currency": base.get("currency", self._acc.home_currency.lower()),
                "amount": base.get("amount", 0), "amount_due": due, "credit_held": credit, "settled": settled, "outstanding": outstanding,
                "status_xero": base.get("status", ""), "status": "Paid" if outstanding == 0 else ("Unpaid" if outstanding > 0 else "Credit")}

    def _our_entries(self) -> List[Dict[str, Any]]:
        rows = self._c.list("bank_transaction", {"Type": "RECEIVE"}, all_pages=True)
        return [core.normalise_bank_transaction(r, accounts=self._acc) for r in rows
                if core.clean_text(r.get("Reference"), 300).startswith("redevops:payout=") and r.get("Status") != "DELETED"]

    def _payments_for(self, ref: str) -> List[Dict[str, Any]]:
        inv = self._find_invoice(ref)
        if inv is None:
            return []
        iid = core.normalise_entity("invoice", inv)["id"]
        out = []
        for p in self._c.list("payment", {"Invoice.InvoiceID": core.Guid(iid)}, all_pages=True):
            n = core.normalise_entity("payment", p)
            if n.get("status") == "AUTHORISED":
                out.append({"id": n["id"], "invoice_ref": ref, "currency": self._acc.home_currency.lower(), "amount": n.get("amount", 0),
                            "reference": n.get("reference", ""), "is_reconciled": n.get("is_reconciled", False)})
        return out

    @staticmethod
    def _kind(object_type: str) -> str:
        if object_type not in core.READ_ENTITIES:
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, f"unsupported object type {object_type!r}")
        return object_type

    def _norm(self, kind: str, raw: Mapping[str, Any]) -> Dict[str, Any]:
        return core.normalise_bank_transaction(raw, accounts=self._acc) if kind == "bank_transaction" else core.normalise_entity(kind, raw)

    def _obs(self, object_type: str, fields: Mapping[str, Any]) -> Observation:
        return Observation(resource_id=self.provider, object_type=object_type, external_id=str(fields.get("id", "")),
                           normalized_fields=dict(fields), known_at=_now(), source_version="accounting-api-2.0")


# ── accounting-contract parity harness ──────────────────────────────────────────────────────────────────
def parity_backend() -> "ac.BackendHarness":
    """The Xero backend for the shared parity suite: the provider wired to the SYNTHETIC fake in :mod:`.xero_fake`. The bank
    deposit is served from a file-supplied source (Xero cannot serve it). Passing the suite is NOT live verification."""
    from .xero_fake import FakeXero, as_request, parity_accounts, parity_store_views

    def make() -> "ac.BackendUnderTest":
        fake = FakeXero()
        deposits: Dict[str, dict] = {}
        store = core.MemoryTokenStore({"refresh_token": "FIXTURE-REFRESH-TOKEN-0", "tenant_id": fake.tenant})
        env = {"XERO_TENANT_ID": fake.tenant, "XERO_CLIENT_ID": fake.client_id, "XERO_CLIENT_SECRET": fake.client_secret}
        acct = parity_accounts()
        prov = XeroIntegrationProvider.from_env(
            accounts=acct, approval=lambda action, fp: True, store=store, request=as_request(fake), env=env,
            sleep=lambda s: None, clock=lambda: 1_800_000_000.0, today=lambda: "2026-03-12",
            deposit_source=lambda po: [deposits[po]] if po in deposits else [])
        v = parity_store_views(fake, acct, deposits)
        return ac.BackendUnderTest(accounting=prov, seed=v["seed"], ledger_lines=v["ledger_lines"], entry_count=v["entry_count"],
                                   invoice_outstanding=v["invoice_outstanding"], pnl_roles=v["pnl_roles"], extras={"fake": fake})
    return ac.BackendHarness("xero", make, live_verified=False,
                             notes="stateful synthetic fake of Xero's documented protocol; the payout entry is a RECEIVE bank transaction "
                                   "(not a journal), the bank deposit comes from a file-supplied source, and reconciliation itself is "
                                   "a human step Xero's API cannot perform")
