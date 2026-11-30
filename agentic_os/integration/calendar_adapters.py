"""Provider adapters for the calendar operations (workflow W4): Google Calendar and Microsoft Graph, one flow, two request shapes.

Every adapter is a :class:`~agentic_os.integration.outbound.GovernedAdapter`: it acts, or even reads, only when handed a ticket the boundary issued for that
request. **Which mode a connection is in is the binding's business, not the adapter's** (``base_url`` and the credential come from the binding).

The flow is provider-neutral (:class:`CalendarAdapter`); a subclass supplies seven primitives (``_busy``, ``_events``, ``_get``, ``_find``, ``_insert``, ``_patch``,
``_remove``). What the flow guarantees, and how:

* **No double booking.** A provider's calendar has no "create unless the time is free" call that this repository has read about (Google and Graph document none
  for events). So the check is made in three layers inside the one effect, which the outbox claimed before any of it ran: (1) a per-calendar *lock* (a lease in a
  SQLite file, so a second worker or process waits instead of racing ours); (2) a free/busy read under the lock, a taken time is refused with the typed code
  ``slot_conflict`` and nothing is written; (3) after the create, the events in the window are read again and **if a booking made by someone who does not take our
  lock (the owner in their own calendar app) was created before ours, ours is taken back** and ``slot_conflict`` is returned. A booking made by someone else *after*
  ours stays; the double booking is theirs, and the next ``calendar.event.read`` of the appointment reports it. ``If-Match`` (the event's etag) guards a
  reschedule and a cancel (Google documents it for event updates and deletes; Graph's ``@odata.etag`` support for events is **unverified** here).
* **Idempotent identity.** The event carries the effect's token in a private extended property (``aos_key``). Google events also take the token as their id
  (a repeat is ``409 duplicate``, read back instead); Graph events carry it as ``transactionId`` (documented to avoid redundant creates on retry; behaviour of a repeat is
  **unverified**). A reconcile asks the calendar for that property, so an unknown outcome is settled by reading, never by writing again.
* **Nobody is invited by the provider.** Events are made with no attendees (Google: ``sendUpdates=none``; Graph sends a meeting request to every attendee on create,
  so none is added). The person is told only through ``comms.send``, which carries consent, quiet hours and approval. The appointment's contact is kept in this
  product, not on the owner's calendar.
* **Only what we made.** Reschedule and cancel refuse (``not_ours``) an event that has no ``aos_key``: the product never moves or deletes a booking the owner made.
* **Outcome rules.** The request never left or the provider answered 4xx: a definite failure (nothing happened); 2xx: done; a timeout, a dropped connection or a 5xx
  after the request was written: **unknown**, never resent, reconciled by the lookup above. A 429 is a definite "not done" (``provider_throttled``).
"""
from __future__ import annotations

import contextlib
import dataclasses
import time
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from . import calendar_ops as ops
from ._sqlite import SqliteFile
from .outbox import DefiniteFailure, Effect, EffectOutbox, LookupResult, SendOutcome
from .outbound import GovernedAdapter, TicketMint

KEY_PROPERTY = "aos_key"
CONTACT_PROPERTY = "aos_contact"
GRAPH_PS_PUBLIC = "{00020329-0000-0000-C000-000000000046}"


@dataclasses.dataclass(frozen=True)
class EventView:
    """One event as the flow needs it, whatever the provider calls the fields."""
    id: str
    etag: str
    created: float
    start: float
    end: float
    busy: bool = True
    cancelled: bool = False
    ours: bool = False
    key: str = ""


# ═══ the per-calendar lock ═══════════════════════════════════════════════════════════════════════════════
_LOCK_SCHEMA = "CREATE TABLE IF NOT EXISTS calendar_locks(key TEXT PRIMARY KEY, owner TEXT NOT NULL, until REAL NOT NULL);"


class CalendarLocks:
    """A lease lock per calendar in a SQLite file: shared by every thread and process that opens it. A holder that dies loses the lock when its lease runs out,
    so a crash cannot wedge a calendar. Contention waits up to ``wait_s``, then the effect is refused with the typed code ``lock_contended`` (nothing was written)."""

    def __init__(self, path: str, *, clock: Callable[[], float] = time.time, lease_s: float = 30.0, wait_s: float = 5.0) -> None:
        self._db = SqliteFile(path, _LOCK_SCHEMA, what="calendar lock")
        self.clock, self.lease_s, self.wait_s = clock, lease_s, wait_s

    def close(self) -> None:
        self._db.close()

    def _try(self, key: str, owner: str) -> bool:
        now = time.time()                                             # a lease is wall time even when a test freezes the product's clock
        with self._db.tx() as c:
            r = c.execute("SELECT owner, until FROM calendar_locks WHERE key=?", (key,)).fetchone()
            if r is not None and r["until"] > now and r["owner"] != owner:
                return False
            c.execute("INSERT OR REPLACE INTO calendar_locks(key,owner,until) VALUES(?,?,?)", (key, owner, now + self.lease_s))
            return True

    @contextlib.contextmanager
    def hold(self, key: str) -> Iterator[None]:
        import os   # noqa: PLC0415
        import threading   # noqa: PLC0415
        owner = f"{os.getpid()}:{threading.get_ident()}:{time.time_ns()}"
        deadline = time.time() + self.wait_s
        while not self._try(key, owner):
            if time.time() >= deadline:
                raise DefiniteFailure("another booking on this calendar is in progress; nothing was written", code="lock_contended")
            time.sleep(0.02)
        try:
            yield
        finally:
            with self._db.tx() as c:
                c.execute("DELETE FROM calendar_locks WHERE key=? AND owner=?", (key, owner))

    def holder(self, key: str) -> Optional[str]:
        with self._db.tx() as c:
            r = c.execute("SELECT owner, until FROM calendar_locks WHERE key=?", (key,)).fetchone()
        return r["owner"] if r and r["until"] > time.time() else None


# ═══ the flow ════════════════════════════════════════════════════════════════════════════════════════════
class CalendarAdapter(GovernedAdapter):
    default_calendar = "primary"

    def __init__(self, mint: TicketMint, *, provider: str, base_url: str, credential: str, transport: Any = None, timeout: float = 10.0,
                 locks: Optional[CalendarLocks] = None) -> None:
        super().__init__(mint)
        self.provider, self.base_url, self._credential, self.transport, self.timeout = provider, base_url.rstrip("/"), credential, transport, timeout
        if locks is None:
            raise ValueError("a calendar adapter needs a lock store: without one two bookings could race")
        self.locks = locks

    # ── http ─────────────────────────────────────────────────────────────────────────────────────────
    def _call(self, method: str, path: str, *, body: Optional[dict] = None, params: Optional[dict] = None, headers: Optional[dict] = None,
              tolerate: Tuple[int, ...] = (), write: bool = False) -> Tuple[int, Any]:
        """``(status, json)``. A status in ``tolerate`` is returned for the caller to read; other 4xx are definite failures; 5xx and a lost answer are unknown."""
        import httpx   # noqa: PLC0415
        h = {"Authorization": f"Bearer {self._credential}", "Content-Type": "application/json", "Accept": "application/json", **(headers or {})}
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as c:
                r = c.request(method, f"{self.base_url}{path}", json=body, params=params, headers=h)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise DefiniteFailure("the provider could not be reached") from None                  # the request never left
        except httpx.TimeoutException:
            raise TimeoutError("the provider did not answer in time") from None                    # it may have done the work
        except httpx.TransportError:
            raise ConnectionError("the connection dropped") from None
        if r.status_code in tolerate:
            return r.status_code, _json(r)
        if r.status_code == 429:
            raise DefiniteFailure(f"the provider is throttling this connection (retry after {r.headers.get('retry-after', '?')} s)", code="provider_throttled")
        if r.status_code >= 500 or r.status_code == 408:
            raise ConnectionError(f"the provider answered HTTP {r.status_code}: not known whether it was done")
        if 400 <= r.status_code < 500:
            raise DefiniteFailure(f"the provider refused the request (HTTP {r.status_code})")
        return r.status_code, _json(r)

    # ── primitives a provider supplies ───────────────────────────────────────────────────────────────
    def _busy(self, cal: str, t0: float, t1: float) -> List[Tuple[float, float]]:     # pragma: no cover - interface
        raise NotImplementedError

    def _events(self, cal: str, t0: float, t1: float) -> List[EventView]:              # pragma: no cover
        raise NotImplementedError

    def _get(self, cal: str, event_id: str) -> Optional[EventView]:                    # pragma: no cover
        raise NotImplementedError

    def _find(self, cal: str, token: str) -> Optional[EventView]:                      # pragma: no cover
        raise NotImplementedError

    def _insert(self, cal: str, token: str, p: Mapping[str, Any]) -> EventView:        # pragma: no cover
        raise NotImplementedError

    def _patch(self, cal: str, event_id: str, etag: str, start: float, end: float, tz: str) -> EventView:    # pragma: no cover
        raise NotImplementedError

    def _remove(self, cal: str, event_id: str, etag: str) -> bool:                     # pragma: no cover
        raise NotImplementedError

    # ── helpers ──────────────────────────────────────────────────────────────────────────────────────
    def _cal(self, p: Mapping[str, Any]) -> str:
        return str(p.get("calendar_id") or self.default_calendar)

    def _lock_key(self, cal: str) -> str:
        return f"{self.provider}|{self.base_url}|{cal}"

    @staticmethod
    def _window(p: Mapping[str, Any]) -> Tuple[float, float]:
        return ops.epoch(ops.instant(p["start"])), ops.epoch(ops.instant(p["end"]))

    @staticmethod
    def _clash(events: List[EventView], t0: float, t1: float, buf: float, *, ignore: str = "") -> List[EventView]:
        return [e for e in events if e.id != ignore and e.busy and not e.cancelled and ops.overlaps(t0, t1, e.start, e.end, buffer_s=buf)]

    # ── writes ───────────────────────────────────────────────────────────────────────────────────────
    def _deliver(self, effect: Effect, token: str) -> SendOutcome:
        p, op = effect.payload, effect.operation
        cal = self._cal(p)
        with self.locks.hold(self._lock_key(cal)):
            if op == "calendar.event.create":
                return self._create(cal, token, p)
            if op == "calendar.event.reschedule":
                return self._reschedule(cal, token, p)
            if op == "calendar.event.cancel":
                return self._cancel(cal, p)
        raise DefiniteFailure(f"no calendar operation {op}")

    def _create(self, cal: str, token: str, p: Mapping[str, Any]) -> SendOutcome:
        t0, t1 = self._window(p)
        buf = float(int(p.get("buffer_minutes") or 0) * 60)
        found = self._find(cal, token)                                              # the idempotency key first: a repeat of an effect that already happened settles here
        if found is not None and not found.cancelled:
            return SendOutcome("sent", provider_ref=found.id)
        if self._busy(cal, t0 - buf, t1 + buf):
            raise DefiniteFailure("that time is no longer free on the calendar; nothing was created", code="slot_conflict")
        ev = self._insert(cal, token, p)
        taken = [e for e in self._clash(self._events(cal, t0 - buf, t1 + buf), t0, t1, buf, ignore=ev.id) if e.created <= ev.created]      # a tie goes against us: the other writer may not check
        if taken:                                                                    # someone who does not take our lock got there first (or in the same millisecond): ours goes
            self._remove(cal, ev.id, "")                                              # a failure here is an unknown outcome (the event may stay): reconcile and the read flag it
            raise DefiniteFailure("someone booked that time while this was being made; the booking was taken back", code="slot_conflict")
        return SendOutcome("sent", provider_ref=ev.id)

    def _reschedule(self, cal: str, token: str, p: Mapping[str, Any]) -> SendOutcome:
        t0, t1 = self._window(p)
        buf = float(int(p.get("buffer_minutes") or 0) * 60)
        ev = self._get(cal, str(p["event_ref"]))
        if ev is None or ev.cancelled:
            raise DefiniteFailure("that appointment is no longer on the calendar", code="event_gone")
        if not ev.ours:
            raise DefiniteFailure("that event was not made by this product; it is not moved", code="not_ours")
        if abs(ev.start - t0) < 1 and abs(ev.end - t1) < 1:
            return SendOutcome("sent", provider_ref=ev.id)                           # already there: a repeat is a no-op
        if p.get("expected_etag") and p["expected_etag"].replace("W/", "") != ev.etag.replace("W/", ""):
            raise DefiniteFailure("the appointment was changed since it was last read", code="stale_etag")
        if self._clash(self._events(cal, t0 - buf, t1 + buf), t0, t1, buf, ignore=ev.id):
            raise DefiniteFailure("the new time is not free on the calendar; nothing was moved", code="slot_conflict")
        moved = self._patch(cal, ev.id, ev.etag, t0, t1, str(p.get("timezone") or "UTC"))
        if self._clash(self._events(cal, t0 - buf, t1 + buf), t0, t1, buf, ignore=ev.id):        # taken between the check and the move: put it back
            self._patch(cal, ev.id, moved.etag, ev.start, ev.end, str(p.get("timezone") or "UTC"))
            raise DefiniteFailure("someone booked the new time while it was being moved; the appointment was put back", code="slot_conflict")
        return SendOutcome("sent", provider_ref=moved.id)

    def _cancel(self, cal: str, p: Mapping[str, Any]) -> SendOutcome:
        ev = self._get(cal, str(p["event_ref"]))
        if ev is None or ev.cancelled:
            return SendOutcome("sent", provider_ref=str(p["event_ref"]))             # already gone: cancelling again is not an error
        if not ev.ours:
            raise DefiniteFailure("that event was not made by this product; it is not removed", code="not_ours")
        if p.get("expected_etag") and p["expected_etag"].replace("W/", "") != ev.etag.replace("W/", ""):
            raise DefiniteFailure("the appointment was changed since it was last read", code="stale_etag")
        self._remove(cal, ev.id, "")
        return SendOutcome("sent", provider_ref=ev.id)

    # ── reads ────────────────────────────────────────────────────────────────────────────────────────
    def _read(self, effect: Effect) -> Dict[str, Any]:
        p, op = effect.payload, effect.operation
        cal = self._cal(p)
        if op == "calendar.availability.read":
            t0, t1 = self._window(p)
            busy = sorted(self._busy(cal, t0, t1))
            return {"calendar_id": cal, "window": {"start": p["start"], "end": p["end"]}, "busy": [{"start": ops.from_epoch(a), "end": ops.from_epoch(b)} for a, b in busy],
                    "kind": "free_busy", "provider": self.provider}
        if op == "calendar.event.read":
            ev: Optional[EventView]
            if p.get("event_ref"):
                ev = self._get(cal, str(p["event_ref"]))
            else:
                probe = Effect(tenant=effect.tenant, binding_id=effect.binding_id, provider=effect.provider, operation="calendar.event.create", idempotency_key=str(p["lookup_key"]))
                ev = self._find(cal, EffectOutbox.provider_token(probe))
            if ev is None:
                return {"found": False, "status": "missing", "event": None, "overlaps": []}
            buf = float(int(p.get("buffer_minutes") or 0) * 60)
            others = [] if ev.cancelled else self._clash(self._events(cal, ev.start - buf - 1, ev.end + buf + 1), ev.start, ev.end, buf, ignore=ev.id)
            return {"found": True, "status": "cancelled" if ev.cancelled else "active", "calendar_id": cal,
                    "event": {"id": ev.id, "etag": ev.etag, "start": ops.from_epoch(ev.start), "end": ops.from_epoch(ev.end), "ours": ev.ours},
                    "overlaps": [{"start": ops.from_epoch(e.start), "end": ops.from_epoch(e.end), "earlier": e.created <= ev.created} for e in others]}
        raise DefiniteFailure(f"no calendar read {op}")

    # ── reconcile ────────────────────────────────────────────────────────────────────────────────────
    def lookup(self, effect: Effect) -> LookupResult:
        p, op = effect.payload, effect.operation
        cal = self._cal(p)
        try:
            if op == "calendar.event.create":
                ev = self._find(cal, EffectOutbox.provider_token(effect))
                return LookupResult(True, provider_ref=ev.id) if ev is not None and not ev.cancelled else LookupResult(False)
            if op == "calendar.event.reschedule":
                ev = self._get(cal, str(p["event_ref"]))
                t0, t1 = self._window(p)
                if ev is not None and not ev.cancelled and abs(ev.start - t0) < 1 and abs(ev.end - t1) < 1:
                    return LookupResult(True, provider_ref=ev.id)
                return LookupResult(False)
            if op == "calendar.event.cancel":
                ev = self._get(cal, str(p["event_ref"]))
                return LookupResult(True, provider_ref=str(p["event_ref"])) if ev is None or ev.cancelled else LookupResult(False)
        except DefiniteFailure as e:
            return LookupResult(None, error=str(e))
        except Exception as e:  # noqa: BLE001
            return LookupResult(None, error=f"{type(e).__name__}")
        return LookupResult(None, error="no lookup for this operation")


def _json(r: Any) -> Any:
    try:
        return r.json()
    except ValueError:
        return None


# ═══ Google Calendar ═════════════════════════════════════════════════════════════════════════════════════
def _g_ts(d: Mapping[str, Any]) -> float:
    t = str(d.get("dateTime", ""))
    try:
        return ops.epoch(ops.instant(t))
    except ops.CalendarInputError:
        return ops.epoch(ops.instant(t + "Z"))                     # no offset: the event's own ``timeZone`` applies in the real API; the product only writes offsets


class GoogleCalendarAdapter(CalendarAdapter):
    """Google Calendar API v3. Shapes follow the public documentation as remembered on 2026-11-30 and were NOT checked against a live account."""
    provider = "google_calendar"

    def _view(self, d: Mapping[str, Any]) -> EventView:
        created = ops.epoch(ops.instant(d["created"])) if d.get("created") else 0.0
        priv = ((d.get("extendedProperties") or {}).get("private")) or {}
        return EventView(id=str(d["id"]), etag=str(d.get("etag", "")), created=created, start=_g_ts(d["start"]), end=_g_ts(d["end"]),
                         busy=d.get("transparency", "opaque") == "opaque", cancelled=d.get("status") == "cancelled", ours=KEY_PROPERTY in priv, key=str(priv.get(KEY_PROPERTY, "")))

    def _busy(self, cal: str, t0: float, t1: float) -> List[Tuple[float, float]]:
        _, doc = self._call("POST", "/calendar/v3/freeBusy", body={"timeMin": ops.from_epoch(t0), "timeMax": ops.from_epoch(t1), "items": [{"id": cal}]})   # boundary: read (free/busy query)
        rows = (((doc or {}).get("calendars") or {}).get(cal) or {}).get("busy") or []
        return [(ops.epoch(ops.instant(r["start"])), ops.epoch(ops.instant(r["end"]))) for r in rows]

    def _events(self, cal: str, t0: float, t1: float) -> List[EventView]:
        _, doc = self._call("GET", f"/calendar/v3/calendars/{cal}/events", params={"timeMin": ops.from_epoch(t0), "timeMax": ops.from_epoch(t1), "singleEvents": "true", "maxResults": "250"})
        return [self._view(d) for d in (doc or {}).get("items") or []]

    def _get(self, cal: str, event_id: str) -> Optional[EventView]:
        st, doc = self._call("GET", f"/calendar/v3/calendars/{cal}/events/{event_id}", tolerate=(404, 410))
        if st == 404:
            return None
        if st == 410:
            return EventView(id=event_id, etag="", created=0.0, start=0.0, end=0.0, cancelled=True, ours=True)    # deleted: an ID is never reused, and only we make these ids
        return self._view(doc)

    def _find(self, cal: str, token: str) -> Optional[EventView]:
        _, doc = self._call("GET", f"/calendar/v3/calendars/{cal}/events", params={"privateExtendedProperty": f"{KEY_PROPERTY}={token}", "maxResults": "5"})
        items = (doc or {}).get("items") or []
        return self._view(items[0]) if items else None

    def _insert(self, cal: str, token: str, p: Mapping[str, Any]) -> EventView:
        tz = str(p.get("timezone") or "UTC")
        priv = {KEY_PROPERTY: token, **({CONTACT_PROPERTY: str(p["contact_ref"])} if p.get("contact_ref") else {})}
        body = {"id": token[len("aos-"):], "summary": str(p.get("title") or "Appointment"), "status": "confirmed", "transparency": "opaque",
                "start": {"dateTime": p["start"], "timeZone": tz}, "end": {"dateTime": p["end"], "timeZone": tz},
                "extendedProperties": {"private": priv}, **({"location": str(p["location"])} if p.get("location") else {})}      # no "attendees": nobody is invited
        st, doc = self._call("POST", f"/calendar/v3/calendars/{cal}/events", body=body, params={"sendUpdates": "none"}, tolerate=(409,), write=True)
        if st == 409:                                                                   # the same id again: it is already there; read it back
            ev = self._get(cal, body["id"])
            if ev is None:
                raise DefiniteFailure("the provider reported a duplicate id and has no such event")
            return ev
        return self._view(doc)

    def _patch(self, cal: str, event_id: str, etag: str, start: float, end: float, tz: str) -> EventView:
        st, doc = self._call("PATCH", f"/calendar/v3/calendars/{cal}/events/{event_id}", params={"sendUpdates": "none"}, headers={"If-Match": etag} if etag else None,
                             body={"start": {"dateTime": ops.from_epoch(start), "timeZone": tz}, "end": {"dateTime": ops.from_epoch(end), "timeZone": tz}}, tolerate=(412, 404, 410), write=True)
        if st == 412:
            raise DefiniteFailure("the appointment was changed since it was last read", code="stale_etag")
        if st in (404, 410):
            raise DefiniteFailure("that appointment is no longer on the calendar", code="event_gone")
        return self._view(doc)

    def _remove(self, cal: str, event_id: str, etag: str) -> bool:
        st, _ = self._call("DELETE", f"/calendar/v3/calendars/{cal}/events/{event_id}", params={"sendUpdates": "none"}, headers={"If-Match": etag} if etag else None,
                           tolerate=(404, 410, 412), write=True)
        if st == 412:
            raise DefiniteFailure("the appointment was changed since it was last read", code="stale_etag")
        return st not in (404, 410)


# ═══ Microsoft Graph ═════════════════════════════════════════════════════════════════════════════════════
def _gr_ts(d: Mapping[str, Any]) -> float:
    t = str(d.get("dateTime", ""))
    return ops.epoch(ops.instant(t.split(".")[0] + "Z" if t and not t.endswith("Z") and "+" not in t[10:] else t))


class GraphCalendarAdapter(CalendarAdapter):
    """Microsoft Graph calendar (the signed-in user's default calendar, ``/me``). Shapes follow the public documentation as remembered on 2026-11-30 and were NOT
    checked against a live tenant; ``getSchedule`` wants the user's address as the schedule id (the binding's ``calendar_id``), also unverified."""
    provider = "microsoft_graph_calendar"
    default_calendar = "me"

    def _view(self, d: Mapping[str, Any]) -> EventView:
        props = {str(x.get("id", "")).rsplit("Name ", 1)[-1]: x.get("value") for x in d.get("singleValueExtendedProperties") or []}
        created = ops.epoch(ops.instant(d["createdDateTime"])) if d.get("createdDateTime") else 0.0
        return EventView(id=str(d["id"]), etag=str(d.get("@odata.etag", "")), created=created, start=_gr_ts(d["start"]), end=_gr_ts(d["end"]),
                         busy=d.get("showAs", "busy") != "free", cancelled=bool(d.get("isCancelled")), ours=KEY_PROPERTY in props or bool(d.get("transactionId")),
                         key=str(props.get(KEY_PROPERTY, "") or d.get("transactionId") or ""))

    @staticmethod
    def _dt(ts: float) -> Dict[str, str]:
        return {"dateTime": ops.from_epoch(ts).rstrip("Z"), "timeZone": "UTC"}

    def _busy(self, cal: str, t0: float, t1: float) -> List[Tuple[float, float]]:
        _, doc = self._call("POST", "/v1.0/me/calendar/getSchedule", body={"schedules": [cal], "startTime": self._dt(t0), "endTime": self._dt(t1), "availabilityViewInterval": 15})   # boundary: read (free/busy query)
        out = []
        for sched in (doc or {}).get("value") or []:
            for it in sched.get("scheduleItems") or []:
                if it.get("status") in ("busy", "tentative", "oof"):
                    out.append((_gr_ts(it["start"]), _gr_ts(it["end"])))
        return out

    def _events(self, cal: str, t0: float, t1: float) -> List[EventView]:
        _, doc = self._call("GET", "/v1.0/me/calendarView", params={"startDateTime": ops.from_epoch(t0), "endDateTime": ops.from_epoch(t1), "$top": "250",
                                                                     "$expand": f"singleValueExtendedProperties($filter=id eq 'String {GRAPH_PS_PUBLIC} Name {KEY_PROPERTY}')"},
                            headers={"Prefer": 'outlook.timezone="UTC"'})
        return [self._view(d) for d in (doc or {}).get("value") or []]

    def _get(self, cal: str, event_id: str) -> Optional[EventView]:
        st, doc = self._call("GET", f"/v1.0/me/events/{event_id}", tolerate=(404,), headers={"Prefer": 'outlook.timezone="UTC"'},
                             params={"$expand": f"singleValueExtendedProperties($filter=id eq 'String {GRAPH_PS_PUBLIC} Name {KEY_PROPERTY}')"})
        return None if st == 404 else self._view(doc)

    def _find(self, cal: str, token: str) -> Optional[EventView]:
        _, doc = self._call("GET", "/v1.0/me/events", params={"$filter": f"singleValueExtendedProperties/any(ep: ep/id eq 'String {GRAPH_PS_PUBLIC} Name {KEY_PROPERTY}' and ep/value eq '{token}')",
                                                              "$top": "5"}, headers={"Prefer": 'outlook.timezone="UTC"'})
        items = (doc or {}).get("value") or []
        return self._view(items[0]) if items else None

    def _insert(self, cal: str, token: str, p: Mapping[str, Any]) -> EventView:
        props = [{"id": f"String {GRAPH_PS_PUBLIC} Name {KEY_PROPERTY}", "value": token}]
        if p.get("contact_ref"):
            props.append({"id": f"String {GRAPH_PS_PUBLIC} Name {CONTACT_PROPERTY}", "value": str(p["contact_ref"])})
        t0, t1 = self._window(p)
        body = {"subject": str(p.get("title") or "Appointment"), "start": self._dt(t0), "end": self._dt(t1), "showAs": "busy", "transactionId": token,
                "isReminderOn": False, "singleValueExtendedProperties": props, **({"location": {"displayName": str(p["location"])}} if p.get("location") else {})}     # no "attendees": Graph would send a meeting request
        _, doc = self._call("POST", "/v1.0/me/events", body=body, write=True)
        return self._view(doc)

    def _patch(self, cal: str, event_id: str, etag: str, start: float, end: float, tz: str) -> EventView:
        st, doc = self._call("PATCH", f"/v1.0/me/events/{event_id}", body={"start": self._dt(start), "end": self._dt(end)}, headers={"If-Match": etag} if etag else None,
                             tolerate=(412, 404), write=True)
        if st == 412:
            raise DefiniteFailure("the appointment was changed since it was last read", code="stale_etag")
        if st == 404:
            raise DefiniteFailure("that appointment is no longer on the calendar", code="event_gone")
        return self._view(doc)

    def _remove(self, cal: str, event_id: str, etag: str) -> bool:
        st, _ = self._call("DELETE", f"/v1.0/me/events/{event_id}", headers={"If-Match": etag} if etag else None, tolerate=(404, 412), write=True)
        if st == 412:
            raise DefiniteFailure("the appointment was changed since it was last read", code="stale_etag")
        return st != 404


ADAPTER_CLASSES: Dict[str, type] = {"google_calendar": GoogleCalendarAdapter, "microsoft_graph_calendar": GraphCalendarAdapter}
