"""Workflow W4: a qualified lead becomes an appointment on the person's calendar, on the outbound boundary.

    qualified lead -> availability read through the boundary (``calendar.availability.read``: free/busy only)
                   -> slots inside ``business.hours`` (length ``scheduling.slot_minutes``, ``scheduling.buffer`` kept clear) at reasonable hours in the lead's zone
                   -> an offer of those times to the lead (``comms.send``, class ``missing_info_request``: asking which time suits)
                   -> the lead's choice (a signed ``appointment.slot_chosen`` event, or a person's choice in Sidekick)
                   -> the booking: ``calendar.event.create``. The calendar is read AGAIN inside the effect under a lock; a time that is taken is refused with the
                      typed code ``slot_conflict`` and nothing is written; an unknown outcome is reconciled by reading the calendar for the effect's key before any retry
                   -> ``appointment.booked`` moves the opportunity (W1's ``convert``) and the ``Appointment`` business object is stored
                   -> the confirmation (``comms.send``, class ``appointment_confirmation``) and reminders (``appointment_reminder``) the person's consent, quiet hours
                      and a person's approval, or a standing policy, allow
                   -> cancel and reschedule, idempotent, with the same checks.

**The order differs from "message, then event" on purpose.** The confirmation is sent only after the time is held: a confirmation that the calendar then refuses
would tell a person about a booking that does not exist. The booking itself is an effect that needs a person's approval of exactly this time, or a terms grant for the
calendar connection; the confirmation needs the lead's consent and a person's approval of exactly that message, or a standing policy that covers its class.

Every effect is a gateway call (``GatewayCaller``): the worker, the scheduler, Sidekick and a mission node hold no provider client and no boundary reference, only the
gateway (except ``reconcile``, a read-only question the service hands in). Which connection plays the ``calendar`` role is the route (``W1Store.set_route``), not
the workflow's business; nothing here knows a provider, a mode or a connectivity service.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ._sqlite import SqliteFile
from . import calendar_ops
from .context_keys import normalize_hours, normalize_quiet_hours
from .durable_inbox import ClaimedEvent
from .outbound import effect_id_for
from .proposals import earliest_send_time
from .scheduling import propose_slots_tz, reminder_times
from .w1 import GatewayCaller, W1Store, _brief, _result

DEFINITION: Dict[str, Any] = {
    "id": "w4.lead-to-appointment", "version": 1, "title": "Qualified lead, availability, proposed times, booking, confirmation, reminders",
    "steps": [
        {"step": "availability", "capability": "calendar.availability.read", "role": "calendar"},
        {"step": "offer", "capability": "comms.send", "role": "messaging.email"},
        {"step": "book", "capability": "calendar.event.create", "role": "calendar"},
        {"step": "convert", "capability": "crm.opportunity.update_stage", "role": "crm"},
        {"step": "confirm", "capability": "comms.send", "role": "messaging.email"},
        {"step": "remind", "capability": "comms.send", "role": "messaging.email"},
        {"step": "reschedule", "capability": "calendar.event.reschedule", "role": "calendar"},
        {"step": "cancel", "capability": "calendar.event.cancel", "role": "calendar"},
    ],
    "context": {"scheduling": "operations.scheduling", "comms": "operations.customer_comms"},
}

#: lead states from which a person can be offered times
SCHEDULABLE_LEAD_STATES = ("qualified", "contacted")
ACTIVE = ("scheduled", "confirmed")                      # the time is held on the calendar
OPEN = ("proposed", "slot_chosen", "booking", "booking_unknown", "booking_absent", "booking_refused", "conflict", "scheduled", "confirmed", "needs_attention", "cancelling", "rescheduling")
DONE = ("cancelled", "cancelled_externally", "declined", "expired")
#: a refusal of the booking that a retry can cure by itself (a new key, a short time later); everything else waits for a person
TRANSIENT_CODES = ("lock_contended", "provider_throttled")
MAX_AUTO_ATTEMPTS = 3
PROTOCOLS = ("webhook", "scheduler", "sidekick", "mission", "rest", "mcp")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS appointments(
  appointment_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, lead_id TEXT NOT NULL, email TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, code TEXT NOT NULL DEFAULT '',
  proposal_no INTEGER NOT NULL DEFAULT 1, proposal TEXT NOT NULL DEFAULT '', slot_start REAL, slot_end REAL, attendee_zone TEXT NOT NULL DEFAULT '', business_zone TEXT NOT NULL DEFAULT '',
  buffer_minutes INTEGER NOT NULL DEFAULT 0, binding_id TEXT NOT NULL DEFAULT '', event_ref TEXT NOT NULL DEFAULT '', etag TEXT NOT NULL DEFAULT '',
  create_attempt INTEGER NOT NULL DEFAULT 1, create_effect TEXT NOT NULL DEFAULT '', change_effect TEXT NOT NULL DEFAULT '', pending_start REAL,
  converted INTEGER NOT NULL DEFAULT 0, reschedules INTEGER NOT NULL DEFAULT 0, cancel_reason TEXT NOT NULL DEFAULT '', object TEXT NOT NULL DEFAULT '',
  consent_purpose TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL);
CREATE INDEX IF NOT EXISTS appointments_lead ON appointments(tenant, lead_id);
CREATE INDEX IF NOT EXISTS appointments_email ON appointments(tenant, email);
CREATE TABLE IF NOT EXISTS msgs(
  id TEXT PRIMARY KEY, tenant TEXT NOT NULL, appointment_id TEXT NOT NULL, kind TEXT NOT NULL, slot_start REAL, effect_id TEXT NOT NULL, args TEXT NOT NULL,
  not_before REAL NOT NULL, state TEXT NOT NULL, code TEXT NOT NULL DEFAULT '', receipt TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS msgs_apt ON msgs(tenant, appointment_id);
CREATE TABLE IF NOT EXISTS timeline(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, appointment_id TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL);
"""


def iso(ts: Optional[float]) -> str:
    return "" if ts is None else _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class W4Store:
    """The workflow's own ledger: appointments, the messages planned for them (offer, confirmation, reminders, notices) and the timeline a screen shows."""

    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _SCHEMA, what="W4 ledger")

    def close(self) -> None:
        self._db.close()

    # appointments ─────────────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _apt(r) -> dict:
        d = dict(r)
        d["proposal"] = json.loads(d["proposal"]) if d["proposal"] else None
        d["object"] = json.loads(d["object"]) if d["object"] else None
        return d

    def appointment(self, apt_id: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM appointments WHERE appointment_id=?", (apt_id,)).fetchone()
        return self._apt(r) if r else None

    def appointments(self, tenant: str, *, state: str = "", lead_id: str = "", email: str = "") -> List[dict]:
        q, a = "SELECT * FROM appointments WHERE tenant=?", [tenant]
        for col, v in (("state", state), ("lead_id", lead_id), ("email", email.lower())):
            if v:
                q, a = q + f" AND {col}=?", a + [v]
        with self._db.tx() as c:
            return [self._apt(r) for r in c.execute(q + " ORDER BY created, appointment_id", a)]

    def add_appointment(self, row: Mapping[str, Any]) -> bool:
        cols = ", ".join(row)
        with self._db.tx() as c:
            cur = c.execute(f"INSERT OR IGNORE INTO appointments({cols}) VALUES({','.join('?' * len(row))})", [json.dumps(v, sort_keys=True, default=str) if k in ("proposal", "object") and v is not None else v for k, v in row.items()])
            return cur.rowcount == 1

    def update_appointment(self, apt_id: str, **kw: Any) -> None:
        kw["updated"] = self.clock()
        cols = {k: (json.dumps(v, sort_keys=True, default=str) if k in ("proposal", "object") and v is not None else v) for k, v in kw.items()}
        with self._db.tx() as c:
            c.execute(f"UPDATE appointments SET {', '.join(k + '=?' for k in cols)} WHERE appointment_id=?", (*cols.values(), apt_id))

    def by_effect(self, effect_id: str) -> Tuple[str, Optional[dict]]:
        """What an effect id belongs to: ``("message", msg)``, ``("booking"|"change", appointment)`` or ``("", None)``."""
        with self._db.tx() as c:
            m = c.execute("SELECT * FROM msgs WHERE effect_id=?", (effect_id,)).fetchone()
            if m is not None:
                return "message", self._msg(m)
            a = c.execute("SELECT * FROM appointments WHERE create_effect=?", (effect_id,)).fetchone()
            if a is not None:
                return "booking", self._apt(a)
            a = c.execute("SELECT * FROM appointments WHERE change_effect=?", (effect_id,)).fetchone()
            if a is not None:
                return "change", self._apt(a)
        return "", None

    # messages ─────────────────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _msg(r) -> dict:
        d = dict(r)
        d["args"] = json.loads(d["args"])
        d["receipt"] = json.loads(d["receipt"]) if d["receipt"] else None
        return d

    def add_msg(self, mid: str, tenant: str, apt_id: str, kind: str, slot_start: Optional[float], args: Mapping[str, Any], not_before: float, state: str = "queued") -> bool:
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO msgs(id,tenant,appointment_id,kind,slot_start,effect_id,args,not_before,state,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (mid, tenant, apt_id, kind, slot_start, effect_id_for(tenant, str(args["binding_id"]), str(args["idempotency_key"])), json.dumps(dict(args), sort_keys=True),
                             not_before, state, self.clock()))
            return cur.rowcount == 1

    def msg(self, mid: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM msgs WHERE id=?", (mid,)).fetchone()
        return self._msg(r) if r else None

    def msgs(self, tenant: str, *, apt_id: str = "", kind: str = "", state: str = "") -> List[dict]:
        q, a = "SELECT * FROM msgs WHERE tenant=?", [tenant]
        for col, v in (("appointment_id", apt_id), ("kind", kind), ("state", state)):
            if v:
                q, a = q + f" AND {col}=?", a + [v]
        with self._db.tx() as c:
            return [self._msg(r) for r in c.execute(q + " ORDER BY created, id", a)]

    def update_msg(self, mid: str, **kw: Any) -> None:
        cols = {k: (json.dumps(v, sort_keys=True, default=str) if k == "receipt" and v is not None else v) for k, v in kw.items()}
        with self._db.tx() as c:
            c.execute(f"UPDATE msgs SET {', '.join(k + '=?' for k in cols)} WHERE id=?", (*cols.values(), mid))

    # timeline ─────────────────────────────────────────────────────────────────────────────────────────
    def note(self, tenant: str, apt_id: str, kind: str, **detail: Any) -> None:
        with self._db.tx() as c:
            c.execute("INSERT INTO timeline(tenant,appointment_id,kind,detail,at) VALUES(?,?,?,?,?)", (tenant, apt_id, kind, json.dumps(detail, sort_keys=True, default=str), self.clock()))

    def timeline(self, tenant: str, apt_id: str = "") -> List[dict]:
        with self._db.tx() as c:
            q, a = ("SELECT * FROM timeline WHERE tenant=? AND appointment_id=? ORDER BY seq", (tenant, apt_id)) if apt_id else ("SELECT * FROM timeline WHERE tenant=? ORDER BY seq", (tenant,))
            return [{"seq": r["seq"], "appointment_id": r["appointment_id"], "kind": r["kind"], "detail": json.loads(r["detail"]), "at": r["at"]} for r in c.execute(q, a)]


class AppointmentDirectory:
    """The standing authorizer's ``RecipientDirectory`` for ``appointment_participants`` (someone with an appointment that is held on the calendar) and
    ``inbound_leads`` (W1's: someone who sent a verified enquiry and is not parked or opted out)."""

    def __init__(self, store: W4Store, leads: Any = None) -> None:
        self.store, self.leads = store, leads

    def member(self, tenant: str, subject: str, selector: str) -> bool:
        if selector == "appointment_participants":
            return any(a["state"] in ACTIVE + ("cancelling", "rescheduling") for a in self.store.appointments(tenant, email=subject.strip().lower()))
        return bool(self.leads is not None and self.leads.member(tenant, subject, selector))


@dataclass
class W4Config:
    tenant: str
    #: the standing policy a routine OFFER of times may run under ("" = each offer waits for a person); class ``missing_info_request``, selector ``inbound_leads``
    offer_policy_id: str = ""
    #: the standing policy a confirmation, a reminder or a notice may run under ("" = each waits for a person); classes ``appointment_confirmation`` and
    #: ``appointment_reminder``, selector ``appointment_participants``
    appointment_policy_id: str = ""
    #: a terms grant for calendar writes of the calendar connection ("" = each booking, move or cancellation waits for a person)
    calendar_grant_id: str = ""
    worker_subject: str = "worker:w1"
    calendar_id: str = ""                    # the provider's calendar id ("" = the connection's default calendar)
    consent_purpose: str = "service"         # the purpose a message about an appointment is sent under (a routine class allows ``appointment`` and ``service``)
    lead_times_h: Tuple[float, ...] = (24.0, 1.0)
    days_ahead: int = 14
    offer_count: int = 4
    notice_minutes: int = 60
    attendee_hours: Tuple[str, str] = ("08:00", "20:00")
    send_offer: bool = True
    notify_on_cancel: bool = True


class SchedulingWorker:
    def __init__(self, *, config: W4Config, store: W4Store, leads: W1Store, call: GatewayCaller, consent: Any, context: Callable[..., Any],
                 convert: Optional[Callable[..., Any]] = None, reconcile: Optional[Callable[[str], Mapping[str, Any]]] = None,
                 receipt: Optional[Callable[[str], Mapping[str, Any]]] = None, clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.store, self.leads, self.call, self.consent, self.context, self.clock = config, store, leads, call, consent, context, clock
        self.convert, self.reconcile, self.receipt = convert, reconcile, receipt      # reconcile and receipt are read-only questions the service hands in: what the calendar says, and what the boundary recorded

    # ── plumbing ─────────────────────────────────────────────────────────────────────────────────────
    def _route(self, role: str) -> str:
        return self.leads.route(self.cfg.tenant, role)

    def _gw(self, protocol: str, cap: str, args: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
        return _result(self.call(protocol, self.cfg.worker_subject, self.cfg.tenant, cap, dict(args)))

    def _note(self, a: Mapping[str, Any], kind: str, **d: Any) -> None:
        self.store.note(self.cfg.tenant, a["appointment_id"], kind, **d)

    def _get(self, apt_id: str) -> dict:
        a = self.store.appointment(apt_id)
        if a is None:
            raise KeyError(apt_id)
        return a

    def _values(self, capability: str, facts: Optional[Mapping[str, Any]] = None) -> Tuple[Any, Dict[str, Any]]:
        res = self.context(capability, facts) if facts is not None else self.context(capability)
        return res, dict(getattr(res, "values", {}) or {})

    def _quiet(self) -> Optional[Dict[str, str]]:
        _, v = self._values("operations.customer_comms")
        try:
            return normalize_quiet_hours(v["comms.quiet_hours"]) if v.get("comms.quiet_hours") else None
        except Exception:  # noqa: BLE001 - a constraint that cannot be used is not ignored: no send time is found and the message waits for a person
            return {"start": "00:00", "end": "23:59", "timezone": "UTC"}

    @staticmethod
    def _first(lead: Mapping[str, Any]) -> str:
        return (lead.get("name") or "there").split(" ")[0]

    # ── the lead becomes an appointment to be offered ───────────────────────────────────────────────
    def propose(self, lead_id: str, *, protocol: str = "webhook") -> Optional[dict]:
        """Read the calendar, propose slots inside the person's hours at reasonable hours for the lead, and offer them. Idempotent: a lead with an appointment in progress
        gets that one back. Nothing is invented: no hours, no calendar connection, no readable calendar, no slot in common: no proposal, with the reason on the timeline."""
        t = self.cfg.tenant
        lead = self.leads.lead(lead_id)
        if lead is None:
            raise KeyError(lead_id)
        live = [a for a in self.store.appointments(t, lead_id=lead_id) if a["state"] not in DONE]
        if live:
            return live[-1]
        if lead["state"] not in SCHEDULABLE_LEAD_STATES:
            self.store.note(t, f"lead:{lead_id}", "not_schedulable", lead_state=lead["state"])
            return None
        bid = self._route("calendar")
        if not bid:
            self.store.note(t, f"lead:{lead_id}", "calendar_not_routed")
            return None
        n = len(self.store.appointments(t, lead_id=lead_id)) + 1
        apt_id = f"apt-{hashlib.sha256(f'{t}|{lead_id}'.encode()).hexdigest()[:10]}-{n}"
        now = self.clock()
        tz = str(lead["fields"].get("timezone") or "")
        slots = self._slots(apt_id, lead, bid, now, protocol, tz)
        if slots is None:
            return None
        row = dict(appointment_id=apt_id, tenant=t, lead_id=lead_id, email=lead["email"].lower(), name=lead["name"], state="proposed", proposal_no=1, proposal=slots, attendee_zone=tz,
                   business_zone=slots["slots"][0]["business_zone"], buffer_minutes=slots["buffer_minutes"], binding_id=bid, consent_purpose=self.cfg.consent_purpose, created=now, updated=now)
        self.store.add_appointment(row)
        self._note(row, "slots_proposed", slots=[s["local"] for s in slots["slots"]], attendee=[(s["attendees"][0]["local"] if s["attendees"] else "") for s in slots["slots"]],
                   provenance_entries=[e["key"] for e in slots["provenance"]["entries"]])
        if self.cfg.send_offer:
            self._plan_offer(self._get(apt_id), now, protocol)
        return self._get(apt_id)

    def _slots(self, apt_id: str, lead: Mapping[str, Any], bid: str, now: float, protocol: str, tz: str, *, extra_busy_ok: Sequence[Tuple[float, float]] = ()) -> Optional[dict]:
        t = self.cfg.tenant
        end = now + (self.cfg.days_ahead + 2) * 86400
        kind, rc = self._gw(protocol, "calendar.availability.read", dict(binding_id=bid, start=iso(now), end=iso(end), **({"calendar_id": self.cfg.calendar_id} if self.cfg.calendar_id else {})))
        if kind != "done" or rc.get("state") != "read":
            self.store.note(t, apt_id if self.store.appointment(apt_id) else f"lead:{lead['lead_id']}", "availability_unavailable", code=rc.get("code") or rc.get("state"))
            return None
        busy = [(calendar_ops.epoch(calendar_ops.instant(b["start"])), calendar_ops.epoch(calendar_ops.instant(b["end"]))) for b in rc["data"]["busy"]]
        for s0, s1 in extra_busy_ok:                                   # the appointment's own current time is not "busy" when it is being moved
            busy = [(a, b) for a, b in busy if not (abs(a - s0) < 1 and abs(b - s1) < 1)]
        res, _ = self._values("operations.scheduling", {"customer.timezone": tz} if tz else {})
        people = [{"id": lead["lead_id"], "timezone": tz}] if tz else []
        out = propose_slots_tz(res, now=now, busy=busy, facts={"customer.timezone": tz} if tz else {}, attendees=people, count=self.cfg.offer_count, days_ahead=self.cfg.days_ahead,
                               notice_minutes=self.cfg.notice_minutes, attendee_hours=self.cfg.attendee_hours)
        if not out["slots"]:
            self.store.note(t, f"lead:{lead['lead_id']}", "slots_not_proposed", blocked=out["blocked"])
            return None
        return out

    # ── messages ─────────────────────────────────────────────────────────────────────────────────────
    def _policy_for(self, kind: str) -> str:
        """The standing policy a message may run under. A notice (a cancellation) is always a person's decision: it is not a routine confirmation of something held."""
        return self.cfg.offer_policy_id if kind == "offer" else "" if kind == "notice" else self.cfg.appointment_policy_id

    def _message_args(self, a: Mapping[str, Any], kind: str, key: str, body: str, klass: str) -> Dict[str, Any]:
        route = self._route("messaging.email")
        grant = self._policy_for(kind)
        return dict(binding_id=route, subject=a["email"], channel="email", purpose=a["consent_purpose"] or self.cfg.consent_purpose, message_class=klass, body=body, idempotency_key=key,
                    lead_ref=a["lead_id"], **({"grant_id": grant} if grant else {}))

    def _when(self, a: Mapping[str, Any], now: float) -> Optional[float]:
        """The first moment a message to this person may go (outside their quiet hours), or ``None`` when there is none to be found (their zone is not known and the
        quiet hours are in it): then nothing is planned, and the timeline says so."""
        at, _ = earliest_send_time(now, hours=None, quiet=self._quiet(), recipient_zone=a["attendee_zone"])
        return None if at is None else float(at)

    def _local(self, ts: float, zone: str) -> str:
        from zoneinfo import ZoneInfo   # noqa: PLC0415
        z = ZoneInfo(zone) if zone else _dt.timezone.utc
        return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).astimezone(z).strftime("%A %d %B %Y, %H:%M %Z")

    def _plan_offer(self, a: dict, now: float, protocol: str) -> None:
        slots = a["proposal"]["slots"]
        zone = a["attendee_zone"]
        lines = "\n".join(f"- {self._local(s['start'], zone)}" for s in slots)
        body = (f"Hello {self._first({'name': a['name']})}, thanks for your enquiry. These times are free for a {a['proposal']['slot_minutes']}-minute call"
                f"{' (shown in your time zone, ' + zone + ')' if zone else ' (in UTC)'}:\n{lines}\nReply with the time that suits you and we will book it.")
        key = f"w4-{a['appointment_id']}-offer-{a['proposal_no']}"
        args = self._message_args(a, "offer", key, body, "missing_info_request")
        if not args["binding_id"]:
            self._note(a, "offer_not_routed")
            return
        mid = key
        when = self._when(a, now)
        if when is None:
            self._note(a, "offer_blocked", code="no_send_time")
            return
        if self.store.add_msg(mid, self.cfg.tenant, a["appointment_id"], "offer", None, args, when):
            self._note(a, "offer_planned", not_before=iso(when), standing=bool(args.get("grant_id")))
        self.dispatch(mid, protocol=protocol)

    def dispatch(self, mid: str, *, protocol: str) -> Optional[dict]:
        """Send (or park for approval) one planned message through the gateway, when it is due. Re-reads everything at the moment it is due: the route, whether the
        appointment still stands, and the person's consent (an opt-out after approval stops it here and again in the guard at execution)."""
        t = self.cfg.tenant
        m = self.store.msg(mid)
        if m is None or m["state"] not in ("queued", "awaiting_approval"):
            return m
        a = self._get(m["appointment_id"])
        if m["kind"] in ("reminder", "confirmation") and (a["state"] not in ACTIVE or (m["slot_start"] is not None and abs(a["slot_start"] - m["slot_start"]) > 1)):
            self.store.update_msg(mid, state="superseded", code="appointment_changed")
            self._note(a, f"{m['kind']}_superseded", why=a["state"])
            return self.store.msg(mid)
        if m["kind"] == "offer" and (a["state"] != "proposed" or a["proposal_no"] != int(m["id"].rsplit("-", 1)[1])):
            self.store.update_msg(mid, state="superseded", code="appointment_changed")
            return self.store.msg(mid)
        if m["not_before"] > self.clock():
            return m
        route = self._route("messaging.email")
        if m["args"]["binding_id"] != route:
            self.store.update_msg(mid, state="superseded", code="route_changed")
            self._note(a, f"{m['kind']}_superseded", old=m["args"]["binding_id"], new=route)
            return self.store.msg(mid)
        v = self.consent.check(t, a["email"], "email", m["args"]["purpose"], binding_id=route)
        if not v.allowed:
            self.store.update_msg(mid, state="stopped", code=f"consent_{v.reason}")
            self._note(a, f"{m['kind']}_stopped", code=f"consent_{v.reason}")
            return self.store.msg(mid)
        kind, rc = self._gw(protocol, "comms.send", m["args"])
        return self._record_msg(mid, a, kind, rc)

    def _record_msg(self, mid: str, a: Mapping[str, Any], kind: str, rc: Dict[str, Any]) -> dict:
        m = self.store.msg(mid)
        if kind == "pending":
            self.store.update_msg(mid, state="awaiting_approval")
            self._note(a, f"{m['kind']}_awaiting_approval", effect=m["effect_id"])
        elif kind == "done":
            state = {"sent": "sent", "confirmed": "sent", "unknown_outcome": "outcome_unknown", "refused": "refused", "failed": "failed"}.get(rc.get("state"), "failed")
            self.store.update_msg(mid, state=state, code=rc.get("code", ""), receipt=rc)
            self._note(a, f"{m['kind']}_{state}", code=rc.get("code"), receipt=_brief(rc))
            if state == "sent" and m["kind"] == "confirmation":
                fresh = self._get(a["appointment_id"])
                if fresh["state"] == "scheduled":
                    self.store.update_appointment(a["appointment_id"], state="confirmed")
                    self._refresh_object(a["appointment_id"])
        else:
            self.store.update_msg(mid, state="failed", code=rc.get("code", "error"))
            self._note(a, f"{m['kind']}_failed", code=rc.get("code"))
        return self.store.msg(mid)

    # ── the choice and the booking ───────────────────────────────────────────────────────────────────
    def choose(self, apt_id: str, slot_start: float, *, by: str = "lead", protocol: str = "webhook", consent: Optional[Mapping[str, Sequence[str]]] = None) -> dict:
        """A time is chosen from what was proposed (by the lead, in a signed event, or by a person in Sidekick). A time that was not offered, or has passed, is refused.
        What the lead's form said about consent is recorded once, as a consent record (nothing is inferred)."""
        a = self._get(apt_id)
        if a["state"] in ("slot_chosen", "booking", "booking_unknown") or a["state"] in ACTIVE:
            return a                                                       # a second choice of an appointment that is being booked or held changes nothing: reschedule is its own step
        if a["state"] not in ("proposed", "conflict"):
            self._note(a, "choice_refused", state=a["state"])
            return a
        offered = {round(s["start"]): s for s in (a["proposal"] or {}).get("slots", [])}
        s = offered.get(round(slot_start))
        if s is None:
            self._note(a, "choice_refused", why="slot_not_offered", slot=iso(slot_start))
            return a
        if s["start"] < self.clock():
            self._note(a, "choice_refused", why="slot_in_the_past", slot=iso(slot_start))
            return a
        for channel, purposes in (consent or {}).items():
            for purpose in purposes or ():
                if not self.consent.check(self.cfg.tenant, a["email"], channel, purpose).allowed:
                    try:
                        self.consent.grant(self.cfg.tenant, a["email"], channel, purpose, source="booking_form", evidence_ref=a["appointment_id"], captured_via=self._route("messaging.email"))
                    except Exception:  # noqa: BLE001 - a suppression recorded earlier stays in force; the guard says so at send time
                        pass
        self.store.update_appointment(apt_id, state="slot_chosen", slot_start=s["start"], slot_end=s["end"], binding_id=self._route("calendar") or a["binding_id"])
        self._note(a, "slot_chosen", by=by, slot=iso(s["start"]), local=s["local"])
        return self.advance(apt_id, protocol=protocol)

    def _book_args(self, a: Mapping[str, Any]) -> Dict[str, Any]:
        grant = self.cfg.calendar_grant_id
        first = self._first(a)
        return dict(binding_id=a["binding_id"], start=iso(a["slot_start"]), end=iso(a["slot_end"]), title=f"Call with {first}"[:80], contact_ref=a["lead_id"], timezone=a["business_zone"] or "UTC",
                    buffer_minutes=a["buffer_minutes"], appointment_id=a["appointment_id"], idempotency_key=self._create_key(a), **({"calendar_id": self.cfg.calendar_id} if self.cfg.calendar_id else {}),
                    **({"grant_id": grant} if grant else {}))

    @staticmethod
    def _create_key(a: Mapping[str, Any]) -> str:
        return f"w4-{a['appointment_id']}-create-{a['proposal_no']}-{int(a['slot_start'])}-{a['create_attempt']}"

    def advance(self, apt_id: str, *, protocol: str = "webhook") -> dict:
        """The step machine (idempotent: safe after an approval, a restart or a retry)."""
        a = self._get(apt_id)
        if a["state"] in ("slot_chosen", "booking"):
            cur = self._route("calendar")
            if cur and cur != a["binding_id"]:                                     # the calendar connection was switched: what was approved or granted was for the old one
                self.store.update_appointment(apt_id, binding_id=cur, create_attempt=a["create_attempt"] + 1, state="slot_chosen")
                self._note(a, "booking_rerouted", old=a["binding_id"], new=cur)
                a = self._get(apt_id)
            self._book(a, protocol)
            a = self._get(apt_id)
        if a["state"] == "booking_unknown":
            self._settle_unknown(a, protocol)                                          # a gateway call for the same key: it sends nothing, it learns what a reconcile (the person's or the scheduler's) found
            a = self._get(apt_id)
        if a["state"] in ACTIVE + ("needs_attention",) and a["event_ref"]:
            self._after_booked(a, protocol)
        elif a["state"] in ("cancelling", "rescheduling"):
            self._resume_change(a, protocol)
        return self._get(apt_id)

    def _book(self, a: dict, protocol: str) -> None:
        args = self._book_args(a)
        eid = effect_id_for(self.cfg.tenant, args["binding_id"], args["idempotency_key"])
        self.store.update_appointment(a["appointment_id"], create_effect=eid)
        kind, rc = self._gw(protocol, "calendar.event.create", args)
        aid = a["appointment_id"]
        if kind == "pending":
            self.store.update_appointment(aid, state="booking")
            if not self._noted(aid, "booking_awaiting_approval", effect=eid):
                self._note(a, "booking_awaiting_approval", effect=eid, slot=iso(a["slot_start"]))
            return
        if kind == "done" and rc.get("state") in ("sent", "confirmed") and rc.get("executed"):
            self._booked(a, rc, protocol)
        elif kind == "done" and rc.get("state") == "unknown_outcome":
            self.store.update_appointment(aid, state="booking_unknown", code="outcome_unknown")
            self._note(a, "booking_outcome_unknown", effect=eid)
        elif kind == "done" and rc.get("code") == "slot_conflict":
            self.store.update_appointment(aid, state="conflict", code="slot_conflict")
            self._note(a, "slot_conflict", slot=iso(a["slot_start"]), receipt=_brief(rc))
            self._repropose(self._get(aid), protocol)
        elif kind == "done" and rc.get("code") == "absent_at_reconcile":
            self.store.update_appointment(aid, state="booking_absent", code="absent_at_reconcile")
            self._note(a, "booking_absent", effect=eid)
        elif kind == "done" and rc.get("code") in ("approval_rejected", "approval_revoked"):
            self.store.update_appointment(aid, state="declined", code=rc["code"])
            self._note(a, "booking_declined", code=rc["code"])
        elif kind == "done" and rc.get("code") in TRANSIENT_CODES and a["create_attempt"] < MAX_AUTO_ATTEMPTS:
            self.store.update_appointment(aid, state="slot_chosen", create_attempt=a["create_attempt"] + 1, code=rc["code"])
            self._note(a, "booking_will_retry", code=rc["code"], attempt=a["create_attempt"] + 1)
        else:
            code = rc.get("code") or rc.get("state") or "error"
            self.store.update_appointment(aid, state="booking_refused", code=code)
            self._note(a, "booking_refused", code=code, receipt=_brief(rc))

    def _booked(self, a: dict, rc: Mapping[str, Any], protocol: str) -> None:
        aid = a["appointment_id"]
        self.store.update_appointment(aid, state="scheduled", event_ref=rc.get("provider_ref", ""), code="")
        self._note(a, "booked", event=rc.get("provider_ref"), slot=iso(a["slot_start"]), receipt=_brief(rc))
        self._refresh_object(aid)

    def _repropose(self, a: dict, protocol: str) -> None:
        """The chosen time was taken: read the calendar again and offer the next free times, once per conflict."""
        lead = self.leads.lead(a["lead_id"])
        now = self.clock()
        slots = self._slots(a["appointment_id"], lead, a["binding_id"], now, protocol, a["attendee_zone"])
        if slots is None:
            self._note(a, "no_further_times")
            return
        self.store.update_appointment(a["appointment_id"], state="proposed", proposal=slots, proposal_no=a["proposal_no"] + 1, slot_start=None, slot_end=None, create_attempt=1)
        self._note(a, "slots_proposed", slots=[s["local"] for s in slots["slots"]], again=True)
        if self.cfg.send_offer:
            self._plan_offer(self._get(a["appointment_id"]), now, protocol)

    def retry(self, apt_id: str, *, by: str, protocol: str = "sidekick") -> dict:
        """A person asks for a refused or absent booking to be tried again: a new attempt, a new key. (A kill switch is never lifted by a retry: the guard decides.)"""
        a = self._get(apt_id)
        if a["state"] in ("booking_refused", "booking_absent") and a["slot_start"]:
            self.store.update_appointment(apt_id, state="slot_chosen", create_attempt=a["create_attempt"] + 1, code="")
            self._note(a, "booking_retried", by=by)
        return self.advance(apt_id, protocol=protocol)

    # ── after the time is held: verify, convert, confirm, remind ────────────────────────────────────
    def _after_booked(self, a: dict, protocol: str) -> None:
        t, aid = self.cfg.tenant, a["appointment_id"]
        if not a["object"]:
            self._refresh_object(aid)
        if a["converted"] == 0 and self.convert is not None:
            lead = self.leads.lead(a["lead_id"])
            if lead is None or not lead["opp_ref"]:
                self.store.update_appointment(aid, converted=2)
                self._note(a, "no_opportunity_to_move")
            else:
                rc = self.convert({"type": "appointment.booked", "email": a["email"], "event_id": f"{aid}-booked-{a['proposal_no']}"}, protocol=protocol)
                if rc and rc.get("executed"):
                    self.store.update_appointment(aid, converted=1)
                    self._note(a, "opportunity_moved", receipt=_brief(rc))
        if not [m for m in self.store.msgs(t, apt_id=aid, kind="confirmation") if m["slot_start"] and abs(m["slot_start"] - a["slot_start"]) < 1]:
            self._plan_confirmation(self._get(aid), protocol)                          # one confirmation per time the appointment has been held at
        for m in self.store.msgs(t, apt_id=aid, state="awaiting_approval"):
            self.dispatch(m["id"], protocol=protocol)
        a = self._get(aid)
        if not [m for m in self.store.msgs(t, apt_id=aid, kind="reminder") if m["slot_start"] and abs(m["slot_start"] - a["slot_start"]) < 1] and a["state"] in ACTIVE:
            self._plan_reminders(a, protocol)

    def verify(self, apt_id: str, *, protocol: str = "webhook") -> dict:
        """Read the appointment from the calendar and say whether it is still there, where, and whether another booking now overlaps it. Reading changes nothing."""
        a = self._get(apt_id)
        if not a["event_ref"]:
            return {"found": False, "status": "no_event"}
        kind, rc = self._gw(protocol, "calendar.event.read", dict(binding_id=a["binding_id"], event_ref=a["event_ref"], buffer_minutes=a["buffer_minutes"],
                                                                 **({"calendar_id": self.cfg.calendar_id} if self.cfg.calendar_id else {})))
        return dict(rc.get("data") or {}) if kind == "done" and rc.get("state") == "read" else {"found": None, "status": "unreadable", "code": rc.get("code")}

    def _plan_confirmation(self, a: dict, protocol: str) -> None:
        zone = a["attendee_zone"]
        when = f"{self._local(a['slot_start'], zone)}" + (f" (your time zone, {zone})" if zone else " (UTC)")
        body = (f"Hello {self._first({'name': a['name']})}, your {int((a['slot_end'] - a['slot_start']) // 60)}-minute call is booked for {when}. "
                f"If that no longer suits, reply and we will find another time.")
        key = f"w4-{a['appointment_id']}-confirm-{a['proposal_no']}-{int(a['slot_start'])}"
        args = self._message_args(a, "confirmation", key, body, "appointment_confirmation")
        if not args["binding_id"]:
            self._note(a, "confirmation_not_routed")
            return
        when = self._when(a, self.clock())
        if when is None:
            if not self._noted(a["appointment_id"], "confirmation_blocked"):
                self._note(a, "confirmation_blocked", code="no_send_time")
            return
        if self.store.add_msg(key, self.cfg.tenant, a["appointment_id"], "confirmation", a["slot_start"], args, when):
            self._note(a, "confirmation_planned", standing=bool(args.get("grant_id")))
        self.dispatch(key, protocol=protocol)

    def _plan_reminders(self, a: dict, protocol: str) -> None:
        quiet = self._quiet()
        plans = reminder_times(a["slot_start"], now=self.clock(), lead_times_h=self.cfg.lead_times_h, quiet=quiet, recipient_zone=a["attendee_zone"])
        zone = a["attendee_zone"]
        for p in plans:
            h = int(round((a["slot_start"] - p["target"]) / 3600))
            key = f"w4-{a['appointment_id']}-reminder-{int(a['slot_start'])}-{h}h"
            body = (f"Reminder: your call is on {self._local(a['slot_start'], zone)}" + (f" ({zone})" if zone else " (UTC)") + ". Reply if you need to change it.")
            args = self._message_args(a, "reminder", key, body, "appointment_reminder")
            if not args["binding_id"]:
                continue
            if p["status"] == "skipped":
                if self.store.add_msg(key, self.cfg.tenant, a["appointment_id"], "reminder", a["slot_start"], args, p["target"], state="skipped"):
                    self.store.update_msg(key, code=p["reason"])
                    self._note(a, "reminder_skipped", hours_before=h, why=p["reason"])
                continue
            if self.store.add_msg(key, self.cfg.tenant, a["appointment_id"], "reminder", a["slot_start"], args, p["send_at"]):
                self._note(a, "reminder_planned", hours_before=h, send_at=iso(p["send_at"]), moved_earlier=p["send_at"] < p["target"])

    # ── cancel and reschedule ────────────────────────────────────────────────────────────────────────
    def cancel(self, apt_id: str, *, reason: str = "", by: str = "person", protocol: str = "sidekick") -> dict:
        """Release the appointment. Idempotent: cancelling what is cancelled changes nothing and sends nothing again. What was waiting for it (reminders, an unsent
        confirmation, an offer) is superseded; the lead is told by a notice that goes through the same checks as any message."""
        a = self._get(apt_id)
        if a["state"] in DONE:
            return a
        aid = a["appointment_id"]
        if not a["event_ref"] and a["state"] not in ("booking_unknown",):
            self.store.update_appointment(aid, state="cancelled", cancel_reason=reason[:200])
            self._supersede(a, "cancelled")
            self._note(a, "cancelled", by=by, reason=reason, event=False)
            return self._get(aid)
        key = f"w4-{aid}-cancel-{int(a['slot_start'] or 0)}"
        args = dict(binding_id=a["binding_id"], event_ref=a["event_ref"], reason=(reason or "cancelled")[:300], idempotency_key=key, appointment_id=aid,
                    **({"calendar_id": self.cfg.calendar_id} if self.cfg.calendar_id else {}), **({"grant_id": self.cfg.calendar_grant_id} if self.cfg.calendar_grant_id else {}))
        self.store.update_appointment(aid, change_effect=effect_id_for(self.cfg.tenant, args["binding_id"], key), cancel_reason=reason[:200])
        return self._cancel_step(a, args, by, protocol)

    def _cancel_step(self, a: dict, args: Mapping[str, Any], by: str, protocol: str) -> dict:
        aid = a["appointment_id"]
        kind, rc = self._gw(protocol, "calendar.event.cancel", args)
        if kind == "pending":
            self.store.update_appointment(aid, state="cancelling")
            if not self._noted(aid, "cancel_awaiting_approval", effect=self._get(aid)["change_effect"]):
                self._note(a, "cancel_awaiting_approval", effect=self._get(aid)["change_effect"])
        elif kind == "done" and rc.get("state") in ("sent", "confirmed"):
            self.store.update_appointment(aid, state="cancelled")
            self._supersede(a, "cancelled")
            self._note(a, "cancelled", by=by, reason=self._get(aid)["cancel_reason"], event=True, receipt=_brief(rc))
            self._refresh_object(aid)
            if self.cfg.notify_on_cancel:
                self._plan_notice(self._get(aid), protocol)
        elif kind == "done" and rc.get("code") in ("approval_rejected", "approval_revoked"):
            fresh = self._get(aid)
            self.store.update_appointment(aid, state="scheduled" if fresh["event_ref"] else fresh["state"], code=rc["code"])
            self._note(a, "cancel_declined", code=rc["code"])
        elif kind == "done" and rc.get("state") == "unknown_outcome":
            self._note(a, "cancel_outcome_unknown")
        else:
            self.store.update_appointment(aid, state="needs_attention", code=rc.get("code") or "error")
            self._note(a, "cancel_not_done", code=rc.get("code"), state=rc.get("state"))
        return self._get(aid)

    def _supersede(self, a: Mapping[str, Any], why: str) -> None:
        for m in self.store.msgs(self.cfg.tenant, apt_id=a["appointment_id"]):
            if m["state"] in ("queued", "awaiting_approval"):
                self.store.update_msg(m["id"], state="superseded", code=why)

    def _plan_notice(self, a: dict, protocol: str) -> None:
        zone = a["attendee_zone"]
        body = f"Hello {self._first({'name': a['name']})}, your call on {self._local(a['slot_start'], zone)} has been cancelled. Reply if you would like to find another time."
        key = f"w4-{a['appointment_id']}-notice-cancel-{int(a['slot_start'])}"
        args = self._message_args(a, "notice", key, body, "appointment_confirmation")
        when = self._when(a, self.clock())
        if args["binding_id"] and when is not None and self.store.add_msg(key, self.cfg.tenant, a["appointment_id"], "notice", a["slot_start"], args, when):
            self._note(a, "notice_planned")
            # a cancelled appointment is no longer a 'participant': the standing policy for participants does not apply, so this waits for a person unless a policy names the selector
            self.dispatch(key, protocol=protocol)

    def reschedule(self, apt_id: str, new_start: float, *, by: str = "person", protocol: str = "sidekick") -> dict:
        """Move the appointment to another offered free time. The new time must be one the person's hours, the lead's zone and the calendar allow now (the proposal is
        made again, with the appointment's own current time not counted as busy); the calendar re-checks it inside the effect and matches the event's etag."""
        a = self._get(apt_id)
        aid = a["appointment_id"]
        if a["state"] not in ACTIVE + ("rescheduling",):
            self._note(a, "reschedule_refused", state=a["state"])
            return a
        if a["state"] == "rescheduling" and a["pending_start"] and round(a["pending_start"]) == round(new_start):
            return self._reschedule_step(a, protocol)
        if round(new_start) == round(a["slot_start"]):
            return a                                                                  # already there: idempotent
        lead = self.leads.lead(a["lead_id"])
        slots = self._slots(aid, lead, a["binding_id"], self.clock(), protocol, a["attendee_zone"], extra_busy_ok=[(a["slot_start"], a["slot_end"])])
        offered = {round(s["start"]): s for s in (slots or {}).get("slots", [])}
        if slots is not None:
            more = self._more_slots(lead, a, protocol)
            offered.update({round(s["start"]): s for s in more})
        s = offered.get(round(new_start))
        if s is None:
            self._note(a, "reschedule_refused", why="slot_not_available", slot=iso(new_start))
            return a
        read = self.verify(aid, protocol=protocol)
        etag = ((read or {}).get("event") or {}).get("etag", "") if read.get("found") else ""
        self.store.update_appointment(aid, state="rescheduling", pending_start=s["start"], etag=etag)
        self._note(a, "reschedule_requested", by=by, to=iso(s["start"]))
        return self._reschedule_step(self._get(aid), protocol, end=s["end"])

    def _more_slots(self, lead: Mapping[str, Any], a: Mapping[str, Any], protocol: str) -> List[dict]:
        """Every slot the proposal rules allow in the window (not only the first few offered), so a person or the lead can move to any of them."""
        saved = self.cfg.offer_count
        self.cfg.offer_count = 200
        try:
            out = self._slots(a["appointment_id"], lead, a["binding_id"], self.clock(), protocol, a["attendee_zone"], extra_busy_ok=[(a["slot_start"], a["slot_end"])])
        finally:
            self.cfg.offer_count = saved
        return (out or {}).get("slots", [])

    def _reschedule_step(self, a: dict, protocol: str, end: Optional[float] = None) -> dict:
        aid = a["appointment_id"]
        length = a["slot_end"] - a["slot_start"]
        new_start = a["pending_start"]
        key = f"w4-{aid}-resched-{int(new_start)}-{hashlib.sha256(a['etag'].encode()).hexdigest()[:8]}"       # the etag is part of the key: a request made on an event that has changed is another request
        args = dict(binding_id=a["binding_id"], event_ref=a["event_ref"], start=iso(new_start), end=iso(end if end else new_start + length), timezone=a["business_zone"] or "UTC",
                    buffer_minutes=a["buffer_minutes"], appointment_id=aid, idempotency_key=key, **({"expected_etag": a["etag"]} if a["etag"] else {}),
                    **({"calendar_id": self.cfg.calendar_id} if self.cfg.calendar_id else {}), **({"grant_id": self.cfg.calendar_grant_id} if self.cfg.calendar_grant_id else {}))
        self.store.update_appointment(aid, change_effect=effect_id_for(self.cfg.tenant, args["binding_id"], key))
        kind, rc = self._gw(protocol, "calendar.event.reschedule", args)
        if kind == "pending":
            if not self._noted(aid, "reschedule_awaiting_approval", effect=self._get(aid)["change_effect"]):
                self._note(a, "reschedule_awaiting_approval", effect=self._get(aid)["change_effect"])
        elif kind == "done" and rc.get("state") in ("sent", "confirmed"):
            for m in self.store.msgs(self.cfg.tenant, apt_id=aid):
                if m["kind"] in ("reminder", "confirmation") and m["state"] in ("queued", "awaiting_approval"):
                    self.store.update_msg(m["id"], state="superseded", code="rescheduled")
            self.store.update_appointment(aid, state="scheduled", slot_start=new_start, slot_end=calendar_ops.epoch(calendar_ops.instant(args["end"])),
                                          reschedules=a["reschedules"] + 1, pending_start=None, code="", proposal_no=a["proposal_no"] + 1)
            self._note(a, "rescheduled", to=iso(new_start), receipt=_brief(rc))
            self._refresh_object(aid)
            self._after_booked(self._get(aid), protocol)
        elif kind == "done" and rc.get("code") in ("slot_conflict", "stale_etag", "event_gone", "not_ours"):
            self.store.update_appointment(aid, state="scheduled" if rc["code"] != "event_gone" else "needs_attention", pending_start=None, code=rc["code"])
            self._note(a, "reschedule_not_done", code=rc["code"])
        elif kind == "done" and rc.get("code") in ("approval_rejected", "approval_revoked"):
            self.store.update_appointment(aid, state="scheduled", pending_start=None, code=rc["code"])
            self._note(a, "reschedule_declined", code=rc["code"])
        elif kind == "done" and rc.get("state") == "unknown_outcome":
            self._note(a, "reschedule_outcome_unknown")
        else:
            self.store.update_appointment(aid, state="scheduled", pending_start=None, code=rc.get("code") or "error")
            self._note(a, "reschedule_not_done", code=rc.get("code"), state=rc.get("state"))
        return self._get(aid)

    def _noted(self, aid: str, kind: str, **match: Any) -> bool:
        return any(e["kind"] == kind and all(e["detail"].get(k) == v for k, v in match.items()) for e in self.store.timeline(self.cfg.tenant, aid))

    def _resume_change(self, a: dict, protocol: str) -> None:
        if a["state"] == "cancelling":
            key = f"w4-{a['appointment_id']}-cancel-{int(a['slot_start'] or 0)}"
            args = dict(binding_id=a["binding_id"], event_ref=a["event_ref"], reason=(a["cancel_reason"] or "cancelled")[:300], idempotency_key=key, appointment_id=a["appointment_id"],
                        **({"calendar_id": self.cfg.calendar_id} if self.cfg.calendar_id else {}), **({"grant_id": self.cfg.calendar_grant_id} if self.cfg.calendar_grant_id else {}))
            self._cancel_step(a, args, "person", protocol)
        elif a["state"] == "rescheduling" and a["pending_start"]:
            self._reschedule_step(a, protocol)

    # ── the object ───────────────────────────────────────────────────────────────────────────────────
    def _refresh_object(self, apt_id: str) -> Optional[dict]:
        a = self._get(apt_id)
        if not a["slot_start"]:
            return None
        try:
            from runtime_contracts.business import Appointment, Extension, Provenance   # noqa: PLC0415
        except Exception:  # noqa: BLE001 - a runtime-contracts without the business module: the ledger row is still the record
            return None
        lead = self.leads.lead(a["lead_id"]) or {}
        status = {"scheduled": "scheduled", "confirmed": "confirmed", "cancelled": "cancelled", "cancelled_externally": "cancelled", "rescheduling": "scheduled", "cancelling": "scheduled"}.get(a["state"], "requested")
        refs = []
        v = self.consent.check(self.cfg.tenant, a["email"], "email", a["consent_purpose"] or self.cfg.consent_purpose)
        if getattr(v, "allowed", False) and getattr(v, "record_id", ""):
            refs.append(v.record_id)
        provider = "google_calendar"
        try:
            provider = self._provider_of(a["binding_id"]) or provider
        except Exception:  # noqa: BLE001
            pass
        obj = Appointment(tenant=self.cfg.tenant, provenance=Provenance(provider=provider, provider_ref=a["event_ref"], observed_at=iso(self.clock()), known_at=iso(self.clock())),
                          contact_ref=lead.get("entity_id") or a["lead_id"], title=f"Call with {self._first(a)}", status=status, starts_at=iso(a["slot_start"]), ends_at=iso(a["slot_end"]),
                          owner_ref="", location="", consent_refs=tuple(refs),
                          extensions=(Extension("x-aos", "appointment_id", a["appointment_id"]), Extension("x-aos", "lead_id", a["lead_id"])))
        d = obj.to_dict()
        self.store.update_appointment(apt_id, object=d)
        return d

    provider_of: Optional[Callable[[str], str]] = None

    def _provider_of(self, binding_id: str) -> str:
        return self.provider_of(binding_id) if self.provider_of else ""

    # ── time: the scheduler's entry point ────────────────────────────────────────────────────────────
    def tick(self, now: Optional[float] = None) -> List[dict]:
        """Everything due: messages whose time has come, reminders, bookings that can be reconciled or retried, appointments whose time has passed. Each message is a fresh
        gateway call at the moment it is due (consent, the grant, the approval, the connection and the kill switch are read then, not when it was planned)."""
        now = self.clock() if now is None else now
        t = self.cfg.tenant
        out: List[dict] = []
        for a in self.store.appointments(t):
            aid = a["appointment_id"]
            if a["state"] == "booking_unknown" and self.reconcile is not None:
                self.reconcile(a["create_effect"])                         # a read-only question to the calendar for the effect's key; nothing is written
                self._settle_unknown(a, "scheduler")
            if a["state"] == "slot_chosen" and a["create_attempt"] > 1:
                self.advance(aid, protocol="scheduler")                     # a transient refusal: the next attempt
            if a["state"] == "proposed" and a["proposal"] and now > min(s["start"] for s in a["proposal"]["slots"]) and not any(s["start"] > now for s in a["proposal"]["slots"]):
                self.store.update_appointment(aid, state="expired")
                self._note(a, "proposal_expired")
        for m in self.store.msgs(t):
            if m["state"] == "queued" and m["not_before"] <= now:
                out.append(self.dispatch(m["id"], protocol="scheduler") or m)
        return out

    def _settle_unknown(self, a: dict, protocol: str) -> None:
        """After a reconcile (the scheduler's or the person's): found -> the appointment is held; absent -> it waits for a person to release it; still unknown -> nothing
        changes. The boundary's receipt is read (a durable gateway keeps answering "in progress" for an unknown write until it is seeded, so asking it again would not learn
        the answer); without one, a gateway call for the SAME key is made, which sends nothing."""
        if self.receipt is not None:
            try:
                rc = dict(self.receipt(a["create_effect"]))
            except KeyError:
                return
            kind = "done"
        else:
            kind, rc = self._gw(protocol, "calendar.event.create", self._book_args(a))
        if kind == "done" and rc.get("state") in ("sent", "confirmed"):
            self._booked(a, rc, protocol)
            self.advance(a["appointment_id"], protocol=protocol)
        elif kind == "done" and rc.get("code") == "absent_at_reconcile":
            self.store.update_appointment(a["appointment_id"], state="booking_absent", code="absent_at_reconcile")
            self._note(a, "booking_absent", effect=a["create_effect"])

    # ── events: what arrives at the webhook route and in the inbox ──────────────────────────────────
    def handle(self, claim: ClaimedEvent) -> bool:
        """Handle one claimed event if it is about appointments or calendars; returns ``False`` for anything else (W1's worker takes it)."""
        provider = claim.event.provider
        if provider in ("google_calendar", "microsoft_graph_calendar"):
            self.on_calendar_notification(claim)
            return True
        try:
            d = json.loads(bytes(claim.event.body).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
        typ = str((d or {}).get("type", "")) if isinstance(d, dict) else ""
        if not typ.startswith("appointment."):
            return False
        email = str((d.get("contact") or {}).get("email") or d.get("email") or "").strip().lower()
        t = self.cfg.tenant
        mine = [a for a in self.store.appointments(t, email=email) if a["state"] not in DONE]
        if not mine:
            self.store.note(t, f"event:{claim.event.event_id[:40]}", "appointment_event_for_nobody", type=typ)
            return True
        a = mine[-1]
        if typ == "appointment.slot_chosen":
            self.choose(a["appointment_id"], calendar_ops.epoch(calendar_ops.instant(d["slot"])), by="lead", protocol="webhook", consent=d.get("consent"))
        elif typ == "appointment.cancel_requested":
            self.cancel(a["appointment_id"], reason=str(d.get("reason", "the lead asked"))[:200], by="lead", protocol="webhook")
        elif typ == "appointment.reschedule_requested":
            self.reschedule(a["appointment_id"], calendar_ops.epoch(calendar_ops.instant(d["slot"])), by="lead", protocol="webhook")
        else:
            self.store.note(t, a["appointment_id"], "appointment_event_unknown", type=typ)
        return True

    def on_calendar_notification(self, claim: ClaimedEvent) -> None:
        """A change notification is a reason to LOOK. Each appointment held on a calendar is read back through the boundary and what is found is recorded: gone,
        moved, overlapped. Nothing in the notification itself is believed, and nothing is sent to anyone because of it."""
        t = self.cfg.tenant
        if claim.event.event_type == "sync" or str(claim.event.event_type).startswith("lifecycle:"):
            if str(claim.event.event_type).startswith("lifecycle:"):
                self.store.note(t, f"calendar:{claim.event.provider}", "calendar_subscription_needs_attention", lifecycle=claim.event.event_type)
            return
        for a in self.store.appointments(t):
            if a["state"] in ACTIVE + ("needs_attention",) and a["event_ref"] and self._provider_of(a["binding_id"]) in ("", claim.event.provider):      # only the appointments on THIS provider's calendar
                self.sync(a["appointment_id"], protocol="webhook")

    def sync(self, apt_id: str, *, protocol: str = "webhook") -> dict:
        a = self._get(apt_id)
        v = self.verify(apt_id, protocol=protocol)
        aid = a["appointment_id"]
        if v.get("found") is None:
            self._note(a, "calendar_unreadable", code=v.get("code"))
            return self._get(aid)
        if v["status"] in ("missing", "cancelled"):
            self.store.update_appointment(aid, state="cancelled_externally", code="gone_from_the_calendar")
            self._supersede(a, "cancelled_externally")
            self._note(a, "cancelled_externally")
            return self._get(aid)
        ev = v["event"]
        s0, s1 = calendar_ops.epoch(calendar_ops.instant(ev["start"])), calendar_ops.epoch(calendar_ops.instant(ev["end"]))
        if abs(s0 - a["slot_start"]) >= 1 or abs(s1 - a["slot_end"]) >= 1:
            for m in self.store.msgs(self.cfg.tenant, apt_id=aid, kind="reminder"):
                if m["state"] in ("queued", "awaiting_approval"):
                    self.store.update_msg(m["id"], state="superseded", code="moved_on_the_calendar")
            self.store.update_appointment(aid, slot_start=s0, slot_end=s1, state="needs_attention", code="moved_on_the_calendar", etag=ev["etag"])
            self._note(a, "moved_on_the_calendar", to=iso(s0))
            self._refresh_object(aid)
        elif v["overlaps"]:
            if not any(e["kind"] == "overlap_found" and e["detail"].get("overlaps") == v["overlaps"] for e in self.store.timeline(self.cfg.tenant, aid)):
                self._note(a, "overlap_found", overlaps=v["overlaps"])
        return self._get(aid)

    def advance_all(self, *, protocol: str = "webhook") -> None:
        t = self.cfg.tenant
        for a in self.store.appointments(t):
            if a["state"] in OPEN and a["state"] not in ("proposed", "conflict", "booking_refused", "booking_absent", "needs_attention") or (a["state"] == "needs_attention" and a["event_ref"]):
                self.advance(a["appointment_id"], protocol=protocol)
        for m in self.store.msgs(t, state="awaiting_approval"):
            self.dispatch(m["id"], protocol=protocol)


class SchedulingSidekick:
    """What Sidekick shows and what applying it does: the bookings, moves, cancellations and messages that wait for a person, and the person's decision on exactly
    one of them, recorded and then carried out as an ordinary gateway call by the workflow."""

    def __init__(self, worker: SchedulingWorker, boundary: Any) -> None:
        self.worker, self.boundary = worker, boundary

    def waiting(self) -> List[dict]:
        t = self.worker.cfg.tenant
        out = []
        for p in self.boundary.approvals.pending(t):
            what, row = self.worker.store.by_effect(p["effect_id"])
            if row is not None:
                out.append({"effect_id": p["effect_id"], "what": what, "item": row.get("kind") or row.get("state"), "appointment_id": row.get("appointment_id")})
        return out

    def apply(self, effect_id: str, *, person: str, note: str = "") -> dict:
        w = self.worker
        what, row = w.store.by_effect(effect_id)
        if row is None:
            raise KeyError(effect_id)
        self.boundary.approve(w.cfg.tenant, effect_id, approver=person, note=note)
        if what == "message":
            return w.dispatch(row["id"], protocol="sidekick") or {}
        return w.advance(row["appointment_id"], protocol="sidekick")

    def reject(self, effect_id: str, *, person: str, note: str = "") -> dict:
        w = self.worker
        what, row = w.store.by_effect(effect_id)
        if row is None:
            raise KeyError(effect_id)
        self.boundary.reject(w.cfg.tenant, effect_id, approver=person, note=note)
        if what == "message":
            w.store.update_msg(row["id"], state="rejected", code="rejected_by_person")
            w._note(w._get(row["appointment_id"]), f"{row['kind']}_rejected", by=person)
            return {"state": "rejected"}
        w.advance(row["appointment_id"], protocol="sidekick")                 # the gateway answers approval_rejected: the workflow records it
        return {"state": "rejected"}


class SchedulingQueue:
    """The scheduled entry point: dispatches what is due. Each dispatch is a fresh gateway call labelled ``scheduler``."""

    def __init__(self, worker: SchedulingWorker) -> None:
        self.worker = worker

    def tick(self, now: Optional[float] = None) -> List[dict]:
        return self.worker.tick(now)
