"""QuickBooks Online — an IntegrationProvider that plugs into ``run_payout_reconciliation`` as ``accounting``.

    run_payout_reconciliation(stripe, bank, accounting=QuickBooksIntegrationProvider(...), payout_id)

It is a backend of the accounting contract (:mod:`agentic_os.integration.accounting_contract`) and passes the shared
parity suite (``tests/test_payout_reconciliation_parity.py``) through its own wire format.

Reads (tier 1): Invoice, Payment, Deposit, Account, JournalEntry, CreditMemo, RefundReceipt, Customer, through the
documented query endpoint with pagination. In the contract's shapes:

  ``invoice``   by business document number (QBO ``DocNumber``; ``id:<n>`` reads by QBO Id). ``outstanding`` is the QBO
                balance NET of the customer credit a credit memo holds against that invoice, plus the refund
                settlements this connector has posted for it (see CONVENTIONS).
  ``payment``   ``search_objects("payment", {"invoice_ref": ref})`` — payments whose lines link to that invoice.
  ``deposit``   ``search_objects("deposit", {"payout_ref": po})`` — bank deposits tagged ``redevops:payout=<po>;``.
  ``journal_entry``  ``read_object("journal_entry", "je_<payout>")`` — read back by querying the entry; ``balanced`` and
                ``amount`` are computed from the lines QuickBooks returns.

Write (tier 3, approval-gated): ONE thing — the balanced clearing JournalEntry the contract describes. The disputed amount
is a debit to a dispute-hold ASSET account (an open item), never a write-off. There is no update, delete, void or
write-off path. The write is refused unless an approval covering exactly these lines for exactly this payout exists
(``approval(action, fingerprint) -> bool``; the default denies everything). It is idempotent three ways: a deterministic
DocNumber is looked up before and after the write, the POST carries a ``requestid``, and a re-run that finds its own
entry writes nothing. After the write the entry is read back by QUERYING it and compared line by line.

CONVENTIONS this connector relies on (QuickBooks has no native field for them; each needs confirming in a live company):
  * a bank deposit that belongs to a Stripe payout carries ``redevops:payout=<po_…>;`` in its PrivateNote;
  * a credit memo raised for an invoice's refund carries ``redevops:credit-for=<invoice DocNumber>;`` in its PrivateNote
    (QuickBooks links a credit memo to an invoice only when it is applied);
  * a refund-settlement line is a debit to the configured refund-settlement account with the customer as its Entity;
    QuickBooks has no API to link a journal line to a credit memo, so the invoice's net ``outstanding`` is a derived view.

Auth is OAuth2 authorization-code with refresh-token rotation (see :mod:`.quickbooks_core`); the rotated refresh token
is persisted before the new access token is used and never printed. Environment: ``QUICKBOOKS_ENVIRONMENT``
(sandbox|production, default sandbox), ``QUICKBOOKS_REALM_ID``, ``QUICKBOOKS_CLIENT_ID``/``_SECRET``,
``QUICKBOOKS_REFRESH_TOKEN`` (first-run bootstrap only), ``QUICKBOOKS_TOKEN_STORE_PATH``, and the account ids
``QUICKBOOKS_ACCOUNT_BANK|CLEARING|FEES|REFUNDS|DISPUTE_HOLD`` (+ optional ``_ADJUSTMENT``).

Offline-tested against synthetic fixtures; nothing here has been run against a live QuickBooks company.
"""
from __future__ import annotations

import datetime
import os
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .. import accounting_contract as ac
from ..contracts import Observation, _now
from ..provider import ActionResult, IntegrationError, IntegrationErrorCode, ProviderHealth
from . import quickbooks_core as core
from ._wire import http_request

#: approval(action, fingerprint) -> True only when a human/policy approval covers exactly that fingerprint.
Approval = Callable[[str, str], bool]
_CREDIT_TAG = "redevops:credit-for="


def deny_all(action: str, fingerprint: str) -> bool:
    return False


def approve_fingerprints(*fingerprints: str) -> Approval:
    """An approval that covers exactly the listed fingerprints (what a signed approval token resolves to)."""
    allowed = frozenset(fingerprints)
    return lambda action, fp: action == "accounting.journal.create" and fp in allowed


def _err(e: core.QboError) -> IntegrationError:
    try:
        code = IntegrationErrorCode(e.code)
    except ValueError:
        code = IntegrationErrorCode.UNKNOWN
    return IntegrationError(code, e.detail)


def _post_form(request: Callable) -> core.PostForm:
    def post(url: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Any]:
        try:
            return request("POST", url, headers, body)
        except TimeoutError:
            return 0, {}
    return post


def _today() -> str:
    return datetime.date.today().isoformat()


class QuickBooksIntegrationProvider:
    provider = "quickbooks"

    def __init__(self, *, client: core.QuickBooksClient, accounts: core.Accounts, approval: Approval = deny_all,
                 txn_date: str = "", today: Callable[[], str] = _today, deposit_lookback_days: int = 400):
        self._c = client
        self._acc = accounts
        self._approval = approval
        self._txn_date = txn_date
        self._today = today
        self._lookback = deposit_lookback_days

    @classmethod
    def from_env(cls, *, accounts: Optional[core.Accounts] = None, approval: Approval = deny_all,
                 store: Optional[core.TokenStore] = None, request: Callable = http_request,
                 env: Optional[Mapping[str, str]] = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time, today: Callable[[], str] = _today) -> "QuickBooksIntegrationProvider":
        e = os.environ if env is None else env
        try:
            realm = core.check_realm(e.get("QUICKBOOKS_REALM_ID", ""))
            environment = e.get("QUICKBOOKS_ENVIRONMENT", "sandbox")
            core.api_base(environment)
            client_id, secret = e.get("QUICKBOOKS_CLIENT_ID", ""), e.get("QUICKBOOKS_CLIENT_SECRET", "")
            if not client_id or not secret:
                raise core.QboError("auth_revoked", "set QUICKBOOKS_CLIENT_ID and QUICKBOOKS_CLIENT_SECRET")
            if accounts is None:
                accounts = core.Accounts(
                    bank=e.get("QUICKBOOKS_ACCOUNT_BANK", ""), clearing=e.get("QUICKBOOKS_ACCOUNT_CLEARING", ""),
                    fees=e.get("QUICKBOOKS_ACCOUNT_FEES", ""), refunds=e.get("QUICKBOOKS_ACCOUNT_REFUNDS", ""),
                    dispute_hold=e.get("QUICKBOOKS_ACCOUNT_DISPUTE_HOLD", ""), adjustment=e.get("QUICKBOOKS_ACCOUNT_ADJUSTMENT", ""))
        except core.QboError as err:
            raise _err(err) from None
        if store is None:
            default = os.path.join(os.path.expanduser("~"), ".config", "redevops", f"quickbooks-{environment}-{realm}.json")
            from .quickbooks_token_coord import store_from_env
            store = store_from_env(e, default)
        from .quickbooks_token_coord import build_token_manager
        tokens = build_token_manager(
            recovery_path=(e.get("QUICKBOOKS_TOKEN_STORE_PATH") or os.path.join(os.path.expanduser("~"), ".config", "redevops",
                                                                              f"quickbooks-{environment}-{realm}.json")) + ".pending",
            client_id=client_id, client_secret=lambda: secret, store=store, post_form=_post_form(request),
            bootstrap_refresh_token=lambda: e.get("QUICKBOOKS_REFRESH_TOKEN", ""), clock=clock)
        client = core.QuickBooksClient(tokens=tokens, request=request, realm_id=realm, environment=environment, sleep=sleep)
        return cls(client=client, accounts=accounts, approval=approval, today=today)

    # ── contract ────────────────────────────────────────────────────────────────────────────────────────
    def describe_capabilities(self) -> Tuple[str, ...]:
        return ("accounting.ledger.read", "accounting.journal.create", "billing.invoice.read", "billing.payment.read",
                "object.read", "object.create")

    def health(self) -> ProviderHealth:
        try:
            self._c.query("Account", max_results=1)
            return ProviderHealth(self.provider, healthy=True, auth_ok=True)
        except core.QboError as e:
            return ProviderHealth(self.provider, healthy=e.code not in ("provider_unavailable", "timeout"),
                                  auth_ok=e.code not in ("auth_expired", "auth_revoked", "permission_denied"),
                                  detail=e.code)

    def read_object(self, object_type: str, external_id: str) -> Optional[Observation]:
        entity = self._entity(object_type)
        ref = str(external_id)
        try:
            if object_type == "invoice":
                raw = self._find_invoice(ref)
                return None if raw is None else self._obs(object_type, self._invoice_view(raw))
            if object_type == "journal_entry" and ref.startswith("je_"):
                rows = self._c.query("JournalEntry", {"DocNumber": core.doc_number(ref[3:])}, max_results=10)
                if len(rows) > 1:
                    raise core.QboError("conflict", "more than one entry carries this payout's DocNumber")
                raw = rows[0] if rows else None
            else:
                raw = self._c.get_by_id(entity, ref[3:] if ref.startswith("id:") else ref)
            return None if raw is None else self._obs(object_type, self._norm(object_type, entity, raw, asked=ref))
        except core.QboError as e:
            raise _err(e) from None

    def search_objects(self, object_type: str, query: Mapping[str, Any]) -> List[Observation]:
        entity = self._entity(object_type)
        q = dict(query)
        try:
            if object_type == "payment" and "invoice_ref" in q:
                return [self._obs("payment", f) for f in self._payments_for(str(q["invoice_ref"]))]
            if object_type == "deposit" and "payout_ref" in q:
                return [self._obs("deposit", f) for f in self._deposits_for(str(q["payout_ref"]))]
            rows = self._c.query(entity, q, all_pages=True)
            return [self._obs(object_type, self._norm(object_type, entity, r)) for r in rows]
        except core.QboError as e:
            raise _err(e) from None

    def create_object(self, object_type: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        """Post the clearing entry. A refused or failed write RAISES (the Obligation engine records a durable
        ACTION_FAILED exception and nothing is claimed); success returns the independently read-back entry."""
        if object_type != "journal_entry":
            return ActionResult(ok=False, error=IntegrationErrorCode.PERMISSION_DENIED,
                                detail=f"quickbooks provider writes only a clearing journal entry, not {object_type!r}")
        try:
            plan = core.plan_from_fields(fields, home_currency=self._acc.home_currency, txn_date=self._txn_date)
            contract = ac.build_clearing_entry(fields)             # R1: exactly the entry the contract describes
            if sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in contract.lines) != \
                    sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in plan.lines):
                raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, "connector policy has drifted from the accounting contract")
            fp = plan.fingerprint()
            if not self._approval("accounting.journal.create", fp):
                raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED,
                                       f"approval required for accounting.journal.create fingerprint {fp}")
            res = core.post_clearing_entry(self._c, self._acc, plan)
        except core.QboError as e:
            raise _err(e) from None
        return ActionResult(ok=True, external_id=res["id"], fields={**res["entry"], "created": res["created"]},
                            idempotency_key=idempotency_key)

    def update_object(self, object_type: str, external_id: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        return ActionResult(ok=False, error=IntegrationErrorCode.PERMISSION_DENIED,
                            detail="quickbooks provider has no update, delete, void or write-off path")

    def execute_action(self, capability: str, inputs: dict, *, idempotency_key: str = "") -> ActionResult:
        if capability == "accounting.journal.create":
            return self.create_object("journal_entry", dict(inputs.get("fields", inputs)), idempotency_key=idempotency_key)
        return ActionResult(ok=False, error=IntegrationErrorCode.VALIDATION_FAILED, detail=f"unsupported capability {capability!r}")

    def verify_action(self, object_type: str, external_id: str) -> Optional[Observation]:
        """Independent read-back: a fresh query of the entity, never the write response."""
        return self.read_object(object_type, external_id)

    # ── contract-shaped views ───────────────────────────────────────────────────────────────────────────
    def _find_invoice(self, ref: str) -> Optional[Dict[str, Any]]:
        if ref.startswith("id:"):
            return self._c.get_by_id("Invoice", ref[3:])
        rows = self._c.query("Invoice", {"DocNumber": ref}, max_results=2)
        if len(rows) > 1:
            raise core.QboError("conflict", f"invoice number {ref!r} is ambiguous")
        return rows[0] if rows else None

    def _invoice_view(self, raw: Mapping[str, Any]) -> Dict[str, Any]:
        base = core.normalise_entity("Invoice", raw)
        ref = base.get("doc_number") or base["id"]
        cust = base.get("customer", "")
        credit = 0
        if cust and base.get("doc_number"):
            for cm in self._c.query("CreditMemo", {"CustomerRef": cust}, all_pages=True):
                if f"{_CREDIT_TAG}{ref};" in core.clean_text(cm.get("PrivateNote"), 4000):
                    credit += core.dec_to_minor(core.to_decimal(cm.get("RemainingCredit", 0)))
        settled = sum(l["amount"] for je in self._our_entries() for l in je["lines"]
                      if l["role"] == core.REFUND_SETTLEMENT and l["side"] == core.DEBIT and l["invoice_ref"] == ref)
        outstanding = base.get("balance", 0) - credit + settled
        return {"id": ref, "qbo_id": base["id"], "customer": cust, "currency": base.get("currency", self._acc.home_currency.lower()),
                "amount": base.get("amount", 0), "balance": base.get("balance", 0), "credit_held": credit,
                "settled": settled, "outstanding": outstanding,
                "status": "Paid" if outstanding == 0 else ("Unpaid" if outstanding > 0 else "Credit")}

    def _our_entries(self) -> List[Dict[str, Any]]:
        rows = self._c.query("JournalEntry", {"DocNumber": ("like", core.DOC_PREFIX + "%")}, all_pages=True)
        return [core.normalise_journal_entry(r, accounts=self._acc) for r in rows]

    def _payments_for(self, ref: str) -> List[Dict[str, Any]]:
        inv = self._find_invoice(ref)
        if inv is None:
            return []
        out: List[Dict[str, Any]] = []
        cust = core.normalise_entity("Invoice", inv).get("customer", "")
        for p in self._c.query("Payment", {"CustomerRef": cust} if cust else {}, all_pages=True):
            applied = 0
            for ln in p.get("Line", []) if isinstance(p.get("Line"), list) else []:
                for lt in ln.get("LinkedTxn", []) if isinstance(ln, Mapping) else []:
                    if isinstance(lt, Mapping) and lt.get("TxnType") == "Invoice" and str(lt.get("TxnId")) == str(inv["Id"]):
                        applied += core.dec_to_minor(core.to_decimal(ln.get("Amount")))
            if applied:
                n = core.normalise_entity("Payment", p)
                out.append({"id": n["id"], "invoice_ref": ref, "currency": n.get("currency", self._acc.home_currency.lower()),
                            "amount": applied, "reference": n.get("reference", "")})
        return out

    def _deposits_for(self, payout_id: str) -> List[Dict[str, Any]]:
        since = (datetime.date.fromisoformat(self._today()) - datetime.timedelta(days=self._lookback)).isoformat()
        tag = f"redevops:payout={payout_id};"
        out: List[Dict[str, Any]] = []
        for d in self._c.query("Deposit", {"TxnDate": (">=", since)}, all_pages=True):
            if tag in core.clean_text(d.get("PrivateNote"), 4000):
                n = core.normalise_entity("Deposit", d)
                out.append({"id": n["id"], "payout_ref": payout_id, "currency": n.get("currency", self._acc.home_currency.lower()),
                            "amount": n.get("amount", 0)})
        return out

    # ── helpers ─────────────────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _entity(object_type: str) -> str:
        entity = core.READ_ENTITIES.get(object_type)
        if entity is None:
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, f"unsupported object type {object_type!r}")
        return entity

    def _norm(self, object_type: str, entity: str, raw: Mapping[str, Any], asked: str = "") -> Dict[str, Any]:
        f = (core.normalise_journal_entry(raw, accounts=self._acc) if object_type == "journal_entry"
             else core.normalise_entity(entity, raw))
        if asked:
            f["requested_ref"] = str(asked)
        return f

    def _obs(self, object_type: str, fields: Mapping[str, Any]) -> Observation:
        return Observation(resource_id=self.provider, object_type=object_type, external_id=str(fields.get("id", "")),
                           normalized_fields=dict(fields), known_at=_now(), source_version=f"minorversion={self._c.minor_version}")


# ── accounting-contract parity harness ──────────────────────────────────────────────────────────────────
def parity_backend() -> "ac.BackendHarness":
    """The QuickBooks backend for the shared parity suite: the provider wired to the SYNTHETIC fake in
    :mod:`.quickbooks_fake`. Passing the suite is NOT live verification (``live_verified=False``)."""
    from .quickbooks_fake import FakeQuickBooks, parity_accounts, parity_store_views

    def make() -> "ac.BackendUnderTest":
        fake = FakeQuickBooks()
        store = core.MemoryTokenStore({"refresh_token": "FIXTURE-REFRESH-TOKEN-0", "realm_id": fake.realm})

        def request(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
            return fake.token(url, headers, body or b"") if url == core.TOKEN_URL else fake(method, url, headers, body)
        env = {"QUICKBOOKS_REALM_ID": fake.realm, "QUICKBOOKS_ENVIRONMENT": "sandbox", "QUICKBOOKS_CLIENT_ID": fake.client_id,
               "QUICKBOOKS_CLIENT_SECRET": fake.client_secret}
        acct = parity_accounts()
        prov = QuickBooksIntegrationProvider.from_env(
            accounts=acct, approval=lambda action, fp: True,        # the harness plays the human approval
            store=store, request=request, env=env, sleep=lambda s: None, clock=lambda: 1_800_000_000.0,
            today=lambda: "2026-03-12")
        v = parity_store_views(fake, acct)
        return ac.BackendUnderTest(accounting=prov, seed=v["seed"], ledger_lines=v["ledger_lines"], entry_count=v["entry_count"],
                                   invoice_outstanding=v["invoice_outstanding"], pnl_roles=v["pnl_roles"], extras={"fake": fake})
    return ac.BackendHarness("quickbooks", make, live_verified=False,
                             notes="stateful synthetic fake of Intuit's documented protocol; conventions in the module docstring "
                                   "(deposit tag, credit-memo tag, derived outstanding) are unverified against a live company")
