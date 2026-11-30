"""Pure helpers for the calendar operations: validated, normalized instants and windows. No I/O, no provider names.

A calendar write is approved by exactly its content (the approval is bound to the effect's content digest), so what is digested must not depend on how
the caller spelled a time: ``2027-01-20T10:00:00+01:00`` and ``2027-01-20T09:00:00Z`` are one instant and one digest. Everything that reaches an effect
goes through :func:`window` / :func:`instant`; a time with no offset is refused (a wall-clock time without a zone is the usual source of a wrong booking).
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Tuple

MIN_EVENT_S = 60
MAX_EVENT_S = 24 * 3600
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})$")


class CalendarInputError(ValueError):
    """An input the calendar operations will not turn into an effect (the boundary answers ``invalid_request`` with this text)."""


def instant(text: object, *, what: str = "time") -> _dt.datetime:
    """An aware UTC ``datetime`` from an ISO 8601 text that carries an offset (``Z`` or ``+HH:MM``)."""
    if not isinstance(text, str) or not _ISO.match(text.strip()):
        raise CalendarInputError(f"{what} must be an ISO 8601 time with an offset, such as 2027-01-20T09:00:00Z")
    t = text.strip()
    try:
        d = _dt.datetime.fromisoformat(t[:-1] + "+00:00" if t.endswith("Z") else t)
    except ValueError:
        raise CalendarInputError(f"{what} is not a real time") from None
    return d.astimezone(_dt.timezone.utc)


def iso(d: _dt.datetime) -> str:
    return d.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(d: _dt.datetime) -> float:
    return d.timestamp()


def from_epoch(ts: float) -> str:
    return iso(_dt.datetime.fromtimestamp(ts, _dt.timezone.utc))


def window(start: object, end: object, *, what: str = "the appointment") -> Tuple[str, str]:
    """``(start, end)`` as UTC ``...Z`` texts. The end must be after the start and the whole at most a day."""
    a, b = instant(start, what=f"{what} start"), instant(end, what=f"{what} end")
    secs = (b - a).total_seconds()
    if secs < MIN_EVENT_S:
        raise CalendarInputError(f"{what} must end at least a minute after it starts")
    if secs > MAX_EVENT_S:
        raise CalendarInputError(f"{what} may not be longer than a day")
    return iso(a), iso(b)


def zone_name(name: object) -> str:
    """An IANA time-zone name (``Europe/Berlin``), or ``UTC``."""
    if not isinstance(name, str) or not name.strip():
        raise CalendarInputError("a time zone name is needed (for example Europe/Berlin)")
    try:
        from zoneinfo import ZoneInfo   # noqa: PLC0415
        ZoneInfo(name.strip())
    except Exception:   # noqa: BLE001
        raise CalendarInputError(f"{name!r} is not a time zone name") from None
    return name.strip()


def overlaps(a0: float, a1: float, b0: float, b1: float, *, buffer_s: float = 0.0) -> bool:
    """Do ``[a0, a1)`` and ``[b0, b1)`` overlap once ``buffer_s`` is kept clear around ``b``? (Touching is not overlapping.)"""
    return a0 < b1 + buffer_s and a1 > b0 - buffer_s
