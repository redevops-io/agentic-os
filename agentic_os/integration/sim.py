"""Provider simulators for the fast qualification tier: a message provider and a Twenty-shaped CRM over one SQLite file.

SIMULATORS, not services. Nothing here is a provider's real behaviour beyond what the tests below it state, and an item that only ran
against these is **fixture-tested**, never real-service-tested. They exist so the guard, the outbox and the workflow can be driven
across threads, processes and kills with a provider whose state outlives any one process and can be inspected afterwards.

* ``SimBackend``  state (messages sent, billing, people, opportunities, credentials, faults) in one SQLite file, so two processes see
  the same provider. A fault is armed in the file and consumed atomically by whichever call meets it first.
* ``handle_http`` the same backend behind a Twenty-shaped REST surface (``/rest/people``, ``/rest/opportunities``) and a message
  endpoint (``/v1/messages``), as a pure function of the request; ``serve`` puts it on a loopback socket for the demo.
* faults: ``timeout_after_accept`` (the provider did the work, the caller sees a timeout: an AMBIGUOUS outcome), ``timeout_before_accept``
  (the request never reached it), ``reject`` (a definite 4xx), ``server_error_after_accept`` (a 5xx after the work was done), ``rate_limited``
  (target ``crm_http``: the REST surface answers 429 with ``Retry-After`` before it processes the request).

Real-service tier (2026-11-30): the REST surface mirrors what a real Twenty v2.54.0 was observed to do, where the first version of this simulator differed
(``docs/integrations/REAL_SERVICE_TIER.md``): an unknown field is a 400, the opportunity stage vocabulary is Twenty's, a person's e-mail is unique ignoring case
(400 "duplicate entry"), ``eq`` filters compare exactly and ``ilike`` ignores case, a missing record is 404 "Record not found", a collection answers
``totalCount`` and ``pageInfo``, one record is ``data.opportunity``, an unknown key is 401 "Token invalid." and a request with none is 403.

Identifiers are synthetic (``example.invalid`` and the 555-01xx telephone block).
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from ._sqlite import SqliteFile

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
  id TEXT PRIMARY KEY, token TEXT NOT NULL, recipient TEXT NOT NULL, channel TEXT NOT NULL, text TEXT NOT NULL, credential TEXT NOT NULL,
  billed_minor INTEGER NOT NULL DEFAULT 0, accepted_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS messages_token ON messages(token);
CREATE TABLE IF NOT EXISTS people(
  id TEXT PRIMARY KEY, email TEXT NOT NULL, first TEXT NOT NULL DEFAULT '', last TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '', token TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS people_email ON people(email);
CREATE TABLE IF NOT EXISTS opportunities(
  id TEXT PRIMARY KEY, person_id TEXT NOT NULL, name TEXT NOT NULL, stage TEXT NOT NULL, token TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS stage_changes(seq INTEGER PRIMARY KEY AUTOINCREMENT, opportunity_id TEXT NOT NULL, stage TEXT NOT NULL, token TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS credentials(secret TEXT PRIMARY KEY, label TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS faults(target TEXT PRIMARY KEY, mode TEXT NOT NULL, remaining INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(seq INTEGER PRIMARY KEY AUTOINCREMENT, target TEXT NOT NULL, token TEXT NOT NULL, outcome TEXT NOT NULL, at REAL NOT NULL);
"""

FAULTS = ("timeout_after_accept", "timeout_before_accept", "reject", "server_error_after_accept", "rate_limited")

#: Twenty v2.54.0 stock objects (observed): the fields a create accepts, and the opportunity stage values
TWENTY_PERSON_FIELDS = {"name", "emails", "phones", "jobTitle", "companyId", "city", "linkedinLink", "xLink", "avatarUrl", "position"}
TWENTY_OPP_FIELDS = {"name", "amount", "closeDate", "stage", "pointOfContactId", "companyId", "position"}
TWENTY_STAGE_VALUES = ("NEW", "SCREENING", "MEETING", "PROPOSAL", "CUSTOMER")


class SimTimeout(TimeoutError):
    """The simulated provider did not answer in time. ``accepted`` says whether it did the work anyway (the caller is NOT told)."""


class SimRejected(Exception):
    """The simulated provider refused the request: a definite answer, nothing was done."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


class SimServerError(Exception):
    """A 5xx. Whether the work was done is not stated by the answer."""


class SimBackend:
    def __init__(self, path: str, *, clock=time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _SCHEMA, what="provider simulator")

    def close(self) -> None:
        self._db.close()

    # ── credentials and faults ───────────────────────────────────────────────────────────────────────
    def add_credential(self, secret: str, label: str = "") -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO credentials(secret,label,revoked) VALUES(?,?,0)", (secret, label))

    def revoke_credential(self, secret: str) -> None:
        with self._db.tx() as c:
            c.execute("UPDATE credentials SET revoked=1 WHERE secret=?", (secret,))

    def _authorize(self, c, secret: str) -> None:
        r = c.execute("SELECT revoked FROM credentials WHERE secret=?", (secret,)).fetchone()
        if r is None or r["revoked"]:
            raise SimRejected(401, "invalid or revoked credential")

    def arm_fault(self, target: str, mode: str, count: int = 1) -> None:
        if mode not in FAULTS:
            raise ValueError(mode)
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO faults(target,mode,remaining) VALUES(?,?,?)", (target, mode, count))

    def clear_faults(self) -> None:
        with self._db.tx() as c:
            c.execute("DELETE FROM faults")

    def _take_fault(self, c, target: str) -> str:
        r = c.execute("SELECT mode, remaining FROM faults WHERE target=?", (target,)).fetchone()
        if r is None or r["remaining"] <= 0:
            return ""
        c.execute("UPDATE faults SET remaining=remaining-1 WHERE target=?", (target,))
        return r["mode"]

    def _attempt(self, c, target: str, token: str, outcome: str) -> None:
        c.execute("INSERT INTO attempts(target,token,outcome,at) VALUES(?,?,?,?)", (target, token, outcome, self.clock()))

    # ── the message provider ─────────────────────────────────────────────────────────────────────────
    def accept_message(self, *, credential: str, token: str, recipient: str, channel: str, text: str, billed_minor: int = 0,
                       dedup: bool = False) -> Dict[str, Any]:
        """One delivery. With ``dedup`` (a provider that honours an idempotency token, as Stripe does) a repeated token returns the first message.
        An armed fault is consumed and recorded even when it makes the call fail (the failure is raised after the transaction commits)."""
        fault, exc, out = "", None, None
        with self._db.tx() as c:
            try:
                self._authorize(c, credential)
            except SimRejected as e:
                exc = e
            if exc is None:
                fault = self._take_fault(c, "messages")
                if fault == "timeout_before_accept":
                    self._attempt(c, "messages", token, "timeout_before_accept")
                    exc = SimTimeout("read timed out before the provider took the request")
                elif fault == "reject":
                    self._attempt(c, "messages", token, "rejected")
                    exc = SimRejected(422, "recipient refused")
            if exc is None:
                r = c.execute("SELECT id FROM messages WHERE token=?", (token,)).fetchone() if dedup else None
                if r is not None:
                    self._attempt(c, "messages", token, "deduplicated")
                    out = {"id": r["id"], "deduplicated": True}
                else:
                    mid = "msg_" + uuid.uuid4().hex[:16]
                    c.execute("INSERT INTO messages(id,token,recipient,channel,text,credential,billed_minor,accepted_at) VALUES(?,?,?,?,?,?,?,?)",
                              (mid, token, recipient, channel, text, credential, int(billed_minor), self.clock()))
                    self._attempt(c, "messages", token, "accepted")
                    out = {"id": mid, "deduplicated": False}
        if exc is not None:
            raise exc
        if fault == "timeout_after_accept":
            raise SimTimeout("read timed out after the provider accepted the request")
        if fault == "server_error_after_accept":
            raise SimServerError("502 after the work was done")
        return out

    def find_message(self, token: str) -> Optional[Dict[str, Any]]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM messages WHERE token=? ORDER BY accepted_at LIMIT 1", (token,)).fetchone()
        return dict(r) if r else None

    def messages(self) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM messages ORDER BY accepted_at, id")]

    def billed_total(self) -> int:
        with self._db.tx() as c:
            return int(c.execute("SELECT COALESCE(SUM(billed_minor),0) AS n FROM messages").fetchone()["n"])

    def attempts(self, target: str = "") -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            q, a = ("SELECT * FROM attempts WHERE target=? ORDER BY seq", (target,)) if target else ("SELECT * FROM attempts ORDER BY seq", ())
            return [dict(r) for r in c.execute(q, a)]

    # ── the Twenty-shaped CRM ────────────────────────────────────────────────────────────────────────
    def people_by_email(self, email: str) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [self._person(r) for r in c.execute("SELECT * FROM people WHERE lower(email)=lower(?) ORDER BY created", (email,))]

    @staticmethod
    def _person(r) -> Dict[str, Any]:
        return {"id": r["id"], "name": {"firstName": r["first"], "lastName": r["last"]}, "emails": {"primaryEmail": r["email"]},
                "phones": {"primaryPhoneNumber": r["phone"]}, "source": r["source"], "createdAt": r["created"]}

    @staticmethod
    def _opp(r) -> Dict[str, Any]:
        return {"id": r["id"], "name": r["name"], "stage": r["stage"], "pointOfContactId": r["person_id"], "createdAt": r["created"], "updatedAt": r["updated"]}

    def people(self) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [self._person(r) for r in c.execute("SELECT * FROM people ORDER BY created, id")]

    def opportunities(self) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [self._opp(r) for r in c.execute("SELECT * FROM opportunities ORDER BY created, id")]

    def _crm_fault(self, c, token: str):
        """``(fault, exception-to-raise-after-commit)``."""
        fault = self._take_fault(c, "crm")
        if fault == "timeout_before_accept":
            self._attempt(c, "crm", token, "timeout_before_accept")
            return fault, SimTimeout("read timed out before the CRM took the request")
        if fault == "reject":
            self._attempt(c, "crm", token, "rejected")
            return fault, SimRejected(422, "the CRM refused the record")
        return fault, None

    def _write(self, credential: str, token: str, body):
        """Run a CRM write: authorise, take a fault, do the work, all in one transaction; raise any failure after it commits."""
        exc, out, fault = None, None, ""
        with self._db.tx() as c:
            try:
                self._authorize(c, credential)
            except SimRejected as e:
                exc = e
            if exc is None:
                fault, exc = self._crm_fault(c, token)
            if exc is None:
                try:
                    out = body(c)
                except SimRejected as e:
                    exc = e
                else:
                    self._attempt(c, "crm", token, "accepted")
        if exc is not None:
            raise exc
        if fault == "timeout_after_accept":
            raise SimTimeout("read timed out after the CRM accepted the request")
        if fault == "server_error_after_accept":
            raise SimServerError("502 after the CRM did the work")
        return out

    def create_person(self, *, credential: str, token: str, first: str, last: str, email: str, phone: str = "", source: str = "") -> Dict[str, Any]:
        """A CRM does not dedup on its own: a repeated token creates a second person (the guard and the outbox are what prevent it)."""
        def body(c):
            pid = "per_" + uuid.uuid4().hex[:14]
            c.execute("INSERT INTO people(id,email,first,last,phone,source,token,created) VALUES(?,?,?,?,?,?,?,?)", (pid, email, first, last, phone, source, token, self.clock()))
            return {"id": pid}
        return self._write(credential, token, body)

    def create_opportunity(self, *, credential: str, token: str, person_id: str, name: str, stage: str) -> Dict[str, Any]:
        def body(c):
            oid = "opp_" + uuid.uuid4().hex[:14]
            now = self.clock()
            c.execute("INSERT INTO opportunities(id,person_id,name,stage,token,created,updated) VALUES(?,?,?,?,?,?,?)", (oid, person_id, name, stage, token, now, now))
            return {"id": oid}
        return self._write(credential, token, body)

    def set_stage(self, *, credential: str, token: str, opportunity_id: str, stage: str) -> Dict[str, Any]:
        def body(c):
            if c.execute("SELECT 1 FROM opportunities WHERE id=?", (opportunity_id,)).fetchone() is None:
                raise SimRejected(404, "no such opportunity")
            c.execute("UPDATE opportunities SET stage=?, updated=? WHERE id=?", (stage, self.clock(), opportunity_id))
            c.execute("INSERT INTO stage_changes(opportunity_id,stage,token,at) VALUES(?,?,?,?)", (opportunity_id, stage, token, self.clock()))
            return {"id": opportunity_id, "stage": stage}
        return self._write(credential, token, body)

    def find_by_token(self, kind: str, token: str) -> Optional[Dict[str, Any]]:
        """What a reconcile asks: did a write carrying this token happen? (A provider that exposes no such lookup answers inconclusively.)"""
        table = {"person": "people", "opportunity": "opportunities"}.get(kind)
        with self._db.tx() as c:
            if kind == "stage":
                r = c.execute("SELECT * FROM stage_changes WHERE token=? LIMIT 1", (token,)).fetchone()
            else:
                r = c.execute(f"SELECT * FROM {table} WHERE token=? LIMIT 1", (token,)).fetchone() if table else None
        return dict(r) if r else None

    def snapshot(self) -> Dict[str, Any]:
        return {"messages": len(self.messages()), "billed_minor": self.billed_total(), "people": len(self.people()), "opportunities": self.opportunities(),
                "attempts": len(self.attempts())}


# ── the REST surface ─────────────────────────────────────────────────────────────────────────────────


def _twenty_error(status: int, message: str) -> Tuple[int, Dict[str, Any]]:
    name = {400: "BadRequestException", 404: "NotFoundException"}.get(status, "Error")
    return status, {"statusCode": status, "error": name, "messages": [message]}


def _page(rows: List[Dict[str, Any]], key: str, q: Mapping[str, str]) -> Tuple[int, Dict[str, Any]]:
    """A Twenty collection answer: ``data``, ``totalCount`` and a ``pageInfo`` whose cursor is the id of the last row of the page."""
    limit = min(int(q.get("limit", "60") or 60), 60)
    start = 0
    if q.get("starting_after"):
        ids = [r["id"] for r in rows]
        start = ids.index(q["starting_after"]) + 1 if q["starting_after"] in ids else len(rows)
    page = rows[start:start + limit]
    end = page[-1]["id"] if page else ""
    return 200, {"data": {key: page}, "totalCount": len(rows), "pageInfo": {"startCursor": page[0]["id"] if page else "", "endCursor": end,
                                                                           "hasNextPage": start + limit < len(rows), "hasPreviousPage": start > 0}}


def _filter_one(flt: str, field: str) -> Optional[Tuple[str, str]]:
    """``field[op]:value`` -> (op, value) when the filter is exactly that."""
    m = re.match(re.escape(field) + r"\[(eq|ilike)\]:(.*)$", flt)
    return (m.group(1), m.group(2)) if m else None


def handle_http(backend: SimBackend, method: str, target: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Dict[str, Any]]:
    """A Twenty-shaped REST API and a message endpoint, as a pure function of the request. Twenty's behaviour is that observed against a real v2.54.0."""
    u = urlparse(target)
    path, q = u.path.rstrip("/"), {k: v[-1] for k, v in parse_qs(u.query).items()}
    h = {k.lower(): v for k, v in headers.items()}
    cred = h.get("authorization", "").removeprefix("Bearer ").strip()
    token = h.get("idempotency-key", "")
    try:
        data = json.loads(body.decode() or "{}") if body else {}
    except ValueError:
        return 400, {"error": "bad json"}
    try:
        if path.startswith("/rest/"):
            if not cred:
                return 403, {"statusCode": 403, "messages": ["Missing authentication token"], "error": "FORBIDDEN"}
            with backend._db.tx() as c:                                         # the credential first, then the throttler: both ahead of the handler
                try:
                    backend._authorize(c, cred)
                except SimRejected:
                    return 401, {"statusCode": 401, "messages": ["Token invalid."], "error": "UNAUTHENTICATED"}
                if backend._take_fault(c, "crm_http") == "rate_limited":
                    backend._attempt(c, "crm", token, "rate_limited")
                    return 429, {"statusCode": 429, "error": "RATE_LIMITED", "messages": ["Rate limit exceeded for apiKey: 100 requests per 60s."], "retry_after": 1}
        if method == "GET" and path == "/rest/people":
            flt = _filter_one(q.get("filter", ""), "emails.primaryEmail")
            rows = backend.people_by_email(flt[1].strip("%")) if flt and flt[0] == "ilike" else backend.people()
            if flt and flt[0] == "eq":
                rows = [r for r in rows if r["emails"]["primaryEmail"] == flt[1]]               # eq is exact: Twenty compares case-sensitively
            return _page(rows, "people", q)
        if method == "POST" and path == "/rest/people":
            for k in data:
                if k not in TWENTY_PERSON_FIELDS:
                    return _twenty_error(400, f"Object person doesn't have any \"{k}\" field.")
            name, email = data.get("name") or {}, (data.get("emails") or {}).get("primaryEmail", "")
            if email and backend.people_by_email(email):                                        # unique ignoring case
                return _twenty_error(400, "A duplicate entry was detected: unique constraint person.IDX_UNIQUE_sim was violated")
            made = backend.create_person(credential=cred, token=token, first=name.get("firstName", ""), last=name.get("lastName", ""), email=email,
                                         phone=(data.get("phones") or {}).get("primaryPhoneNumber", ""), source="")
            return 201, {"data": {"createPerson": made}}
        if method == "GET" and path == "/rest/opportunities":
            rows = backend.opportunities()
            flt = _filter_one(q.get("filter", ""), "pointOfContactId")
            if flt:
                rows = [r for r in rows if r["pointOfContactId"] == flt[1]]
            return _page(rows, "opportunities", q)
        if method == "GET" and path.startswith("/rest/opportunities/"):
            one = [o for o in backend.opportunities() if o["id"] == path.rsplit("/", 1)[1]]
            return (200, {"data": {"opportunity": one[0]}}) if one else _twenty_error(404, "Record not found")
        if method == "POST" and path == "/rest/opportunities":
            for k in data:
                if k not in TWENTY_OPP_FIELDS:
                    return _twenty_error(400, f"Object opportunity doesn't have any \"{k}\" field.")
            stage = str(data.get("stage", "NEW"))
            if stage not in TWENTY_STAGE_VALUES:
                return _twenty_error(400, f'Invalid value "{stage}" for field "stage". Valid values are: ' + ", ".join(TWENTY_STAGE_VALUES))
            made = backend.create_opportunity(credential=cred, token=token, person_id=str(data.get("pointOfContactId", "")), name=str(data.get("name", "")), stage=stage)
            return 201, {"data": {"createOpportunity": made}}
        if method == "PATCH" and path.startswith("/rest/opportunities/"):
            stage = str(data.get("stage", ""))
            if stage not in TWENTY_STAGE_VALUES:
                return _twenty_error(400, f'Invalid value "{stage}" for field "stage". Valid values are: ' + ", ".join(TWENTY_STAGE_VALUES))
            made = backend.set_stage(credential=cred, token=token, opportunity_id=path.rsplit("/", 1)[1], stage=stage)
            return 200, {"data": {"updateOpportunity": made}}
        if method == "POST" and path == "/v1/messages":
            made = backend.accept_message(credential=cred, token=token or str(data.get("token", "")), recipient=str(data.get("to", "")), channel=str(data.get("channel", "")),
                                          text=str(data.get("text", "")), billed_minor=int(data.get("billed_minor", 0) or 0), dedup=bool(token))
            return 200, made
        if method == "GET" and path.startswith("/v1/messages/by-token/"):
            m = backend.find_message(path.rsplit("/", 1)[1])
            return (200, {"found": True, "id": m["id"]}) if m else (404, {"found": False})
        if method == "GET" and path == "/_sim/state":
            return 200, backend.snapshot()
    except SimRejected as e:
        if e.status == 404:
            return _twenty_error(404, "Record not found")
        return e.status, {"error": e.reason}
    except SimTimeout:
        return 504, {"error": "gateway timeout", "sim_timeout": True}
    except SimServerError:
        return 502, {"error": "bad gateway"}
    return 404, {"error": "not found"}


def serve(backend: SimBackend, host: str = "127.0.0.1", port: int = 0) -> Tuple[ThreadingHTTPServer, threading.Thread]:
    """The simulator on a loopback socket. ``port=0`` picks a free one (``server.server_address``). Loopback only."""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("the simulator listens on loopback only")

    class _H(BaseHTTPRequestHandler):
        def _do(self) -> None:
            n = int(self.headers.get("content-length", "0") or 0)
            status, out = handle_http(backend, self.command, self.path, dict(self.headers), self.rfile.read(n) if n else b"")
            raw = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            if status == 429:
                self.send_header("retry-after", str(out.get("retry_after", 1)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PATCH = _do

        def log_message(self, *a: Any) -> None:     # quiet
            pass

    srv = ThreadingHTTPServer((host, port), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t
