"""Xero Accounting API (OAuth 2.0) — pure, stdlib-only core.

THIS FILE IS DELIBERATELY IDENTICAL in two repositories (agentic-os ``agentic_os/integration/providers/`` and
redevops-connectors ``redevops_connectors/providers/``); a test in each pins its sha256. It imports nothing from either
package. The wrappers (an ``IntegrationProvider`` here, an ``IntegrationAdapter`` there) only translate types.

THE LIMIT THIS CORE IS BUILT AROUND (verified against Xero's own OpenAPI spec, see docs/XERO_INTEGRATION.md): the
Accounting API cannot mark a bank statement line as reconciled, cannot match a transaction to a statement line, and does
not expose unreconciled statement lines. ``IsReconciled`` is a flag Xero lets *conversion* apps set on a bank transaction
or payment when no statement line exists; using it would stamp "reconciled" on entries nobody matched to a bank line, which
defeats the control, so every outbound body is scanned and ``IsReconciled`` is REFUSED. Xero's developer terms (cl. 29) also
ban bots that simulate user actions, so nothing here (or anywhere) drives Xero's reconcile screen.

What this core does instead: it posts RECONCILIATION-READY entries (a RECEIVE bank transaction for a payout, a payment
against an invoice, a manual journal on non-bank accounts, a credit note) so that a person can confirm the match in Xero,
reads each one back independently, proves it balances, and later reports ``IsReconciled`` (a read) so the workflow can
show that a human confirmation happened. It never writes a reconciliation.

What is in here
  * OAuth2 with **rotating refresh tokens**: Xero returns a NEW refresh token on every refresh and the old one stops
    working, so the new record is persisted *before* the access token is handed out; a failure to persist is loud and
    retried; concurrent refreshes are serialised; no token ever appears in an error.
  * ``GET /connections`` tenant discovery; every API call carries ``xero-tenant-id``.
  * The REST client: pagination, ``where`` filters built from a whitelist, ``Idempotency-Key`` on every write, 429 handling
    (``Retry-After``; the minute limit waits, the daily limit stops), limit headers recorded, retry of 5xx only when safe.
  * Exact money: ``Decimal`` end to end, integer minor units at the boundary, refuse (never round) sub-cent precision.
  * Reconciliation-ready writes with independent read-back, and a human-confirmation read.

Everything the provider returns is untrusted data: field types are checked, text is length-limited.
Fixture-verified only: nothing here has been run against a live Xero organisation (not even the Demo Company).
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

# ── constants ────────────────────────────────────────────────────────────────────────────────────────────
AUTHORIZE_URL = "https://login.xero.com/identity/connect/authorize"
TOKEN_URL = "https://identity.xero.com/connect/token"
CONNECTIONS_URL = "https://api.xero.com/connections"
REVOKE_URL = "https://identity.xero.com/connect/revocation"
API_BASE = "https://api.xero.com/api.xro/2.0"

#: Granular scopes (apps created on/after 2026-03-02 get ONLY these; older apps may still hold the broad
#: ``accounting.transactions``). ``offline_access`` is what makes Xero issue a refresh token. UNVERIFIED against a live
#: consent screen: the granular names come from Xero's FAQ and the xero-mcp-server README.
SCOPES_READ: Tuple[str, ...] = ("offline_access", "accounting.invoices.read", "accounting.payments.read",
                                "accounting.banktransactions.read", "accounting.manualjournals.read",
                                "accounting.settings.read")
SCOPES_WRITE: Tuple[str, ...] = ("offline_access", "accounting.invoices", "accounting.payments",
                                 "accounting.banktransactions", "accounting.manualjournals", "accounting.settings.read")

#: capability-style name -> (collection path / response key, id field, supports ``page``/``pageSize``)
READ_ENTITIES: Dict[str, Tuple[str, str, bool]] = {
    "invoice": ("Invoices", "InvoiceID", True), "payment": ("Payments", "PaymentID", True),
    "bank_transaction": ("BankTransactions", "BankTransactionID", True), "account": ("Accounts", "AccountID", False),
    "credit_note": ("CreditNotes", "CreditNoteID", True), "manual_journal": ("ManualJournals", "ManualJournalID", True),
}
PAGE_SIZE = 100
#: Bodies Xero would accept but we must never send: see the module docstring.
FORBIDDEN_FIELDS = frozenset({"IsReconciled", "isreconciled"})
#: Xero's published limits (https://developer.xero.com/faq/limits, read 2026-12-12): 5 concurrent, 60/min per tenant,
#: 1,000/day on free plans and 5,000/day on higher plans, 10,000/min per app. Not configurable here.
MAX_RETRY_WAIT = 65.0           # a minute-limit Retry-After above this is returned to the caller, not slept through

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_CODE = re.compile(r"^[A-Za-z0-9._-]{1,10}$")
_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,63}$")
_OPS = frozenset({"==", "!=", "<", ">", "<=", ">="})
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_PAYOUT_REF = re.compile(r"redevops:payout=([A-Za-z0-9_]{3,80});")
_TAG = re.compile(r"\[inv=([^\]\s]*) src=([^\]\s]*)\]")


class XeroError(Exception):
    """A normalised failure. ``code``: auth_expired, auth_revoked, rate_limited, object_not_found, conflict,
    validation_failed, provider_unavailable, timeout, duplicate, permission_denied, schema_changed, unknown. The message
    never contains a credential. ``retry_after`` (seconds) is set on rate_limited when Xero said how long to wait."""

    def __init__(self, code: str, detail: str = "", *, retry_after: Optional[float] = None):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail, self.retry_after = code, detail, retry_after


def clean_text(value: Any, limit: int = 300) -> str:
    return _CTRL.sub(" ", str(value if value is not None else ""))[:limit]


def check_guid(value: Any, what: str = "id") -> str:
    v = str(value or "").strip()
    if not _GUID.match(v):
        raise XeroError("validation_failed", f"{what} must be a GUID")
    return v.lower()


def check_code(value: Any, what: str = "account code") -> str:
    v = str(value or "").strip()
    if not _CODE.match(v):
        raise XeroError("validation_failed", f"{what} must be a Xero account code (<= 10 chars, [A-Za-z0-9._-])")
    return v


# ── exact money ──────────────────────────────────────────────────────────────────────────────────────────
def to_decimal(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise XeroError("schema_changed", "amount is a boolean")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, str)):
        try:
            d = Decimal(str(value))
        except InvalidOperation:
            raise XeroError("schema_changed", "amount is not a number") from None
    elif isinstance(value, float):
        d = Decimal(repr(value))
    else:
        raise XeroError("schema_changed", "amount is not a number")
    if not d.is_finite():
        raise XeroError("schema_changed", "amount is not finite")
    return d


def dec_to_minor(d: Decimal) -> int:
    scaled = d * 100
    if scaled != scaled.to_integral_value():
        raise XeroError("validation_failed", "amount has more than two decimal places")
    return int(scaled)


def minor_to_dec(minor: int) -> Decimal:
    if isinstance(minor, bool) or not isinstance(minor, int):
        raise XeroError("validation_failed", "minor-unit amount must be an integer")
    return (Decimal(minor) / 100).quantize(Decimal("0.01"))


_DEC_MARK = "\u0001DEC:"


def dumps_exact(obj: Any) -> bytes:
    """JSON with Decimal written as the exact number text (``9240.70``), never through a float."""
    def default(o: Any) -> Any:
        if isinstance(o, Decimal):
            return f"{_DEC_MARK}{o.quantize(Decimal('0.01')):f}"
        raise TypeError(f"not serialisable: {type(o).__name__}")
    text = json.dumps(obj, default=default, separators=(",", ":"), ensure_ascii=True)
    text = re.sub(r'"' + re.escape("\\u0001DEC:") + r'(-?\d+\.\d{2})"', r"\1", text)
    return text.encode("ascii")


def loads_exact(text: str) -> Any:
    return json.loads(text, parse_float=Decimal)


_MSDATE = re.compile(r"^/Date\((-?\d+)(?:[+-]\d{4})?\)/$")


def parse_date(raw: Mapping[str, Any], *keys: str) -> str:
    """A Xero date field -> ``YYYY-MM-DD``. Xero sends both ``DateString`` (ISO) and ``Date`` (``/Date(ms+0000)/``)."""
    for k in keys:
        v = raw.get(k)
        if isinstance(v, str) and v:
            if re.match(r"^\d{4}-\d{2}-\d{2}", v):
                return v[:10]
            m = _MSDATE.match(v)
            if m:
                return datetime.datetime.fromtimestamp(int(m.group(1)) / 1000.0, datetime.timezone.utc).date().isoformat()
    return ""


# ── where-clause building (whitelisted; values typed, quoted and checked) ────────────────────────────────
class Guid(str):
    """A value to be sent as ``Guid("…")`` in a ``where`` filter."""


def _where_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Guid):
        return f'Guid("{check_guid(value)}")'
    if isinstance(value, datetime.date):
        return f"DateTime({value.year},{value.month:02d},{value.day:02d})"
    if isinstance(value, (int, Decimal)):
        return str(value)
    text = str(value)
    if _CTRL.search(text) or '"' in text or "\\" in text:
        raise XeroError("validation_failed", "a filter value may not contain quotes, backslashes or control characters")
    return f'"{text}"'


def build_where(conds: Optional[Mapping[str, Any]]) -> str:
    parts: List[str] = []
    for key, val in (conds or {}).items():
        if not _FIELD.match(str(key)):
            raise XeroError("validation_failed", f"bad filter field {key!r}")
        op = "=="
        if isinstance(val, tuple):
            op, val = val
            if op not in _OPS:
                raise XeroError("validation_failed", f"operator {op!r} not allowed")
        parts.append(f"{key}{op}{_where_value(val)}")
    return " AND ".join(parts)


# ── token management (rotation) ──────────────────────────────────────────────────────────────────────────
class TokenStore:
    """Durable home of ``{access_token, refresh_token, expires_at, tenant_id}``. ``save`` must not return until durable."""

    def load(self) -> Optional[Dict[str, Any]]:  # pragma: no cover - interface
        raise NotImplementedError

    def save(self, record: Mapping[str, Any]) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class MemoryTokenStore(TokenStore):
    def __init__(self, record: Optional[Mapping[str, Any]] = None, *, fail_saves: int = 0):
        self._rec = dict(record) if record else None
        self.fail_saves, self.saves = fail_saves, 0

    def load(self) -> Optional[Dict[str, Any]]:
        return dict(self._rec) if self._rec else None

    def save(self, record: Mapping[str, Any]) -> None:
        if self.fail_saves > 0:
            self.fail_saves -= 1
            raise OSError("simulated persistence failure")
        self.saves += 1
        self._rec = dict(record)


class FileTokenStore(TokenStore):
    """A JSON file readable by the owner only (0600, parent 0700), replaced atomically (temp + fsync + rename)."""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)

    def load(self) -> Optional[Dict[str, Any]]:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                rec = json.load(fh)
            return rec if isinstance(rec, dict) else None
        except FileNotFoundError:
            return None

    def save(self, record: Mapping[str, Any]) -> None:
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".xero-token-", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                os.fchmod(fh.fileno(), 0o600)
                json.dump(dict(record), fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            dfd = os.open(d, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


#: post_form(url, headers, body_bytes) -> (status, parsed-json-or-{})
PostForm = Callable[[str, Mapping[str, str], bytes], Tuple[int, Any]]


def basic_auth_header(client_id: str, client_secret: str) -> str:
    return "Basic " + base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")


class XeroTokenManager:
    """Hands out a valid access token, refreshing and **persisting the rotated refresh token** when needed.
    Ordering is the point: refresh -> persist -> only then return the access token. If persisting fails the new refresh
    token exists only in memory (``pending``); the next call retries the save first and this call raises (naming no token)."""

    def __init__(self, *, client_id: str, client_secret: Callable[[], str], store: TokenStore, post_form: PostForm,
                 bootstrap_refresh_token: Callable[[], str] = lambda: "", clock: Callable[[], float] = time.time,
                 skew: float = 120.0, token_url: str = TOKEN_URL):
        self._client_id, self._client_secret, self._store, self._post = client_id, client_secret, store, post_form
        self._bootstrap, self._clock, self._skew, self._url = bootstrap_refresh_token, clock, skew, token_url
        self._lock = threading.RLock()
        self.pending: Optional[Dict[str, Any]] = None
        self.refreshes = 0

    def _secrets(self, rec: Optional[Mapping[str, Any]]) -> Tuple[str, ...]:
        vals = [self._client_secret()] if self._client_secret else []
        for r in (rec or {}, self.pending or {}):
            vals += [str(r.get("access_token", "")), str(r.get("refresh_token", ""))]
        return tuple(v for v in vals if v)

    def scrub(self, text: str) -> str:
        out = text
        for s in self._secrets(self._store.load()):
            out = out.replace(s, "«redacted»")
        return out

    def access_token(self) -> str:
        with self._lock:
            self._flush_pending()
            rec = self._store.load() or {}
            tok, exp = rec.get("access_token"), rec.get("expires_at")
            if isinstance(tok, str) and tok and isinstance(exp, (int, float)) and exp - self._skew > self._clock():
                return tok
            return self._refresh(rec)

    def force_refresh(self) -> str:
        with self._lock:
            self._flush_pending()
            return self._refresh(self._store.load() or {})

    def tenant_id(self) -> str:
        rec = self._store.load() or {}
        return str(rec.get("tenant_id") or rec.get("account_ref") or "")

    def _flush_pending(self) -> None:
        if self.pending is not None:
            try:
                self._store.save(self.pending)
            except Exception:  # noqa: BLE001
                raise XeroError("unknown", "the rotated refresh token is still not persisted; fix the token store "
                                           "(the credential is held in memory only) before continuing") from None
            self.pending = None

    def _refresh(self, rec: Mapping[str, Any]) -> str:
        refresh = str(rec.get("refresh_token") or "") or self._bootstrap()
        if not refresh:
            raise XeroError("auth_revoked", "no refresh token available; run the connect flow")
        headers = {"Authorization": basic_auth_header(self._client_id, self._client_secret()), "Accept": "application/json",
                   "Content-Type": "application/x-www-form-urlencoded"}
        body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": refresh}).encode("ascii")
        status, data = self._post(self._url, headers, body)
        data = data if isinstance(data, Mapping) else {}
        if status in (400, 401):
            err = clean_text(data.get("error"), 40)
            # invalid_grant: dead refresh token (unused too long, revoked, or an older one that was rotated away)
            raise XeroError("auth_revoked" if err in ("invalid_grant", "") else "auth_expired",
                            f"token refresh refused ({err or status}); re-run the connect flow")
        if status == 429:
            raise XeroError("rate_limited", "token endpoint rate limited")
        if status >= 500 or status == 0:
            raise XeroError("provider_unavailable", f"token endpoint unavailable ({status}); nothing rotated")
        access = data.get("access_token")
        if status != 200 or not isinstance(access, str) or not access:
            raise XeroError("schema_changed", f"token endpoint answered {status} without an access token")
        new_refresh = data.get("refresh_token")
        now = self._clock()
        new = dict(rec)
        new["access_token"] = access
        new["refresh_token"] = new_refresh if isinstance(new_refresh, str) and new_refresh else refresh
        ei = data.get("expires_in")
        new["expires_at"] = now + (float(ei) if isinstance(ei, (int, float)) and not isinstance(ei, bool) and ei > 0 else 1800.0)
        self.refreshes += 1
        self.pending = new
        try:
            self._store.save(new)
        except Exception:  # noqa: BLE001 - nothing of the record may reach the message
            raise XeroError("unknown", "refreshed, but the rotated refresh token could not be persisted; the "
                                       "credential is held in memory only — fix the token store, then retry") from None
        self.pending = None
        return access


#: request(method, url, headers, body_or_None) -> (status, response headers (lower-case names), parsed json with Decimal or {})
Request = Callable[[str, str, Mapping[str, str], Optional[bytes]], Tuple[int, Mapping[str, str], Any]]


def list_connections(request: Request, access_token: str) -> List[Dict[str, str]]:
    """``GET /connections``: the organisations (tenants) the user authorised. For an accounting firm this is the client list."""
    status, _h, data = request("GET", CONNECTIONS_URL, {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}, None)
    if status in (401, 403):
        raise XeroError("auth_expired", f"connections refused ({status})")
    if status != 200 or not isinstance(data, list):
        raise XeroError("schema_changed", f"connections answered {status} without a list")
    out = []
    for c in data:
        if isinstance(c, Mapping) and _GUID.match(str(c.get("tenantId", ""))):
            out.append({"tenant_id": str(c["tenantId"]).lower(), "tenant_type": clean_text(c.get("tenantType"), 30),
                        "tenant_name": clean_text(c.get("tenantName"), 120)})
    return out


# ── REST client ──────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class RateLimits:
    """The last limit headers Xero sent (``X-DayLimit-Remaining`` / ``X-MinLimit-Remaining`` / ``X-AppMinLimit-Remaining``)."""
    day_remaining: Optional[int] = None
    min_remaining: Optional[int] = None
    app_min_remaining: Optional[int] = None
    last_problem: str = ""
    throttled: int = 0           # how many 429s were answered


def _int_header(h: Mapping[str, str], name: str) -> Optional[int]:
    try:
        return int(str(h.get(name, "")).strip())
    except ValueError:
        return None


def _errors(body: Any) -> str:
    """Xero validation/ API errors: ``{"Message":…, "Elements":[{"ValidationErrors":[{"Message":…}]}]}``."""
    try:
        msgs = [clean_text(body.get("Message") or body.get("Detail") or body.get("Title") or "", 120)]
        for el in body.get("Elements") or []:
            msgs += [clean_text(v.get("Message"), 160) for v in (el.get("ValidationErrors") or [])]
        return clean_text("; ".join(m for m in msgs if m), 300)
    except Exception:  # noqa: BLE001
        return ""


class XeroClient:
    def __init__(self, *, tokens: XeroTokenManager, request: Request, tenant_id: str, base: str = API_BASE,
                 sleep: Callable[[float], None] = time.sleep, retries: int = 3, max_wait: float = MAX_RETRY_WAIT):
        self._tokens, self._req = tokens, request
        self.tenant_id = check_guid(tenant_id, "tenant id")
        self._base, self._sleep, self._retries, self._max_wait = base.rstrip("/"), sleep, retries, max_wait
        self.limits = RateLimits()
        self._accounts_cache: Optional[Dict[str, Dict[str, Any]]] = None

    def _url(self, path: str, params: Mapping[str, Any]) -> str:
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        return f"{self._base}/{path}" + (f"?{qs}" if qs else "")

    def _note_limits(self, h: Mapping[str, str]) -> None:
        for attr, name in (("day_remaining", "x-daylimit-remaining"), ("min_remaining", "x-minlimit-remaining"),
                           ("app_min_remaining", "x-appminlimit-remaining")):
            v = _int_header(h, name)
            if v is not None:
                setattr(self.limits, attr, v)

    def _call(self, method: str, path: str, params: Mapping[str, Any], body: Optional[bytes], *, retry_safe: bool,
              idempotency_key: str = "") -> Any:
        if idempotency_key and not _KEY.match(idempotency_key):
            raise XeroError("validation_failed", "Idempotency-Key must be <= 128 chars of [A-Za-z0-9_.:-]")
        url = self._url(path, params)
        refreshed, attempt = False, 0
        while True:
            if self.limits.day_remaining is not None and self.limits.day_remaining <= 0:
                raise XeroError("rate_limited", "the daily call limit for this organisation is exhausted; retry after it resets",
                                retry_after=None)
            token = self._tokens.access_token()
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "xero-tenant-id": self.tenant_id}
            if body is not None:
                headers["Content-Type"] = "application/json"
            if idempotency_key:
                headers["Idempotency-Key"] = idempotency_key
            try:
                status, rh, data = self._req(method, url, headers, body)
            except TimeoutError:
                if retry_safe and attempt < self._retries:
                    attempt += 1
                    self._sleep(min(2 ** attempt, 8))
                    continue
                raise XeroError("timeout", "request timed out") from None
            rh = {str(k).lower(): v for k, v in (rh or {}).items()}
            self._note_limits(rh)
            if status == 401 and not refreshed:
                refreshed = True
                self._tokens.force_refresh()
                continue
            if status == 429:                         # rejected before processing, so safe to repeat for every method
                self.limits.throttled += 1
                problem = clean_text(rh.get("x-rate-limit-problem"), 20).lower()
                self.limits.last_problem = problem
                try:
                    wait = float(rh.get("retry-after", ""))
                except ValueError:
                    wait = 60.0
                if problem == "day":
                    self.limits.day_remaining = 0
                    raise XeroError("rate_limited", "daily limit reached (X-Rate-Limit-Problem: day)", retry_after=wait or None)
                if wait > self._max_wait or attempt >= self._retries:
                    raise XeroError("rate_limited", f"rate limited ({problem or 'minute'}); retry after {int(wait)}s", retry_after=wait)
                attempt += 1
                self._sleep(max(wait, 0.0))
                continue
            if (status >= 500 or status == 0) and retry_safe and attempt < self._retries:
                attempt += 1
                self._sleep(min(2 ** attempt, 8))
                continue
            break
        if 200 <= status < 300:
            if not isinstance(data, Mapping):
                raise XeroError("schema_changed", "answer is not a JSON object")
            return data
        detail = self._tokens.scrub(_errors(data) if isinstance(data, Mapping) else "")
        code = {401: "auth_expired", 403: "permission_denied", 404: "object_not_found", 409: "conflict",
                429: "rate_limited"}.get(status)
        if code is None:
            code = "provider_unavailable" if status >= 500 or status == 0 else "validation_failed"
        raise XeroError(code, f"http {status} {detail}".strip())

    # reads ------------------------------------------------------------------------------------------------
    def list(self, kind: str, where: Optional[Mapping[str, Any]] = None, *, page: int = 1, all_pages: bool = False,
             max_pages: int = 50, order: str = "") -> List[Dict[str, Any]]:
        if kind not in READ_ENTITIES:
            raise XeroError("validation_failed", f"{kind!r} is not readable here")
        coll, _idf, paged = READ_ENTITIES[kind]
        if order and not _FIELD.match(order.split()[0]):
            raise XeroError("validation_failed", "bad order field")
        out: List[Dict[str, Any]] = []
        pg = max(1, int(page))
        for _ in range(max(1, max_pages) if paged else 1):
            params: Dict[str, Any] = {"where": build_where(where), "order": order}
            if paged:
                params.update(page=pg, pageSize=PAGE_SIZE)
            data = self._call("GET", coll, params, None, retry_safe=True)
            rows = data.get(coll, [])
            if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
                raise XeroError("schema_changed", f"{coll} is not a list of objects")
            out.extend(dict(r) for r in rows)
            if not paged or not all_pages or len(rows) < PAGE_SIZE:
                return out
            pg += 1
        raise XeroError("validation_failed", f"more than {max_pages} pages of {coll}; narrow the query")

    def get(self, kind: str, entity_id: str) -> Optional[Dict[str, Any]]:
        if kind not in READ_ENTITIES:
            raise XeroError("validation_failed", f"{kind!r} is not readable here")
        coll = READ_ENTITIES[kind][0]
        try:
            data = self._call("GET", f"{coll}/{check_guid(entity_id)}", {}, None, retry_safe=True)
        except XeroError as e:
            if e.code == "object_not_found":
                return None
            raise
        rows = data.get(coll, [])
        return dict(rows[0]) if isinstance(rows, list) and rows and isinstance(rows[0], Mapping) else None

    def accounts(self, *, refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        """Chart of accounts keyed by Code AND AccountID (lower-case), normalised; cached per client."""
        if self._accounts_cache is None or refresh:
            idx: Dict[str, Dict[str, Any]] = {}
            for raw in self.list("account"):
                n = normalise_entity("account", raw)
                idx[n["id"]] = n
                if n.get("code"):
                    idx[n["code"]] = n
            self._accounts_cache = idx
        return self._accounts_cache

    # writes -----------------------------------------------------------------------------------------------
    def put(self, kind: str, obj: Mapping[str, Any], *, idempotency_key: str) -> Dict[str, Any]:
        """``PUT`` one object with ``Idempotency-Key`` (mandatory: a write without one is refused). Retried like a read
        because a repeat with the same key is safe. Refuses a body carrying ``IsReconciled``."""
        if not idempotency_key:
            raise XeroError("validation_failed", "an Idempotency-Key is required for every write")
        refuse_forbidden(obj)
        coll = READ_ENTITIES[kind][0]
        data = self._call("PUT", coll, {}, dumps_exact({coll: [dict(obj)]}), retry_safe=True, idempotency_key=idempotency_key)
        rows = data.get(coll)
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], Mapping):
            raise XeroError("schema_changed", f"no {coll} object in the answer")
        return dict(rows[0])


def refuse_forbidden(obj: Any, _path: str = "") -> None:
    """Walk an outbound body; ``IsReconciled`` anywhere is a refusal (see the module docstring)."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if str(k) in FORBIDDEN_FIELDS or str(k).lower() in FORBIDDEN_FIELDS:
                raise XeroError("validation_failed", f"{_path}{k} may not be sent: this connector never marks anything reconciled "
                                                      "(a person confirms the match in Xero)")
            refuse_forbidden(v, f"{_path}{k}.")
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            refuse_forbidden(v, _path)


# ── read normalisation (whitelisted fields, minor units, flat references) ────────────────────────────────
def _ref(v: Any, key: str) -> str:
    return clean_text(v.get(key, ""), 60) if isinstance(v, Mapping) else ""


def _money(raw: Mapping[str, Any], src: str) -> Optional[int]:
    return dec_to_minor(to_decimal(raw[src])) if raw.get(src) is not None else None


def normalise_entity(kind: str, raw: Mapping[str, Any]) -> Dict[str, Any]:
    """Whitelisted fields only; amounts integer minor units; unknown fields dropped (nothing is passed through)."""
    if not isinstance(raw, Mapping):
        raise XeroError("schema_changed", f"{kind} is not an object")
    idf = READ_ENTITIES[kind][1]
    rid = raw.get(idf)
    if not isinstance(rid, str) or not _GUID.match(rid):
        raise XeroError("schema_changed", f"{kind} without {idf}")
    out: Dict[str, Any] = {"id": rid.lower(), "kind": kind, "updated": parse_date(raw, "UpdatedDateUTC")}
    for src, dst in (("Status", "status"), ("Type", "type"), ("Reference", "reference"), ("CurrencyCode", "currency"),
                     ("InvoiceNumber", "number"), ("CreditNoteNumber", "number"), ("Code", "code"), ("Name", "name"),
                     ("Class", "class"), ("Narration", "narration"), ("PaymentType", "payment_type")):
        if raw.get(src) is not None:
            out[dst] = clean_text(raw[src], 200)
    if "currency" in out:
        out["currency"] = out["currency"].lower()
    for src, dst in (("Total", "amount"), ("AmountDue", "amount_due"), ("AmountPaid", "amount_paid"),
                     ("AmountCredited", "amount_credited"), ("RemainingCredit", "remaining_credit"), ("Amount", "amount")):
        v = _money(raw, src)
        if v is not None:
            out[dst] = v
    d = parse_date(raw, "DateString", "Date")
    if d:
        out["date"] = d
    due = parse_date(raw, "DueDateString", "DueDate")
    if due:
        out["due_date"] = due
    if isinstance(raw.get("Contact"), Mapping):
        out["contact"] = _ref(raw["Contact"], "ContactID").lower()
        out["contact_name"] = _ref(raw["Contact"], "Name")
    if "IsReconciled" in raw and isinstance(raw["IsReconciled"], bool):
        out["is_reconciled"] = raw["IsReconciled"]      # a READ of the human's work; never written
    if kind == "payment":
        out["invoice"] = _ref(raw.get("Invoice"), "InvoiceID").lower()
        out["invoice_number"] = _ref(raw.get("Invoice"), "InvoiceNumber")
        out["account_code"] = _ref(raw.get("Account"), "Code")
        out["account_id"] = _ref(raw.get("Account"), "AccountID").lower()
    if kind == "bank_transaction":
        out["bank_account_code"] = _ref(raw.get("BankAccount"), "Code")
        out["bank_account_id"] = _ref(raw.get("BankAccount"), "AccountID").lower()
    if kind == "account":
        out["system_account"] = clean_text(raw.get("SystemAccount"), 40)
        out["enable_payments"] = bool(raw.get("EnablePaymentsToAccount"))
    return out


# ── the accounts a payout entry maps to ──────────────────────────────────────────────────────────────────
BANK, PROCESSOR_CLEARING, PROCESSOR_FEES = "bank", "processor_clearing", "processor_fees"
REFUND_SETTLEMENT, DISPUTE_HOLD, ADJUSTMENT, OTHER = "refund_settlement", "dispute_hold", "adjustment", "other"
DEBIT, CREDIT = "debit", "credit"
_COMPONENT_TYPES = frozenset({"charge", "fee", "refund", "dispute", "adjustment"})


@dataclass(frozen=True)
class Accounts:
    """Xero account codes (``Code``), one per role of the payout entry, all different so a line's role is recoverable on
    read-back. ``bank`` is the Xero BANK account the payout lands in: its ``AccountID`` (GUID) or its code. The others must be
    ordinary (non-system, non-bank) accounts: Xero will not take a bank-transaction line on a system account such as Accounts
    Receivable. ``adjustment`` (suspense) is only needed when a payout carries a processor adjustment."""
    bank: str
    clearing: str
    fees: str
    refunds: str
    dispute_hold: str
    adjustment: str = ""
    home_currency: str = "usd"

    def __post_init__(self) -> None:
        if not (_GUID.match(str(self.bank)) or _CODE.match(str(self.bank))):
            raise XeroError("validation_failed", "bank must be the bank account's AccountID or Code")
        for name in ("clearing", "fees", "refunds", "dispute_hold"):
            check_code(getattr(self, name), f"account {name}")
        if self.adjustment:
            check_code(self.adjustment, "account adjustment")
        ids = [str(self.bank).lower(), self.clearing, self.fees, self.refunds, self.dispute_hold] + ([self.adjustment] if self.adjustment else [])
        if len(set(ids)) != len(ids):
            raise XeroError("validation_failed", "every role needs its own account (a line's role is read back from its account)")

    def account_for(self, role: str) -> str:
        acct = {BANK: self.bank, PROCESSOR_CLEARING: self.clearing, PROCESSOR_FEES: self.fees, REFUND_SETTLEMENT: self.refunds,
                DISPUTE_HOLD: self.dispute_hold, ADJUSTMENT: self.adjustment}.get(role, "")
        if not acct:
            raise XeroError("validation_failed", f"no account configured for role {role!r}")
        return acct

    def bank_ref(self) -> Dict[str, str]:
        return {"AccountID": str(self.bank).lower()} if _GUID.match(str(self.bank)) else {"Code": str(self.bank)}

    def bank_matches(self, code: str, account_id: str) -> bool:
        return str(self.bank).lower() in (str(code).lower(), str(account_id).lower()) and bool(code or account_id)

    def role_of(self, account_code: str) -> str:
        for role in (PROCESSOR_CLEARING, PROCESSOR_FEES, REFUND_SETTLEMENT, DISPUTE_HOLD, ADJUSTMENT):
            try:
                if self.account_for(role) == str(account_code):
                    return role
            except XeroError:
                continue
        return OTHER

    def signature(self) -> str:
        return "|".join(str(getattr(self, n)).lower() for n in ("bank", "clearing", "fees", "refunds", "dispute_hold", "adjustment"))


def validate_accounts(client: XeroClient, accounts: Accounts) -> None:
    """Preflight, from the live chart of accounts: the bank account is an active BANK account; every other role is an ACTIVE,
    non-system, non-bank account of a sensible class (fees EXPENSE; the rest ASSET/LIABILITY, so the payout entry touches the
    profit-and-loss only through fees). Refuses with every problem listed."""
    idx = client.accounts(refresh=True)
    problems: List[str] = []
    bank = idx.get(str(accounts.bank).lower()) or idx.get(str(accounts.bank))
    if bank is None:
        problems.append("bank account not found")
    elif bank.get("type") != "BANK" or bank.get("status") != "ACTIVE":
        problems.append("bank account is not an ACTIVE BANK account")
    for role in (PROCESSOR_CLEARING, PROCESSOR_FEES, REFUND_SETTLEMENT, DISPUTE_HOLD, ADJUSTMENT):
        try:
            code = accounts.account_for(role)
        except XeroError:
            continue
        a = idx.get(code)
        if a is None:
            problems.append(f"{role}: account {code} not found")
            continue
        if a.get("status") != "ACTIVE":
            problems.append(f"{role}: account {code} is not ACTIVE")
        if a.get("type") == "BANK":
            problems.append(f"{role}: account {code} is a bank account (its lines would need a statement match)")
        if a.get("system_account"):
            problems.append(f"{role}: account {code} is a Xero system account ({a['system_account']}); bank-transaction lines cannot use it")
        want = {"processor_fees": ("EXPENSE",)}.get(role, ("ASSET", "LIABILITY"))
        if a.get("class") not in want:
            problems.append(f"{role}: account {code} is class {a.get('class')}, expected {'/'.join(want)}")
    if problems:
        raise XeroError("validation_failed", "account mapping refused: " + "; ".join(problems))


# ── the payout entry (policy v1, the cross-backend accounting contract) → a RECEIVE bank transaction ─────
@dataclass(frozen=True)
class Line:
    role: str
    side: str            # debit | credit
    amount: int          # positive minor units
    invoice_ref: str = ""
    source_id: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"role": self.role, "side": self.side, "amount": self.amount, "invoice_ref": self.invoice_ref, "source_id": self.source_id}


@dataclass(frozen=True)
class ClearingPlan:
    payout_id: str
    currency: str
    lines: Tuple[Line, ...]
    txn_date: str = ""
    contact_id: str = ""

    @property
    def bank_amount(self) -> int:
        return sum(l.amount for l in self.lines if l.role == BANK and l.side == DEBIT)

    @property
    def dispute_open(self) -> int:
        return sum(l.amount for l in self.lines if l.role == DISPUTE_HOLD and l.side == DEBIT)

    def fingerprint(self, accounts: Optional[Accounts] = None) -> str:
        """What an approval covers: exactly these lines, for exactly this payout, on exactly these accounts."""
        raw = "|".join([self.payout_id, self.currency, self.txn_date, self.contact_id, accounts.signature() if accounts else ""] +
                       [f"{l.role}:{l.side}:{l.amount}:{l.invoice_ref}:{l.source_id}" for l in self.lines])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def plan_from_fields(fields: Mapping[str, Any], *, home_currency: str, txn_date: str = "", contact_id: str = "") -> ClearingPlan:
    """Engine payload ``{payout, amount, currency, components:[{id,type,amount,invoice_ref}]}`` -> the balanced entry policy v1
    prescribes (identical to ``accounting_contract.build_clearing_entry``). Refuses what must not be auto-posted: an unknown
    component type, a refund naming no invoice, a non-integer amount, an entry that does not balance, another currency, and a
    payout whose net is not positive (Xero will not take a zero-value bank transaction)."""
    payout = str(fields.get("payout") or "")
    if not re.match(r"^[A-Za-z0-9_]{3,80}$", payout):
        raise XeroError("validation_failed", "payout id missing or malformed")
    cur = str(fields.get("currency") or "usd").lower()
    if cur != home_currency.lower():
        raise XeroError("validation_failed", f"payout currency {cur!r} is not the organisation's base currency")
    comps = fields.get("components")
    if comps is None:
        tot = fields.get("lines") or {}
        if not isinstance(tot, Mapping):
            raise XeroError("validation_failed", "lines must be a mapping")
        comps = [{"id": "", "type": k, "amount": v, "invoice_ref": ""} for k, v in tot.items()]
    by_type: Dict[str, List[Mapping[str, Any]]] = {}
    for c in comps:
        amt = c["amount"]
        if isinstance(amt, bool) or not isinstance(amt, int):
            raise XeroError("validation_failed", f"component amount must be integer minor units, got {amt!r}")
        by_type.setdefault(str(c["type"]), []).append(c)
    unknown = set(by_type) - _COMPONENT_TYPES
    if unknown:
        raise XeroError("validation_failed", f"unknown component type(s) {sorted(unknown)}: refusing to post")
    for c in by_type.get("refund", []):
        if int(c["amount"]) > 0 and not c.get("invoice_ref"):
            raise XeroError("validation_failed", f"refund component {c.get('id')!r} names no invoice: its credit note cannot be located, refusing to post")
    for c in comps:
        for key in ("invoice_ref", "id"):
            v = str(c.get(key) or "")
            if v and not re.match(r"^[A-Za-z0-9_.:-]{1,64}$", v):
                raise XeroError("validation_failed", f"component {key} {v!r} has characters this connector will not post")

    def lines_of(kind: str, role: str, side: str) -> List[Line]:
        return [Line(role, side, int(c["amount"]), str(c.get("invoice_ref") or ""), str(c.get("id") or ""))
                for c in by_type.get(kind, []) if int(c["amount"]) > 0]

    lines: List[Line] = []
    lines += lines_of("fee", PROCESSOR_FEES, DEBIT)
    lines += lines_of("refund", REFUND_SETTLEMENT, DEBIT)
    lines += lines_of("dispute", DISPUTE_HOLD, DEBIT)
    for c in by_type.get("adjustment", []):
        a = int(c["amount"])
        if a:
            lines.append(Line(ADJUSTMENT, CREDIT if a > 0 else DEBIT, abs(a), "", str(c.get("id") or "")))
    net = int(fields["amount"])
    if net <= 0:
        raise XeroError("validation_failed", "the payout net must be positive: Xero will not take a zero or negative bank transaction")
    lines.insert(0, Line(BANK, DEBIT, net))
    charges = sum(int(c["amount"]) for c in by_type.get("charge", []))
    if charges:
        lines.append(Line(PROCESSOR_CLEARING, CREDIT, charges))
    d = sum(l.amount for l in lines if l.side == DEBIT)
    c_ = sum(l.amount for l in lines if l.side == CREDIT)
    if d != c_:
        raise XeroError("validation_failed", f"clearing entry does not balance: debit {d} != credit {c_} (components do not rebuild the payout)")
    if txn_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", txn_date):
        raise XeroError("validation_failed", "txn_date must be YYYY-MM-DD")
    if contact_id:
        contact_id = check_guid(contact_id, "contact id")
    return ClearingPlan(payout, cur, tuple(lines), txn_date, contact_id)


def payout_reference(payout_id: str) -> str:
    """The deterministic ``Reference`` a payout's bank transaction carries: the look-up key a re-run finds its own entry by,
    and what the accountant sees next to the amount in Xero's Find & Match."""
    return f"redevops:payout={payout_id};"


_LABEL = {BANK: "Payout net deposit", PROCESSOR_CLEARING: "Clear processor payout", PROCESSOR_FEES: "Processor fee",
          REFUND_SETTLEMENT: "Refund settlement", DISPUTE_HOLD: "Dispute hold (open item)", ADJUSTMENT: "Processor adjustment (suspense, review)"}


def build_receive_transaction(plan: ClearingPlan, accounts: Accounts) -> Dict[str, Any]:
    """The body of ONE ``RECEIVE`` bank transaction on the bank account: positive lines are credits (gross charges to
    clearing), negative lines are debits (fees, refund settlement, the dispute hold, a debit adjustment). The bank line itself
    is the transaction total = the net payout, which is what the bank feed will show, so Find & Match can offer it. Nothing
    here marks it reconciled; ``IsReconciled`` is never in the body."""
    items: List[Dict[str, Any]] = []
    for l in plan.lines:
        if l.role == BANK:
            continue
        amt = minor_to_dec(l.amount if l.side == CREDIT else -l.amount)
        items.append({"Description": f"{_LABEL[l.role]} {plan.payout_id} [inv={l.invoice_ref} src={l.source_id}]"[:4000],
                      "Quantity": Decimal("1.00"), "UnitAmount": amt, "AccountCode": accounts.account_for(l.role), "TaxType": "NONE"})
    body: Dict[str, Any] = {"Type": "RECEIVE", "BankAccount": accounts.bank_ref(), "LineAmountTypes": "NoTax",
                            "Reference": payout_reference(plan.payout_id), "Status": "AUTHORISED", "LineItems": items}
    if plan.contact_id:
        body["Contact"] = {"ContactID": plan.contact_id}
    if plan.txn_date:
        body["Date"] = plan.txn_date
    total = sum((i["UnitAmount"] for i in items), Decimal("0"))
    if total != minor_to_dec(plan.bank_amount):         # arithmetic is exact; this is a programming-error tripwire
        raise XeroError("validation_failed", "constructed transaction total differs from the net payout")
    refuse_forbidden(body)
    return body


def parse_line_tag(description: str) -> Tuple[str, str]:
    m = _TAG.search(description or "")
    return (m.group(1), m.group(2)) if m else ("", "")


AWAITING = "awaiting_human_reconciliation"
RECONCILED = "reconciled_in_xero"


def normalise_bank_transaction(raw: Mapping[str, Any], *, accounts: Accounts) -> Dict[str, Any]:
    """Xero BankTransaction -> the accounting contract's read-back shape, computed from the LINES Xero returned (never from
    the request or the Reference): the bank line is the transaction ``Total``; each line item is a credit (positive) or a debit
    (negative) to its account. ``balanced`` needs a RECEIVE on the configured bank account, status AUTHORISED, the returned total
    equal to the sum of the returned lines, and debits == credits. ``reconciliation`` is a READ of ``IsReconciled`` — the human's
    work, never ours."""
    base = normalise_entity("bank_transaction", raw)
    items = raw.get("LineItems", [])
    if not isinstance(items, list):
        raise XeroError("schema_changed", "LineItems is not a list")
    lines: List[Line] = []
    sum_lines = 0
    for it in items:
        if not isinstance(it, Mapping):
            raise XeroError("schema_changed", "line item is not an object")
        amt = dec_to_minor(to_decimal(it.get("LineAmount", 0)))
        sum_lines += amt
        inv, src = parse_line_tag(clean_text(it.get("Description"), 4000))
        role = accounts.role_of(clean_text(it.get("AccountCode"), 20))
        lines.append(Line(role, CREDIT if amt > 0 else DEBIT, abs(amt), inv, src))
    total = base.get("amount", 0)
    ok_header = (base.get("type") == "RECEIVE" and base.get("status") == "AUTHORISED"
                 and accounts.bank_matches(base.get("bank_account_code", ""), base.get("bank_account_id", "")))
    all_lines = ([Line(BANK, DEBIT, total)] if total > 0 else []) + lines
    deb = sum(l.amount for l in all_lines if l.side == DEBIT)
    cre = sum(l.amount for l in all_lines if l.side == CREDIT)
    m = _PAYOUT_REF.search(base.get("reference", ""))
    reconciled = bool(base.get("is_reconciled"))
    return {
        "id": base["id"], "xero_id": base["id"], "payout": m.group(1) if m else "", "posted": base.get("status") == "AUTHORISED",
        "currency": base.get("currency", accounts.home_currency.lower()), "amount": total if total > 0 else 0,
        "total_debit": deb, "total_credit": cre, "total_matches_lines": total == sum_lines,
        "balanced": bool(ok_header and total == sum_lines and deb == cre and deb > 0),
        "lines": [l.as_dict() for l in all_lines],
        "open_items": [{"kind": "dispute_hold", "amount": l.amount, "invoice_ref": l.invoice_ref, "source_id": l.source_id, "status": "open"}
                       for l in lines if l.role == DISPUTE_HOLD and l.side == DEBIT],
        "reference": base.get("reference", ""), "txn_date": base.get("date", ""), "status": base.get("status", ""),
        "is_reconciled": reconciled,
        "reconciliation": {"state": RECONCILED if reconciled else AWAITING, "is_reconciled": reconciled,
                           "human_action_required": not reconciled, "written_by_connector": False,
                           "where": "Xero > Accounting > Bank accounts > Reconcile > Find & Match",
                           "note": "the Xero API cannot reconcile a statement line; a person confirms the match in Xero"},
    }


def entry_matches(norm: Mapping[str, Any], plan: ClearingPlan) -> bool:
    want = sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in plan.lines)
    got = sorted((l["role"], l["side"], l["amount"], l["invoice_ref"], l["source_id"]) for l in norm["lines"])
    return want == got and bool(norm["balanced"])


def _find_payout_entries(client: XeroClient, accounts: Accounts, payout_id: str) -> List[Dict[str, Any]]:
    ref = payout_reference(payout_id)
    rows = client.list("bank_transaction", {"Type": "RECEIVE", "Reference": ref}, all_pages=True)
    return [r for r in rows if clean_text(r.get("Reference"), 300) == ref]


def post_ready_entry(client: XeroClient, accounts: Accounts, plan: ClearingPlan) -> Dict[str, Any]:
    """Create the reconciliation-ready payout entry exactly once and prove it landed.

    1. preflight the account mapping against the live chart of accounts;
    2. look the entry up by its deterministic Reference — a re-run finds its own entry and writes nothing; one with different
       content is a ``conflict`` (never overwritten, never doubled); a DELETED one is a ``conflict`` too;
    3. PUT with ``Idempotency-Key``; after an unknown outcome (timeout / 5xx) look again before reporting failure;
    4. read it back by GET on its own id, compare every line, and cross-check through a second path (a fresh list by Reference
       finds exactly this one transaction).
    Returns ``{id, created, entry}`` where ``entry`` is the normalised read-back (still awaiting the human's reconciliation)."""
    def lookup() -> Optional[Dict[str, Any]]:
        rows = _find_payout_entries(client, accounts, plan.payout_id)
        live = [r for r in rows if r.get("Status") != "DELETED"]
        if len(live) != len(rows):
            raise XeroError("conflict", "a deleted bank transaction carries this payout's Reference; resolve manually")
        if len(live) > 1:
            raise XeroError("conflict", f"{len(live)} bank transactions carry this payout's Reference; resolve manually")
        return normalise_bank_transaction(live[0], accounts=accounts) if live else None

    validate_accounts(client, accounts)
    existing = lookup()
    if existing is not None:
        if existing["payout"] == plan.payout_id and entry_matches(existing, plan):
            return {"id": existing["id"], "created": False, "entry": existing}
        raise XeroError("conflict", "a bank transaction with this payout Reference exists with different content; not overwritten")
    body = build_receive_transaction(plan, accounts)
    created = False
    try:
        raw = client.put("bank_transaction", body, idempotency_key="rd-bt-" + plan.fingerprint(accounts))
        created = True
        new_id = str(normalise_entity("bank_transaction", raw)["id"])
    except XeroError as e:
        if e.code not in ("timeout", "provider_unavailable"):
            raise
        found = lookup()
        if found is None:
            raise
        new_id = found["id"]
    back = client.get("bank_transaction", new_id)
    if back is None:
        raise XeroError("conflict", "write was acknowledged but the bank transaction cannot be read back")
    norm = normalise_bank_transaction(back, accounts=accounts)
    if norm["payout"] != plan.payout_id or not entry_matches(norm, plan):
        raise XeroError("conflict", "read-back differs from the intended entry")
    again = lookup()                                   # second, independent path: a fresh list, not the GET by id
    if again is None or again["id"] != norm["id"] or again["amount"] != norm["amount"]:
        raise XeroError("conflict", "the cross-check list does not show exactly the transaction that was read back")
    if norm["is_reconciled"]:
        raise XeroError("conflict", "the new transaction is already marked reconciled; this connector never does that — investigate")
    return {"id": norm["id"], "created": created, "entry": norm}


def confirm_human_reconciliation(client: XeroClient, accounts: Accounts, bank_transaction_id: str, *, plan: Optional[ClearingPlan] = None,
                                 confirmed_by: str = "", note: str = "", clock: Callable[[], float] = time.time) -> Dict[str, Any]:
    """The human-confirmation step. A READ ONLY check that Xero now shows the entry as reconciled, plus the person's attestation.
    Never writes. ``state`` is ``reconciled_in_xero`` only when Xero says ``IsReconciled``; an attestation without it stays
    ``awaiting_human_reconciliation`` (``attestation_unverified``). The API cannot say WHO reconciled or against WHICH statement
    line, so ``confirmed_by`` is a recorded claim, not a verified identity. If ``plan`` is given the entry is re-checked against
    it, so an edit after posting is reported as ``drift``."""
    back = client.get("bank_transaction", bank_transaction_id)
    if back is None:
        raise XeroError("object_not_found", "bank transaction not found")
    norm = normalise_bank_transaction(back, accounts=accounts)
    drift = bool(plan is not None and not entry_matches(norm, plan))
    state = RECONCILED if norm["is_reconciled"] and not drift else AWAITING
    return {"state": state, "bank_transaction_id": norm["id"], "is_reconciled_in_xero": norm["is_reconciled"], "drift": drift,
            "attested_by": clean_text(confirmed_by, 120), "attestation_unverified": bool(confirmed_by) and not norm["is_reconciled"],
            "note": clean_text(note, 300), "observed_at": clock(), "entry": norm, "written_by_connector": False}


# ── payments, manual journals, credit notes (each: approval-gated upstream, idempotent, read back) ───────
def _canon_fp(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")).hexdigest()[:32]


def _date(value: str, what: str = "date") -> str:
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(value or "")):
        raise XeroError("validation_failed", f"{what} must be YYYY-MM-DD")
    return str(value)


def _positive(amount: Any, what: str = "amount") -> int:
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise XeroError("validation_failed", f"{what} must be a positive integer in minor units")
    return amount


@dataclass(frozen=True)
class PaymentPlan:
    invoice_id: str
    account: str                 # the BANK account the money moved through: AccountID or Code
    amount: int
    date: str
    reference: str = ""

    def fingerprint(self) -> str:
        return _canon_fp(["payment", self.invoice_id, str(self.account).lower(), self.amount, self.date, self.reference])

    def xero_reference(self) -> str:
        tag = f"[rd:{self.fingerprint()[:16]}]"
        return f"{self.reference[:60]} {tag}".strip()


def payment_plan_from_fields(f: Mapping[str, Any]) -> PaymentPlan:
    acct = str(f.get("account") or "")
    if not (_GUID.match(acct) or _CODE.match(acct)):
        raise XeroError("validation_failed", "account must be the bank account's AccountID or Code")
    ref = clean_text(f.get("reference"), 60)
    if _CTRL.search(str(f.get("reference") or "")) or '"' in ref:
        raise XeroError("validation_failed", "reference may not contain quotes or control characters")
    return PaymentPlan(check_guid(f.get("invoice_id"), "invoice id"), acct, _positive(f.get("amount")), _date(f.get("date")), ref)


def post_payment(client: XeroClient, plan: PaymentPlan) -> Dict[str, Any]:
    """A payment of an AUTHORISED invoice from a bank account, so the bank-feed line can be matched to it by a person. Never
    ``IsReconciled``. Refuses a draft/paid/voided invoice, an amount above what is due, or a payment already marked reconciled."""
    ref = plan.xero_reference()

    def lookup() -> Optional[Dict[str, Any]]:
        rows = [r for r in client.list("payment", {"Reference": ref}, all_pages=True) if clean_text(r.get("Reference"), 300) == ref
                and r.get("Status") != "DELETED"]
        if len(rows) > 1:
            raise XeroError("conflict", "more than one payment carries this reference; resolve manually")
        return normalise_entity("payment", rows[0]) if rows else None

    def same(n: Mapping[str, Any]) -> bool:
        return (n.get("invoice") == plan.invoice_id and n.get("amount") == plan.amount and n.get("date") == plan.date
                and plan.account.lower() in (str(n.get("account_code", "")).lower(), str(n.get("account_id", "")).lower()))

    existing = lookup()
    if existing is not None:
        if same(existing):
            return {"id": existing["id"], "created": False, "payment": existing}
        raise XeroError("conflict", "a payment with this reference exists with different content; not overwritten")
    raw_inv = client.get("invoice", plan.invoice_id)
    if raw_inv is None:
        raise XeroError("validation_failed", "invoice not found")
    inv = normalise_entity("invoice", raw_inv)
    if inv.get("status") != "AUTHORISED":
        raise XeroError("validation_failed", f"invoice status is {inv.get('status')!r}; only AUTHORISED invoices take a payment")
    if plan.amount > inv.get("amount_due", 0):
        raise XeroError("validation_failed", "payment is larger than the amount due on the invoice")
    body = {"Invoice": {"InvoiceID": plan.invoice_id}, "Account": ({"AccountID": plan.account.lower()} if _GUID.match(plan.account) else {"Code": plan.account}),
            "Date": plan.date, "Amount": minor_to_dec(plan.amount), "Reference": ref}
    created = False
    try:
        raw = client.put("payment", body, idempotency_key="rd-pay-" + plan.fingerprint())
        created, new_id = True, normalise_entity("payment", raw)["id"]
    except XeroError as e:
        if e.code not in ("timeout", "provider_unavailable"):
            raise
        found = lookup()
        if found is None:
            raise
        new_id = found["id"]
    back = client.get("payment", new_id)
    if back is None:
        raise XeroError("conflict", "write was acknowledged but the payment cannot be read back")
    n = normalise_entity("payment", back)
    if not same(n) or n.get("status") != "AUTHORISED":
        raise XeroError("conflict", "read-back differs from the intended payment")
    if n.get("is_reconciled"):
        raise XeroError("conflict", "the new payment is already marked reconciled; this connector never does that — investigate")
    after = normalise_entity("invoice", client.get("invoice", plan.invoice_id) or {})   # second path: the invoice itself
    if created and after.get("amount_due") != inv.get("amount_due", 0) - plan.amount:
        raise XeroError("conflict", "invoice amount due did not fall by the payment amount (a concurrent change?); check Xero")
    n["reconciliation"] = {"state": AWAITING, "human_action_required": True, "written_by_connector": False}
    n["invoice_amount_due_after"] = after.get("amount_due")
    return {"id": n["id"], "created": created, "payment": n}


@dataclass(frozen=True)
class JournalLine:
    account_code: str
    amount: int                  # signed minor units: debit positive, credit negative (Xero's convention)
    description: str = ""


@dataclass(frozen=True)
class JournalPlan:
    narration: str
    date: str
    lines: Tuple[JournalLine, ...]

    def fingerprint(self) -> str:
        return _canon_fp(["journal", self.narration, self.date, [(l.account_code, l.amount, l.description) for l in self.lines]])

    def xero_narration(self) -> str:
        return f"{self.narration[:200]} [rd:{self.fingerprint()[:16]}]"


def journal_plan_from_fields(f: Mapping[str, Any]) -> JournalPlan:
    rows = f.get("lines")
    if not isinstance(rows, list) or len(rows) < 2:
        raise XeroError("validation_failed", "a manual journal needs at least two lines")
    lines = []
    for r in rows:
        amt = r.get("amount") if isinstance(r, Mapping) else None
        if isinstance(amt, bool) or not isinstance(amt, int) or amt == 0:
            raise XeroError("validation_failed", "each journal line needs a non-zero integer amount in minor units")
        lines.append(JournalLine(check_code(r.get("account_code")), amt, clean_text(r.get("description"), 200)))
    if sum(l.amount for l in lines) != 0:
        raise XeroError("validation_failed", "the journal does not balance (debits must equal credits)")
    narration = clean_text(f.get("narration"), 200)
    if not narration or '"' in narration:
        raise XeroError("validation_failed", "a narration without quotes is required")
    return JournalPlan(narration, _date(f.get("date")), tuple(lines))


def post_manual_journal(client: XeroClient, plan: JournalPlan) -> Dict[str, Any]:
    """A POSTED manual journal on non-bank accounts only. A line on a BANK account is refused: such a line cannot be matched to a
    statement line on Xero's reconcile screen, so it would never become reconcilable (use a bank transaction instead)."""
    idx = client.accounts(refresh=True)
    for l in plan.lines:
        a = idx.get(l.account_code)
        if a is None or a.get("status") != "ACTIVE":
            raise XeroError("validation_failed", f"account {l.account_code} is not an active account")
        if a.get("type") == "BANK":
            raise XeroError("validation_failed", f"account {l.account_code} is a bank account: journal lines on it cannot be reconciled; "
                                                 "post a bank transaction instead")
    narration = plan.xero_narration()

    def lookup() -> Optional[Dict[str, Any]]:
        d = datetime.date.fromisoformat(plan.date)
        rows = [r for r in client.list("manual_journal", {"Date": (">=", d)}, all_pages=True)
                if clean_text(r.get("Narration"), 400) == narration and r.get("Status") != "VOIDED"]
        if len(rows) > 1:
            raise XeroError("conflict", "more than one manual journal carries this narration; resolve manually")
        return rows[0] if rows else None

    def norm(raw: Mapping[str, Any]) -> Dict[str, Any]:
        base = normalise_entity("manual_journal", raw)
        jl = raw.get("JournalLines", [])
        if not isinstance(jl, list):
            raise XeroError("schema_changed", "JournalLines is not a list")
        lines = [{"account_code": clean_text(x.get("AccountCode"), 20), "amount": dec_to_minor(to_decimal(x.get("LineAmount", 0))),
                  "description": clean_text(x.get("Description"), 200)} for x in jl if isinstance(x, Mapping)]
        s = sum(l["amount"] for l in lines)
        base.update(lines=lines, balanced=(s == 0 and len(lines) >= 2), status=base.get("status", ""))
        return base

    def same(n: Mapping[str, Any]) -> bool:
        want = sorted((l.account_code, l.amount) for l in plan.lines)
        return n["balanced"] and n.get("status") == "POSTED" and sorted((l["account_code"], l["amount"]) for l in n["lines"]) == want

    ex = lookup()
    if ex is not None:
        n = norm(ex)
        if same(n):
            return {"id": n["id"], "created": False, "journal": n}
        raise XeroError("conflict", "a manual journal with this narration exists with different content; not overwritten")
    body = {"Narration": narration, "Date": plan.date, "Status": "POSTED", "LineAmountTypes": "NoTax",
            "JournalLines": [{"LineAmount": minor_to_dec(l.amount), "AccountCode": l.account_code, "Description": l.description or plan.narration[:200]}
                             for l in plan.lines]}
    created = False
    try:
        raw = client.put("manual_journal", body, idempotency_key="rd-mj-" + plan.fingerprint())
        created, new_id = True, normalise_entity("manual_journal", raw)["id"]
    except XeroError as e:
        if e.code not in ("timeout", "provider_unavailable"):
            raise
        found = lookup()
        if found is None:
            raise
        new_id = normalise_entity("manual_journal", found)["id"]
    back = client.get("manual_journal", new_id)
    if back is None:
        raise XeroError("conflict", "write was acknowledged but the manual journal cannot be read back")
    n = norm(back)
    if not same(n):
        raise XeroError("conflict", "read-back differs from the intended manual journal")
    again = lookup()
    if again is None or normalise_entity("manual_journal", again)["id"] != n["id"]:
        raise XeroError("conflict", "the cross-check list does not show exactly the journal that was read back")
    return {"id": n["id"], "created": created, "journal": n}


@dataclass(frozen=True)
class CreditNotePlan:
    type: str                    # ACCREC (to a customer) | ACCPAY (from a supplier)
    contact_id: str
    date: str
    amount: int                  # total, minor units (one line)
    account_code: str
    description: str
    reference: str = ""
    status: str = "AUTHORISED"   # DRAFT | AUTHORISED

    def fingerprint(self) -> str:
        return _canon_fp(["credit_note", self.type, self.contact_id, self.date, self.amount, self.account_code, self.description,
                          self.reference, self.status])

    def xero_reference(self) -> str:
        return f"{self.reference[:60]} [rd:{self.fingerprint()[:16]}]".strip()


def credit_note_plan_from_fields(f: Mapping[str, Any]) -> CreditNotePlan:
    typ = str(f.get("type") or "ACCREC")
    status = str(f.get("status") or "AUTHORISED")
    if typ not in ("ACCREC", "ACCPAY") or status not in ("DRAFT", "AUTHORISED"):
        raise XeroError("validation_failed", "type must be ACCREC|ACCPAY and status DRAFT|AUTHORISED")
    ref = clean_text(f.get("reference"), 60)
    if '"' in ref:
        raise XeroError("validation_failed", "reference may not contain quotes")
    return CreditNotePlan(typ, check_guid(f.get("contact_id"), "contact id"), _date(f.get("date")), _positive(f.get("amount")),
                          check_code(f.get("account_code")), clean_text(f.get("description"), 200) or "Credit note", ref, status)


def post_credit_note(client: XeroClient, plan: CreditNotePlan) -> Dict[str, Any]:
    ref = plan.xero_reference()

    def lookup() -> Optional[Dict[str, Any]]:
        rows = [r for r in client.list("credit_note", {"Reference": ref}, all_pages=True)
                if clean_text(r.get("Reference"), 300) == ref and r.get("Status") not in ("DELETED", "VOIDED")]
        if len(rows) > 1:
            raise XeroError("conflict", "more than one credit note carries this reference; resolve manually")
        return normalise_entity("credit_note", rows[0]) if rows else None

    def same(n: Mapping[str, Any]) -> bool:
        return (n.get("type") == plan.type and n.get("contact") == plan.contact_id and n.get("amount") == plan.amount
                and n.get("status") == plan.status)

    ex = lookup()
    if ex is not None:
        if same(ex):
            return {"id": ex["id"], "created": False, "credit_note": ex}
        raise XeroError("conflict", "a credit note with this reference exists with different content; not overwritten")
    idx = client.accounts()
    acct = idx.get(plan.account_code)
    if acct is None or acct.get("status") != "ACTIVE" or acct.get("type") == "BANK":
        raise XeroError("validation_failed", f"account {plan.account_code} is not an active non-bank account")
    body = {"Type": plan.type, "Contact": {"ContactID": plan.contact_id}, "Date": plan.date, "Status": plan.status, "Reference": ref,
            "LineAmountTypes": "NoTax", "LineItems": [{"Description": plan.description, "Quantity": Decimal("1.00"),
                                                       "UnitAmount": minor_to_dec(plan.amount), "AccountCode": plan.account_code, "TaxType": "NONE"}]}
    created = False
    try:
        raw = client.put("credit_note", body, idempotency_key="rd-cn-" + plan.fingerprint())
        created, new_id = True, normalise_entity("credit_note", raw)["id"]
    except XeroError as e:
        if e.code not in ("timeout", "provider_unavailable"):
            raise
        found = lookup()
        if found is None:
            raise
        new_id = found["id"]
    back = client.get("credit_note", new_id)
    if back is None:
        raise XeroError("conflict", "write was acknowledged but the credit note cannot be read back")
    n = normalise_entity("credit_note", back)
    if not same(n):
        raise XeroError("conflict", "read-back differs from the intended credit note")
    again = lookup()
    if again is None or again["id"] != n["id"]:
        raise XeroError("conflict", "the cross-check list does not show exactly the credit note that was read back")
    return {"id": n["id"], "created": created, "credit_note": n}


# ── helpers shared by the connect flow ───────────────────────────────────────────────────────────────────
def record_from_grant(access_token: str, refresh_token: str, *, expires_at: float, tenant_id: str = "") -> Dict[str, Any]:
    rec: Dict[str, Any] = {"access_token": access_token, "refresh_token": refresh_token, "expires_at": expires_at}
    if tenant_id:
        rec["tenant_id"] = check_guid(tenant_id, "tenant id")
    return rec


def new_idempotency_key(prefix: str = "rd") -> str:
    """For callers that need a one-off key; the writers above derive theirs from the fingerprint so a re-run is a replay."""
    return f"{prefix}-{uuid.uuid4().hex}"
