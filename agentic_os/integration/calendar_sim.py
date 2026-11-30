"""A calendar provider SIMULATOR for the fast qualification tier: one SQLite file that speaks the REST shapes of Google Calendar and of Microsoft Graph
calendars, and emits their change notifications the way each documents them. Nothing here is a provider's real behaviour beyond what the tests below it state;
an item that only ran against it is **fixture-tested**, never real-service-tested.

What is modelled, and what is not (every shape below was written from the providers' public documentation as remembered on 2026-11-30; **none was checked
against a live account**, and the pages for the notification lifetimes were not read, see ``docs/integrations/W4.md`` for the list of unverified details):

* state: calendars hold events (id, start, end, status, transparency, etag, a monotonic ``created`` stamp, private extended properties, a client transaction id,
  who made it). Two kinds of writer: the *API* (a credential from the table) and the *owner* (``owner_books``: the person using their own calendar app, which
  needs no credential and bypasses everything this product does). That second writer is what makes "no double booking" a real question.
* Google shapes: ``POST /calendar/v3/freeBusy``; ``events`` list (``timeMin``, ``timeMax``, ``privateExtendedProperty``), insert with a client-chosen ``id`` (a
  second insert of the same id is ``409 duplicate``), patch and delete with ``If-Match`` (``412``), a second delete is ``410``; ``sendUpdates=none`` is honoured
  and a call without it that would invite somebody is recorded (``invitations_sent``) so a test can show nothing was sent.
* Graph shapes: ``POST /v1.0/me/calendar/getSchedule``; ``calendarView``; event create with ``transactionId`` (a repeat returns the first event), patch and delete
  with ``If-Match``, a second delete is ``404 ErrorItemNotFound``; subscriptions with ``clientState`` and the **validation handshake**.
* notifications: a Google channel (``X-Goog-Channel-ID``, ``-Token``, ``-Resource-ID``, ``-Resource-State`` ``sync``/``exists``/``not_exists``,
  ``-Message-Number``, ``-Channel-Expiration``; empty body) and a Graph subscription (a ``validationToken`` POST the receiver must echo as ``text/plain`` before the
  subscription exists; then ``{"value": [{subscriptionId, clientState, changeType, resource, resourceData, ...}]}``; lifecycle notifications on a second URL).
* faults, as in ``sim.SimBackend``: ``timeout_after_accept`` (the provider did the work, the caller sees a timeout: an AMBIGUOUS outcome),
  ``timeout_before_accept``, ``reject``, ``server_error_after_accept``, ``throttled`` (429 with ``Retry-After``), on the targets ``write`` and ``read``.
* ``hooks``: a callable run at a named point (``before_insert``, ``after_insert``) OUTSIDE the transaction, so a test can book the same time "between the check
  and the create" as another writer would.

Identifiers are synthetic (``example.invalid``).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from ._sqlite import SqliteFile

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, calendar TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL, tz TEXT NOT NULL DEFAULT 'UTC',
  status TEXT NOT NULL DEFAULT 'confirmed', busy INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
  ext TEXT NOT NULL DEFAULT '{}', txn TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'api', deleted INTEGER NOT NULL DEFAULT 0, UNIQUE(calendar, id));
CREATE TABLE IF NOT EXISTS credentials(secret TEXT PRIMARY KEY, label TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS faults(target TEXT PRIMARY KEY, mode TEXT NOT NULL, remaining INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(seq INTEGER PRIMARY KEY AUTOINCREMENT, target TEXT NOT NULL, detail TEXT NOT NULL, outcome TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS channels(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, calendar TEXT NOT NULL, resource_id TEXT NOT NULL, secret TEXT NOT NULL, address TEXT NOT NULL, lifecycle_address TEXT NOT NULL DEFAULT '',
  expires REAL NOT NULL, msgno INTEGER NOT NULL DEFAULT 0, removed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS outbox(seq INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, event_id TEXT NOT NULL, change TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS invitations(seq INTEGER PRIMARY KEY AUTOINCREMENT, calendar TEXT NOT NULL, event_id TEXT NOT NULL, to_whom TEXT NOT NULL, at REAL NOT NULL);
"""

FAULTS = ("timeout_after_accept", "timeout_before_accept", "reject", "server_error_after_accept", "throttled")
GOOGLE_EVENT_ID = re.compile(r"^[a-v0-9]{5,1024}$")     # Google: base32hex characters, 5 to 1024 of them (documented; not re-checked against a live API)
PS_PUBLIC_STRINGS = "{00020329-0000-0000-C000-000000000046}"


class SimTimeout(TimeoutError):
    """The simulated provider did not answer in time (the caller is NOT told whether it did the work)."""


class SimRejected(Exception):
    def __init__(self, status: int, reason: str, code: str = "") -> None:
        super().__init__(reason)
        self.status, self.reason, self.code = status, reason, code or reason


class SimServerError(Exception):
    """A 5xx. Whether the work was done is not stated by the answer."""


class SimThrottled(Exception):
    def __init__(self, retry_after: int = 5) -> None:
        super().__init__("throttled")
        self.retry_after = retry_after


def _iso(ts: float, *, ms: bool = False) -> str:
    d = _dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S") + (f".{d.microsecond // 1000:03d}" if ms else "") + "Z"


def _parse(text: str, tz_hint: str = "UTC") -> float:
    t = str(text).strip()
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    d = _dt.datetime.fromisoformat(t)
    if d.tzinfo is None:                                           # a Graph dateTime has no offset: its zone is named beside it
        try:
            from zoneinfo import ZoneInfo   # noqa: PLC0415
            d = d.replace(tzinfo=ZoneInfo(tz_hint if tz_hint not in ("UTC", "") else "UTC"))
        except Exception:  # noqa: BLE001
            d = d.replace(tzinfo=_dt.timezone.utc)
    return d.timestamp()


class CalendarSim:
    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _SCHEMA, what="calendar simulator")
        self.hooks: Dict[str, Callable[..., None]] = {}

    def close(self) -> None:
        self._db.close()

    # ── credentials, faults, attempts ────────────────────────────────────────────────────────────────
    def add_credential(self, secret: str, label: str = "") -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO credentials(secret,label,revoked) VALUES(?,?,0)", (secret, label))

    def revoke_credential(self, secret: str) -> None:
        with self._db.tx() as c:
            c.execute("UPDATE credentials SET revoked=1 WHERE secret=?", (secret,))

    def _authorize(self, c, secret: str) -> None:
        r = c.execute("SELECT revoked FROM credentials WHERE secret=?", (secret,)).fetchone()
        if r is None or r["revoked"]:
            raise SimRejected(401, "invalid or revoked credential", "authError")

    def arm_fault(self, target: str, mode: str, count: int = 1) -> None:
        if mode not in FAULTS or target not in ("write", "read"):
            raise ValueError((target, mode))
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

    def _attempt(self, c, target: str, detail: str, outcome: str) -> None:
        c.execute("INSERT INTO attempts(target,detail,outcome,at) VALUES(?,?,?,?)", (target, detail[:200], outcome, self.clock()))

    def attempts(self, target: str = "") -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            q, a = ("SELECT * FROM attempts WHERE target=? ORDER BY seq", (target,)) if target else ("SELECT * FROM attempts ORDER BY seq", ())
            return [dict(r) for r in c.execute(q, a)]

    # ── rows ─────────────────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _row(r) -> Dict[str, Any]:
        d = dict(r)
        d["ext"] = json.loads(d["ext"] or "{}")
        d["etag"] = f'"{d["version"]}"'
        return d

    def events(self, calendar: str = "primary", *, include_deleted: bool = False) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            rows = c.execute("SELECT * FROM events WHERE calendar=? " + ("" if include_deleted else "AND deleted=0 ") + "ORDER BY start, seq", (calendar,)).fetchall()
        return [self._row(r) for r in rows]

    def event(self, calendar: str, event_id: str) -> Optional[Dict[str, Any]]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM events WHERE calendar=? AND id=?", (calendar, event_id)).fetchone()
        return self._row(r) if r else None

    def in_window(self, calendar: str, t0: float, t1: float) -> List[Dict[str, Any]]:
        """Live events that overlap ``[t0, t1)``."""
        with self._db.tx() as c:
            rows = c.execute("SELECT * FROM events WHERE calendar=? AND deleted=0 AND status!='cancelled' AND start<? AND end>? ORDER BY start, seq", (calendar, t1, t0)).fetchall()
        return [self._row(r) for r in rows]

    def free_busy(self, calendar: str, t0: float, t1: float) -> List[Tuple[float, float]]:
        return [(r["start"], r["end"]) for r in self.in_window(calendar, t0, t1) if r["busy"]]

    def by_ext(self, calendar: str, key: str, value: str) -> List[Dict[str, Any]]:
        return [r for r in self.events(calendar, include_deleted=False) if r["ext"].get(key) == value]

    def by_txn(self, calendar: str, txn: str) -> Optional[Dict[str, Any]]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM events WHERE calendar=? AND txn=? AND txn!='' AND deleted=0", (calendar, txn)).fetchone()
        return self._row(r) if r else None

    def invitations(self) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM invitations ORDER BY seq")]

    # ── writes (the provider's own behaviour) ────────────────────────────────────────────────────────
    def _hook(self, point: str, **kw: Any) -> None:
        fn = self.hooks.get(point)
        if fn is not None:
            fn(self, **kw)

    def _stamp(self, c) -> float:
        """A strictly increasing ``created`` stamp: two events made in the same instant still have an order (a provider stamps milliseconds; ties are broken by id)."""
        n = int(c.execute("SELECT COALESCE(MAX(seq),0) AS n FROM events").fetchone()["n"])
        return self.clock() + n * 1e-6

    def _write(self, target_detail: str, credential: Optional[str], body: Callable[[Any], Any]):
        """authorise, take a fault, run ``body`` in the same transaction; raise any failure AFTER the commit (so a fault the caller saw as a timeout can still have
        written)."""
        exc: Optional[BaseException] = None
        out: Any = None
        fault = ""
        with self._db.tx() as c:
            try:
                if credential is not None:
                    self._authorize(c, credential)
            except SimRejected as e:
                exc = e
            if exc is None and credential is not None:                 # the owner's own calendar app is not subject to the API's faults
                fault = self._take_fault(c, "write")
                if fault == "timeout_before_accept":
                    self._attempt(c, "write", target_detail, "timeout_before_accept")
                    exc = SimTimeout("read timed out before the provider took the request")
                elif fault == "reject":
                    self._attempt(c, "write", target_detail, "rejected")
                    exc = SimRejected(403, "the calendar refused the request", "forbidden")
                elif fault == "throttled":
                    self._attempt(c, "write", target_detail, "throttled")
                    exc = SimThrottled(5)
            if exc is None:
                try:
                    out = body(c)
                except SimRejected as e:
                    exc = e
                else:
                    if credential is not None:                          # the attempts log is what the API was asked; the owner's own calendar app is not the API
                        self._attempt(c, "write", target_detail, "accepted")
        if exc is not None:
            raise exc
        if fault == "timeout_after_accept":
            raise SimTimeout("read timed out after the provider accepted the request")
        if fault == "server_error_after_accept":
            raise SimServerError("502 after the work was done")
        return out

    def _queue(self, c, calendar: str, event_id: str, change: str) -> None:
        for ch in c.execute("SELECT id FROM channels WHERE calendar=? AND removed=0", (calendar,)).fetchall():
            c.execute("INSERT INTO outbox(channel,event_id,change) VALUES(?,?,?)", (ch["id"], event_id, change))

    def insert(self, *, credential: Optional[str], calendar: str, event_id: str, title: str, start: float, end: float, tz: str = "UTC", ext: Optional[Mapping[str, str]] = None,
               txn: str = "", status: str = "confirmed", busy: bool = True, source: str = "api", invite: Optional[List[str]] = None, send_updates: str = "none") -> Dict[str, Any]:
        """Create an event. A repeat of ``event_id`` is a 409 (Google); a repeat of a non-empty ``txn`` returns the first event (Graph's ``transactionId``)."""
        self._hook("before_insert", calendar=calendar, event_id=event_id, start=start, end=end)

        def body(c):
            if txn:
                r0 = c.execute("SELECT * FROM events WHERE calendar=? AND txn=? AND deleted=0", (calendar, txn)).fetchone()
                if r0 is not None:
                    return self._row(r0)
            if c.execute("SELECT 1 FROM events WHERE calendar=? AND id=?", (calendar, event_id)).fetchone():
                raise SimRejected(409, "the requested identifier already exists", "duplicate")
            now = self.clock()
            ver = int(c.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM events").fetchone()["v"])
            created = self._stamp(c)
            c.execute("INSERT INTO events(calendar,id,title,start,end,tz,status,busy,version,created,updated,ext,txn,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (calendar, event_id, title, start, end, tz, status, 1 if busy else 0, ver, created, now, json.dumps(dict(ext or {}), sort_keys=True), txn, source))
            if invite and send_updates != "none":                    # a provider that was told to notify attendees does: recorded so a test can prove nothing went out
                for who in invite:
                    c.execute("INSERT INTO invitations(calendar,event_id,to_whom,at) VALUES(?,?,?,?)", (calendar, event_id, who, now))
            self._queue(c, calendar, event_id, "created")
            return self._row(c.execute("SELECT * FROM events WHERE calendar=? AND id=?", (calendar, event_id)).fetchone())
        out = self._write(f"insert {event_id}", credential, body)
        self._hook("after_insert", calendar=calendar, event_id=event_id)
        return out

    def owner_books(self, calendar: str, start: float, end: float, title: str = "Booked by the owner", event_id: str = "") -> Dict[str, Any]:
        """The person books the time in their own calendar app: no credential, no idempotency, no check of ours."""
        return self.insert(credential=None, calendar=calendar, event_id=event_id or "own" + uuid.uuid4().hex[:20], title=title, start=start, end=end, source="owner")

    def patch(self, *, credential: Optional[str], calendar: str, event_id: str, if_match: str = "", start: Optional[float] = None, end: Optional[float] = None,
              title: Optional[str] = None, status: Optional[str] = None, tz: Optional[str] = None, source: str = "api") -> Dict[str, Any]:
        def body(c):
            r = c.execute("SELECT * FROM events WHERE calendar=? AND id=?", (calendar, event_id)).fetchone()
            if r is None:
                raise SimRejected(404, "not found", "notFound")
            if r["deleted"]:
                raise SimRejected(410, "resource has been deleted", "deleted")
            if if_match and if_match.replace("W/", "") != f'"{r["version"]}"':
                raise SimRejected(412, "precondition failed", "conditionNotMet")
            ver = int(c.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM events").fetchone()["v"])
            c.execute("UPDATE events SET start=?, end=?, title=?, status=?, tz=?, version=?, updated=? WHERE calendar=? AND id=?",
                      (r["start"] if start is None else start, r["end"] if end is None else end, r["title"] if title is None else title, r["status"] if status is None else status,
                       r["tz"] if tz is None else tz, ver, self.clock(), calendar, event_id))
            self._queue(c, calendar, event_id, "updated")
            return self._row(c.execute("SELECT * FROM events WHERE calendar=? AND id=?", (calendar, event_id)).fetchone())
        return self._write(f"patch {event_id}", credential, body)

    def delete(self, *, credential: Optional[str], calendar: str, event_id: str, if_match: str = "", gone_status: int = 410) -> None:
        def body(c):
            r = c.execute("SELECT * FROM events WHERE calendar=? AND id=?", (calendar, event_id)).fetchone()
            if r is None:
                raise SimRejected(404, "not found", "notFound")
            if r["deleted"]:
                raise SimRejected(gone_status, "resource has been deleted" if gone_status == 410 else "the specified object was not found in the store", "deleted")
            if if_match and if_match.replace("W/", "") != f'"{r["version"]}"':
                raise SimRejected(412, "precondition failed", "conditionNotMet")
            ver = int(c.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM events").fetchone()["v"])
            c.execute("UPDATE events SET deleted=1, status='cancelled', version=?, updated=? WHERE calendar=? AND id=?", (ver, self.clock(), calendar, event_id))
            self._queue(c, calendar, event_id, "deleted")
        self._write(f"delete {event_id}", credential, body)

    def _read_gate(self, credential: Optional[str]) -> None:
        exc: Optional[BaseException] = None
        fault = ""
        with self._db.tx() as c:
            try:
                if credential is not None:
                    self._authorize(c, credential)
            except SimRejected as e:
                exc = e
            if exc is None:
                fault = self._take_fault(c, "read")
                if fault in ("timeout_before_accept", "timeout_after_accept"):
                    self._attempt(c, "read", "", fault)
                    exc = SimTimeout("read timed out")
                elif fault == "reject":
                    exc = SimRejected(403, "the calendar refused the request", "forbidden")
                elif fault == "throttled":
                    self._attempt(c, "read", "", "throttled")
                    exc = SimThrottled(5)
                elif fault == "server_error_after_accept":
                    exc = SimServerError("502")
            if exc is None:
                self._attempt(c, "read", "", "accepted")
        if exc is not None:
            raise exc

    # ── channels and notifications ───────────────────────────────────────────────────────────────────
    def channels(self) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM channels ORDER BY id")]

    def google_watch(self, *, calendar: str, address: str, token: str, channel_id: str = "", ttl_s: float = 7 * 86400, deliver: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
        """``events.watch``: a channel with an id, our ``token`` (echoed in every notification) and an expiry. A ``sync`` message (number 1) is sent when it is made."""
        cid = channel_id or str(uuid.uuid4())
        rid = "rid-" + hashlib.sha256(f"{calendar}|{cid}".encode()).hexdigest()[:16]
        with self._db.tx() as c:
            c.execute("INSERT INTO channels(id,kind,calendar,resource_id,secret,address,expires) VALUES(?,?,?,?,?,?,?)", (cid, "google", calendar, rid, token, address, self.clock() + ttl_s))
        ch = {"kind": "api#channel", "id": cid, "resourceId": rid, "resourceUri": f"https://calendar.invalid/calendar/v3/calendars/{calendar}/events?alt=json", "token": token,
              "expiration": str(int((self.clock() + ttl_s) * 1000))}
        if deliver is not None:
            self.send_google(cid, "sync", deliver)
        return ch

    def _next_msgno(self, channel_id: str) -> int:
        with self._db.tx() as c:
            c.execute("UPDATE channels SET msgno=msgno+1 WHERE id=?", (channel_id,))
            return int(c.execute("SELECT msgno FROM channels WHERE id=?", (channel_id,)).fetchone()["msgno"])

    def google_request(self, channel_id: str, state: str, *, message_number: Optional[int] = None) -> Tuple[Dict[str, str], bytes]:
        """The POST a Google channel makes: headers only, an empty body."""
        with self._db.tx() as c:
            ch = c.execute("SELECT * FROM channels WHERE id=? AND kind='google'", (channel_id,)).fetchone()
        n = self._next_msgno(channel_id) if message_number is None else message_number
        exp = _dt.datetime.fromtimestamp(ch["expires"], _dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        h = {"X-Goog-Channel-ID": ch["id"], "X-Goog-Channel-Token": ch["secret"], "X-Goog-Channel-Expiration": exp, "X-Goog-Resource-ID": ch["resource_id"],
             "X-Goog-Resource-State": state, "X-Goog-Resource-URI": f"https://calendar.invalid/calendar/v3/calendars/{ch['calendar']}/events?alt=json",
             "X-Goog-Message-Number": str(n), "User-Agent": "APIs-Google; (+https://developers.google.com/webmasters/APIs-Google.html)", "Content-Length": "0"}
        return h, b""

    def send_google(self, channel_id: str, state: str, deliver: Callable[..., Any]) -> Any:
        h, body = self.google_request(channel_id, state)
        return deliver("google_calendar", h, body)

    def graph_subscribe(self, *, resource: str, notification_url: str, client_state: str, calendar: str = "primary", lifecycle_url: str = "", ttl_s: float = 4230 * 60,
                        deliver_validation: Callable[[str, str], Tuple[int, str]]) -> Dict[str, Any]:
        """``POST /subscriptions``: Graph first POSTs ``<notificationUrl>?validationToken=<opaque>`` and requires a 200 ``text/plain`` answer that is exactly the token;
        only then does the subscription exist. ``deliver_validation(url, token) -> (status, body)`` carries that request to the receiver."""
        token = uuid.uuid4().hex + uuid.uuid4().hex
        status, text = deliver_validation(notification_url, token)
        if status != 200 or text != token:
            raise SimRejected(400, "Subscription validation request failed. Notification endpoint must respond with 200 OK to validation request.", "ValidationError")
        sid = str(uuid.uuid4())
        with self._db.tx() as c:
            c.execute("INSERT INTO channels(id,kind,calendar,resource_id,secret,address,lifecycle_address,expires) VALUES(?,?,?,?,?,?,?,?)",
                      (sid, "graph", calendar, resource, client_state, notification_url, lifecycle_url, self.clock() + ttl_s))
        return {"id": sid, "resource": resource, "changeType": "created,updated,deleted", "notificationUrl": notification_url, "clientState": client_state,
                "expirationDateTime": _iso(self.clock() + ttl_s), "lifecycleNotificationUrl": lifecycle_url or None}

    def graph_validation_url(self, notification_url: str, token: str) -> str:
        from urllib.parse import quote   # noqa: PLC0415
        return f"{notification_url}{'&' if '?' in notification_url else '?'}validationToken={quote(token, safe='')}"

    def graph_request(self, sub_id: str, change: str, event_id: str, *, extra_value: Optional[Mapping[str, Any]] = None, wrong_client_state: str = "") -> Tuple[Dict[str, str], bytes]:
        with self._db.tx() as c:
            ch = c.execute("SELECT * FROM channels WHERE id=? AND kind='graph'", (sub_id,)).fetchone()
        ev = self.event(ch["calendar"], event_id)
        v = {"subscriptionId": ch["id"], "subscriptionExpirationDateTime": _iso(ch["expires"]), "changeType": change, "resource": f"Users/00000000-0000-0000-0000-000000000000/Events/{event_id}",
             "resourceData": {"@odata.type": "#Microsoft.Graph.Event", "@odata.id": f"Users/00000000-0000-0000-0000-000000000000/Events/{event_id}",
                              "@odata.etag": f'W/"{ev["version"] if ev else 0}"', "id": event_id},
             "clientState": wrong_client_state or ch["secret"], "tenantId": "00000000-0000-0000-0000-000000000001", **dict(extra_value or {})}
        return {"Content-Type": "application/json"}, json.dumps({"value": [v]}, sort_keys=True).encode()

    def graph_lifecycle_request(self, sub_id: str, event: str) -> Tuple[Dict[str, str], bytes]:
        """A lifecycle notification (``reauthorizationRequired``, ``missed``, ``subscriptionRemoved``) for the subscription."""
        with self._db.tx() as c:
            ch = c.execute("SELECT * FROM channels WHERE id=? AND kind='graph'", (sub_id,)).fetchone()
        v = {"subscriptionId": ch["id"], "subscriptionExpirationDateTime": _iso(ch["expires"]), "lifecycleEvent": event, "clientState": ch["secret"],
             "tenantId": "00000000-0000-0000-0000-000000000001"}
        return {"Content-Type": "application/json"}, json.dumps({"value": [v]}, sort_keys=True).encode()

    def pending_notifications(self) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM outbox WHERE sent=0 ORDER BY seq")]

    def deliver_pending(self, deliver: Callable[..., Any]) -> int:
        """Send what the changes since the last call produced, one notification per change per live channel (Google: ``exists`` / ``not_exists`` with the next message
        number; Graph: the change with the subscription's ``clientState``). ``deliver(provider, headers, body)`` carries one request to the receiver."""
        n = 0
        for row in self.pending_notifications():
            with self._db.tx() as c:
                ch = c.execute("SELECT * FROM channels WHERE id=?", (row["channel"],)).fetchone()
                c.execute("UPDATE outbox SET sent=1 WHERE seq=?", (row["seq"],))
            if ch is None or ch["removed"]:
                continue
            if ch["kind"] == "google":
                h, body = self.google_request(ch["id"], "not_exists" if row["change"] == "deleted" else "exists")
                deliver("google_calendar", h, body)
            else:
                h, body = self.graph_request(ch["id"], row["change"], row["event_id"])
                deliver("microsoft_graph_calendar", h, body)
            n += 1
        return n


# ═══ the REST surfaces ═══════════════════════════════════════════════════════════════════════════════════════
def _err_google(status: int, reason: str, message: str) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    return status, {"error": {"code": status, "message": message, "errors": [{"reason": reason, "message": message}]}}, {}


def _google_event(r: Mapping[str, Any]) -> Dict[str, Any]:
    out = {"kind": "calendar#event", "etag": r["etag"], "id": r["id"], "status": r["status"], "created": _iso(r["created"], ms=True), "updated": _iso(r["updated"], ms=True),
           "summary": r["title"], "start": {"dateTime": _iso(r["start"]), "timeZone": r["tz"]}, "end": {"dateTime": _iso(r["end"]), "timeZone": r["tz"]},
           "transparency": "opaque" if r["busy"] else "transparent", "iCalUID": r["id"] + "@calendar.invalid"}
    if r["ext"]:
        out["extendedProperties"] = {"private": dict(r["ext"])}
    return out


def google_handle(sim: CalendarSim, method: str, target: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    """The Google Calendar v3 surface used by the adapter, as a pure function of the request. Returns ``(status, json, extra headers)``."""
    u = urlparse(target)
    path, q = unquote(u.path).rstrip("/"), {k: v[-1] for k, v in parse_qs(u.query).items()}
    h = {k.lower(): v for k, v in headers.items()}
    cred = h.get("authorization", "").removeprefix("Bearer ").strip()
    try:
        data = json.loads(body.decode() or "{}") if body else {}
    except ValueError:
        return _err_google(400, "parseError", "Parse Error")
    try:
        if method == "POST" and path == "/calendar/v3/freeBusy":
            sim._read_gate(cred)
            t0, t1 = _parse(data["timeMin"]), _parse(data["timeMax"])
            cals = {}
            for it in data.get("items") or [{"id": "primary"}]:
                cals[it["id"]] = {"busy": [{"start": _iso(a), "end": _iso(b)} for a, b in sim.free_busy(it["id"], t0, t1)]}
            return 200, {"kind": "calendar#freeBusy", "timeMin": data["timeMin"], "timeMax": data["timeMax"], "calendars": cals}, {}
        m = re.fullmatch(r"/calendar/v3/calendars/([^/]+)/events(?:/([^/]+))?", path)
        if m:
            cal, eid = m.group(1), m.group(2)
            if method == "GET" and eid is None:
                sim._read_gate(cred)
                t0, t1 = _parse(q.get("timeMin", "1970-01-01T00:00:00Z")), _parse(q.get("timeMax", "2100-01-01T00:00:00Z"))
                rows = sim.in_window(cal, t0, t1)
                pe = q.get("privateExtendedProperty")
                if pe:
                    k, _, v = pe.partition("=")
                    rows = [r for r in sim.events(cal) if r["ext"].get(k) == v]
                return 200, {"kind": "calendar#events", "items": [_google_event(r) for r in rows], "nextSyncToken": f"sync-{len(rows)}"}, {}
            if method == "GET" and eid:
                sim._read_gate(cred)
                r = sim.event(cal, eid)
                if r is None:
                    return _err_google(404, "notFound", "Not Found")
                if r["deleted"]:
                    return _err_google(410, "deleted", "Resource has been deleted")
                return 200, _google_event(r), {}
            if method == "POST" and eid is None:
                if not GOOGLE_EVENT_ID.match(str(data.get("id", ""))):
                    return _err_google(400, "invalid", "Invalid resource id value.")
                invite = [a.get("email", "") for a in data.get("attendees", [])]
                r = sim.insert(credential=cred, calendar=cal, event_id=data["id"], title=data.get("summary", ""), start=_parse(data["start"]["dateTime"], data["start"].get("timeZone", "UTC")),
                               end=_parse(data["end"]["dateTime"], data["end"].get("timeZone", "UTC")), tz=data["start"].get("timeZone", "UTC"),
                               ext=((data.get("extendedProperties") or {}).get("private") or {}), status=data.get("status", "confirmed"),
                               busy=data.get("transparency", "opaque") == "opaque", invite=invite, send_updates=q.get("sendUpdates", "all" if invite else "none"))
                return 200, _google_event(r), {}
            if method == "PATCH" and eid:
                kw: Dict[str, Any] = {}
                if "start" in data:
                    kw["start"], kw["tz"] = _parse(data["start"]["dateTime"], data["start"].get("timeZone", "UTC")), data["start"].get("timeZone", "UTC")
                if "end" in data:
                    kw["end"] = _parse(data["end"]["dateTime"], data["end"].get("timeZone", "UTC"))
                if "summary" in data:
                    kw["title"] = data["summary"]
                r = sim.patch(credential=cred, calendar=cal, event_id=eid, if_match=h.get("if-match", ""), **kw)
                return 200, _google_event(r), {}
            if method == "DELETE" and eid:
                sim.delete(credential=cred, calendar=cal, event_id=eid, if_match=h.get("if-match", ""), gone_status=410)
                return 204, {}, {}
        m = re.fullmatch(r"/calendar/v3/calendars/([^/]+)/events/watch", path)
        if m and method == "POST":                                                 # a channel is made by the test harness (``google_watch``), not over this surface
            return _err_google(501, "notImplemented", "channels are created by the simulator's harness")
    except SimRejected as e:
        return _err_google(e.status, e.code, e.reason)
    except SimThrottled as e:
        return 429, {"error": {"code": 429, "message": "Rate Limit Exceeded", "errors": [{"reason": "rateLimitExceeded"}]}}, {"Retry-After": str(e.retry_after)}
    except SimServerError:
        return 502, {"error": {"code": 502, "message": "Bad Gateway"}}, {}
    return _err_google(404, "notFound", "Not Found")


def _graph_dt(ts: float) -> Dict[str, str]:
    return {"dateTime": _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"}


def _graph_event(r: Mapping[str, Any]) -> Dict[str, Any]:
    out = {"id": r["id"], "@odata.etag": f'W/"{r["version"]}"', "subject": r["title"], "start": _graph_dt(r["start"]), "end": _graph_dt(r["end"]),
           "showAs": "busy" if r["busy"] else "free", "isCancelled": bool(r["deleted"] or r["status"] == "cancelled"), "createdDateTime": _iso(r["created"], ms=True),
           "lastModifiedDateTime": _iso(r["updated"], ms=True), "transactionId": r["txn"] or None, "originalStartTimeZone": r["tz"]}
    if r["ext"]:
        out["singleValueExtendedProperties"] = [{"id": f"String {PS_PUBLIC_STRINGS} Name {k}", "value": v} for k, v in sorted(r["ext"].items())]
    return out


_GRAPH_FILTER = re.compile(r"singleValueExtendedProperties/any\(\s*ep:\s*ep/id eq 'String " + re.escape(PS_PUBLIC_STRINGS) + r" Name ([A-Za-z0-9_.-]+)'\s+and\s+ep/value eq '([^']*)'\s*\)")


def _err_graph(status: int, code: str, message: str) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    return status, {"error": {"code": code, "message": message}}, {}


def graph_handle(sim: CalendarSim, method: str, target: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    """The Microsoft Graph surface used by the adapter (the signed-in user's default calendar, ``/me``)."""
    u = urlparse(target)
    path, q = unquote(u.path).rstrip("/"), {k: v[-1] for k, v in parse_qs(u.query).items()}
    h = {k.lower(): v for k, v in headers.items()}
    cred = h.get("authorization", "").removeprefix("Bearer ").strip()
    cal = "primary"
    try:
        data = json.loads(body.decode() or "{}") if body else {}
    except ValueError:
        return _err_graph(400, "BadRequest", "Unable to read JSON request payload.")
    try:
        if method == "POST" and path == "/v1.0/me/calendar/getSchedule":
            sim._read_gate(cred)
            t0, t1 = _parse(data["startTime"]["dateTime"], data["startTime"].get("timeZone", "UTC")), _parse(data["endTime"]["dateTime"], data["endTime"].get("timeZone", "UTC"))
            items = [{"status": "busy", "start": _graph_dt(a), "end": _graph_dt(b)} for a, b in sim.free_busy(cal, t0, t1)]
            return 200, {"value": [{"scheduleId": (data.get("schedules") or ["me"])[0], "availabilityView": "", "scheduleItems": items}]}, {}
        if method == "GET" and path == "/v1.0/me/calendarView":
            sim._read_gate(cred)
            t0, t1 = _parse(q["startDateTime"]), _parse(q["endDateTime"])
            return 200, {"value": [_graph_event(r) for r in sim.in_window(cal, t0, t1)]}, {}
        if method == "GET" and path == "/v1.0/me/events":
            sim._read_gate(cred)
            m = _GRAPH_FILTER.search(q.get("$filter", ""))
            rows = [r for r in sim.events(cal) if (not m) or r["ext"].get(m.group(1)) == m.group(2)]
            return 200, {"value": [_graph_event(r) for r in rows]}, {}
        if method == "POST" and path == "/v1.0/me/events":
            ext = {}
            for p in data.get("singleValueExtendedProperties") or []:
                mm = re.fullmatch(r"String " + re.escape(PS_PUBLIC_STRINGS) + r" Name (.+)", str(p.get("id", "")))
                if mm:
                    ext[mm.group(1)] = str(p.get("value", ""))
            invite = [((a.get("emailAddress") or {}).get("address", "")) for a in data.get("attendees", [])]
            r = sim.insert(credential=cred, calendar=cal, event_id="AAMk" + uuid.uuid4().hex[:28], title=data.get("subject", ""),
                           start=_parse(data["start"]["dateTime"], data["start"].get("timeZone", "UTC")), end=_parse(data["end"]["dateTime"], data["end"].get("timeZone", "UTC")),
                           tz=data["start"].get("timeZone", "UTC"), ext=ext, txn=str(data.get("transactionId") or ""), busy=data.get("showAs", "busy") != "free",
                           invite=invite, send_updates="all" if invite else "none")      # Graph sends a meeting request to every attendee on create: modelled
            return 201, _graph_event(r), {}
        m = re.fullmatch(r"/v1\.0/me/events/([^/]+)", path)
        if m:
            eid = m.group(1)
            if method == "GET":
                sim._read_gate(cred)
                r = sim.event(cal, eid)
                if r is None or r["deleted"]:
                    return _err_graph(404, "ErrorItemNotFound", "The specified object was not found in the store.")
                return 200, _graph_event(r), {}
            if method == "PATCH":
                kw: Dict[str, Any] = {}
                if "start" in data:
                    kw["start"] = _parse(data["start"]["dateTime"], data["start"].get("timeZone", "UTC"))
                if "end" in data:
                    kw["end"] = _parse(data["end"]["dateTime"], data["end"].get("timeZone", "UTC"))
                if "subject" in data:
                    kw["title"] = data["subject"]
                r = sim.patch(credential=cred, calendar=cal, event_id=eid, if_match=h.get("if-match", ""), **kw)
                return 200, _graph_event(r), {}
            if method == "DELETE":
                sim.delete(credential=cred, calendar=cal, event_id=eid, if_match=h.get("if-match", ""), gone_status=404)
                return 204, {}, {}
    except SimRejected as e:
        code = {404: "ErrorItemNotFound", 412: "ErrorIrresolvableConflict", 401: "InvalidAuthenticationToken", 403: "ErrorAccessDenied", 410: "ErrorItemNotFound", 409: "ErrorInvalidIdMalformed"}.get(e.status, e.code)
        return _err_graph(e.status, code, e.reason)
    except SimThrottled as e:
        return 429, {"error": {"code": "TooManyRequests", "message": "Application is over its MailboxConcurrency limit."}}, {"Retry-After": str(e.retry_after)}
    except SimServerError:
        return 502, {"error": {"code": "ErrorServerBusy", "message": "Bad Gateway"}}, {}
    return _err_graph(404, "ErrorInvalidResource", "Resource not found")


def route(sim: CalendarSim, method: str, target: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    """Dispatch by path prefix: ``/calendar/v3`` is Google, ``/v1.0`` is Graph. A simulated timeout is an ``httpx`` timeout to the caller (see ``transport``)."""
    path = urlparse(target).path
    if path.startswith("/calendar/v3"):
        return google_handle(sim, method, target, headers, body)
    if path.startswith("/v1.0"):
        return graph_handle(sim, method, target, headers, body)
    return 404, {"error": "not found"}, {}


def transport(sim: CalendarSim):
    """An ``httpx.MockTransport`` over the simulator: what the adapters are given in tests. A simulated timeout becomes ``httpx.ReadTimeout`` (the caller is not told
    whether the work was done), a simulated connection failure ``httpx.ConnectError``."""
    import httpx   # noqa: PLC0415

    def handler(request: "httpx.Request") -> "httpx.Response":
        target = request.url.raw_path.decode() if request.url.raw_path else request.url.path
        try:
            status, doc, extra = route(sim, request.method, target, dict(request.headers), request.content)
        except SimTimeout:
            raise httpx.ReadTimeout("simulated timeout", request=request) from None
        return httpx.Response(status, json=doc if status != 204 else None, headers=extra)
    return httpx.MockTransport(handler)


def serve(sim: CalendarSim, host: str = "127.0.0.1", port: int = 0) -> Tuple[ThreadingHTTPServer, threading.Thread]:
    """The simulator on a loopback socket (the demonstration). Loopback only."""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("the simulator listens on loopback only")

    class _H(BaseHTTPRequestHandler):
        def _do(self) -> None:
            n = int(self.headers.get("content-length", "0") or 0)
            raw = self.rfile.read(n) if n else b""
            if self.path.startswith("/_sim/"):
                status, doc, extra = _control(sim, self.command, self.path, raw)
            else:
                try:
                    status, doc, extra = route(sim, self.command, self.path, dict(self.headers), raw)
                except SimTimeout:
                    self.connection.close()
                    return
            out = json.dumps(doc).encode() if status != 204 else b""
            self.send_response(status)
            for k, v in extra.items():
                self.send_header(k, v)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_GET = do_POST = do_PATCH = do_DELETE = _do

        def log_message(self, *a: Any) -> None:
            pass

    srv = ThreadingHTTPServer((host, port), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th


def _control(sim: CalendarSim, method: str, target: str, raw: bytes) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    """The harness surface of the demonstration (``/_sim/...``): what the person does in their own calendar app, and what the simulator reports. Not a provider API."""
    u = urlparse(target)
    path, d = u.path, (json.loads(raw.decode()) if raw else {})
    if method == "GET" and path == "/_sim/events":
        return 200, {"events": [{k: v for k, v in e.items() if k in ("id", "title", "start", "end", "status", "etag", "source", "ext", "deleted")} for e in sim.events("primary", include_deleted=True)]}, {}
    if method == "GET" and path == "/_sim/invitations":
        return 200, {"invitations": sim.invitations()}, {}
    if method == "POST" and path == "/_sim/owner-books":
        e = sim.owner_books("primary", float(d["start"]), float(d["end"]), d.get("title", "Booked by the owner"))
        return 200, {"id": e["id"]}, {}
    if method == "POST" and path == "/_sim/owner-deletes":
        sim.delete(credential=None, calendar="primary", event_id=d["id"])
        return 200, {"ok": True}, {}
    if method == "POST" and path == "/_sim/owner-moves":
        sim.patch(credential=None, calendar="primary", event_id=d["id"], start=float(d["start"]), end=float(d["end"]), source="owner")
        return 200, {"ok": True}, {}
    if method == "POST" and path in ("/_sim/watch", "/_sim/deliver"):
        import urllib.request   # noqa: PLC0415

        def deliver(provider: str, headers: Mapping[str, str], body: bytes) -> int:
            r = urllib.request.Request(str(d["address"]), data=body, method="POST", headers=dict(headers))          # the receiver's own webhook route, on loopback only
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status
            except Exception as e:  # noqa: BLE001
                return int(getattr(e, "code", 0) or 0)
        if not str(d.get("address", "")).startswith("http://127.0.0.1:"):
            return 422, {"error": "the harness delivers to loopback only"}, {}
        if path == "/_sim/watch":
            ch = sim.google_watch(calendar="primary", address=str(d["address"]), token=str(d["token"]), deliver=deliver)
            return 200, {"channel": ch["id"]}, {}
        return 200, {"delivered": sim.deliver_pending(deliver)}, {}
    if method == "POST" and path == "/_sim/fault":
        sim.arm_fault(str(d["target"]), str(d["mode"]), int(d.get("count", 1)))
        return 200, {"ok": True}, {}
    if method == "GET" and path == "/_sim/attempts":
        return 200, {"attempts": sim.attempts(str(d.get("target", "")) if d else "")}, {}
    return 404, {"error": "no such control"}, {}
