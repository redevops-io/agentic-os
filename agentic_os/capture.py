"""Quick Capture — a durable intake, not another way to create Projects, Missions or approvals.

    Capture : something happened, someone asked for something, or the user needs to remember something.
    Today   : something now requires the user's attention.            (a projection — see agentic_os.today)
    Mission : an action or investigation needs governed execution.
    Project : related work needs durable organisation and history.

A :class:`CaptureItem` keeps the user's original words intact and changes only through an append-only event
history. Classification is deterministic and rule-based (no model is called, and the result says so); what
the system *understood* is an annotation on the capture, never a replacement for it. Routing is explicit:

    "Remind me to call John Tuesday"        -> a scheduled reminder (appears in Today when it is due)
    "Taylor still hasn't sent the passport" -> linked as evidence to the matching case, which then surfaces
    "Send the quote to Acme"                -> linked to the matching case (its draft still needs approval)
    "Investigate why invoice 123 is unpaid" -> an investigation candidate, kept in Intake, NOT in Today
    anything unclear / ambiguous            -> Intake, awaiting one clarifying answer

Nothing here sends, approves, executes or creates a Mission. A capture reaches Today only when a real next
action exists and enough evidence ties it to a case.

WHO: every capture, and every event in its history, names the actor that the server authenticated for that call
(``actor_id`` on the item, ``actor`` on each event) and belongs to that actor's tenant. An intake never falls back to
another identity for an authenticated caller; the built-in ``user:operator`` is only the anonymous sample sandbox's.
With a :class:`CaptureStore` the intake is durable: items and their histories survive a restart.
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import local_time, sqlite_open

SOURCES = ("manual", "sidekick", "email", "whatsapp", "connector")
STATUSES = ("new", "needs_clarification", "classified", "archived")
MAX_CONTENT = 2000
MAX_PER_SESSION = 200
DEDUP_WINDOW_S = 24 * 3600.0
MATCH_THRESHOLD = 0.6
AMBIGUITY_MARGIN = 0.1
_DAY = 86400.0

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY_ALT = "|".join(_WEEKDAYS)
_STOP = {"the", "a", "an", "and", "or", "to", "of", "for", "on", "in", "at", "is", "it", "my", "me", "i", "we",
         "they", "he", "she", "this", "that", "has", "have", "had", "not", "yet", "still", "send", "remind"}


class CaptureError(Exception):
    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail

    def as_dict(self) -> dict:
        return {"error": self.code, "detail": self.detail}


UNAVAILABLE_TEXT = "Reminder status unavailable \u2014 saved notes could not be read."
LOADING_TEXT = "Reminder status loading \u2014 saved notes are being read."
BUSY_S = 30.0                                    # how long a locked file is waited for
# How long a request that arrives while the saved reminders are being loaded waits for that same load. Measured: building the intake over the most notes
# one holds (MAX_PER_SESSION, 199) takes about 1 ms (6 ms at the worst of 15 builds), so any wait that is not a stuck load ends far inside this; a
# file that is held locked is waited for up to BUSY_S, and a request does not wait that long: after this it is told "loading".
INTAKE_WAIT_S = 3.0
PROBE_S = 2.0                                    # how long the answer of the readability probe of the store is kept


class CaptureStoreError(CaptureError):
    """The durable store of captures cannot be used (damaged, other columns, read-only, locked, gone). 503, not a bare 500: the
    app can then say that saved notes and reminders cannot be read, in place of showing none. ``reason`` is our own fixed text.
    ``draft`` is what the person had typed, when the failure was a save of it: it is returned, so that they can send it again."""

    def __init__(self, reason: str, draft: Optional[dict] = None) -> None:
        super().__init__(503, "capture_unavailable", f"your saved notes and reminders cannot be read or saved: {reason}")
        self.reason, self.draft = reason, draft

    def as_dict(self) -> dict:
        return {"error": self.code, "detail": self.detail, **({"draft": self.draft} if self.draft else {})}


def _why(e: BaseException) -> str:
    """Fixed text for what went wrong with the file: never its content."""
    text = str(e).lower()
    if "not a database" in text or "malformed" in text or "encrypted" in text:
        return "the file is damaged or is not a database"
    if "locked" in text or "busy" in text:
        return "another program is holding the file locked"
    if "readonly" in text or "read-only" in text:
        return "the file is read-only"
    if "unable to open" in text or isinstance(e, OSError):
        return "the file cannot be opened"
    return "the file cannot be used"


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s#-]", "", (s or "").lower())).strip()


def _words(s: str) -> List[str]:
    return re.findall(r"[a-z0-9#-]+", (s or "").lower())


# ── deterministic understanding ───────────────────────────────────────────────────────────
# Every pattern below reads text whose whitespace was collapsed to single spaces (_flat): no pattern can then backtrack over a run of spaces
# (the review of #1255 measured a capture of "tomorrow 9" + 2000 spaces at 28 s with stacked \s* quantifiers).
_PART = r"(?:morning|afternoon|evening|night)"
_DAYABBR = "|".join(w[:3] for w in _WEEKDAYS)
_DAYWORD = rf"(?:today|tonight(?!')|tomorrow|next week|this {_PART}|{_WEEKDAY_ALT}|{_DAYABBR})"
_DAY_RX = re.compile(rf"\b{_DAYWORD}\b")
_REL = re.compile(r"\bin (\d{1,3}) ?(minute|min|hour|hr|day|week)s?\b")
# which half of the day the words say: "tonight", "this evening", "tomorrow morning", "friday afternoon", "at 7 in the evening", "at 11 at night"
_PART_OF_DAY = re.compile(rf"\b(?:(tonight)(?!')|(?:this|tomorrow|{_WEEKDAY_ALT}) {_PART.replace('(?:', '(')}|in the (morning|afternoon|evening)|at (night))\b")
_AMPM = r"(a\.? ?m\.?|p\.? ?m\.?)"
# what may follow a bare hour for it to be a time: the end, punctuation, a day, a part of the day, or the words that start what the reminder is
# about. "look at 3 options", "at 5 Main Street", "at 10 Downing Street" are not times.
_BOUND = rf"(?= ?(?:$|[,.;:!?)]|to\b(?! ?\d)|(?:about|that|and|on|{_DAYWORD}|tomorrow|in the {_PART}|at night)\b))"
_TIME_FORMS = (
    ("clock", re.compile(rf"(?<![\d:])\b(\d{{1,2}})(?::|h(?=\d\d))(\d{{2}})(?: ?{_AMPM})?(?![\w:])")),    # 15:30, 3:30pm, 3:30 p.m., 15h30
    ("dot", re.compile(rf"\b(?:at|by|{_DAYWORD}) (\d{{1,2}})\.(\d{{2}})(?: ?{_AMPM})?(?![\w.])")),   # at 3.30, tomorrow 9.30 (not bare: "12.05" may be a date)
    ("ampm", re.compile(rf"\b(\d{{1,2}}) ?{_AMPM}(?!\w)")),                                     # 3pm, 11 am
    ("noon", re.compile(r"\b(?:noon|midday)\b")),
    ("hour", re.compile(rf"\b(?:at|by|around) (\d{{1,2}})(?![:.h]?\d)(?: ?o'?clock)?{_BOUND}")),             # at 15, at 9 o'clock, at 7 in the evening
    ("hour", re.compile(rf"\b(?:{_DAYWORD}|tomorrow {_PART}) (\d{{1,2}})(?![:.h]?\d)(?: ?o'?clock)?{_BOUND}")),   # tomorrow 9, monday 10
    ("hour", re.compile(rf"\b(?:{_DAYWORD}|tomorrow {_PART}),? (?:at|by|around) (\d{{1,2}})(?![:.h]?\d)(?: ?o'?clock)?(?!\w)")),   # friday at 11 with Sam
)
_BOUND_RX = re.compile(_BOUND)
_ANCHOR = re.compile(r"(?:\b(?:at|by|around|before|until)|@) ?$")        # "at 3pm", "by noon": the words say this is when
# "at" and a number that is none of the forms read ("at 10ish", "at 1500"), or "midnight" (which day's?): asked, never a default hour
_AT_OTHER = re.compile(rf"\b(?:at|by|around) \d[\w:.']*{_BOUND}|\b(?:at|by|before|until|around) midnight\b"
                       rf"|\b(?:at|{_DAYWORD}) \d{{1,2}} ?(?:to|-) ?\d{{1,2}}(?:[:.]\d\d)?(?: ?{_AMPM})?{_BOUND}")   # "friday 3 to 4": which?
_MIDNIGHT = re.compile(r"\bmidnight\b")
_NUMWORD = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
# a time written in words ("at five pm", "half past 3", "quarter to 10"): asked, never read and never a default hour
_WORD_TIME = re.compile(rf"\b(?:at|by|around) {_NUMWORD}(?: ?(?:{_AMPM}|o'?clock))?{_BOUND}|\b(?:half past|quarter (?:past|to)) (?:\d|{_NUMWORD})\b")
# a range of times ("3-4pm", "10 to 11am", "14:00-15:00", "friday 3 to 4"): which end? asked
_RANGE = re.compile(rf"(?<![\w:.])(\d{{1,2}}(?:[:.]\d\d)?)(?: ?{_AMPM})? ?(?:-|\u2013|to) ?\d{{1,2}}(?:[:.]\d\d)?(?: ?({_AMPM}))?(?![\w:])")
# a day this parser does not read ("on the 15th", "Jan 15", "3/15", "in a week", "next month", "the weekend", "every day"): asked when
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_OTHER_DAY = re.compile(rf"\b(?:on the \d{{1,2}}(?:st|nd|rd|th)?|\d{{1,2}}(?:st|nd|rd|th)? (?:of )?{_MONTH}|{_MONTH} \d{{1,2}}(?:st|nd|rd|th)?|\d{{1,2}}/\d{{1,2}}"
                        rf"|in a (?:week|month|fortnight)|next (?:month|year)|(?:the|this|next) weekend|every \w+)\b")
# a day that is not the reminder's: "prepare for tomorrow's meeting", "buy milk for tomorrow", "plan the trip for next week"
_SIDE_DAY = re.compile(rf"\b(?:(?:for|before|until|of|by|since) (?:the )?{_DAYWORD}\b|{_DAYWORD}'s?\b)")
#: A time was typed and could not be read (or is ambiguous): the reminder asks, never a default hour in its place.
TIME_UNCLEAR = "unclear"
TIME_QUESTION = "What time should I remind you? I could not read the time you wrote: write it like 15:30, 3:30pm or 3pm."


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).replace("\u2019", "'").strip()        # one space; a typographic apostrophe is "'"


def _part_of_day(t: str) -> Optional[str]:
    """'morning', 'afternoon' or 'evening' when the words say so ("tonight" and "night" are the evening), '?' when they say two."""
    found = [(m.group(0), p) for m in _PART_OF_DAY.finditer(t) for p in m.groups() if p]
    if re.search(rf"\b(?:tomorrow|next week|{_WEEKDAY_ALT})\b", t):      # "at 9 tomorrow about the party tonight": tonight is not that day
        found = [(w, p) for w, p in found if not (w == "tonight" or w.startswith("this "))]
    parts = {("evening" if p in ("tonight", "night") else p) for _, p in found}
    return parts.pop() if len(parts) == 1 else "?" if parts else None


_DAY_BEFORE = re.compile(rf"\b(?:{_DAYWORD}|tomorrow {_PART}),? $")
_DAY_AFTER = re.compile(rf"^,? (?:on )?(?:{_DAYWORD}|tomorrow)\b")


def _said_when(t: str, s: int, e: int) -> bool:
    """A time is said to be when: "at"/"by"/"around"/"before"/"until"/"@" stands before it, or a day right next to it ("tomorrow 3pm",
    "3pm tomorrow", "15h30 tomorrow"). "the 9:45 train tomorrow" and "the meeting moved to 3pm" are not."""
    return bool(_ANCHOR.search(t[max(0, s - 8):s]) or _DAY_BEFORE.search(t[max(0, s - 24):s]) or _DAY_AFTER.match(t[e:e + 24]))


def _mentions(t: str) -> List[tuple]:
    """Every time of day written in ``t``, in the order of the forms above, overlapping ones once: ``(start, kind, hour text, minute, mark,
    anchored)``. ``anchored``: "at"/"by"/... or a day stands right before it."""
    out: List[tuple] = []
    taken: List[tuple] = []
    for kind, rx in _TIME_FORMS:
        for m in rx.finditer(t):
            s, e = m.span(1) if kind == "hour" else m.span()
            if any(s < b and a < e for a, b in taken):
                continue
            taken.append((s, e))
            if kind == "noon":
                out.append((s, kind, "12", 0, "pm", _said_when(t, s, e)))
            elif kind == "ampm":
                out.append((s, kind, m.group(1), 0, m.group(2), _said_when(t, s, e)))
            elif kind == "dot":
                out.append((s, kind, m.group(1), int(m.group(2)), m.group(3), True))
            elif kind == "clock":
                out.append((s, kind, m.group(1), int(m.group(2)), m.group(3), _said_when(t, s, e)))
            else:
                out.append((s, kind, m.group(1), 0, None, True))
    return sorted(out)


def _ampm(hour: int, mark: Optional[str]) -> Optional[int]:
    if not mark:
        return hour if 0 <= hour <= 23 else None
    if not 1 <= hour <= 12:
        return None
    pm = mark.replace(".", "").replace(" ", "").startswith("p")
    return (hour % 12) + (12 if pm else 0)


def _resolve(digits: str, minute: int, mark: Optional[str], part: Optional[str]) -> Any:
    """One written time -> ``(hour, minute)`` on a 24-hour clock, or TIME_UNCLEAR. A bare hour from 1 to 6 with nothing saying which half of
    the day is ambiguous ("at 3"); "this evening at 8" is 20:00; "tonight at 12" and "this morning at 8pm" are asked about."""
    h = _ampm(int(digits), mark)
    if h is None or not 0 <= minute <= 59 or part == "?":
        return TIME_UNCLEAR
    if mark:
        if part == "morning" and h >= 12 or part == "afternoon" and h < 12 or part == "evening" and not 17 <= h <= 23:
            return TIME_UNCLEAR
        return (h, minute)
    padded = len(digits) == 2 and digits[0] == "0"                 # "03:30" is plain
    if part == "morning":
        return (h, minute) if h < 12 else TIME_UNCLEAR
    if part == "afternoon":
        return (h, minute) if h >= 12 else TIME_UNCLEAR if padded or h > 6 else (h + 12, minute)
    if part == "evening":
        return (h, minute) if h >= 17 else TIME_UNCLEAR if padded or not 5 <= h <= 11 else (h + 12, minute)
    if 1 <= h <= 6 and not padded:
        return TIME_UNCLEAR
    if 7 <= h <= 11 and not padded:
        return (h, minute, True)            # "at 8": 08:00 or 20:00; with a day, 08:00 as typed; with none, the sooner (resolve_due)
    return (h, minute)


def _time_in(t: str, anchored_only: bool) -> Any:
    """The one time of day ``t`` says: ``(hour, minute)``, None, or TIME_UNCLEAR (unreadable, ambiguous, or two different times)."""
    for r in _RANGE.finditer(t):           # in the words after a leading phrase, only a range said to be when: "the 2 to 3 pm slot" is not
        if not anchored_only or _said_when(t, r.start(), r.end()) and (r.group(2) or r.group(3) or ":" in r.group(1) or _BOUND_RX.match(t, r.end())):
            return TIME_UNCLEAR
    if _WORD_TIME.search(t):
        return TIME_UNCLEAR
    found = [m for m in _mentions(t) if m[5] or not anchored_only]
    if not found:
        return TIME_UNCLEAR if _AT_OTHER.search(t) or not anchored_only and _MIDNIGHT.search(t) else None
    part = _part_of_day(t)
    read = {_resolve(m[2], m[3], m[4], part) for m in found}
    return read.pop() if len(read) == 1 else TIME_UNCLEAR


def _scopes(t: str, w: str) -> tuple:
    """Where the day and the time of a reminder are read: ``(days_in, time_in, anchored_only)``. With a leading phrase (``w``: "tomorrow at
    3pm" in "remind me tomorrow at 3pm to review the 10:30 slides"), its day and its time are THE day and time, and the words after it are what
    the reminder is about: a time there counts only when said to be when ("remind me tomorrow to call John at 15:30"), never "the 9:45 train";
    a day there counts only when it is not another day's ("for tomorrow's meeting"). "in 30 minutes" in the leading phrase is the time."""
    if not w:
        return t, t, True
    rel = _REL.search(w)
    days_in = w if _DAY_RX.search(w) or rel else _SIDE_DAY.sub(" ", t)
    if rel and rel.group(2) not in ("day", "week") or _time_in(w, False) is not None:
        return days_in, w, False
    return days_in, t, True


def parse_time_of_day(text: str, when: str = "") -> Any:
    """The time of day typed: ``(hour, minute)`` on a 24-hour clock, ``None`` when none was typed, or :data:`TIME_UNCLEAR` when one was typed
    and cannot be read (25:00, 3:75, 13pm, "at 10ish"), is ambiguous (a bare hour from 1 to 6: "at 3" may be 03:00 or 15:00; "tonight at 12"),
    or two different times were typed. ``when``: the leading phrase of a reminder (see :func:`_scopes`). With no day and no leading phrase, only
    a time said to be when ("at 3pm", "by noon") is one: "remind me that the meeting moved to 3pm" asks when."""
    _, scope, anchored_only = _scopes(_flat(text), _flat(when))
    tod = _time_in(scope, anchored_only)
    return tod[:2] if isinstance(tod, tuple) else tod


def resolve_due(text: str, now: float, tz: Any = None, tz_offset_minutes: Optional[int] = None, when: str = "") -> tuple:
    """:func:`parse_due`, and whether the reason for no due time is a time that was typed and cannot be used: ``(due or None, unclear)``."""
    days_in, scope, anchored_only = _scopes(_flat(text), _flat(when))
    tod = _time_in(scope, anchored_only)
    if tod == TIME_UNCLEAR:
        return None, True
    if not (_DAY_RX.search(days_in) or _REL.search(days_in)) and _OTHER_DAY.search(_flat(text)):
        return None, False                                       # "on the 15th at 3pm": a day not read here: asked when, not today at 15:00
    m = _REL.search(days_in)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        if tod is None:
            return now + n * {"minute": 60, "min": 60, "hour": 3600, "hr": 3600, "day": _DAY, "week": 7 * _DAY}[unit], False
        if unit not in ("day", "week"):                           # "in 2 hours at 15:00": which?
            return None, True
    zone = tz if isinstance(tz, local_time.Zone) else local_time.resolve(tz, tz_offset_minutes)
    today = zone.wall(now)[0]
    part = _part_of_day(days_in)
    by_part = {"morning": 9, "afternoon": 14, "evening": 17}.get(part or "")

    def on(days: int, hour: int) -> float:
        if tod is None:
            return zone.at(today + datetime.timedelta(days=days), by_part or hour)
        return zone.at(today + datetime.timedelta(days=days), *tod[:2])
    if m:
        return on(n * (7 if m.group(2) == "week" else 1), 9), False
    if re.search(r"\btomorrow\b", days_in):
        return on(1, 9), False
    if re.search(rf"\b(?:today|tonight(?!')|this {_PART})\b", days_in):
        due = on(0, 17)
        if due <= now and tod is not None and len(tod) == 3:     # "today at 8", typed at 10:00: 20:00
            due = zone.at(today, tod[0] + 12, tod[1])
        if due > now:
            return due, False
        if tod is None and not re.search(rf"\bthis {_PART}\b", days_in):   # "tonight", typed after 17:00: tomorrow morning, as before
            return zone.at(today + datetime.timedelta(days=1), 9), False
        return None, tod is not None                                         # "today at 9", typed at 10: asked, not moved to tomorrow
    if re.search(r"\bnext week\b", days_in):
        return on(7, 9), False
    for i, name in enumerate(_WEEKDAYS):
        if re.search(rf"\b{name}\b", days_in) or re.search(rf"\b{name[:3]}\b", days_in):
            ahead = (i - today.weekday()) % 7 or 7               # strictly in the future...
            if ahead == 7 and tod is not None and zone.at(today, *tod[:2]) > now:
                ahead = 0                                         # ...unless a time today is typed that has not come: "thursday at 15:00" on Thursday
            return on(ahead, 9), False
    if tod is not None:                                           # a time and no day: the next time the clock shows it
        h, mi = tod[:2]
        hours = (h, h + 12) if len(tod) == 3 else (h,)            # "at 8" typed at 18:00 is 20:00 tonight, not 08:00 tomorrow
        return min(t for t in (zone.at(today + datetime.timedelta(days=d), x, mi) for d in (0, 1) for x in hours) if t > now), False
    return None, False


def parse_due(text: str, now: float, tz: Any = None, tz_offset_minutes: Optional[int] = None, when: str = "") -> Optional[float]:
    """'tuesday', 'tomorrow', 'tonight', 'this evening', 'in 3 days', 'next week', with or without a time of day ('at 15:30', '3pm', 'noon',
    'tomorrow 9', 'at 7 in the evening': see :func:`parse_time_of_day`) -> a timestamp, or None (no day or time given, or a time that cannot be
    used: the caller asks). A day is the person's own day: the time typed, else 09:00 (17:00 for 'today'/'tonight', or the part of the day
    named), on THEIR wall clock, in ``tz`` (an IANA name or a :class:`agentic_os.local_time.Zone`), else at the fixed ``tz_offset_minutes`` east
    of UTC, else in this process's local zone (agentic_os.local_time). A time with no day is the next time the clock shows it; a time today that
    has passed is asked about. 'in N minutes/hours/days' is relative; 'in N days at 15:00' is that day at 15:00."""
    return resolve_due(text, now, tz, tz_offset_minutes, when)[0]


def _set_in_utc(classification: dict, due: Any) -> bool:
    """A reminder that a version before 0.1.12 set from a day ("on Friday", "tomorrow"): that version read the day and the hour in UTC (09:00 or
    17:00 UTC) and kept no zone. The instant it saved is what it told the person ("09:00 UTC") and is when the reminder comes due, before the
    upgrade and after it; it is shown in the person's zone now, with a word that it was set in UTC. A relative time ("in 3 hours") was right
    in any zone and is not marked (it does not fall on a whole UTC hour of 09:00 or 17:00 but by chance)."""
    if "tz" in classification or not isinstance(due, (int, float)) or isinstance(due, bool):
        return False
    return float(due) % 3600 == 0 and float(due) % _DAY in (9 * 3600.0, 17 * 3600.0)


def classify(text: str, *, now: float, known_entities: Sequence[str] = (), zone: Optional["local_time.Zone"] = None) -> dict:
    """Rule-based intent + entities + due. Returns {intent, confidence, entities, due, topics, reasons, method}; a reminder also carries
    ``tz``, the label of the zone its day and hour were read in (agentic_os.local_time), so that it is shown in that zone again later."""
    t = re.sub(r"\s+", " ", text or "").replace("\u2019", "'").strip()        # one space between words: no pattern below can backtrack over a run of spaces
    low = t.lower()
    words = set(_words(low))
    entities = [e for e in known_entities if re.search(rf"\b{re.escape(e.lower())}\b", low)]
    reasons: List[str] = []
    out: Dict[str, Any] = {"entities": entities, "due": None, "method": "rules (no model)", "topics": sorted(words - _STOP)}
    # "to", "about", "that" only as whole words: "remind me tomorrow to call the bank" kept "morrow to call the bank" as the title
    m = re.match(r"^\s*(please\s+)?remind me\s+(?:(?:to|about|that)\b\s*)?(.+)$", low)
    if m:
        body = re.sub(r"^\s*(please\s+)?remind me\s+(?:(?:to|about|that)\b\s*)?", "", t, flags=re.I).strip()
        # the time a reminder is for is not part of its title: "remind me tomorrow to call the bank" is "call the bank", due tomorrow
        # (build-3 audit: the title read "tomorrow to call the bank"). Only a LEADING time phrase followed by to/about/that is taken out,
        # so a title that is nothing but a time, or one where the time is part of the words, stays as typed.
        clock = r"(?:\d{1,2}(?:[:.h]\d{2})?(?: ?[ap]\.? ?m\.?)?(?: ?o'?clock)?|noon|midday|midnight)(?: in the (?:morning|afternoon|evening)| at night)?"
        day = rf"(?:on )?(?:tomorrow|today|tonight|next week|this {_PART}|in \d{{1,3}} ?(?:minute|min|hour|hr|day|week)s?|{_WEEKDAY_ALT})(?: {_PART})?"
        # "to 4" after a time is a range ("friday 3 to 4 meeting"), not the start of the title
        lead = re.match(rf"^({day}(?:,? (?:at )?{clock})?|at {clock}(?:,? {day})?),? (?:to|about|that)\b(?! ?\d) ?(.+)$", body, flags=re.I)
        when = ""
        if lead:
            when, body = lead.group(1), lead.group(2).strip()
        zone = zone or local_time.resolve()
        due, unclear = resolve_due(low, now, zone, when=when)
        out.update(intent="reminder", confidence=0.9 if due else 0.55, due=due, reminder_text=body, tz=zone.label)
        if unclear:
            out["time_unclear"] = True                  # a time was typed and could not be read: asked, never replaced by a default hour
        reasons.append('starts with "remind me"' + ("" if due else "; the time could not be read" if unclear else "; no time given"))
    elif re.match(r"^\s*(please\s+)?(send|email|text|message|whatsapp|forward)\b", low):
        out.update(intent="draft_action", confidence=0.8)
        reasons.append("an instruction to send something")
    elif re.match(r"^\s*(please\s+)?(investigate|find out|look into|figure out)\b", low) or re.match(r"^\s*why\b", low):
        out.update(intent="investigation", confidence=0.8)
        reasons.append("asks why / to investigate")
    elif re.search(r"\b(still|hasn'?t|haven'?t|not yet|never|missing|no reply|didn'?t|did not|waiting (for|on)|"
                   r"asked for|received|sent me)\b", low) and (entities or words & {"passport", "visa", "documents",
                                                                                   "docs", "invoice", "quote", "payment"}):
        out.update(intent="case_update", confidence=0.85 if entities else 0.65)
        reasons.append("reports the state of something outstanding")
    else:
        out.update(intent="unclear", confidence=0.2)
        reasons.append("no recognised pattern")
    if entities:
        reasons.append("mentions " + ", ".join(entities))
    out["reasons"] = reasons
    return out


def match_cases(text: str, cases: Sequence[tuple], classification: dict) -> List[dict]:
    """Score each known case against a note. entity (0.6) + topic (0.4). Highest first, score >= 0 only."""
    ents = {e.lower() for e in classification.get("entities", [])}
    words = set(_words(text)) - _STOP
    out = []
    for item_id, c in cases:
        names = {w for t in c.targets for w in _words(t["label"])} | {w for t in c.identity_candidates for w in _words(t["label"])}
        ent = 1.0 if ents & names else 0.0
        topic = 1.0 if words & set(c.topics) else 0.0
        score = round(0.6 * ent + 0.4 * topic, 2)
        if score > 0:
            out.append({"case_id": item_id, "label": c.title, "score": score, "entity": bool(ent), "topic": bool(topic)})
    return sorted(out, key=lambda m: (-m["score"], m["case_id"]))


# ── the capture object ────────────────────────────────────────────────────────────────────
@dataclass
class CaptureItem:
    id: str
    tenant_id: str
    actor_id: str
    source: str
    content: str                          # the ORIGINAL words — never rewritten
    captured_at: float
    observed_at: float
    dedup_key: str
    attachments: tuple = ()
    source_refs: tuple = ()
    status: str = "new"
    classification: Optional[dict] = None
    suggested_action: Optional[dict] = None
    question: Optional[dict] = None
    linked_entity_refs: List[str] = field(default_factory=list)
    linked_project_id: str = ""
    linked_mission_id: Optional[str] = None
    evidence_refs: List[str] = field(default_factory=list)
    routing: Optional[dict] = None
    version: int = 1
    events: List[dict] = field(default_factory=list)

    def view(self) -> dict:
        d = {k: getattr(self, k) for k in (
            "id", "tenant_id", "actor_id", "source", "content", "captured_at", "observed_at", "status",
            "classification", "suggested_action", "question", "linked_entity_refs", "linked_project_id",
            "linked_mission_id", "evidence_refs", "routing", "dedup_key", "version")}
        d["attachments"], d["source_refs"] = list(self.attachments), list(self.source_refs)
        d["events"] = list(self.events)
        return d


_OPEN_LOCK = threading.Lock()


class CaptureStore:
    """Durable captures: one row per item, keyed by tenant and project, holding the whole item with its event history.
    A tenant only ever reads its own rows. SQLite, one file; safe for the threads of one process."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._checked: Optional[tuple] = None             # (when, "" or why not) of the last probe
        self._ident: Optional[tuple] = None
        self._open()

    def _open(self) -> None:
        path = self.path
        # Opening is serialised across the process, and a busy file is waited for: two requests that both open the store for the first
        # time used to collide on the journal-mode change ("database is locked"), and the first page load of a fresh install answered 500.
        with _OPEN_LOCK:
            try:
                self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=BUSY_S)
            except (sqlite3.Error, OSError) as e:
                raise CaptureStoreError(_why(e)) from None
            try:
                self._db.execute(f"PRAGMA busy_timeout={int(BUSY_S * 1000)}")
                # Read what the file is BEFORE anything is written to it: setting the log mode changes a file, and a file with a table of
                # this name and other columns is not ours to change.
                columns = {r[1] for r in self._db.execute("PRAGMA table_info(captures)")}
                if columns and not _STORE_COLUMNS <= columns:
                    raise CaptureStoreError("the file has a table of this name with other columns")
                prefs_columns = {r[1] for r in self._db.execute(f"PRAGMA table_info({_PREFS_TABLE})")}
                if prefs_columns and not _PREFS_COLUMNS <= prefs_columns:
                    raise CaptureStoreError("the file has a table of this name with other columns")
                sqlite_open.ensure_wal(self._db, BUSY_S)       # another process may be opening the same fresh file
                sqlite_open.retry_busy(lambda: self._db.execute(
                    "CREATE TABLE IF NOT EXISTS captures (tenant TEXT NOT NULL, project TEXT NOT NULL, id TEXT NOT NULL, "
                    "actor TEXT NOT NULL, updated REAL NOT NULL, doc TEXT NOT NULL, PRIMARY KEY (tenant, project, id))"), BUSY_S)
                # The person's notification settings for Today (Settings, Notifications), beside their notes: the same per-user file, so
                # they are kept across a restart and an upgrade. A file made by a version without this table gets it here, empty: nothing
                # was saved, so the defaults apply until the person changes a setting. If the table cannot be made now (the file is busy),
                # the notes are served all the same: a missing table reads as "never saved", and the first save makes it.
                try:
                    self._create_prefs_table()
                except sqlite3.Error:
                    pass
                self._marked = os.path.exists(self.used_marker)
                if not self._marked and self._db.execute("SELECT 1 FROM captures LIMIT 1").fetchone():
                    self._mark_used()                # a store that already holds notes (made before the marker existed)
                st = os.stat(path)
                self._ident = (st.st_dev, st.st_ino)
            except CaptureStoreError:
                self._db.close()
                raise
            except (sqlite3.Error, OSError) as e:
                self._db.close()
                raise CaptureStoreError(_why(e)) from None

    def check(self) -> None:
        """Raise :class:`CaptureStoreError` unless the file can be read right now, by what is on disk and not by what this connection remembers:
        an empty or broken file under a running service is seen at the next read, and a file that can be read again is seen at the one after.
        The answer is kept for ``PROBE_S`` seconds. A file that was replaced is opened again."""
        import time as _time  # noqa: PLC0415
        now = _time.monotonic()
        if self._checked is not None and now - self._checked[0] < PROBE_S:
            why = self._checked[1]
        else:
            why = self._probe()
            self._checked = (now, why)
        if why:
            raise CaptureStoreError(why)

    def _probe(self) -> str:
        try:
            st = os.stat(self.path)
        except OSError:
            return "the file is gone"
        if (st.st_dev, st.st_ino) != self._ident:          # replaced or put back: this connection is to the file that was
            try:
                with self._lock:
                    self._db.close()
                self._open()
            except CaptureStoreError as e:
                return e.reason
        try:
            ro = sqlite3.connect(Path(self.path).as_uri() + "?mode=ro", uri=True, timeout=1.0)
            try:
                if ro.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                    return "the file is damaged or is not a database"
                ro.execute("SELECT 1 FROM captures LIMIT 1").fetchone()
            finally:
                ro.close()
        except sqlite3.Error as e:
            return _why(e)
        return ""

    # A note is never deleted (archiving keeps it), so a store that once held one and holds none now has lost them. ``<file>.used`` is written
    # when the first note is saved: without it, an empty or missing file is a first start (verified fresh); with it, it is a loss.
    @property
    def used_marker(self) -> str:
        return self.path + ".used"

    def _mark_used(self) -> None:
        try:
            with open(self.used_marker, "w", encoding="utf-8") as fh:
                fh.write("notes were saved in capture.db; if it holds none, they were lost\n")
            self._marked = True
        except OSError:
            pass                                     # best effort: without the marker an empty file is taken for a first start

    def holds_any(self) -> bool:
        try:
            with self._lock:
                return self._db.execute("SELECT 1 FROM captures LIMIT 1").fetchone() is not None
        except sqlite3.Error as e:
            raise CaptureStoreError(_why(e)) from None

    def lost(self) -> bool:
        """True when notes were saved here before and the file holds none now."""
        return os.path.exists(self.used_marker) and not self.holds_any()

    def unmark_if_empty(self) -> None:
        """Take back the marker that a save that was not acknowledged made, when that save left the file empty (it was the first note)."""
        try:
            if not self.holds_any():
                os.remove(self.used_marker)
                self._marked = False
        except (OSError, CaptureStoreError):
            pass

    def delete(self, tenant: str, project: str, capture_id: str) -> None:
        """Only to take back a save that was not acknowledged: nothing else deletes a note."""
        try:
            with self._lock:
                self._db.execute("DELETE FROM captures WHERE tenant=? AND project=? AND id=?", (tenant, project, capture_id))
        except sqlite3.Error as e:
            raise CaptureStoreError(_why(e)) from None

    def count(self) -> int:
        """How many notes the file holds (archived ones included): what Settings, Retention says is kept."""
        try:
            with self._lock:
                return int(self._db.execute("SELECT COUNT(*) FROM captures").fetchone()[0])
        except sqlite3.Error as e:
            raise CaptureStoreError(_why(e)) from None

    def clear_all(self) -> int:
        """The person's own choice in Settings, Retention: every note and reminder of this file is deleted, and the file is a first start
        again (the marker goes too, so an empty file is not reported as notes that were lost). Returns how many were deleted."""
        try:
            with self._lock:
                n = int(self._db.execute("DELETE FROM captures").rowcount or 0)
                try:
                    self._db.execute("VACUUM")             # the deleted text does not stay readable in free pages of the file
                except sqlite3.Error:
                    pass
        except sqlite3.Error as e:
            raise CaptureStoreError(_why(e)) from None
        try:
            os.remove(self.used_marker)
        except OSError:
            pass
        self._marked = False
        return n

    def load(self, tenant: str, project: str) -> List[dict]:
        try:
            with self._lock:
                rows = self._db.execute("SELECT doc FROM captures WHERE tenant=? AND project=? ORDER BY updated", (tenant, project)).fetchall()
            return [json.loads(r[0]) for r in rows]
        except sqlite3.Error as e:
            raise CaptureStoreError(_why(e)) from None
        except ValueError:
            raise CaptureStoreError("a saved note cannot be read") from None

    def save(self, tenant: str, project: str, doc: dict, at: float) -> None:
        try:
            with self._lock:
                self._db.execute("INSERT OR REPLACE INTO captures (tenant, project, id, actor, updated, doc) VALUES (?,?,?,?,?,?)",
                                 (tenant, project, doc["id"], doc["actor_id"], at, json.dumps(doc, sort_keys=True)))
            if not self._marked:
                self._mark_used()
        except sqlite3.Error as e:
            raise CaptureStoreError(_why(e)) from None


    # Notification settings are not notes: saving them never writes the ``.used`` marker (an empty notes table stays a first start),
    # and clearing the notes in Settings, Retention leaves them as they are.
    def _create_prefs_table(self) -> None:
        sqlite_open.retry_busy(lambda: self._db.execute(
            f"CREATE TABLE IF NOT EXISTS {_PREFS_TABLE} (tenant TEXT NOT NULL, project TEXT NOT NULL, updated REAL NOT NULL, "
            "doc TEXT NOT NULL, PRIMARY KEY (tenant, project))"), BUSY_S)

    def load_prefs(self, tenant: str, project: str) -> Optional[dict]:
        """The notification settings saved for this tenant and project, or None when none were ever saved. A row whose content is not a
        settings document gives ``{}`` (every value at its default), so that the person's next change replaces it."""
        try:
            with self._lock:
                row = self._db.execute(f"SELECT doc FROM {_PREFS_TABLE} WHERE tenant=? AND project=?", (tenant, project)).fetchone()
        except sqlite3.OperationalError as e:
            if "no such table" in str(e).lower():
                return None                                # the table could not be made at open: nothing was ever saved in it
            raise CaptureStoreError(_why(e)) from None
        except sqlite3.Error as e:
            raise CaptureStoreError(_why(e)) from None
        if row is None:
            return None
        try:
            doc = json.loads(row[0])
        except (ValueError, TypeError):
            return {}
        return doc if isinstance(doc, dict) else {}

    def save_prefs(self, tenant: str, project: str, prefs: dict, at: float) -> None:
        def put() -> None:
            self._db.execute(f"INSERT OR REPLACE INTO {_PREFS_TABLE} (tenant, project, updated, doc) VALUES (?,?,?,?)",
                             (tenant, project, at, json.dumps(prefs, sort_keys=True)))
        try:
            with self._lock:
                try:
                    put()
                except sqlite3.OperationalError as e:
                    if "no such table" not in str(e).lower():
                        raise
                    self._create_prefs_table()
                    put()
        except sqlite3.Error as e:
            raise CaptureStoreError(_why(e)) from None


_STORE_COLUMNS = {"tenant", "project", "id", "actor", "updated", "doc"}
_PREFS_TABLE = "today_prefs"
_PREFS_COLUMNS = {"tenant", "project", "updated", "doc"}
_FIELDS = ("id", "tenant_id", "actor_id", "source", "content", "captured_at", "observed_at", "dedup_key", "status", "classification",
           "suggested_action", "question", "linked_entity_refs", "linked_project_id", "linked_mission_id", "evidence_refs", "routing",
           "version", "events")


class Intake:
    """One tenant's capture store, routing into a :class:`agentic_os.today.Today`. In memory and bounded for the sample
    sandbox; durable when given a :class:`CaptureStore`. ``actor`` is only the default for a caller nobody authenticated
    (the anonymous sandbox): every method takes the authenticated ``actor`` of that call and records it."""

    def __init__(self, today: Any, *, actor: str = "user:operator", clock: Callable[[], float] = time.time,
                 store: Optional[CaptureStore] = None) -> None:
        self.today, self.actor, self.clock, self.store = today, actor, clock, store
        self._items: Dict[str, CaptureItem] = {}
        self._lock = threading.RLock()
        # All of it is read and checked first, and only then is anything put in place: an intake that fails to load leaves nothing behind.
        loaded: List[CaptureItem] = []
        try:
            for doc in (store.load(today.tenant, today.project) if store is not None else []):
                if doc.get("tenant_id") != today.tenant:       # never adopt another tenant's row, whatever the key said
                    continue
                loaded.append(CaptureItem(**{k: doc[k] for k in _FIELDS if k in doc}, attachments=(),
                                          source_refs=tuple(doc.get("source_refs") or ())))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise CaptureStoreError("a saved note cannot be read") from None
        for item in loaded:
            self._items[item.id] = item
            r = item.routing or {}
            if r.get("kind") == "reminder" and item.status != "archived" and r.get("due") is not None:
                cl = item.classification or {}
                today.add_reminder(capture_id=item.id, text=cl.get("reminder_text") or item.content, due=r["due"], tz=cl.get("tz"),
                                   legacy_utc=_set_in_utc(cl, r["due"]))

    def _who(self, actor: Optional[str]) -> str:
        return (actor or "").strip() or self.actor

    def _event(self, item: CaptureItem, kind: str, text: str, actor: Optional[str] = None) -> None:
        item.events.append({"at": self.clock(), "kind": kind, "text": text, "version": item.version, "actor": self._who(actor)})
        item.version += 1

    def _doc(self, item: CaptureItem) -> dict:
        doc = {k: getattr(item, k) for k in _FIELDS}
        doc["source_refs"] = list(item.source_refs)
        return doc

    def _save(self, item: CaptureItem) -> None:
        if self.store is not None:
            self.store.save(self.today.tenant, self.today.project, self._doc(item), self.clock())

    def _change(self, item_id: str, run: Callable[[], Any], *, draft: Optional[dict] = None) -> Any:
        """Do ``run`` (it changes an item in memory, in Today, and saves). If the save fails, the item, Today's reminders and cases, and the
        store are put back as they were, so that no note or reminder exists that was not saved, and the error carries ``draft`` (what the person
        typed) so that it can be sent again. A write that did land before the failure is taken back (deleted, or put back as it was)."""
        before = copy.deepcopy(self._items.get(item_id))
        before_doc = self._doc(before) if before is not None else None
        marked = self.store is not None and os.path.exists(self.store.used_marker)
        undo_today = self.today.checkpoint()
        try:
            return run()
        except CaptureStoreError as e:
            undo_today()
            if before is None:
                self._items.pop(item_id, None)
            else:
                self._items[item_id] = before
            if self.store is not None:
                try:
                    if before_doc is None:
                        self.store.delete(self.today.tenant, self.today.project, item_id)
                        if not marked:
                            self.store.unmark_if_empty()
                    else:
                        self.store.save(self.today.tenant, self.today.project, before_doc, self.clock())
                except CaptureStoreError:
                    pass                               # the store is still unusable: the start check and the typed state say so
            if draft is not None and e.draft is None:
                e.draft = draft
            raise

    def _entities(self) -> List[str]:
        names = set()
        for _, c in self.today.known_cases():
            for t in list(c.targets) + list(c.identity_candidates):
                for w in re.findall(r"[A-Za-z][A-Za-z'-]+", t["label"]):
                    if len(w) > 2 and w.lower() not in _STOP:
                        names.add(w)
        return sorted(names)

    def capture(self, content: str, *, source: str = "manual", observed_at: Optional[float] = None,
                attachments: Sequence[Any] = (), source_refs: Sequence[str] = (), actor: Optional[str] = None,
                tz: Optional[str] = None, tz_offset_minutes: Optional[int] = None) -> dict:
        """``tz`` (an IANA name) and ``tz_offset_minutes`` (east of UTC) are the person's own clock, as their browser reports it: a
        reminder's day and hour are read there (agentic_os.local_time); without either, this process's local zone is used."""
        who = self._who(actor)
        zone = local_time.resolve(tz, tz_offset_minutes)
        text = (content or "").strip()
        if not text:
            raise CaptureError(422, "empty", "write something to capture")
        if len(text) > MAX_CONTENT:
            raise CaptureError(413, "too_long", f"a capture is limited to {MAX_CONTENT} characters")
        if source not in SOURCES:
            raise CaptureError(422, "bad_source", f"source must be one of {', '.join(SOURCES)}")
        if attachments:
            raise CaptureError(422, "attachments_unsupported", "attachments are not supported yet")
        with self._lock:
            now = self.clock()
            key = hashlib.sha256(f"{self.today.tenant}|{who}|{source}|{_norm_text(text)}".encode()).hexdigest()[:24]
            prior = next((i for i in self._items.values() if i.dedup_key == key and now - i.captured_at < DEDUP_WINDOW_S
                          and i.status != "archived"), None)
            if prior is not None:                              # same words, same place, same day: not a second capture
                def again() -> dict:
                    self._event(prior, "duplicate", "Captured again — kept the original", who)
                    self._save(prior)
                    return {**prior.view(), "duplicate": True}
                return self._change(prior.id, again, draft={"content": text, "source": source})
            if len(self._items) >= MAX_PER_SESSION:
                raise CaptureError(429, "too_many", "too many captures in this session")
            item = CaptureItem(id="cap_" + hashlib.sha256(f"{key}|{now}|{len(self._items)}".encode()).hexdigest()[:14],
                               tenant_id=self.today.tenant, actor_id=who, source=source, content=text,
                               captured_at=now, observed_at=observed_at if observed_at is not None else now,
                               dedup_key=key, attachments=(), source_refs=tuple(source_refs),
                               linked_project_id=self.today.project)
            def make() -> dict:
                self._items[item.id] = item
                self._event(item, "captured", f"Captured from {source}", who)
                item.classification = classify(text, now=now, known_entities=self._entities(), zone=zone)
                self._event(item, "classified", f"Understood as {item.classification['intent']} "
                                                f"({item.classification['method']})", who)
                self._route(item, who)
                self._save(item)
                return {**item.view(), "duplicate": False}
            return self._change(item.id, make, draft={"content": text, "source": source})

    # ── routing ─────────────────────────────────────────────────────────────────────────
    def _route(self, item: CaptureItem, who: Optional[str] = None) -> None:
        cl = item.classification or {}
        intent = cl.get("intent")
        now = self.clock()
        if intent == "reminder":
            if cl.get("due") is None:
                return self._ask(item, TIME_QUESTION if cl.get("time_unclear") else "When should I remind you?", [], "reminder", who)
            r = self.today.add_reminder(capture_id=item.id, text=cl.get("reminder_text") or item.content, due=cl["due"], tz=cl.get("tz"))
            item.status, item.linked_entity_refs = "classified", [r["item_id"]]
            item.suggested_action = {"kind": "reminder", "due": cl["due"]}
            item.routing = {"kind": "reminder", "item_id": r["item_id"], "due": cl["due"], "in_today_now": cl["due"] <= now}
            self._event(item, "routed", "Scheduled a reminder", who)
        elif intent == "investigation":
            item.status = "classified"
            item.suggested_action = {"kind": "investigate", "label": "Investigate: " + item.content}
            item.routing = {"kind": "investigation_candidate", "in_today_now": False}
            self._event(item, "routed", "Kept as an investigation candidate (not in Today)", who)
        elif intent in ("case_update", "draft_action"):
            matches = match_cases(item.content, self.today.known_cases(), cl)
            good = [m for m in matches if m["score"] >= MATCH_THRESHOLD]
            if not good:
                return self._ask(item, "Which case is this about?" if matches else
                                 "I couldn't tie this to an existing case. Who or what is it about?",
                                 matches[:4], "match", who)
            if len(good) > 1 and good[0]["score"] - good[1]["score"] <= AMBIGUITY_MARGIN:
                return self._ask(item, "This could be more than one case — which one?", good[:4], "match", who)
            self._link(item, good[0]["case_id"], who)
        else:
            self._ask(item, "I wasn't sure what to do with this. Is it a reminder, an update on a case, or something to send?",
                      [], "unclear", who)

    def _ask(self, item: CaptureItem, text: str, options: Sequence[dict], why: str, who: Optional[str] = None) -> None:
        item.status = "needs_clarification"
        item.question = {"text": text, "why": why, "options": [{"case_id": o["case_id"], "label": o["label"]} for o in options]}
        item.routing = {"kind": "intake", "in_today_now": False}
        self._event(item, "needs_clarification", text, who)

    def _link(self, item: CaptureItem, case_id: str, who: Optional[str] = None) -> None:
        got = self.today.attach_evidence(case_id, capture_id=item.id, text=item.content, observed_at=item.observed_at)
        item.status, item.question = "classified", None
        item.linked_entity_refs = [case_id]
        item.evidence_refs = ["capture:" + item.id]
        intent = (item.classification or {}).get("intent")
        item.suggested_action = {"kind": "review_case", "label": "Review the draft and approve it" if intent == "draft_action"
                                 else "Review the suggested follow-up", "approval_required": True}
        item.routing = {"kind": "case", "item_id": case_id, "title": got["title"], "in_today_now": True}
        self._event(item, "routed", f"Linked to “{got['title']}” as evidence", who)

    # ── clarification / housekeeping ────────────────────────────────────────────────────
    def resolve(self, capture_id: str, case_id: str, *, actor: Optional[str] = None) -> dict:
        who = self._who(actor)
        with self._lock:
            item = self._get(capture_id)
            if item.status != "needs_clarification" or not item.question or not item.question["options"]:
                raise CaptureError(409, "nothing_to_resolve", "this capture is not waiting on a case choice")
            if case_id not in {o["case_id"] for o in item.question["options"]}:
                raise CaptureError(422, "not_an_option", "choose one of the suggested cases")
            def choose() -> dict:
                self._event(item, "resolved", "You chose the case", who)
                self._link(item, case_id, who)
                self._save(item)
                return item.view()
            return self._change(item.id, choose)

    def archive(self, capture_id: str, *, actor: Optional[str] = None) -> dict:
        with self._lock:
            item = self._get(capture_id)

            def put_away() -> dict:
                item.status = "archived"
                self._event(item, "archived", "Archived", actor)
                self._save(item)
                return item.view()
            return self._change(item.id, put_away)

    def mark_done(self, capture_id: str, *, actor: Optional[str] = None) -> None:
        """The person marked the reminder this note made as done: the note is put away (archived), so that the reminder does not come back
        when the saved notes are read again after a restart. Saved first: if it cannot be saved, nothing changes and the error says so."""
        with self._lock:
            item = self._items.get(capture_id)
            if item is None or item.status == "archived":
                return

            def put_away() -> None:
                item.status = "archived"
                self._event(item, "archived", "Marked done", actor)
                self._save(item)
            self._change(item.id, put_away)

    def _get(self, capture_id: str) -> CaptureItem:
        item = self._items.get(capture_id)
        if item is None:
            raise CaptureError(404, "not_found", "no such capture")
        return item

    def get(self, capture_id: str) -> dict:
        with self._lock:
            return self._get(capture_id).view()

    def list(self, *, status: Optional[str] = None) -> List[dict]:
        with self._lock:
            items = [i for i in self._items.values() if i.status != "archived" and (status is None or i.status == status)]
            return [i.view() for i in sorted(items, key=lambda i: -i.captured_at)]
