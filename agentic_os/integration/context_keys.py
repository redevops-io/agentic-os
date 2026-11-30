"""The user-context keys the business workflows read, declared through the existing ``ContextSupport`` / ``ContextKey`` mechanism.

Base. ``agentic_os.user_context`` (the persistent-context module) is on ``release/0.6.0`` and not yet on ``main``. Nothing in this module
imports it at load time: ``context_supports()`` and the validators import it lazily, so the integration package keeps importing on a tree
without it, and the declarations come to life the moment the module is present (the same registration API: a capability carries a
``ContextSupport``, ``CapabilityRegistry.context_supports()`` hands it to the resolver and the context screen).

What is declared, and who reads it. A key is declared only where a handler in :mod:`agentic_os.integration.proposals` reads it, so a key
never promises an effect it does not have:

=========================  ===========  ====================================================  ============================
key                        role         meaning                                               read by
=========================  ===========  ====================================================  ============================
``business.hours``         constraint   when the business works (days, hours, time zone)      outreach timing, scheduling
``comms.quiet_hours``      constraint   when not to send (a window, a time zone)              outreach timing
``comms.max_per_week``     constraint   most messages one person gets in a week (smaller wins)  outreach
``approve.over``           constraint   amount above which the person approves (smaller wins)  outreach, quote follow-up
``comms.channel_order``    preference   which channel to try first                             outreach
``comms.tone``/``language`` preference  how a draft reads                                       outreach drafts
``comms.objective``        objective    what the messages are for                              shown as the reason; decides nothing
``scheduling.slot_minutes`` preference  length of an appointment slot                           scheduling
``scheduling.buffer``      preference   minutes kept free around a booking                      scheduling
``qualify.criteria``       convention   named criteria with a threshold and a weight            lead qualification
``escalate.rules``         convention   when X, hand it to Y on channel Z                       support, qualification
``terms.*`` (glossary)     term         the business's own words                               drafts
=========================  ===========  ====================================================  ============================

and three **facts** (live values the application supplies; no entry can set one, an entry that disagrees with the evidence loses and is
reported): ``comms.sent_last_7d`` (what the outbox says was sent to this person), ``proposal.amount`` (the amount on the record) and
``customer.timezone`` (from the contact record).

Precedence (corrected, 2026-11-30). Factual **evidence outranks factual assertions** (an entry that claims a fact the application
contradicts loses and is shown as a discrepancy), but **evidence never overrides a person's own objectives or constraints**: a constraint is
applied *to* the evidence value, it is not weighed against it. Consent, provider policy and authorization are not context at all: they are
records and rules enforced independently at approval and at send, and no key here reaches them. The reserved roots in ``user_context`` keep
those words out of what a person can save (``REQUIRED_RESERVED_ROOTS`` lists the roots this feature needs reserved).
"""
from __future__ import annotations

import re
from typing import Any, Dict, Tuple

from .reserved import INTEGRATION_RESERVED_ROOTS, assert_all_not_reserved

#: capability ids (domain.name; the domain is one of the commercial-lifecycle families)
CAP_COMMS = "operations.customer_comms"
CAP_SCHEDULING = "operations.scheduling"
CAP_QUALIFY = "acquisition.lead_qualification"
CAP_SUPPORT = "operations.support_escalation"
CAPABILITY_IDS = (CAP_COMMS, CAP_SCHEDULING, CAP_QUALIFY, CAP_SUPPORT)

#: roots that carry consent, provider policy or authorization and so must never be savable as user context
REQUIRED_RESERVED_ROOTS = INTEGRATION_RESERVED_ROOTS      # one list, kept in reserved.py

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_LANG = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2}$")
OPS = (">=", ">", "<=", "<", "==", "!=", "in", "contains")


def _err(code: str, message: str) -> Exception:
    try:
        from agentic_os.user_context.model import ContextError   # noqa: PLC0415
        return ContextError(code, message)
    except ImportError:                                         # the user-context module is not on this tree: a plain refusal
        return ValueError(f"{code}: {message}")


def _zone_ok(name: Any) -> bool:
    try:
        from zoneinfo import ZoneInfo   # noqa: PLC0415
        ZoneInfo(str(name))
        return True
    except Exception:  # noqa: BLE001
        return False


def normalize_hours(v: Any) -> Dict[str, Any]:
    """``{"timezone": "Europe/Berlin", "days": {"mon": [["09:00", "17:00"]], ...}}``; the shorthand ``{"timezone", "days": ["mon", ...], "open", "close"}`` is expanded."""
    if not isinstance(v, dict) or not _zone_ok(v.get("timezone")):
        raise _err("bad_hours", "Business hours name a time zone (such as Europe/Berlin) and the days and hours you are open.")
    days = v.get("days")
    out: Dict[str, Any] = {}
    if isinstance(days, list) and "open" in v and "close" in v:
        days = {d: [[v["open"], v["close"]]] for d in days}
    if not isinstance(days, dict) or not days:
        raise _err("bad_hours", "Name the days you are open (mon..sun) with the hours.")
    for d, ranges in days.items():
        if d not in DAYS or not isinstance(ranges, list) or not ranges or len(ranges) > 4:
            raise _err("bad_hours", "Days are mon, tue, wed, thu, fri, sat or sun, each with one to four ranges.")
        norm = []
        for r in ranges:
            if not (isinstance(r, (list, tuple)) and len(r) == 2 and all(isinstance(x, str) and _HHMM.match(x) for x in r) and r[0] < r[1]):
                raise _err("bad_hours", "A range is [\"09:00\", \"17:00\"] (opening before closing, within one day).")
            norm.append([r[0], r[1]])
        out[d] = sorted(norm)
    return {"timezone": str(v["timezone"]), "days": out}


def normalize_quiet_hours(v: Any) -> Dict[str, str]:
    """``{"start": "21:00", "end": "08:00", "timezone": "Europe/Berlin" | "recipient"}``; the window may wrap midnight."""
    if not isinstance(v, dict) or not all(isinstance(v.get(k), str) and _HHMM.match(v[k]) for k in ("start", "end")) or v["start"] == v["end"]:
        raise _err("bad_quiet_hours", "Quiet hours have a start and an end, such as 21:00 and 08:00.")
    tz = v.get("timezone")
    if tz != "recipient" and not _zone_ok(tz):
        raise _err("bad_quiet_hours", "Name a time zone (such as Europe/Berlin), or 'recipient' for the person's own.")
    return {"start": v["start"], "end": v["end"], "timezone": str(tz)}


def _condition(c: Any, what: str) -> Dict[str, Any]:
    if not isinstance(c, dict) or set(c) != {"field", "op", "value"} or not re.match(r"^[a-z][a-z0-9_.]{0,39}$", str(c.get("field", ""))) or c["op"] not in OPS \
            or not isinstance(c["value"], (str, int, float, bool, list)):
        raise _err(f"bad_{what}", f"A condition is {{field, op, value}} with an operator from {', '.join(OPS)}.")
    return {"field": c["field"], "op": c["op"], "value": c["value"]}


def validate_criterion(v: Any) -> Dict[str, Any]:
    """One qualification criterion: ``{id, label, when: {field, op, value}, weight: 1..100, required: bool}``."""
    if not isinstance(v, dict) or not re.match(r"^[a-z][a-z0-9_-]{0,39}$", str(v.get("id", ""))) or not (1 <= int(v.get("weight", 0) or 0) <= 100):
        raise _err("bad_criterion", "A criterion has an id, a weight from 1 to 100 and a condition.")
    label = str(v.get("label", ""))
    if len(label) > 80:
        raise _err("bad_criterion", "A label is 80 characters at most.")
    return {"id": v["id"], "label": label, "when": _condition(v.get("when"), "criterion"), "weight": int(v["weight"]), "required": bool(v.get("required", False))}


def validate_escalation(v: Any) -> Dict[str, Any]:
    """One escalation rule: ``{id, when: {field, op, value}, then: {owner, channel}}``."""
    if not isinstance(v, dict) or not re.match(r"^[a-z][a-z0-9_-]{0,39}$", str(v.get("id", ""))):
        raise _err("bad_rule", "A rule has an id, a trigger and who to hand it to.")
    then = v.get("then")
    if not isinstance(then, dict) or set(then) != {"owner", "channel"} or not all(isinstance(then[k], str) and 0 < len(then[k]) <= 60 for k in then):
        raise _err("bad_rule", "Say who to hand it to and on which channel: {owner, channel}.")
    return {"id": v["id"], "when": _condition(v.get("when"), "rule"), "then": {"owner": then["owner"], "channel": then["channel"]}}


def _tone(v: Any) -> str:
    if not isinstance(v, str) or not 0 < len(v.strip()) <= 60:
        raise _err("bad_tone", "A tone is a few words (60 characters at most).")
    return v.strip()


def _language(v: Any) -> str:
    if not isinstance(v, str) or not _LANG.match(v):
        raise _err("bad_language", "A language is a code such as en, de or pt-BR.")
    return v


def declared_keys() -> Dict[str, Any]:
    """Every key this feature declares, by name. Imports the user-context module (``ImportError`` when the tree does not have it)."""
    from agentic_os.user_context.declaration import ContextKey   # noqa: PLC0415
    k = ContextKey
    keys = (
        k("business.hours", "constraint", "object", "When your business works: the days and hours, in your time zone.", scopes=("global", "app", "workflow"),
          validate=normalize_hours, effect="Messages and bookings are proposed only inside these hours."),
        k("comms.quiet_hours", "constraint", "object", "When not to send anything (a window; it may wrap midnight).", validate=normalize_quiet_hours,
          effect="Nothing is proposed for a send time inside the window."),
        k("comms.max_per_week", "constraint", "integer", "The most messages one person gets from you in a week.", restrictive="min", minimum=0, maximum=100,
          effect="No further message is proposed to someone who already received this many in the last 7 days (the stricter value wins)."),
        k("approve.over", "constraint", "number", "An amount above which you approve each step yourself.", restrictive="min", minimum=0,
          effect="Marks the proposal 'needs your approval' and keeps it out of any standing authorization. It can only add care."),
        k("comms.channel_order", "preference", "string_list", "Which channel to try first, then next.", scopes=("global", "app", "workflow"),
          effect="Picks the first listed channel the person has agreed to and the provider allows."),
        k("comms.objective", "objective", "string", "What you are trying to achieve with your messages.", effect="Shown as the reason beside a proposal; it never decides one."),
        k("comms.tone", "preference", "string", "How your messages should read.", validate=_tone, effect="Passed to the draft as its tone."),
        k("comms.language", "preference", "string", "The language your messages are written in.", validate=_language, effect="Passed to the draft as its language."),
        k("scheduling.slot_minutes", "preference", "integer", "How long an appointment slot is, in minutes.", minimum=5, maximum=480, default=30,
          effect="Sets the length of the proposed slots."),
        k("scheduling.buffer", "preference", "integer", "Minutes kept free around each booking.", minimum=0, maximum=240, default=0,
          effect="Keeps this much space before and after other bookings."),
        k("qualify.criteria", "convention", "object", "A named criterion for a good lead, with a threshold and a weight.", validate=validate_criterion,
          effect="Each criterion is checked against the lead and cited in the result."),
        k("escalate.rules", "convention", "object", "When something happens, hand it to a person on a channel.", validate=validate_escalation,
          effect="A matching rule names who to hand the case to and where."),
        k("comms.sent_last_7d", "fact", "number", "Messages sent to this person in the last 7 days (read from the outbox).", effect="Evidence: your own entries cannot change it."),
        k("proposal.amount", "fact", "number", "The amount on the record (read from the application).", effect="Evidence: your own entries cannot change it."),
        k("customer.timezone", "fact", "string", "The person's time zone (read from the contact record).", effect="Evidence: your own entries cannot change it."),
    )
    return {x.key: x for x in keys}


_SUPPORT_KEYS: Dict[str, Tuple[str, ...]] = {
    CAP_COMMS: ("business.hours", "comms.quiet_hours", "comms.max_per_week", "approve.over", "comms.channel_order", "comms.tone", "comms.language",
                "comms.objective", "comms.sent_last_7d", "proposal.amount", "customer.timezone"),
    CAP_SCHEDULING: ("business.hours", "scheduling.slot_minutes", "scheduling.buffer"),
    CAP_QUALIFY: ("qualify.criteria", "escalate.rules"),
    CAP_SUPPORT: ("escalate.rules", "comms.tone", "comms.language"),
}
assert_all_not_reserved(k for names in _SUPPORT_KEYS.values() for k in names)      # at import, with or without user_context
_TITLES = {
    CAP_COMMS: ("Messages to your customers", "When, how often and on which channel your messages are proposed, and how they read. Whether a message may be sent at all is decided "
                                               "separately, from the person's consent, the provider's rules and your approval."),
    CAP_SCHEDULING: ("Appointments", "When appointment slots are proposed and how long they are."),
    CAP_QUALIFY: ("Lead qualification", "What makes a lead a good one for you, and who to hand it to."),
    CAP_SUPPORT: ("Support hand-offs", "When a support case goes to a person, and how replies read."),
}


def context_supports() -> Tuple[Any, ...]:
    """One ``ContextSupport`` per capability (``agentic_os.user_context``). A capability attaches it as ``context_support=`` and the resolver reads
    only these keys. The glossary (``terms``) is on for the capabilities that draft text."""
    from agentic_os.user_context.declaration import ContextSupport   # noqa: PLC0415
    keys = declared_keys()
    return tuple(ContextSupport(cid, keys=tuple(keys[n] for n in names), terms=cid in (CAP_COMMS, CAP_SUPPORT, CAP_SCHEDULING), title=_TITLES[cid][0],
                                summary=_TITLES[cid][1]) for cid, names in _SUPPORT_KEYS.items())


def support(capability_id: str) -> Any:
    return next(s for s in context_supports() if s.capability_id == capability_id)


def descriptors() -> Tuple[Any, ...]:
    """``SidekickCapability`` descriptors that carry the supports (metadata only; the handlers are in ``proposals``). Needs the sidekick registry."""
    from agentic_os.sidekick.capability import CapabilityDomain, Maturity, SidekickCapability   # noqa: PLC0415
    meta = {CAP_COMMS: (CapabilityDomain.OPERATIONS, "propose_outreach"), CAP_SCHEDULING: (CapabilityDomain.OPERATIONS, "propose_slots"),
            CAP_QUALIFY: (CapabilityDomain.ACQUISITION, "score_lead"), CAP_SUPPORT: (CapabilityDomain.OPERATIONS, "route_escalation")}
    return tuple(SidekickCapability(
        capability_id=s.capability_id, domain=meta[s.capability_id][0], summary=s.summary, maturity=Maturity.L1_INTERNAL, status="PARTIAL",
        code_ref=f"agentic_os/integration/proposals.py:{meta[s.capability_id][1]}", context_support=s,
        authority_requirements=("person.applies_each_step",)) for s in context_supports())


def register_all(registry: Any, *, replace: bool = False) -> Tuple[Any, ...]:
    """Register the descriptors in a ``CapabilityRegistry`` (not done at import: a deployment opts in)."""
    ds = descriptors()
    for d in ds:
        assert_all_not_reserved(k.key for k in d.context_support.keys)
    return tuple(registry.register(d, replace=replace) for d in ds)


def missing_reserved_roots() -> frozenset:
    """Roots in :data:`REQUIRED_RESERVED_ROOTS` that the user-context module does not yet refuse. Empty when the tree is ready."""
    from agentic_os.user_context.model import RESERVED_ROOTS   # noqa: PLC0415
    return REQUIRED_RESERVED_ROOTS - set(RESERVED_ROOTS)
