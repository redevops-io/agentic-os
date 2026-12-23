"""A reminder is set for the time the person typed (Linux audit M3).

"Remind me tomorrow at 15:30 to call the bank" was set for 09:00: parse_due read the day and never the time of day. The common forms are now read on
the person's own clock (agentic_os.local_time): "at 15:30", "3:30pm", "at 3pm", "at 3.30pm", "noon", "tomorrow 9", "at 15", "9 o'clock".
A time that was typed and cannot be read (25:00, 3:75, 13pm) or is ambiguous (a bare 1 to 6: "at 3" may be 03:00 or 15:00) is asked about,
never replaced by a default hour. These tests assert the resolved date and time, not the phrase.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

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
    ("today at 9:00", dt.datetime(2027, 1, 15, 9, 0)),          # 09:00 today has passed: the next one
    ("tonight at 8", dt.datetime(2027, 1, 14, 20, 0)),
    ("tonight at 8:30", dt.datetime(2027, 1, 14, 20, 30)),
    ("tonight at 3", dt.datetime(2027, 1, 14, 15, 0)),          # "tonight" says which half of the day; 15:00 today has not passed
    ("at 14:00", dt.datetime(2027, 1, 14, 14, 0)),              # a time and no day: the next time the clock shows it
    ("at 8am", dt.datetime(2027, 1, 15, 8, 0)),
    ("tomorrow", dt.datetime(2027, 1, 15, 9, 0)),               # no time typed: 09:00, as before
])
def test_the_time_typed_is_the_time_set_on_the_persons_clock(text, expected):
    assert wall(NY, parse_due(text, NOW, NY)) == expected


@pytest.mark.parametrize("text", ["tomorrow at 3", "tomorrow at 3:30", "tomorrow at 25:00", "tomorrow at 3:75", "tomorrow at 13pm",
                                  "tomorrow at midnight", "tomorrow at 5th avenue"])
def test_a_time_that_cannot_be_read_or_is_ambiguous_is_not_replaced_by_a_default(text):
    assert parse_time_of_day(text) == TIME_UNCLEAR
    assert parse_due(text, NOW, NY) is None


@pytest.mark.parametrize("text", ["call John at Acme tomorrow", "pay 2 invoices on friday", "friday 3 invoices", "in 3 hours", "12.05 review"])
def test_words_and_numbers_that_are_not_a_time_are_not_read_as_one(text):
    assert parse_time_of_day(text) is None


def test_a_relative_time_is_unchanged():
    assert parse_due("in 90 minutes", NOW, NY) == NOW + 90 * 60


def test_daylight_saving_keeps_the_wall_clock_time():
    now = ts(NY, 2027, 3, 13, 10, 0)                               # Saturday; clocks go forward on Sunday 14 March
    assert wall(NY, parse_due("tomorrow at 15:30", now, NY)) == dt.datetime(2027, 3, 14, 15, 30)


def test_the_title_and_the_reminder_carry_the_time_typed():
    c = classify("Remind me tomorrow at 15:30 to call the bank", now=NOW, zone=__import__("agentic_os.local_time", fromlist=["x"]).resolve(NY))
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
