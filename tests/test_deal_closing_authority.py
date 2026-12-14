"""Deal closing: explicit authority per action class (security regression).

Proves the deal-closing plane carries no implicit authority: every action belongs to exactly one class
(research, drafting, external communication, negotiation, binding commitment), unknown actions are refused, a
handoff needs an explicit grant per class and carries at least the class's approval constraint, retries,
delegation and decomposition never expand authority, and a binding commitment can never run unattended.
"""
from __future__ import annotations

import inspect
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agentic_os.agent_gateway.contracts import RiskTier
from agentic_os.deal_closing import (
    CLASS_POLICY, ActionClass, ActionDisposition, ApprovalScope, AuthorityError, AutomationBounds,
    AutomationGovernor, AutonomyLevel, ConditionState, DealClosePlan, InterventionKind, PlannedStep,
    UnknownActionClass, classify, compile_close_plan, decompose_step, delegate_spec, handoff, meddicc,
    retry_spec, submit_spec, to_mission_spec, validate_grants, validate_spec,
)
from agentic_os.deal_closing import close_plan as close_plan_module
from agentic_os.deal_closing.authority import approval_scope_of, gate_disposition
from agentic_os.deal_closing.candidates import CandidateAction
from agentic_os.deal_closing.contracts import Deal, Provenance

K = InterventionKind
REPRESENTATIVE = {
    ActionClass.RESEARCH: K.VERIFY_CLAIM,
    ActionClass.DRAFTING: K.MAP_DECISION_PROCESS,
    ActionClass.EXTERNAL_COMMUNICATION: K.ENGAGE_ECONOMIC_BUYER,
    ActionClass.NEGOTIATION: K.ADVANCE_LEGAL_REVIEW,
    ActionClass.BINDING_COMMITMENT: K.SEND_CONTRACT,
}
ALL_GRANTS = [p.grant for p in CLASS_POLICY.values()]


def _plan(*kinds, autonomy=AutonomyLevel.POLICY_AUTHORIZED,
          disp=ActionDisposition.REQUEST_APPROVAL) -> DealClosePlan:
    steps = tuple(PlannedStep(action=CandidateAction(kind=k, deal_ref="d1", target_condition=f"C{i}",
                                                     verification_condition=f"C{i}"),
                              disposition=disp, priority_total=1.0, rationale="test",
                              action_class=classify(k))
                  for i, k in enumerate(kinds))
    return DealClosePlan(prov=Provenance(provider="test"), deal_ref="d1", methodology="M", autonomy=autonomy,
                         steps=steps)


class FakeRuntime:
    def __init__(self):
        self.calls = []

    def create_mission(self, goal, *, constraints=None, policy_refs=None, budget=None, template=None):
        self.calls.append({"goal": goal, "constraints": constraints, "policy_refs": policy_refs, "budget": budget})
        return SimpleNamespace(id="m1")

    def run(self, mission_id):  # pragma: no cover — never called by the deal-closing plane
        raise AssertionError("the deal-closing plane never runs a mission")


# ── taxonomy ─────────────────────────────────────────────────────────────────────────────────────────
def test_every_action_kind_has_exactly_one_class_and_no_action_has_none():
    for kind in InterventionKind:
        if kind is K.NO_ACTION:
            with pytest.raises(UnknownActionClass):
                classify(kind)
            continue
        assert isinstance(classify(kind), ActionClass)
        assert classify(kind.value) is classify(kind)          # string form classifies the same


@pytest.mark.parametrize("bad", ["wire_money", "", None, 7, "SEND_CONTRACT"])
def test_unknown_action_is_refused_not_defaulted_to_the_weakest_class(bad):
    with pytest.raises(UnknownActionClass):
        classify(bad)


def test_class_policy_table():
    expected = {
        ActionClass.RESEARCH: ("deal_closing:research", ApprovalScope.NONE, True),
        ActionClass.DRAFTING: ("deal_closing:drafting", ApprovalScope.NONE, True),
        ActionClass.EXTERNAL_COMMUNICATION: ("deal_closing:external_communication",
                                             ApprovalScope.SIDE_EFFECTING, False),
        ActionClass.NEGOTIATION: ("deal_closing:negotiation", ApprovalScope.SIDE_EFFECTING, False),
        ActionClass.BINDING_COMMITMENT: ("deal_closing:binding_commitment", ApprovalScope.ALL, False),
    }
    for cls, (grant, approval, unattended) in expected.items():
        pol = CLASS_POLICY[cls]
        assert (pol.grant, pol.approval, pol.unattended) == (grant, approval, unattended)
    assert ApprovalScope.SIDE_EFFECTING.constraint == "approval:side_effecting"
    assert ApprovalScope.ALL.constraint == "approval:all"


def test_pricing_quotes_contracts_and_signature_are_binding_commitments():
    for k in (K.AGREE_PRICING, K.SEND_QUOTE, K.SEND_CONTRACT, K.ADVANCE_SIGNATURE):
        assert classify(k) is ActionClass.BINDING_COMMITMENT


# ── per-class handoff: explicit grant + approval floor ───────────────────────────────────────────────
@pytest.mark.parametrize("cls", list(ActionClass))
def test_each_class_needs_its_own_explicit_grant(cls):
    plan = _plan(REPRESENTATIVE[cls])
    other = [g for g in ALL_GRANTS if g != CLASS_POLICY[cls].grant]
    with pytest.raises(AuthorityError):
        to_mission_spec(plan, grants=other)                     # every other class's grant is not enough
    spec = to_mission_spec(plan, grants=[CLASS_POLICY[cls].grant])
    assert spec.policy_refs == (CLASS_POLICY[cls].grant,)
    (step,) = spec.steps
    assert step["action_class"] == cls.token
    assert step["required_grant"] == CLASS_POLICY[cls].grant
    assert approval_scope_of(spec.constraints) >= CLASS_POLICY[cls].approval


@pytest.mark.parametrize("cls", list(ActionClass))
def test_each_class_approval_floor_holds_at_the_most_permissive_autonomy(cls):
    spec = to_mission_spec(_plan(REPRESENTATIVE[cls], autonomy=AutonomyLevel.POLICY_AUTHORIZED),
                           grants=ALL_GRANTS)
    expected = {ApprovalScope.NONE: "approval:side_effecting",          # the autonomy level's own floor
                ApprovalScope.SIDE_EFFECTING: "approval:side_effecting",
                ApprovalScope.ALL: "approval:all"}[CLASS_POLICY[cls].approval]
    assert expected in spec.constraints


def test_a_mixed_plan_takes_the_strongest_floor_and_needs_every_grant():
    plan = _plan(K.VERIFY_CLAIM, K.ENGAGE_ECONOMIC_BUYER, K.AGREE_PRICING)
    with pytest.raises(AuthorityError, match="binding_commitment"):
        to_mission_spec(plan, grants=["deal_closing:research", "deal_closing:external_communication"])
    spec = to_mission_spec(plan, grants=["deal_closing:research", "deal_closing:external_communication",
                                         "deal_closing:binding_commitment"])
    assert "approval:all" in spec.constraints


# ── missing / empty / invalid grants ─────────────────────────────────────────────────────────────────
def test_missing_grants_are_refused():
    plan = _plan(K.VERIFY_CLAIM)
    with pytest.raises(TypeError):
        handoff(plan)                                            # grants is a required argument
    with pytest.raises(AuthorityError, match="explicit grants"):
        handoff(plan, grants=None)
    with pytest.raises(AuthorityError, match="explicit grants"):
        to_mission_spec(plan, grants=None)


def test_empty_grants_grant_nothing():
    with pytest.raises(AuthorityError):
        to_mission_spec(_plan(K.VERIFY_CLAIM), grants=[])
    # a plan with nothing to cross needs no grant and creates no mission
    spec, mission = handoff(_plan(K.VERIFY_CLAIM, disp=ActionDisposition.RECOMMEND), grants=[])
    assert spec is None and mission is None


@pytest.mark.parametrize("bad", [["*"], ["deal_closing:*"], ["*:*"], ["crm:*"], "deal_closing:research",
                                 [""], ["  "], [" deal_closing:research"], [None], [7],
                                 ["deal_closing:everything"], ["deal_closing:RESEARCH"]])
def test_invalid_or_wildcard_grants_are_refused(bad):
    with pytest.raises(AuthorityError):
        validate_grants(bad)
    with pytest.raises(AuthorityError):
        to_mission_spec(_plan(K.VERIFY_CLAIM), grants=bad)


def test_other_permission_strings_pass_through_but_do_not_grant_a_class():
    assert validate_grants(["crm:read", "deal_closing:research", "crm:read"]) == ("crm:read",
                                                                                  "deal_closing:research")
    with pytest.raises(AuthorityError):
        to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["crm:read"])


def test_no_wildcard_default_remains_in_the_handoff_code():
    src = inspect.getsource(close_plan_module)
    assert '["*"]' not in src and "('*',)" not in src and '"*"' not in src


def test_runtime_receives_exactly_the_explicit_grants():
    rt = FakeRuntime()
    spec, mission = handoff(_plan(K.ENGAGE_ECONOMIC_BUYER), rt, grants=["deal_closing:external_communication"])
    assert mission.id == "m1"
    (call,) = rt.calls
    assert call["policy_refs"] == ["deal_closing:external_communication"]
    assert "*" not in call["policy_refs"]
    assert "approval:side_effecting" in call["constraints"]


# ── the class floor wins over autonomy and over a lowered risk tier ──────────────────────────────────
def test_class_floor_lowers_execute_to_request_approval():
    for cls in ActionClass:
        got = gate_disposition(ActionDisposition.EXECUTE, cls)
        want = ActionDisposition.EXECUTE if CLASS_POLICY[cls].unattended else ActionDisposition.REQUEST_APPROVAL
        assert got is want


def test_compiled_plans_never_auto_execute_a_class_that_needs_a_human():
    m = meddicc()
    states = {n: ConditionState.UNSATISFIED for n in m.required_names()}
    deal = Deal(prov=Provenance(provider="test"), opportunity_ref="d1", reported_amount_cents=1_000_000_00)
    for level in AutonomyLevel:
        plan = compile_close_plan(deal, m, states, autonomy=level)
        for s in plan.steps:
            if s.action.kind is K.NO_ACTION:
                assert s.action_class is None
                continue
            assert s.action_class is classify(s.action.kind)
            if not CLASS_POLICY[s.action_class].unattended:
                assert s.disposition is not ActionDisposition.EXECUTE


# ── a binding commitment can never run unattended ────────────────────────────────────────────────────
def test_binding_commitment_carries_approval_all_at_every_autonomy_level():
    for level in AutonomyLevel:
        spec = to_mission_spec(_plan(K.ADVANCE_SIGNATURE, autonomy=level),
                               grants=["deal_closing:binding_commitment"])
        assert "approval:all" in spec.constraints


def test_binding_commitment_gates_every_node_in_the_mission_policy_plane():
    from agentic_os.mission.policy_decision import PolicyDecisionPlane
    from agentic_os.mission.registry import CapabilityRegistry
    spec = to_mission_spec(_plan(K.SEND_QUOTE), grants=["deal_closing:binding_commitment"])
    plane = PolicyDecisionPlane(CapabilityRegistry())
    mission = SimpleNamespace(constraints=list(spec.constraints))
    # even a node the registry calls read-only waits for a human
    node = SimpleNamespace(capability="quote.send", side_effecting=False, undo=None)
    assert plane._mission_policy_requires(mission, node) is True


def test_binding_commitment_never_automated_even_with_widened_bounds():
    wide = AutomationBounds(allowed_kinds=frozenset(InterventionKind), max_risk_tier=RiskTier.CRITICAL,
                            min_reversibility=0.0, per_deal_cap=99, global_cap=99)
    gov = AutomationGovernor(wide)
    for k in InterventionKind:
        if k is K.NO_ACTION:
            continue
        action = CandidateAction(kind=k, deal_ref="d1", target_condition="X", reversibility=1.0,
                                 required_authority=RiskTier.READ)      # a lowered tier does not help
        d = gov.authorize(action, autonomy=AutonomyLevel.POLICY_AUTHORIZED)
        assert d.allowed is CLASS_POLICY[classify(k)].unattended, (k, d.reason)


def test_automation_refuses_an_unknown_kind():
    gov = AutomationGovernor(AutomationBounds(allowed_kinds=frozenset({"mystery"})))
    d = gov.authorize(CandidateAction(kind="mystery", deal_ref="d1", required_authority=RiskTier.READ),
                      autonomy=AutonomyLevel.POLICY_AUTHORIZED)
    assert d.allowed is False


def test_tampered_spec_cannot_drop_the_binding_approval():
    spec = to_mission_spec(_plan(K.SEND_CONTRACT), grants=["deal_closing:binding_commitment"])
    rt = FakeRuntime()
    with pytest.raises(AuthorityError, match="approval:all"):
        submit_spec(replace(spec, constraints=("approval:side_effecting",)), rt)
    with pytest.raises(AuthorityError):
        submit_spec(replace(spec, constraints=()), rt)
    weakened = replace(spec, steps=({**spec.steps[0], "action_class": "research",
                                     "required_grant": "deal_closing:research"},))
    with pytest.raises(AuthorityError, match="weaker"):
        submit_spec(replace(weakened, constraints=("approval:side_effecting",)), rt)
    with pytest.raises(AuthorityError):
        submit_spec(replace(spec, policy_refs=("*",)), rt)
    assert rt.calls == []


def test_spec_with_unknown_step_kind_or_class_is_refused():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    with pytest.raises(UnknownActionClass):
        validate_spec(replace(spec, steps=({**spec.steps[0], "kind": "wire_money"},)))
    with pytest.raises(UnknownActionClass):
        validate_spec(replace(spec, steps=({**spec.steps[0], "action_class": "superuser"},)))
    with pytest.raises(UnknownActionClass):
        validate_spec(replace(spec, steps=({k: v for k, v in spec.steps[0].items() if k != "action_class"},)))


# ── retries cannot expand authority ──────────────────────────────────────────────────────────────────
def _parent():
    return to_mission_spec(_plan(K.ENGAGE_ECONOMIC_BUYER, K.ADVANCE_LEGAL_REVIEW),
                           grants=["deal_closing:external_communication", "deal_closing:negotiation", "crm:read"],
                           budget_usd=5.0)


def test_retry_inherits_the_parents_authority():
    parent = _parent()
    child = retry_spec(parent)
    assert child.policy_refs == parent.policy_refs
    assert child.constraints == parent.constraints
    assert child.steps == parent.steps
    assert child.attempt == 2 and child.lineage == ("retry",)


def test_retry_cannot_add_grants_budget_or_drop_approval():
    parent = _parent()
    with pytest.raises(AuthorityError, match="does not"):
        retry_spec(parent, grants=[*parent.policy_refs, "deal_closing:binding_commitment"])
    with pytest.raises(AuthorityError):
        retry_spec(parent, grants=["*"])
    with pytest.raises(AuthorityError, match="budget"):
        retry_spec(parent, budget_usd=50.0)
    with pytest.raises(AuthorityError, match="only add approval"):
        retry_spec(parent, constraints=["policy:none"])
    stricter = retry_spec(parent, constraints=["approval:all"])
    assert set(parent.constraints) <= set(stricter.constraints) and "approval:all" in stricter.constraints
    # narrowing below what the steps need is refused, not silently dropped
    with pytest.raises(AuthorityError):
        retry_spec(parent, grants=["deal_closing:external_communication"])
    narrower = retry_spec(parent, grants=["deal_closing:external_communication", "deal_closing:negotiation"],
                          budget_usd=1.0)
    assert narrower.policy_refs == ("deal_closing:external_communication", "deal_closing:negotiation")
    # and a retry of the narrowed retry cannot win the dropped grant back
    with pytest.raises(AuthorityError):
        retry_spec(narrower, grants=[*narrower.policy_refs, "crm:read"])
    with pytest.raises(AuthorityError):
        retry_spec(narrower, budget_usd=5.0)


# ── delegation cannot expand authority ──────────────────────────────────────────────────────────────
def test_delegation_carries_same_or_narrower_grants():
    parent = _parent()
    same = delegate_spec(parent, to_agent="agent-b")
    assert same.delegate == "agent-b" and same.policy_refs == parent.policy_refs
    assert same.constraints == parent.constraints
    narrow = delegate_spec(parent, to_agent="agent-b",
                           grants=["deal_closing:external_communication", "deal_closing:negotiation"])
    assert "crm:read" not in narrow.policy_refs
    with pytest.raises(AuthorityError):
        delegate_spec(parent, to_agent="agent-b", grants=[*parent.policy_refs, "deal_closing:binding_commitment"])
    with pytest.raises(AuthorityError):
        delegate_spec(parent, to_agent="agent-b", grants=["*"])
    with pytest.raises(AuthorityError):
        delegate_spec(parent, to_agent="agent-b", budget_usd=6.0)
    with pytest.raises(AuthorityError, match="named agent"):
        delegate_spec(parent, to_agent=" ")
    # re-delegation from the narrowed delegate cannot regain what was dropped
    with pytest.raises(AuthorityError):
        delegate_spec(narrow, to_agent="agent-c", grants=list(parent.policy_refs))
    rt = FakeRuntime()
    submit_spec(narrow, rt)
    assert rt.calls[0]["policy_refs"] == list(narrow.policy_refs)


# ── decomposition cannot expand authority or weaken a class ─────────────────────────────────────────
def test_decomposed_sub_steps_keep_at_least_the_parent_step_class():
    parent = to_mission_spec(_plan(K.SEND_CONTRACT), grants=["deal_closing:binding_commitment"])
    child = decompose_step(parent, 0, [{"kind": "verify_claim"}, {"kind": K.SEND_CONTRACT}])
    assert [s["action_class"] for s in child.steps] == ["binding_commitment", "binding_commitment"]
    assert all(s["required_grant"] == "deal_closing:binding_commitment" for s in child.steps)
    assert "approval:all" in child.constraints
    assert child.lineage == ("decompose:0",)


def test_decomposition_cannot_reclassify_a_sub_step_weaker():
    parent = to_mission_spec(_plan(K.SEND_CONTRACT), grants=["deal_closing:binding_commitment",
                                                             "deal_closing:research"])
    with pytest.raises(AuthorityError, match="reclassified"):
        decompose_step(parent, 0, [{"kind": "verify_claim", "action_class": "research"}])


def test_decomposition_cannot_reach_a_class_the_parent_was_not_granted():
    parent = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    with pytest.raises(AuthorityError, match="binding_commitment"):
        decompose_step(parent, 0, [{"kind": "send_contract"}])
    with pytest.raises(AuthorityError):
        decompose_step(parent, 0, [{"kind": "send_contract"}],
                       grants=["deal_closing:research", "deal_closing:binding_commitment"])


def test_decomposition_raises_approval_to_the_new_class_floor():
    parent = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research",
                                                            "deal_closing:binding_commitment"])
    assert "approval:all" not in parent.constraints
    child = decompose_step(parent, 0, [{"kind": "verify_claim"}, {"kind": "send_quote"}])
    assert [s["action_class"] for s in child.steps] == ["research", "binding_commitment"]
    assert "approval:all" in child.constraints


def test_decomposition_refuses_unknown_kinds_and_bad_indexes():
    parent = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    with pytest.raises(UnknownActionClass):
        decompose_step(parent, 0, [{"kind": "wire_money"}])
    with pytest.raises(UnknownActionClass):
        decompose_step(parent, 0, [{"kind": "no_action"}])
    with pytest.raises(AuthorityError):
        decompose_step(parent, 3, [{"kind": "verify_claim"}])
    with pytest.raises(AuthorityError):
        decompose_step(parent, 0, [])
