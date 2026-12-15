"""Deal Closing Intelligence Phase 8 — bounded automation.

Proves the most conservative module denies by default and only auto-runs a NARROW, reversible, allow-listed set
within caps: pricing/contracts/external comms are never automated; automation applies only at POLICY_AUTHORIZED
and never escalates an action the autonomy level already gated; per-deal and global caps are enforced; a denied
action consumes no slot.
"""
from __future__ import annotations

from agentic_os.agent_gateway.contracts import RiskTier
from agentic_os.deal_closing import (
    AutomationBounds, AutomationGovernor, AutonomyLevel, DEFAULT_ALLOWED, InterventionKind,
)
from agentic_os.deal_closing.autonomy import risk_tier_for
from agentic_os.deal_closing.candidates import CandidateAction, no_action

GRANTS = ["deal_closing:research", "deal_closing:drafting"]


def _action(kind, deal_ref="d1", reversibility=1.0):
    return CandidateAction(kind=kind, deal_ref=deal_ref, target_condition="X", p_resolves=0.6,
                           reversibility=reversibility)


def test_default_allow_list_excludes_high_downside():
    assert InterventionKind.VERIFY_CLAIM in DEFAULT_ALLOWED
    for forbidden in (InterventionKind.AGREE_PRICING, InterventionKind.SEND_CONTRACT,
                      InterventionKind.ADVANCE_SIGNATURE, InterventionKind.ENGAGE_ECONOMIC_BUYER,
                      InterventionKind.FOLLOW_UP_QUOTE, InterventionKind.MAP_DECISION_PROCESS,
                      InterventionKind.IDENTIFY_STAKEHOLDER):
        assert forbidden not in DEFAULT_ALLOWED


def test_pricing_never_automated_even_at_policy_authorized():
    gov = AutomationGovernor()
    d = gov.authorize(_action(InterventionKind.AGREE_PRICING), grants=GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED)
    assert d.allowed is False


def test_allowed_kind_auto_runs_at_policy_authorized():
    gov = AutomationGovernor()
    d = gov.authorize(_action(InterventionKind.VERIFY_CLAIM), grants=GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED)
    assert d.allowed is True
    assert gov.counts()[0] == 1


def test_no_automation_below_policy_authorized():
    gov = AutomationGovernor()
    d = gov.authorize(_action(InterventionKind.VERIFY_CLAIM), grants=GRANTS, autonomy=AutonomyLevel.APPROVAL_GATED)
    assert d.allowed is False
    assert gov.counts()[0] == 0        # denied → no slot consumed


def test_per_deal_cap_enforced_and_denial_consumes_no_slot():
    gov = AutomationGovernor(AutomationBounds(per_deal_cap=1))
    a = _action(InterventionKind.VERIFY_CLAIM, deal_ref="d1")
    b = _action(InterventionKind.ESCALATE, deal_ref="d1")
    assert gov.authorize(a, grants=GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED).allowed is True
    second = gov.authorize(b, grants=GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED)
    assert second.allowed is False      # per-deal cap reached
    glob, per = gov.counts()
    assert glob == 1 and per["d1"] == 1


def test_global_cap_enforced():
    gov = AutomationGovernor(AutomationBounds(per_deal_cap=99, global_cap=2))
    for i in range(2):
        assert gov.authorize(_action(InterventionKind.VERIFY_CLAIM, deal_ref=f"d{i}"),
                             grants=GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED).allowed is True
    assert gov.authorize(_action(InterventionKind.VERIFY_CLAIM, deal_ref="d9"),
                         grants=GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED).allowed is False


def test_irreversible_action_denied():
    # an allow-listed kind that is nonetheless not reversible enough is still denied
    gov = AutomationGovernor(AutomationBounds(min_reversibility=0.95))
    d = gov.authorize(_action(InterventionKind.ESCALATE, reversibility=0.5),
                      grants=GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED)
    assert d.allowed is False


def test_no_action_not_automated():
    gov = AutomationGovernor()
    assert gov.authorize(no_action("d1"), grants=GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED).allowed is False


def test_automation_requires_the_class_grant():
    gov = AutomationGovernor()
    a = _action(InterventionKind.VERIFY_CLAIM)
    for grants in (None, [], ["deal_closing:drafting"], ["*"], ["crm:read"]):
        d = gov.authorize(a, grants=grants, autonomy=AutonomyLevel.POLICY_AUTHORIZED)
        assert d.allowed is False, grants
    assert gov.counts()[0] == 0
    assert gov.authorize(a, grants=["deal_closing:research"], autonomy=AutonomyLevel.POLICY_AUTHORIZED).allowed


def test_stakeholder_and_decision_process_are_never_automated():
    wide = AutomationBounds(allowed_kinds=frozenset(InterventionKind), per_deal_cap=99, global_cap=99)
    gov = AutomationGovernor(wide)
    for k in (InterventionKind.IDENTIFY_STAKEHOLDER, InterventionKind.MAP_DECISION_PROCESS):
        d = gov.authorize(_action(k), grants=["deal_closing:external_communication", *GRANTS],
                          autonomy=AutonomyLevel.POLICY_AUTHORIZED)
        assert d.allowed is False                     # refused by the tier and by the class, whichever first
        assert risk_tier_for(k) is RiskTier.CONSEQUENTIAL          # external communication, like its siblings
        low = CandidateAction(kind=k, deal_ref="d1", target_condition="X", p_resolves=0.6,
                              required_authority=RiskTier.READ)     # even understated as a read, its class refuses
        d = gov.authorize(low, grants=["deal_closing:external_communication", *GRANTS],
                          autonomy=AutonomyLevel.POLICY_AUTHORIZED)
        assert d.allowed is False and "external_communication" in d.reason
