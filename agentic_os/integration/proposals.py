"""Proposals shaped by a person's context, deterministically, with the reason for every choice.

These are the handlers that read the keys declared in :mod:`agentic_os.integration.context_keys`. Each takes a *resolution* (what
``agentic_os.user_context.resolve`` returned for the capability: ``values``, ``sources``, ``conventions``, ``applied``, ``skipped``,
``conflicts``, ``discrepancies``, ``terms``, ``objectives``; read here by attribute, so this module needs no import of it) and the
**facts** the application supplies, and returns a proposal. No model is consulted.

Three rules hold in every function here:

1. **Context only shapes what is proposed.** The output says, in ``authority``, that it decides nothing about consent, provider policy
   or authorization: those are checked at approval and again at send by ``OutboundGuard`` and the standing authorizer, which take no
   context input. A proposal can be *more* careful than the platform requires (``requires_person_approval``, ``blocked``); no value in a
   resolution can make it less. ``standing_eligible`` can only be turned off by context, never on.
2. **Evidence outranks assertion, constraints outrank evidence's convenience.** A fact comes from ``facts``; a person's entry that
   contradicts one has already lost in the resolver and is carried in ``provenance.discrepancies``. A constraint (hours, quiet hours, a
   weekly cap, an approval amount) is applied *to* the evidence; evidence never relaxes it. A fact that a constraint needs but the
   application did not supply makes the proposal **blocked** (or marked for approval), never assumed.
3. **Provenance on every proposal**: which entries applied, which values are defaults, which evidence was read, which entries lost and why.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .context_keys import DAYS, normalize_hours, normalize_quiet_hours, validate_criterion, validate_escalation

_STEP_MIN = 5
#: the keys each handler reads (a test holds this against ``context_keys``: a declared key nothing reads would promise an effect it does not have)
READS: Dict[str, Tuple[str, ...]] = {
    "propose_outreach": ("business.hours", "comms.quiet_hours", "comms.max_per_week", "approve.over", "comms.channel_order", "comms.tone", "comms.language",
                         "comms.objective", "comms.sent_last_7d", "proposal.amount", "customer.timezone"),
    "propose_slots": ("business.hours", "scheduling.slot_minutes", "scheduling.buffer"),
    "score_lead": ("qualify.criteria",),
    "route_escalation": ("escalate.rules", "comms.tone", "comms.language"),
}
AUTHORITY_NOTE = ("context shapes what is proposed; consent, provider policy and standing authorization are checked separately at approval and at send, "
                  "and nothing in a person's context reaches them")


def _zone(name: str):
    from zoneinfo import ZoneInfo   # noqa: PLC0415
    return ZoneInfo(name)


def _read(fn, raw: Any, name: str) -> Tuple[Any, Optional[Dict[str, str]]]:
    """A structured value as the handler uses it, re-checked on read (an entry from a hand-edited file or an older version may not have been normalised on save).
    A value that cannot be used is a ``blocked`` reason, never silently dropped: ignoring a constraint would loosen it."""
    if raw is None:
        return None, None
    try:
        return fn(raw), None
    except Exception as e:  # noqa: BLE001
        return None, {"code": "invalid_constraint", "reason": f"{name} is not usable ({str(e)[:100]}): the proposal waits until you fix it"}


def provenance(resolution: Any, *, facts: Mapping[str, Any], used: Iterable[str]) -> Dict[str, Any]:
    """Where each value in force came from: the entries that applied, the defaults, the evidence read, and what lost."""
    used = list(used)
    sources = dict(getattr(resolution, "sources", {}) or {})
    values = dict(getattr(resolution, "values", {}) or {})
    applied = [a for a in (getattr(resolution, "applied", []) or []) if a.get("key") in used or a.get("kind") == "term"]
    return {
        "capability_id": getattr(resolution, "capability_id", ""),
        "values": {k: values[k] for k in used if k in values},
        "entries": [{"entry_id": a["entry_id"], "key": a["key"], "kind": a["kind"], "level": a.get("level"), "ref": a.get("ref") or None,
                     "value": a.get("value"), "effect": a.get("effect", "")} for a in applied],
        "defaults": sorted(k for k in used if sources.get(k) == "default"),
        "evidence": {k: facts[k] for k in sorted(facts) if k in used or k in ("comms.sent_last_7d", "proposal.amount", "customer.timezone")},
        "discrepancies": list(getattr(resolution, "discrepancies", []) or []),
        "conflicts": [c for c in (getattr(resolution, "conflicts", []) or []) if c.get("key") in used],
        "skipped": [s for s in (getattr(resolution, "skipped", []) or []) if s.get("key") in used],
        "objectives": list(getattr(resolution, "objectives", []) or []),
        "terms": dict(getattr(resolution, "terms", {}) or {}),
    }


# ── hours ────────────────────────────────────────────────────────────────────────────────────────────
def _hhmm(ts: _dt.datetime) -> str:
    return ts.strftime("%H:%M")


def in_business_hours(at: float, hours: Mapping[str, Any]) -> bool:
    local = _dt.datetime.fromtimestamp(at, _dt.timezone.utc).astimezone(_zone(hours["timezone"]))
    t = _hhmm(local)
    return any(a <= t < b for a, b in (hours["days"].get(DAYS[local.weekday()]) or []))


def in_quiet_hours(at: float, quiet: Mapping[str, str], *, recipient_zone: str = "") -> Optional[bool]:
    """Whether ``at`` is inside the quiet window. ``None`` when the window is in the recipient's own time zone and that zone is not known."""
    name = recipient_zone if quiet["timezone"] == "recipient" else quiet["timezone"]
    if not name:
        return None
    t = _hhmm(_dt.datetime.fromtimestamp(at, _dt.timezone.utc).astimezone(_zone(name)))
    s, e = quiet["start"], quiet["end"]
    return (s <= t < e) if s < e else (t >= s or t < e)


def earliest_send_time(now: float, *, hours: Optional[Mapping[str, Any]], quiet: Optional[Mapping[str, str]], recipient_zone: str = "",
                       horizon_days: int = 8) -> Tuple[Optional[float], str]:
    """The first instant at or after ``now`` that is inside business hours (when set) and outside quiet hours (when set). ``(None, reason)`` when none."""
    if quiet and quiet["timezone"] == "recipient" and not recipient_zone:
        return None, "recipient_timezone_unknown"
    if (hours is None or in_business_hours(now, hours)) and (quiet is None or in_quiet_hours(now, quiet, recipient_zone=recipient_zone) is False):
        return now, ""                                             # now is already allowed: nothing is held back to the next five-minute mark
    t = now - (now % (_STEP_MIN * 60)) + (0 if now % (_STEP_MIN * 60) == 0 else _STEP_MIN * 60)
    for _ in range(horizon_days * 24 * 60 // _STEP_MIN):
        if (hours is None or in_business_hours(t, hours)) and (quiet is None or in_quiet_hours(t, quiet, recipient_zone=recipient_zone) is False):
            return t, ""
        t += _STEP_MIN * 60
    return None, "no_allowed_time_within_the_horizon"


# ── outreach ─────────────────────────────────────────────────────────────────────────────────────────
def propose_outreach(resolution: Any, *, now: float, facts: Mapping[str, Any], channels_available: Sequence[str]) -> Dict[str, Any]:
    """When, on which channel and how a message to one person should be proposed.

    ``channels_available`` are the channels that person has agreed to (consent) and the provider allows: the caller computed that from the
    consent store and the provider policy. Context can only choose among them; it cannot add one."""
    v = dict(getattr(resolution, "values", {}) or {})
    used = list(READS["propose_outreach"])
    blocked: List[Dict[str, str]] = []

    order = [c for c in (v.get("comms.channel_order") or []) if c in channels_available]
    rest = [c for c in channels_available if c not in order]
    channel = (order + rest)[0] if (order or rest) else None
    if channel is None:
        blocked.append({"code": "no_channel", "reason": "no channel the person agreed to and the provider allows"})

    cap = v.get("comms.max_per_week")
    sent = facts.get("comms.sent_last_7d")
    if cap is not None:
        if sent is None:
            blocked.append({"code": "recent_contacts_unknown", "reason": "a weekly cap is set and the application did not report how many were sent: not assumed"})
        elif sent >= cap:
            blocked.append({"code": "weekly_cap_reached", "reason": f"{sent:g} sent in the last 7 days, the limit is {cap}"})

    send_at, why = None, ""
    hours, e1 = _read(normalize_hours, v.get("business.hours"), "business.hours")
    quiet, e2 = _read(normalize_quiet_hours, v.get("comms.quiet_hours"), "comms.quiet_hours")
    blocked += [e for e in (e1, e2) if e]
    if channel is not None and not (e1 or e2):
        send_at, why = earliest_send_time(now, hours=hours, quiet=quiet, recipient_zone=str(facts.get("customer.timezone") or ""))
        if send_at is None:
            blocked.append({"code": why, "reason": "no send time satisfies the hours and quiet hours"})

    over, amount = v.get("approve.over"), facts.get("proposal.amount")
    needs_person = False
    approval_reason = ""
    if over is not None:
        if amount is None:
            needs_person, approval_reason = True, "an approval amount is set and the record's amount is not known: you approve"
        elif amount > over:
            needs_person, approval_reason = True, f"the amount {amount:g} is over your approval amount {over:g}"

    return {
        "kind": "outreach_proposal", "channel": channel, "send_not_before": send_at,
        "send_not_before_iso": _dt.datetime.fromtimestamp(send_at, _dt.timezone.utc).isoformat() if send_at is not None else None,
        "blocked": blocked, "proposable": not blocked,
        "requires_person_approval": needs_person, "approval_reason": approval_reason,
        "reason": (v.get("comms.objective") or "") or None,                         # the person's objective, shown; it decides nothing
        "standing_eligible": not needs_person and not blocked,                    # context can only switch this OFF
        "draft": {"tone": v.get("comms.tone"), "language": v.get("comms.language"), "terms": dict(getattr(resolution, "terms", {}) or {})},
        "authority": {"decided_here": False, "note": AUTHORITY_NOTE},
        "provenance": provenance(resolution, facts=facts, used=used),
    }


# ── scheduling ───────────────────────────────────────────────────────────────────────────────────────
def propose_slots(resolution: Any, *, now: float, busy: Sequence[Tuple[float, float]], facts: Mapping[str, Any] = {}, count: int = 5,
                  days_ahead: int = 14) -> Dict[str, Any]:
    """Open slots inside business hours, ``scheduling.slot_minutes`` long, with ``scheduling.buffer`` minutes kept clear around every booking in ``busy``."""
    v = dict(getattr(resolution, "values", {}) or {})
    hours, bad_hours = _read(normalize_hours, v.get("business.hours"), "business.hours")
    length = int(v.get("scheduling.slot_minutes") or 30) * 60
    buf = int(v.get("scheduling.buffer") or 0) * 60
    used = list(READS["propose_slots"])
    out: Dict[str, Any] = {"kind": "slot_proposal", "slots": [], "blocked": [], "authority": {"decided_here": False, "note": AUTHORITY_NOTE},
                           "slot_minutes": length // 60, "buffer_minutes": buf // 60}
    if bad_hours:
        out["blocked"].append(bad_hours)
    elif hours is None:
        out["blocked"].append({"code": "business_hours_not_set", "reason": "no business hours are set: slots are not invented"})
    else:
        zone = _zone(hours["timezone"])
        t = now - (now % length) + (0 if now % length == 0 else length)
        end = now + days_ahead * 86400
        while t < end and len(out["slots"]) < count:
            if in_business_hours(t, hours) and in_business_hours(t + length - 1, hours) \
                    and not any(t < b1 + buf and t + length > b0 - buf for b0, b1 in busy):
                out["slots"].append({"start": t, "end": t + length, "start_iso": _dt.datetime.fromtimestamp(t, _dt.timezone.utc).isoformat(),
                                     "local": _dt.datetime.fromtimestamp(t, _dt.timezone.utc).astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")})
            t += length
        if not out["slots"]:
            out["blocked"].append({"code": "no_open_slot", "reason": f"no open slot in the next {days_ahead} days"})
    out["provenance"] = provenance(resolution, facts=facts, used=used)
    return out


# ── conditions: qualification and escalation ─────────────────────────────────────────────────────────
def _holds(cond: Mapping[str, Any], fields: Mapping[str, Any]) -> Optional[bool]:
    """``True`` / ``False``, or ``None`` when the field is not there (unknown is never read as met)."""
    if cond["field"] not in fields or fields[cond["field"]] is None:
        return None
    a, b, op = fields[cond["field"]], cond["value"], cond["op"]
    try:
        if op == "in":
            return a in b if isinstance(b, list) else None
        if op == "contains":
            return b in a
        return {">=": lambda: a >= b, ">": lambda: a > b, "<=": lambda: a <= b, "<": lambda: a < b, "==": lambda: a == b, "!=": lambda: a != b}[op]()
    except TypeError:
        return None


def _conventions(resolution: Any, key: str) -> List[Mapping[str, Any]]:
    """The convention entries in force for one key, in the resolver's order. (``conventions`` mixes every convention key of a capability; ``applied`` says which is which.)"""
    key_of = {a["entry_id"]: a.get("key") for a in (getattr(resolution, "applied", []) or [])}
    return [c for c in (getattr(resolution, "conventions", []) or []) if key_of.get(c["entry_id"]) == key]


def score_lead(resolution: Any, lead: Mapping[str, Any]) -> Dict[str, Any]:
    """Check a lead against the person's criteria. Every criterion that was checked is cited by its entry id. A criterion whose field the lead does not
    carry is *unknown*, never met; a required criterion that is not met or unknown stops the lead from being called qualified."""
    convs = _conventions(resolution, "qualify.criteria")
    met, unmet, unknown, cites = [], [], [], []
    total = got = 0
    required_open = []
    invalid = []
    for c in convs:
        crit, bad = _read(validate_criterion, c["value"], f"criterion {c['entry_id']}")
        if bad:
            invalid.append({"entry_id": c["entry_id"], **bad})
            continue
        row = {"entry_id": c["entry_id"], "criterion": crit["id"], "label": crit.get("label", ""), "weight": crit["weight"], "required": crit["required"]}
        res = _holds(crit["when"], lead)
        total += crit["weight"]
        cites.append(c["entry_id"])
        if res is True:
            got += crit["weight"]
            met.append(row)
        elif res is False:
            unmet.append(row)
        else:
            unknown.append(row)
        if crit["required"] and res is not True:
            required_open.append(row)
    return {"kind": "lead_qualification", "invalid_entries": invalid,
            "status": ("needs_attention" if invalid else "no_criteria" if not convs else ("not_qualified" if required_open else "qualified_on_required")),
            "score": got, "max_score": total, "met": met, "unmet": unmet, "unknown": unknown, "required_not_met": required_open,
            "criteria_cited": cites, "authority": {"decided_here": False, "note": AUTHORITY_NOTE},
            "provenance": provenance(resolution, facts={}, used=READS["score_lead"])}


def route_escalation(resolution: Any, event: Mapping[str, Any]) -> Dict[str, Any]:
    """Which of the person's escalation rules match ``event``, in the resolver's order (most specific first); each names who and where."""
    routes, invalid = [], []
    for c in _conventions(resolution, "escalate.rules"):
        rule, bad = _read(validate_escalation, c["value"], f"rule {c['entry_id']}")
        if bad:
            invalid.append({"entry_id": c["entry_id"], **bad})
            continue
        if _holds(rule["when"], event) is True:
            routes.append({"entry_id": c["entry_id"], "rule": rule["id"], "owner": rule["then"]["owner"], "channel": rule["then"]["channel"]})
    return {"kind": "escalation", "routes": routes, "escalate": bool(routes), "invalid_entries": invalid, "needs_review": bool(invalid), "authority": {"decided_here": False, "note": AUTHORITY_NOTE},
            "provenance": provenance(resolution, facts={}, used=READS["route_escalation"])}
