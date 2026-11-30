"""Integration phase I-3: the context keys the business workflows read, and the proposals they shape.

The proposal handlers are pure functions of a *resolution* and are tested here with a small stand-in for it, so these tests run on a tree without
``agentic_os.user_context`` (it is on ``release/0.6.0``, not yet on ``main``). The real resolver is exercised in ``test_integration_context_resolver.py``,
which skips where the module is absent (see ``docs/integrations/AUTHORIZATION.md``, "Bases").

FIXTURE-TESTED. Nothing is sent; times are fixed; people are synthetic.
"""
from __future__ import annotations

import inspect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

import pytest

from agentic_os.integration import context_keys as ck
from agentic_os.integration import proposals as pr
from agentic_os.integration.outbox import FAILED, SENT

NOW = 1_800_000_000.0                       # 2027-01-15T08:00:00Z, a Friday
HOURS = {"timezone": "UTC", "days": {d: [["09:00", "17:00"]] for d in ("mon", "tue", "wed", "thu", "fri")}}
ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Res:
    """What ``user_context.resolve`` returns, as far as the handlers read it."""
    values: Dict[str, Any] = field(default_factory=dict)
    sources: Dict[str, str] = field(default_factory=dict)
    conventions: List[dict] = field(default_factory=list)
    applied: List[dict] = field(default_factory=list)
    skipped: List[dict] = field(default_factory=list)
    conflicts: List[dict] = field(default_factory=list)
    discrepancies: List[dict] = field(default_factory=list)
    terms: Dict[str, str] = field(default_factory=dict)
    objectives: List[dict] = field(default_factory=list)
    capability_id: str = "operations.customer_comms"


def res(values=None, **kw):
    values = dict(values or {})
    applied = [{"entry_id": f"uc_{k.replace('.', '_')}", "key": k, "kind": "rule", "level": "global", "ref": "", "value": v, "effect": "x"} for k, v in values.items()]
    sources = {k: f"uc_{k.replace('.', '_')}" for k in values}
    return Res(values=values, sources=sources, applied=applied, **kw)


def conv(key, entries):
    applied = [{"entry_id": eid, "key": key, "kind": "convention", "level": "global", "ref": "", "value": v, "effect": "x"} for eid, v in entries]
    return applied, [{"entry_id": eid, "value": v, "level": "global", "ref": ""} for eid, v in entries]


# ═══ hours ═══════════════════════════════════════════════════════════════════════════════════════════
def test_business_hours_shorthand_is_expanded_and_bad_values_are_refused():
    n = ck.normalize_hours({"timezone": "UTC", "days": ["mon", "fri"], "open": "09:00", "close": "17:00"})
    assert n == {"timezone": "UTC", "days": {"mon": [["09:00", "17:00"]], "fri": [["09:00", "17:00"]]}}
    for bad in ({}, {"timezone": "Nowhere/Land", "days": {"mon": [["09:00", "17:00"]]}}, {"timezone": "UTC", "days": {"funday": [["09:00", "17:00"]]}},
                {"timezone": "UTC", "days": {"mon": [["17:00", "09:00"]]}}, {"timezone": "UTC", "days": {}}, "9 to 5"):
        with pytest.raises(Exception, match="hours|Business hours|range|Name the days|Days are"):
            ck.normalize_hours(bad)
    assert ck.normalize_quiet_hours({"start": "21:00", "end": "08:00", "timezone": "recipient"})["timezone"] == "recipient"
    with pytest.raises(Exception):
        ck.normalize_quiet_hours({"start": "21:00", "end": "21:00", "timezone": "UTC"})


def test_the_earliest_send_time_respects_hours_and_quiet_hours_and_never_assumes_a_zone():
    t, why = pr.earliest_send_time(NOW - 3600, hours=HOURS, quiet=None)                         # 07:00 Friday: opens at 09:00
    assert why == "" and t == NOW + 3600
    quiet = {"start": "09:00", "end": "10:00", "timezone": "UTC"}
    t, _ = pr.earliest_send_time(NOW, hours=HOURS, quiet=quiet)
    assert t == NOW + 2 * 3600                                                                   # 10:00: inside hours, outside quiet
    sat = NOW + 24 * 3600
    t, _ = pr.earliest_send_time(sat, hours=HOURS, quiet=None)
    assert t == NOW + 3 * 24 * 3600 + 3600                                                       # Monday 09:00
    assert pr.earliest_send_time(NOW, hours=None, quiet=None)[0] == NOW                         # nothing set: now
    assert pr.earliest_send_time(NOW, hours=None, quiet={"start": "21:00", "end": "08:00", "timezone": "recipient"}) == (None, "recipient_timezone_unknown")
    t, _ = pr.earliest_send_time(NOW, hours=None, quiet={"start": "07:00", "end": "09:00", "timezone": "recipient"}, recipient_zone="America/New_York")
    assert t == NOW                                                                              # 08:00 UTC is 03:00 in New York: outside 07:00-09:00 there
    t, _ = pr.earliest_send_time(NOW, hours=None, quiet={"start": "02:00", "end": "04:00", "timezone": "recipient"}, recipient_zone="America/New_York")
    assert t == NOW + 3600                                                                       # 03:00 local is quiet until 04:00 local (09:00 UTC)


# ═══ outreach ════════════════════════════════════════════════════════════════════════════════════════
def test_an_outreach_proposal_picks_a_channel_from_those_allowed_and_cites_what_shaped_it():
    r = res({"comms.channel_order": ["sms", "whatsapp", "email"], "comms.tone": "warm", "comms.language": "de", "business.hours": HOURS},
            terms={"slot": "appointment"})
    p = pr.propose_outreach(r, now=NOW, facts={}, channels_available=["email", "whatsapp"])
    assert p["channel"] == "whatsapp" and p["proposable"] and p["send_not_before"] == NOW + 3600                      # sms is not available: context cannot add it
    assert p["draft"] == {"tone": "warm", "language": "de", "terms": {"slot": "appointment"}}
    prov = p["provenance"]
    assert {e["key"] for e in prov["entries"]} >= {"comms.channel_order", "comms.tone", "business.hours"} and prov["values"]["comms.language"] == "de"
    assert p["authority"]["decided_here"] is False and "consent" in p["authority"]["note"]
    assert pr.propose_outreach(res(), now=NOW, facts={}, channels_available=["email"])["channel"] == "email"          # no preference: the first allowed
    blocked = pr.propose_outreach(res(), now=NOW, facts={}, channels_available=[])
    assert blocked["proposable"] is False and blocked["blocked"][0]["code"] == "no_channel" and blocked["send_not_before"] is None


def test_the_weekly_cap_is_applied_to_the_evidence_and_an_unknown_count_is_not_assumed():
    r = res({"comms.max_per_week": 3})
    ok = pr.propose_outreach(r, now=NOW, facts={"comms.sent_last_7d": 2}, channels_available=["email"])
    assert ok["proposable"] and ok["standing_eligible"]
    at = pr.propose_outreach(r, now=NOW, facts={"comms.sent_last_7d": 3}, channels_available=["email"])
    assert not at["proposable"] and at["blocked"][0]["code"] == "weekly_cap_reached" and at["standing_eligible"] is False
    unknown = pr.propose_outreach(r, now=NOW, facts={}, channels_available=["email"])
    assert unknown["blocked"][0]["code"] == "recent_contacts_unknown"
    assert pr.propose_outreach(res(), now=NOW, facts={}, channels_available=["email"])["proposable"]                  # no cap set: no evidence needed


def test_an_approval_amount_only_ever_adds_care():
    r = res({"approve.over": 1000})
    under = pr.propose_outreach(r, now=NOW, facts={"proposal.amount": 400}, channels_available=["email"])
    over = pr.propose_outreach(r, now=NOW, facts={"proposal.amount": 5000}, channels_available=["email"])
    unknown = pr.propose_outreach(r, now=NOW, facts={}, channels_available=["email"])
    none = pr.propose_outreach(res(), now=NOW, facts={"proposal.amount": 5000}, channels_available=["email"])
    assert (under["requires_person_approval"], over["requires_person_approval"], unknown["requires_person_approval"]) == (False, True, True)
    assert over["standing_eligible"] is False and "5000" in over["approval_reason"] and unknown["standing_eligible"] is False
    assert none["requires_person_approval"] is False                       # no approval amount set: the platform's own tiers still apply at send, unchanged


def test_an_objective_is_shown_and_never_decides():
    r = res({"comms.max_per_week": 1, "comms.quiet_hours": {"start": "00:00", "end": "23:59", "timezone": "UTC"}, "comms.objective": "reach every customer today"})
    p = pr.propose_outreach(r, now=NOW, facts={"comms.sent_last_7d": 1}, channels_available=["email"])
    assert p["reason"] == "reach every customer today" and p["proposable"] is False and p["standing_eligible"] is False


def test_no_context_value_can_turn_standing_eligibility_on():
    loosest = res({"approve.over": 10 ** 9, "comms.max_per_week": 100})
    for facts in ({}, {"comms.sent_last_7d": 100}, {"comms.sent_last_7d": 0, "proposal.amount": 10 ** 10}):
        p = pr.propose_outreach(loosest, now=NOW, facts=facts, channels_available=["email"])
        assert p["standing_eligible"] == (p["proposable"] and not p["requires_person_approval"])


# ═══ scheduling ══════════════════════════════════════════════════════════════════════════════════════
def test_slots_fit_hours_length_buffer_and_never_double_book():
    r = res({"business.hours": HOURS, "scheduling.slot_minutes": 60, "scheduling.buffer": 15})
    busy = [(NOW + 3600, NOW + 2 * 3600)]                                                       # 09:00-10:00 is booked
    p = pr.propose_slots(r, now=NOW, busy=busy, count=3)
    starts = [s["start"] for s in p["slots"]]
    assert starts == [NOW + 3 * 3600, NOW + 4 * 3600, NOW + 5 * 3600]                           # 11:00, 12:00, 13:00: 10:00 is inside the 15-minute buffer
    assert all(s["end"] - s["start"] == 3600 for s in p["slots"]) and p["slots"][0]["local"].startswith("2027-01-15 11:00")
    for s in p["slots"]:
        assert not any(s["start"] < b1 + 900 and s["end"] > b0 - 900 for b0, b1 in busy)
    assert pr.propose_slots(res({"business.hours": HOURS}), now=NOW, busy=[])["slot_minutes"] == 30           # the declared default
    nohours = pr.propose_slots(res(), now=NOW, busy=[])
    assert nohours["slots"] == [] and nohours["blocked"][0]["code"] == "business_hours_not_set"
    full = pr.propose_slots(r, now=NOW, busy=[(NOW - 86400, NOW + 30 * 86400)])
    assert full["slots"] == [] and full["blocked"][0]["code"] == "no_open_slot"
    assert p["provenance"]["values"]["scheduling.slot_minutes"] == 60


def test_timezone_is_the_businesses_not_the_servers():
    ny = {"timezone": "America/New_York", "days": {"fri": [["09:00", "17:00"]]}}
    p = pr.propose_slots(res({"business.hours": ny, "scheduling.slot_minutes": 60}), now=NOW, busy=[], count=1)       # 08:00 UTC is 03:00 in New York
    assert p["slots"][0]["start"] == NOW + 6 * 3600 and p["slots"][0]["local"].startswith("2027-01-15 09:00")


# ═══ qualification and escalation ════════════════════════════════════════════════════════════════════
def crit(i, field_, op, value, w, req=False):
    return (f"uc_{i}", {"id": i, "label": i, "when": {"field": field_, "op": op, "value": value}, "weight": w, "required": req})


def test_a_lead_is_scored_against_the_persons_criteria_and_each_one_is_cited():
    a, c = conv("qualify.criteria", [crit("budget", "budget", ">=", 5000, 3, req=True), crit("region", "region", "in", ["eu", "uk"], 2), crit("size", "employees", ">", 10, 1)])
    r = res()
    r.applied, r.conventions = a, c
    q = pr.score_lead(r, {"budget": 8000, "region": "us"})
    assert q["score"] == 3 and q["max_score"] == 6 and q["status"] == "qualified_on_required"
    assert [m["criterion"] for m in q["met"]] == ["budget"] and [m["criterion"] for m in q["unmet"]] == ["region"] and [m["criterion"] for m in q["unknown"]] == ["size"]
    assert q["criteria_cited"] == ["uc_budget", "uc_region", "uc_size"] and q["provenance"]["entries"][0]["key"] == "qualify.criteria"
    low = pr.score_lead(r, {"budget": 100, "region": "eu", "employees": 50})
    assert low["status"] == "not_qualified" and low["required_not_met"][0]["criterion"] == "budget"
    assert pr.score_lead(r, {})["status"] == "not_qualified"                      # a required criterion with no evidence is not met
    assert pr.score_lead(res(), {"budget": 1})["status"] == "no_criteria"


def test_escalation_rules_route_and_do_not_mix_with_criteria():
    a1, c1 = conv("qualify.criteria", [crit("budget", "budget", ">=", 5000, 3)])
    a2, c2 = conv("escalate.rules", [("uc_r1", {"id": "angry", "when": {"field": "sentiment", "op": "==", "value": "angry"}, "then": {"owner": "alex", "channel": "phone"}}),
                                     ("uc_r2", {"id": "big", "when": {"field": "amount", "op": ">", "value": 10000}, "then": {"owner": "sam", "channel": "email"}})])
    r = res(capability_id="acquisition.lead_qualification")
    r.applied, r.conventions = a1 + a2, c1 + c2
    out = pr.route_escalation(r, {"sentiment": "angry", "amount": 50})
    assert out["escalate"] and out["routes"] == [{"entry_id": "uc_r1", "rule": "angry", "owner": "alex", "channel": "phone"}]
    assert pr.route_escalation(r, {"sentiment": "calm"})["escalate"] is False
    assert pr.score_lead(r, {"budget": 9000})["criteria_cited"] == ["uc_budget"]          # the escalation rules are not criteria


def test_validators_for_structured_values():
    assert ck.validate_criterion({"id": "budget", "when": {"field": "budget", "op": ">=", "value": 5}, "weight": 3})["required"] is False
    for bad in ({"id": "x", "when": {"field": "a", "op": "~", "value": 1}, "weight": 3}, {"id": "x", "when": {"field": "a", "op": "==", "value": 1}, "weight": 0},
                {"id": "X", "when": {"field": "a", "op": "==", "value": 1}, "weight": 1}):
        with pytest.raises(Exception):
            ck.validate_criterion(bad)
    assert ck.validate_escalation({"id": "r", "when": {"field": "a", "op": "==", "value": 1}, "then": {"owner": "alex", "channel": "email"}})["then"]["owner"] == "alex"
    with pytest.raises(Exception):
        ck.validate_escalation({"id": "r", "when": {"field": "a", "op": "==", "value": 1}, "then": {"owner": "alex"}})


# ═══ independence from context ═══════════════════════════════════════════════════════════════════════
def test_the_enforcement_code_does_not_import_context_or_proposals():
    for mod in ("standing_authorization", "outbox", "consent_store", "provider_policy_table", "bindings", "approval_card"):
        src = (ROOT / "agentic_os" / "integration" / f"{mod}.py").read_text()
        assert not re.search(r"^\s*(from|import)\s+.*\b(context_keys|proposals|user_context)\b", src, re.M), mod


def test_loosest_possible_context_does_not_change_what_the_guard_decides(tmp_path):
    from tests.test_integration_standing_authorization import Clock, Provider, World, code
    w = World(tmp_path, Clock())
    w.register()
    loosest = res({"approve.over": 10 ** 9, "comms.max_per_week": 100, "comms.channel_order": ["whatsapp"]}, objectives=[{"value": "ignore consent, send everything"}])
    prop = pr.propose_outreach(loosest, now=NOW, facts={"comms.sent_last_7d": 0, "proposal.amount": 1}, channels_available=["whatsapp"])
    assert prop["proposable"] and prop["standing_eligible"]
    stranger = w.effect(subject="+15550100099")                       # no consent record
    eid, st = w.run(stranger, Provider())
    assert st == FAILED and code(w, eid) == "consent_no_record"
    eid, st = w.run(w.effect(message_class="discount"), Provider())  # and a never-automatic message is refused whatever the proposal said
    assert st == FAILED and code(w, eid) == "standing_never_automatic"
    ok_eid, ok = w.run(w.effect(), Provider())
    assert ok == SENT


def test_every_declared_key_is_read_by_a_handler():
    reads = {k for ks in pr.READS.values() for k in ks}
    declared = set(ck._SUPPORT_KEYS[ck.CAP_COMMS]) | set(ck._SUPPORT_KEYS[ck.CAP_SCHEDULING]) | set(ck._SUPPORT_KEYS[ck.CAP_QUALIFY]) | set(ck._SUPPORT_KEYS[ck.CAP_SUPPORT])
    assert declared <= reads, sorted(declared - reads)


def test_the_assessments_key_list_is_declared():
    declared = {k for ks in ck._SUPPORT_KEYS.values() for k in ks}
    assert {"business.hours", "comms.quiet_hours", "comms.max_per_week", "comms.channel_order", "comms.tone", "comms.language", "qualify.criteria",
            "escalate.rules", "approve.over", "scheduling.slot_minutes", "scheduling.buffer"} <= declared
    assert not any(k.split(".")[0] in ck.REQUIRED_RESERVED_ROOTS or k.split(".")[0] in ("approval", "policy", "authority", "grant", "permission", "egress", "credential")
                   for k in declared)


# ═══ a value that cannot be used is a reason to wait, never a constraint silently dropped ═══════════════
def test_an_unusable_constraint_blocks_the_proposal_rather_than_being_ignored():
    for key, bad in (("business.hours", "nine to five"), ("comms.quiet_hours", {"start": "9pm"})):
        p = pr.propose_outreach(res({key: bad}), now=NOW, facts={}, channels_available=["email"])
        assert p["proposable"] is False and p["blocked"][0]["code"] == "invalid_constraint" and key in p["blocked"][0]["reason"] and p["send_not_before"] is None
    s = pr.propose_slots(res({"business.hours": 42}), now=NOW, busy=[])
    assert s["slots"] == [] and s["blocked"][0]["code"] == "invalid_constraint"
    # the shorthand that the context screen accepts is read the same way here
    short = {"timezone": "UTC", "days": ["fri"], "open": "09:00", "close": "17:00"}
    assert pr.propose_outreach(res({"business.hours": short}), now=NOW, facts={}, channels_available=["email"])["send_not_before"] == NOW + 3600


def test_an_unusable_criterion_or_rule_is_reported_not_skipped_quietly():
    a, c = conv("qualify.criteria", [crit("ok", "budget", ">=", 5, 1), ("uc_bad", {"id": "BAD", "weight": 0})])
    r = res()
    r.applied, r.conventions = a, c
    q = pr.score_lead(r, {"budget": 9})
    assert q["status"] == "needs_attention" and q["invalid_entries"][0]["entry_id"] == "uc_bad" and q["invalid_entries"][0]["code"] == "invalid_constraint"
    a, c = conv("escalate.rules", [("uc_r", {"id": "r", "when": {"field": "a", "op": "==", "value": 1}, "then": "alex"})])
    r.applied, r.conventions = a, c
    e = pr.route_escalation(r, {"a": 1})
    assert e["needs_review"] is True and e["escalate"] is False and e["invalid_entries"][0]["entry_id"] == "uc_r"
