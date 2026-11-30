"""Slot proposals and reminder times that are right about time zones (workflow W4). Pure functions; no I/O, no provider names.

``proposals.propose_slots`` (kept as it was) proposes slots in the business's own hours; this module adds what an appointment with a person somewhere else needs:

* slots are generated from the **local wall-clock opening hours of the business** (``business.hours``, in its own zone) and every candidate is checked as a real
  instant, so a day with a daylight-saving change, a time that does not exist (spring forward) or one that happens twice (fall back) can never produce a slot
  outside the hours; nothing is computed by adding 24 hours to a local time;
* each **attendee's own zone** is applied: a slot must start and end inside that person's reasonable hours (default 08:00 to 20:00 local), and is shown in
  their local time, so two people in two zones are each told the time on their own clock; when no slot suits every attendee the answer is *blocked* with the zone
  that rules it out, never a slot at an hour somebody would not take a call;
* the person's ``scheduling.slot_minutes`` and ``scheduling.buffer`` (read through the resolution, as everywhere) shape the slots; busy time is kept clear on both
  sides by the buffer; a notice period keeps the first slot from being in the next few minutes;
* a **reminder** is planned at a target time before the appointment and moved *earlier*, never later, out of the person's quiet hours (in their own zone when the
  quiet window says ``recipient``); a reminder that cannot be sent in time is skipped with the reason, not sent late or at night.

Like every proposal in ``proposals.py`` these only shape what is proposed: consent, provider policy and authorization are checked separately, at approval and at
the moment of sending, and take no input from here.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .context_keys import DAYS
from .proposals import AUTHORITY_NOTE, READS, _read, _zone, in_business_hours, in_quiet_hours, provenance
from .context_keys import normalize_hours, normalize_quiet_hours

DEFAULT_ATTENDEE_HOURS = ("08:00", "20:00")


def _local_epoch(zone: Any, day: _dt.date, hhmm: str) -> float:
    h, m = (int(x) for x in hhmm.split(":"))
    return _dt.datetime.combine(day, _dt.time(h, m), tzinfo=zone).timestamp()


def _local(ts: float, zone: str) -> _dt.datetime:
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).astimezone(_zone(zone))


def _label(ts: float, zone: str) -> str:
    return _local(ts, zone).strftime("%a %Y-%m-%d %H:%M %Z")


def _within(ts_start: float, ts_end: float, zone: str, window: Tuple[str, str]) -> bool:
    """Does ``[ts_start, ts_end)`` lie inside ``window`` (local ``HH:MM`` start, end) on ONE local day of ``zone``?"""
    a, b = _local(ts_start, zone), _local(ts_end - 1, zone)
    return a.date() == b.date() and window[0] <= a.strftime("%H:%M") and b.strftime("%H:%M") < window[1]


def _clear(t0: float, t1: float, busy: Sequence[Tuple[float, float]], buf: float) -> bool:
    return not any(t0 < b1 + buf and t1 > b0 - buf for b0, b1 in busy)


def propose_slots_tz(resolution: Any, *, now: float, busy: Sequence[Tuple[float, float]], facts: Optional[Mapping[str, Any]] = None,
                     attendees: Sequence[Mapping[str, str]] = (), count: int = 5, days_ahead: int = 14, notice_minutes: int = 60,
                     attendee_hours: Tuple[str, str] = DEFAULT_ATTENDEE_HOURS) -> Dict[str, Any]:
    """Open slots inside the business's hours, ``scheduling.slot_minutes`` long, with ``scheduling.buffer`` kept clear around ``busy``, at reasonable hours for every
    attendee. ``attendees`` are ``{"id", "timezone"}``; with none given the lead's ``customer.timezone`` fact is used when there is one."""
    facts = dict(facts or {})
    v = dict(getattr(resolution, "values", {}) or {})
    hours, bad = _read(normalize_hours, v.get("business.hours"), "business.hours")
    length = int(v.get("scheduling.slot_minutes") or 30) * 60
    buf = int(v.get("scheduling.buffer") or 0) * 60
    people = [dict(a) for a in attendees]
    if not people and facts.get("customer.timezone"):
        people = [{"id": "lead", "timezone": str(facts["customer.timezone"])}]
    out: Dict[str, Any] = {"kind": "slot_proposal", "slots": [], "blocked": [], "warnings": [], "authority": {"decided_here": False, "note": AUTHORITY_NOTE},
                           "slot_minutes": length // 60, "buffer_minutes": buf // 60, "notice_minutes": notice_minutes, "attendee_hours": list(attendee_hours),
                           "attendees": [{"id": a.get("id", ""), "timezone": a.get("timezone", "")} for a in people]}
    for a in people:
        try:
            _zone(a["timezone"])
        except Exception:  # noqa: BLE001
            out["blocked"].append({"code": "invalid_attendee_timezone", "reason": f"{a.get('timezone')!r} is not a time zone name: slots are not guessed"})
    if not people:
        out["warnings"].append({"code": "attendee_timezone_unknown", "reason": "the person's time zone is not known: slots are shown in the business's own time only"})
    if bad:
        out["blocked"].append(bad)
    elif hours is None:
        out["blocked"].append({"code": "business_hours_not_set", "reason": "no business hours are set: slots are not invented"})
    if out["blocked"]:
        out["provenance"] = provenance(resolution, facts=facts, used=list(READS["propose_slots"]))
        return out
    zone = _zone(hours["timezone"])
    earliest = now + notice_minutes * 60
    today = _local(now, hours["timezone"]).date()
    rejected_by: Dict[str, int] = {}
    for d in range(days_ahead + 2):
        day = today + _dt.timedelta(days=d)
        for start_s, end_s in hours["days"].get(DAYS[day.weekday()]) or []:
            t, close = _local_epoch(zone, day, start_s), _local_epoch(zone, day, end_s)
            while t + length <= close and len(out["slots"]) < count:
                cand = t
                t += length
                if cand < earliest or cand > now + days_ahead * 86400:
                    continue
                if not (in_business_hours(cand, hours) and in_business_hours(cand + length - 1, hours)):      # a day with a clock change: judged on the real instants
                    continue
                if not _clear(cand, cand + length, busy, buf):
                    continue
                bad_zone = next((a["timezone"] for a in people if not _within(cand, cand + length, a["timezone"], attendee_hours)), None)
                if bad_zone is not None:
                    rejected_by[bad_zone] = rejected_by.get(bad_zone, 0) + 1
                    continue
                out["slots"].append({"start": cand, "end": cand + length, "start_iso": _dt.datetime.fromtimestamp(cand, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                     "end_iso": _dt.datetime.fromtimestamp(cand + length, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                     "local": _label(cand, hours["timezone"]), "business_zone": hours["timezone"],
                                     "attendees": [{"id": a.get("id", ""), "timezone": a["timezone"], "local": _label(cand, a["timezone"])} for a in people]})
    if not out["slots"]:
        if rejected_by:
            zones = ", ".join(sorted(rejected_by))
            out["blocked"].append({"code": "no_hours_in_common", "reason": f"no slot in the next {days_ahead} days is inside the business's hours and also between "
                                                                            f"{attendee_hours[0]} and {attendee_hours[1]} for {zones}", "zones": sorted(rejected_by)})
        else:
            out["blocked"].append({"code": "no_open_slot", "reason": f"no open slot in the next {days_ahead} days"})
    out["provenance"] = provenance(resolution, facts=facts, used=list(READS["propose_slots"]))
    return out


def reminder_times(starts_at: float, *, now: float, lead_times_h: Sequence[float] = (24.0, 1.0), quiet: Optional[Mapping[str, str]] = None,
                   recipient_zone: str = "", min_gap_s: float = 900.0) -> List[Dict[str, Any]]:
    """One entry per planned reminder: ``{"target", "send_at", "status", "reason"}``. A reminder is due ``lead_time`` hours before ``starts_at``; when that falls in quiet
    hours it moves EARLIER, to the end of the last allowed minute before the quiet window began (never later: a reminder after the quiet window would be too close to the
    appointment to be useful, and one at night is not sent). ``status`` is ``planned``, ``immediate`` (its time already passed but the appointment has not: it can go
    now, outside quiet hours) or ``skipped`` with a reason (``past``, ``quiet_hours_all_the_way``, ``recipient_timezone_unknown``, ``too_close_to_the_previous``)."""
    q = quiet
    if q is not None and q["timezone"] == "recipient" and not recipient_zone:
        return [{"target": starts_at - h * 3600, "send_at": None, "status": "skipped", "reason": "recipient_timezone_unknown"} for h in sorted(lead_times_h, reverse=True)]
    plans: List[Dict[str, Any]] = []
    for h in sorted(lead_times_h, reverse=True):                 # the earliest reminder first
        target = starts_at - h * 3600
        if target <= now:
            plans.append({"target": target, "send_at": None, "status": "skipped", "reason": "past"})
            continue
        probe = target
        while probe > now and q is not None and in_quiet_hours(probe, q, recipient_zone=recipient_zone):
            probe -= 300                                         # back in five-minute steps to the last instant outside the quiet window
        if probe <= now:
            plans.append({"target": target, "send_at": None, "status": "skipped", "reason": "quiet_hours_all_the_way"})
        else:
            plans.append({"target": target, "send_at": probe, "status": "planned", "reason": ""})
    passed = [p for p in plans if p["reason"] == "past"]
    if passed and now < starts_at - 300 and (q is None or in_quiet_hours(now, q, recipient_zone=recipient_zone) is False):
        passed[-1].update(send_at=now, status="immediate", reason="its time had already passed")       # only the one closest to the appointment goes now: not a burst
    last: Optional[float] = None
    for p in plans:
        if p["send_at"] is not None and last is not None and p["send_at"] - last < min_gap_s:
            p.update(send_at=None, status="skipped", reason="too_close_to_the_previous")
        if p["send_at"] is not None:
            last = p["send_at"]
    return plans
