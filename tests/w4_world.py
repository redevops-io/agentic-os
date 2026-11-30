"""A W4 world: the W1 world (outbound boundary, CRM and message simulators, durable inbox, identity graph, the person's context) plus a calendar simulator, the
scheduling worker, its ledger and Sidekick. FIXTURE-TESTED (simulators). Not a test module."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

from agentic_os.integration import calendar_ops
from agentic_os.integration.w1 import LeadDirectory
from agentic_os.integration.w4 import AppointmentDirectory, SchedulingQueue, SchedulingSidekick, SchedulingWorker, W4Config, W4Store
from runtime_contracts.integration import StandingGrantTerms
import datetime as dt
from zoneinfo import ZoneInfo

from tests.outbound_world import EXPIRY, GRANTS, T, Clock, crm_grant
from tests.w1_world import W1World, lead_body, sign

HOURS = {"timezone": "Europe/Berlin", "days": {d: [["09:00", "17:00"]] for d in ("mon", "tue", "wed", "thu", "fri")}}
FAR = "2027-12-31T00:00:00Z"                                                   # the world's own EXPIRY is early March: the daylight-saving tests run later
QUIET = {"start": "21:00", "end": "08:00", "timezone": "Europe/Berlin"}


def ts(text: str) -> float:
    return calendar_ops.epoch(calendar_ops.instant(text))


class W4World(W1World):
    def __init__(self, root: Any, clock=None, **kw: Any) -> None:
        super().__init__(root, clock, **kw)
        r = lambda n: os.path.join(self.root, n)            # noqa: E731
        for who in ("worker:w1", "sidekick:person:owner", "scheduler:w1", "mission:w1"):
            GRANTS[who] = set(GRANTS[who]) | {"calendar.write", "calendar.read"}
        self.w1.set_route(T, "calendar", "b-cal", actor="owner")
        self.w4 = W4Store(r("w4.db"), clock=self.clock)
        self.standing.directory = AppointmentDirectory(self.w4, LeadDirectory(self.w1))
        self.cfg4 = W4Config(tenant=T)
        self.sched: Optional[SchedulingWorker] = None

    def use_context4(self, store: Any, *, hours=HOURS, slot=30, buffer=10, quiet=QUIET) -> None:
        for key, kind, value in (("business.hours", "rule", hours), ("scheduling.slot_minutes", "preference", slot), ("scheduling.buffer", "preference", buffer),
                                 ("comms.quiet_hours", "rule", quiet)):
            if value is not None:
                store.add({"kind": kind, "key": key, "value": value}, actor="owner")
        self.use_context(store)

    def build_w4(self, **cfg: Any) -> SchedulingWorker:
        for k, v in cfg.items():
            setattr(self.cfg4, k, v)
        self.sched = SchedulingWorker(config=self.cfg4, store=self.w4, leads=self.w1, call=self.caller, consent=self.consent, context=self.context, convert=self.worker.convert,
                                      reconcile=lambda eid: self.boundary.reconcile(T, eid, actor="system:w4"),
                                      receipt=lambda eid: self.boundary.receipt(T, eid), clock=self.clock)
        self.sched.provider_of = lambda bid: self.bindings.get(T, bid).provider
        self.queue4 = SchedulingQueue(self.sched)
        self.sk4 = SchedulingSidekick(self.sched, self.boundary)
        return self.sched

    # ── a qualified lead that W1 has already followed up ─────────────────────────────────────────────
    def qualified_lead(self, n: int = 1, tz: str = "Europe/London") -> dict:
        self.post(lead_body(n, fields={"timezone": tz, "postcode": "AB1 2CD"}))
        self.work()
        for fu in self.w1.followups(T, state="awaiting_approval"):                     # W1's own follow-up (a lead follow-up is not a routine class: a person approves it)
            self.sidekick.apply(fu["effect_id"], person="person:owner")
        lead = self.lead_by_n(n)
        assert lead["state"] in ("qualified", "contacted"), lead["state"]
        return lead

    def unattended_crm_and_followup(self) -> None:
        gid = crm_grant(self, expires_at=FAR)
        self.standing_policy("p-lead", expires_at=FAR)
        self.build_worker(crm_grant_id=gid, standing_policy_id="p-lead")

    def appointment_policy(self, pid: str = "p-appt", **kw: Any):
        base = dict(recipient_selector="appointment_participants", message_classes=("appointment_confirmation", "appointment_reminder"), max_calls=20, expires_at=FAR)
        base.update(kw)
        return self.standing_policy(pid, **base)

    def calendar_grant(self, gid: str = "g-cal", binding_id: str = "b-cal", **kw: Any) -> str:
        b = self.bindings.get(T, binding_id)
        base = dict(grant_id=gid, tenant=T, binding_id=binding_id, binding_fingerprint=b.authority_fingerprint(), spend_limit_minor=0, currency="USD", expires_at=FAR,
                    granted_by="owner", max_calls=50, operations=("calendar.event.create", "calendar.event.reschedule", "calendar.event.cancel"))
        base.update(kw)
        self.bindings.grant(StandingGrantTerms(**base), actor="owner")
        return gid

    # ── what a person does ───────────────────────────────────────────────────────────────────────────
    def pending(self) -> list:
        return self.boundary.approvals.pending(T)

    def approve_all(self, person: str = "person:owner") -> int:
        n = 0
        for p in self.pending():
            if self.w1.followup_by_effect(p["effect_id"]):
                self.sidekick.apply(p["effect_id"], person=person)
            else:
                self.sk4.apply(p["effect_id"], person=person)
            n += 1
        return n

    def approve_next(self, what: str, person: str = "person:owner") -> dict:
        """Approve the first waiting effect that belongs to ``what`` (``offer``, ``booking``, ``confirmation``, ``reminder``, ``notice``, ``change``)."""
        for p in self.pending():
            kind, row = self.w4.by_effect(p["effect_id"])
            label = row.get("kind") if kind == "message" else kind
            if label == what:
                return self.sk4.apply(p["effect_id"], person=person)
        raise AssertionError(f"nothing waiting for {what}: {[(self.w4.by_effect(p['effect_id'])[0]) for p in self.pending()]}")

    def chosen_event(self, email: str, slot_iso: str, *, event_id: str = "ev-choice-1", consent: Optional[dict] = None) -> bytes:
        d = {"type": "appointment.slot_chosen", "id": event_id, "contact": {"email": email}, "slot": slot_iso, **({"consent": consent} if consent else {})}
        return json.dumps(d, sort_keys=True).encode()

    def post_event(self, d: dict) -> Any:
        body = json.dumps(d, sort_keys=True).encode()
        return self.post(body)

    def work4(self) -> Dict[str, int]:
        """The webhook-triggered entry point: the inbox is drained, calendar and appointment events go to the scheduling worker, the rest to W1's."""
        def handle(claim):
            if not self.sched.handle(claim):
                self.worker.handle(claim)
        return self.inbox.process(handle, "w4-worker")

    def messages(self) -> list:
        return self.backend.messages()

    def live_events(self) -> list:
        return [e for e in self.cal.events() if e["status"] != "cancelled"]


# ═══ scenario helpers (used by the W4 test modules) ════════════════════════════════════════════════════
CRITERIA = [{"id": "budget", "label": "Budget at least 5000", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True}]
EMAIL = "lead1@example.invalid"
MON = ts("2027-01-18T09:00:00Z")                                                                                            # Monday 10:00 in Berlin


def loc(ts_, tz):
    return dt.datetime.fromtimestamp(ts_, dt.timezone.utc).astimezone(ZoneInfo(tz)).strftime("%a %H:%M")


def make_world(tmp_path, *, clock=None, quiet=QUIET, hours=HOURS, **cfg):
    from agentic_os.user_context import UserContextStore
    w = W4World(tmp_path / "w", clock)
    ctx = UserContextStore(str(tmp_path / "ctx"))
    for c in CRITERIA:
        ctx.add({"kind": "convention", "key": "qualify.criteria", "value": c}, actor="owner")
    w.use_context4(ctx, hours=hours, quiet=quiet)
    w.unattended_crm_and_followup()
    w.build_w4(**cfg)
    return w


def offered(w, tz="Europe/London", n=1):
    """A qualified lead, the proposal and the offer sent after a person approved it. Returns the appointment."""
    lead = w.qualified_lead(n, tz)
    a = w.sched.propose(lead["lead_id"])
    assert a and a["state"] == "proposed"
    w.approve_next("offer")
    return w.w4.appointment(a["appointment_id"])


def booked(w, tz="Europe/London", which=0):
    a = offered(w, tz)
    slot = a["proposal"]["slots"][which]
    w.post(w.chosen_event(EMAIL, slot["start_iso"]))
    w.work4()
    assert w.w4.appointment(a["appointment_id"])["state"] == "booking"
    w.approve_next("booking")
    return w.w4.appointment(a["appointment_id"])


def midweek(tmp_path, *, quiet=None, policy=True, tz="Europe/London", grant=True, binding="b-cal"):
    """Monday; the owner is busy Monday and Tuesday, so the first free time is Wednesday 09:00 in Berlin, and it is chosen and held."""
    quiet = quiet or {"start": "18:00", "end": "10:00", "timezone": "Europe/Berlin"}
    w = make_world(tmp_path, clock=Clock(MON), quiet=quiet)
    w.cal.owner_books("primary", ts("2027-01-18T08:00:00Z"), ts("2027-01-18T16:00:00Z"), "Monday is full")
    w.cal.owner_books("primary", ts("2027-01-19T08:00:00Z"), ts("2027-01-19T16:00:00Z"), "Tuesday is full")
    w.w1.set_route(T, "calendar", binding, actor="owner")
    kw = {}
    if grant:
        w.calendar_grant(binding_id=binding)
        kw["calendar_grant_id"] = "g-cal"
    if policy:
        w.appointment_policy()
        kw["appointment_policy_id"] = "p-appt"
    w.build_w4(**kw)
    a = offered(w, tz)
    slot = a["proposal"]["slots"][0]
    assert loc(slot["start"], "Europe/Berlin") == "Wed 09:00"
    w.post(w.chosen_event(EMAIL, slot["start_iso"]))
    w.work4()
    if not grant:
        w.approve_next("booking")
    return w, w.w4.appointment(a["appointment_id"])
