"""A reminder is set for the time the person typed (Linux audit M3).

"Remind me tomorrow at 15:30 to call the bank" was set for 09:00: parse_due read the day and never the time of day. The common forms are now read on
the person's own clock (agentic_os.local_time): "at 15:30", "3:30pm", "at 3pm", "at 3.30pm", "noon", "tomorrow 9", "at 15", "9 o'clock".
"this evening at 8", "tomorrow at 7 in the evening" and "in 3 days at 15:00" keep the half of the day and the day said. A time that was typed and
cannot be read (25:00, 3:75, 13pm, "at 10ish") or is ambiguous (a bare 1 to 6: "at 3" may be 03:00 or 15:00; "tonight at 12"; two times; a
time today that has passed) is asked about, never replaced by a default hour. The time in a reminder's leading phrase is its time; a time in what
it is about ("review the 10:30 slides") is not, and "look at 3 options" is not a time. These tests assert the resolved date and time.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from agentic_os import local_time
from agentic_os.capture import TIME_QUESTION, TIME_UNCLEAR, classify, parse_due, parse_time_of_day
from agentic_os.today import Today

NY = "America/New_York"


def ts(zone, *a):
    return dt.datetime(*a, tzinfo=ZoneInfo(zone)).timestamp()


def wall(zone, t):
    return dt.datetime.fromtimestamp(t, ZoneInfo(zone)).replace(tzinfo=None)


NOW = ts(NY, 2027, 1, 14, 10, 0)            # Thursday 14 Jan 2027, 10:00 in New York


@pytest.mark.parametrize("text,expected", [
    ("call the bank tomorrow at 15:30", dt.datetime(2027, 1, 15, 15, 30)),
    ("tomorrow at 3:30pm", dt.datetime(2027, 1, 15, 15, 30)),
    ("tomorrow at 3:30 p.m.", dt.datetime(2027, 1, 15, 15, 30)),
    ("tomorrow at 3pm", dt.datetime(2027, 1, 15, 15, 0)),
    ("tomorrow at 11 am", dt.datetime(2027, 1, 15, 11, 0)),
    ("tomorrow at 12am", dt.datetime(2027, 1, 15, 0, 0)),
    ("tomorrow at noon", dt.datetime(2027, 1, 15, 12, 0)),
    ("tomorrow 9", dt.datetime(2027, 1, 15, 9, 0)),
    ("tomorrow at 9 o'clock", dt.datetime(2027, 1, 15, 9, 0)),
    ("tomorrow at 15", dt.datetime(2027, 1, 15, 15, 0)),
    ("tomorrow at 3.30pm", dt.datetime(2027, 1, 15, 15, 30)),
    ("tomorrow at 05:45", dt.datetime(2027, 1, 15, 5, 45)),
    ("on friday at 17:15", dt.datetime(2027, 1, 15, 17, 15)),
    ("monday 10", dt.datetime(2027, 1, 18, 10, 0)),
    ("next week at 8am", dt.datetime(2027, 1, 21, 8, 0)),
    ("today at 16:00", dt.datetime(2027, 1, 14, 16, 0)),
    ("tonight at 8", dt.datetime(2027, 1, 14, 20, 0)),
    ("tonight at 8:30", dt.datetime(2027, 1, 14, 20, 30)),
    ("this evening at 8", dt.datetime(2027, 1, 14, 20, 0)),
    ("call John tomorrow evening at 7", dt.datetime(2027, 1, 15, 19, 0)),
    ("call John tomorrow at 7 in the evening", dt.datetime(2027, 1, 15, 19, 0)),
    ("tomorrow afternoon at 3", dt.datetime(2027, 1, 15, 15, 0)),
    ("tomorrow morning at 8", dt.datetime(2027, 1, 15, 8, 0)),
    ("tomorrow by 10", dt.datetime(2027, 1, 15, 10, 0)),
    ("friday 3 to 4 meeting with Sam", dt.datetime(2027, 1, 15, 9, 0)),         # "3 to 4 meeting" is not a time: Friday, as before
    ("call mum 15h30 tomorrow", dt.datetime(2027, 1, 15, 15, 30)),
    ("call John in 3 days at 15:00", dt.datetime(2027, 1, 17, 15, 0)),
    ("in 2 days at 9", dt.datetime(2027, 1, 16, 9, 0)),
    ("at 14:00", dt.datetime(2027, 1, 14, 14, 0)),              # a time and no day: the next time the clock shows it
    ("at 8am", dt.datetime(2027, 1, 15, 8, 0)),
    ("tomorrow", dt.datetime(2027, 1, 15, 9, 0)),               # no time typed: 09:00, as before
])
def test_the_time_typed_is_the_time_set_on_the_persons_clock(text, expected):
    assert wall(NY, parse_due(text, NOW, NY)) == expected


@pytest.mark.parametrize("text", ["tomorrow at 3", "tomorrow at 3:30", "tomorrow at 25:00", "tomorrow at 3:75", "tomorrow at 13pm",
                                  "tomorrow at midnight", "tomorrow at 1500", "tomorrow at 10ish", "tonight at 12", "tonight at 1",
                                  "this morning at 8pm", "tonight at 12pm", "friday 3 to 4", "tomorrow at 10:00:00",
                                  "the 2nd payment is at 4 tomorrow", "tomorrow at 9, or at 10"])
def test_a_time_that_cannot_be_read_or_is_ambiguous_is_not_replaced_by_a_default(text):
    assert parse_time_of_day(text) == TIME_UNCLEAR
    assert parse_due(text, NOW, NY) is None


@pytest.mark.parametrize("text", ["today at 09:00", "call John today at 8am", "this morning at 9"])
def test_a_time_today_that_has_passed_is_asked_about_not_moved_to_tomorrow(text):
    assert parse_time_of_day(text) != TIME_UNCLEAR                   # it was read; it has passed (10:00 now)
    assert parse_due(text, NOW, NY) is None


@pytest.mark.parametrize("words,hour,expected", [
    # a bare 7 to 11 with no day and no half of the day is the sooner of the two (final review of #1255): "at 8" at 18:00 is tonight
    ("Remind me at 8 to call mom", 10, dt.datetime(2027, 1, 14, 20, 0)),
    ("Remind me to call mom at 8", 18, dt.datetime(2027, 1, 14, 20, 0)),
    ("Remind me about dinner at 7", 10, dt.datetime(2027, 1, 14, 19, 0)),
    ("Remind me at 8 to call mom", 6, dt.datetime(2027, 1, 14, 8, 0)),
    ("Remind me at 8:30 to call", 18, dt.datetime(2027, 1, 14, 20, 30)),
    ("Remind me to call John today at 8", 10, dt.datetime(2027, 1, 14, 20, 0)),
    ("Remind me tomorrow at 8 to call", 18, dt.datetime(2027, 1, 15, 8, 0)),           # with a day: as typed
    ("Remind me to call mom at 08:00", 10, dt.datetime(2027, 1, 15, 8, 0)),             # "08:00" is a 24-hour time
])
def test_a_bare_morning_hour_with_no_day_is_the_next_one_on_a_twelve_hour_clock(words, hour, expected):
    c = classify(words, now=ts(NY, 2027, 1, 14, hour, 0), zone=local_time.resolve(NY))
    assert wall(NY, c["due"]) == expected and not c.get("time_unclear")


@pytest.mark.parametrize("text", ["in 2 hours at 9", "in 30 minutes at 15:00"])
def test_a_relative_time_and_a_time_of_day_together_are_asked_about(text):
    assert parse_due(text, NOW, NY) is None


@pytest.mark.parametrize("text", ["call John at Acme tomorrow", "pay 2 invoices on friday", "friday 3 invoices", "in 3 hours", "12.05 review",
                                  "look at 3 options tomorrow", "pay 3 bills at 2 shops tomorrow", "pick up the parcel at 5 Main Street tomorrow",
                                  "meet at 2 Oxford St tomorrow", "meet at 12 High Street on friday", "visit at 10 Downing street tomorrow",
                                  "meet at 5th avenue tomorrow", "the meeting moved to 3pm"])
def test_words_and_numbers_that_are_not_a_time_are_not_read_as_one(text):
    assert parse_time_of_day(text) is None


@pytest.mark.parametrize("words,title,expected", [
    # the time in the leading phrase is the time; a time in what the reminder is about is not (review of #1255)
    ("Remind me at 3pm to review the 10:30 slides", "review the 10:30 slides", dt.datetime(2027, 1, 14, 15, 0)),
    ("Remind me tomorrow at 4pm about the 9:45 train", "the 9:45 train", dt.datetime(2027, 1, 15, 16, 0)),
    ("Remind me tomorrow at 9 to buy 2 tickets for the 7pm show", "buy 2 tickets for the 7pm show", dt.datetime(2027, 1, 15, 9, 0)),
    ("Remind me this evening at 8 to call mum", "call mum", dt.datetime(2027, 1, 14, 20, 0)),
    ("Remind me in 2 days at 9 to call mum", "call mum", dt.datetime(2027, 1, 16, 9, 0)),
    ("Remind me tomorrow at 8 to prepare tonight's dinner", "prepare tonight's dinner", dt.datetime(2027, 1, 15, 8, 0)),
    ("Remind me on friday that the meeting moved to 3pm", "the meeting moved to 3pm", dt.datetime(2027, 1, 15, 9, 0)),
    # a leading day and no leading time: a time in the words counts only when said to be when (second review of #1255)
    ("Remind me tomorrow to catch the 9:45 train", "catch the 9:45 train", dt.datetime(2027, 1, 15, 9, 0)),
    ("Remind me friday to book the 7pm show", "book the 7pm show", dt.datetime(2027, 1, 15, 9, 0)),
    ("Remind me tomorrow to call John at 15:30", "call John at 15:30", dt.datetime(2027, 1, 15, 15, 30)),
    ("Remind me in 3 days to call at 15:00", "call at 15:00", dt.datetime(2027, 1, 17, 15, 0)),
    ("Remind me tomorrow to watch the midnight movie", "watch the midnight movie", dt.datetime(2027, 1, 15, 9, 0)),
    ("Remind me tomorrow to look at 2-3 options", "look at 2-3 options", dt.datetime(2027, 1, 15, 9, 0)),
    # a leading time and no leading day: another day's words are not the reminder's day
    ("Remind me at 3pm to prepare for tomorrow's meeting", "prepare for tomorrow's meeting", dt.datetime(2027, 1, 14, 15, 0)),
    ("Remind me at 4pm to buy milk for tomorrow", "buy milk for tomorrow", dt.datetime(2027, 1, 14, 16, 0)),
    ("Remind me at 5pm to plan the trip for next week", "plan the trip for next week", dt.datetime(2027, 1, 14, 17, 0)),
    ("Remind me at 3pm to call John tomorrow", "call John tomorrow", dt.datetime(2027, 1, 15, 15, 0)),
    # a relative leading phrase is the time; a time in the words does not make it unclear
    ("Remind me in 30 minutes to join the 3pm call", "join the 3pm call", dt.datetime(2027, 1, 14, 10, 30)),
    ("Remind me in 20 min to leave for the 7:30 train", "leave for the 7:30 train", dt.datetime(2027, 1, 14, 10, 20)),
    ("Remind me to call mom at 9 tomorrow about the party tonight", "call mom at 9 tomorrow about the party tonight", dt.datetime(2027, 1, 15, 9, 0)),
    ("Remind me to look at 3 options tomorrow", "look at 3 options tomorrow", dt.datetime(2027, 1, 15, 9, 0)),
])
def test_the_leading_time_is_the_reminder_time_and_the_rest_is_its_title(words, title, expected):
    c = classify(words, now=NOW, zone=local_time.resolve(NY))
    assert c["reminder_text"] == title and wall(NY, c["due"]) == expected and not c.get("time_unclear")


@pytest.mark.parametrize("words,title", [
    ("Remind me friday 3 to 4", "friday 3 to 4"),                                   # a range is not where the title starts
    ("Remind me tomorrow to finish before midnight", "finish before midnight"),
    ("Remind me at midnight to call John", "call John"),
])
def test_a_range_or_an_unclear_time_is_asked_about_and_the_title_keeps_its_words(words, title):
    c = classify(words, now=NOW, zone=local_time.resolve(NY))
    assert c["reminder_text"] == title and c["due"] is None and c["time_unclear"] is True


def test_a_part_of_today_that_has_passed_with_no_time_asks_when():
    c = classify("Remind me this morning to call mom", now=NOW, zone=local_time.resolve(NY))      # 10:00: this morning's 09:00 has passed
    assert c["due"] is None and not c.get("time_unclear")


def test_a_time_with_no_day_that_is_not_said_to_be_when_asks_when():
    c = classify("Remind me that the meeting moved to 3pm", now=NOW, zone=local_time.resolve(NY))
    assert c["due"] is None and not c.get("time_unclear")              # "When should I remind you?", as before this change


@pytest.mark.parametrize("words,expected", [
    # third review of #1255
    ("Remind me tomorrow 9.30 to call", dt.datetime(2027, 1, 15, 9, 30)),
    ("Remind me to call John tomorrow 10.45", dt.datetime(2027, 1, 15, 10, 45)),
    ("Remind me tomorrow at 10 for the dentist", dt.datetime(2027, 1, 15, 10, 0)),
    ("Remind me friday at 11 with Sam", dt.datetime(2027, 1, 15, 11, 0)),
    ("Remind me tomorrow at 8 call mum", dt.datetime(2027, 1, 15, 8, 0)),
    ("Remind me to join the 3pm call in 30 minutes", dt.datetime(2027, 1, 14, 10, 30)),
    ("Remind me to catch the 9:45 train tomorrow", dt.datetime(2027, 1, 15, 9, 0)),     # a time in the words, not said to be when
    ("Remind me to book the 7pm show on friday", dt.datetime(2027, 1, 15, 9, 0)),
    ("Remind me tomorrow to call about the 2 to 3 pm slot", dt.datetime(2027, 1, 15, 9, 0)),
    ("Remind me to call mum 15h30 tomorrow", dt.datetime(2027, 1, 15, 15, 30)),         # right next to the day: said to be when
    ("Remind me 3pm tomorrow to call", dt.datetime(2027, 1, 15, 15, 0)),
    ("Remind me tomorrow at 10 o\u2019clock to call", dt.datetime(2027, 1, 15, 10, 0)),  # a typographic apostrophe
    ("Remind me at 3pm to prep tomorrow\u2019s meeting", dt.datetime(2027, 1, 14, 15, 0)),
    ("Remind me thursday at 15:00 to call", dt.datetime(2027, 1, 14, 15, 0)),           # typed on Thursday at 10:00: today
])
def test_said_when_typed_forms_and_same_day(words, expected):
    c = classify(words, now=NOW, zone=local_time.resolve(NY))
    assert wall(NY, c["due"]) == expected and not c.get("time_unclear")


@pytest.mark.parametrize("words,unclear", [
    ("Remind me friday 3-4pm meeting with Sam", True), ("Remind me tomorrow 2-3pm dentist", True),
    ("Remind me tomorrow at 10-11am standup", True), ("Remind me tomorrow 3 to 4pm call", True),
    ("Remind me tomorrow at 3 for the dentist", True), ("Remind me tomorrow at five pm to call", True),
    ("Remind me tomorrow at half past 3 to call", True),
    # a day this app does not read, with a time: asked when, never today or tomorrow at that time
    ("Remind me on the 15th at 3pm to pay rent", False), ("Remind me on Jan 15 at 10am to renew", False),
    ("Remind me every day at 9am to take pills", False),
])
def test_ranges_word_times_and_unread_days_are_asked_about(words, unclear):
    c = classify(words, now=NOW, zone=local_time.resolve(NY))
    assert c["due"] is None and bool(c.get("time_unclear")) is unclear


@pytest.mark.parametrize("words", ["Remind me tomorrow 9" + " " * 2000 + "x", "Remind me tomorrow" + " " * 1000 + "9" + " " * 1000 + "x",
                                   "Remind me " + "at 1 " * 400, "Remind me " + "9:30 " * 400 + "tomorrow"])
def test_long_runs_of_spaces_or_numbers_are_read_in_linear_time(words):
    import time
    t0 = time.perf_counter()
    classify(words, now=NOW, zone=local_time.resolve(NY))
    assert time.perf_counter() - t0 < 0.5                              # the stacked-quantifier pattern took 28 s on the first of these


def test_a_relative_time_is_unchanged():
    assert parse_due("in 90 minutes", NOW, NY) == NOW + 90 * 60


def test_daylight_saving_keeps_the_wall_clock_time():
    now = ts(NY, 2027, 3, 13, 10, 0)                               # Saturday; clocks go forward on Sunday 14 March
    assert wall(NY, parse_due("tomorrow at 15:30", now, NY)) == dt.datetime(2027, 3, 14, 15, 30)


def test_the_title_and_the_reminder_carry_the_time_typed():
    c = classify("Remind me tomorrow at 15:30 to call the bank", now=NOW, zone=local_time.resolve(NY))
    assert c["reminder_text"] == "call the bank" and wall(NY, c["due"]) == dt.datetime(2027, 1, 15, 15, 30)
    today = Today(tenant="t", project="p", sample_cases=False, clock=lambda: NOW)
    v = today.intake.capture("Remind me tomorrow at 15:30 to call the bank", tz=NY)
    assert wall(NY, v["routing"]["due"]) == dt.datetime(2027, 1, 15, 15, 30)
    (rem,) = [i for i in today.feed()["items"] if i["kind"] == "reminder"]
    assert rem["reason"] == "Reminder for Fri 15 Jan, 15:30 EST." and rem["user_title"] == "Reminder: call the bank"


def test_a_time_that_cannot_be_read_is_asked_about():
    today = Today(tenant="t", project="p", sample_cases=False, clock=lambda: NOW)
    v = today.intake.capture("Remind me tomorrow at 3 to call the bank", tz=NY)
    assert v["status"] == "needs_clarification" and v["question"]["text"] == TIME_QUESTION
    assert v["classification"]["time_unclear"] is True and v["classification"]["due"] is None
    assert not [i for i in today.feed()["items"] if i["kind"] == "reminder"]
