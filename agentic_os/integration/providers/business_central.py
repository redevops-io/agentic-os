"""Microsoft Dynamics 365 Business Central — an IntegrationProvider that plugs into ``run_payout_reconciliation`` as
``accounting`` (and as ``bank``, serving the ``deposit`` read).

    run_payout_reconciliation(stripe, bc, bc, payout_id)

STATUS: FIXTURE-VERIFIED ONLY. It passes the shared accounting-parity suite and its own tests against a synthetic, stateful
fake of the documented API (:mod:`.business_central_fake`). It has NEVER run against a real Business Central environment, and
``live_verified`` is False. The steps that would change that are in ``docs/BUSINESS_CENTRAL_QUALIFICATION.md`` and are
executed by ``python -m agentic_os.integration.providers.business_central_qualify``.

Two identities, by construction: the WRITER creates journal lines and posts; the READER (a read-only permission set) does
every read, including the read-back after a write. A provider whose two clients share an identity is refused.

Reads (reader identity):
  ``invoice``       by business number (``id:<guid>`` by BC id). ``outstanding`` = remaining amount NET of the open credit
                    memos held against the invoice (needs the custom ledger API) plus the refund settlements this connector
                    has posted for it, so a refund awaiting settlement shows as a negative outstanding, as the contract says.
  ``payment``       ``search_objects("payment", {"invoice_ref": ref})`` — Payment ledger entries closed against that invoice
                    (needs the custom ledger API; partial applications that leave both entries open are not discoverable).
  ``deposit``       ``search_objects("deposit", {"payout_ref": po})`` — bank ledger entries whose external document number is
                    the payout id or whose description carries ``redevops:payout=<po>;`` (needs the custom ledger API).
  ``journal_entry`` ``read_object("journal_entry", "je_<payout>")`` — the posted G/L entries of the document number derived from
                    the payout id; ``balanced`` and ``amount`` are computed from the entries read.

Writes (writer identity, approval-gated, no update / delete / void / write-off path):
  ``create_object("journal_entry", …)``  one balanced clearing document through a dedicated general-journal batch.
  ``create_object("payment", {id, invoice_ref, amount, currency})``  one customer payment applied to one open invoice.

CONVENTIONS relied on (BC has no native field for them; each needs confirming in a live environment): bank deposits tagged
with the payout id as described above; open credit memos linked to an invoice through ``appliesToDocNo`` or a
``redevops:credit-for=<invoice>;`` tag; a line's invoice/source reference carried in the G/L description as ``rdo:<inv>|<src>``.

Environment (names only; values are read by the auth objects at use and never printed): ``BC_KIND`` (saas|container),
``BC_TENANT_ID``, ``BC_ENVIRONMENT`` (must not be 'production'), ``BC_CONTAINER_URL``, ``BC_COMPANY_ID``,
``BC_WRITER_CLIENT_ID``/``BC_WRITER_CLIENT_SECRET`` and ``BC_READER_CLIENT_ID``/``BC_READER_CLIENT_SECRET`` (SaaS, Entra) or
``BC_WRITER_USER``/``BC_WRITER_KEY`` and ``BC_READER_USER``/``BC_READER_KEY`` (container, basic), ``BC_JOURNAL_BATCH_ID``,
``BC_PAYMENT_BATCH_ID``, ``BC_PAYMENT_POST_ROUTE``, ``BC_PAYMENT_AMOUNT_SIGN``, ``BC_HAS_CUSTOM_API``, ``BC_ACCOUNT_BANK|CLEARING|
FEES|REFUNDS|DISPUTE_HOLD|ADJUSTMENT``.
"""
from __future__ import annotations

import datetime
import os
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .. import accounting_contract as ac
from ..contracts import Observation, _now
from ..provider import ActionResult, IntegrationError, IntegrationErrorCode, ProviderHealth
from . import business_central_core as core
from ._wire import http_request

Approval = Callable[[str, str], bool]
ACTION_JOURNAL = "accounting.journal.create"
ACTION_PAYMENT = "accounting.payment.apply"
_CREDIT_TAG = core._CREDIT_TAG


def deny_all(action: str, fingerprint: str) -> bool:
    return False


def approve_fingerprints(*fingerprints: str) -> Approval:
    """An approval that covers exactly the listed fingerprints (what a signed approval token resolves to)."""
    allowed = frozenset(fingerprints)
    return lambda action, fp: action in (ACTION_JOURNAL, ACTION_PAYMENT) and fp in allowed


def _err(e: core.BcError) -> IntegrationError:
    try:
        code = IntegrationErrorCode(e.code)
    except ValueError:
        code = IntegrationErrorCode.UNKNOWN
    return IntegrationError(code, e.detail)


def _today() -> str:
    return datetime.date.today().isoformat()


def _post_form(request: Callable) -> core.PostForm:
    def post(url: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Any]:
        try:
            return request("POST", url, headers, body)
        except TimeoutError:
            return 0, {}
    return post


class BusinessCentralIntegrationProvider:
    provider = "business_central"

    def __init__(self, *, writer: core.BcClient, reader: core.BcClient, accounts: core.Accounts, journal: core.JournalTarget,
                 payment: Optional[core.PaymentTarget] = None, approval: Approval = deny_all, posting_date: str = "",
                 today: Callable[[], str] = _today, custom_api: bool = False):
        if writer.identity == reader.identity or writer.auth is reader.auth:
            raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED,
                                   "reader and writer must be different identities: independent read-back needs a read-only identity")
        if writer.config.api_root != reader.config.api_root or writer.config.company_id != reader.config.company_id:
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "reader and writer must address the same environment and company")
        self._w, self._r, self._acc = writer, reader, accounts
        self._journal, self._payment = journal, payment
        self._approval, self._posting_date, self._today = approval, posting_date, today
        self._custom = bool(custom_api or (payment is not None and payment.has_custom_api))

    @classmethod
    def from_env(cls, *, approval: Approval = deny_all, request: Callable = http_request, env: Optional[Mapping[str, str]] = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time,
                 today: Callable[[], str] = _today) -> "BusinessCentralIntegrationProvider":
        e = os.environ if env is None else env
        try:
            kind = e.get("BC_KIND", "saas")
            if kind == "saas":
                root = core.saas_api_root(e.get("BC_TENANT_ID", ""), e.get("BC_ENVIRONMENT", ""))
            elif kind == "container":
                root = core.container_api_root(e.get("BC_CONTAINER_URL", ""))
            else:
                raise core.BcError("validation_failed", "BC_KIND is saas|container")
            cfg = core.BcConfig(root, e.get("BC_COMPANY_ID", ""), e.get("BC_ENVIRONMENT", kind))

            def auth(prefix: str) -> core.Auth:
                if kind == "saas":
                    return core.ClientCredentialsAuth(tenant_id=e.get("BC_TENANT_ID", ""), client_id=e.get(f"{prefix}_CLIENT_ID", ""),
                                                      secret=lambda: e.get(f"{prefix}_CLIENT_SECRET", ""), post_form=_post_form(request), clock=clock)
                return core.BasicAuth(username=e.get(f"{prefix}_USER", ""), access_key=lambda: e.get(f"{prefix}_KEY", ""))

            writer = core.BcClient(auth=auth("BC_WRITER"), request=request, config=cfg, sleep=sleep)
            reader = core.BcClient(auth=auth("BC_READER"), request=request, config=cfg, sleep=sleep)
            accounts = core.Accounts(bank=e.get("BC_ACCOUNT_BANK", ""), clearing=e.get("BC_ACCOUNT_CLEARING", ""),
                                     fees=e.get("BC_ACCOUNT_FEES", ""), refunds=e.get("BC_ACCOUNT_REFUNDS", ""),
                                     dispute_hold=e.get("BC_ACCOUNT_DISPUTE_HOLD", ""), adjustment=e.get("BC_ACCOUNT_ADJUSTMENT", ""))
            journal = core.JournalTarget(e.get("BC_JOURNAL_BATCH_ID", ""))
            custom = e.get("BC_HAS_CUSTOM_API", "") == "1"
            payment = None
            if e.get("BC_PAYMENT_BATCH_ID"):
                payment = core.PaymentTarget(e["BC_PAYMENT_BATCH_ID"], e.get("BC_PAYMENT_POST_ROUTE", "journals"),
                                             int(e.get("BC_PAYMENT_AMOUNT_SIGN", "1")), custom)
        except core.BcError as err:
            raise _err(err) from None
        except ValueError:
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "BC_PAYMENT_AMOUNT_SIGN must be 1 or -1") from None
        return cls(writer=writer, reader=reader, accounts=accounts, journal=journal, payment=payment, approval=approval,
                   today=today, custom_api=custom)

    # ── contract ────────────────────────────────────────────────────────────────────────────────────────
    def describe_capabilities(self) -> Tuple[str, ...]:
        return ("accounting.ledger.read", "accounting.journal.create", "billing.invoice.read", "billing.payment.read",
                "object.read", "object.create")

    def health(self) -> ProviderHealth:
        try:
            self._r.get("generalLedgerEntries", {"$top": 1})
            self._w.get("journals", {"$top": 1})
            return ProviderHealth(self.provider, healthy=True, auth_ok=True)
        except core.BcError as e:
            return ProviderHealth(self.provider, healthy=e.code not in ("provider_unavailable", "timeout"),
                                  auth_ok=e.code not in ("auth_expired", "auth_revoked", "permission_denied"), detail=e.code)

    def read_object(self, object_type: str, external_id: str) -> Optional[Observation]:
        ref = str(external_id)
        try:
            if object_type == "invoice":
                raw = core.find_invoice(self._r, ref)
                return None if raw is None else self._obs("invoice", self._invoice_fields(raw))
            if object_type == "journal_entry":
                if not ref.startswith("je_"):
                    raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "journal entries are read as je_<payout id>")
                payout = ref[3:]
                docno = core.doc_number(core.DOC_PREFIX_CLEARING, payout)
                rows = core.gl_entries(self._r, docno)
                return None if not rows else self._obs("journal_entry", core.journal_observation(payout, docno, self._acc.home_currency, rows, self._acc))
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, f"unsupported object type {object_type!r}")
        except core.BcError as e:
            raise _err(e) from None

    def search_objects(self, object_type: str, query: Mapping[str, Any]) -> List[Observation]:
        q = dict(query)
        try:
            if object_type == "payment" and "invoice_ref" in q:
                return [self._obs("payment", f) for f in self._payments_for(str(q["invoice_ref"]))]
            if object_type == "deposit" and "payout_ref" in q:
                return [self._obs("deposit", f) for f in self._deposits_for(str(q["payout_ref"]))]
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, f"unsupported search {object_type!r} {sorted(q)}")
        except core.BcError as e:
            raise _err(e) from None

    def create_object(self, object_type: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        """Post the clearing entry / apply one payment. A refused or failed write RAISES (the Obligation engine records a
        durable ACTION_FAILED exception and nothing is claimed); success returns the independently read-back result."""
        if object_type not in ("journal_entry", "payment"):
            return ActionResult(ok=False, error=IntegrationErrorCode.PERMISSION_DENIED,
                                detail=f"business_central provider writes only a clearing journal entry or a payment application, not {object_type!r}")
        date = self._posting_date or self._today()
        try:
            if object_type == "journal_entry":
                plan = core.plan_from_fields(fields, home_currency=self._acc.home_currency, posting_date=date)
                want = sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in ac.build_clearing_entry(fields).lines)
                if want != core.plan_keys(plan):             # the connector may not drift from the contract's policy
                    raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, "connector policy has drifted from the accounting contract")
                action, fp = ACTION_JOURNAL, plan.fingerprint()
            else:
                if self._payment is None:
                    raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED, "no payment journal batch is configured for this provider")
                pplan = core.plan_payment(fields, home_currency=self._acc.home_currency, posting_date=date)
                action, fp = ACTION_PAYMENT, pplan.fingerprint()
            if not self._approval(action, fp):
                raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED, f"approval required for {action} fingerprint {fp}")
            if object_type == "journal_entry":
                res = core.post_clearing_entry(self._w, self._r, self._acc, self._journal, plan)
                out = {**res["entry"], "created": res["created"]}
            else:
                res = core.apply_payment(self._w, self._r, self._acc, self._payment, pplan)
                out = {**res["payment"], "created": res["created"]}
        except core.BcError as e:
            raise _err(e) from None
        return ActionResult(ok=True, external_id=res["id"], fields=out, idempotency_key=idempotency_key)

    def update_object(self, object_type: str, external_id: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        return ActionResult(ok=False, error=IntegrationErrorCode.PERMISSION_DENIED,
                            detail="business_central provider has no update, delete, void or write-off path")

    def execute_action(self, capability: str, inputs: dict, *, idempotency_key: str = "") -> ActionResult:
        if capability == "accounting.journal.create":
            return self.create_object("journal_entry", dict(inputs.get("fields", inputs)), idempotency_key=idempotency_key)
        return ActionResult(ok=False, error=IntegrationErrorCode.VALIDATION_FAILED, detail=f"unsupported capability {capability!r}")

    def verify_action(self, object_type: str, external_id: str) -> Optional[Observation]:
        """Independent read-back: a fresh read through the READ-ONLY identity, never the write response."""
        return self.read_object(object_type, external_id)

    # ── contract-shaped views (all through the reader) ─────────────────────────────────────────────────
    def _need_custom(self) -> None:
        if not self._custom:
            raise core.BcError("schema_changed", "this read needs the redevops ledger extension (integrations/business_central_al); "
                                                 "standard API v2.0 has no customer or bank ledger entry resource")

    def _invoice_fields(self, raw: Mapping[str, Any]) -> Dict[str, Any]:
        base = core.invoice_view(raw, self._acc.home_currency)
        ref, cust = base["id"], base["customer"]
        credit = 0
        if self._custom and cust:
            for r in self._r.get_all("custLedgerEntries", {"$filter": core.odata_filter(("customerNumber", "eq", cust))}, custom=True):
                if core.clean_text(r.get("documentType"), 20) != "Credit Memo" or r.get("open") is not True:
                    continue
                linked = (core.clean_text(r.get("appliesToDocNo"), 40) == ref
                          or f"{_CREDIT_TAG}{ref};" in core.clean_text(r.get("description"), 400))
                rem = core.to_minor(r.get("remainingAmount", 0), base["currency"])
                if linked and rem < 0:
                    credit += -rem
        settled = sum(l.amount for l in self._our_lines() if l.role == ac.REFUND_SETTLEMENT and l.side == ac.DEBIT and l.invoice_ref == ref)
        outstanding = base["balance"] - credit + settled
        return {"id": ref, "bc_id": base["bc_id"], "customer": cust, "currency": base["currency"], "amount": base["amount"],
                "balance": base["balance"], "credit_held": credit, "settled": settled, "outstanding": outstanding,
                "bc_status": base["bc_status"], "status": "Paid" if outstanding == 0 else ("Unpaid" if outstanding > 0 else "Credit")}

    def _our_lines(self) -> List["ac.LedgerLine"]:
        rows = self._r.get_all("generalLedgerEntries", {"$filter": core.odata_filter(("documentNumber", "startswith", core.DOC_PREFIX_CLEARING))})
        return core.ledger_lines_from_gl(rows, self._acc, self._acc.home_currency)

    def _payments_for(self, ref: str) -> List[Dict[str, Any]]:
        self._need_custom()
        raw = core.find_invoice(self._r, ref)
        if raw is None:
            return []
        inv = core.invoice_view(raw, self._acc.home_currency)
        led = self._r.get_all("custLedgerEntries", {"$filter": core.odata_filter(("customerNumber", "eq", inv["customer"]))}, custom=True)
        inv_entries = [r for r in led if core.clean_text(r.get("documentType"), 20) == "Invoice" and core.clean_text(r.get("documentNumber"), 40) == ref]
        out: List[Dict[str, Any]] = []
        for r in led:
            if core.clean_text(r.get("documentType"), 20) != "Payment":
                continue
            if any(r.get("closedByEntryNo") == i.get("entryNumber") or i.get("closedByEntryNo") == r.get("entryNumber") for i in inv_entries):
                out.append({"id": core.clean_text(r.get("documentNumber"), 40), "invoice_ref": ref, "currency": inv["currency"],
                            "amount": abs(core.to_minor(r.get("amount"), inv["currency"]))})
        return out

    def _deposits_for(self, payout_id: str) -> List[Dict[str, Any]]:
        self._need_custom()
        tag = f"redevops:payout={payout_id};"
        rows = self._r.get_all("bankLedgerEntries", {"$filter": core.odata_filter(("externalDocumentNumber", "eq", payout_id))}, custom=True)
        rows += self._r.get_all("bankLedgerEntries", {"$filter": core.odata_filter(("description", "contains", tag))}, custom=True)
        seen, out = set(), []
        for r in rows:
            eid = r.get("entryNumber")
            if eid in seen:
                continue
            seen.add(eid)
            amt = core.to_minor(r.get("amount"), self._acc.home_currency)
            if amt > 0:                                   # a deposit is a debit to the bank account
                out.append({"id": str(eid), "payout_ref": payout_id, "currency": self._acc.home_currency.lower(), "amount": amt})
        return out

    def _obs(self, object_type: str, fields: Mapping[str, Any]) -> Observation:
        return Observation(resource_id=self.provider, object_type=object_type, external_id=str(fields.get("id", "")),
                           normalized_fields=dict(fields), known_at=_now(), source_version="api/v2.0")


# ── accounting-contract parity harness ──────────────────────────────────────────────────────────────────
def parity_backend() -> "ac.BackendHarness":
    """The Business Central backend for the shared parity suite: the provider wired to the SYNTHETIC fake in
    :mod:`.business_central_fake`. Passing the suite is NOT live verification (``live_verified=False``)."""
    from .business_central_fake import FakeBusinessCentral, parity_accounts, parity_store_views

    def make() -> "ac.BackendUnderTest":
        fake = FakeBusinessCentral()
        cfg = core.BcConfig(fake.api_root, fake.company_id, "fixture")

        def post_form(url: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Any]:
            return fake.token(url, headers, body)
        clock = lambda: 1_800_000_000.0                                                  # noqa: E731
        w = core.BcClient(auth=core.ClientCredentialsAuth(tenant_id=fake.tenant, client_id=fake.writer_id, secret=lambda: fake.writer_secret,
                                                          post_form=post_form, clock=clock), request=fake, config=cfg, sleep=lambda s: None)
        r = core.BcClient(auth=core.ClientCredentialsAuth(tenant_id=fake.tenant, client_id=fake.reader_id, secret=lambda: fake.reader_secret,
                                                          post_form=post_form, clock=clock), request=fake, config=cfg, sleep=lambda s: None)
        acct = parity_accounts()
        prov = BusinessCentralIntegrationProvider(
            writer=w, reader=r, accounts=acct, journal=core.JournalTarget(fake.journal_batch_id),
            payment=core.PaymentTarget(fake.payment_batch_id, "journals", 1, True), approval=lambda a, fp: True,   # the harness plays the human approval
            posting_date="2026-03-12", custom_api=True)
        v = parity_store_views(fake, acct)
        return ac.BackendUnderTest(accounting=prov, seed=v["seed"], ledger_lines=v["ledger_lines"], entry_count=v["entry_count"],
                                   invoice_outstanding=v["invoice_outstanding"], pnl_roles=v["pnl_roles"], extras={"fake": fake})
    return ac.BackendHarness("business-central", make, live_verified=False,
                             notes="stateful synthetic fake of the documented API v2.0 plus the redevops custom ledger API; "
                                   "conventions in the module docstring are unverified against a live environment")
