"""Stripe payouts — a READ-ONLY IntegrationProvider for payout reconciliation.

Answers what ``run_payout_reconciliation(stripe, bank, accounting, payout_id)`` asks of its ``stripe`` provider:

    read_object("payout", "po_…")               → {id, amount, currency, status, automatic, balance_transactions:[line ids]}
    read_object("balance_transaction", line_id) → {id, type, amount, currency, description}   (the engine's BalanceTxn)

``balance_transactions`` lists the payout's lines in the engine's vocabulary. A Stripe charge carries its processing
fee inside the transaction (``fee``), so one Stripe transaction yields two lines (``txn_x`` charge, ``txn_x:fee`` fee);
a dispute withdrawal yields ``dispute`` + the dispute fee. See :mod:`.stripe_balance_core` for the rules.

Safety properties
  * GET only. There is no code path that sends another method; ``create_object``/``update_object``/``execute_action``
    answer ``permission_denied``. Capabilities ``billing.payout.read`` and ``billing.balance_transaction.list`` are
    tier 1, write false.
  * The key is a *restricted* key (``rk_…``) with read access to Payouts and Balance only; a full ``sk_…`` secret key
    is refused unless ``allow_secret_key=True`` (least privilege). A narrower, explicit opt-in exists for TEST mode only:
    ``allow_test_secret_key=True`` (env ``STRIPE_ALLOW_TEST_SECRET_KEY=1`` through ``live_reconciliation_providers``; default off). It accepts
    ONLY a key starting ``sk_test_``, and only after the first request, ``GET /v1/balance``, answers ``livemode: false`` (checked before
    any other call; a missing or true value refuses). ``sk_live_`` and every other ``sk_`` key stay refused. The provider records a
    warning (``.warnings``) that a full-access test key is in use; it still sends GET only. It comes from ``STRIPE_API_KEY`` (or the
    constructor), is sent only in the Authorization header over https, and appears in no error or observation.
  * A manual payout cannot be itemised by Stripe; asking for its lines raises ``validation_failed`` rather than
    returning an empty (and therefore falsely "reconciled-looking") list.
  * Pagination follows ``has_more`` and refuses to return a partial list.

Offline-tested against recorded-style fixtures; nothing here has been run against a live Stripe account.
"""
from __future__ import annotations

import os
import re
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ..contracts import Observation, _now
from ..provider import ActionResult, IntegrationError, IntegrationErrorCode, ProviderHealth
from . import stripe_balance_core as core
from ._wire import http_request

Request = Callable[[str, str, Mapping[str, str], Optional[bytes]], Tuple[int, Any]]

_PO = re.compile(r"^po_[A-Za-z0-9_]{3,80}$")
_TXN = re.compile(r"^txn_[A-Za-z0-9_]{3,80}(:fee)?$")


class StripePayoutsProvider:
    provider = "stripe"

    def __init__(self, api_key: str = "", *, request: Request = http_request, allow_secret_key: bool = False,
                 allow_test_secret_key: bool = False, api_version: Optional[str] = None, max_pages: int = core.DEFAULT_MAX_PAGES,
                 base_url: str = core.API_BASE, sleep: Callable[[float], None] = time.sleep,
                 invoice_refs: Optional[Mapping[str, str]] = None):
        key = api_key or os.environ.get("STRIPE_API_KEY", "")
        if not key:
            raise IntegrationError(IntegrationErrorCode.AUTH_REVOKED, "no Stripe key: set STRIPE_API_KEY")
        self.warnings: List[str] = []
        self._needs_test_mode_proof = False
        if key.startswith("sk_") and not allow_secret_key:
            if allow_test_secret_key and key.startswith("sk_test_"):
                self._needs_test_mode_proof = True      # proven by the first call, GET /v1/balance, before anything else
            else:
                raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED,
                                       "refusing a full secret key (sk_…); create a restricted read-only key (rk_…)")
        if not key.startswith(("rk_", "sk_")):
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "not a Stripe API key")
        self._key = key
        self._req = request
        self._max_pages = max_pages
        self._base = base_url.rstrip("/")
        self._sleep = sleep
        # source id (ch_/py_/re_/du_) or balance-transaction id -> the accounting system's invoice number. Stripe's balance
        # transactions name no QuickBooks document, so a refund or dispute can only be settled against an invoice when the
        # caller (an invoice sync, or the operator for a demo) supplies this link. Without it the accounting contract refuses
        # the refund line: it is never guessed.
        self._invoice_refs = {str(k): str(v) for k, v in (invoice_refs or {}).items()}
        self._version = core.STRIPE_API_VERSION if api_version is None else api_version
        self._payouts: Dict[str, Dict[str, Any]] = {}
        self._lines: Dict[str, Dict[str, Any]] = {}

    # ── contract ────────────────────────────────────────────────────────────────────────────────────────
    def describe_capabilities(self) -> Tuple[str, ...]:
        return ("billing.payout.read", "billing.balance_transaction.list", "object.read")

    def health(self) -> ProviderHealth:
        try:
            self._get("payouts", {"limit": 1})
            return ProviderHealth(self.provider, healthy=True, auth_ok=True)
        except IntegrationError as e:
            return ProviderHealth(self.provider, healthy=e.code not in (IntegrationErrorCode.PROVIDER_UNAVAILABLE,
                                                                       IntegrationErrorCode.TIMEOUT),
                                  auth_ok=e.code not in (IntegrationErrorCode.AUTH_EXPIRED,
                                                         IntegrationErrorCode.AUTH_REVOKED,
                                                         IntegrationErrorCode.PERMISSION_DENIED),
                                  detail=e.code.value)

    def read_object(self, object_type: str, external_id: str) -> Optional[Observation]:
        if object_type == "payout":
            return self._read_payout(external_id)
        if object_type == "balance_transaction":
            return self._read_line(external_id)
        raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, f"unsupported object type {object_type!r}")

    def search_objects(self, object_type: str, query: Mapping[str, Any]) -> List[Observation]:
        if object_type == "payout":
            params: Dict[str, Any] = {"limit": core.PAGE_LIMIT}
            for k in ("status", "arrival_date", "created"):       # server-side filters Stripe documents
                if k in query:
                    params[k] = query[k]
            raws = self._list("payouts", params)
            return [self._obs("payout", self._payout_fields(core.normalise_payout(r), lines=None)) for r in raws]
        if object_type == "balance_transaction" and query.get("scope") == "account":
            return [self._obs("balance_transaction", ln) for ln in self._account_lines()]
        if object_type == "balance_transaction":
            pid = str(query.get("payout", ""))
            payout = self._require_itemisable(pid)
            return [self._obs("balance_transaction", ln) for ln in self._payout_lines(payout["id"])]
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
    def _read_payout(self, payout_id: str) -> Optional[Observation]:
        if not _PO.match(str(payout_id)):
            return None
        status, body = self._get(f"payouts/{urllib.parse.quote(payout_id, safe='')}", {}, allow_404=True)
        if status == 404:
            return None
        payout = self._shape(core.normalise_payout, body)
        if payout["id"] != payout_id:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, "provider returned a different payout")
        self._payouts[payout_id] = payout
        lines = self._payout_lines(payout_id) if payout["automatic"] else None
        return self._obs("payout", self._payout_fields(payout, lines=lines))

    def _read_line(self, line_id: str) -> Optional[Observation]:
        if not _TXN.match(str(line_id)):
            return None
        if line_id in self._lines:
            return self._obs("balance_transaction", self._lines[line_id])
        txn = line_id.split(":")[0]
        status, body = self._get(f"balance_transactions/{urllib.parse.quote(txn, safe='')}", {}, allow_404=True)
        if status == 404:
            return None
        for ln in self._shape(lambda r: core.normalise_balance_transaction(r), body):
            self._lines[ln["id"]] = ln
        found = self._lines.get(line_id)
        return self._obs("balance_transaction", found) if found else None

    def _require_itemisable(self, payout_id: str) -> Dict[str, Any]:
        if not _PO.match(str(payout_id)):
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "payout id is not a po_… identifier")
        if payout_id not in self._payouts:
            if self._read_payout(payout_id) is None:
                raise IntegrationError(IntegrationErrorCode.OBJECT_NOT_FOUND, f"payout {payout_id}")
        payout = self._payouts[payout_id]
        if not payout["automatic"]:
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED,
                                   "manual payout: Stripe does not itemise manual payouts "
                                   "(balance_transactions?payout= is for automatic payouts only)")
        return payout

    def _account_lines(self) -> List[Dict[str, Any]]:
        """Every balance transaction of the account (a read-only evidence view, e.g. to check a seeded sandbox before any payout exists).
        These lines belong to no payout; they are never used to book anything."""
        raws = self._list("balance_transactions", {"limit": core.PAGE_LIMIT})
        try:
            lines = core.normalise_balance_transactions(raws)
        except core.StripeShapeError as e:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, core.clean_text(e)) from None
        for ln in lines:
            ln["payout"] = ""
            self._link(ln)
        return lines

    def _link(self, ln: Dict[str, Any]) -> None:
        # a dispute's fee belongs to the invoice of the disputed charge, so it carries the same link as the withdrawal
        if ln["type"] in ("charge", "refund", "dispute") or (ln["type"] == "fee" and ln["reporting_category"] == "dispute"):
            ref = self._invoice_refs.get(ln["source"]) or self._invoice_refs.get(ln["balance_transaction"])
            if ref:
                ln["invoice_ref"] = ref

    def _payout_lines(self, payout_id: str) -> List[Dict[str, Any]]:
        payout = self._require_itemisable(payout_id)
        raws = self._list("balance_transactions", {"payout": payout_id, "limit": core.PAGE_LIMIT})
        try:
            lines = core.normalise_balance_transactions(raws, payout_id=payout_id)
        except core.StripeShapeError as e:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, core.clean_text(e)) from None
        if lines and any(ln["currency"] != payout["currency"] for ln in lines):
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "payout lines are in another currency")
        for ln in lines:
            ln["payout"] = payout_id
            self._link(ln)
            self._lines[ln["id"]] = ln
        return lines

    def _payout_fields(self, payout: Mapping[str, Any], *, lines: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
        f = dict(payout)
        f["itemisable"] = bool(payout["automatic"])
        if lines is not None:
            f["balance_transactions"] = [ln["id"] for ln in lines]
        return f

    def _obs(self, object_type: str, fields: Mapping[str, Any]) -> Observation:
        return Observation(resource_id=self.provider, object_type=object_type, external_id=str(fields.get("id", "")),
                           normalized_fields=dict(fields), known_at=_now(), source_version=self._version)

    @staticmethod
    def _shape(fn: Callable[[Any], Any], body: Any) -> Any:
        try:
            return fn(body)
        except core.StripeShapeError as e:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, core.clean_text(e)) from None

    @staticmethod
    def _denied() -> ActionResult:
        return ActionResult(ok=False, error=IntegrationErrorCode.PERMISSION_DENIED,
                            detail="stripe payouts provider is read-only")

    # ── http (GET only) ─────────────────────────────────────────────────────────────────────────────────
    def _headers(self) -> Dict[str, str]:
        h = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        if self._version:
            h["Stripe-Version"] = self._version
        return h

    def _get(self, path: str, params: Mapping[str, Any], *, allow_404: bool = False) -> Tuple[int, Any]:
        if self._needs_test_mode_proof:
            self._prove_test_mode()
        return self._http_get(path, params, allow_404=allow_404)

    def _prove_test_mode(self) -> None:
        """The opt-in for a full ``sk_test_`` key: the very first request is ``GET /v1/balance`` and it must say ``livemode`` is exactly
        false. Anything else (true, missing, an error) refuses, and no other call is made."""
        _, body = self._http_get("balance", {})
        if not isinstance(body, Mapping) or body.get("livemode") is not False:
            raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED,
                                   "refusing the sk_test_ opt-in: /v1/balance did not report livemode=false (this provider never uses a "
                                   "full-access key against a live account)")
        self._needs_test_mode_proof = False
        self.warnings.append("WARNING: a full-access Stripe TEST key (sk_test_) is in use under an explicit opt-in; "
                             "livemode=false was confirmed by /v1/balance; this provider sends GET requests only. "
                             "Prefer a restricted read-only key (rk_test_).")

    def _http_get(self, path: str, params: Mapping[str, Any], *, allow_404: bool = False) -> Tuple[int, Any]:
        url = f"{self._base}/{path}" + (("?" + urllib.parse.urlencode(params)) if params else "")
        for attempt in range(4):
            try:
                status, body = self._req("GET", url, self._headers(), None)
            except TimeoutError:
                if attempt < 3:
                    self._sleep(min(2 ** attempt, 8))
                    continue
                raise IntegrationError(IntegrationErrorCode.TIMEOUT, "stripe request timed out") from None
            if status in (429, 0) or status >= 500:
                if attempt < 3:
                    self._sleep(min(2 ** attempt, 8))
                    continue
            break
        if status == 404 and allow_404:
            return 404, {}
        if 200 <= status < 300:
            return status, body
        msg = core.stripe_error_message(body)
        code = {401: IntegrationErrorCode.AUTH_EXPIRED, 403: IntegrationErrorCode.PERMISSION_DENIED,
                404: IntegrationErrorCode.OBJECT_NOT_FOUND, 429: IntegrationErrorCode.RATE_LIMITED}.get(
            status, IntegrationErrorCode.PROVIDER_UNAVAILABLE if status >= 500 or status == 0
            else IntegrationErrorCode.VALIDATION_FAILED)
        raise IntegrationError(code, f"http {status} {msg}".strip().replace(self._key, "«redacted»"))

    def _list(self, path: str, params: Mapping[str, Any]) -> List[Any]:
        def fetch(cursor: str) -> Mapping:
            p = dict(params)
            if cursor:
                p["starting_after"] = cursor
            return self._get(path, p)[1]
        try:
            return core.paginate(fetch, max_pages=self._max_pages)
        except core.StripeTruncated as e:
            raise IntegrationError(IntegrationErrorCode.PARTIAL_SUCCESS, core.clean_text(e)) from None
        except core.StripeShapeError as e:
            raise IntegrationError(IntegrationErrorCode.SCHEMA_CHANGED, core.clean_text(e)) from None
