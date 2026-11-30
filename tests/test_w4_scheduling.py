"""W4, slot proposals and reminder times across time zones, daylight-saving changes and attendees in other zones. Pure functions; FIXTURE-TESTED."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from agentic_os.integration import proposals
from agentic_os.integration.scheduling import propose_slots_tz, reminder_times
from zoneinfo import ZoneInfo

WEEK = {d: [["09:00", "17:00"]] for d in ("mon", "tue", "wed", "thu", "fri")}


def res(tz="Europe/Berlin", days=None, slot=60, buffer=0):
    v = {"business.hours": {"timezone": tz, "days": days or WEEK}, "scheduling.slot_minutes": slot, "scheduling.buffer": buffer}
    return SimpleNamespace(values=v, sources={}, applied=[], conflicts=[], skipped=[], discrepancies=[], objectives=[], terms={}, capability_id="operations.scheduling")


def utc(text):
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def local(ts, tz):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).astimezone(ZoneInfo(tz))


def starts(out, tz="Europe/Berlin"):
    return [local(s["start"], tz).strftime("%m-%d %H:%M") for s in out["slots"]]


# ═══ one attendee in another zone, across the two weeks the US and Europe change their clocks on different dates ══════════════════════
def test_the_overlap_with_new_york_shifts_by_an_hour_when_the_clocks_change_on_different_dates():
    # Monday 2027-03-22: the US changed on 03-14 (New York is on EDT, UTC-4), Europe has not yet (Berlin is on CET, UTC+1): five hours apart.
    # Monday 2027-03-29: Europe changed on 03-28 (Berlin on CEST, UTC+2): six hours apart again.
    ny = [{"id": "lead", "timezone": "America/New_York"}]
    a = propose_slots_tz(res(), now=utc("2027-03-22T06:00:00Z"), busy=[], attendees=ny, count=4, days_ahead=1)
    assert starts(a) == ["03-22 13:00", "03-22 14:00", "03-22 15:00", "03-22 16:00"]          # 13:00 in Berlin is 08:00 in New York
    assert a["slots"][0]["attendees"][0]["local"].endswith("08:00 EDT") and a["slots"][0]["local"].endswith("13:00 CET")
    b = propose_slots_tz(res(), now=utc("2027-03-29T06:00:00Z"), busy=[], attendees=ny, count=4, days_ahead=2)
    assert starts(b) == ["03-29 14:00", "03-29 15:00", "03-29 16:00", "03-30 14:00"]           # now 14:00 in Berlin is 08:00 in New York
    assert b["slots"][0]["local"].endswith("14:00 CEST") and b["slots"][0]["attendees"][0]["local"].endswith("08:00 EDT")
    assert a["blocked"] == [] and b["blocked"] == []


def test_a_half_hour_and_a_45_minute_zone_are_applied_exactly():
    kol = [{"id": "x", "timezone": "Asia/Kolkata"}]                                            # UTC+5:30: Berlin in winter is 4:30 behind
    out = propose_slots_tz(res(), now=utc("2027-01-18T06:00:00Z"), busy=[], attendees=kol, count=9, days_ahead=1)
    assert starts(out)[:6] == [f"01-18 {h}:00" for h in ("09", "10", "11", "12", "13", "14")]
    assert out["slots"][5]["attendees"][0]["local"].endswith("18:30 IST")                       # 14:00 in Berlin is 18:30 in Kolkata; it ends at 19:30, before the attendee's 20:00
    ktm = propose_slots_tz(res("Asia/Kathmandu", slot=60), now=utc("2027-01-18T00:00:00Z"), busy=[], count=3, days_ahead=1)
    assert [local(s["start"], "Asia/Kathmandu").strftime("%H:%M") for s in ktm["slots"]] == ["09:00", "10:00", "11:00"]     # aligned to the LOCAL hour (UTC+5:45)
    old = proposals.propose_slots(res("Asia/Kathmandu", slot=60), now=utc("2027-01-18T00:00:00Z"), busy=[], count=3)
    assert {local(s["start"], "Asia/Kathmandu").strftime("%M") for s in old["slots"]} != {"00"}   # why this module exists: the older function aligns to the epoch


def test_two_attendees_in_far_apart_zones_leave_no_slot_and_the_answer_names_the_zones():
    people = [{"id": "a", "timezone": "America/New_York"}, {"id": "b", "timezone": "Australia/Sydney"}]
    out = propose_slots_tz(res(), now=utc("2027-01-18T06:00:00Z"), busy=[], attendees=people, days_ahead=14)
    assert out["slots"] == [] and out["blocked"][0]["code"] == "no_hours_in_common" and "Australia/Sydney" in out["blocked"][0]["zones"]
    ok = propose_slots_tz(res(), now=utc("2027-01-18T06:00:00Z"), busy=[], attendees=[people[0], {"id": "c", "timezone": "Europe/London"}], days_ahead=3, count=3)
    assert starts(ok)[0] == "01-18 14:00" and len(ok["slots"][0]["attendees"]) == 2 and ok["slots"][0]["attendees"][1]["local"].endswith("13:00 GMT")


# ═══ daylight saving inside the opening hours ═════════════════════════════════════════════════════════
def test_a_day_that_loses_an_hour_has_no_slot_in_the_hour_that_does_not_exist():
    night = {"sun": [["00:30", "04:30"]]}                                                      # 2027-03-28: Berlin goes 02:00 -> 03:00
    out = propose_slots_tz(res(days=night), now=utc("2027-03-27T12:00:00Z"), busy=[], count=9, days_ahead=2, notice_minutes=0)
    got = [local(s["start"], "Europe/Berlin").strftime("%H:%M") for s in out["slots"]]
    assert got == ["00:30", "01:30", "03:30"]                                                   # three real hours, not four; nothing at 02:30
    assert [s["end"] - s["start"] for s in out["slots"]] == [3600] * 3 and all(proposals.in_business_hours(s["start"], {"timezone": "Europe/Berlin", "days": night}) for s in out["slots"])


def test_a_day_that_gains_an_hour_offers_the_hour_that_happens_twice_once_each():
    night = {"sun": [["00:30", "04:30"]]}                                                      # 2027-10-31: Berlin goes 03:00 -> 02:00
    out = propose_slots_tz(res(days=night), now=utc("2027-10-30T12:00:00Z"), busy=[], count=9, days_ahead=2, notice_minutes=0)
    assert len(out["slots"]) == 5 and len({s["start"] for s in out["slots"]}) == 5               # five real hours
    zones = [local(s["start"], "Europe/Berlin").strftime("%H:%M %Z") for s in out["slots"]]
    assert zones == ["00:30 CEST", "01:30 CEST", "02:30 CEST", "02:30 CET", "03:30 CET"]


def test_an_ordinary_week_keeps_the_same_wall_clock_hours_on_both_sides_of_a_change():
    out = propose_slots_tz(res(slot=60), now=utc("2027-03-25T06:00:00Z"), busy=[], count=60, days_ahead=8, notice_minutes=0)
    by_day = {}
    for s in out["slots"]:
        by_day.setdefault(local(s["start"], "Europe/Berlin").strftime("%m-%d"), []).append(local(s["start"], "Europe/Berlin").strftime("%H:%M"))
    assert by_day["03-26"] == by_day["03-29"] == [f"{h:02d}:00" for h in range(9, 17)]           # CET on the Friday, CEST on the Monday: both 09:00 to 16:00 local
    assert utc("2027-03-26T08:00:00Z") in {s["start"] for s in out["slots"]} and utc("2027-03-29T07:00:00Z") in {s["start"] for s in out["slots"]}


# ═══ the person's own keys, busy time, notice and refusals ══════════════════════════════════════════
def test_the_persons_slot_length_and_buffer_shape_the_slots_and_busy_time_is_kept_clear():
    busy = [(utc("2027-01-18T10:00:00Z"), utc("2027-01-18T10:30:00Z"))]                         # 11:00 to 11:30 in Berlin
    out = propose_slots_tz(res(slot=30, buffer=15), now=utc("2027-01-18T07:00:00Z"), busy=busy, count=6, days_ahead=1, notice_minutes=0)
    ok = starts(out)
    assert "01-18 10:30" not in ok and "01-18 11:00" not in ok and "01-18 11:30" not in ok         # 15 minutes either side of the busy block stays free
    assert "01-18 10:00" in ok and "01-18 12:00" in ok                                              # a slot that only touches the buffer is allowed
    assert out["slot_minutes"] == 30 and out["buffer_minutes"] == 15
    assert out["authority"]["decided_here"] is False


def test_the_notice_period_keeps_the_first_slot_out_of_the_next_hour():
    out = propose_slots_tz(res(), now=utc("2027-01-18T07:30:00Z"), busy=[], count=1, days_ahead=1, notice_minutes=60)        # 08:30 in Berlin
    assert starts(out) == ["01-18 10:00"]                                                       # 08:30 plus an hour is 09:30; the slots are on the hour: the next is 10:00
    assert utc("2027-01-18T07:30:00Z") + 3600 <= out["slots"][0]["start"]


def test_nothing_is_invented_when_the_hours_the_zone_or_the_attendees_zone_are_missing_or_wrong():
    none = SimpleNamespace(values={}, sources={}, applied=[], conflicts=[], skipped=[], discrepancies=[], objectives=[], terms={}, capability_id="x")
    assert propose_slots_tz(none, now=1.8e9, busy=[])["blocked"][0]["code"] == "business_hours_not_set"
    bad = SimpleNamespace(values={"business.hours": {"timezone": "Mars/Base", "days": WEEK}}, sources={}, applied=[], conflicts=[], skipped=[], discrepancies=[], objectives=[], terms={}, capability_id="x")
    assert propose_slots_tz(bad, now=1.8e9, busy=[])["blocked"][0]["code"] == "invalid_constraint"
    out = propose_slots_tz(res(), now=utc("2027-01-18T06:00:00Z"), busy=[], attendees=[{"id": "a", "timezone": "Nowhere/Land"}])
    assert out["slots"] == [] and out["blocked"][0]["code"] == "invalid_attendee_timezone"
    unknown = propose_slots_tz(res(), now=utc("2027-01-18T06:00:00Z"), busy=[], count=2, days_ahead=1)
    assert len(unknown["slots"]) == 2 and unknown["warnings"][0]["code"] == "attendee_timezone_unknown" and unknown["slots"][0]["attendees"] == []
    from_fact = propose_slots_tz(res(), now=utc("2027-01-18T06:00:00Z"), busy=[], facts={"customer.timezone": "America/New_York"}, count=1, days_ahead=1)
    assert from_fact["attendees"][0]["timezone"] == "America/New_York" and starts(from_fact) == ["01-18 14:00"]


def test_a_fully_busy_week_is_blocked_with_a_reason_not_an_empty_list():
    busy = [(utc("2027-01-18T00:00:00Z"), utc("2027-01-26T00:00:00Z"))]
    out = propose_slots_tz(res(), now=utc("2027-01-18T06:00:00Z"), busy=busy, days_ahead=4)
    assert out["slots"] == [] and out["blocked"][0]["code"] == "no_open_slot"


# ═══ reminders ══════════════════════════════════════════════════════════════════════════════════════════
QUIET = {"start": "21:00", "end": "08:00", "timezone": "Europe/Berlin"}


def test_a_reminder_in_quiet_hours_moves_earlier_never_later():
    start = utc("2027-01-20T07:30:00Z")                                                         # 08:30 in Berlin
    r = reminder_times(start, now=utc("2027-01-15T08:00:00Z"), quiet=QUIET)
    day_before, hour_before = r
    assert day_before["status"] == "planned" and local(day_before["send_at"], "Europe/Berlin").strftime("%m-%d %H:%M") == "01-19 08:30"
    assert hour_before["status"] == "planned" and local(hour_before["send_at"], "Europe/Berlin").strftime("%m-%d %H:%M") == "01-19 20:55"       # 07:30 is quiet: the evening before
    assert all(x["send_at"] <= start for x in r if x["send_at"]) and hour_before["send_at"] < hour_before["target"]


def test_a_recipients_own_quiet_hours_use_their_zone_and_an_unknown_zone_sends_nothing():
    start = utc("2027-01-20T15:00:00Z")                                                         # 10:00 in New York
    q = {"start": "21:00", "end": "08:00", "timezone": "recipient"}
    r = reminder_times(start, now=utc("2027-01-15T08:00:00Z"), quiet=q, recipient_zone="America/New_York")
    assert [x["status"] for x in r] == ["planned", "planned"] and local(r[1]["send_at"], "America/New_York").strftime("%H:%M") == "09:00"
    assert local(r[0]["send_at"], "America/New_York").strftime("%m-%d %H:%M") == "01-19 10:00"
    unknown = reminder_times(start, now=utc("2027-01-15T08:00:00Z"), quiet=q)
    assert [x["status"] for x in unknown] == ["skipped", "skipped"] and {x["reason"] for x in unknown} == {"recipient_timezone_unknown"}


def test_reminders_that_are_too_late_or_cannot_avoid_the_night_are_skipped_or_sent_now():
    now = utc("2027-01-20T09:00:00Z")                                                           # 10:00 in Berlin
    soon = reminder_times(now + 1800, now=now, quiet=QUIET)                                      # the appointment is in half an hour
    assert soon[0]["status"] == "skipped" and soon[0]["reason"] == "past" and soon[1]["status"] == "immediate" and soon[1]["send_at"] == now
    night = utc("2027-01-19T22:00:00Z")                                                          # 23:00 in Berlin: quiet now
    r = reminder_times(utc("2027-01-20T05:00:00Z"), now=night, quiet=QUIET)                      # 06:00 the next morning
    assert [x["status"] for x in r] == ["skipped", "skipped"]
    free = reminder_times(utc("2027-01-20T12:00:00Z"), now=utc("2027-01-20T11:55:00Z"), quiet=None)
    assert [x["status"] for x in free] == ["skipped", "skipped"]


def test_without_quiet_hours_reminders_are_at_their_target():
    start = utc("2027-01-20T12:00:00Z")
    r = reminder_times(start, now=utc("2027-01-10T08:00:00Z"), quiet=None, lead_times_h=(48, 24, 1))
    assert [x["send_at"] for x in r] == [start - 48 * 3600, start - 24 * 3600, start - 3600] and {x["status"] for x in r} == {"planned"}
