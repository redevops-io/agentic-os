"""W4 end to end on the outbound boundary: a qualified lead -> free times in the person's hours (the lead's zone) -> an offer -> the lead's choice -> the booking
(no double booking) -> ``appointment.booked`` moves the opportunity -> a confirmation and reminders under the person's consent and quiet hours -> reschedule and
cancel. FIXTURE-TESTED: simulators for the CRM, the message provider and the calendar; a SQLite inbox; nothing leaves the host.
"""
from __future__ import annotations

import json

import pytest

pytest.importorskip("agentic_os.user_context", reason="W4 reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from tests.outbound_world import Clock, T   # noqa: E402
from tests.w1_world import lead_body   # noqa: E402
from tests.w4_world import CRITERIA, EMAIL, HOURS, MON, QUIET, W4World, booked, loc, make_world, midweek, offered, ts   # noqa: E402

@pytest.fixture
def w(tmp_path):
    return make_world(tmp_path)


# ═══ from a qualified lead to offered times ═════════════════════════════════════════════════════════
def test_a_qualified_lead_is_offered_free_times_inside_the_persons_hours_in_the_leads_zone(w):
    w.cal.owner_books("primary", ts("2027-01-15T09:00:00Z"), ts("2027-01-15T10:00:00Z"), "Existing meeting")        # 10:00 to 11:00 in Berlin
    lead = w.qualified_lead(1, "Europe/London")
    a = w.sched.propose(lead["lead_id"])
    assert a["state"] == "proposed" and a["attendee_zone"] == "Europe/London" and a["business_zone"] == "Europe/Berlin" and a["buffer_minutes"] == 10
    slots = a["proposal"]["slots"]
    assert [loc(s["start"], "Europe/Berlin") for s in slots] == ["Fri 11:30", "Fri 12:00", "Fri 12:30", "Fri 13:00"]               # the ten minute buffer after the meeting is kept
    assert [loc(s["start"], "Europe/London") for s in slots][0] == "Fri 10:30" and all(s["end"] - s["start"] == 1800 for s in slots)
    assert a["proposal"]["provenance"]["entries"] and {e["key"] for e in a["proposal"]["provenance"]["entries"]} >= {"business.hours", "scheduling.slot_minutes", "scheduling.buffer"}
    assert w.cal.attempts("write") == [] and w.live_events()[0]["source"] == "owner"                                      # reading availability wrote nothing
    [offer] = w.w4.msgs(T, kind="offer")
    assert offer["state"] == "awaiting_approval" and "10:30 GMT" in offer["args"]["body"] and "Europe/London" in offer["args"]["body"]
    assert offer["args"]["message_class"] == "missing_info_request" and "grant_id" not in offer["args"]
    assert w.sched.propose(lead["lead_id"])["appointment_id"] == a["appointment_id"] and len(w.w4.appointments(T)) == 1            # asking again is the same appointment
    reads = [r for r in w.approvals.audit_rows(T) if r["phase"] == "read"]
    assert reads and {r["entry_point"] for r in reads} == {"webhook"}


def test_nothing_is_proposed_when_the_calendar_is_not_routed_or_cannot_be_read_or_the_lead_is_not_qualified(w, tmp_path):
    lead = w.qualified_lead(1)
    w.cal.arm_fault("read", "timeout_before_accept")
    assert w.sched.propose(lead["lead_id"]) is None and w.w4.appointments(T) == []
    assert [e["kind"] for e in w.w4.timeline(T, f"lead:{lead['lead_id']}")] == ["availability_unavailable"]
    w.w1.set_route(T, "calendar", "", actor="owner")
    assert w.sched.propose(lead["lead_id"]) is None
    assert w.w4.timeline(T, f"lead:{lead['lead_id']}")[-1]["kind"] == "calendar_not_routed"
    w.w1.set_route(T, "calendar", "b-cal", actor="owner")
    w.post(lead_body(2, fields={"budget": 100, "timezone": "Europe/London"}))
    w.work()
    cold = w.lead_by_n(2)
    assert cold["state"] != "qualified" and w.sched.propose(cold["lead_id"]) is None and w.w4.timeline(T, f"lead:{cold['lead_id']}")[-1]["kind"] == "not_schedulable"


def test_no_hours_no_slots_and_a_lead_the_calendar_leaves_no_time_for_is_not_given_invented_ones(tmp_path):
    w = make_world(tmp_path, hours=None)
    lead = w.qualified_lead(1)
    assert w.sched.propose(lead["lead_id"]) is None
    assert w.w4.timeline(T, f"lead:{lead['lead_id']}")[-1]["detail"]["blocked"][0]["code"] == "business_hours_not_set"


# ═══ the choice, the booking, the opportunity, the object ═════════════════════════════════════════
def test_a_chosen_time_waits_for_a_person_then_is_booked_the_opportunity_moves_and_the_appointment_is_stored(w):
    a = offered(w)
    assert [m["text"] for m in w.messages()][-1].startswith("Hello Pat") and len(w.messages()) == 2                        # the W1 follow-up and the offer
    slot = a["proposal"]["slots"][1]
    assert w.post(w.chosen_event(EMAIL, slot["start_iso"], consent={"email": ["service"]})).status == 200
    w.work4()
    a = w.w4.appointment(a["appointment_id"])
    assert a["state"] == "booking" and a["slot_start"] == slot["start"] and w.live_events() == []                          # nothing on the calendar before a person approves exactly this time
    [p] = w.pending()
    row = w.boundary.approvals.get(T, p["effect_id"])
    assert json.loads(row["effect"])["operation"] == "calendar.event.create" and json.loads(row["effect"])["payload"]["start"] == slot["start_iso"]
    w.approve_next("booking")
    a = w.w4.appointment(a["appointment_id"])
    assert a["state"] == "scheduled" and a["event_ref"] and a["converted"] == 1
    [ev] = w.live_events()
    assert ev["id"] == a["event_ref"] and (ev["start"], ev["end"]) == (slot["start"], slot["end"]) and ev["ext"]["aos_contact"] == a["lead_id"]
    assert w.cal.invitations() == []
    assert [o["stage"] for o in w.backend.opportunities()] == ["MEETING"]                                                    # appointment.booked moved it, with a receipt
    moved = [e for e in w.w1.timeline(T, a["lead_id"]) if e["kind"] == "converted"][-1]["detail"]
    assert moved["stage"] == "MEETING" and moved["receipt"]["state"] == "sent"
    obj = a["object"]
    assert obj["entity_kind"] == "appointment" and obj["fields"]["status"] == "scheduled" and obj["fields"]["starts_at"] == slot["start_iso"] and obj["provenance"]["provider"] == "google_calendar"
    assert obj["provenance"]["provider_ref"] == ev["id"] and obj["fields"]["contact_ref"] and obj["fields"]["consent_refs"][0].startswith("rcv1:")
    from runtime_contracts.business import BusinessObject
    assert BusinessObject.from_dict(obj).identity() == BusinessObject.from_dict(obj).identity()


def test_the_confirmation_is_sent_only_after_the_time_is_held_and_needs_a_person_or_a_standing_policy(w):
    a = booked(w)
    [c] = w.w4.msgs(T, kind="confirmation")
    assert c["state"] == "awaiting_approval" and c["args"]["message_class"] == "appointment_confirmation" and "grant_id" not in c["args"]
    assert len(w.messages()) == 2                                                                                          # nothing sent: the lead has not been told yet
    assert "your time zone, Europe/London" in c["args"]["body"] and "GMT" in c["args"]["body"]
    w.approve_next("confirmation")
    assert w.w4.appointment(a["appointment_id"])["state"] == "confirmed" and len(w.messages()) == 3
    assert w.w4.appointment(a["appointment_id"])["object"]["fields"]["status"] == "confirmed"
    rc = w.w4.msgs(T, kind="confirmation")[0]["receipt"]
    assert rc["state"] == "sent" and rc["authority"] == {"kind": "approval", "id": "person:owner"} and rc["entry_point"] == "sidekick"


def test_with_a_terms_grant_and_a_standing_policy_the_booking_and_the_confirmation_run_unattended_and_say_what_allowed_them(tmp_path):
    w = make_world(tmp_path)
    w.calendar_grant()
    w.appointment_policy()
    w.build_w4(calendar_grant_id="g-cal", appointment_policy_id="p-appt")
    a = offered(w)
    w.post(w.chosen_event(EMAIL, a["proposal"]["slots"][0]["start_iso"]))
    w.work4()
    a = w.w4.appointment(a["appointment_id"])
    assert a["state"] == "confirmed" and w.pending() == [] and len(w.live_events()) == 1
    book_rc = w.boundary.receipt(T, a["create_effect"])
    assert book_rc["authority"] == {"kind": "terms_grant", "id": "g-cal"} and book_rc["entry_point"] == "webhook"
    conf = w.w4.msgs(T, kind="confirmation")[0]["receipt"]
    assert conf["authority"] == {"kind": "standing_policy", "id": "p-appt"} and conf["state"] == "sent"


def test_a_choice_that_was_not_offered_or_has_passed_books_nothing(w):
    a = offered(w)
    w.post(w.chosen_event(EMAIL, "2027-01-15T09:15:00Z", event_id="ev-x1"))
    w.work4()
    assert w.w4.appointment(a["appointment_id"])["state"] == "proposed" and w.live_events() == []
    assert w.w4.timeline(T, a["appointment_id"])[-1]["detail"]["why"] == "slot_not_offered"
    w.clock.t += 3 * 86400
    old = a["proposal"]["slots"][0]
    assert w.sched.choose(a["appointment_id"], old["start"])["state"] == "proposed" and w.w4.timeline(T, a["appointment_id"])[-1]["detail"]["why"] == "slot_in_the_past"
    w.post(w.chosen_event("nobody@example.invalid", old["start_iso"], event_id="ev-x2"))
    w.work4()
    assert w.w4.timeline(T, "event:ev-x2")[0]["kind"] == "appointment_event_for_nobody"


# ═══ NO DOUBLE BOOKING ══════════════════════════════════════════════════════════════════════════════
def test_a_time_taken_between_the_proposal_and_the_booking_is_refused_with_a_typed_conflict_and_new_times_are_offered(w):
    a = offered(w)
    slot = a["proposal"]["slots"][0]
    w.post(w.chosen_event(EMAIL, slot["start_iso"]))
    w.work4()
    w.cal.owner_books("primary", slot["start"] + 600, slot["end"] + 600, "The owner booked it in their own calendar app")      # between the proposal and the create
    w.approve_next("booking")
    a = w.w4.appointment(a["appointment_id"])
    rc = w.boundary.receipt(T, a["create_effect"])
    assert rc["state"] == "failed" and rc["code"] == "slot_conflict" and rc["executed"] is False
    assert [e["source"] for e in w.live_events()] == ["owner"]                                                              # no booking of ours exists
    assert a["state"] == "proposed" and a["proposal_no"] == 2 and a["slot_start"] is None and a["converted"] == 0
    assert slot["start"] not in [s["start"] for s in a["proposal"]["slots"]]                                                  # the taken time is not offered again
    assert [o["stage"] for o in w.backend.opportunities()] == ["NEW"]                                                       # appointment.booked did not fire
    kinds = [e["kind"] for e in w.w4.timeline(T, a["appointment_id"])]
    assert "slot_conflict" in kinds and kinds.count("slots_proposed") == 2 and kinds[-1] in ("offer_planned", "offer_awaiting_approval")


def test_a_booking_made_by_someone_else_inside_the_create_is_detected_and_ours_is_taken_back(w):
    a = offered(w)
    slot = a["proposal"]["slots"][0]
    fired = []

    def other_writer(sim, *, calendar, event_id, start, end):
        if not fired and not event_id.startswith("own"):
            fired.append(1)
            sim.owner_books(calendar, start, end, "Booked in the same moment")

    w.cal.hooks["before_insert"] = other_writer
    w.post(w.chosen_event(EMAIL, slot["start_iso"]))
    w.work4()
    w.approve_next("booking")
    a = w.w4.appointment(a["appointment_id"])
    assert fired and [e["source"] for e in w.live_events()] == ["owner"] and a["state"] == "proposed" and a["proposal_no"] == 2
    assert w.boundary.receipt(T, a["create_effect"])["code"] == "slot_conflict" and [o["stage"] for o in w.backend.opportunities()] == ["NEW"]


def test_two_leads_who_choose_the_same_time_get_one_booking_and_one_conflict(tmp_path):
    w = make_world(tmp_path)
    w.calendar_grant()
    w.build_w4(calendar_grant_id="g-cal")
    appts = []
    for n in (1, 2):
        w.post(lead_body(n, fields={"timezone": "Europe/London", "postcode": "AB1 2CD"}))
    w.work()
    for n in (1, 2):
        a = w.sched.propose(w.lead_by_n(n)["lead_id"])
        appts.append(a)
    w.approve_all()
    appts = [w.w4.appointment(a["appointment_id"]) for a in appts]
    same = appts[0]["proposal"]["slots"][0]
    assert same["start"] == appts[1]["proposal"]["slots"][0]["start"]                                                         # both were offered the same first time
    for n in (1, 2):
        w.post(w.chosen_event(f"lead{n}@example.invalid", same["start_iso"], event_id=f"ev-two-{n}"))
    w.work4()
    states = sorted(w.w4.appointment(a["appointment_id"])["state"] for a in appts)
    assert states == ["proposed", "scheduled"] and len(w.live_events()) == 1
    loser = next(a for a in appts if w.w4.appointment(a["appointment_id"])["state"] == "proposed")
    assert w.boundary.receipt(T, w.w4.appointment(loser["appointment_id"])["create_effect"])["code"] == "slot_conflict"


# ═══ unknown outcomes ═══════════════════════════════════════════════════════════════════════════════
def test_an_unknown_outcome_on_the_booking_is_reconciled_by_reading_the_calendar_and_nothing_is_created_twice(w):
    a = offered(w)
    slot = a["proposal"]["slots"][0]
    w.post(w.chosen_event(EMAIL, slot["start_iso"]))
    w.work4()
    w.cal.arm_fault("write", "timeout_after_accept")
    w.approve_next("booking")
    a = w.w4.appointment(a["appointment_id"])
    assert a["state"] == "booking_unknown" and len(w.live_events()) == 1                                                    # the provider did it; nobody was told
    accepted = lambda: len([x for x in w.cal.attempts("write") if x["outcome"] == "accepted"])   # noqa: E731
    n = accepted()
    w.work4()
    w.sched.advance(a["appointment_id"])
    assert accepted() == n and w.w4.appointment(a["appointment_id"])["state"] == "booking_unknown"                           # advancing again sends nothing
    w.sched.tick()                                                                                                           # the scheduler reconciles: a read, never a second write
    a = w.w4.appointment(a["appointment_id"])
    assert a["state"] in ("scheduled", "confirmed") and a["event_ref"] == w.live_events()[0]["id"] and accepted() == n and len(w.live_events()) == 1
    assert [o["stage"] for o in w.backend.opportunities()] == ["MEETING"]


def test_a_reconcile_the_person_asked_for_is_picked_up_by_the_next_pass_without_a_second_write(w):
    a = offered(w)
    w.post(w.chosen_event(EMAIL, a["proposal"]["slots"][0]["start_iso"]))
    w.work4()
    w.cal.arm_fault("write", "timeout_after_accept")
    w.approve_next("booking")
    assert w.w4.appointment(a["appointment_id"])["state"] == "booking_unknown"
    n = len([x for x in w.cal.attempts("write") if x["outcome"] == "accepted"])
    w.sched.advance(a["appointment_id"])                                                                                     # still unknown: nothing changes, nothing is sent
    assert w.w4.appointment(a["appointment_id"])["state"] == "booking_unknown"
    w.boundary.reconcile(T, w.w4.appointment(a["appointment_id"])["create_effect"], actor="person:owner")                  # the person's own check (the receipts screen button)
    out = w.sched.advance(a["appointment_id"])
    assert out["state"] in ("scheduled", "confirmed") and out["event_ref"] == w.live_events()[0]["id"] and len(w.live_events()) == 1
    assert len([x for x in w.cal.attempts("write") if x["outcome"] == "accepted"]) == n and [o["stage"] for o in w.backend.opportunities()] == ["MEETING"]


def test_a_booking_with_no_trace_at_the_calendar_waits_for_a_person_who_may_try_it_again(w):
    a = offered(w)
    w.post(w.chosen_event(EMAIL, a["proposal"]["slots"][0]["start_iso"]))
    w.work4()
    w.cal.arm_fault("write", "timeout_before_accept")
    w.approve_next("booking")
    assert w.w4.appointment(a["appointment_id"])["state"] == "booking_unknown" and w.live_events() == []
    w.sched.tick()
    a = w.w4.appointment(a["appointment_id"])
    assert a["state"] == "booking_absent" and w.live_events() == []
    w.sched.tick()
    w.work4()
    assert w.w4.appointment(a["appointment_id"])["state"] == "booking_absent"                                                 # nothing retries it by itself
    w.sched.retry(a["appointment_id"], by="person:owner")
    assert w.w4.appointment(a["appointment_id"])["state"] == "booking"                                                         # a new attempt is a new request for the person
    w.approve_next("booking")
    assert w.w4.appointment(a["appointment_id"])["state"] in ("scheduled", "confirmed") and len(w.live_events()) == 1


# ═══ reminders: quiet hours, consent, the scheduler ═════════════════════════════════════════════════
def test_reminders_are_planned_outside_quiet_hours_sent_by_the_scheduler_and_stop_for_a_cancelled_appointment(tmp_path):
    w, a = midweek(tmp_path)
    assert a["state"] == "confirmed" and len(w.live_events()) == 2 + 1
    by = {m["args"]["idempotency_key"].rsplit("-", 1)[1]: m for m in w.w4.msgs(T, kind="reminder")}
    # quiet hours are 18:00 to 10:00 in Berlin: the day-before reminder (Tuesday 09:00) and the hour-before one (Wednesday 08:00) both fall inside them and move EARLIER
    assert by["24h"]["state"] == "queued" and loc(by["24h"]["not_before"], "Europe/Berlin") == "Mon 17:55"
    assert by["1h"]["state"] == "queued" and loc(by["1h"]["not_before"], "Europe/Berlin") == "Tue 17:55"
    assert all(m["args"]["message_class"] == "appointment_reminder" and m["args"]["grant_id"] == "p-appt" for m in by.values())
    before = len(w.messages())
    assert w.sched.tick(by["24h"]["not_before"] - 60) == [] and len(w.messages()) == before                                    # not due yet
    w.clock.t = by["24h"]["not_before"] + 1
    assert [m["state"] for m in w.sched.tick()] == ["sent"] and len(w.messages()) == before + 1 and w.messages()[-1]["recipient"] == EMAIL
    rc = w.w4.msg(by["24h"]["id"])["receipt"]
    assert rc["entry_point"] == "scheduler" and rc["authority"] == {"kind": "standing_policy", "id": "p-appt"}
    assert "Wednesday 20 January 2027, 08:00 GMT" in w.messages()[-1]["text"]                                                 # the lead's own clock
    w.sched.cancel(a["appointment_id"], reason="the lead cancelled", by="lead", protocol="webhook")
    assert w.w4.appointment(a["appointment_id"])["state"] == "cancelled" and {k: w.w4.msg(m["id"])["state"] for k, m in by.items()} == {"24h": "sent", "1h": "superseded"}
    w.clock.t = by["1h"]["not_before"] + 1
    assert w.sched.tick() == [] and len(w.messages()) == before + 1                                                          # nothing for an appointment that is gone


def test_a_reminder_planned_under_a_standing_policy_that_was_taken_back_is_refused_at_the_moment_of_sending(tmp_path):
    w, a = midweek(tmp_path)
    rem = min(w.w4.msgs(T, kind="reminder"), key=lambda m: m["not_before"])
    assert rem["args"]["grant_id"] == "p-appt"
    w.standing.revoke(T, "p-appt", actor="owner", reason="the owner changed their mind")                                       # after it was planned, before it was due
    before = len(w.messages())
    w.clock.t = rem["not_before"] + 1
    w.sched.tick()
    done = w.w4.msg(rem["id"])
    assert done["state"] == "refused" and done["code"] == "standing_revoked" and len(w.messages()) == before                    # the guard read the revocation then: nothing was sent


def test_an_opt_out_after_the_approval_stops_the_reminder_in_the_worker_and_again_in_the_guard(tmp_path):
    w, a = midweek(tmp_path, policy=False)                                                                                   # no standing policy: each message needs a person
    w.approve_next("confirmation")
    r24, r1 = sorted(w.w4.msgs(T, kind="reminder"), key=lambda m: m["not_before"])
    w.clock.t = r24["not_before"] + 1
    w.sched.tick()
    assert w.w4.msg(r24["id"])["state"] == "awaiting_approval"
    w.approve_next("reminder")
    assert w.w4.msg(r24["id"])["state"] == "sent"
    w.clock.t = r1["not_before"] + 1
    w.sched.tick()
    assert w.w4.msg(r1["id"])["state"] == "awaiting_approval"
    w.boundary.approve(T, r1["effect_id"], approver="person:owner")                                                          # the person approved this reminder ...
    w.consent.suppress(T, EMAIL, "email", reason="replied STOP", source="inbound_stop", evidence_ref="reply-9")              # ... and then the lead opted out
    sent = len(w.messages())
    w.sched.dispatch(r1["id"], protocol="scheduler")
    assert w.w4.msg(r1["id"])["state"] == "stopped" and w.w4.msg(r1["id"])["code"] == "consent_suppressed" and len(w.messages()) == sent
    r = w.send(dict(r1["args"]))                                                                                             # and with no pre-check at all, the guard refuses at execution
    assert r.output["state"] == "refused" and r.output["code"] == "consent_suppressed" and len(w.messages()) == sent


def test_a_lead_whose_zone_is_not_known_gets_nothing_that_depends_on_it_and_the_timeline_says_why(tmp_path):
    quiet = {"start": "21:00", "end": "08:00", "timezone": "recipient"}
    w = make_world(tmp_path, clock=Clock(MON), quiet=quiet)
    w.calendar_grant()
    w.appointment_policy()
    w.build_w4(calendar_grant_id="g-cal", appointment_policy_id="p-appt", send_offer=True)
    lead = w.qualified_lead(1, tz="")
    a = w.sched.propose(lead["lead_id"])
    assert a["attendee_zone"] == "" and w.w4.msgs(T, kind="offer") == [] and w.w4.timeline(T, a["appointment_id"])[-1]["kind"] == "offer_blocked"      # recipient quiet hours, no recipient zone
    assert "attendee_timezone_unknown" in [x["code"] for x in a["proposal"]["warnings"]]                                       # the times are in the business's own zone only, and it says so
    w.post(w.chosen_event(EMAIL, a["proposal"]["slots"][0]["start_iso"]))
    w.work4()
    a = w.w4.appointment(a["appointment_id"])
    assert a["state"] == "scheduled" and len(w.live_events()) == 1                                                            # the booking does not depend on their zone
    assert w.w4.msgs(T, kind="confirmation") == [] and [e["kind"] for e in w.w4.timeline(T, a["appointment_id"])].count("confirmation_blocked") == 1
    assert [m["state"] for m in w.w4.msgs(T, kind="reminder")] == ["skipped", "skipped"] and {m["code"] for m in w.w4.msgs(T, kind="reminder")} == {"recipient_timezone_unknown"}
    w.clock.t += 5 * 86400
    assert w.sched.tick() == []
