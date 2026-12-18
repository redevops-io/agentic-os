"""Reminders are read and shown on the person's own clock, and a reminder the person captured is theirs (UIA-09, UIA-10).

"Remind me ... on Friday" means Friday 09:00 where the person is: the zone their browser reports (an IANA name), else its offset, else the
sidecar's own local zone (on the desktop, the Mac's). 09:00 stays 09:00 across a daylight-saving change. Nothing says "UTC". A captured
reminder is not simulated and not from a connected product; marking it done is kept in the saved notes, so it does not come back after a
restart; the Today headline says a reminder is set while nothing else needs the person.
"""
import datetime as dt
import os
import time
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from agentic_os import local_time
from agentic_os.capture import CaptureStore, CaptureStoreError, classify, parse_due
from agentic_os.projects_api import SampleProjectionProvider, create_app
from agentic_os.today import Today, _headline


def ts(zone: str, *a) -> float:
    return dt.datetime(*a, tzinfo=ZoneInfo(zone)).timestamp()


def wall(zone: str, t: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(t, ZoneInfo(zone))


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


# ── the day and the hour are the person's ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("zone", ["America/New_York", "Europe/London", "Asia/Kolkata", "Pacific/Auckland", "UTC"])
@pytest.mark.parametrize("hour", [0, 8, 13, 23])
def test_tomorrow_and_weekdays_are_0900_on_the_persons_own_calendar(zone, hour):
    now = ts(zone, 2027, 1, 14, hour, 30)                                  # a Thursday, local
    t = parse_due("call John tomorrow", now, zone)
    assert (wall(zone, t).date(), wall(zone, t).hour, wall(zone, t).minute) == (dt.date(2027, 1, 15), 9, 0)
    fri = parse_due("send it on Friday", now, zone)
    assert wall(zone, fri).date() == dt.date(2027, 1, 15) and wall(zone, fri).hour == 9
    thu = parse_due("thursday", now, zone)                                   # strictly in the future: next week's
    assert wall(zone, thu).date() == dt.date(2027, 1, 21) and wall(zone, thu).hour == 9
    nw = parse_due("next week", now, zone)
    assert wall(zone, nw).date() == dt.date(2027, 1, 21) and wall(zone, nw).hour == 9
    assert parse_due("in 3 hours", now, zone) == now + 3 * 3600             # relative times are not moved


def test_late_evening_local_when_utc_already_rolled_over():
    zone = "America/New_York"
    now = ts(zone, 2027, 1, 14, 21, 30)                                     # Thu 21:30 EST = Fri 02:30 UTC
    assert time.gmtime(now).tm_wday == 4                                     # UTC already says Friday
    t = parse_due("tomorrow", now, zone)
    assert wall(zone, t) == dt.datetime(2027, 1, 15, 9, 0, tzinfo=ZoneInfo(zone))
    fri = parse_due("friday", now, zone)                                     # tomorrow, not a week away
    assert wall(zone, fri).date() == dt.date(2027, 1, 15)
    tonight = parse_due("tonight", now, zone)                                # 17:00 today has passed: tomorrow 09:00
    assert wall(zone, tonight) == dt.datetime(2027, 1, 15, 9, 0, tzinfo=ZoneInfo(zone))
    early = ts(zone, 2027, 1, 14, 10, 0)
    assert wall(zone, parse_due("today", early, zone)).hour == 17


@pytest.mark.parametrize("zone,before,expect_day,expect_abbr", [
    # spring forward: US Sun 14 Mar 2027, UK Sun 28 Mar 2027
    ("America/New_York", (2027, 3, 12, 10, 0), dt.date(2027, 3, 15), "EDT"),
    ("Europe/London", (2027, 3, 26, 10, 0), dt.date(2027, 3, 29), "BST"),
    # fall back: US Sun 7 Nov 2027, UK Sun 31 Oct 2027
    ("America/New_York", (2027, 11, 5, 10, 0), dt.date(2027, 11, 8), "EST"),
    ("Europe/London", (2027, 10, 29, 10, 0), dt.date(2027, 11, 1), "GMT"),
])
def test_0900_stays_0900_across_a_daylight_saving_change(zone, before, expect_day, expect_abbr):
    now = ts(zone, *before)                                                  # a Friday before the change
    mon = parse_due("monday", now, zone)
    w = wall(zone, mon)
    assert (w.date(), w.hour, w.minute, w.tzname()) == (expect_day, 9, 0, expect_abbr)
    nw = wall(zone, parse_due("next week", now, zone))
    assert nw.hour == 9 and nw.tzname() == expect_abbr and nw.date() == dt.date(*before[:3]) + dt.timedelta(days=7)


def test_a_time_in_the_spring_forward_gap_moves_forward():
    z = local_time.resolve("America/New_York")
    t = z.at(dt.date(2027, 3, 14), 2, 30)                                    # 02:30 does not exist that night
    assert wall("America/New_York", t).hour == 3


def test_offset_is_used_when_the_name_cannot_be_loaded_and_bad_names_are_ignored():
    now = ts("UTC", 2027, 1, 15, 3, 0)                                       # 22:00 Thu at UTC-05:00
    t = parse_due("tomorrow", now, "Not/AZone", -300)
    assert dt.datetime.fromtimestamp(t, dt.timezone(dt.timedelta(hours=-5))) == dt.datetime(2027, 1, 15, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5)))
    for bad in ("../../etc/passwd", "/etc/localtime", "x" * 65, "", "America/../UTC"):
        z = local_time.resolve(bad, 330)
        assert z.label == "UTC+05:30"
    assert local_time.resolve(None, 99999).label == local_time.LOCAL         # out of range: not used
    assert local_time.resolve(None, True).label == local_time.LOCAL          # a bool is not a number of minutes
    c = classify("remind me to call John tomorrow", now=now, zone=local_time.resolve(None, -300))
    assert c["tz"] == "UTC-05:00" and local_time.zone_from_label(c["tz"]).at(dt.date(2027, 1, 15), 9) == c["due"]


@pytest.fixture
def process_zone():
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is not available on this platform")
    old = os.environ.get("TZ")

    def use(name):
        os.environ["TZ"] = name
        time.tzset()
    yield use
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def test_without_a_zone_from_the_browser_the_process_local_zone_is_used(process_zone):
    process_zone("America/Los_Angeles")
    now = ts("America/Los_Angeles", 2027, 3, 12, 20, 0)                      # Fri 20:00 PST; DST starts Sun 14 Mar
    t = parse_due("monday", now)
    w = wall("America/Los_Angeles", t)
    assert (w.date(), w.hour, w.tzname()) == (dt.date(2027, 3, 15), 9, "PDT")
    assert local_time.zone_from_label("local").describe(t) == "Mon 15 Mar, 09:00 PDT"
    c = classify("remind me to water the plants monday", now=now)
    assert c["tz"] == "local" and c["due"] == t


# ── Today shows it in that zone, as the person's own ──────────────────────────────────────────────
def _today(now, store=None):
    t = Today(clock=Clock(now), sample_cases=False)
    t.capture_store = store
    return t


def test_reminder_reason_is_in_the_persons_zone_and_never_says_utc():
    zone = "America/New_York"
    today = _today(ts(zone, 2026, 12, 17, 12, 45))                           # Thu 17 Dec 2026, like the audit
    v = today.intake.capture("Remind me to send the signed amendment to Marlow Orchard Foods on Friday", tz=zone)
    assert v["classification"]["tz"] == zone
    assert wall(zone, v["routing"]["due"]) == dt.datetime(2026, 12, 18, 9, 0, tzinfo=ZoneInfo(zone))
    (rem,) = [i for i in today.feed()["items"] if i["kind"] == "reminder"]
    assert rem["reason"] == "Reminder for Fri 18 Dec, 09:00 EST."
    assert "UTC" not in rem["reason"] and "UTC" not in today.item(rem["id"])["reason"]
    assert rem["simulated"] is False and rem["origin"] == "you" and rem["owner"] == "You"


def test_utc_zone_is_not_named_utc_and_fixed_offsets_have_no_abbreviation():
    assert local_time.resolve("UTC").describe(ts("UTC", 2027, 1, 15, 9, 0)) == "Fri 15 Jan, 09:00"
    assert local_time.resolve("Asia/Kolkata").describe(ts("Asia/Kolkata", 2027, 1, 15, 9, 0)) == "Fri 15 Jan, 09:00 IST"
    assert local_time.resolve(None, 330).describe(ts("Asia/Kolkata", 2027, 1, 15, 9, 0)) == "Fri 15 Jan, 09:00"


def test_marking_a_reminder_done_is_kept_after_a_restart(tmp_path):
    path = str(tmp_path / "capture.db")
    now = ts("Europe/London", 2027, 1, 14, 10, 0)
    first = _today(now, CaptureStore(path))
    v = first.intake.capture("Remind me to renew the lease tomorrow", tz="Europe/London")
    other = first.intake.capture("Remind me to call Jo next week", tz="Europe/London")
    rid = v["routing"]["item_id"]
    done = first.dismiss(rid, actor="owner:local")
    assert done["state"] == "dismissed"
    assert first.dismiss(rid)["state"] == "dismissed"                       # again: nothing more happens
    saved = {d["id"]: d for d in CaptureStore(path).load(first.tenant, first.project)}
    assert saved[v["id"]]["status"] == "archived" and saved[v["id"]]["events"][-1]["text"] == "Marked done"
    assert saved[v["id"]]["events"][-1]["actor"] == "owner:local"           # who the server authenticated

    again = _today(now, CaptureStore(path))                                  # a restart: the notes are read again
    feed = again.feed()
    titles = [i["user_title"] for i in feed["items"] if i["kind"] == "reminder"]
    assert titles == ["Reminder: call Jo next week"]
    (left,) = [i for i in feed["items"] if i["kind"] == "reminder"]
    assert left["id"] == other["routing"]["item_id"] and left["reason"].endswith("GMT.")   # its zone came back with it


def test_a_done_that_cannot_be_saved_leaves_the_reminder_not_done(tmp_path, monkeypatch):
    path = str(tmp_path / "capture.db")
    today = _today(ts("UTC", 2027, 1, 14, 10, 0), CaptureStore(path))
    v = today.intake.capture("Remind me to renew the lease tomorrow", tz="UTC")
    rid = v["routing"]["item_id"]

    def failing(self, *a, **k):
        raise CaptureStoreError("the disk is full")
    monkeypatch.setattr(CaptureStore, "save", failing)
    with pytest.raises(CaptureStoreError):
        today.dismiss(rid)
    (rem,) = [i for i in today.feed()["items"] if i["kind"] == "reminder"]
    assert rem["state"] == "scheduled"
    assert today.intake.get(v["id"])["status"] == "classified"


def test_headline_says_a_reminder_is_set_while_nothing_needs_the_person():
    now = ts("UTC", 2027, 1, 14, 10, 0)
    today = _today(now)
    assert today.feed()["headline"] == "Nothing needs you right now."
    today.intake.capture("Remind me to renew the lease tomorrow", tz="UTC")
    assert today.feed()["headline"] == "Nothing needs you right now. 1 reminder is set for later."
    today.intake.capture("Remind me to call Jo next week", tz="UTC")
    assert today.feed()["headline"] == "Nothing needs you right now. 2 reminders are set for later."
    today.clock.t = now + 2 * 86400                                          # the first is due now
    assert today.feed()["headline"].startswith("1 thing needs your decision")
    # the existing rules still win over the reminder line
    assert _headline(0, {"pending": {"state": "stale", "cannot_tell": "I cannot tell"}}, None, 2) == "I cannot tell."
    assert _headline(0, None, {"state": "unavailable", "cannot_tell": "Notes unreadable."}, 2) == "Notes unreadable."


# ── the route takes the browser's zone ─────────────────────────────────────────────────────────────
def test_capture_route_takes_the_zone_and_refuses_a_malformed_one():
    http = TestClient(create_app(SampleProjectionProvider()))
    base = "/api/projects/customer-ops"
    r = http.post(f"{base}/capture", json={"content": "Remind me to call John tomorrow", "tz": "Pacific/Auckland", "tz_offset_minutes": 780})
    assert r.status_code == 200
    v = r.json()
    assert v["classification"]["tz"] == "Pacific/Auckland" and wall("Pacific/Auckland", v["routing"]["due"]).hour == 9
    assert http.post(f"{base}/capture", json={"content": "Remind me tomorrow", "tz": "../../etc/passwd"}).status_code == 422
    assert http.post(f"{base}/capture", json={"content": "Remind me tomorrow", "tz": "A" * 65}).status_code == 422
    assert http.post(f"{base}/capture", json={"content": "Remind me tomorrow", "tz_offset_minutes": 900}).status_code == 422
    r = http.post(f"{base}/capture", json={"content": "Remind me to water plants tomorrow", "tz_offset_minutes": -300})
    assert r.status_code == 200 and r.json()["classification"]["tz"] == "UTC-05:00"
    feed = http.get(f"{base}/today").json()
    assert all("UTC" not in i["reason"] for i in feed["items"] if i["kind"] == "reminder")


def test_a_batch_dismiss_of_a_reminder_stays_in_the_ledger_and_can_be_undone():
    today = Today(clock=Clock(ts("UTC", 2027, 1, 14, 10, 0)))               # the sample sandbox: batch triage is offered
    v = today.intake.capture("Remind me to renew the lease tomorrow", tz="UTC")
    rid = v["routing"]["item_id"]
    r = today.batch("dismiss", [rid])
    assert r["ok_count"] == 1 and today.intake.get(v["id"])["status"] == "classified"   # the note is not put away by a batch
    today.undo(r["undo"]["token"])
    (rem,) = [i for i in today.feed()["items"] if i["kind"] == "reminder"]
    assert rem["state"] == "scheduled"


@pytest.mark.parametrize("text,body", [
    ("remind me tomorrow to call the bank", "call the bank"),
    ("Remind me to call the bank tomorrow", "call the bank tomorrow"),
    ("remind me today about the invoice", "the invoice"),
    ("remind me that the lease ends friday", "the lease ends friday"),
    ("remind me thursday to file the report", "file the report"),
    ("Remind me on Friday, to send the amendment", "send the amendment"),
    ("remind me in 2 hours to stretch", "stretch"),
    ("remind me tomorrow", "tomorrow"),
    ("remind me to tomorrow's agenda", "tomorrow's agenda"),
    ("remind me todays totals", "todays totals"),
])
def test_the_reminder_keeps_its_first_word_whole(text, body):
    # "to", "about", "that" are dropped only as whole words: "tomorrow" was cut to "morrow to call the bank"; and a LEADING time phrase
    # is the reminder's due time, not its title (build-3 audit: the title read "tomorrow to call the bank")
    c = classify(text, now=time.time(), zone=local_time.resolve("UTC"))
    assert c["intent"] == "reminder"
    assert c["reminder_text"] == body
