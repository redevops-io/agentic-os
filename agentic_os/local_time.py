"""The person's own clock: wall-clock times ("Friday 09:00", "tomorrow") in the time zone of the person who said them.

A reminder captured as "on Friday" means 09:00 on Friday where that person is, and it is shown in that zone, never in UTC. Where the
zone comes from, in order:

1. an IANA name the person's browser reports (``Intl.DateTimeFormat().resolvedOptions().timeZone``), when this system can load it
   (``zoneinfo``; macOS and Linux carry the database, Windows may not);
2. else the browser's offset east of UTC in minutes (a fixed offset: right today, but blind to a later daylight-saving change);
3. else this process's own local time zone (``time.localtime``/``time.mktime``, daylight-saving aware). On the desktop the sidecar runs
   on the person's own computer, so that is their zone.

A :class:`Zone` has a ``label`` that is kept with what was computed (``"America/New_York"``, ``"UTC+05:30"`` or ``"local"``) so that the same
zone is used again after a restart (:func:`zone_from_label`).
"""
from __future__ import annotations

import datetime as _dt
import re
import time
from typing import Optional, Tuple

MAX_TZ_NAME = 64
MAX_OFFSET_MINUTES = 14 * 60
LOCAL = "local"
_TZ_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+)*$")
_OFFSET_LABEL = re.compile(r"^UTC([+-])(\d{2}):(\d{2})$")
_WD = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MON = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def valid_tz_name(name: object) -> bool:
    """A string that can be an IANA zone name: bounded, no path tricks. Whether this system knows it is a separate question."""
    return isinstance(name, str) and 0 < len(name) <= MAX_TZ_NAME and ".." not in name and bool(_TZ_NAME.match(name))


def valid_offset(minutes: object) -> bool:
    return isinstance(minutes, int) and not isinstance(minutes, bool) and -MAX_OFFSET_MINUTES <= minutes <= MAX_OFFSET_MINUTES


class Zone:
    """A time zone: an IANA zone, a fixed offset, or the process's local zone (``tzinfo`` None)."""

    def __init__(self, label: str, tzinfo: Optional[_dt.tzinfo]) -> None:
        self.label, self.tzinfo = label, tzinfo

    def __repr__(self) -> str:
        return f"Zone({self.label!r})"

    # what the clock on the wall says at ``ts``
    def wall(self, ts: float) -> Tuple[_dt.date, int, int, str]:
        """(date, hour, minute, zone abbreviation) at the timestamp ``ts``."""
        if self.tzinfo is None:
            t = time.localtime(ts)
            return _dt.date(t.tm_year, t.tm_mon, t.tm_mday), t.tm_hour, t.tm_min, getattr(t, "tm_zone", "") or ""
        d = _dt.datetime.fromtimestamp(ts, self.tzinfo)
        return d.date(), d.hour, d.minute, d.tzname() or ""

    def at(self, day: _dt.date, hour: int, minute: int = 0) -> float:
        """The timestamp of ``hour:minute`` on ``day`` on this zone's wall clock. A time that falls in a daylight-saving gap moves forward
        (02:30 on a spring-forward night is 03:30); a time that happens twice is the first of the two."""
        if self.tzinfo is None:
            return float(time.mktime((day.year, day.month, day.day, hour, minute, 0, 0, 0, -1)))
        return _dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=self.tzinfo, fold=0).timestamp()

    def describe(self, ts: float, *, with_date: bool = True) -> str:
        """"Fri 18 Dec, 09:00 EST" (the abbreviation only when the zone has a name of letters; never "UTC" as a stand-in for the person's own zone)."""
        day, h, m, abbr = self.wall(ts)
        when = f"{_WD[day.weekday()]} {day.day} {_MON[day.month - 1]}, {h:02d}:{m:02d}" if with_date else f"{_WD[day.weekday()]} {h:02d}:{m:02d}"
        return when + (f" {abbr}" if abbr.isalpha() and abbr.upper() != "UTC" else "")


def _load(name: str) -> Optional[_dt.tzinfo]:
    if not valid_tz_name(name):
        return None
    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - unknown name, no database on this system, an unreadable file: the next source is used
        return None


def _fixed(minutes: int) -> Zone:
    sign = "+" if minutes >= 0 else "-"
    hh, mm = divmod(abs(minutes), 60)
    return Zone(f"UTC{sign}{hh:02d}:{mm:02d}", _dt.timezone(_dt.timedelta(minutes=minutes)))


def resolve(tz: Optional[str] = None, offset_minutes: Optional[int] = None) -> Zone:
    """The person's zone from what their browser said (see the module docstring for the order)."""
    if tz:
        z = _load(tz) if isinstance(tz, str) else None
        if z is not None:
            return Zone(tz, z)
    if valid_offset(offset_minutes):
        return _fixed(int(offset_minutes))      # type: ignore[arg-type]
    return Zone(LOCAL, None)


def zone_from_label(label: Optional[str]) -> Zone:
    """The zone a stored ``label`` names; the process's local zone for none, ``"local"`` or a label that no longer loads."""
    if not label or label == LOCAL or not isinstance(label, str):
        return Zone(LOCAL, None)
    m = _OFFSET_LABEL.match(label)
    if m:
        minutes = (int(m.group(2)) * 60 + int(m.group(3))) * (1 if m.group(1) == "+" else -1)
        return _fixed(minutes) if valid_offset(minutes) else Zone(LOCAL, None)
    z = _load(label)
    return Zone(label, z) if z is not None else Zone(LOCAL, None)
