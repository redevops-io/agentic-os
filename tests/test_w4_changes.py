"""W4 after the booking: reschedule and cancel (idempotent, through the same boundary), changes made on the calendar itself (a change notification is a reason to
look, never state), time zones and daylight saving in the whole workflow. FIXTURE-TESTED: simulators; nothing leaves the host."""
from __future__ import annotations

import pytest

pytest.importorskip("agentic_os.user_context", reason="W4 reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from agentic_os.integration.webhook_route import handle_webhook   # noqa: E402
from tests.outbound_world import Clock, T   # noqa: E402
from tests.w4_world import EMAIL, loc, make_world, midweek, offered, ts   # noqa: E402

THU_10 = "2027-01-21T09:00:00Z"                                                                                            # Thursday 10:00 in Berlin


def writes(w):
    return len([x for x in w.cal.attempts("write") if x["outcome"] == "accepted"])


# ═══ reschedule ═════════════════════════════════════════════════════════════════════════════════════
def test_a_reschedule_moves_the_event_and_the_reminders_tells_the_lead_and_is_idempotent(tmp_path):
    w, a = midweek(tmp_path)
    aid = a["appointment_id"]
    old = a["slot_start"]
    old_rems = w.w4.msgs(T, kind="reminder")
    n = writes(w)
    out = w.sched.reschedule(aid, ts(THU_10), by="person:owner")
    assert out["state"] == "confirmed" and out["slot_start"] == ts(THU_10) and out["slot_end"] - out["slot_start"] == 1800 and out["reschedules"] == 1
    [ev] = [e for e in w.live_events() if e["id"] == a["event_ref"]]
    assert (ev["start"], ev["end"]) == (ts(THU_10), ts(THU_10) + 1800) and writes(w) == n + 1
    assert {w.w4.msg(m["id"])["state"] for m in old_rems} == {"superseded"}                                                  # the old reminders will not go
    new_rems = [m for m in w.w4.msgs(T, kind="reminder") if m["slot_start"] == ts(THU_10)]
    assert len(new_rems) == 2 and {m["state"] for m in new_rems} == {"queued"} and all(m["not_before"] > w.clock() for m in new_rems)
    conf = [m for m in w.w4.msgs(T, kind="confirmation") if m["slot_start"] == ts(THU_10)]
    assert len(conf) == 1 and conf[0]["state"] == "sent" and "Thursday 21 January 2027, 09:00 GMT" in w.messages()[-1]["text"]      # the new time, in the lead's zone
    obj = out["object"]
    assert obj["fields"]["starts_at"] == THU_10 and obj["fields"]["status"] in ("scheduled", "confirmed")
    assert w.sched.reschedule(aid, ts(THU_10), by="person:owner")["slot_start"] == ts(THU_10) and writes(w) == n + 1          # the same move again changes nothing
    back = w.sched.reschedule(aid, old, by="person:owner")                                                                   # a move back is a new move, not a replay
    assert back["slot_start"] == old and back["reschedules"] == 2 and writes(w) == n + 2


def test_a_reschedule_to_a_time_that_is_taken_or_was_never_free_changes_nothing(tmp_path):
    w, a = midweek(tmp_path)
    w.cal.owner_books("primary", ts(THU_10), ts(THU_10) + 1800, "Thursday 10:00 is taken")
    n = writes(w)
    out = w.sched.reschedule(a["appointment_id"], ts(THU_10), by="person:owner")
    assert out["slot_start"] == a["slot_start"] and writes(w) == n and w.w4.timeline(T, a["appointment_id"])[-1]["detail"]["why"] == "slot_not_available"
    assert w.sched.reschedule(a["appointment_id"], ts("2027-01-23T09:00:00Z"), by="person:owner")["slot_start"] == a["slot_start"]            # a Saturday: outside the hours


def test_a_reschedule_approved_after_the_owner_edited_the_event_is_refused_on_the_etag(tmp_path):
    w, a = midweek(tmp_path, grant=False)
    aid = a["appointment_id"]
    out = w.sched.reschedule(aid, ts(THU_10), by="person:owner")
    assert out["state"] == "rescheduling" and w.live_events()[-1]["start"] != ts(THU_10)                                      # waits for a person; nothing moved
    w.cal.patch(credential=None, calendar="primary", event_id=a["event_ref"], title="The owner renamed it")                      # the event changed after the proposal was read
    w.approve_next("change")
    a = w.w4.appointment(aid)
    assert a["state"] == "scheduled" and a["slot_start"] == ts("2027-01-20T08:00:00Z") and a["reschedules"] == 0 and a["code"] == "stale_etag"
    assert w.cal.event("primary", a["event_ref"])["start"] == ts("2027-01-20T08:00:00Z")
    again = w.sched.reschedule(aid, ts(THU_10), by="person:owner")                                                           # asking again reads the fresh etag
    assert again["state"] == "rescheduling"
    w.approve_next("change")
    assert w.w4.appointment(aid)["slot_start"] == ts(THU_10)


# ═══ cancel ═════════════════════════════════════════════════════════════════════════════════════════
def test_a_cancel_is_idempotent_releases_the_time_stops_the_reminders_and_tells_the_lead_only_with_approval(tmp_path):
    w, a = midweek(tmp_path)
    aid = a["appointment_id"]
    n, sent = writes(w), len(w.messages())
    out = w.sched.cancel(aid, reason="the lead asked", by="person:owner")
    assert out["state"] == "cancelled" and writes(w) == n + 1 and w.cal.event("primary", a["event_ref"])["deleted"] == 1
    assert all(m["state"] in ("superseded", "sent") for m in w.w4.msgs(T, kind="reminder"))
    [notice] = w.w4.msgs(T, kind="notice")
    assert notice["state"] == "awaiting_approval" and "grant_id" not in notice["args"] and len(w.messages()) == sent             # a cancellation notice is always a person's decision
    for _ in range(3):
        assert w.sched.cancel(aid, reason="again", by="person:owner")["state"] == "cancelled"
    assert writes(w) == n + 1 and len(w.w4.msgs(T, kind="notice")) == 1                                                       # nothing is done twice
    w.approve_next("notice")
    assert len(w.messages()) == sent + 1 and "has been cancelled" in w.messages()[-1]["text"]
    assert w.w4.appointment(aid)["object"]["fields"]["status"] == "cancelled"
    # the opportunity stays where the booking moved it: a cancellation is not a loss and nothing here decides one
    assert [o["stage"] for o in w.backend.opportunities()] == ["MEETING"]


def test_a_lead_can_ask_to_cancel_and_the_cancel_still_needs_the_persons_authority(tmp_path):
    w, a = midweek(tmp_path, grant=False)
    aid = a["appointment_id"]
    w.post_event({"type": "appointment.cancel_requested", "id": "ev-cancel-1", "contact": {"email": EMAIL}, "reason": "something came up"})
    w.work4()
    a = w.w4.appointment(aid)
    assert a["state"] == "cancelling" and w.cal.event("primary", a["event_ref"])["deleted"] == 0                                # the request is not authority
    w.approve_next("change")
    assert w.w4.appointment(aid)["state"] == "cancelled" and w.cal.event("primary", a["event_ref"])["deleted"] == 1
    rc = w.boundary.receipt(T, w.w4.appointment(aid)["change_effect"])
    assert rc["authority"] == {"kind": "approval", "id": "person:owner"} and rc["entry_point"] == "webhook"
    assert w.cal.invitations() == []


def test_a_person_who_refuses_the_cancel_leaves_the_appointment_as_it_was(tmp_path):
    w, a = midweek(tmp_path, grant=False)
    aid = a["appointment_id"]
    w.sched.cancel(aid, reason="x", by="person:owner")
    [p] = [p for p in w.pending() if w.w4.by_effect(p["effect_id"])[0] == "change"]
    w.sk4.reject(p["effect_id"], person="person:owner")
    assert w.w4.appointment(aid)["state"] == "scheduled" and w.w4.appointment(aid)["code"] == "approval_rejected" and w.cal.event("primary", a["event_ref"])["deleted"] == 0


def test_cancelling_an_offer_that_was_never_booked_calls_no_provider(tmp_path):
    w = make_world(tmp_path)
    a = offered(w)
    n = len(w.cal.attempts())
    out = w.sched.cancel(a["appointment_id"], reason="not interested", by="lead")
    assert out["state"] == "cancelled" and len(w.cal.attempts()) == n and w.w4.timeline(T, a["appointment_id"])[-1]["detail"]["event"] is False


# ═══ changes made on the calendar itself ════════════════════════════════════════════════════════════
TOKEN = "".join(["chan", "-", "tok", "-", "w4"])
STATE = "".join(["client", "-", "st", "-", "w4"])


def _watch(w, provider):
    w.inbox._secrets["google_calendar"], w.inbox._secrets["microsoft_graph_calendar"] = TOKEN, STATE

    def deliver(prov, h, b):
        return handle_webhook(w.inbox, prov, "POST", {}, h, b)
    if provider == "google_calendar":
        ch = w.cal.google_watch(calendar="primary", address="https://hook.invalid/x", token=TOKEN)
        h, b = w.cal.google_request(ch["id"], "sync")
        deliver("google_calendar", h, b)
    else:
        w.cal.graph_subscribe(resource="me/events", notification_url="https://hook.invalid/x", client_state=STATE,
                              deliver_validation=lambda url, tok: (lambda r: (r.status, r.body))(handle_webhook(w.inbox, "microsoft_graph_calendar", "POST", {"validationToken": tok}, {}, b"")))
    return deliver


@pytest.mark.parametrize("bid,provider", [("b-cal", "google_calendar"), ("b-msal", "microsoft_graph_calendar")])
def test_a_booking_the_owner_deletes_or_moves_in_their_own_calendar_is_found_by_reading_it_and_nothing_is_sent(tmp_path, bid, provider):
    w, a = midweek(tmp_path, binding=bid)
    aid = a["appointment_id"]
    deliver = _watch(w, provider)
    w.work4()
    sent = len(w.messages())
    # the owner moves the event
    w.cal.patch(credential=None, calendar="primary", event_id=a["event_ref"], start=ts(THU_10), end=ts(THU_10) + 1800)
    assert w.cal.deliver_pending(deliver) >= 1
    assert w.work4()["done"] >= 1
    a2 = w.w4.appointment(aid)
    assert a2["state"] == "needs_attention" and a2["code"] == "moved_on_the_calendar" and a2["slot_start"] == ts(THU_10)
    assert {m["state"] for m in w.w4.msgs(T, kind="reminder") if m["slot_start"] == a["slot_start"]} == {"superseded"}
    assert len(w.messages()) == sent                                                                                         # a notification never sends anything
    # the owner books something over it afterwards: reported once, not acted on
    w.clock.t += 60
    w.cal.owner_books("primary", ts(THU_10) + 300, ts(THU_10) + 2100, "Overlaps the call")
    w.cal.deliver_pending(deliver)
    w.work4()
    assert [e["kind"] for e in w.w4.timeline(T, aid)].count("overlap_found") == 1
    # then deletes it
    w.cal.delete(credential=None, calendar="primary", event_id=a["event_ref"])
    w.cal.deliver_pending(deliver)
    w.work4()
    assert w.w4.appointment(aid)["state"] == "cancelled_externally" and len(w.messages()) == sent


def test_a_forged_or_replayed_notification_can_at_worst_cause_a_read(tmp_path):
    w, a = midweek(tmp_path)
    deliver = _watch(w, "google_calendar")
    h, body = w.cal.google_request(w.cal.channels()[0]["id"], "not_exists")
    forged = dict(h, **{"X-Goog-Channel-Token": "wrong"})
    assert deliver("google_calendar", forged, body).status == 401                                                            # nothing stored, nothing read
    reads = len(w.cal.attempts("read"))
    assert deliver("google_calendar", h, body).status == 200 and deliver("google_calendar", h, body).body == {"status": "duplicate"}
    w.work4()
    assert w.w4.appointment(a["appointment_id"])["state"] == "confirmed"                                                     # the notification said "gone"; the calendar said otherwise
    assert len(w.cal.attempts("read")) > reads


def test_a_graph_lifecycle_notification_is_surfaced_and_not_acted_on(tmp_path):
    w, a = midweek(tmp_path, binding="b-msal")
    _watch(w, "microsoft_graph_calendar")
    sub = w.cal.channels()[0]
    h, b = w.cal.graph_lifecycle_request(sub["id"], "reauthorizationRequired")
    assert handle_webhook(w.inbox, "microsoft_graph_calendar", "POST", {}, h, b).status == 200
    w.work4()
    assert any(e["kind"] == "calendar_subscription_needs_attention" for e in w.w4.timeline(T, "calendar:microsoft_graph_calendar")) and w.w4.appointment(a["appointment_id"])["state"] == "confirmed"


# ═══ time zones and daylight saving, in the whole workflow ══════════════════════════════════════════
@pytest.mark.parametrize("day,first_berlin,label", [("2027-03-22", "Mon 13:00", "EDT"), ("2027-03-29", "Mon 14:00", "EDT")])
def test_the_offer_and_the_confirmation_use_the_leads_own_clock_on_both_sides_of_the_clock_changes(tmp_path, day, first_berlin, label):
    # New York changed its clocks on 2027-03-14, Berlin on 2027-03-28: in the week of the 22nd they are five hours apart, in the week of the 29th six.
    w = make_world(tmp_path, clock=Clock(ts(f"{day}T09:00:00Z")))
    w.calendar_grant()
    w.appointment_policy()
    w.build_w4(calendar_grant_id="g-cal", appointment_policy_id="p-appt")
    a = offered(w, tz="America/New_York")
    slots = a["proposal"]["slots"]
    assert loc(slots[0]["start"], "Europe/Berlin") == first_berlin and slots[0]["start_iso"] == f"{day}T12:00:00Z"            # 08:00 EDT is 12:00Z in both weeks
    offer = w.messages()[-1]["text"]
    assert f"08:00 {label}" in offer and "America/New_York" in offer and "CET" not in offer and "CEST" not in offer
    w.post(w.chosen_event(EMAIL, slots[1]["start_iso"]))
    w.work4()
    a = w.w4.appointment(a["appointment_id"])
    assert a["state"] == "confirmed" and f"08:30 {label}" in w.messages()[-1]["text"] and a["object"]["fields"]["starts_at"] == f"{day}T12:30:00Z"
    [ev] = w.live_events()
    assert ev["start"] == ts(f"{day}T12:30:00Z") and ev["tz"] == "Europe/Berlin"                                              # the owner's calendar shows it in the owner's zone
