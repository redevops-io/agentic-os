"""Shopify payouts — a READ-ONLY IntegrationProvider for payout reconciliation (storefront payout -> processor/ledger).

Answers what ``run_payout_reconciliation(shopify, bank, accounting, payout_id)`` asks of its processor provider:

    read_object("payout", "spo_910000001")        → {id, amount, currency, status, itemisable, balance_transactions:[line ids], ...}
    read_object("balance_transaction", line_id)   → {id, type, amount, currency, description, invoice_ref?}   (the engine's BalanceTxn)

``balance_transactions`` lists the payout's lines in the engine's vocabulary. A Shopify balance transaction carries its processing fee
inside the transaction (``fee``), so one charge yields two lines (``sbt_5001`` charge, ``sbt_5001:fee`` fee), exactly as the Stripe provider
does. See :mod:`.shopify_payments_core` for the rules (shared byte-for-byte with redevops-connectors).

Safety properties
  * Read-only by construction. The only requests that exist are the ``query`` documents in ``shopify_payments_core.QUERIES`` (a guard refuses
    anything that is not a plain query), every caller-supplied value travels as a GraphQL *variable* or is refused by a closed grammar, and
    ``create_object`` / ``update_object`` / ``execute_action`` answer ``permission_denied`` without sending anything. The scopes this provider
    needs are read scopes only; no orders, no customers (no protected customer data).
  * The token is sent only in ``X-Shopify-Access-Token`` over https to ``<name>.myshopify.com`` (matched whole), never follows a redirect, and
    is scrubbed from every error and observation. It comes from ``SHOPIFY_ACCESS_TOKEN`` (or the constructor); the shop from ``SHOPIFY_SHOP``.
  * A payout that moved nothing to a bank (failed, canceled) or a WITHDRAWAL cannot be itemised: asking for its lines raises
    ``validation_failed`` rather than returning an empty (and therefore falsely reconciled-looking) list.
  * Pagination follows ``pageInfo`` and refuses to return a partial list; the cost-based rate limit is honoured (waits for the bucket,
    retries THROTTLED, halves a too-costly page).

Contract-tested against SYNTHETIC fixtures only. Nothing here has been run against a Shopify store, and none can be run against a development
store: Shopify generates payouts only for live Shopify Payments transactions (docs/SHOPIFY_PAYOUTS_INTEGRATION.md).
"""
from __future__ import annotations

import os
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ..contracts import Observation, _now
from ..provider import ActionResult, IntegrationError, IntegrationErrorCode, ProviderHealth
from . import shopify_payments_core as core
from ._wire import http_request

Request = Callable[[str, str, Mapping[str, str], Optional[bytes]], Tuple[int, Any]]

_TOKEN = re.compile(r"[\x21-\x7e]{8,200}")           # printable, no whitespace: it goes into a header
_KIND_TO_CODE = {
    "auth": IntegrationErrorCode.AUTH_EXPIRED, "permission": IntegrationErrorCode.PERMISSION_DENIED,
    "not_found": IntegrationErrorCode.OBJECT_NOT_FOUND, "rate_limited": IntegrationErrorCode.RATE_LIMITED,
    "max_cost": IntegrationErrorCode.RATE_LIMITED, "unavailable": IntegrationErrorCode.PROVIDER_UNAVAILABLE,
    "timeout": IntegrationErrorCode.TIMEOUT, "graphql": IntegrationErrorCode.VALIDATION_FAILED,
    "no_payments_account": IntegrationErrorCode.OBJECT_NOT_FOUND, "unsupported": IntegrationErrorCode.VALIDATION_FAILED,
}


class ShopifyPayoutsProvider:
    provider = "shopify"

    def __init__(self, access_token: str = "", *, shop: str = "", request: Request = http_request, api_version: str = core.API_VERSION,
                 max_pages: int = core.DEFAULT_MAX_PAGES, sleep: Callable[[float], None] = time.sleep,
                 invoice_refs: Optional[Mapping[str, str]] = None):
        token = access_token or os.environ.get("SHOPIFY_ACCESS_TOKEN", "")
        if not token:
            raise IntegrationError(IntegrationErrorCode.AUTH_REVOKED, "no Shopify access token: set SHOPIFY_ACCESS_TOKEN")
        if not _TOKEN.fullmatch(token):
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "not a usable Shopify access token")
        try:
            self._url = core.endpoint(shop or os.environ.get("SHOPIFY_SHOP", ""), api_version)
        except core.ShopifyShapeError as e:
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, core.clean_text(e)) from None
        self._token, self._req, self._max_pages, self._version = token, request, max_pages, api_version
        self._gql = core.GraphQLClient(self._send, sleep=sleep)
        # an order name ("#1002"), a source id or a balance-transaction id -> the accounting system's invoice number. Shopify's balance
        # transactions name no ledger document, so a refund or dispute can only be settled against an invoice when the caller (an invoice
        # sync, or the operator for a demo) supplies this link. Without it the accounting contract refuses the refund line: never guessed.
        self._invoice_refs = {str(k): str(v) for k, v in (invoice_refs or {}).items()}
        self._payouts: Dict[str, Dict[str, Any]] = {}
        self._lines: Dict[str, Dict[str, Any]] = {}

    # ── contract ────────────────────────────────────────────────────────────────────────────────────────
    def describe_capabilities(self) -> Tuple[str, ...]:
        return ("billing.payout.read", "billing.balance_transaction.list", "object.read")

    def health(self) -> ProviderHealth:
        try:
            self._gql.run("connect", allow_partial=True)
            return ProviderHealth(self.provider, healthy=True, auth_ok=True)
        except core.ShopifyApiError as e:
            code = _KIND_TO_CODE.get(e.kind, IntegrationErrorCode.UNKNOWN)
            return ProviderHealth(self.provider, healthy=code not in (IntegrationErrorCode.PROVIDER_UNAVAILABLE, IntegrationErrorCode.TIMEOUT),
                                  auth_ok=code not in (IntegrationErrorCode.AUTH_EXPIRED, IntegrationErrorCode.AUTH_REVOKED,
                                                       IntegrationErrorCode.PERMISSION_DENIED), detail=code.value)

    def read_object(self, object_type: str, external_id: str) -> Optional[Observation]:
        if object_type == "payout":
            return self._read_payout(external_id)
        if object_type == "balance_transaction":
            return self._read_line(external_id)
        raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, f"unsupported object type {object_type!r}")

    def search_objects(self, object_type: str, query: Mapping[str, Any]) -> List[Observation]:
        if object_type == "payout":
            terms = []
            if query.get("status"):
                terms.append(f"status:{query['status']}")
            if query.get("currency"):
                terms.append(f"currency:{str(query['currency']).lower()}")
            if query.get("issued_since"):
                terms.append(f"issued_at:>={query['issued_since']}")
            nodes = self._connection("payouts", {"query": self._filter(terms) or None}, "payouts", first=core.PAYOUT_PAGE_LIMIT)
            return [self._obs("payout", self._payout_fields(self._shape(core.normalise_payout, n), lines=None)) for n in nodes]
        if object_type == "balance_transaction":
            ref = str(query.get("payout", ""))
            payout = self._require_itemisable(ref)
            return [self._obs("balance_transaction", ln) for ln in self._payout_lines(payout["id"])]
        if object_type == "dispute":
            nodes = self._connection("disputes", {"query": None}, "disputes", first=core.PAGE_LIMIT)
            return [self._obs("dispute", self._shape(core.normalise_dispute, n)) for n in nodes]
        raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, f"unsupported object type {object_type!r}")

    def create_object(self, object_type: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        return self._denied()

    def update_object(self, object_type: str, external_id: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        return self._denied()

    def execute_action(self, capability: str, inputs: dict, *, idempotency_key: str = "") -> ActionResult:
        return self._denied()

    def verify_action(self, object_type: str, external_id: str) -> Optional[Observation]:
        return self.read_object(object_type, external_id)

    # ── reads ───────────────────────────────────────────────────────────────────────────────────────────
    def _read_payout(self, ref: str) -> Optional[Observation]:
        if not core.is_payout_ref(ref):
            return None
        payout = self._fetch_payout(ref)
        if payout is None:
            return None
        lines = self._payout_lines(ref) if payout["itemisable"] else None
        return self._obs("payout", self._payout_fields(payout, lines=lines))

    def _fetch_payout(self, ref: str) -> Optional[Dict[str, Any]]:
        data = self._call("payout", {"id": core.payout_gid(ref)})
        node = data.get("node")
        if node is None or (isinstance(node, Mapping) and not node):
            return None
        payout = self._shape(core.normalise_payout, node)
        if payout["id"] != ref:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, "provider returned a different payout")
        self._payouts[ref] = payout
        return payout

    def _read_line(self, line_id: str) -> Optional[Observation]:
        if not core.is_txn_ref(line_id):
            return None
        if line_id in self._lines:
            return self._obs("balance_transaction", self._lines[line_id])
        node = self._call("balance_transaction", {"id": core.txn_gid(line_id)}).get("node")
        if not node:
            return None
        for ln in self._shape(core.normalise_balance_transaction, node):
            self._lines[ln["id"]] = self._with_invoice(ln)
        found = self._lines.get(line_id)
        return self._obs("balance_transaction", found) if found else None

    def _require_itemisable(self, ref: str) -> Dict[str, Any]:
        if not core.is_payout_ref(ref):
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "payout id is not an spo_<digits> reference")
        if ref not in self._payouts and self._fetch_payout(ref) is None:
            raise IntegrationError(IntegrationErrorCode.OBJECT_NOT_FOUND, f"payout {ref}")
        payout = self._payouts[ref]
        if not payout["itemisable"]:
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED,
                                   f"payout is a {payout['transaction_type']} with status {payout['status']}: it has no bank deposit to "
                                   "reconcile against, so its lines are not itemised")
        return payout

    def _payout_lines(self, ref: str) -> List[Dict[str, Any]]:
        payout = self._require_itemisable(ref)
        nodes = self._connection("balance_transactions", {"query": self._shape(core.payout_transactions_filter, ref)},
                                 "balanceTransactions", first=core.PAGE_LIMIT)
        lines = self._shape(lambda ns: core.normalise_balance_transactions(ns, payout_gid_expected=core.payout_gid(ref)), nodes)
        if any(ln["currency"] != payout["currency"] for ln in lines):
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "payout lines are in another currency")
        for ln in lines:
            ln["payout"] = ref
            self._lines[ln["id"]] = self._with_invoice(ln)
        payout["summary_check"] = core.summary_check(payout, lines)
        payout["contains_test_transactions"] = any(ln["test"] for ln in lines)
        return [self._lines[ln["id"]] for ln in lines]

    def _with_invoice(self, ln: Dict[str, Any]) -> Dict[str, Any]:
        if ln["type"] in ("charge", "refund", "dispute"):
            ref = (self._invoice_refs.get(ln.get("order", "")) or self._invoice_refs.get(ln["source"])
                   or self._invoice_refs.get(ln["balance_transaction"]))
            if ref:
                ln["invoice_ref"] = ref
        return ln

    def _payout_fields(self, payout: Mapping[str, Any], *, lines: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
        f = dict(payout)
        if lines is not None:
            f["balance_transactions"] = [ln["id"] for ln in lines]
            f["summary_check"] = self._payouts[payout["id"]].get("summary_check", {"result": "not_compared", "mismatches": []})
            f["contains_test_transactions"] = self._payouts[payout["id"]].get("contains_test_transactions", False)
        return f

    def _obs(self, object_type: str, fields: Mapping[str, Any]) -> Observation:
        return Observation(resource_id=self.provider, object_type=object_type, external_id=str(fields.get("id", "")),
                           normalized_fields=dict(fields), known_at=_now(), source_version=self._version)

    # ── errors ──────────────────────────────────────────────────────────────────────────────────────────
    def _scrub(self, text: Any) -> str:
        return core.clean_text(text, 400).replace(self._token, "«redacted»")

    def _shape(self, fn: Callable[[Any], Any], value: Any) -> Any:
        try:
            return fn(value)
        except core.ShopifyTruncated as e:
            raise IntegrationError(IntegrationErrorCode.PARTIAL_SUCCESS, self._scrub(e)) from None
        except core.ShopifyShapeError as e:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, self._scrub(e)) from None

    def _call(self, name: str, variables: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            return self._gql.run(name, variables)
        except core.ShopifyApiError as e:
            raise IntegrationError(_KIND_TO_CODE.get(e.kind, IntegrationErrorCode.UNKNOWN), self._scrub(f"{e.kind}: {e.message}")) from None

    def _connection(self, name: str, variables: Mapping[str, Any], field: str, *, first: int) -> List[Any]:
        try:
            return self._gql.connection(name, variables, field, first=first, max_pages=self._max_pages)
        except core.ShopifyApiError as e:
            raise IntegrationError(_KIND_TO_CODE.get(e.kind, IntegrationErrorCode.UNKNOWN), self._scrub(f"{e.kind}: {e.message}")) from None
        except core.ShopifyTruncated as e:
            raise IntegrationError(IntegrationErrorCode.PARTIAL_SUCCESS, self._scrub(e)) from None
        except core.ShopifyShapeError as e:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, self._scrub(e)) from None

    def _filter(self, terms: List[str]) -> str:
        return self._shape(lambda t: core.search_filter(*t), terms) if terms else ""

    @staticmethod
    def _denied() -> ActionResult:
        return ActionResult(ok=False, error=IntegrationErrorCode.PERMISSION_DENIED, detail="shopify payouts provider is read-only")

    # ── http (one POST of a named query document; nothing else is sendable) ─────────────────────────────
    def _send(self, body: bytes) -> Tuple[int, Any]:
        headers = {"X-Shopify-Access-Token": self._token, "Content-Type": "application/json", "Accept": "application/json"}
        return self._req("POST", self._url, headers, body)
