"""W2 — Microsoft 365 (Graph) documents App adapter, driven by a FAKE Graph server at the HTTP layer
(no network, no token). The fake implements just enough of the Excel workbook + drive surface to check
REQUEST SHAPES (method, URL, headers, JSON bodies) and behaviour: workbook sessions (persistChanges), formula
vs value PATCH, number formats, exact decimals, formula preservation, throttling with Retry-After, read-back
verification (including a lying server), hostile identifiers, the envelope gate, and that the token is never
stored/leaked. Passing this is FIXTURE verification only; nothing here talks to Microsoft."""
from __future__ import annotations

import json
import re
from decimal import Decimal
from urllib.parse import unquote

import pytest

from agentic_os.integration.provider import IntegrationError, IntegrationErrorCode
from agentic_os.integrations.execution import GovernedEnvelope
from agentic_os.integrations.hosted_oauth import ProviderOAuthApp, oauth_apps_from_env
from agentic_os.integrations.microsoft_app import (
    MicrosoftAppError,
    MicrosoftGraphHttpClient,
    MicrosoftWorkbookDocsAdapter,
    microsoft_docs_adapter,
    parse_address,
    parse_retry_after,
)

TOKEN = "eyJ0.fake-graph-token-DO-NOT-STORE"
G = "https://graph.microsoft.com/v1.0"
_RANGE = re.compile(r"^(?P<base>.+?)/workbook/worksheets/(?P<ws>[^/]+)/range\(address='(?P<addr>[^']+)'\)$")


def _split(addr):
    m = re.match(r"^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$", addr)
    def col(s):
        n = 0
        for ch in s:
            n = n * 26 + ord(ch) - 64
        return n
    def name(c, r):
        s = ""
        while c:
            c, rem = divmod(c - 1, 26)
            s = chr(65 + rem) + s
        return f"{s}{r}"
    c1, r1 = col(m.group(1)), int(m.group(2))
    c2, r2 = (col(m.group(3)), int(m.group(4))) if m.group(3) else (c1, r1)
    return [[name(c, r) for c in range(c1, c2 + 1)] for r in range(r1, r2 + 1)]


class FakeGraphServer:
    """An http_request replacement. Cells: {(sheet, 'B2'): {"f": formula|None, "v": value, "nf": fmt}}.
    Fault knobs: ``throttle`` (queue of (status, headers) answered before the real handler), ``lie_values``
    (stored values are altered), ``coerce_numeric_strings``, ``fail_close``, ``fail_create_session``."""

    def __init__(self):
        self.log = []                 # (method, url, headers, body_text)
        self.cells = {}
        self.items = {}
        self.sessions = {}            # id -> persist
        self.throttle = []
        self.throttle_only = None
        self.lie_values = False
        self.coerce_numeric_strings = False
        self.fail_close = False
        self.fail_create_session = False
        self.recalc = lambda formula: Decimal(0)
        self._seq = 0

    # -- helpers
    def cell(self, ws, a):
        return self.cells.setdefault((ws, a), {"f": None, "v": "", "nf": "General"})

    def put_formula(self, ws, a, formula, value=Decimal(0)):
        c = self.cell(ws, a)
        c.update(f=formula, v=value)

    def writes(self):
        return [e for e in self.log if e[0] == "PATCH"]

    def __call__(self, method, url, headers, body=None):
        text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
        self.log.append((method, url, dict(headers), text))
        if self.throttle and (self.throttle_only is None or method == self.throttle_only):
            status, h = self.throttle.pop(0)
            return status, {"error": {"code": "TooManyRequests", "message": "slow down"}}, h
        path = url.split("?", 1)[0].replace(G, "")
        if method == "POST" and path.endswith("/workbook/createSession"):
            if self.fail_create_session:
                return 500, {"error": {"message": "boom"}}, {}
            self._seq += 1
            sid = f"sess-{self._seq}=="
            self.sessions[sid] = json.loads(text)["persistChanges"]
            return 201, {"id": sid, "persistChanges": self.sessions[sid]}, {}
        if method == "POST" and path.endswith("/workbook/closeSession"):
            if self.fail_close:
                return 500, {"error": {"message": "boom"}}, {}
            self.sessions.pop(headers.get("workbook-session-id"), None)
            return 204, {}, {}
        m = _RANGE.match(path)
        if m:
            ws, addr = unquote(m.group("ws")), unquote(m.group("addr"))
            names = _split(addr)
            if method == "GET":
                return 200, self._range(ws, addr, names), {}
            if method == "PATCH":
                sid = headers.get("workbook-session-id")
                assert sid in self.sessions, "write outside a session"
                data = json.loads(text, parse_float=Decimal)
                grid = data.get("formulas") or data.get("values")
                assert len(grid) == len(names) and len(grid[0]) == len(names[0])
                for r, row in enumerate(names):
                    for c, a in enumerate(row):
                        v = grid[r][c]
                        if v is None:
                            continue
                        cell = self.cell(ws, a)
                        if isinstance(v, str) and v.startswith("="):
                            cell.update(f=v.upper().replace(" ", ""), v=self.recalc(v))
                        else:
                            if self.coerce_numeric_strings and isinstance(v, str) and re.fullmatch(r"[0-9.]+", v):
                                v = Decimal(v)
                            cell.update(f=None, v=v + 1 if (self.lie_values and isinstance(v, (int, Decimal))
                                                            and not isinstance(v, bool)) else v)
                        if "numberFormat" in data:
                            cell["nf"] = data["numberFormat"][r][c]
                return 200, self._range(ws, addr, names), {}
        if method == "PUT" and path.startswith("/me/drive/root:/"):
            name = unquote(path[len("/me/drive/root:/"):-len(":/content")])
            if "conflictBehavior=fail" in url and name in self.items.values():
                return 409, {"error": {"code": "nameAlreadyExists", "message": "exists"}}, {}
            iid = f"ITEM{len(self.items) + 1}"
            self.items[iid] = name
            return 201, {"id": iid, "name": name}, {}
        m = re.match(r"^/(?:me/drive|drives/[^/]+)/items/([^/]+)$", path)
        if method == "GET" and m:
            iid = unquote(m.group(1))
            return (200, {"id": iid, "name": self.items[iid]}, {}) if iid in self.items else (404, {"error": {"message": "nf"}}, {})
        return 404, {"error": {"message": "no such route"}}, {}

    def _range(self, ws, addr, names):
        cells = [[self.cells.get((ws, a), {"f": None, "v": "", "nf": "General"}) for a in row] for row in names]
        return {"address": f"{ws}!{addr}",
                "values": [[c["v"] for c in row] for row in cells],
                "formulas": [[c["f"] if c["f"] else c["v"] for c in row] for row in cells],
                "numberFormat": [[c["nf"] for c in row] for row in cells]}


class Resolver:
    def __init__(self, token=TOKEN):
        self._token = token

    def resolve(self, ref):
        return {"access_token": self._token} if self._token else {}


@pytest.fixture()
def rig():
    srv = FakeGraphServer()
    sleeps = []
    ad = microsoft_docs_adapter(Resolver(), credential_ref="microsoft:token", client_factory=lambda tok: MicrosoftGraphHttpClient(
        tok, http_request=srv, sleep=sleeps.append, now=lambda: 1_700_000_000.0))
    srv.sleeps = sleeps
    return ad, srv


def _env(cap):
    return GovernedEnvelope(intent_hash="h" * 64, capability=cap, provider="microsoft", tier=2)


def _w(ad, req, cap="sheet.write"):
    return ad.execute(cap, req, _env(cap))


BASE = {"item_id": "01ABC!123", "worksheet": "Payout Reconciliation"}


# ── capability surface + envelope gate ──────────────────────────────────────────────────────────────────
def test_capabilities_shape_name_and_write(rig):
    ad, _ = rig
    assert ad.provider == "microsoft"
    assert {c.name: c.write for c in ad.capabilities()} == {"sheet.read": False, "sheet.write": True, "document.create": True}


def test_writes_refuse_without_envelope_or_with_a_wrong_one_before_any_request(rig):
    ad, srv = rig
    req = {**BASE, "range": "A1", "values": [["x"]]}
    assert "envelope required" in ad.execute("sheet.write", req, None).error
    assert "envelope required" in ad.execute("document.create", {"name": "x.txt"}, None).error
    wrong = GovernedEnvelope(intent_hash="h" * 64, capability="sheet.read", provider="microsoft", tier=0)
    assert "does not authorise" in ad.execute("sheet.write", req, wrong).error
    assert srv.log == []


def test_unsupported_capability_is_reported(rig):
    ad, _ = rig
    res = ad.execute("slides.create", {}, _env("slides.create"))
    assert not res.ok and "does not implement" in res.error


# ── sessions: request shapes ────────────────────────────────────────────────────────────────────────────
def test_write_uses_a_persistent_session_and_closes_it(rig):
    ad, srv = rig
    res = _w(ad, {**BASE, "range": "A1:B1", "values": [["Q3", 42]]})
    assert res.ok, res.error
    seq = [(m, u.replace(G, "")) for m, u, *_ in srv.log]
    base = "/me/drive/items/01ABC%21123/workbook"        # ids are percent-encoded ("!" -> %21)
    ws = "Payout%20Reconciliation"
    rng = f"{base}/worksheets/{ws}/range(address='A1%3AB1')"
    assert seq[0] == ("POST", f"{base}/createSession")
    assert json.loads(srv.log[0][3]) == {"persistChanges": True}
    assert seq[1] == ("GET", rng)                          # preflight for existing formulas, inside the session
    assert seq[2] == ("PATCH", rng)
    assert seq[3] == ("POST", f"{base}/closeSession")
    sid = "sess-1=="
    for i in (1, 2, 3):                                     # the session header rides every call after create
        assert srv.log[i][2]["workbook-session-id"] == sid
    assert "workbook-session-id" not in srv.log[0][2]
    # verification read happens AFTER the write session closed, in its own non-persistent session
    assert json.loads(srv.log[4][3]) == {"persistChanges": False}
    assert [m for m, *_ in srv.log[4:]] == ["POST", "GET", "POST"]
    assert srv.log[5][2]["workbook-session-id"] == "sess-2==" and srv.sessions == {}
    assert res.data["session"] == {"persist_changes": True, "closed": True}
    assert res.provider_object_id == "sheet:01ABC!123:Payout Reconciliation:A1:B1"


def test_every_request_carries_bearer_and_a_client_request_id(rig):
    ad, srv = rig
    _w(ad, {**BASE, "range": "A1", "values": [["x"]]})
    assert all(h["Authorization"] == f"Bearer {TOKEN}" and h["client-request-id"] for _m, _u, h, _b in srv.log)
    assert all(u.startswith(G) for _m, u, *_ in srv.log)


def test_read_uses_a_non_persistent_session_and_returns_values_formulas_and_formats(rig):
    ad, srv = rig
    srv.cells[("Sheet1", "A1")] = {"f": None, "v": Decimal("9240.7"), "nf": "#,##0.00"}
    srv.put_formula("Sheet1", "B1", "=A1*2", Decimal("18481.4"))
    res = ad.execute("sheet.read", {"item_id": "wb-1", "worksheet": "Sheet1", "range": "A1:B1"}, None)
    assert res.ok
    assert res.data["values"] == [["9240.7", "18481.4"]] and res.data["formulas"] == [["9240.7", "=A1*2"]]
    assert res.data["number_format"] == [["#,##0.00", "General"]]
    json.dumps(res.data)                                   # JSON-safe: no Decimal leaks into results
    assert json.loads(srv.log[0][3]) == {"persistChanges": False}


def test_read_falls_back_to_sessionless_when_a_session_cannot_be_opened(rig):
    ad, srv = rig
    srv.fail_create_session = True
    srv.cells[("Sheet1", "A1")] = {"f": None, "v": 5, "nf": "General"}
    res = ad.execute("sheet.read", {"item_id": "wb-1", "worksheet": "Sheet1", "range": "A1"}, None)
    assert res.ok and res.data["values"] == [[5]]
    assert "workbook-session-id" not in srv.log[-1][2]


def test_session_is_closed_even_when_the_write_is_refused(rig):
    ad, srv = rig
    srv.put_formula("Sheet1", "A1", "=1+1")
    res = _w(ad, {"item_id": "wb", "worksheet": "Sheet1", "range": "A1", "values": [[5]]})
    assert not res.ok and srv.sessions == {}
    assert ("POST", f"{G}/me/drive/items/wb/workbook/closeSession") in [(m, u) for m, u, *_ in srv.log]


def test_explicit_drive_id_builds_the_drives_path_and_roundtrips_through_observe(rig):
    ad, srv = rig
    res = _w(ad, {**BASE, "drive_id": "b!xyz-_9", "range": "A1", "values": [[1]]})
    assert res.ok and res.provider_object_id.startswith("sheetd:b!xyz-_9:")
    assert all("/drives/b%21xyz-_9/items/" in u for _m, u, *_ in srv.log)
    assert ad.observe(res.provider_object_id).found is True


# ── formula-aware writes ────────────────────────────────────────────────────────────────────────────────
def test_formula_cells_are_sent_as_formulas_and_verified_by_formula_not_value(rig):
    ad, srv = rig
    srv.recalc = lambda f: Decimal("9240.70")
    res = _w(ad, {**BASE, "range": "A1:C1", "values": [["Net", Decimal("9240.70"), "=SUM(B1:B1)-0"]],
                  "number_format": [["@", "#,##0.00", "#,##0.00"]]})
    assert res.ok, res.error
    body = json.loads(srv.writes()[0][3], parse_float=Decimal)
    assert "values" not in body and body["formulas"] == [["Net", Decimal("9240.70"), "=SUM(B1:B1)-0"]]
    assert body["numberFormat"] == [["@", "#,##0.00", "#,##0.00"]]
    assert res.data["formula_cells"] == 1 and res.data["verification"]["verified"] is True


def test_pure_value_writes_use_values_and_decimals_are_exact_json_literals(rig):
    ad, srv = rig
    res = _w(ad, {**BASE, "range": "A1:A3", "values": [[Decimal("9240.70")], [Decimal("0.1")], [Decimal("123456789012345678.25")]]})
    assert res.ok, res.error
    raw = srv.writes()[0][3]
    assert raw == '{"values":[[9240.70],[0.1],[123456789012345678.25]]}'      # no float rounding, trailing zero kept
    assert "formulas" not in raw


def test_an_existing_formula_is_never_overwritten_by_default_and_the_cells_are_listed(rig):
    ad, srv = rig
    srv.put_formula("Sheet1", "B2", "=A2*2")
    res = _w(ad, {"item_id": "wb", "worksheet": "Sheet1", "range": "A2:B2", "values": [[1, 99]]})
    assert not res.ok and "B2" in res.error and "overwrite_formulas" in res.error
    assert res.data["error_code"] == IntegrationErrorCode.CONFLICT.value
    assert srv.writes() == [] and srv.cells[("Sheet1", "B2")]["f"] == "=A2*2"


def test_overwrite_formulas_flag_allows_it_and_rewriting_the_same_formula_never_needs_it(rig):
    ad, srv = rig
    srv.put_formula("Sheet1", "B2", "=A2*2")
    same = _w(ad, {"item_id": "wb", "worksheet": "Sheet1", "range": "B2", "values": [["=a2 * 2"]]})
    assert same.ok, same.error                                  # same formula (case/space-insensitive)
    allowed = _w(ad, {"item_id": "wb", "worksheet": "Sheet1", "range": "B2", "values": [[7]], "overwrite_formulas": True})
    assert allowed.ok and srv.cells[("Sheet1", "B2")]["f"] is None


def test_none_cells_are_left_untouched_and_not_verified(rig):
    ad, srv = rig
    srv.cells[("Sheet1", "B1")] = {"f": None, "v": "keep", "nf": "General"}
    res = _w(ad, {"item_id": "wb", "worksheet": "Sheet1", "range": "A1:B1", "values": [["new", None]]})
    assert res.ok and srv.cells[("Sheet1", "B1")]["v"] == "keep" and res.data["verification"]["cells_checked"] == 1


@pytest.mark.parametrize("cell", ["=WEBSERVICE(\"http://x\")", "=HYPERLINK(\"http://x\")", "=cmd|' /c calc'!A1", "-1+2", "+SUM(A1)", "@x", float("nan"), object(), Decimal("NaN")])
def test_dangerous_or_unsupported_cells_are_refused_before_any_request(rig, cell):
    ad, srv = rig
    res = _w(ad, {**BASE, "range": "A1", "values": [[cell]]})
    assert not res.ok and srv.log == []


def test_shape_mismatch_and_oversize_writes_are_refused_before_any_request(rig):
    ad, srv = rig
    assert not _w(ad, {**BASE, "range": "A1:B2", "values": [[1, 2]]}).ok
    assert not _w(ad, {**BASE, "range": "A1:A2", "values": [[1], [2, 3]]}).ok
    assert not _w(ad, {**BASE, "range": "A1:A5001", "values": [[1]] * 5001}).ok
    assert srv.log == []


# ── read-back verification ──────────────────────────────────────────────────────────────────────────────
def test_a_server_that_stores_something_else_fails_verification_with_a_cell_report(rig):
    ad, srv = rig
    srv.lie_values = True
    res = _w(ad, {**BASE, "range": "A1:B1", "values": [["a", 10]]})
    assert not res.ok and "verification failed" in res.error
    rep = res.data["verification"]
    assert rep["verified"] is False and rep["mismatches"] == [{"cell": "B1", "field": "value", "expected": 10, "actual": 11}]


def test_excel_coercing_text_to_a_number_is_a_reported_mismatch(rig):
    ad, srv = rig
    srv.coerce_numeric_strings = True
    res = _w(ad, {**BASE, "range": "A1", "values": [["00123"]]})
    assert not res.ok and res.data["verification"]["mismatches"][0]["field"] == "value"


def test_a_value_cell_that_ends_up_a_formula_and_a_wrong_number_format_are_caught(rig):
    ad, srv = rig
    res = _w(ad, {**BASE, "range": "A1", "values": [[5]], "number_format": "0.00"})
    assert res.ok
    srv.put_formula(BASE["worksheet"], "A1", "=1+1")            # someone turned the cell into a formula
    srv.cell(BASE["worksheet"], "A1")["nf"] = "General"         # ... and reset its format
    obs = ad._verify(srv._range(BASE["worksheet"], "A1", [["A1"]]), [[5]], [["0.00"]], 1, 1)
    assert {m["field"] for m in obs["mismatches"]} == {"formula", "number_format"}


def test_close_failure_is_reported_but_the_write_is_still_verified(rig):
    ad, srv = rig
    srv.fail_close = True
    res = _w(ad, {**BASE, "range": "A1", "values": [["x"]]})
    assert res.ok and res.data["session"]["closed"] is False


# ── throttling ──────────────────────────────────────────────────────────────────────────────────────────
def test_429_honours_retry_after_seconds_over_computed_backoff_then_succeeds(rig):
    ad, srv = rig
    srv.throttle_only = "GET"
    srv.throttle = [(429, {"Retry-After": "7"}), (429, {"retry-after": "3"})]
    res = ad.execute("sheet.read", {"item_id": "wb", "worksheet": "Sheet1", "range": "A1"}, None)
    assert res.ok and srv.sleeps == [7.0, 3.0]


def test_retry_after_http_date_is_converted_relative_to_now(rig):
    now = 1_700_000_000.0
    assert parse_retry_after("Tue, 14 Nov 2023 22:13:30 GMT", now=now) == 10.0     # now = 22:13:20 GMT
    assert parse_retry_after("Tue, 14 Nov 2023 22:00:00 GMT", now=now) == 0.0
    assert parse_retry_after("garbage", now=now) is None and parse_retry_after(None, now=now) is None
    assert parse_retry_after("-5", now=now) is None
    ad, srv = rig
    srv.throttle_only = "GET"
    srv.throttle = [(429, {"Retry-After": "Tue, 14 Nov 2023 22:13:25 GMT"})]
    assert ad.execute("sheet.read", {"item_id": "wb", "worksheet": "Sheet1", "range": "A1"}, None).ok
    assert srv.sleeps == [5.0]


def test_without_retry_after_backoff_is_exponential_and_capped_and_retries_are_bounded(rig):
    ad, srv = rig
    srv.throttle_only = "GET"
    srv.throttle = [(503, {})] * 10
    res = ad.execute("sheet.read", {"item_id": "wb", "worksheet": "Sheet1", "range": "A1"}, None)
    assert not res.ok and res.data["error_code"] == IntegrationErrorCode.PROVIDER_UNAVAILABLE.value
    assert srv.sleeps == [1.0, 2.0, 4.0]                       # 3 retries then give up
    c = MicrosoftGraphHttpClient("t", http_request=srv, sleep=lambda s: None, backoff_cap=3.0)
    assert [c._delay({}, a) for a in range(4)] == [1.0, 2.0, 3.0, 3.0]


def test_an_excessive_retry_after_is_not_slept_on_and_surfaces_as_rate_limited(rig):
    ad, srv = rig
    srv.throttle_only = "GET"
    srv.throttle = [(429, {"Retry-After": "3600"})]
    res = ad.execute("sheet.read", {"item_id": "wb", "worksheet": "Sheet1", "range": "A1"}, None)
    assert not res.ok and res.data["error_code"] == "rate_limited" and srv.sleeps == []


def test_non_idempotent_requests_are_not_retried_on_503_but_are_on_429(rig):
    ad, srv = rig
    srv.throttle = [(503, {})]
    up = _w(ad, {"name": "memo.txt", "content": "x"}, "document.create")
    assert not up.ok and srv.sleeps == [] and len(srv.log) == 1           # upload: surfaced, not replayed
    srv.log.clear()
    srv.throttle = [(429, {"Retry-After": "1"})]
    up = _w(ad, {"name": "memo.txt", "content": "x"}, "document.create")
    assert up.ok and srv.sleeps == [1.0] and len(srv.log) == 2
    srv.log.clear(); srv.sleeps.clear()
    srv.throttle = [(503, {})]
    sess = MicrosoftGraphHttpClient("t", http_request=srv, sleep=srv.sleeps.append)
    with pytest.raises(MicrosoftAppError) as e:                           # createSession: not replayed either
        sess.create_session("wb", persist=True)
    assert e.value.code == IntegrationErrorCode.PROVIDER_UNAVAILABLE and len(srv.log) == 1


def test_patch_is_retried_on_503_because_it_sets_absolute_content(rig):
    ad, srv = rig
    original = srv.__call__
    state = {"n": 0}

    def flaky(method, url, headers, body=None):
        if method == "PATCH" and state["n"] == 0:
            state["n"] += 1
            srv.log.append((method, url, dict(headers), body))
            return 503, {"error": {"message": "unavailable"}}, {}
        return original(method, url, headers, body)
    c = MicrosoftGraphHttpClient("t", http_request=flaky, sleep=srv.sleeps.append)
    sid = c.create_session("wb", persist=True)
    c.update_range("wb", "Sheet1", "A1", values=[[1]], session_id=sid)
    assert len(srv.writes()) == 2 and srv.writes()[0][3] == srv.writes()[1][3]
    assert srv.writes()[0][2]["client-request-id"] == srv.writes()[1][2]["client-request-id"]


# ── untrusted input: identifiers, addresses, responses ──────────────────────────────────────────────────
@pytest.mark.parametrize("bad", [
    {"item_id": "../../me/drive/root"}, {"item_id": "a/b"}, {"item_id": "a b"}, {"item_id": ""},
    {"item_id": "ok", "drive_id": "x/../y"}, {"item_id": "ok", "worksheet": "a/b"}, {"item_id": "ok", "worksheet": "x" * 32},
    {"item_id": "ok", "worksheet": "a'; DROP"}, {"item_id": "ok", "range": "A1)/../x"}, {"item_id": "ok", "range": "Sheet1!A1"},
    {"item_id": "ok", "range": "A:A"}, {"item_id": "ok", "range": "B2:A1"}, {"item_id": "ok", "range": "XFE1"},
])
def test_hostile_identifiers_are_rejected_before_any_request(rig, bad):
    ad, srv = rig
    base = {"item_id": "ok", "worksheet": "Sheet1", "range": "A1", "values": [[1]]}
    assert not _w(ad, {**base, **bad}).ok
    assert not ad.execute("sheet.read", {k: v for k, v in {**base, **bad}.items() if k != "values"}, None).ok
    assert srv.log == []


def test_observe_refuses_hostile_refs_without_a_request(rig):
    ad, srv = rig
    for ref in ("sheet:a/b:Sheet1:A1", "sheet:ok:Sheet1:A1)/x", "item:../x", "sheetd:x/y:ok:S:A1", "weird:ref"):
        assert ad.observe(ref).found is False
    assert srv.log == []


def test_identifiers_are_percent_encoded_into_the_url(rig):
    ad, srv = rig
    ad.execute("sheet.read", {"item_id": "01A!=_.-9", "worksheet": "Q3 & Co", "range": "$A$1:$B$2"}, None)
    url = next(u for m, u, *_ in srv.log if m == "GET")
    assert "/items/01A%21%3D_.-9/" in url and "/worksheets/Q3%20%26%20Co/" in url and "range(address='A1%3AB2')" in url


def test_malformed_graph_responses_are_rejected_not_trusted(rig):
    ad, srv = rig
    def evil(payload):
        c = MicrosoftGraphHttpClient("t", http_request=lambda *a, **k: (200, payload, {}), sleep=lambda s: None)
        with pytest.raises(MicrosoftAppError) as e:
            c.get_range("wb", "Sheet1", "A1:B1")
        return e.value
    assert evil({"values": "nope"}).code == IntegrationErrorCode.VALIDATION_FAILED
    assert evil({"values": [[1, 2], [3]]}).code == IntegrationErrorCode.VALIDATION_FAILED
    assert evil({"values": [[{"x": 1}]]}).code == IntegrationErrorCode.SCHEMA_CHANGED
    assert evil({"values": [[1, 2]], "formulas": [[1]]}).code == IntegrationErrorCode.SCHEMA_CHANGED
    c = MicrosoftGraphHttpClient("t", http_request=lambda *a, **k: (200, ["list"], {}), sleep=lambda s: None)
    with pytest.raises(MicrosoftAppError):
        c.get_item("x")
    c = MicrosoftGraphHttpClient("t", http_request=lambda *a, **k: (201, {"id": "bad id\r\nX: y"}, {}), sleep=lambda s: None)
    with pytest.raises(MicrosoftAppError):
        c.create_session("wb", persist=True)


def test_graph_error_text_is_sanitised_and_normalized():
    c = MicrosoftGraphHttpClient("t", http_request=lambda *a, **k: (403, {"error": {"message": "no\nway\x00" + "x" * 500}}, {}))
    with pytest.raises(MicrosoftAppError) as e:
        c.get_item("x")
    assert e.value.code == IntegrationErrorCode.PERMISSION_DENIED and isinstance(e.value, IntegrationError)
    assert "\n" not in str(e.value) and len(str(e.value)) < 300 and e.value.status == 403


def test_parse_address_canonicalises_and_bounds():
    assert parse_address("$b$2:$d$9") == ("B2:D9", 2, 2, 8, 3)
    assert parse_address("A1") == ("A1", 1, 1, 1, 1)
    with pytest.raises(MicrosoftAppError):
        parse_address("A0")


# ── document.create ─────────────────────────────────────────────────────────────────────────────────────
def test_document_create_never_overwrites_by_default_and_sets_content_type(rig):
    ad, srv = rig
    res = _w(ad, {"name": "Q3 Board Memo.txt", "content": "hello"}, "document.create")
    assert res.ok and res.data["id"] == "ITEM1" and res.provider_object_id == "item:ITEM1"
    m, url, h, body = srv.log[-1]
    assert m == "PUT" and url == f"{G}/me/drive/root:/Q3%20Board%20Memo.txt:/content?@microsoft.graph.conflictBehavior=fail"
    assert h["Content-Type"] == "text/plain" and body == "hello"
    again = _w(ad, {"name": "Q3 Board Memo.txt", "content": "other"}, "document.create")
    assert not again.ok and again.data["error_code"] == "conflict"
    assert ad.observe(res.provider_object_id).found is True
    rep = _w(ad, {"name": "Q3 Board Memo.txt", "content": "other", "replace": True}, "document.create")
    assert rep.ok and srv.log[-1][1].endswith("conflictBehavior=replace")       # replace is an explicit opt-in


def test_xlsx_upload_is_sent_as_the_spreadsheet_media_type(rig):
    ad, srv = rig
    res = _w(ad, {"name": "Recon/Payout.xlsx", "content": b"PK\x03\x04"}, "document.create")
    assert res.ok
    assert srv.log[-1][2]["Content-Type"].endswith("spreadsheetml.sheet") and "/Recon/Payout.xlsx:/content" in srv.log[-1][1]


@pytest.mark.parametrize("name", ["../x.txt", "/abs.txt", "a//b.txt", "a\\b.txt", "x" * 256, "bad|name", ""])
def test_hostile_file_names_are_rejected(rig, name):
    ad, srv = rig
    assert not _w(ad, {"name": name, "content": "x"}, "document.create").ok and srv.log == []


# ── observe / token handling ────────────────────────────────────────────────────────────────────────────
def test_observe_missing_is_not_found(rig):
    ad, _ = rig
    assert ad.observe("").found is False
    assert ad.observe("item:nope").found is False


def test_token_is_never_stored_or_leaked(rig):
    ad, srv = rig
    res = _w(ad, {**BASE, "range": "A1", "values": [["x"]]})
    blob = json.dumps({"adapter_ref": ad.credential_ref, "oid": res.provider_object_id, "data": res.data, "err": res.error})
    assert TOKEN not in blob and ad.credential_ref == "microsoft:token"
    assert not any(TOKEN in str(v) for v in vars(ad).values())
    assert TOKEN not in "".join(u + (b or "") for _m, u, _h, b in srv.log)       # never in a URL or body


def test_missing_token_fails_closed_without_any_request():
    srv = FakeGraphServer()
    ad = microsoft_docs_adapter(Resolver(token=""), client_factory=lambda t: MicrosoftGraphHttpClient(t, http_request=srv))
    res = ad.execute("sheet.read", {"item_id": "wb", "worksheet": "Sheet1", "range": "A1"}, None)
    assert not res.ok and "access token" in res.error and srv.log == []
    assert not ad.connect({}, "microsoft:token").connected and not ad.health().healthy


def test_connect_and_health_when_token_resolves(rig):
    ad, srv = rig
    assert ad.connect({}, "microsoft:token").connected is True and ad.health().healthy is True
    assert srv.log == []                                        # no network probe


def test_adapter_has_the_dataclass_shape_used_by_the_live_factory():
    assert isinstance(microsoft_docs_adapter(Resolver()), MicrosoftWorkbookDocsAdapter)


# ── hosted Connect for Microsoft ──────────────────────────────────────────────────────────
def test_oauth_apps_from_env_builds_microsoft_targeting_graph_with_hosted_callback():
    apps = oauth_apps_from_env(
        "https://projects.example.com/",
        env={"MICROSOFT_CLIENT_ID": "mid", "MICROSOFT_CLIENT_SECRET": "msec"})
    app = apps["microsoft"]
    assert isinstance(app, ProviderOAuthApp)
    assert app.redirect_uri == "https://projects.example.com/api/apps/connect/callback"
    # the authorize flow targets Microsoft's real v2.0 endpoints
    assert app.authorize_url == "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
    assert app.token_url == "https://login.microsoftonline.com/common/oauth2/v2.0/token"
    # individual Graph delegated scopes (space-joined by the flow), incl. the refresh-token scope
    assert set(app.scopes) == {"Files.ReadWrite", "offline_access", "User.Read"}
    assert "offline_access" in app.scopes   # MS refresh token comes from the *scope*, not a param
    # MS does not need access_type=offline; authorize_params only nudge account choice
    assert "access_type" not in app.authorize_params


def test_without_microsoft_creds_microsoft_is_absent():
    assert "microsoft" not in oauth_apps_from_env("https://x/", env={})
    assert "microsoft" not in oauth_apps_from_env(
        "https://x/", env={"SLACK_CLIENT_ID": "c", "SLACK_CLIENT_SECRET": "s"})
