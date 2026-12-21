"""Microsoft 365 (Graph) **documents** App adapter (W2) — the ACTION side of the productivity plane.

The Microsoft counterpart to the W1 :class:`~agentic_os.integrations.google_app.GoogleWorkspaceDocsAdapter`.
Where a Source connector would *index* an existing OneDrive/SharePoint corpus as evidence, this adapter
*acts* on documents under a :class:`~agentic_os.integrations.execution.GovernedEnvelope`: read an Excel
range, write an Excel range, create a file in OneDrive.

It satisfies the :class:`~agentic_os.integrations.execution.AdapterPort` structurally (``provider`` /
``capabilities`` / ``connect`` / ``execute`` / ``observe`` / ``health``) and is **self-contained,
stdlib-only** (it does not import ``redevops-connectors``). Idioms shared with ``google_app``:

* a :class:`MicrosoftGraphClient` **seam** (a Protocol) so tests drive a fake,
* a thin ``urllib`` :class:`MicrosoftGraphHttpClient` for the live path (Graph v1.0 workbook + drive),
* the OAuth access token resolved from a ``CredentialRef`` **at the moment of use**, never stored.

Capabilities (code path complete; fixture-tested only. NOTHING has been run against a real tenant: see
docs/connectors/microsoft-graph-live-verification.md): ``sheet.read``, ``sheet.write``, ``document.create``.

What a write does (``sheet.write``), in order:

1. refuse without a :class:`GovernedEnvelope` (and with one whose capability/provider differ);
2. validate every identifier and the matrix BEFORE any request (strict regexes, bounded sizes);
3. open a **persistent** workbook session (``createSession`` with ``persistChanges: true``) and send its id in
   the ``workbook-session-id`` header on every call that follows;
4. preflight: read the target range's ``formulas`` and REFUSE if a write would replace an existing formula
   (unless ``overwrite_formulas`` is true), listing the cells;
5. PATCH the range with ``formulas`` when any cell is a formula (a string starting with ``=``), else ``values``;
   ``numberFormat`` is sent when supplied; decimals are serialised as exact JSON number literals (no float);
6. close the session in ``finally`` (``closeSession``), which flushes a persistent session;
7. **verify**: a fresh read in a new non-persistent session, comparing ``formulas`` for formula cells and
   ``values`` for value cells (Graph recalculates server-side, so a formula cell's value is not compared).
   A mismatch makes the result ``ok=False`` with a per-cell report; success is never inferred from the PATCH.

Throttling/retry policy (decided here, deliberately conservative):

* ``429`` is retried for every method, honouring ``Retry-After`` (seconds or HTTP-date) over the computed
  backoff: Graph throttles before processing, and a replay of an unprocessed request is safe. A
  ``Retry-After`` above ``max_retry_after`` is not slept on: it surfaces as ``rate_limited`` instead.
* ``503``/``504`` are retried only for requests that are idempotent: ``GET``, ``closeSession`` and the range
  ``PATCH`` (it sets absolute cell content, so applying it twice leaves the same state). ``createSession`` and
  the file upload are NOT retried on 503/504 (the first attempt may have been applied; replaying it could leak a
  session or fail with a name conflict); they surface ``provider_unavailable`` and the caller decides.
* ``client-request-id`` (one UUID per logical request, constant across its retries) is sent for correlation
  with Microsoft support. Graph does not deduplicate on it; it is NOT relied on for safety.
* retries are bounded (``max_retries``), backoff is capped (``backoff_cap``), and ``sleep`` is injectable.

Every Graph response is treated as untrusted: shape- and type-checked, size-bounded, and error text is
sanitised and truncated before it reaches a result.
"""
from __future__ import annotations

import json as _json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple
from urllib.parse import quote

from agentic_os.integration.provider import IntegrationError, IntegrationErrorCode

# The provider-independent logical capability ids this adapter fulfils (W0 contracts).
from .productivity import DocCapability

_GRAPH_BASE = "https://graph.microsoft.com/v1.0"

#: resource_ref prefixes — a typed handle so ``observe`` knows how to re-read the object.
_SHEET_REF = "sheet"            # sheet:<item>:<worksheet>:<address>              (the signed-in user's drive)
_SHEET_DRIVE_REF = "sheetd"     # sheetd:<drive>:<item>:<worksheet>:<address>     (an explicit drive)
_ITEM_REF = "item"

# ── limits and validation (all Graph input/output is untrusted) ─────────────────────────────────────────
MAX_WRITE_CELLS = 5_000
MAX_READ_CELLS = 50_000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_CELL_TEXT = 32_767                      # Excel's per-cell text limit
_ID = re.compile(r"^[A-Za-z0-9!_.\-=]{1,128}$")        # driveItem / drive ids ("01ABC...!123", "b!xyz-_")
_SESSION_ID = re.compile(r"^[\x21-\x7e]{1,4096}$")      # printable ASCII, no whitespace: header-safe
_SHEET_NAME_BAD = re.compile(r"[\x00-\x1f\\/?*\[\]:'\"<>|]")
_A1 = re.compile(r"^\$?([A-Za-z]{1,3})\$?([0-9]{1,7})(?::\$?([A-Za-z]{1,3})\$?([0-9]{1,7}))?$")
_FILE_SEG_BAD = re.compile(r"[\x00-\x1f\\:*?\"<>|]")
_RETRY_AFTER_SECONDS = re.compile(r"^[0-9]{1,9}$")
# Functions/constructs that reach outside the workbook; refused in written formulas (fail closed).
_EXTERNAL_FORMULA = re.compile(r"\b(WEBSERVICE|FILTERXML|RTD|CALL|REGISTER(?:\.ID)?|HYPERLINK)\s*\(|\|", re.I)
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class MicrosoftAppError(IntegrationError):
    """A Graph request was rejected, throttled out, or returned something we refuse to trust. A normalized
    :class:`IntegrationError` (``code``) so callers branch on the code, not on provider text. Surfaced by the
    adapter as ``ok=False`` / ``found=False``, never raised through ``execute``."""

    def __init__(self, detail: str = "", code: IntegrationErrorCode = IntegrationErrorCode.UNKNOWN,
                 *, status: int = 0, retry_after: Optional[float] = None):
        super().__init__(code, detail)
        self.status = status
        self.retry_after = retry_after


def _clean(text: Any, limit: int = 200) -> str:
    """Untrusted text -> a short single-line printable string."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(text))[:limit]


def _bad(msg: str) -> MicrosoftAppError:
    return MicrosoftAppError(msg, IntegrationErrorCode.VALIDATION_FAILED)


def _check_id(value: Any, what: str) -> str:
    s = str(value or "")
    if not _ID.match(s):
        raise _bad(f"invalid {what}")
    return s


def _check_sheet(value: Any) -> str:
    s = str(value or "")
    if not s or len(s) > 31 or _SHEET_NAME_BAD.search(s) or s != s.strip():
        raise _bad("invalid worksheet name")
    return s


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def _col_letters(n: int) -> str:
    out = ""
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def parse_address(address: Any) -> Tuple[str, int, int, int, int]:
    """Validate an A1 address (``B2`` or ``A1:C9``, optional ``$``). Returns (canonical address, first_row,
    first_col, rows, cols). Whole-row/column and named ranges are not accepted (fail closed)."""
    m = _A1.match(str(address or ""))
    if not m:
        raise _bad("invalid range address (expected A1 or A1:C9)")
    c1, r1 = _col_index(m.group(1)), int(m.group(2))
    c2, r2 = (_col_index(m.group(3)), int(m.group(4))) if m.group(3) else (c1, r1)
    if min(r1, r2) < 1 or max(c1, c2) > 16384 or max(r1, r2) > 1_048_576 or c2 < c1 or r2 < r1:
        raise _bad("range address out of bounds")
    canon = f"{_col_letters(c1)}{r1}" + (f":{_col_letters(c2)}{r2}" if m.group(3) else "")
    return canon, r1, c1, r2 - r1 + 1, c2 - c1 + 1


def cell_name(first_row: int, first_col: int, r: int, c: int) -> str:
    return f"{_col_letters(first_col + c)}{first_row + r}"


# ── cell values: exact decimals, formula detection, exact JSON serialisation ────────────────────────────
def is_formula(cell: Any) -> bool:
    return isinstance(cell, str) and cell.startswith("=")


def _norm_formula(f: Any) -> str:
    """Excel upper-cases function names and strips spaces: compare case- and whitespace-insensitively."""
    return re.sub(r"\s+", "", str(f)).upper()


def _check_write_cell(cell: Any, where: str) -> None:
    if cell is None or isinstance(cell, (bool, int)):
        return
    if isinstance(cell, Decimal):
        if not cell.is_finite():
            raise _bad(f"non-finite number at {where}")
        return
    if isinstance(cell, float):
        if cell != cell or cell in (float("inf"), float("-inf")):
            raise _bad(f"non-finite number at {where}")
        return
    if isinstance(cell, str):
        if len(cell) > MAX_CELL_TEXT:
            raise _bad(f"text too long at {where}")
        if is_formula(cell):
            if _EXTERNAL_FORMULA.search(cell):
                raise _bad(f"formula at {where} uses an external-data function or DDE; refused")
        elif cell[:1] in ("+", "-", "@", "\t", "\r"):
            # In a `values` PATCH Excel may parse this as a formula: pass numbers as numbers, formulas with "="
            raise _bad(f"text at {where} starts with {cell[:1]!r}, which Excel could interpret as a formula; "
                       "pass numbers as numbers or formulas starting with '='")
        return
    raise _bad(f"unsupported cell type {type(cell).__name__} at {where}")


def _json_cell(cell: Any) -> str:
    if cell is None:
        return "null"
    if isinstance(cell, bool):
        return "true" if cell else "false"
    if isinstance(cell, int):
        return str(cell)
    if isinstance(cell, Decimal):
        return format(cell, "f")          # exact literal, never through float
    if isinstance(cell, float):
        return repr(cell)
    return _json.dumps(cell)


def _json_matrix(m: Sequence[Sequence[Any]]) -> str:
    return "[" + ",".join("[" + ",".join(_json_cell(c) for c in row) + "]" for row in m) + "]"


def _num(x: Any) -> Optional[Decimal]:
    if isinstance(x, bool) or x is None:
        return None
    if isinstance(x, (int, Decimal)):
        return Decimal(x)
    if isinstance(x, float):
        return Decimal(repr(x))
    return None


def _values_equal(want: Any, got: Any) -> bool:
    w, g = _num(want), _num(got)
    if w is not None or g is not None:
        return w is not None and g is not None and w == g
    if isinstance(want, bool) or isinstance(got, bool):
        return want is got
    return want == got


def _matrix(value: Any, what: str, max_cells: int) -> List[List[Any]]:
    """Validate an untrusted 2-D array (our request or a Graph response)."""
    if not isinstance(value, (list, tuple)) or not value:
        raise _bad(f"{what} must be a non-empty 2-D array")
    rows = [list(r) if isinstance(r, (list, tuple)) else None for r in value]
    if any(not r for r in rows) or len({len(r) for r in rows}) != 1:
        raise _bad(f"{what} must be a rectangular 2-D array")
    if len(rows) * len(rows[0]) > max_cells:
        raise _bad(f"{what} exceeds {max_cells} cells")
    return rows


def _jsonable(x: Any) -> Any:
    """Result payloads must be JSON-safe: non-integer exact decimals become strings (never float)."""
    if isinstance(x, Decimal):
        return int(x) if x == x.to_integral_value() and abs(x) < 10 ** 15 else format(x.normalize(), "f")
    if isinstance(x, (list, tuple)):
        return [_jsonable(i) for i in x]
    return x


# ── result / observation shapes ─────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class AppCapability:
    """One capability the adapter advertises. Carries ``.name`` and ``.write`` (what the W4
    runner's ``_is_write`` reads) plus a coarse risk ``tier``."""

    name: str
    write: bool = False
    tier: int = 0


@dataclass(frozen=True)
class DocResult:
    """The normalized outcome of one ``execute``. ``provider_object_id`` is the typed handle verification
    re-observes. Never carries the token."""

    ok: bool
    capability: str
    provider_object_id: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    error: str = ""


@dataclass(frozen=True)
class DocObservation:
    resource_ref: str
    found: bool = False
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DocConnection:
    provider: str
    connected: bool
    detail: str = ""


@dataclass(frozen=True)
class DocHealth:
    healthy: bool
    detail: str = ""


# ── The client seam (a Protocol) — tests drive a fake; production uses the HTTP client ──────────────────
class MicrosoftGraphClient(Protocol):
    """The deterministic seam over Graph v1.0 (Excel workbook range + session + drive item). Raises
    :class:`MicrosoftAppError` on an API error. ``drive_id=""`` means the signed-in user's own drive."""

    def create_session(self, item_id: str, *, persist: bool, drive_id: str = "") -> str: ...
    def close_session(self, item_id: str, session_id: str, *, drive_id: str = "") -> None: ...
    def get_range(self, item_id: str, worksheet: str, address: str, *, session_id: str = "",
                  drive_id: str = "") -> dict: ...
    def update_range(self, item_id: str, worksheet: str, address: str, *, values: Any = None,
                     formulas: Any = None, number_format: Any = None, session_id: str = "",
                     drive_id: str = "") -> dict: ...
    def upload_file(self, name: str, content: bytes, *, content_type: str = "application/octet-stream",
                    replace: bool = False) -> dict: ...
    def get_item(self, item_id: str, *, drive_id: str = "") -> dict: ...


def _urllib_request(method: str, url: str, headers: Dict[str, str],
                    body: Optional[Any] = None) -> Tuple[int, Any, Dict[str, str]]:  # pragma: no cover - live HTTP
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        """Never follow a redirect: urllib would replay the Authorization header to the target."""
        def redirect_request(self, *a, **k):
            return None

    data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    def _parse(raw: bytes) -> Any:
        if len(raw) > MAX_RESPONSE_BYTES:
            raise MicrosoftAppError("response too large", IntegrationErrorCode.SCHEMA_CHANGED)
        if not raw:
            return {}
        try:
            return _json.loads(raw.decode("utf-8"), parse_float=Decimal)   # exact decimals, no float
        except (ValueError, UnicodeDecodeError):
            return {}
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=30) as fh:
            return fh.status, _parse(fh.read(MAX_RESPONSE_BYTES + 1)), {k.lower(): v for k, v in fh.headers.items()}
    except urllib.error.HTTPError as e:
        return e.code, _parse(e.read(MAX_RESPONSE_BYTES + 1)), {k.lower(): v for k, v in (e.headers or {}).items()}


def _graph_error(data: Any) -> str:
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        return _clean(err.get("message", "") or err.get("code", "") or "error")
    if isinstance(err, str):
        return _clean(err)
    return ""


def parse_retry_after(value: Any, *, now: float) -> Optional[float]:
    """``Retry-After`` -> seconds to wait: integer seconds or an HTTP-date; None when absent/unparseable."""
    if value is None:
        return None
    v = str(value).strip()
    if _RETRY_AFTER_SECONDS.match(v):
        return float(int(v))
    try:
        dt = parsedate_to_datetime(v)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, dt.timestamp() - now)


_STATUS_CODE = {400: IntegrationErrorCode.VALIDATION_FAILED, 401: IntegrationErrorCode.AUTH_EXPIRED,
                403: IntegrationErrorCode.PERMISSION_DENIED, 404: IntegrationErrorCode.OBJECT_NOT_FOUND,
                409: IntegrationErrorCode.CONFLICT, 412: IntegrationErrorCode.CONFLICT,
                422: IntegrationErrorCode.VALIDATION_FAILED, 429: IntegrationErrorCode.RATE_LIMITED,
                504: IntegrationErrorCode.TIMEOUT}


def _code_for(status: int) -> IntegrationErrorCode:
    if status in _STATUS_CODE:
        return _STATUS_CODE[status]
    return IntegrationErrorCode.PROVIDER_UNAVAILABLE if status >= 500 else IntegrationErrorCode.UNKNOWN


@dataclass
class MicrosoftGraphHttpClient:
    """Live Graph v1.0 client (stdlib urllib) over the Excel workbook + drive surfaces. The access token is
    used at call time and never stored on a result. ``http_request`` (returning ``(status, json)`` or
    ``(status, json, headers)``), ``sleep`` and ``now`` are injectable so the client is testable offline."""

    access_token: str
    http_request: Callable[..., Tuple] = _urllib_request
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.time
    max_retries: int = 3
    backoff_base: float = 1.0
    backoff_cap: float = 30.0
    max_retry_after: float = 120.0

    # ── transport ──
    def _headers(self, *, content_type: str = "application/json", session_id: str = "",
                 request_id: str = "") -> Dict[str, str]:
        h = {"Authorization": f"Bearer {self.access_token}", "Accept": "application/json",
             "Content-Type": content_type, "client-request-id": request_id or str(uuid.uuid4())}
        if session_id:
            if not _SESSION_ID.match(session_id):
                raise _bad("invalid workbook session id")
            h["workbook-session-id"] = session_id
        return h

    def _delay(self, headers: Dict[str, str], attempt: int) -> float:
        ra = parse_retry_after(headers.get("retry-after"), now=self.now())
        if ra is None:
            return min(self.backoff_cap, self.backoff_base * (2 ** attempt))
        if ra > self.max_retry_after:
            raise MicrosoftAppError(
                f"throttled; Retry-After {int(ra)}s exceeds the {int(self.max_retry_after)}s limit",
                IntegrationErrorCode.RATE_LIMITED, status=429, retry_after=ra)
        return ra                                    # the server's instruction beats our computed backoff

    def _call(self, method: str, url: str, body: Optional[Any] = None, *, content_type: str = "application/json",
              session_id: str = "", idempotent: bool = False) -> dict:
        request_id = str(uuid.uuid4())              # constant across this request's retries
        attempt = 0
        while True:
            resp = self.http_request(method, url, self._headers(
                content_type=content_type, session_id=session_id, request_id=request_id), body)
            status, data = resp[0], resp[1]
            rheaders = {str(k).lower(): v for k, v in (resp[2] if len(resp) > 2 else {}).items()}
            if status in (429, 503, 504) and attempt < self.max_retries and (status == 429 or idempotent):
                self.sleep(self._delay(rheaders, attempt))
                attempt += 1
                continue
            break
        gerr = _graph_error(data)
        if status >= 400 or gerr:
            raise MicrosoftAppError(
                f"{method} {url.split('?', 1)[0].replace(_GRAPH_BASE, '')} failed: {status} {gerr}".strip(),
                _code_for(status if status >= 400 else 400), status=status,
                retry_after=parse_retry_after(rheaders.get("retry-after"), now=self.now()))
        if not isinstance(data, dict):
            raise MicrosoftAppError("unexpected response shape (not an object)",
                                    IntegrationErrorCode.SCHEMA_CHANGED, status=status)
        return data

    # ── urls ──
    @staticmethod
    def _item_base(item_id: str, drive_id: str) -> str:
        item = quote(_check_id(item_id, "item id"), safe="")
        if drive_id:
            return f"{_GRAPH_BASE}/drives/{quote(_check_id(drive_id, 'drive id'), safe='')}/items/{item}"
        return f"{_GRAPH_BASE}/me/drive/items/{item}"

    def _range_url(self, item_id: str, worksheet: str, address: str, drive_id: str) -> str:
        canon = parse_address(address)[0]
        return (f"{self._item_base(item_id, drive_id)}/workbook/worksheets/"
                f"{quote(_check_sheet(worksheet), safe='')}/range(address='{quote(canon, safe='')}')")

    # ── sessions ──
    def create_session(self, item_id: str, *, persist: bool, drive_id: str = "") -> str:
        body = _json.dumps({"persistChanges": bool(persist)})
        data = self._call("POST", f"{self._item_base(item_id, drive_id)}/workbook/createSession", body)
        sid = data.get("id")
        if not isinstance(sid, str) or not _SESSION_ID.match(sid):
            raise MicrosoftAppError("createSession returned no usable session id", IntegrationErrorCode.SCHEMA_CHANGED)
        return sid

    def close_session(self, item_id: str, session_id: str, *, drive_id: str = "") -> None:
        self._call("POST", f"{self._item_base(item_id, drive_id)}/workbook/closeSession", "{}",
                   session_id=session_id, idempotent=True)

    # ── ranges ──
    def get_range(self, item_id: str, worksheet: str, address: str, *, session_id: str = "",
                  drive_id: str = "") -> dict:
        rows, cols = parse_address(address)[3:]
        if rows * cols > MAX_READ_CELLS:
            raise _bad(f"range exceeds {MAX_READ_CELLS} cells")
        data = self._call("GET", self._range_url(item_id, worksheet, address, drive_id), session_id=session_id,
                          idempotent=True)
        return self._validate_range(data)

    @staticmethod
    def _validate_range(data: dict) -> dict:
        """Graph range response -> {address, values, formulas, numberFormat} with checked shapes. A response
        that does not look like a range is refused rather than half-trusted."""
        out: Dict[str, Any] = {"address": _clean(data.get("address", ""), 300)}
        dims = None
        for key in ("values", "formulas", "numberFormat"):
            if key not in data:
                continue
            m = _matrix(data[key], f"response {key}", MAX_READ_CELLS)
            for row in m:
                for c in row:
                    if c is not None and not isinstance(c, (str, bool, int, Decimal, float)):
                        raise MicrosoftAppError("response cell has an unexpected type", IntegrationErrorCode.SCHEMA_CHANGED)
                    if isinstance(c, str) and len(c) > MAX_CELL_TEXT:
                        raise MicrosoftAppError("response cell too long", IntegrationErrorCode.SCHEMA_CHANGED)
            if dims is not None and dims != (len(m), len(m[0])):
                raise MicrosoftAppError("response matrices disagree in size", IntegrationErrorCode.SCHEMA_CHANGED)
            dims = (len(m), len(m[0]))
            out[key] = m
        return out

    def update_range(self, item_id: str, worksheet: str, address: str, *, values: Any = None, formulas: Any = None,
                     number_format: Any = None, session_id: str = "", drive_id: str = "") -> dict:
        if (values is None) == (formulas is None):
            raise _bad("exactly one of values/formulas is required")
        key, src = ("values", values) if values is not None else ("formulas", formulas)
        parts = [f'"{key}":{_json_matrix(_matrix(src, key, MAX_WRITE_CELLS))}']
        if number_format is not None:
            parts.append(f'"numberFormat":{_json_matrix(_matrix(number_format, "numberFormat", MAX_WRITE_CELLS))}')
        # PATCH sets absolute content: applying it twice leaves the same state, so it is safe to retry on 503/504.
        data = self._call("PATCH", self._range_url(item_id, worksheet, address, drive_id), "{" + ",".join(parts) + "}",
                          session_id=session_id, idempotent=True)
        return self._validate_range(data)

    # ── files ──
    def upload_file(self, name: str, content: bytes, *, content_type: str = "application/octet-stream",
                    replace: bool = False) -> dict:
        segs = str(name).split("/")
        if not name or len(name) > 255 or any(s in ("", ".", "..") or _FILE_SEG_BAD.search(s) for s in segs):
            raise _bad("invalid file name")
        if len(content) > MAX_UPLOAD_BYTES:
            raise _bad(f"content exceeds {MAX_UPLOAD_BYTES} bytes")
        path = "/".join(quote(s, safe="") for s in segs)
        behavior = "replace" if replace else "fail"      # never silently overwrite an existing file
        url = f"{_GRAPH_BASE}/me/drive/root:/{path}:/content?@microsoft.graph.conflictBehavior={behavior}"
        # Not retried on 503/504: a first attempt that was applied would make the replay a name conflict.
        return self._call("PUT", url, content, content_type=content_type)

    def get_item(self, item_id: str, *, drive_id: str = "") -> dict:
        return self._call("GET", self._item_base(item_id, drive_id), idempotent=True)


def _default_client_factory(token: str) -> MicrosoftGraphClient:
    return MicrosoftGraphHttpClient(token)


@dataclass
class MicrosoftWorkbookDocsAdapter:
    """Microsoft 365 (Graph) documents App adapter. ``resolver`` resolves the credential ref to
    ``{"access_token": …}``; ``client_factory`` builds a :class:`MicrosoftGraphClient` from that token. The
    token is resolved on every call and never stored on the adapter."""

    provider: str = "microsoft"
    resolver: Any = None
    credential_ref: str = ""
    client_factory: Callable[[str], MicrosoftGraphClient] = _default_client_factory

    # ── the advertised surface (W0 logical ids; .name + .write are what the runner reads) ──
    def capabilities(self) -> Tuple[AppCapability, ...]:
        return (
            AppCapability(DocCapability.SHEET_READ.value, write=False, tier=0),
            AppCapability(DocCapability.SHEET_WRITE.value, write=True, tier=2),
            AppCapability(DocCapability.DOCUMENT_CREATE.value, write=True, tier=2),
        )

    def _capability(self, name: str) -> Optional[AppCapability]:
        for c in self.capabilities():
            if c.name == name:
                return c
        return None

    # ── token resolution: at the moment of use, never stored; fails closed without one ──
    def _client(self, credential_ref: str = "") -> MicrosoftGraphClient:
        ref = credential_ref or self.credential_ref
        material = dict(self.resolver.resolve(ref)) if (ref and self.resolver is not None) else {}
        token = material.get("access_token", "")
        if not token:
            raise MicrosoftAppError("no access token — connect Microsoft first (OAuth)", IntegrationErrorCode.AUTH_EXPIRED)
        return self.client_factory(token)

    def connect(self, config: Any, credential_ref: str) -> DocConnection:
        if credential_ref:
            self.credential_ref = credential_ref
        try:
            self._client()
        except Exception as e:  # noqa: BLE001 — report, never raise through
            return DocConnection(self.provider, False, _clean(e))
        return DocConnection(self.provider, True, "token resolved")

    # ── execute (writes refuse without an envelope) ──
    def execute(self, capability: str, request: Any, envelope: Optional[object]) -> DocResult:
        cap = self._capability(capability)
        if cap is None:
            return DocResult(False, capability, error=f"microsoft does not implement {capability!r}")
        if cap.write and envelope is None:
            return DocResult(False, capability,
                             error="execution envelope required for a consequential (write) capability")
        if cap.write and (getattr(envelope, "capability", capability) != capability
                          or getattr(envelope, "provider", self.provider) != self.provider):
            return DocResult(False, capability, error="execution envelope does not authorise this capability/provider")
        req: Dict[str, Any] = dict(request or {})
        try:
            client = self._client()
        except Exception as e:  # noqa: BLE001
            return DocResult(False, capability, error=_clean(e))
        try:
            if capability == DocCapability.SHEET_READ.value:
                return self._sheet_read(client, capability, req)
            if capability == DocCapability.SHEET_WRITE.value:
                return self._sheet_write(client, capability, req)
            if capability == DocCapability.DOCUMENT_CREATE.value:
                return self._document_create(client, capability, req)
        except Exception as e:  # noqa: BLE001 — API errors are results, not exceptions
            code = getattr(e, "code", None)
            return DocResult(False, capability, error=f"{type(e).__name__}: {_clean(e)}",
                             data={"error_code": code.value} if code is not None else {})
        return DocResult(False, capability, error="unhandled capability")

    @staticmethod
    def _sheet_target(req: Dict[str, Any]) -> Tuple[str, str, str, str]:
        item = _check_id(req.get("item_id", ""), "item id")
        drive = _check_id(req["drive_id"], "drive id") if req.get("drive_id") else ""
        worksheet = _check_sheet(req.get("worksheet") or req.get("sheet", "Sheet1"))
        address = parse_address(req.get("range") or req.get("address", "A1"))[0]
        return item, worksheet, address, drive

    @staticmethod
    def _ref(item: str, ws: str, addr: str, drive: str) -> str:
        return f"{_SHEET_DRIVE_REF}:{drive}:{item}:{ws}:{addr}" if drive else f"{_SHEET_REF}:{item}:{ws}:{addr}"

    @staticmethod
    def _read_fresh(client: MicrosoftGraphClient, item: str, ws: str, addr: str, drive: str) -> dict:
        """A read in its own non-persistent session (sessionless if one cannot be opened: a read is safe)."""
        sid = ""
        try:
            sid = client.create_session(item, persist=False, drive_id=drive)
        except MicrosoftAppError:
            sid = ""
        try:
            return client.get_range(item, ws, addr, session_id=sid, drive_id=drive)
        finally:
            if sid:
                try:
                    client.close_session(item, sid, drive_id=drive)
                except MicrosoftAppError:
                    pass                      # a non-persistent session expires on its own

    def _sheet_read(self, client: MicrosoftGraphClient, capability: str, req: Dict[str, Any]) -> DocResult:
        item, ws, addr, drive = self._sheet_target(req)
        data = self._read_fresh(client, item, ws, addr, drive)
        if req.get("literal_text") is True:
            # Validate before _jsonable turns non-integer decimals into strings.
            cells = data.get("values", [])
            if (not cells or data.get("formulas") != cells
                    or any(not isinstance(c, str) or is_formula(c) for row in cells for c in row)):
                raise _bad("literal text cells required")
        return DocResult(True, capability, provider_object_id=self._ref(item, ws, addr, drive),
                         data={"values": _jsonable(data.get("values", [])),
                               "formulas": _jsonable(data.get("formulas", [])),
                               "number_format": _jsonable(data.get("numberFormat", [])),
                               "address": data.get("address", addr)})

    def _sheet_write(self, client: MicrosoftGraphClient, capability: str, req: Dict[str, Any]) -> DocResult:
        item, ws, addr, drive = self._sheet_target(req)
        _, r0, c0, rows, cols = parse_address(addr)
        matrix = _matrix(req.get("values") or req.get("formulas"), "values", MAX_WRITE_CELLS)
        if (len(matrix), len(matrix[0])) != (rows, cols):
            raise _bad(f"values are {len(matrix)}x{len(matrix[0])} but range {addr} is {rows}x{cols}")
        for r, row in enumerate(matrix):
            for c, cell in enumerate(row):
                _check_write_cell(cell, cell_name(r0, c0, r, c))
        nf = self._number_format(req.get("number_format"), rows, cols)
        has_formula = any(is_formula(c) for row in matrix for c in row)

        sid = client.create_session(item, persist=True, drive_id=drive)
        closed = False
        try:
            if not req.get("overwrite_formulas"):
                existing = client.get_range(item, ws, addr, session_id=sid, drive_id=drive).get("formulas")
                clobbered = self._clobbered_formulas(existing, matrix, rows, cols, r0, c0)
                if clobbered:
                    raise MicrosoftAppError(
                        "refusing to overwrite existing formula cell(s) " + ", ".join(clobbered[:20])
                        + " (pass overwrite_formulas=true to allow)", IntegrationErrorCode.CONFLICT)
            kw = {"formulas": matrix} if has_formula else {"values": matrix}
            client.update_range(item, ws, addr, number_format=nf, session_id=sid, drive_id=drive, **kw)
        finally:
            try:
                client.close_session(item, sid, drive_id=drive)
                closed = True
            except MicrosoftAppError:
                closed = False
        report = self._verify(self._read_fresh(client, item, ws, addr, drive), matrix, nf, r0, c0)
        data = {"address": addr, "rows": rows, "cols": cols,
                "formula_cells": sum(is_formula(c) for r in matrix for c in r),
                "session": {"persist_changes": True, "closed": closed}, "verification": report}
        oid = self._ref(item, ws, addr, drive)
        if not report["verified"]:
            first = report["mismatches"][0]
            return DocResult(False, capability, provider_object_id=oid, data=data,
                             error=f"read-back verification failed: {len(report['mismatches'])} cell field(s) differ "
                                   f"(first: {first['cell']} {first['field']})")
        return DocResult(True, capability, provider_object_id=oid, data=data)

    @staticmethod
    def _number_format(nf: Any, rows: int, cols: int) -> Optional[List[List[str]]]:
        if nf is None:
            return None
        if isinstance(nf, str):
            nf = [[nf] * cols for _ in range(rows)]
        m = _matrix(nf, "number_format", MAX_WRITE_CELLS)
        if (len(m), len(m[0])) != (rows, cols) or any(not isinstance(c, str) or len(c) > 255 for r in m for c in r):
            raise _bad("number_format must be a string or a strings matrix the size of the range")
        return m

    @staticmethod
    def _clobbered_formulas(existing: Any, matrix: List[List[Any]], rows: int, cols: int, r0: int, c0: int) -> List[str]:
        if existing is None:
            return []
        ex = _matrix(existing, "existing formulas", MAX_READ_CELLS)
        if (len(ex), len(ex[0])) != (rows, cols):
            raise MicrosoftAppError("preflight read returned a range of unexpected size", IntegrationErrorCode.SCHEMA_CHANGED)
        out = []
        for r in range(rows):
            for c in range(cols):
                cur, new = ex[r][c], matrix[r][c]
                if new is None or not is_formula(cur):
                    continue
                if not (is_formula(new) and _norm_formula(new) == _norm_formula(cur)):
                    out.append(cell_name(r0, c0, r, c))
        return out

    @staticmethod
    def _verify(back: dict, matrix: List[List[Any]], nf: Optional[List[List[str]]], r0: int, c0: int) -> dict:
        """Compare what Graph now holds with what was written. Formula cells: compare ``formulas`` (Graph
        recalculates, so the computed value is not ours to compare). Value cells: compare ``values`` exactly
        and require the cell is not a formula. A numeric STRING is not equal to a number (Excel coercing text
        to a number is a data change and is reported)."""
        rows, cols = len(matrix), len(matrix[0])
        vals, fmls, nfs = back.get("values"), back.get("formulas"), back.get("numberFormat")
        if (vals is None or fmls is None or (len(vals), len(vals[0])) != (rows, cols)
                or (len(fmls), len(fmls[0])) != (rows, cols)):
            return {"verified": False, "cells_checked": 0, "readback_address": back.get("address", ""),
                    "mismatches": [{"cell": "range", "field": "shape", "expected": f"{rows}x{cols}",
                                    "actual": "missing or different"}]}
        mism: List[dict] = []
        checked = 0
        for r in range(rows):
            for c in range(cols):
                want, cell = matrix[r][c], cell_name(r0, c0, r, c)
                if want is not None:
                    checked += 1
                    if is_formula(want):
                        if not is_formula(fmls[r][c]) or _norm_formula(fmls[r][c]) != _norm_formula(want):
                            mism.append({"cell": cell, "field": "formula", "expected": want, "actual": _jsonable(fmls[r][c])})
                    elif is_formula(fmls[r][c]):
                        mism.append({"cell": cell, "field": "formula", "expected": "constant", "actual": _jsonable(fmls[r][c])})
                    elif not _values_equal(want, vals[r][c]):
                        mism.append({"cell": cell, "field": "value", "expected": _jsonable(want), "actual": _jsonable(vals[r][c])})
                if nf is not None and (nfs is None or (len(nfs), len(nfs[0])) != (rows, cols) or nfs[r][c] != nf[r][c]):
                    mism.append({"cell": cell, "field": "number_format", "expected": nf[r][c],
                                 "actual": _jsonable(nfs[r][c]) if nfs and (len(nfs), len(nfs[0])) == (rows, cols) else None})
        return {"verified": not mism, "cells_checked": checked, "readback_address": back.get("address", ""),
                "mismatches": mism[:50]}

    def _document_create(self, client: MicrosoftGraphClient, capability: str, req: Dict[str, Any]) -> DocResult:
        name = str(req.get("name", "Untitled.txt"))
        content = req.get("content", "")
        blob = content.encode("utf-8") if isinstance(content, str) else bytes(content or b"")
        ctype = str(req.get("content_type") or (
            _XLSX if name.lower().endswith(".xlsx") else "text/plain" if isinstance(content, str)
            else "application/octet-stream"))
        data = client.upload_file(name, blob, content_type=ctype, replace=bool(req.get("replace", False)))
        item_id = data.get("id", "")
        if not isinstance(item_id, str) or not _ID.match(item_id):
            return DocResult(False, capability, error="drive upload returned no usable item id")
        return DocResult(True, capability, provider_object_id=f"{_ITEM_REF}:{item_id}",
                         data={"id": item_id, "name": _clean(data.get("name", name), 255)})

    # ── observe: reconcile by re-reading the object (no action complete until observed) ──
    def observe(self, resource_ref: str) -> DocObservation:
        if not resource_ref:
            return DocObservation(resource_ref, found=False)
        try:
            client = self._client()
        except Exception:  # noqa: BLE001
            return DocObservation(resource_ref, found=False)
        kind, _, rest = resource_ref.partition(":")
        try:
            if kind in (_SHEET_REF, _SHEET_DRIVE_REF):
                drive = ""
                if kind == _SHEET_DRIVE_REF:
                    drive, _, rest = rest.partition(":")
                    drive = _check_id(drive, "drive id")
                item, _, tail = rest.partition(":")
                ws, _, addr = tail.partition(":")
                data = self._read_fresh(client, _check_id(item, "item id"), _check_sheet(ws or "Sheet1"),
                                        parse_address(addr or "A1")[0], drive)
                return DocObservation(resource_ref, found=bool(data.get("address")),
                                      data={"address": data.get("address", "")})
            if kind == _ITEM_REF:
                data = client.get_item(_check_id(rest, "item id"))
                found = str(data.get("id", "")) == rest
                return DocObservation(resource_ref, found=found,
                                      data={"id": data.get("id", "")} if found else {})
        except Exception:  # noqa: BLE001 — an API error is "not found", not a raise
            return DocObservation(resource_ref, found=False)
        return DocObservation(resource_ref, found=False)

    def health(self) -> DocHealth:
        try:
            self._client()
        except Exception as e:  # noqa: BLE001
            return DocHealth(False, _clean(e))
        return DocHealth(True, "ok")


def microsoft_docs_adapter(resolver: Any, *, credential_ref: str = "microsoft:token",
                           client_factory: Optional[Callable[[str], MicrosoftGraphClient]] = None
                           ) -> MicrosoftWorkbookDocsAdapter:
    """Build a :class:`MicrosoftWorkbookDocsAdapter` bound to ``resolver`` and the conventional
    ``microsoft:token`` credential ref (parity with ``live.PROVIDER_TOKEN_ENV``)."""
    return MicrosoftWorkbookDocsAdapter(
        resolver=resolver, credential_ref=credential_ref,
        client_factory=client_factory or _default_client_factory)
