"""QuickBooks Online (Intuit Accounting API v3) — pure, stdlib-only core.

THIS FILE IS DELIBERATELY IDENTICAL in two repositories (agentic-os ``agentic_os/integration/providers/`` and
redevops-connectors ``redevops_connectors/providers/``); a test in each pins its sha256. It imports nothing from
either package. The wrappers (an ``IntegrationProvider`` here, an ``IntegrationAdapter`` there) only translate types.

What is in here
  * OAuth2 token management with **refresh-token rotation**: Intuit returns a NEW refresh token on refresh and the
    previous one stops being valid, so the new token is persisted *before* the access token is handed out, a failure
    to persist is loud and retried, concurrent refreshes are serialised, and no token ever appears in an error.
  * The REST client: sandbox/production base URL, realm id, pinned ``minorversion``, the query endpoint with
    pagination, retry on 429/5xx for reads and for writes carrying a ``requestid``.
  * Exact money: amounts are ``Decimal`` end to end and integer minor units at the boundary; a value that is not an
    exact two-decimal amount is refused, never rounded.
  * The clearing JournalEntry (policy v1, the cross-backend accounting contract): always balanced; fees, refund
    settlements and the dispute hold are separate lines; the disputed amount is an OPEN ITEM held as an asset and never
    written off; idempotent (``requestid`` + a deterministic DocNumber looked up before and after the write); and
    independently read back by querying the entity.

Everything the provider returns is untrusted data: field types are checked, text is length-limited.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

# ── constants ────────────────────────────────────────────────────────────────────────────────────────────
#: Intuit ended support for minor versions 1-74 on 2025-08-01; 75 is the base now. Pinned so a default change cannot
#: silently alter response shapes. Override deliberately (constructor), never ambiently.
MINOR_VERSION = 75
AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
REVOKE_URL = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"
SCOPE_ACCOUNTING = "com.intuit.quickbooks.accounting"
API_HOSTS = {"sandbox": "https://sandbox-quickbooks.api.intuit.com", "production": "https://quickbooks.api.intuit.com"}

#: capability-style name → QBO entity (read surface). Whitelisted: a query is never built from an arbitrary name.
READ_ENTITIES: Dict[str, str] = {
    "invoice": "Invoice", "payment": "Payment", "deposit": "Deposit", "account": "Account",
    "journal_entry": "JournalEntry", "credit_memo": "CreditMemo", "refund_receipt": "RefundReceipt",
    "customer": "Customer",
}
_REALM = re.compile(r"^\d{4,20}$")
_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,63}$")
_OPS = frozenset({"=", "<", ">", "<=", ">=", "like"})
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_PAYOUT_TAG = re.compile(r"redevops:payout=([A-Za-z0-9_]{3,80});")
MAX_RESULTS = 1000                 # QBO's query ceiling
DEFAULT_PAGE = 100


class QboError(Exception):
    """A normalised failure. ``code`` is one of the provider-neutral names the wrappers map to their own taxonomy:
    auth_expired, auth_revoked, rate_limited, object_not_found, conflict, validation_failed, provider_unavailable,
    timeout, duplicate, permission_denied, schema_changed, unknown. The message never contains a credential."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def clean_text(value: Any, limit: int = 300) -> str:
    return _CTRL.sub(" ", str(value if value is not None else ""))[:limit]


# ── configuration ────────────────────────────────────────────────────────────────────────────────────────
def api_base(environment: str) -> str:
    env = (environment or "").strip().lower()
    if env not in API_HOSTS:
        raise QboError("validation_failed", "QUICKBOOKS_ENVIRONMENT must be 'sandbox' or 'production'")
    return API_HOSTS[env]


def check_realm(realm_id: str) -> str:
    realm = str(realm_id or "").strip()
    if not _REALM.match(realm):
        raise QboError("validation_failed", "realm id must be the numeric company id")
    return realm


# ── exact money ──────────────────────────────────────────────────────────────────────────────────────────
def to_decimal(value: Any) -> Decimal:
    """A provider number → Decimal, exactly. Floats are taken through their shortest repr (``9240.7``) which is how a
    JSON parser read the text; a bool or a non-number is refused."""
    if isinstance(value, bool):
        raise QboError("schema_changed", "amount is a boolean")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, str)):
        try:
            d = Decimal(str(value))
        except InvalidOperation:
            raise QboError("schema_changed", "amount is not a number") from None
    elif isinstance(value, float):
        d = Decimal(repr(value))
    else:
        raise QboError("schema_changed", "amount is not a number")
    if not d.is_finite():
        raise QboError("schema_changed", "amount is not finite")
    return d


def dec_to_minor(d: Decimal) -> int:
    """Two-decimal Decimal → integer minor units; a value with a third decimal is refused (never rounded)."""
    scaled = d * 100
    if scaled != scaled.to_integral_value():
        raise QboError("validation_failed", "amount has more than two decimal places")
    return int(scaled)


def minor_to_dec(minor: int) -> Decimal:
    if isinstance(minor, bool) or not isinstance(minor, int):
        raise QboError("validation_failed", "minor-unit amount must be an integer")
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
    """Parse JSON keeping decimals exact (``parse_float=Decimal``)."""
    return json.loads(text, parse_float=Decimal)


# ── query building ───────────────────────────────────────────────────────────────────────────────────────
def _quote(value: Any) -> str:
    if isinstance(value, bool):
        raise QboError("validation_failed", "boolean in a query value")
    if isinstance(value, (int, Decimal)):
        return "'" + str(value) + "'"
    text = str(value)
    if _CTRL.search(text):
        raise QboError("validation_failed", "control character in a query value")
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def build_query(entity: str, where: Optional[Mapping[str, Any]] = None, *, start: int = 1,
                max_results: int = DEFAULT_PAGE, order_by: str = "") -> str:
    """``select * from <Entity> [where …] [orderby …] startposition N maxresults M`` — entity from the whitelist,
    field names validated, values quoted and escaped. A where value may be ``(op, value)``."""
    if entity not in READ_ENTITIES.values():
        raise QboError("validation_failed", f"entity {entity!r} is not readable here")
    if start < 1 or not 1 <= max_results <= MAX_RESULTS:
        raise QboError("validation_failed", "startposition >= 1 and 1 <= maxresults <= 1000")
    clauses: List[str] = []
    for key, val in (where or {}).items():
        if not _FIELD.match(str(key)):
            raise QboError("validation_failed", f"bad field name {key!r}")
        op = "="
        if isinstance(val, tuple):
            op, val = val
            if op not in _OPS:
                raise QboError("validation_failed", f"operator {op!r} not allowed")
        clauses.append(f"{key} {op} {_quote(val)}")
    q = f"select * from {entity}"
    if clauses:
        q += " where " + " and ".join(clauses)
    if order_by:
        if not _FIELD.match(order_by):
            raise QboError("validation_failed", "bad orderby field")
        q += f" orderby {order_by}"
    return q + f" startposition {start} maxresults {max_results}"


# ── token management (rotation) ──────────────────────────────────────────────────────────────────────────
class TokenStore:
    """Durable home of the token record ``{access_token, refresh_token, expires_at, refresh_expires_at, realm_id}``.
    ``save`` must not return until the record is durable. Implementations: :class:`MemoryTokenStore` (tests),
    :class:`FileTokenStore` (0600, atomic, flock), or a wrapper over the deployment's secret broker."""

    def load(self) -> Optional[Dict[str, Any]]:  # pragma: no cover - interface
        raise NotImplementedError

    def save(self, record: Mapping[str, Any]) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class MemoryTokenStore(TokenStore):
    def __init__(self, record: Optional[Mapping[str, Any]] = None, *, fail_saves: int = 0):
        self._rec = dict(record) if record else None
        self.fail_saves = fail_saves          # test hook: make the next N saves raise
        self.saves = 0

    def load(self) -> Optional[Dict[str, Any]]:
        return dict(self._rec) if self._rec else None

    def save(self, record: Mapping[str, Any]) -> None:
        if self.fail_saves > 0:
            self.fail_saves -= 1
            raise OSError("simulated persistence failure")
        self.saves += 1
        self._rec = dict(record)


class FileTokenStore(TokenStore):
    """A JSON file readable by the owner only (0600, parent 0700), replaced atomically (temp + fsync + rename) so a
    crash never leaves a half-written token — the failure mode that strands a rotated refresh token."""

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
        fd, tmp = tempfile.mkstemp(prefix=".qbo-token-", dir=d)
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


class QuickBooksTokenManager:
    """Hands out a valid access token, refreshing and **persisting the rotated refresh token** when needed.

    Ordering is the whole point: (1) refresh; (2) persist the new record; (3) only then return the access token.
    If (2) fails the new refresh token exists only in memory — ``pending`` keeps it, the next call retries the save
    first, and this call raises (a ``QboError('unknown', …)`` that names no token) so an operator notices instead of
    the next restart discovering a dead credential.
    """

    def __init__(self, *, client_id: str, client_secret: Callable[[], str], store: TokenStore, post_form: PostForm,
                 bootstrap_refresh_token: Callable[[], str] = lambda: "", clock: Callable[[], float] = time.time,
                 skew: float = 120.0, token_url: str = TOKEN_URL):
        self._client_id = client_id
        self._client_secret = client_secret
        self._store = store
        self._post = post_form
        self._bootstrap = bootstrap_refresh_token
        self._clock = clock
        self._skew = skew
        self._url = token_url
        self._lock = threading.RLock()
        self.pending: Optional[Dict[str, Any]] = None      # rotated record not yet durable
        self.refreshes = 0

    # known secret strings for scrubbing error text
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
            tok = rec.get("access_token")
            exp = rec.get("expires_at")
            if isinstance(tok, str) and tok and isinstance(exp, (int, float)) and exp - self._skew > self._clock():
                return tok
            return self._refresh(rec)

    def force_refresh(self) -> str:
        """After a 401 on an access token that looked valid (revoked, clock skew)."""
        with self._lock:
            self._flush_pending()
            return self._refresh(self._store.load() or {})

    def realm_id(self) -> str:
        rec = self._store.load() or {}
        return str(rec.get("realm_id", ""))

    def _flush_pending(self) -> None:
        if self.pending is not None:
            try:
                self._store.save(self.pending)
            except Exception:  # noqa: BLE001
                raise QboError("unknown", "the rotated refresh token is still not persisted; fix the token store "
                                          "(the credential is held in memory only) before continuing") from None
            self.pending = None

    def _refresh(self, rec: Mapping[str, Any]) -> str:
        refresh = str(rec.get("refresh_token") or "") or self._bootstrap()
        if not refresh:
            raise QboError("auth_revoked", "no refresh token available; run the connect flow")
        basic = base64.b64encode(f"{self._client_id}:{self._client_secret()}".encode("utf-8")).decode("ascii")
        headers = {"Authorization": f"Basic {basic}", "Accept": "application/json",
                   "Content-Type": "application/x-www-form-urlencoded"}
        body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": refresh}).encode("ascii")
        status, data = self._post(self._url, headers, body)
        data = data if isinstance(data, Mapping) else {}
        if status in (400, 401):
            err = clean_text(data.get("error"), 40)
            # invalid_grant: the refresh token is dead (expired after 100 days, revoked, or an older, rotated one).
            raise QboError("auth_revoked" if err in ("invalid_grant", "") else "auth_expired",
                           f"token refresh refused ({err or status}); re-run the connect flow")
        if status == 429:
            raise QboError("rate_limited", "token endpoint rate limited")
        if status >= 500 or status == 0:
            raise QboError("provider_unavailable", f"token endpoint unavailable ({status}); nothing rotated")
        access = data.get("access_token")
        if status != 200 or not isinstance(access, str) or not access:
            raise QboError("schema_changed", f"token endpoint answered {status} without an access token")
        new_refresh = data.get("refresh_token")
        now = self._clock()
        new = dict(rec)
        new["access_token"] = access
        new["refresh_token"] = new_refresh if isinstance(new_refresh, str) and new_refresh else refresh
        ei = data.get("expires_in")
        new["expires_at"] = now + (float(ei) if isinstance(ei, (int, float)) and not isinstance(ei, bool) and ei > 0 else 3600.0)
        rei = data.get("x_refresh_token_expires_in")
        if isinstance(rei, (int, float)) and not isinstance(rei, bool) and rei > 0:
            new["refresh_expires_at"] = now + float(rei)
        self.refreshes += 1
        self.pending = new                     # held until it is durable
        try:
            self._store.save(new)
        except Exception:  # noqa: BLE001 - nothing of the record may reach the message
            raise QboError("unknown", "refreshed, but the rotated refresh token could not be persisted; the "
                                      "credential is held in memory only — fix the token store, then retry") from None
        self.pending = None
        return access


# ── REST client ──────────────────────────────────────────────────────────────────────────────────────────
#: request(method, url, headers, body_or_None) -> (status, parsed-json-with-Decimal-or-{})
Request = Callable[[str, str, Mapping[str, str], Optional[bytes]], Tuple[int, Any]]


def _fault(body: Any) -> str:
    try:
        errs = body["Fault"]["Error"]
        e = errs[0]
        return clean_text(f"{e.get('Message', '')} {e.get('Detail', '')} (code {e.get('code', '')})", 300)
    except Exception:  # noqa: BLE001
        return ""


class QuickBooksClient:
    def __init__(self, *, tokens: QuickBooksTokenManager, request: Request, realm_id: str, environment: str = "sandbox",
                 minor_version: int = MINOR_VERSION, sleep: Callable[[float], None] = time.sleep, retries: int = 3):
        self._tokens = tokens
        self._req = request
        self.realm_id = check_realm(realm_id)
        self.environment = environment
        self._base = api_base(environment)
        self.minor_version = int(minor_version)
        self._sleep = sleep
        self._retries = retries

    def _url(self, path: str, params: Mapping[str, Any]) -> str:
        q = {**params, "minorversion": self.minor_version}
        return f"{self._base}/v3/company/{self.realm_id}/{path}?" + urllib.parse.urlencode(q)

    def _call(self, method: str, path: str, params: Mapping[str, Any], body: Optional[bytes], *, retry_safe: bool) -> Any:
        url = self._url(path, params)
        refreshed = False
        attempt = 0
        while True:
            token = self._tokens.access_token()
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            try:
                status, data = self._req(method, url, headers, body)
            except TimeoutError:
                if retry_safe and attempt < self._retries:
                    attempt += 1
                    self._sleep(min(2 ** attempt, 8))
                    continue
                raise QboError("timeout", "request timed out") from None
            if status == 401 and not refreshed:
                refreshed = True
                self._tokens.force_refresh()
                continue
            if (status == 429 or status >= 500 or status == 0) and retry_safe and attempt < self._retries:
                attempt += 1
                self._sleep(min(2 ** attempt, 8))
                continue
            break
        if 200 <= status < 300:
            if not isinstance(data, Mapping):
                raise QboError("schema_changed", "answer is not a JSON object")
            return data
        detail = self._tokens.scrub(_fault(data))
        code = {401: "auth_expired", 403: "permission_denied", 404: "object_not_found", 409: "conflict",
                429: "rate_limited"}.get(status)
        if code is None:
            code = "provider_unavailable" if status >= 500 or status == 0 else "validation_failed"
        if "duplicate" in detail.lower() or "(code 6140)" in detail:
            code = "duplicate"
        raise QboError(code, f"http {status} {detail}".strip())

    # reads -----------------------------------------------------------------------------------------------
    def query(self, entity: str, where: Optional[Mapping[str, Any]] = None, *, start: int = 1,
              max_results: int = DEFAULT_PAGE, all_pages: bool = False, max_pages: int = 50) -> List[Dict[str, Any]]:
        """Run a query; with ``all_pages`` follow ``startposition`` until a short page. Refuses (rather than
        truncates) when ``max_pages`` is exhausted with a full last page."""
        out: List[Dict[str, Any]] = []
        pos = start
        for _ in range(max(1, max_pages)):
            q = build_query(entity, where, start=pos, max_results=max_results)
            data = self._call("GET", "query", {"query": q}, None, retry_safe=True)
            qr = data.get("QueryResponse")
            if not isinstance(qr, Mapping):
                raise QboError("schema_changed", "no QueryResponse")
            rows = qr.get(entity, [])
            if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
                raise QboError("schema_changed", f"QueryResponse.{entity} is not a list of objects")
            out.extend(dict(r) for r in rows)
            if not all_pages or len(rows) < max_results:
                return out
            pos += len(rows)
        raise QboError("validation_failed", f"more than {max_pages} pages of {entity}; narrow the query")

    def get_by_id(self, entity: str, entity_id: str) -> Optional[Dict[str, Any]]:
        if not re.match(r"^\d{1,20}$", str(entity_id)):
            raise QboError("validation_failed", "QBO ids are numeric")
        rows = self.query(entity, {"Id": str(entity_id)}, max_results=1)
        return rows[0] if rows else None

    # writes ----------------------------------------------------------------------------------------------
    def create(self, resource: str, payload: Mapping[str, Any], *, request_id: str) -> Dict[str, Any]:
        """POST with ``requestid`` (QBO replays the original answer for a repeated id), retried like a read because
        a repeat is safe. ``request_id`` is mandatory: a write without one is refused."""
        if not request_id or len(request_id) > 50 or not re.match(r"^[A-Za-z0-9_.-]+$", request_id):
            raise QboError("validation_failed", "requestid is required (<= 50 chars, [A-Za-z0-9_.-])")
        data = self._call("POST", resource, {"requestid": request_id}, dumps_exact(payload), retry_safe=True)
        obj = data.get(_RESOURCE_KEY.get(resource, ""))
        if not isinstance(obj, Mapping):
            raise QboError("schema_changed", f"no {resource} object in the answer")
        return dict(obj)


_RESOURCE_KEY = {"journalentry": "JournalEntry"}


# ── the clearing journal entry ───────────────────────────────────────────────────────────────────────────
# Policy v1 — mirrors agentic_os.integration.accounting_contract (the cross-backend contract); a test in agentic-os
# asserts the two produce identical lines, so this stdlib copy cannot drift from it unnoticed.
BANK, PROCESSOR_CLEARING, PROCESSOR_FEES = "bank", "processor_clearing", "processor_fees"
REFUND_SETTLEMENT, DISPUTE_HOLD, ADJUSTMENT, OTHER = "refund_settlement", "dispute_hold", "adjustment", "other"
DEBIT, CREDIT = "debit", "credit"
_COMPONENT_TYPES = frozenset({"charge", "fee", "refund", "dispute", "adjustment"})
_TAG = re.compile(r"\[inv=([^\]\s]*) src=([^\]\s]*)\]")


@dataclass(frozen=True)
class Accounts:
    """QBO account ids (the numeric ``Id``), one per role of the clearing entry. Six DIFFERENT accounts, so a ledger
    line's role is recoverable from its account on read-back. ``adjustment`` (suspense) is only needed when a payout
    carries a processor adjustment."""
    bank: str            # Dr  where the payout landed (net)
    clearing: str        # Cr  processor clearing (gross charges)
    fees: str            # Dr  processor fees (the only profit-and-loss account the entry touches)
    refunds: str         # Dr  refund settlement (settles the credit note raised earlier; recognises no expense)
    dispute_hold: str    # Dr  open item: funds withheld pending the dispute outcome (a current asset; NOT a write-off)
    adjustment: str = ""  # Dr/Cr suspense for a processor adjustment, for review
    home_currency: str = "usd"

    def __post_init__(self) -> None:
        for name in ("bank", "clearing", "fees", "refunds", "dispute_hold"):
            if not re.match(r"^\d{1,20}$", str(getattr(self, name))):
                raise QboError("validation_failed", f"account {name} must be a numeric QBO account id")
        if self.adjustment and not re.match(r"^\d{1,20}$", str(self.adjustment)):
            raise QboError("validation_failed", "account adjustment must be a numeric QBO account id")
        ids = [self.bank, self.clearing, self.fees, self.refunds, self.dispute_hold] + ([self.adjustment] if self.adjustment else [])
        if len(set(ids)) != len(ids):
            raise QboError("validation_failed", "every role needs its own account (a line's role is read back from its account)")

    def account_for(self, role: str) -> str:
        acct = {BANK: self.bank, PROCESSOR_CLEARING: self.clearing, PROCESSOR_FEES: self.fees,
                REFUND_SETTLEMENT: self.refunds, DISPUTE_HOLD: self.dispute_hold, ADJUSTMENT: self.adjustment}.get(role, "")
        if not acct:
            raise QboError("validation_failed", f"no account configured for role {role!r}")
        return acct

    def role_of(self, account_id: str) -> str:
        for role in (BANK, PROCESSOR_CLEARING, PROCESSOR_FEES, REFUND_SETTLEMENT, DISPUTE_HOLD, ADJUSTMENT):
            try:
                if self.account_for(role) == str(account_id):
                    return role
            except QboError:
                continue
        return OTHER


@dataclass(frozen=True)
class Line:
    role: str
    side: str            # debit | credit
    amount: int          # positive minor units
    invoice_ref: str = ""
    source_id: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"role": self.role, "side": self.side, "amount": self.amount, "invoice_ref": self.invoice_ref,
                "source_id": self.source_id}


@dataclass(frozen=True)
class ClearingPlan:
    payout_id: str
    currency: str
    lines: Tuple[Line, ...]
    txn_date: str = ""            # YYYY-MM-DD; "" = QBO default (today)

    @property
    def bank_amount(self) -> int:
        return sum(l.amount for l in self.lines if l.role == BANK and l.side == DEBIT)

    @property
    def dispute_open(self) -> int:
        return sum(l.amount for l in self.lines if l.role == DISPUTE_HOLD and l.side == DEBIT)

    def fingerprint(self) -> str:
        """What an approval covers: exactly these lines for exactly this payout."""
        raw = "|".join([self.payout_id, self.currency, self.txn_date] +
                       [f"{l.role}:{l.side}:{l.amount}:{l.invoice_ref}:{l.source_id}" for l in self.lines])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def plan_from_fields(fields: Mapping[str, Any], *, home_currency: str, txn_date: str = "") -> ClearingPlan:
    """Engine payload ``{payout, amount, currency, lines:{type: total}, components:[{id,type,amount,invoice_ref}]}`` →
    the balanced entry policy v1 prescribes (the same one ``accounting_contract.build_clearing_entry`` builds):

        Dr bank (net) · Dr processor fees (per fee) · Dr refund settlement (per refund, names its invoice) ·
        Dr dispute hold (per dispute: the open item) · Dr/Cr adjustment suspense · Cr processor clearing (gross charges)

    Refuses what must not be auto-posted: an unknown component type, a refund that names no invoice (its credit note
    cannot be located), a non-integer amount, a figure set that does not balance, another currency than the company's."""
    payout = str(fields.get("payout") or "")
    if not re.match(r"^[A-Za-z0-9_]{3,80}$", payout):
        raise QboError("validation_failed", "payout id missing or malformed")
    cur = str(fields.get("currency") or "usd").lower()
    if cur != home_currency.lower():
        raise QboError("validation_failed", f"payout currency {cur!r} is not the company's home currency")
    comps = fields.get("components")
    if comps is None:
        tot = fields.get("lines") or {}
        if not isinstance(tot, Mapping):
            raise QboError("validation_failed", "lines must be a mapping")
        comps = [{"id": "", "type": k, "amount": v, "invoice_ref": ""} for k, v in tot.items()]
    by_type: Dict[str, List[Mapping[str, Any]]] = {}
    for c in comps:
        amt = c["amount"]
        if isinstance(amt, bool) or not isinstance(amt, int):
            raise QboError("validation_failed", f"component amount must be integer minor units, got {amt!r}")
        by_type.setdefault(str(c["type"]), []).append(c)
    unknown = set(by_type) - _COMPONENT_TYPES
    if unknown:
        raise QboError("validation_failed", f"unknown component type(s) {sorted(unknown)}: refusing to post")
    for c in by_type.get("refund", []):
        if int(c["amount"]) > 0 and not c.get("invoice_ref"):
            raise QboError("validation_failed", f"refund component {c.get('id')!r} names no invoice: its credit note "
                                                "cannot be located, refusing to post")
    for c in comps:
        for key in ("invoice_ref", "id"):
            v = str(c.get(key) or "")
            if v and not re.match(r"^[A-Za-z0-9_.:-]{1,64}$", v):
                raise QboError("validation_failed", f"component {key} {v!r} has characters this connector will not post")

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
    if net < 0:
        raise QboError("validation_failed", "a payout cannot be negative")
    if net:
        lines.insert(0, Line(BANK, DEBIT, net))
    charges = sum(int(c["amount"]) for c in by_type.get("charge", []))
    if charges:
        lines.append(Line(PROCESSOR_CLEARING, CREDIT, charges))
    d = sum(l.amount for l in lines if l.side == DEBIT)
    c_ = sum(l.amount for l in lines if l.side == CREDIT)
    if d != c_ or d <= 0:
        raise QboError("validation_failed", f"clearing entry does not balance: debit {d} != credit {c_} "
                                            "(components do not rebuild the payout)")
    if txn_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", txn_date):
        raise QboError("validation_failed", "txn_date must be YYYY-MM-DD")
    return ClearingPlan(payout, cur, tuple(lines), txn_date)


def doc_number(payout_id: str) -> str:
    """Deterministic, <= 21 chars (QBO's DocNumber limit): the lookup key that makes a re-run find its own entry."""
    return "RDO-" + hashlib.sha256(payout_id.encode("utf-8")).hexdigest()[:16].upper()


DOC_PREFIX = "RDO-"


def request_id(plan: ClearingPlan) -> str:
    return "rd-je-" + plan.fingerprint()


_LABEL = {BANK: "Stripe payout net deposit", PROCESSOR_CLEARING: "Clear Stripe payout", PROCESSOR_FEES: "Stripe fee",
          REFUND_SETTLEMENT: "Stripe refund settlement", DISPUTE_HOLD: "Stripe dispute hold (open item)",
          ADJUSTMENT: "Stripe adjustment (suspense, review)"}


def build_clearing_entry(plan: ClearingPlan, accounts: Accounts,
                         customers: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Balanced JournalEntry body (Decimal amounts) for ``plan``. A line that names an invoice carries the customer
    as its ``Entity`` (QBO requires one on a receivable line) and a ``[inv=… src=…]`` tag in its description, which is
    how the role-level facts are read back. The disputed amount is a DEBIT to the dispute-hold asset account — an open
    item the books show until the dispute is resolved by a separate entry; nothing is written off."""
    customers = customers or {}
    out: List[Dict[str, Any]] = []
    for l in plan.lines:
        detail: Dict[str, Any] = {"PostingType": "Debit" if l.side == DEBIT else "Credit",
                                  "AccountRef": {"value": accounts.account_for(l.role)}}
        if l.invoice_ref:
            cust = customers.get(l.invoice_ref)
            if not cust:
                raise QboError("validation_failed", f"invoice {l.invoice_ref!r} not found: cannot attach its customer")
            detail["Entity"] = {"Type": "Customer", "EntityRef": {"value": cust}}
        desc = f"{_LABEL[l.role]} {plan.payout_id} [inv={l.invoice_ref} src={l.source_id}]"
        out.append({"DetailType": "JournalEntryLineDetail", "Amount": minor_to_dec(l.amount), "Description": desc,
                    "JournalEntryLineDetail": detail})
    note = f"redevops:payout={plan.payout_id};"
    if plan.dispute_open:
        note += f" open item: dispute hold {minor_to_dec(plan.dispute_open):f} held as an asset, not written off;"
    entry: Dict[str, Any] = {"DocNumber": doc_number(plan.payout_id), "PrivateNote": note[:4000], "Line": out}
    if plan.txn_date:
        entry["TxnDate"] = plan.txn_date
    deb = sum(l["Amount"] for l in out if l["JournalEntryLineDetail"]["PostingType"] == "Debit")
    cre = sum(l["Amount"] for l in out if l["JournalEntryLineDetail"]["PostingType"] == "Credit")
    if deb != cre:                           # arithmetic is exact; this is a programming-error tripwire
        raise QboError("validation_failed", "constructed entry is not balanced")
    return entry


def parse_line_tag(description: str) -> Tuple[str, str]:
    m = _TAG.search(description or "")
    return (m.group(1), m.group(2)) if m else ("", "")


def normalise_journal_entry(raw: Mapping[str, Any], *, accounts: Accounts) -> Dict[str, Any]:
    """QBO JournalEntry → the contract's read-back shape, computed from the LINES the ledger returned (never from the
    request or the PrivateNote): ``amount`` is the sum of bank-account debits, ``balanced`` is debits == credits."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("Id"), (str, int)):
        raise QboError("schema_changed", "journal entry without an Id")
    rows = raw.get("Line", [])
    if not isinstance(rows, list):
        raise QboError("schema_changed", "Line is not a list")
    lines: List[Line] = []
    for ln in rows:
        if not isinstance(ln, Mapping) or ln.get("DetailType") != "JournalEntryLineDetail":
            continue
        d = ln.get("JournalEntryLineDetail")
        if not isinstance(d, Mapping) or d.get("PostingType") not in ("Debit", "Credit"):
            raise QboError("schema_changed", "journal line without PostingType")
        acct = d.get("AccountRef", {})
        acct_id = str(acct.get("value", "")) if isinstance(acct, Mapping) else ""
        inv, src = parse_line_tag(clean_text(ln.get("Description"), 4000))
        lines.append(Line(accounts.role_of(acct_id), DEBIT if d["PostingType"] == "Debit" else CREDIT,
                          dec_to_minor(to_decimal(ln.get("Amount"))), inv, src))
    deb = sum(l.amount for l in lines if l.side == DEBIT)
    cre = sum(l.amount for l in lines if l.side == CREDIT)
    note = clean_text(raw.get("PrivateNote"), 4000)
    m = _PAYOUT_TAG.search(note)
    cur = raw.get("CurrencyRef")
    return {
        "id": str(raw["Id"]), "qbo_id": str(raw["Id"]), "doc_number": clean_text(raw.get("DocNumber"), 40),
        "payout": m.group(1) if m else "", "posted": True,
        "currency": (str(cur.get("value", "")).lower() if isinstance(cur, Mapping) and cur.get("value") else accounts.home_currency.lower()),
        "amount": sum(l.amount for l in lines if l.role == BANK and l.side == DEBIT),
        "total_debit": deb, "total_credit": cre, "balanced": deb == cre and deb > 0,
        "lines": [l.as_dict() for l in lines],
        "open_items": [{"kind": "dispute_hold", "amount": l.amount, "invoice_ref": l.invoice_ref, "source_id": l.source_id,
                        "status": "open"} for l in lines if l.role == DISPUTE_HOLD and l.side == DEBIT],
        "sync_token": clean_text(raw.get("SyncToken"), 20), "txn_date": clean_text(raw.get("TxnDate"), 10),
        "private_note": note,
    }


def entry_matches(norm: Mapping[str, Any], plan: ClearingPlan) -> bool:
    """Does a read-back entry carry exactly the lines we meant to post (role, side, exact amount, invoice, source)?"""
    want = sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in plan.lines)
    got = sorted((l["role"], l["side"], l["amount"], l["invoice_ref"], l["source_id"]) for l in norm["lines"])
    return want == got and bool(norm["balanced"])


def resolve_customers(client: "QuickBooksClient", plan: ClearingPlan) -> Dict[str, str]:
    """invoice DocNumber → customer id for every invoice the plan names; an unknown or ambiguous invoice refuses."""
    out: Dict[str, str] = {}
    for ref in sorted({l.invoice_ref for l in plan.lines if l.invoice_ref}):
        rows = client.query("Invoice", {"DocNumber": ref}, max_results=2)
        if len(rows) != 1:
            raise QboError("validation_failed", f"invoice {ref!r}: {'not found' if not rows else 'ambiguous'} in QuickBooks")
        cust = rows[0].get("CustomerRef")
        if not isinstance(cust, Mapping) or not cust.get("value"):
            raise QboError("schema_changed", f"invoice {ref!r} has no customer")
        out[ref] = str(cust["value"])
    return out


def post_clearing_entry(client: QuickBooksClient, accounts: Accounts, plan: ClearingPlan) -> Dict[str, Any]:
    """Create the clearing entry exactly once and prove it landed.

    1. look it up by its deterministic DocNumber — a re-run finds its own entry and writes nothing;
    2. if one exists with different content, stop with ``conflict`` (never overwrite, never add a second);
    3. POST with ``requestid``; after an unknown outcome (timeout / 5xx) look again before reporting failure;
    4. read the entry back by QUERYING it and compare every line to what was intended.
    Returns ``{id, created, entry}`` where ``entry`` is the normalised read-back."""
    docno = doc_number(plan.payout_id)

    def lookup() -> Optional[Dict[str, Any]]:
        rows = client.query("JournalEntry", {"DocNumber": docno}, max_results=10)
        if len(rows) > 1:
            raise QboError("conflict", f"{len(rows)} entries share DocNumber {docno}; resolve manually")
        return normalise_journal_entry(rows[0], accounts=accounts) if rows else None

    existing = lookup()
    if existing is not None:
        if existing["payout"] == plan.payout_id and entry_matches(existing, plan):
            return {"id": existing["id"], "created": False, "entry": existing}
        raise QboError("conflict", "an entry with this DocNumber exists with different content; not overwritten")
    body = build_clearing_entry(plan, accounts, resolve_customers(client, plan))
    created = False
    try:
        raw = client.create("journalentry", body, request_id=request_id(plan))
        created = True
        new_id = str(raw.get("Id", ""))
    except QboError as e:
        if e.code not in ("timeout", "provider_unavailable"):
            raise
        found = lookup()                      # unknown outcome: did it land?
        if found is None:
            raise
        new_id = found["id"]
    back = client.get_by_id("JournalEntry", new_id)
    if back is None:
        raise QboError("conflict", "write was acknowledged but the entry cannot be read back")
    norm = normalise_journal_entry(back, accounts=accounts)
    if norm["payout"] != plan.payout_id or not entry_matches(norm, plan):
        raise QboError("conflict", "read-back differs from the intended entry")
    return {"id": norm["id"], "created": created, "entry": norm}


# ── read normalisation (generic, field-light: reconciliation needs ids/amounts/status) ───────────────────────
def _ref(v: Any) -> str:
    return clean_text(v.get("value", ""), 40) if isinstance(v, Mapping) else ""


def normalise_entity(entity: str, raw: Mapping[str, Any]) -> Dict[str, Any]:
    """Whitelisted fields only, amounts as integer minor units, references flattened. Unknown fields are dropped."""
    if not isinstance(raw, Mapping) or raw.get("Id") in (None, ""):
        raise QboError("schema_changed", f"{entity} without Id")
    out: Dict[str, Any] = {"id": str(raw["Id"]), "entity": entity, "sync_token": clean_text(raw.get("SyncToken"), 20),
                           "txn_date": clean_text(raw.get("TxnDate"), 10)}
    money = {"TotalAmt": "amount", "Balance": "balance", "UnappliedAmt": "unapplied", "CurrentBalance": "balance",
             "CurrentBalanceWithSubAccounts": "balance_with_sub"}
    for src, dst in money.items():
        if src in raw and raw[src] is not None:
            out[dst] = dec_to_minor(to_decimal(raw[src]))
    for src, dst in (("DocNumber", "doc_number"), ("PaymentRefNum", "reference"), ("DisplayName", "name"),
                     ("Name", "name"), ("AccountType", "account_type"), ("AccountSubType", "account_subtype"),
                     ("PrivateNote", "private_note"), ("EmailStatus", "email_status")):
        if raw.get(src) is not None:
            out[dst] = clean_text(raw[src], 200)
    for src, dst in (("CustomerRef", "customer"), ("DepositToAccountRef", "deposit_account"),
                     ("CurrencyRef", "currency")):
        if src in raw:
            out[dst] = _ref(raw[src]).lower() if dst == "currency" else _ref(raw[src])
    if "Active" in raw and isinstance(raw["Active"], bool):
        out["active"] = raw["Active"]
    meta = raw.get("MetaData")
    if isinstance(meta, Mapping):
        out["last_updated"] = clean_text(meta.get("LastUpdatedTime"), 40)
    if entity == "JournalEntry":
        out["lines"] = [{"posting": l["JournalEntryLineDetail"].get("PostingType"),
                         "account": _ref(l["JournalEntryLineDetail"].get("AccountRef")),
                         "amount": dec_to_minor(to_decimal(l.get("Amount")))}
                        for l in raw.get("Line", [])
                        if isinstance(l, Mapping) and isinstance(l.get("JournalEntryLineDetail"), Mapping)]
    if entity == "Deposit":
        out["deposit_lines"] = len(raw.get("Line", [])) if isinstance(raw.get("Line"), list) else 0
    return out


# ── token record helpers shared by the connect flow ──────────────────────────────────────────────────────
def record_from_grant(access_token: str, refresh_token: str, *, expires_at: float, realm_id: str) -> Dict[str, Any]:
    return {"access_token": access_token, "refresh_token": refresh_token, "expires_at": expires_at,
            "realm_id": check_realm(realm_id)}


def basic_auth_header(client_id: str, client_secret: str) -> str:
    return "Basic " + base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
