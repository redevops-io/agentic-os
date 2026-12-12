"""Microsoft Dynamics 365 Business Central — pure, stdlib-only core (API v2.0 + a small custom read API).

STATUS: fixture-verified only. Nothing in this file has run against a real Business Central environment. Every
statement about live behaviour is tagged CONFIRMED (read on an official Microsoft Learn page on 2026-12-12) or
UNCONFIRMED (inference; the qualification runner ``business_central_qualify`` exists to settle it). See
``docs/BUSINESS_CENTRAL_QUALIFICATION.md``.

What is here
  * Two separate identities. A WRITER posts; a READER (read-only permission set) does every read-back. The client
    refuses to build a provider whose reader and writer are the same identity.
  * Auth: Microsoft Entra client-credentials (service-to-service; CONFIRMED the supported unattended path for BC
    online) and basic auth with a web service access key (CONFIRMED: deprecated and unsupported on BC online since
    Oct 2022, so it is accepted ONLY for a non-Microsoft host, i.e. an on-premises / container sandbox).
  * The REST client: pinned URL shapes, OData ``$filter`` quoting, ``@odata.nextLink`` pagination that never leaves
    the origin (so a bearer token cannot be sent elsewhere), retry of reads on 429/5xx, no blind retry of writes.
  * Exact money: ``Decimal`` end to end, integer minor units at the boundary; a third decimal is refused.
  * Flow 1, the clearing entry: ONE balanced general-journal document (policy v1, identical to
    :func:`agentic_os.integration.accounting_contract.build_clearing_entry`), idempotent through a deterministic
    document number, refuse-on-foreign-lines (posting a journal batch posts EVERY line in it), posted through the
    batch ``post`` action, and read back from the G/L entries through the reader identity.
  * Flow 2, payment application: one customer payment line applied to one open invoice, posted, then proven by a
    fresh read of the invoice (remaining amount down by exactly the amount) and of the G/L entries.

Business Central facts used (CONFIRMED, Microsoft Learn API v2.0 reference, pages updated 2026-08-24):
  * ``generalLedgerEntry`` exists (GET only): postingDate, documentNumber, accountNumber, description, debitAmount,
    creditAmount. (The earlier research note saying v2.0 has no ledger-entry resource was wrong for G/L entries;
    it is still right that there is no customer-ledger-entry or bank-ledger-entry resource.)
  * ``journal`` has a bound action ``post`` (``journals({id})/Microsoft.NAV.post``, 204 no content); ``journalLine``
    has accountType/accountNumber/postingDate/documentNumber/externalDocumentNumber/amount/description.
  * ``customerPayment`` has customerNumber, postingDate, documentNumber, externalDocumentNumber, amount,
    appliesToInvoiceNumber; the docs list NO post action on ``customerPaymentJournal``.
  * ``salesInvoice`` has number, status (Draft/In Review/Open/Paid/Canceled/Corrective), remainingAmount,
    totalAmountIncludingTax, customerNumber, currencyCode.
UNCONFIRMED and tested by the qualification runner: whether ``journals({id})/post`` also posts a customer-payment
(cash receipts) batch; the sign of ``customerPayment.amount``; whether ``startswith``/``contains`` filters are accepted;
whether the custom pages' ledger fields (appliesToDocNo, closedByEntryNo) behave as assumed; that G/L entries carry no
reversal flag (a reversed entry would look like a normal one).

Everything the provider returns is untrusted data: field types are checked, text is length-limited.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import urllib.parse
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import accounting_contract as ac

# ── constants ────────────────────────────────────────────────────────────────────────────────────────────
SAAS_HOST = "https://api.businesscentral.dynamics.com"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
SCOPE = "https://api.businesscentral.dynamics.com/.default"
STD_API = "api/v2.0"
CUSTOM_API = "api/redevops/ledger/v1.0"            # the AL extension in integrations/business_central_al
DOC_PREFIX_CLEARING = "RDO-"                         # clearing entries: RDO-<16 hex> = 20 chars (BC Code[20])
DOC_PREFIX_PAYMENT = "RDP-"                          # payment applications
MAX_DESC = 100                                       # BC journal line / G/L entry Description is Text[100]
MAX_PAGES = 50

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_TENANT = re.compile(r"^([0-9a-fA-F-]{36}|[A-Za-z0-9.-]{3,80})$")
_ENV = re.compile(r"^[A-Za-z0-9_-]{1,30}$")
_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,63}$")
_ACCT = re.compile(r"^[A-Za-z0-9._-]{1,20}$")
_REF = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_TAG = re.compile(r"^rdo:([^|\s]*)\|(\S*)")
_CREDIT_TAG = "redevops:credit-for="
_DEC_MARK = "\u0001DEC:"


class BcError(Exception):
    """A normalised failure. ``code`` is one of IntegrationErrorCode's values (auth_expired, auth_revoked, rate_limited,
    object_not_found, conflict, validation_failed, provider_unavailable, timeout, duplicate, permission_denied,
    schema_changed, unknown). The message never contains a credential."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def clean_text(value: Any, limit: int = 300) -> str:
    return _CTRL.sub(" ", str(value if value is not None else ""))[:limit]


# ── exact money ──────────────────────────────────────────────────────────────────────────────────────────
def to_decimal(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise BcError("schema_changed", "amount is a boolean")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, str)):
        try:
            d = Decimal(str(value))
        except InvalidOperation:
            raise BcError("schema_changed", "amount is not a number") from None
    elif isinstance(value, float):
        d = Decimal(repr(value))
    else:
        raise BcError("schema_changed", "amount is not a number")
    if not d.is_finite():
        raise BcError("schema_changed", "amount is not finite")
    return d


def to_minor(value: Any, currency: str = "usd") -> int:
    try:
        return ac.to_minor(to_decimal(value), currency)
    except ValueError as e:
        raise BcError("validation_failed", str(e)) from None


def minor_to_dec(minor: int, currency: str = "usd") -> Decimal:
    if isinstance(minor, bool) or not isinstance(minor, int):
        raise BcError("validation_failed", "minor-unit amount must be an integer")
    return ac.from_minor(minor, currency)


def dumps_exact(obj: Any) -> bytes:
    """JSON with Decimal written as the exact number text (``9240.70``), never through a float."""
    def default(o: Any) -> Any:
        if isinstance(o, Decimal):
            return f"{_DEC_MARK}{o:f}"
        raise TypeError(f"not serialisable: {type(o).__name__}")
    text = json.dumps(obj, default=default, separators=(",", ":"), ensure_ascii=True)
    text = re.sub(r'"' + re.escape("\\u0001DEC:") + r'(-?\d+(?:\.\d+)?)"', r"\1", text)
    return text.encode("ascii")


# ── endpoints ────────────────────────────────────────────────────────────────────────────────────────────
def saas_api_root(tenant_id: str, environment: str, *, allow_production: bool = False) -> str:
    """``https://api.businesscentral.dynamics.com/v2.0/<tenant>/<environment>``. A production environment is refused unless
    the caller says so explicitly: this connector is qualified against a sandbox first."""
    if not _TENANT.match(tenant_id or ""):
        raise BcError("validation_failed", "tenant id must be the Entra tenant GUID or domain")
    if not _ENV.match(environment or ""):
        raise BcError("validation_failed", "environment name is missing or malformed")
    if environment.lower() == "production" and not allow_production:
        raise BcError("permission_denied", "refusing a production environment: qualify against a sandbox (allow_production=True is a deliberate act)")
    return f"{SAAS_HOST}/v2.0/{urllib.parse.quote(tenant_id)}/{environment}"


def container_api_root(base_url: str) -> str:
    """An on-premises / container sandbox, e.g. ``https://bcsandbox:7048/BC``. https only; never the Microsoft SaaS host
    (basic auth is not supported there)."""
    u = urllib.parse.urlsplit(base_url or "")
    if u.scheme != "https" or not u.hostname or u.query or u.fragment:
        raise BcError("validation_failed", "container base url must be https://host[:port]/instance")
    if u.hostname.lower().endswith("businesscentral.dynamics.com"):
        raise BcError("validation_failed", "that is the SaaS host: use saas_api_root")
    return base_url.rstrip("/")


@dataclass(frozen=True)
class BcConfig:
    api_root: str
    company_id: str
    label: str = "sandbox"            # human label for logs/evidence; never a credential

    def __post_init__(self) -> None:
        if not _GUID.match(self.company_id or ""):
            raise BcError("validation_failed", "company id must be the company GUID from GET /companies")
        if not (self.api_root or "").startswith("https://"):
            raise BcError("validation_failed", "api root must be https")


# ── auth ─────────────────────────────────────────────────────────────────────────────────────────────────
PostForm = Callable[[str, Mapping[str, str], bytes], Tuple[int, Any]]


class Auth:
    kind = ""
    identity = ""

    def headers(self) -> Dict[str, str]:  # pragma: no cover - interface
        raise NotImplementedError

    def invalidate(self) -> None:
        pass

    def scrub(self, text: str) -> str:
        return text


class ClientCredentialsAuth(Auth):
    """Entra OAuth2 client-credentials (app-only). ``secret`` is a callable so the value is fetched at use and never
    stored on the object, logged, or put in an error. In BC the Entra application must also be registered on the
    'Microsoft Entra Applications' page with a least-privilege permission set (never SUPER)."""
    kind = "entra"

    def __init__(self, *, tenant_id: str, client_id: str, secret: Callable[[], str], post_form: PostForm,
                 clock: Callable[[], float] = time.time):
        if not _TENANT.match(tenant_id or "") or not _GUID.match(client_id or ""):
            raise BcError("validation_failed", "tenant id / client id malformed")
        self._tenant, self._client, self._secret = tenant_id, client_id, secret
        self._post, self._clock = post_form, clock
        self._tok = ""
        self._exp = 0.0
        self.identity = f"entra:{client_id.lower()}"

    def headers(self) -> Dict[str, str]:
        if not self._tok or self._clock() >= self._exp - 60:
            self._refresh()
        return {"Authorization": f"Bearer {self._tok}"}

    def invalidate(self) -> None:
        self._tok, self._exp = "", 0.0

    def scrub(self, text: str) -> str:
        for s in (self._tok,):
            if s:
                text = text.replace(s, "[redacted]")
        return text

    def _refresh(self) -> None:
        secret = self._secret()
        if not secret:
            raise BcError("auth_revoked", f"no client secret available for {self.identity}")
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self._client,
                                       "client_secret": secret, "scope": SCOPE}).encode()
        try:
            status, data = self._post(TOKEN_URL.format(tenant=urllib.parse.quote(self._tenant)),
                                      {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, body)
        except TimeoutError:
            raise BcError("timeout", "token endpoint timed out") from None
        finally:
            secret = ""
        if status in (400, 401):
            raise BcError("auth_revoked", f"token endpoint refused {self.identity} (http {status})")
        tok = data.get("access_token") if isinstance(data, Mapping) else None
        if not (200 <= status < 300) or not isinstance(tok, str) or not tok:
            raise BcError("provider_unavailable", f"token endpoint http {status}")
        ttl = data.get("expires_in", 3600)
        self._tok = tok
        self._exp = self._clock() + (int(ttl) if isinstance(ttl, (int, str)) and str(ttl).isdigit() else 3600)


class BasicAuth(Auth):
    """Username + web service access key. CONFIRMED unsupported on BC online since Oct 2022; for an on-premises /
    container sandbox only (the client refuses it against the Microsoft SaaS host)."""
    kind = "basic"

    def __init__(self, *, username: str, access_key: Callable[[], str]):
        if not re.match(r"^[A-Za-z0-9._@-]{1,80}$", username or ""):
            raise BcError("validation_failed", "username malformed (ASCII only: Unicode breaks basic auth)")
        self._user, self._key = username, access_key
        self.identity = f"basic:{username.lower()}"

    def headers(self) -> Dict[str, str]:
        key = self._key()
        if not key:
            raise BcError("auth_revoked", f"no access key available for {self.identity}")
        return {"Authorization": "Basic " + base64.b64encode(f"{self._user}:{key}".encode()).decode()}


# ── OData filter ─────────────────────────────────────────────────────────────────────────────────────────
def _lit(value: Any) -> str:
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        return str(value)
    s = str(value)
    if _CTRL.search(s) or len(s) > 200:
        raise BcError("validation_failed", "filter value has control characters or is too long")
    return "'" + s.replace("'", "''") + "'"


def odata_filter(*conds: Tuple[str, str, Any]) -> str:
    """``(field, op, value)`` triples joined by ``and``. ops: eq ge le gt lt startswith contains."""
    out = []
    for f, op, v in conds:
        if not _FIELD.match(f):
            raise BcError("validation_failed", f"bad filter field {f!r}")
        if op in ("startswith", "contains"):
            out.append(f"{op}({f},{_lit(v)})")
        elif op in ("eq", "ge", "le", "gt", "lt"):
            out.append(f"{f} {op} {_lit(v)}")
        else:
            raise BcError("validation_failed", f"bad filter operator {op!r}")
    return " and ".join(out)


Request = Callable[[str, str, Mapping[str, str], Optional[bytes]], Tuple[int, Any]]


class BcClient:
    """One identity's view of one environment/company. ``request(method, url, headers, body) -> (status, json)``."""

    def __init__(self, *, auth: Auth, request: Request, config: BcConfig, sleep: Callable[[float], None] = time.sleep,
                 retries: int = 3):
        if auth.kind == "basic" and config.api_root.lower().startswith(SAAS_HOST):
            raise BcError("validation_failed", "basic auth is not supported on Business Central online; use Entra client credentials")
        self.auth, self.config = auth, config
        self._req, self._sleep, self._retries = request, sleep, retries
        self.identity = auth.identity
        self._origin = urllib.parse.urlsplit(config.api_root)

    # urls ----------------------------------------------------------------------------------------------
    def url(self, resource: str, params: Optional[Mapping[str, Any]] = None, *, custom: bool = False) -> str:
        base = f"{self.config.api_root}/{CUSTOM_API if custom else STD_API}/companies({self.config.company_id})"
        q = ("?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)) if params else ""
        return f"{base}/{resource}{q}"

    def _same_origin(self, url: str) -> bool:
        u = urllib.parse.urlsplit(url)
        return (u.scheme, u.netloc) == (self._origin.scheme, self._origin.netloc)

    # transport -----------------------------------------------------------------------------------------
    def _call(self, method: str, url: str, body: Optional[bytes], *, retry_safe: bool) -> Tuple[int, Any]:
        if not self._same_origin(url):
            raise BcError("validation_failed", "refusing to send a credential to another origin")
        refreshed = False
        attempt = 0
        while True:
            headers = {**self.auth.headers(), "Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            try:
                status, data = self._req(method, url, headers, body)
            except TimeoutError:
                if retry_safe and attempt < self._retries:
                    attempt += 1
                    self._sleep(min(2 ** attempt, 8))
                    continue
                raise BcError("timeout", "request timed out") from None
            if status == 401 and not refreshed:
                refreshed = True
                self.auth.invalidate()
                continue
            # 429 is "not processed", safe to repeat even for a write; 5xx/0 only for reads (outcome of a write is unknown)
            if (status == 429 or (retry_safe and (status >= 500 or status == 0))) and attempt < self._retries:
                attempt += 1
                self._sleep(min(2 ** attempt, 8))
                continue
            return status, data

    def _raise(self, status: int, data: Any) -> None:
        msg = ""
        if isinstance(data, Mapping):
            err = data.get("error")
            msg = clean_text(err.get("message") if isinstance(err, Mapping) else "", 300)
        code = {401: "auth_expired", 403: "permission_denied", 404: "object_not_found", 409: "conflict", 429: "rate_limited"}.get(status)
        if code is None:
            code = "provider_unavailable" if status >= 500 or status == 0 else "validation_failed"
        raise BcError(code, f"http {status} {self.auth.scrub(msg)}".strip())

    # verbs ---------------------------------------------------------------------------------------------
    def get(self, resource: str, params: Optional[Mapping[str, Any]] = None, *, custom: bool = False) -> Dict[str, Any]:
        status, data = self._call("GET", self.url(resource, params, custom=custom), None, retry_safe=True)
        if not (200 <= status < 300):
            self._raise(status, data)
        if not isinstance(data, Mapping):
            raise BcError("schema_changed", "answer is not a JSON object")
        return dict(data)

    def get_all(self, resource: str, params: Optional[Mapping[str, Any]] = None, *, custom: bool = False,
                max_pages: int = MAX_PAGES) -> List[Dict[str, Any]]:
        """Follow ``@odata.nextLink`` (same origin only). Refuses, rather than truncates, past ``max_pages``."""
        url: Optional[str] = self.url(resource, params, custom=custom)
        out: List[Dict[str, Any]] = []
        for _ in range(max_pages):
            status, data = self._call("GET", url or "", None, retry_safe=True)
            if not (200 <= status < 300):
                self._raise(status, data)
            rows = data.get("value") if isinstance(data, Mapping) else None
            if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
                raise BcError("schema_changed", f"{resource}: 'value' is not a list of objects")
            out.extend(dict(r) for r in rows)
            nxt = data.get("@odata.nextLink")
            if not nxt:
                return out
            url = str(nxt)
        raise BcError("validation_failed", f"more than {max_pages} pages of {resource}; narrow the query")

    def post(self, resource: str, body: Mapping[str, Any], *, custom: bool = False) -> Dict[str, Any]:
        status, data = self._call("POST", self.url(resource, custom=custom), dumps_exact(body), retry_safe=False)
        if not (200 <= status < 300):
            self._raise(status, data)
        return dict(data) if isinstance(data, Mapping) else {}

    def action(self, resource: str, *, custom: bool = False) -> None:
        """A bound action such as ``journals(<id>)/Microsoft.NAV.post`` (204, no content)."""
        status, data = self._call("POST", self.url(resource, custom=custom), b"{}", retry_safe=False)
        if not (200 <= status < 300):
            self._raise(status, data)


# ── accounts and the clearing plan ───────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Accounts:
    """G/L account NUMBERS (strings), one per role, all different (a ledger line's role is read back from its account)."""
    bank: str
    clearing: str
    fees: str
    refunds: str
    dispute_hold: str
    adjustment: str = ""
    home_currency: str = "usd"

    def __post_init__(self) -> None:
        nums = [self.bank, self.clearing, self.fees, self.refunds, self.dispute_hold] + ([self.adjustment] if self.adjustment else [])
        for n in nums:
            if not _ACCT.match(n or ""):
                raise BcError("validation_failed", f"G/L account number {n!r} malformed")
        if len(set(nums)) != len(nums):
            raise BcError("validation_failed", "every role needs its own G/L account")

    def account_for(self, role: str) -> str:
        acct = {ac.BANK: self.bank, ac.PROCESSOR_CLEARING: self.clearing, ac.PROCESSOR_FEES: self.fees,
                ac.REFUND_SETTLEMENT: self.refunds, ac.DISPUTE_HOLD: self.dispute_hold, ac.ADJUSTMENT: self.adjustment}.get(role, "")
        if not acct:
            raise BcError("validation_failed", f"no account configured for role {role!r}")
        return acct

    def role_of(self, number: str) -> str:
        for role in ac.ROLES:
            try:
                if self.account_for(role) == str(number):
                    return role
            except BcError:
                continue
        return ac.OTHER


@dataclass(frozen=True)
class ClearingPlan:
    entry: "ac.ClearingEntry"
    posting_date: str                 # YYYY-MM-DD

    @property
    def payout_id(self) -> str:
        return self.entry.payout_id

    @property
    def lines(self) -> Tuple["ac.LedgerLine", ...]:
        return self.entry.lines

    @property
    def document_number(self) -> str:
        return doc_number(DOC_PREFIX_CLEARING, self.payout_id)

    def fingerprint(self) -> str:
        """What an approval covers: exactly these lines for exactly this payout on this date."""
        raw = "|".join([self.payout_id, self.entry.currency, self.posting_date] +
                       [f"{l.role}:{l.side}:{l.amount}:{l.invoice_ref}:{l.source_id}" for l in self.lines])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def doc_number(prefix: str, key: str) -> str:
    """Deterministic, exactly 20 chars (BC Document No. is Code[20]): the lookup key that makes a re-run find its own work."""
    return prefix + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16].upper()


def plan_from_fields(fields: Mapping[str, Any], *, home_currency: str, posting_date: str) -> ClearingPlan:
    """The workflow's ``journal_entry`` payload → the policy-v1 entry (via the contract's own builder, so there is ONE
    policy) plus the connector's own refusals: wrong currency, characters it will not post, a posting date that is not a date."""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", posting_date or ""):
        raise BcError("validation_failed", "posting_date must be YYYY-MM-DD")
    payout = str(fields.get("payout") or "")
    if not re.match(r"^[A-Za-z0-9_]{3,35}$", payout):          # also fits externalDocumentNumber (Code[35])
        raise BcError("validation_failed", "payout id missing, malformed or longer than 35 characters")
    cur = str(fields.get("currency") or "usd").lower()
    if cur != home_currency.lower():
        raise BcError("validation_failed", f"payout currency {cur!r} is not the company's home currency")
    try:
        entry = ac.build_clearing_entry(fields)
    except ac.ClearingEntryError as e:
        raise BcError("validation_failed", e.detail) from None
    for l in entry.lines:
        for v in (l.invoice_ref, l.source_id):
            if v and not _REF.match(v):
                raise BcError("validation_failed", f"reference {v!r} has characters this connector will not post")
        if len(f"rdo:{l.invoice_ref}|{l.source_id}") >= MAX_DESC - 10:
            raise BcError("validation_failed", "line references too long for the 100-character description")
    return ClearingPlan(entry, posting_date)


_LABEL = {ac.BANK: "payout net deposit", ac.PROCESSOR_CLEARING: "clear processor payout", ac.PROCESSOR_FEES: "processor fee",
          ac.REFUND_SETTLEMENT: "refund settlement", ac.DISPUTE_HOLD: "dispute hold (open item)",
          ac.ADJUSTMENT: "adjustment (suspense, review)"}


def line_description(line: "ac.LedgerLine") -> str:
    head = f"rdo:{line.invoice_ref}|{line.source_id}"
    return (head + " " + _LABEL.get(line.role, line.role))[:MAX_DESC]


def journal_line_body(plan: ClearingPlan, line: "ac.LedgerLine", accounts: Accounts) -> Dict[str, Any]:
    """A debit is a positive journal amount, a credit a negative one (BC general journal; CONFIRMED convention of the
    Amount field, UNCONFIRMED through the API: the runner's read-back proves it)."""
    amt = minor_to_dec(line.amount, plan.entry.currency)
    return {"accountType": "G/L Account", "accountNumber": accounts.account_for(line.role), "postingDate": plan.posting_date,
            "documentNumber": plan.document_number, "externalDocumentNumber": plan.payout_id,
            "amount": amt if line.side == ac.DEBIT else -amt, "description": line_description(line)}


def _line_key(role: str, side: str, amount: int, inv: str, src: str) -> Tuple[str, str, int, str, str]:
    return (role, side, amount, inv, src)


def plan_keys(plan: ClearingPlan) -> List[Tuple[str, str, int, str, str]]:
    return sorted(_line_key(l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in plan.lines)


# ── read normalisation ───────────────────────────────────────────────────────────────────────────────────
def parse_tag(description: str) -> Tuple[str, str]:
    m = _TAG.match(description or "")
    return (m.group(1), m.group(2)) if m else ("", "")


def ledger_lines_from_gl(rows: Sequence[Mapping[str, Any]], accounts: Accounts, currency: str) -> List["ac.LedgerLine"]:
    out: List[ac.LedgerLine] = []
    for r in rows:
        if "debitAmount" not in r or "creditAmount" not in r or "accountNumber" not in r:
            raise BcError("schema_changed", "G/L entry without debitAmount/creditAmount/accountNumber")
        net = to_minor(r["debitAmount"], currency) - to_minor(r["creditAmount"], currency)
        if net == 0:
            continue
        inv, src = parse_tag(clean_text(r.get("description"), 400))
        out.append(ac.LedgerLine(accounts.role_of(clean_text(r["accountNumber"], 40)), ac.DEBIT if net > 0 else ac.CREDIT,
                                 abs(net), inv, src))
    return out


def gl_entries(reader: BcClient, document_number: str) -> List[Dict[str, Any]]:
    return reader.get_all("generalLedgerEntries", {"$filter": odata_filter(("documentNumber", "eq", document_number))})


def journal_observation(plan_payout: str, doc_no: str, currency: str, rows: Sequence[Mapping[str, Any]], accounts: Accounts) -> Dict[str, Any]:
    """The contract's read-back shape, computed from the G/L entries the REPORTER identity read. ``payout`` comes from the
    requested id, bound to the entries by the deterministic document number (G/L entries carry no payout field)."""
    lines = ledger_lines_from_gl(rows, accounts, currency)
    f = ac.journal_observation_fields(f"je_{plan_payout}", plan_payout, currency, lines, posted=bool(rows))
    f.update({"document_number": doc_no, "entry_numbers": sorted(int(r["entryNumber"]) for r in rows if isinstance(r.get("entryNumber"), int)),
              "posting_date": clean_text(rows[0].get("postingDate"), 10) if rows else ""})
    return f


def entry_matches(obs: Mapping[str, Any], plan: ClearingPlan) -> bool:
    got = sorted(_line_key(l["role"], l["side"], l["amount"], l["invoice_ref"], l["source_id"]) for l in obs["lines"])
    return got == plan_keys(plan) and bool(obs["balanced"])


# ── flow 1: post the clearing entry ──────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class JournalTarget:
    """The dedicated general-journal batch (``journals`` resource id) that holds ONLY our lines. Posting a batch posts
    every line in it, so the connector refuses when it finds anyone else's."""
    batch_id: str

    def __post_init__(self) -> None:
        if not _GUID.match(self.batch_id or ""):
            raise BcError("validation_failed", "journal batch id must be a GUID (GET journals)")


def _batch_lines(writer: BcClient, batch_id: str) -> List[Dict[str, Any]]:
    return writer.get_all(f"journals({batch_id})/journalLines")


def _line_row_key(r: Mapping[str, Any], accounts: Accounts, currency: str) -> Tuple[str, str, int, str, str]:
    amt = to_minor(r.get("amount"), currency)
    inv, src = parse_tag(clean_text(r.get("description"), 400))
    return _line_key(accounts.role_of(clean_text(r.get("accountNumber"), 40)), ac.DEBIT if amt > 0 else ac.CREDIT, abs(amt), inv, src)


def post_clearing_entry(writer: BcClient, reader: BcClient, accounts: Accounts, target: JournalTarget, plan: ClearingPlan) -> Dict[str, Any]:
    """Create the clearing entry exactly once and prove it landed.

    1. look for it POSTED (G/L entries by its deterministic document number, read by the READER identity): found and equal
       → return it, write nothing; found and different → ``conflict`` (never overwritten, never doubled);
    2. look at the draft batch: any line that is not ours → refuse (posting is batch-wide); our own partial lines from an
       interrupted run → create only what is missing; anything of ours that is NOT in the plan → ``conflict``;
    3. create the missing lines, re-read the batch and require exactly the plan, then ``post``;
    4. after an unknown outcome (timeout / 5xx) look at the ledger again before reporting failure;
    5. read the posted entry back from the G/L through the reader and compare every line. A mismatch is a ``conflict``
       that says so; success is never claimed from the write response."""
    docno, cur = plan.document_number, plan.entry.currency
    rows = gl_entries(reader, docno)
    if rows:
        obs = journal_observation(plan.payout_id, docno, cur, rows, accounts)
        if entry_matches(obs, plan):
            return {"id": obs["id"], "created": False, "entry": obs}
        raise BcError("conflict", "a posted entry with this document number exists with different content; not overwritten")

    existing = _batch_lines(writer, target.batch_id)
    foreign = [r for r in existing if clean_text(r.get("documentNumber"), 40) != docno]
    if foreign:
        raise BcError("conflict", f"the journal batch holds {len(foreign)} line(s) that are not this entry's; posting is batch-wide, "
                                  "so nothing is posted. Use a dedicated batch or clear it.")
    have = [_line_row_key(r, accounts, cur) for r in existing]
    want = plan_keys(plan)
    missing = list(want)
    for k in have:
        if k not in missing:
            raise BcError("conflict", "the batch holds a line of this document that is not in the plan; not posting")
        missing.remove(k)
    for l in plan.lines:
        k = _line_key(l.role, l.side, l.amount, l.invoice_ref, l.source_id)
        if k in missing:
            missing.remove(k)
            writer.post(f"journals({target.batch_id})/journalLines", journal_line_body(plan, l, accounts))
    again = sorted(_line_row_key(r, accounts, cur) for r in _batch_lines(writer, target.batch_id))
    if again != want:
        raise BcError("conflict", "the batch does not hold exactly the intended lines after creating them; not posting")
    try:
        writer.action(f"journals({target.batch_id})/Microsoft.NAV.post")
    except BcError as e:
        if e.code not in ("timeout", "provider_unavailable"):
            raise
        if not gl_entries(reader, docno):         # unknown outcome: did it land?
            raise
    rows = gl_entries(reader, docno)
    if not rows:
        raise BcError("conflict", "post was acknowledged but no G/L entries carry the document number")
    obs = journal_observation(plan.payout_id, docno, cur, rows, accounts)
    if not entry_matches(obs, plan):
        raise BcError("conflict", "read-back of the posted entry differs from the intended entry or is not balanced")
    return {"id": obs["id"], "created": True, "entry": obs}


# ── flow 2: apply one payment to one open invoice ────────────────────────────────────────────────────────
@dataclass(frozen=True)
class PaymentTarget:
    """The customer-payment journal batch (``customerPaymentJournals`` id) dedicated to this connector, and how it is
    posted. ``post_route``: ``"journals"`` = ``journals({id})/Microsoft.NAV.post`` (UNCONFIRMED for a cash-receipts batch) or
    ``"custom"`` = the AL fallback action ``rdoJournalBatches({id})/Microsoft.NAV.post`` (integrations/business_central_al)."""
    batch_id: str
    post_route: str = "journals"
    amount_sign: int = 1               # UNCONFIRMED: the sign customerPayment.amount takes through the API; read-back proves it
    has_custom_api: bool = False       # customer ledger entries are readable (the AL extension is installed)

    def __post_init__(self) -> None:
        if not _GUID.match(self.batch_id or ""):
            raise BcError("validation_failed", "payment journal batch id must be a GUID (GET customerPaymentJournals)")
        if self.post_route not in ("journals", "custom") or self.amount_sign not in (1, -1):
            raise BcError("validation_failed", "post_route is journals|custom, amount_sign is 1|-1")


@dataclass(frozen=True)
class PaymentPlan:
    payment_id: str                    # the caller's stable id (e.g. the processor charge id): the idempotency key
    invoice_ref: str                   # BC sales invoice number
    amount: int                        # integer minor units, > 0
    currency: str
    posting_date: str

    def __post_init__(self) -> None:
        if not re.match(r"^[A-Za-z0-9_.:-]{3,64}$", self.payment_id or ""):
            raise BcError("validation_failed", "payment id malformed")
        if not _REF.match(self.invoice_ref or ""):
            raise BcError("validation_failed", "invoice number malformed")
        if isinstance(self.amount, bool) or not isinstance(self.amount, int) or self.amount <= 0:
            raise BcError("validation_failed", "payment amount must be a positive integer of minor units")
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", self.posting_date or ""):
            raise BcError("validation_failed", "posting_date must be YYYY-MM-DD")

    @property
    def document_number(self) -> str:
        return doc_number(DOC_PREFIX_PAYMENT, self.payment_id)

    def fingerprint(self) -> str:
        raw = "|".join([self.payment_id, self.invoice_ref, str(self.amount), self.currency, self.posting_date])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def plan_payment(fields: Mapping[str, Any], *, home_currency: str, posting_date: str) -> PaymentPlan:
    cur = str(fields.get("currency") or home_currency).lower()
    if cur != home_currency.lower():
        raise BcError("validation_failed", f"payment currency {cur!r} is not the company's home currency")
    amount = fields.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise BcError("validation_failed", "payment amount must be integer minor units")
    return PaymentPlan(str(fields.get("id") or ""), str(fields.get("invoice_ref") or ""), amount, cur, str(fields.get("posting_date") or posting_date))


def invoice_view(raw: Mapping[str, Any], home_currency: str) -> Dict[str, Any]:
    """salesInvoice → contract shape (without the credit/settlement adjustments)."""
    cur = clean_text(raw.get("currencyCode"), 3).lower() or home_currency.lower()    # BC returns "" for the local currency
    return {"id": clean_text(raw.get("number"), 40), "bc_id": clean_text(raw.get("id"), 40),
            "customer": clean_text(raw.get("customerNumber"), 40), "currency": cur,
            "amount": to_minor(raw.get("totalAmountIncludingTax", 0), cur), "balance": to_minor(raw.get("remainingAmount", 0), cur),
            "bc_status": clean_text(raw.get("status"), 20)}


def find_invoice(reader: BcClient, ref: str) -> Optional[Dict[str, Any]]:
    if ref.startswith("id:"):
        gid = ref[3:]
        if not _GUID.match(gid):
            raise BcError("validation_failed", "invoice ids are GUIDs")
        try:
            return reader.get(f"salesInvoices({gid})")
        except BcError as e:
            if e.code == "object_not_found":
                return None
            raise
    rows = reader.get_all("salesInvoices", {"$filter": odata_filter(("number", "eq", ref))})
    if len(rows) > 1:
        raise BcError("conflict", f"invoice number {ref!r} is ambiguous")
    return rows[0] if rows else None


def _payment_lines(writer: BcClient, batch_id: str) -> List[Dict[str, Any]]:
    return writer.get_all(f"customerPaymentJournals({batch_id})/customerPayments")


def apply_payment(writer: BcClient, reader: BcClient, accounts: Accounts, target: PaymentTarget, plan: PaymentPlan) -> Dict[str, Any]:
    """Apply one payment to one open invoice and prove it.

    Order: (1) already posted? (G/L entries by the deterministic document number) → verify and return, write nothing;
    (2) pre-state from a fresh invoice read: it must exist, be Open, in the company currency, and owe at least the amount
    (an overpayment is refused, not parked); (3) the payment batch must hold no line that is not this payment's;
    (4) create the customer payment line with ``appliesToInvoiceNumber``; (5) re-read it and check what BC stored;
    (6) post; (7) PROVE through the reader: the invoice's remaining amount fell by EXACTLY the amount, and the document's
    G/L entries balance with debits equal to the amount. Any other result is a ``conflict`` that says what differed."""
    docno, cur = plan.document_number, plan.currency
    rows = gl_entries(reader, docno)
    if rows:
        return _verify_payment(reader, accounts, target, plan, pre=None, created=False, rows=rows)

    raw = find_invoice(reader, plan.invoice_ref)
    if raw is None:
        raise BcError("object_not_found", f"invoice {plan.invoice_ref!r} not found")
    inv = invoice_view(raw, accounts.home_currency)
    if inv["bc_status"] != "Open":
        raise BcError("validation_failed", f"invoice {plan.invoice_ref!r} is {inv['bc_status'] or 'of unknown status'}, not Open")
    if inv["currency"] != cur:
        raise BcError("validation_failed", "invoice currency differs from the payment currency")
    if plan.amount > inv["balance"]:
        raise BcError("validation_failed", f"payment {plan.amount} exceeds the invoice's remaining amount {inv['balance']}: refusing an overpayment")

    lines = _payment_lines(writer, target.batch_id)
    foreign = [r for r in lines if clean_text(r.get("documentNumber"), 40) != docno]
    if foreign:
        raise BcError("conflict", f"the payment journal holds {len(foreign)} line(s) that are not this payment's; posting is batch-wide, nothing is posted")
    if len(lines) > 1:
        raise BcError("conflict", "more than one line carries this payment's document number; not posting")
    body = {"customerNumber": inv["customer"], "postingDate": plan.posting_date, "documentNumber": docno,
            "externalDocumentNumber": plan.payment_id[:35], "amount": target.amount_sign * minor_to_dec(plan.amount, cur),
            "appliesToInvoiceNumber": plan.invoice_ref, "description": f"rdo payment {plan.payment_id}"[:MAX_DESC]}
    if not lines:
        writer.post(f"customerPaymentJournals({target.batch_id})/customerPayments", body)
    stored = _payment_lines(writer, target.batch_id)
    if len(stored) != 1 or not _payment_line_ok(stored[0], plan, inv, target):
        raise BcError("conflict", "the stored payment line differs from the intended one (customer / amount / applies-to invoice); "
                                  "a draft line may remain in the journal for a human to review. Not posting.")
    route = (f"journals({target.batch_id})/Microsoft.NAV.post" if target.post_route == "journals"
             else f"rdoJournalBatches({target.batch_id})/Microsoft.NAV.post")
    try:
        writer.action(route, custom=(target.post_route == "custom"))
    except BcError as e:
        if e.code not in ("timeout", "provider_unavailable"):
            raise
        if not gl_entries(reader, docno):
            raise
    rows = gl_entries(reader, docno)
    return _verify_payment(reader, accounts, target, plan, pre=inv, created=True, rows=rows)


def _payment_line_ok(r: Mapping[str, Any], plan: PaymentPlan, inv: Mapping[str, Any], target: PaymentTarget) -> bool:
    try:
        return (clean_text(r.get("customerNumber"), 40) == inv["customer"]
                and clean_text(r.get("appliesToInvoiceNumber"), 40) == plan.invoice_ref
                and to_minor(r.get("amount"), plan.currency) == target.amount_sign * plan.amount
                and clean_text(r.get("documentNumber"), 40) == plan.document_number)
    except BcError:
        return False


def _verify_payment(reader: BcClient, accounts: Accounts, target: PaymentTarget, plan: PaymentPlan, *, pre: Optional[Mapping[str, Any]],
                    created: bool, rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    cur = plan.currency
    if not rows:
        raise BcError("conflict", "post was acknowledged but no G/L entries carry the payment's document number")
    deb = cred = 0
    for r in rows:
        deb += to_minor(r.get("debitAmount", 0), cur)
        cred += to_minor(r.get("creditAmount", 0), cur)
    if deb != cred or deb != plan.amount:
        raise BcError("conflict", f"G/L entries of the payment do not balance to the amount (debit {deb}, credit {cred}, expected {plan.amount}): "
                                  "wrong sign or wrong application? Investigate before any retry.")
    raw = find_invoice(reader, plan.invoice_ref)
    if raw is None:
        raise BcError("conflict", "the invoice cannot be read back")
    now = invoice_view(raw, accounts.home_currency)
    if pre is not None and now["balance"] != pre["balance"] - plan.amount:
        raise BcError("conflict", f"invoice remaining amount went {pre['balance']} → {now['balance']}, expected {pre['balance'] - plan.amount}: "
                                  "the payment posted but was not applied exactly as intended")
    if now["balance"] == 0 and now["bc_status"] != "Paid":
        raise BcError("conflict", f"remaining amount is 0 but the invoice status is {now['bc_status']!r}")
    if target.has_custom_api:
        led = [r for r in reader.get_all("custLedgerEntries", {"$filter": odata_filter(("documentNumber", "eq", plan.document_number))}, custom=True)]
        pay = [r for r in led if clean_text(r.get("documentType"), 20) == "Payment"]
        if len(pay) != 1 or abs(to_minor(pay[0].get("amount"), cur)) != plan.amount:
            raise BcError("conflict", "the customer ledger does not hold exactly one Payment entry of the intended amount")
    return {"id": plan.payment_id, "created": created,
            "payment": {"id": plan.payment_id, "invoice_ref": plan.invoice_ref, "currency": cur, "amount": plan.amount,
                        "document_number": plan.document_number, "posted": True, "balanced": True,
                        "invoice_balance_before": None if pre is None else pre["balance"], "invoice_balance_after": now["balance"],
                        "invoice_status": now["bc_status"], "verified_by": reader.identity}}
