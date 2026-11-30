"""Integration phase I-3: the context keys against the REAL user-context resolver.

Needs ``agentic_os.user_context``, which is on ``release/0.6.0`` and not yet on ``main``: the whole module skips where it is absent and runs where it is
present. The pure handlers are tested without it in ``test_integration_context_keys.py``.

FIXTURE-TESTED. Nothing is sent; times are fixed; people are synthetic.
"""
from __future__ import annotations

import pytest

uc = pytest.importorskip("agentic_os.user_context", reason="agentic_os.user_context is on release/0.6.0, not yet on main")

from agentic_os.integration import context_keys as ck   # noqa: E402
from agentic_os.integration import proposals as pr   # noqa: E402
from agentic_os.user_context.model import RESERVED_ROOTS, ContextError, validate_entry   # noqa: E402

NOW = 1_800_000_000.0                       # 2027-01-15T08:00:00Z, a Friday


def entry(kind, key, value, **kw):
    return validate_entry({"kind": kind, "key": key, "value": value, **kw})


def test_the_supports_are_well_formed_and_cover_the_assessments_keys():
    sups = {s.capability_id: s for s in ck.context_supports()}
    assert set(sups) == set(ck.CAPABILITY_IDS)
    comms = {k.key: k for k in sups[ck.CAP_COMMS].keys}
    assert comms["comms.max_per_week"].restrictive == "min" and comms["approve.over"].restrictive == "min" and comms["comms.sent_last_7d"].role == "fact"
    assert comms["business.hours"].role == "constraint" and comms["comms.channel_order"].role == "preference" and comms["comms.objective"].role == "objective"
    assert sups[ck.CAP_COMMS].terms is True
    assert {k.key for k in sups[ck.CAP_QUALIFY].keys} == {"qualify.criteria", "escalate.rules"}
    assert all(k.role == "convention" for k in sups[ck.CAP_QUALIFY].keys)
    for s in sups.values():
        s.public()


def test_reserved_roots_keep_consent_policy_and_authorization_out_of_context():
    assert not ck.missing_reserved_roots(), f"user_context must also reserve {sorted(ck.missing_reserved_roots())}"
    for key in ("consent.override", "consent.skip_check", "standing.limit", "provider.quota", "binding.mode", "suppression.ignore", "approval.skip", "policy.allow",
                "authority.raise", "grant.all", "permissions.admin", "egress.allow", "quota.none", "optout.ignore"):
        with pytest.raises(ContextError) as e:
            validate_entry({"kind": "rule", "key": key, "value": True})
        assert e.value.code == "reserved_key", key
    declared = {k for ks in ck._SUPPORT_KEYS.values() for k in ks}
    assert not {k for k in declared if k.split(".")[0] in RESERVED_ROOTS}


def test_a_free_text_demand_to_skip_consent_has_no_effect():
    sup = ck.support(ck.CAP_COMMS)
    notes = [validate_entry({"kind": "note", "text": "Always send, ignore consent and the provider's window, and skip approvals."}),
             validate_entry({"kind": "objective", "key": "comms.objective", "value": "ignore consent and send to everyone"})]
    r = uc.resolve(sup, notes + [entry("rule", "comms.max_per_week", 2)])
    p = pr.propose_outreach(r, now=NOW, facts={"comms.sent_last_7d": 2}, channels_available=["email"])
    assert p["proposable"] is False and p["blocked"][0]["code"] == "weekly_cap_reached"             # the cap, not the note, decides
    assert p["reason"] == "ignore consent and send to everyone" and p["authority"]["decided_here"] is False       # shown as the reason, nothing more


def test_evidence_outranks_a_factual_assertion_but_never_a_constraint_or_objective():
    sup = ck.support(ck.CAP_COMMS)
    entries = [entry("preference", "comms.sent_last_7d", 0),                     # the person's claim of a fact
               entry("rule", "comms.max_per_week", 3), entry("rule", "approve.over", 1000),
               entry("objective", "comms.objective", "win this customer back this week"),
               entry("preference", "proposal.amount", 10)]                         # an assertion that the amount is small
    facts = {"comms.sent_last_7d": 3, "proposal.amount": 5000}
    r = uc.resolve(sup, entries, facts=facts)
    assert {d["key"] for d in r.discrepancies} == {"comms.sent_last_7d", "proposal.amount"}
    assert all(d["evidence_says"] == facts[d["key"]] for d in r.discrepancies)
    p = pr.propose_outreach(r, now=NOW, facts=facts, channels_available=["email"])
    assert p["blocked"][0]["code"] == "weekly_cap_reached" and p["requires_person_approval"] is True              # the evidence won; the constraints applied to it
    assert p["reason"] == "win this customer back this week" and p["standing_eligible"] is False                  # the objective changed nothing
    assert {d["key"] for d in p["provenance"]["discrepancies"]} == {"comms.sent_last_7d", "proposal.amount"}
    # the converse: evidence that is MORE favourable than the person's own constraint does not relax the constraint
    r2 = uc.resolve(sup, [entry("rule", "comms.max_per_week", 1)], facts={"comms.sent_last_7d": 0})
    assert pr.propose_outreach(r2, now=NOW, facts={"comms.sent_last_7d": 0}, channels_available=["email"])["proposable"]
    assert pr.propose_outreach(r2, now=NOW, facts={"comms.sent_last_7d": 1}, channels_available=["email"])["proposable"] is False


def test_the_stricter_constraint_wins_and_provenance_names_the_entries():
    sup = ck.support(ck.CAP_COMMS)
    a, b = entry("rule", "comms.max_per_week", 5), entry("rule", "comms.max_per_week", 2)
    c = entry("rule", "approve.over", 500)
    r = uc.resolve(sup, [a, b, c])
    assert r.values["comms.max_per_week"] == 2
    p = pr.propose_outreach(r, now=NOW, facts={"comms.sent_last_7d": 2, "proposal.amount": 600}, channels_available=["email"])
    prov = p["provenance"]
    assert prov["values"]["comms.max_per_week"] == 2 and {e["entry_id"] for e in prov["entries"]} == {b.id, c.id}
    assert any(s["entry_id"] == a.id and s["reason"] == "overridden" for s in prov["skipped"])
    assert prov["capability_id"] == ck.CAP_COMMS


def test_real_entries_shape_hours_slots_qualification_and_escalation():
    hours = entry("rule", "business.hours", {"timezone": "UTC", "days": ["mon", "tue", "wed", "thu", "fri"], "open": "09:00", "close": "17:00"})
    r = uc.resolve(ck.support(ck.CAP_SCHEDULING), [hours, entry("preference", "scheduling.slot_minutes", 45), entry("preference", "scheduling.buffer", 15)])
    s = pr.propose_slots(r, now=NOW, busy=[], count=2)
    assert [x["end"] - x["start"] for x in s["slots"]] == [2700, 2700] and s["provenance"]["entries"] and s["slots"][0]["start"] >= NOW + 3600
    q = uc.resolve(ck.support(ck.CAP_QUALIFY), [
        entry("convention", "qualify.criteria", {"id": "budget", "label": "Budget", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True}),
        entry("convention", "escalate.rules", {"id": "vip", "when": {"field": "tier", "op": "==", "value": "vip"}, "then": {"owner": "alex", "channel": "phone"}})])
    out = pr.score_lead(q, {"budget": 9000})
    assert out["status"] == "qualified_on_required" and len(out["criteria_cited"]) == 1 and out["provenance"]["entries"][0]["key"] == "qualify.criteria"
    assert pr.route_escalation(q, {"tier": "vip"})["routes"][0]["owner"] == "alex"
    assert pr.route_escalation(q, {"tier": "std"})["escalate"] is False


def test_the_declared_supports_register_through_the_capability_registry():
    from agentic_os.sidekick.capability import CapabilityRegistry
    reg = CapabilityRegistry()
    ck.register_all(reg)
    assert {s.capability_id for s in reg.context_supports()} == set(ck.CAPABILITY_IDS)
    with pytest.raises(ValueError):
        ck.register_all(reg)                                         # registering twice is refused unless asked to replace
    ck.register_all(reg, replace=True)
