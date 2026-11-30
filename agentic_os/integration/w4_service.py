"""W4 as a running service of the installed app: W1's service (the stores, the boundary, the gateway, the inbox, the generic integration routes) plus a calendar connection,
the scheduling worker and its ledger, the approval source that words a booking and an appointment message for the Approvals screen, an appointment timeline for the
generic timeline screen, and the person's routes under ``/api/integrations/w4/``.

Opt-in the same way W1 is: ``AGENTIC_OS_W1_DIR`` names the directory and its ``w1.json`` says ``"service": "agentic_os.integration.w4_service:W4Service"`` (and lists a
calendar binding and the ``calendar`` route). Nothing is mounted without it.

Generic UI contract only: no screen and no route here is specific to appointments except the person's own actions on one (propose, choose, cancel, move), which are
thin human-only routes; the screens that show approvals, receipts, permissions, connections and timelines are the generic ones.
"""
# No ``from __future__ import annotations``: FastAPI resolves the route handlers' annotations (Request, Body) from the enclosing scope.
import json
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from agentic_os.agent_gateway.contracts import GatewayPrincipal
from agentic_os.agent_gateway.outbound_capabilities import OUTBOUND_CAPABILITIES   # noqa: F401 (the descriptors read them)
from agentic_os.overlays import Principal

from .approval_card import mask_subject
from .calendar_adapters import ADAPTER_CLASSES, CalendarLocks
from .outbound import effect_from_json
from .w1 import LeadDirectory
from .w1_service import (
    OutboundApprovalSource, SOURCE, SERVICE_SUBJECTS, W1Service, _human, mount as mount_w1, typed_card,
)
from .w4 import ACTIVE, AppointmentDirectory, DEFINITION, DONE, SchedulingQueue, SchedulingSidekick, SchedulingWorker, W4Config, W4Store, iso

PERMISSIONS = ("comms.send", "crm.write", "calendar.write", "calendar.read")
APP_ID = "appointments"

APP_DEFINITION = {
    "schema": "aos.app-definition/v1", "id": APP_ID, "name": "Appointments", "version": 1,
    "summary": "Calls booked from your leads: the time held on your calendar, whether the person was told, and what is still waiting for you.",
    "capabilities": [],
    "state": {"collections": [{"name": "appointments", "max_records": 500, "fields": [
        {"name": "name", "type": "text", "required": True}, {"name": "when", "type": "text"}, {"name": "state", "type": "text"}, {"name": "their_time", "type": "text"},
        {"name": "calendar_event", "type": "text"}, {"name": "opportunity", "type": "text"}, {"name": "messages", "type": "text"}]}]},
    "views": [{"id": "main", "title": "Appointments", "blocks": [{"type": "records", "collection": "appointments", "columns": ["name", "when", "state", "messages"]}]}],
}

_STATE_WORDS = {
    "proposed": "Times offered", "slot_chosen": "Time chosen", "booking": "Waiting for you to approve the booking", "booking_unknown": "Booking: outcome not confirmed",
    "booking_absent": "Booking: no trace on the calendar", "booking_refused": "Booking refused", "conflict": "The time was taken", "scheduled": "On your calendar",
    "confirmed": "On your calendar and confirmed to them", "needs_attention": "Changed on the calendar: needs you", "cancelling": "Waiting for you to approve the cancellation",
    "rescheduling": "Waiting for you to approve the move", "cancelled": "Cancelled", "cancelled_externally": "Removed from your calendar by you", "declined": "You said no",
    "expired": "The offered times ran out",
}


class W4Service(W1Service):
    ROLES = W1Service.ROLES + (("calendar", "Your calendar", ("calendar.event.create", "calendar.event.reschedule", "calendar.event.cancel"),
                                ("google_calendar", "microsoft_graph_calendar")),)

    def __init__(self, root: str, cfg: Mapping[str, Any], **kw: Any) -> None:
        import os   # noqa: PLC0415
        self._root4 = root
        if cfg.get("demo_clock_file") and "clock" not in kw:
            kw["clock"] = _demo_clock(os.path.join(root, str(cfg["demo_clock_file"])))
        self.cal_locks = CalendarLocks(os.path.join(root, "calendar_locks.db"))
        super().__init__(root, cfg, **kw)
        c4 = dict(cfg.get("w4") or {})
        self.w4 = W4Store(os.path.join(root, "w4.db"), clock=self.clock)
        self.standing.directory = AppointmentDirectory(self.w4, LeadDirectory(self.w1))
        self.cfg4 = W4Config(tenant=self.tenant, calendar_id=str(c4.get("calendar_id", "")), consent_purpose=str(c4.get("consent_purpose", "service")),
                             days_ahead=int(c4.get("days_ahead", 14)), offer_count=int(c4.get("offer_count", 4)), send_offer=bool(c4.get("send_offer", True)))
        self.auto_propose = bool(c4.get("auto_propose", True))
        self.scheduler = SchedulingWorker(config=self.cfg4, store=self.w4, leads=self.w1, call=self.caller, consent=self.consent, context=self.worker.context,
                                          convert=self.worker.convert, reconcile=lambda eid: self.boundary.reconcile(self.tenant, eid, actor="system:w4"),
                                          receipt=lambda eid: self.boundary.receipt(self.tenant, eid), clock=self.clock)
        self.scheduler.provider_of = lambda bid: (self.bindings.get(self.tenant, bid).provider if self.bindings.get(self.tenant, bid) else "")
        self.scheduling_queue = SchedulingQueue(self.scheduler)
        self.sidekick4 = SchedulingSidekick(self.scheduler, self.boundary)

    # ── plumbing the base class asks for ─────────────────────────────────────────────────────────────
    def _adapter(self, provider: str) -> Callable[[Any, str], Any]:
        if provider in ADAPTER_CLASSES:
            return lambda b, cred: ADAPTER_CLASSES[provider](self.mint, provider=provider, base_url=b.base_url, credential=cred, timeout=float(self.cfg.get("timeout_s", 8)),
                                                             locks=self.cal_locks)
        return super()._adapter(provider)

    @staticmethod
    def _authorize(principal: Principal, perm: str) -> bool:
        return perm in PERMISSIONS and (principal.id in SERVICE_SUBJECTS or principal.id.startswith("sidekick:"))

    def _ensure_envelopes(self) -> None:
        from agentic_os.mission.authority import AuthorityEnvelope, AutonomyBudget, Grant   # noqa: PLC0415
        now = self.clock()
        for subject in ("worker:w1", "scheduler:w1", "mission:w1", "sidekick:person"):
            key = self._authority_key(GatewayPrincipal(Principal(subject, "service", (), self.tenant), workspace=self.tenant))
            cur = self.gw_authority.envelopes.get(key)
            if cur is not None and cur.expires_at > now + 30 * 86400:
                continue
            env = AuthorityEnvelope(tenant=self.tenant, principal=subject, mission_id=key, goal="run workflows W1 and W4 through the outbound boundary",
                                    grants=(Grant("comms.send", max_tier=2), Grant("crm.*", max_tier=1), Grant("calendar.*", max_tier=2)), budget=AutonomyBudget(max_actions=1_000_000),
                                    issued_at=now, expires_at=now + 365 * 86400, revocation_epoch=self.gw_authority.envelopes.epoch(self.tenant))
            self.gw_authority.envelopes.put(env)

    def queued_for(self, role: str, binding_id: str) -> List[Dict[str, Any]]:
        out = super().queued_for(role, binding_id)
        if role == "calendar":
            for a in self.w4.appointments(self.tenant):
                if a["binding_id"] == binding_id and a["state"] in ("booking", "slot_chosen", "rescheduling", "cancelling"):
                    out.append({"kind": "booking", "id": a["appointment_id"], "consequence": "It is not made on either calendar. The workflow asks again for the new one, and you approve it again."})
        return out

    @property
    def timelines(self) -> Dict[str, Any]:
        return {**super().timelines, "appointment": AppointmentTimeline(self)}

    # ── which standing authority the workflow runs under ─────────────────────────────────────────────
    def _alive(self, policy_id: str) -> bool:
        """A permission the person gave and has not taken back, paused or let end. While the tenant's stop-everything switch is on the permission reads ``halted``: it is
        still the permission the workflow runs under (the guard then refuses with ``halted``, which says what happened), not a reason to fall back to asking, because a
        card approved during a halt could not run either."""
        from .ui_contract import UiError   # noqa: PLC0415
        try:
            return bool(policy_id) and self.hub.get_policy(policy_id)["policy"]["state"] in ("active", "halted")
        except UiError:
            return False

    def sync_authorizations(self) -> None:
        super().sync_authorizations()
        t = self.tenant
        mail, cal = self.w1.route(t, "messaging.email"), self.w1.route(t, "calendar")
        self.cfg4.offer_policy_id = self.config.standing_policy_id
        if not self._alive(self.cfg4.appointment_policy_id):
            found = [p.policy_id for p in self.store.policies(t, mail) if mail and p.channel == "email" and "appointment_confirmation" in p.message_classes and self._alive(p.policy_id)]
            self.cfg4.appointment_policy_id = found[-1] if found else ""
        if not self._alive(self.cfg4.calendar_grant_id):
            found = [g.grant_id for g in self.bindings.grants(t, cal) if cal and "calendar.event.create" in g.operations and self._alive(g.grant_id)]
            self.cfg4.calendar_grant_id = found[-1] if found else ""

    # ── the work ─────────────────────────────────────────────────────────────────────────────────────
    def _handle(self, claim: Any) -> None:
        if not self.scheduler.handle(claim):
            self.worker.handle(claim)

    def work(self) -> Dict[str, Any]:
        """Drain the inbox (leads and conversions to W1's worker; calendar and appointment events to the scheduling worker), advance every lead and appointment that can
        move (an approval may have landed), start scheduling for qualified leads, then project."""
        self.sync_authorizations()
        stats = self.inbox.process(self._handle, "w4-worker")
        for lead in self.w1.leads(self.tenant):
            if lead["state"] not in ("identity_parked", "rejected"):
                self.worker.advance(lead["lead_id"], protocol="webhook")
        if self.auto_propose and self.w1.route(self.tenant, "calendar"):
            for lead in self.w1.leads(self.tenant):
                if lead["state"] in ("qualified", "contacted") and not self.w4.appointments(self.tenant, lead_id=lead["lead_id"]):
                    self.scheduler.propose(lead["lead_id"], protocol="webhook")
        self.scheduler.advance_all(protocol="webhook")
        self.project()
        return stats

    def tick(self) -> List[dict]:
        self.sync_authorizations()
        out = self.queue.tick() + [m for m in self.scheduling_queue.tick() if m]
        self.project()
        return out

    def _ensure_app(self) -> None:
        super()._ensure_app()
        try:
            if self.app_store is not None and self.app_store.current(self.tenant, APP_ID) is None:
                self.app_store.install(self.tenant, APP_DEFINITION, by="w4")
        except Exception:  # noqa: BLE001 - a convenience; the workflow does not depend on it
            pass

    def project(self) -> None:
        super().project()
        if self.app_store is None:
            return
        for a in self.w4.appointments(self.tenant):
            msgs = self.w4.msgs(self.tenant, apt_id=a["appointment_id"])
            when = f"{_when(a['slot_start'], a['business_zone'])}" if a["slot_start"] else "not chosen yet"
            values = {"name": a["name"] or a["email"], "when": when, "state": _STATE_WORDS.get(a["state"], _human(a["state"])),
                      "their_time": _when(a["slot_start"], a["attendee_zone"]) if a["slot_start"] and a["attendee_zone"] else "", "calendar_event": a["event_ref"][:20],
                      "opportunity": {0: "not moved", 1: "moved to meeting", 2: "none to move"}.get(a["converted"], ""),
                      "messages": "; ".join(f"{m['kind']}: {m['state']}" for m in msgs)[:300]}
            try:
                existing = {r["id"]: r for r in self.app_store.records(self.tenant, APP_ID, "appointments", 500)}
                if a["appointment_id"] in existing:
                    r = existing[a["appointment_id"]]
                    if r["values"] != {**r["values"], **values}:
                        self.app_store.update(self.tenant, APP_ID, "appointments", a["appointment_id"], values, revision=r["revision"], by="w4")
                else:
                    self.app_store.add(self.tenant, APP_ID, "appointments", values, by="w4", record_id=a["appointment_id"])
            except Exception:  # noqa: BLE001
                continue

    def state(self) -> Dict[str, Any]:
        st = super().state()
        t = self.tenant
        st["definition4"] = DEFINITION
        st["routes"]["calendar"] = self.w1.route(t, "calendar")
        st["appointments"] = [{k: a[k] for k in ("appointment_id", "lead_id", "state", "code", "proposal_no", "event_ref", "converted", "reschedules", "attendee_zone", "business_zone")}
                              | {"starts_at": iso(a["slot_start"]) or None, "ends_at": iso(a["slot_end"]) or None, "object": a["object"],
                                 "slots": [s["start_iso"] for s in ((a["proposal"] or {}).get("slots") or [])],
                                 "messages": [{"kind": m["kind"], "state": m["state"], "code": m["code"], "not_before": iso(m["not_before"])} for m in self.w4.msgs(t, apt_id=a["appointment_id"])],
                                 "timeline": self.w4.timeline(t, a["appointment_id"])} for a in self.w4.appointments(t)]
        return st

    def approval_source(self) -> Any:
        return W4ApprovalSource(self)

    def mount_routes(self, app: Any, require_person: Callable[[Any], Any]) -> Dict[str, Any]:
        return mount(app, self, require_person)


def _demo_clock(path: str) -> Callable[[], float]:
    """THE DEMONSTRATION ONLY (``"demo_clock_file"`` in w1.json): the service's clock is the real time plus the number of seconds the named file holds, so a run can let
    hours pass between two of its steps without waiting. Every guard, quota, window and quiet-hours check reads this clock, so what is shown is the product's own
    behaviour at that time; nothing in a deployment sets it."""
    import time   # noqa: PLC0415

    def clock() -> float:
        try:
            return time.time() + float(open(path).read().strip() or 0)
        except (OSError, ValueError):
            return time.time()
    return clock


def _when(ts: Optional[float], zone: str) -> str:
    if not ts:
        return ""
    import datetime as dt   # noqa: PLC0415
    from zoneinfo import ZoneInfo   # noqa: PLC0415
    z = ZoneInfo(zone) if zone else dt.timezone.utc
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).astimezone(z).strftime("%a %d %b %Y, %H:%M %Z")


# ═══ the appointment timeline: the generic timeline screen's provider for W4 ═══════════════════════════════
def _words(kind: str, d: Mapping[str, Any]) -> Tuple[str, str, List[Tuple[str, str]]]:
    rows: List[Tuple[str, str]] = []
    rc = d.get("receipt") or {}
    if rc.get("state"):
        rows.append(("Result", str(rc["state"]).replace("_", " ")))
    if d.get("code") or rc.get("code"):
        rows.append(("Reason", str(d.get("code") or rc.get("code"))))
    table = {
        "slots_proposed": ("Free times were found and proposed", "neutral", [("Times", "; ".join(d.get("slots") or [])), ("Their clock", "; ".join(x for x in (d.get("attendee") or []) if x))]),
        "offer_planned": ("An offer of those times was planned", "neutral", [("Goes", str(d.get("not_before", ""))), ("Covered by a standing permission", "yes" if d.get("standing") else "no: it needs your approval")]),
        "offer_awaiting_approval": ("The offer of times is waiting for your approval", "attention", []),
        "offer_sent": ("The times were offered to them", "good", rows), "offer_blocked": ("No time was found to send the offer", "attention", rows),
        "slot_chosen": (f"A time was chosen: {d.get('local', d.get('slot', ''))}", "good", [("Chosen by", str(d.get("by", "")))]),
        "choice_refused": ("A choice was not accepted", "attention", [("Why", str(d.get("why", d.get("state", ""))))]),
        "booking_awaiting_approval": ("Holding that time on your calendar is waiting for your approval", "attention", [("Time", str(d.get("slot", "")))]),
        "booked": ("The time is held on your calendar", "good", rows + ([("Calendar event", str(d["event"])[:24])] if d.get("event") else [])),
        "slot_conflict": ("That time had been taken: nothing was booked", "bad", rows),
        "booking_outcome_unknown": ("The calendar did not answer: it may have been booked", "attention", []),
        "booking_absent": ("The calendar has no trace of the booking", "attention", []),
        "booking_refused": ("The booking was not allowed", "bad", rows), "booking_declined": ("You said no to the booking", "neutral", rows),
        "booking_rerouted": ("The calendar connection changed: the booking asks for your approval again", "attention", []),
        "booking_retried": ("You asked for the booking to be tried again", "neutral", []),
        "opportunity_moved": ("The opportunity moved to a meeting", "good", rows),
        "confirmation_planned": ("A confirmation was planned", "neutral", [("Covered by a standing permission", "yes" if d.get("standing") else "no: it needs your approval")]),
        "confirmation_awaiting_approval": ("The confirmation is waiting for your approval", "attention", []),
        "confirmation_sent": ("They were told the time", "good", rows), "confirmation_blocked": ("The confirmation was not planned: no time to send it was found", "attention", rows),
        "confirmation_stopped": ("The confirmation was stopped", "bad", rows), "confirmation_refused": ("The confirmation was not allowed", "bad", rows),
        "reminder_planned": (f"A reminder was planned for {d.get('hours_before')} hours before", "neutral", [("Goes", str(d.get("send_at", ""))), ("Moved earlier for quiet hours", "yes" if d.get("moved_earlier") else "no")]),
        "reminder_skipped": (f"The {d.get('hours_before')}-hour reminder was skipped", "neutral", [("Why", str(d.get("why", "")))]),
        "reminder_sent": ("A reminder was sent", "good", rows), "reminder_stopped": ("A reminder was stopped", "bad", rows), "reminder_refused": ("A reminder was not allowed", "bad", rows),
        "reminder_superseded": ("A reminder was dropped because the appointment changed", "neutral", []),
        "cancel_awaiting_approval": ("Cancelling is waiting for your approval", "attention", []), "cancelled": ("The appointment was cancelled", "neutral", rows),
        "cancelled_externally": ("It was removed from your calendar", "attention", []), "cancel_declined": ("You said no to the cancellation", "neutral", rows),
        "notice_awaiting_approval": ("The cancellation notice is waiting for your approval", "attention", []), "notice_sent": ("They were told it was cancelled", "good", rows),
        "reschedule_requested": (f"A move was asked for: {d.get('to', '')}", "neutral", [("Asked by", str(d.get("by", "")))]),
        "reschedule_awaiting_approval": ("Moving it is waiting for your approval", "attention", []), "rescheduled": (f"It was moved to {d.get('to', '')}", "good", rows),
        "reschedule_not_done": ("The move did not happen", "bad", rows), "reschedule_refused": ("The move was not possible", "attention", [("Why", str(d.get("why", d.get("state", ""))))]),
        "moved_on_the_calendar": ("It was moved in your calendar", "attention", [("Now", str(d.get("to", "")))]),
        "overlap_found": ("Another booking overlaps it on your calendar", "attention", [("Overlaps", str(len(d.get("overlaps") or [])))]),
        "availability_unavailable": ("The calendar could not be read: no times were proposed", "attention", rows),
        "slots_not_proposed": ("No time was proposed", "attention", [("Why", "; ".join(str(b.get("reason", b.get("code", ""))) for b in (d.get("blocked") or [])))]),
        "calendar_subscription_needs_attention": ("The calendar's change notifications need renewing", "attention", [("What the calendar said", str(d.get("lifecycle", "")))]),
        "proposal_expired": ("The offered times ran out", "neutral", []),
    }
    if kind in table:
        title, tone, r = table[kind]
        return title, tone, r
    return _human(kind), "neutral", rows


class AppointmentTimeline:
    label, subject_label = "Appointments", "Appointment"

    def __init__(self, svc: W4Service) -> None:
        self.svc = svc

    def _label(self, a: Mapping[str, Any]) -> str:
        return (a["name"] or mask_subject(a["email"])) + (f", {_when(a['slot_start'], a['business_zone'])}" if a["slot_start"] else "")

    def subjects(self, q: str = "") -> List[Dict[str, Any]]:
        out = [{"id": a["appointment_id"], "label": self._label(a), "state": a["state"], "state_label": _STATE_WORDS.get(a["state"], _human(a["state"])), "updated_at": a["updated"]}
               for a in self.svc.w4.appointments(self.svc.tenant)]
        if q:
            out = [x for x in out if q.lower() in x["label"].lower()]
        return sorted(out, key=lambda x: x["updated_at"] or 0, reverse=True)

    def events(self, apt_id: str) -> Optional[Dict[str, Any]]:
        a = self.svc.w4.appointment(apt_id)
        if a is None:
            return None
        t = self.svc.tenant
        summary = [("When (your time)", _when(a["slot_start"], a["business_zone"])), ("When (their time)", _when(a["slot_start"], a["attendee_zone"]) if a["attendee_zone"] else ""),
                   ("State", _STATE_WORDS.get(a["state"], a["state"])), ("Calendar", a["binding_id"])]
        events = []
        for e in self.svc.w4.timeline(t, apt_id):
            title, tone, rows = _words(e["kind"], e["detail"])
            d = e["detail"]
            ref = ({"kind": "receipt", "id": d["receipt"]["effect_id"]} if (d.get("receipt") or {}).get("effect_id")
                   else {"kind": "approval", "id": d["effect"]} if d.get("effect") else None)
            events.append({"seq": e["seq"], "at": e["at"], "kind": e["kind"], "title": title, "tone": tone, "detail": [{"label": x, "value": y} for x, y in rows if y], "ref": ref})
        return {"subject": {"id": apt_id, "label": self._label(a), "state": a["state"], "state_label": _STATE_WORDS.get(a["state"], _human(a["state"])),
                            "summary": [{"label": x, "value": y} for x, y in summary if y]}, "events": events}


# ═══ the approval source: bookings and appointment messages on the app's Approvals screen ════════════════
class W4ApprovalSource(OutboundApprovalSource):
    """W1's source for what W1 owns (follow-ups, CRM writes); this class words the rest: a calendar booking, move or cancellation (generic rows: there is no typed card for a
    booking yet) and an appointment message (the typed external-communication card, with the appointment's time in both clocks)."""

    def _card_for(self, person: Any, effect_id: str) -> Optional[Any]:
        what, row4 = self.svc.w4.by_effect(effect_id) if hasattr(self.svc, "w4") else ("", None)
        card = super()._card_for(person, effect_id)
        if card is None or row4 is None:
            return card
        s, t = self.svc, self.svc.tenant
        apt = s.w4.appointment(row4["appointment_id"]) if what == "message" else row4
        e = effect_from_json(s.approvals.get(t, effect_id)["effect"])
        name = (apt["name"] or "the lead").split(" ")[0]
        mine = _when(apt["slot_start"], apt["business_zone"]) if apt and apt["slot_start"] else ""
        theirs = _when(apt["slot_start"], apt["attendee_zone"]) if apt and apt["slot_start"] and apt["attendee_zone"] else ""
        rows = [("Appointment", mine), ("Their time", theirs)]
        if what == "message":
            kind = row4["kind"]
            card.title = {"offer": f"Offer times to {mask_subject(e.subject)}", "confirmation": f"Confirm the appointment to {mask_subject(e.subject)}",
                          "reminder": f"Remind {mask_subject(e.subject)} of the appointment", "notice": f"Tell {mask_subject(e.subject)} it is cancelled"}.get(kind, card.title)
            card.application = "Appointments (outbound)"
            card.changes = [x for x in rows if x[1]] + list(card.changes)
            if card.typed is not None:
                card.typed = {**card.typed, "appointment": {"id": apt["appointment_id"], "kind": kind, "starts_at": iso(apt["slot_start"]) or None, "business_zone": apt["business_zone"],
                                                            "attendee_zone": apt["attendee_zone"] or None, "your_time": mine, "their_time": theirs or None}}
        else:
            op = e.operation.replace("calendar.event.", "")
            p = e.payload
            card.title = {"create": f"Hold {mine or p.get('start')} on your calendar for {name}", "reschedule": f"Move the appointment with {name} on your calendar",
                          "cancel": f"Release the appointment with {name} on your calendar"}.get(op, card.title)
            card.application = "Appointments (outbound)"
            ch: List[Tuple[str, str]] = [("Time (your clock)", _when(_epoch(p.get("start")), apt["business_zone"]) if p.get("start") else mine), ("Time (their clock)", theirs),
                                         ("Length", f"{int((_epoch(p['end']) - _epoch(p['start'])) // 60)} minutes" if p.get("start") and p.get("end") else ""),
                                         ("Kept free around it", f"{p['buffer_minutes']} minutes" if p.get("buffer_minutes") else ""), ("Title on your calendar", str(p.get("title", ""))),
                                         ("What your calendar provider does", "Nothing is sent to them by the calendar. They hear from you only through the confirmation message, which has its own approval."),
                                         ("If the time was taken meanwhile", "The booking is refused and nothing is created.")]
            keep = [x for x in card.changes if x[0] in ("Connection",)]
            card.changes = [x for x in ch if x[1]] + keep
            card.typed = None
        return card

    def decide(self, person: Any, record_id: str, *, decision: str, digest: str) -> None:
        s = self.svc
        who = f"person:{person.principal}"
        what, row = s.w4.by_effect(record_id)
        if row is None:
            return super().decide(person, record_id, decision=decision, digest=digest)
        if decision == "reject":
            s.sidekick4.reject(record_id, person=who)
        else:
            s.sidekick4.apply(record_id, person=who)
        s.work()


def _epoch(text: Any) -> float:
    from . import calendar_ops   # noqa: PLC0415
    return calendar_ops.epoch(calendar_ops.instant(text))


# ═══ the person's routes ══════════════════════════════════════════════════════════════════════════════
def mount(app: Any, svc: W4Service, require_person: Callable[[Any], Any]) -> Dict[str, Any]:
    from fastapi import Body, HTTPException, Request   # noqa: PLC0415
    from agentic_os.app_kit.route_authz import RoutePolicy   # noqa: PLC0415
    policies = mount_w1(app, svc, require_person)
    why = "only the person who opened the installed app from its launcher: the session the local gate validated"

    def changing(route: str, name: str) -> None:
        policies[route] = RoutePolicy(name, "human_only", permission="writes:decide", rationale=why)

    def appt(apt_id: str) -> dict:
        a = svc.w4.appointment(apt_id)
        if a is None:
            raise HTTPException(404, {"error": "not_found", "detail": "No such appointment.", "retryable": False})
        return a

    @app.get("/api/integrations/w4/state")
    def _state(request: Request) -> Dict[str, Any]:
        require_person(request)
        return svc.state()

    @app.post("/api/integrations/w4/propose")
    def _propose(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        """The person asks Sidekick to look at the calendar and propose times for one lead. Reading availability changes nothing."""
        require_person(request)
        lead = svc.w1.lead(str(body.get("lead_id", "")))
        if lead is None:
            raise HTTPException(404, {"error": "not_found", "detail": "No such lead.", "retryable": False})
        a = svc.scheduler.propose(lead["lead_id"], protocol="sidekick")
        svc.project()
        return {"appointment": a and {k: a[k] for k in ("appointment_id", "state", "proposal_no")}}
    changing("POST /api/integrations/w4/propose", "w4.propose")

    @app.post("/api/integrations/w4/appointments/{apt_id}/choose")
    def _choose(apt_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        """The person picks one of the offered times for the lead (Sidekick), as the lead's own choice arrives as a signed event."""
        person = require_person(request)
        a = appt(apt_id)
        from . import calendar_ops   # noqa: PLC0415
        try:
            start = calendar_ops.epoch(calendar_ops.instant(body.get("slot")))
        except calendar_ops.CalendarInputError as e:
            raise HTTPException(422, {"error": "invalid", "detail": str(e), "retryable": False}) from None
        out = svc.scheduler.choose(a["appointment_id"], start, by=f"person:{person.principal}", protocol="sidekick")
        svc.project()
        return {"state": out["state"]}
    changing("POST /api/integrations/w4/appointments/{apt_id}/choose", "w4.choose")

    @app.post("/api/integrations/w4/appointments/{apt_id}/cancel")
    def _cancel(apt_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        person = require_person(request)
        a = appt(apt_id)
        out = svc.scheduler.cancel(a["appointment_id"], reason=str(body.get("reason", ""))[:200], by=f"person:{person.principal}", protocol="sidekick")
        svc.project()
        return {"state": out["state"]}
    changing("POST /api/integrations/w4/appointments/{apt_id}/cancel", "w4.cancel")

    @app.post("/api/integrations/w4/appointments/{apt_id}/reschedule")
    def _reschedule(apt_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        person = require_person(request)
        a = appt(apt_id)
        from . import calendar_ops   # noqa: PLC0415
        try:
            start = calendar_ops.epoch(calendar_ops.instant(body.get("slot")))
        except calendar_ops.CalendarInputError as e:
            raise HTTPException(422, {"error": "invalid", "detail": str(e), "retryable": False}) from None
        out = svc.scheduler.reschedule(a["appointment_id"], start, by=f"person:{person.principal}", protocol="sidekick")
        svc.project()
        return {"state": out["state"]}
    changing("POST /api/integrations/w4/appointments/{apt_id}/reschedule", "w4.reschedule")

    @app.post("/api/integrations/w4/appointments/{apt_id}/retry")
    def _retry(apt_id: str, request: Request) -> Dict[str, Any]:
        person = require_person(request)
        a = appt(apt_id)
        out = svc.scheduler.retry(a["appointment_id"], by=f"person:{person.principal}")
        svc.project()
        return {"state": out["state"]}
    changing("POST /api/integrations/w4/appointments/{apt_id}/retry", "w4.retry")
    return policies
