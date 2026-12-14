"""Deal closing: explicit authority per action class (security regression).

Proves the deal-closing plane carries no implicit authority: every action belongs to exactly one class
(research, drafting, external communication, negotiation, binding commitment), unknown actions are refused, a
handoff needs an explicit grant per class and carries at least the class's approval constraint, retries,
delegation and decomposition never expand authority, and a binding commitment can never run unattended.
"""
from __future__ import annotations

import inspect
import pickle
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agentic_os.agent_gateway.contracts import RiskTier
from agentic_os.deal_closing import (
    CLASS_POLICY, advance_spec, ledger_for, ActionClass, ActionDisposition, ApprovalScope, AuthorityError, AutomationBounds,
    AutomationGovernor, AutonomyLevel, ConditionState, DealClosePlan, InterventionKind, PlannedStep,
    UnknownActionClass, classify, compile_close_plan, decompose_step, delegate_spec, handoff, meddicc,
    retry_spec, submit_spec, to_mission_spec, validate_grants, validate_spec,
)
from agentic_os.deal_closing.close_plan import ClosePlanMissionSpec
from agentic_os.deal_closing import close_plan as close_plan_module
from agentic_os.deal_closing.authority import approval_scope_of, gate_disposition
from agentic_os.deal_closing.candidates import CandidateAction
from agentic_os.deal_closing.contracts import Deal, Provenance

K = InterventionKind
REPRESENTATIVE = {
    ActionClass.RESEARCH: K.VERIFY_CLAIM,
    ActionClass.DRAFTING: K.ESCALATE,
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


def _cap(name, cls, *, side=None, approval=None):
    side = cls >= ActionClass.EXTERNAL_COMMUNICATION if side is None else side
    approval = cls is ActionClass.BINDING_COMMITMENT if approval is None else approval
    return SimpleNamespace(name=name, permissions=[CLASS_POLICY[cls].grant], side_effecting=side,
                           approval_required=approval)


class FakeRegistry:
    def __init__(self, caps):
        self._caps = {c.name: c for c in caps}

    def all(self):
        return list(self._caps.values())

    def get(self, name):
        return self._caps.get(name)


#: one capability per class, declared correctly; BIND maps every kind to the capability of its class
DESK = [_cap(f"desk.{c.token}", c) for c in ActionClass]
BIND = {k.value: f"desk.{classify(k).token}" for k in InterventionKind if k is not K.NO_ACTION}


class FakeRuntime:
    def __init__(self, caps=DESK):
        self.calls = []
        self.registry = FakeRegistry(caps)

    def create_mission(self, goal, *, allowed_capabilities=None, **kw):
        self.calls.append({"goal": goal, "allowed_capabilities": allowed_capabilities, **kw})
        return SimpleNamespace(id=f"m{len(self.calls)}", state="planning",
                               allowed_capabilities=list(allowed_capabilities or ()))

    def cancel_mission(self, mission_id, reason=""):  # pragma: no cover — only on a recording mismatch
        self.cancelled = (mission_id, reason)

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


def test_stakeholder_and_decision_process_work_is_external_communication():
    assert classify(K.IDENTIFY_STAKEHOLDER) is ActionClass.EXTERNAL_COMMUNICATION
    assert classify(K.MAP_DECISION_PROCESS) is ActionClass.EXTERNAL_COMMUNICATION
    assert {k for k in InterventionKind if k is not K.NO_ACTION and CLASS_POLICY[classify(k)].unattended} == {
        K.VERIFY_CLAIM, K.RESOLVE_CONFLICT, K.ESCALATE}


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
    spec, missions = handoff(_plan(K.VERIFY_CLAIM, disp=ActionDisposition.RECOMMEND), grants=[])
    assert spec is None and missions == ()


@pytest.mark.parametrize("bad", [["*"], ["deal_closing:*"], ["*:*"], ["crm:*"], "deal_closing:research",
                                 [""], ["  "], [" deal_closing:research"], ["deal_closing:research "],
                                 ["deal_closing:research\n"], [None], [7], {"deal_closing:research": 1},
                                 ["deal_closing:everything"], ["deal_closing:RESEARCH"],
                                 ["DEAL_CLOSING:research"], ["deal_closing:Binding_Commitment"],
                                 ["deal_closing:research\u200b"], ["deal\u2010closing:research"],
                                 ["deal_closing\uff1aresearch"], ["deal_closing"], ["deal_closing:"],
                                 ["deal_closing:researc?"], ["deal_closing:[r]esearch"], ["\u2217"],
                                 ["crm:\uff0a"], ["deal_closing:\ufe61"], ["deal_closing:research\u204e"],
                                 ["crm:read"]])
def test_invalid_or_wildcard_grants_are_refused(bad):
    with pytest.raises(AuthorityError):
        validate_grants(bad)
    with pytest.raises(AuthorityError):
        to_mission_spec(_plan(K.VERIFY_CLAIM), grants=bad)


def test_free_text_permissions_are_not_grants_and_policy_refs_are_derived():
    assert validate_grants(["deal_closing:research", "deal_closing:research"]) == ("deal_closing:research",)
    for free in (["crm:read"], ["deal_closing:research", "billing:write"]):
        with pytest.raises(AuthorityError):
            to_mission_spec(_plan(K.VERIFY_CLAIM), grants=free)
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS)
    assert spec.grants == tuple(ALL_GRANTS)
    assert spec.policy_refs == ("deal_closing:research",)        # only the classes the steps carry


def test_pass_through_policy_refs_are_refused():
    """The reviewer's hand-built spec: research grant plus pass-through write permissions."""
    with pytest.raises(AuthorityError):
        validate_spec(ClosePlanMissionSpec(
            goal="Onboard a new customer", deal_ref="d", autonomy="APPROVAL_GATED",
            constraints=("approval:side_effecting",),
            steps=({"kind": "verify_claim", "target": "t", "action_class": "research"},),
            grants=("deal_closing:research",),
            policy_refs=("deal_closing:research", "billing:write", "support:write", "books:write",
                         "compliance:write")))


def test_no_wildcard_default_remains_in_the_handoff_code():
    src = inspect.getsource(close_plan_module)
    assert '["*"]' not in src and "('*',)" not in src and '"*"' not in src


def test_runtime_receives_exactly_the_explicit_grants():
    rt = FakeRuntime()
    spec, (mission,) = handoff(_plan(K.ENGAGE_ECONOMIC_BUYER), rt, grants=["deal_closing:external_communication"],
                               bind=BIND)
    assert mission.id == "m1"
    (call,) = rt.calls
    assert call["policy_refs"] == ["deal_closing:external_communication"]
    assert "approval:side_effecting" in call["constraints"]
    assert call["selected_capability"] == "desk.external_communication" and call["bind_selected"] is True
    assert call["budget"].usd == spec.budget_usd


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
        d = gov.authorize(action, grants=ALL_GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED)
        assert d.allowed is CLASS_POLICY[classify(k)].unattended, (k, d.reason)


def test_automation_refuses_an_unknown_kind():
    gov = AutomationGovernor(AutomationBounds(allowed_kinds=frozenset({"mystery"})))
    d = gov.authorize(CandidateAction(kind="mystery", deal_ref="d1", required_authority=RiskTier.READ),
                      grants=ALL_GRANTS, autonomy=AutonomyLevel.POLICY_AUTHORIZED)
    assert d.allowed is False


def test_tampered_spec_cannot_drop_the_binding_approval():
    spec = to_mission_spec(_plan(K.SEND_CONTRACT), grants=["deal_closing:binding_commitment"])
    rt = FakeRuntime()
    with pytest.raises(AuthorityError, match="approval:all"):
        submit_spec(replace(spec, constraints=("approval:side_effecting",)), rt, bind=BIND)
    with pytest.raises(AuthorityError):
        submit_spec(replace(spec, constraints=()), rt, bind=BIND)
    weakened = replace(spec, steps=({**spec.steps[0], "action_class": "research",
                                     "required_grant": "deal_closing:research"},))
    with pytest.raises(AuthorityError, match="weaker"):
        submit_spec(replace(weakened, constraints=("approval:side_effecting",)), rt, bind=BIND)
    with pytest.raises(AuthorityError):
        submit_spec(replace(spec, policy_refs=("*",)), rt, bind=BIND)
    bypass = replace(spec)
    object.__setattr__(bypass, "policy_refs", ("deal_closing:binding_commitment", "billing:write"))
    with pytest.raises(AuthorityError):
        submit_spec(bypass, rt, bind=BIND)
    with pytest.raises(TypeError):
        spec.steps[0]["kind"] = "verify_claim"                  # steps are read-only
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
                           grants=["deal_closing:external_communication", "deal_closing:negotiation",
                                   "deal_closing:research"],
                           budget_usd=5.0)


def test_retry_inherits_the_parents_authority():
    parent = _parent()
    child = retry_spec(parent)
    assert child.policy_refs == parent.policy_refs and child.grants == parent.grants
    assert child.constraints == parent.constraints
    assert child.steps == parent.steps
    assert child.attempt == 2 and child.lineage == ("retry",)


def test_retry_cannot_add_grants_budget_or_drop_approval():
    parent = _parent()
    with pytest.raises(AuthorityError, match="does not"):
        retry_spec(parent, grants=[*parent.grants, "deal_closing:binding_commitment"])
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
    assert narrower.grants == ("deal_closing:external_communication", "deal_closing:negotiation")
    # and a retry of the narrowed retry cannot win the dropped grant back
    with pytest.raises(AuthorityError):
        retry_spec(narrower, grants=[*narrower.grants, "deal_closing:research"])
    with pytest.raises(AuthorityError):
        retry_spec(narrower, budget_usd=5.0)


# ── delegation cannot expand authority ──────────────────────────────────────────────────────────────
def test_delegation_carries_same_or_narrower_grants():
    parent = _parent()
    same = delegate_spec(parent, to_agent="agent-b")
    assert same.delegate == "agent-b" and same.grants == parent.grants
    assert same.constraints == parent.constraints
    narrow = delegate_spec(parent, to_agent="agent-b",
                           grants=["deal_closing:external_communication", "deal_closing:negotiation"])
    assert "deal_closing:research" not in narrow.grants
    with pytest.raises(AuthorityError):
        delegate_spec(parent, to_agent="agent-b", grants=[*parent.grants, "deal_closing:binding_commitment"])
    with pytest.raises(AuthorityError):
        delegate_spec(parent, to_agent="agent-b", grants=["*"])
    with pytest.raises(AuthorityError):
        delegate_spec(parent, to_agent="agent-b", budget_usd=6.0)
    for bad in (" ", "", " agent-b", "agent-b ", "x,decompose:0", "a b", "-a", None, 7, "a" * 200):
        with pytest.raises(AuthorityError, match="named agent"):
            delegate_spec(parent, to_agent=bad)
    with pytest.raises(AuthorityError, match="already holds"):
        delegate_spec(same, to_agent="agent-b")                 # no-op delegation to the current delegate
    # re-delegation from the narrowed delegate cannot regain what was dropped
    with pytest.raises(AuthorityError):
        delegate_spec(narrow, to_agent="agent-c", grants=list(parent.grants))
    rt = FakeRuntime()
    submit_spec(narrow, rt, bind=BIND)
    assert [c["policy_refs"] for c in rt.calls] == [["deal_closing:external_communication"],
                                                   ["deal_closing:negotiation"]]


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
    for bad in (-1, True, "0", 0.0):
        with pytest.raises(AuthorityError):
            decompose_step(parent, bad, [{"kind": "verify_claim"}])


# ── budgets, spec integrity, submission checks ───────────────────────────────────────────────────────
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 0, 0.0, -0.0, "100", True, None])
def test_non_finite_or_invalid_budgets_are_refused(bad):
    with pytest.raises(AuthorityError, match="budget"):
        to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"], budget_usd=bad)
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"], budget_usd=5.0)
    if bad is not None:                                          # None means "inherit the parent's" on a retry
        with pytest.raises(AuthorityError, match="budget"):
            retry_spec(spec, budget_usd=bad)
    with pytest.raises(AuthorityError, match="budget"):
        validate_spec(replace(spec, budget_usd=bad))


def test_spec_coerces_lists_and_survives_pickle_but_not_subclassing():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    listy = ClosePlanMissionSpec(goal=spec.goal, deal_ref=spec.deal_ref, constraints=list(spec.constraints),
                                 steps=[dict(spec.steps[0])], policy_refs=list(spec.policy_refs),
                                 grants=list(spec.grants), autonomy=spec.autonomy, root=spec.root)
    assert isinstance(listy.policy_refs, tuple) and isinstance(listy.steps, tuple)
    assert validate_spec(listy) == spec
    assert validate_spec(pickle.loads(pickle.dumps(spec))) == spec

    class Sneaky(ClosePlanMissionSpec):
        pass
    with pytest.raises(AuthorityError):
        validate_spec(Sneaky(**{f: getattr(spec, f) for f in spec.__dataclass_fields__}))


def test_submit_sends_the_validated_copy():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.SEND_QUOTE),
                           grants=["deal_closing:research", "deal_closing:binding_commitment"], budget_usd=4.0)
    rt = FakeRuntime()
    missions = submit_spec(spec, rt, bind=BIND)
    assert len(missions) == 2
    assert [c["selected_capability"] for c in rt.calls] == ["desk.research", "desk.binding_commitment"]
    assert all(c["constraints"] == ["approval:all"] for c in rt.calls)   # every mission of the spec
    assert sum(c["budget"].usd for c in rt.calls) == pytest.approx(4.0)   # shares never exceed the spec
    assert all(type(c["policy_refs"]) is list and type(c["constraints"]) is list for c in rt.calls)


def test_submit_needs_a_binding_for_every_step_to_a_capability_of_its_class():
    spec = to_mission_spec(_plan(K.ENGAGE_ECONOMIC_BUYER), grants=["deal_closing:external_communication"])
    rt = FakeRuntime()
    for bind in (None, {}, {"engage_economic_buyer": ""}, {"engage_economic_buyer": "desk.missing"},
                 {"engage_economic_buyer": "desk.research"},              # weaker class
                 {"engage_economic_buyer": "desk.binding_commitment"}):   # stronger class
        with pytest.raises(AuthorityError):
            submit_spec(spec, rt, bind=bind)
    with pytest.raises(AuthorityError, match="registry"):
        submit_spec(spec, SimpleNamespace(create_mission=lambda goal, *, allowed_capabilities=None, **k: None),
                    bind=BIND)
    assert rt.calls == []


@pytest.mark.parametrize("bad_cap", [
    SimpleNamespace(name="ops.page_customer", permissions=[], side_effecting=True, approval_required=False),
    _cap("desk.quiet_email", ActionClass.EXTERNAL_COMMUNICATION, side=False),
    _cap("desk.quiet_contract", ActionClass.BINDING_COMMITMENT, side=False),
    _cap("desk.unapproved_contract", ActionClass.BINDING_COMMITMENT, approval=False),
    _cap("desk.writing_research", ActionClass.RESEARCH, side=True),
])
def test_submit_refuses_capability_declarations_that_do_not_bound_the_mission(bad_cap):
    cls = {"ops.page_customer": ActionClass.EXTERNAL_COMMUNICATION}.get(bad_cap.name) or \
        next(c for c in ActionClass if CLASS_POLICY[c].grant in bad_cap.permissions)
    spec = to_mission_spec(_plan(REPRESENTATIVE[cls]), grants=ALL_GRANTS)
    rt = FakeRuntime([*DESK, bad_cap])
    with pytest.raises(AuthorityError, match="declarations"):
        submit_spec(spec, rt, bind=BIND)
    assert rt.calls == []


# ── submission: restricted to the bound capability, ordered, recorded, budgeted ──────────────────────
def _dep_plan(*kinds, deps=None):
    """A plan whose step i depends on the conditions of the steps listed in deps[i]."""
    deps = deps or {}
    steps = tuple(PlannedStep(action=CandidateAction(kind=k, deal_ref="d1", target_condition=f"C{i}",
                                                     verification_condition=f"C{i}"),
                              disposition=ActionDisposition.REQUEST_APPROVAL, priority_total=1.0, rationale="t",
                              depends_on=tuple(f"C{d}" for d in deps.get(i, ())), action_class=classify(k))
                  for i, k in enumerate(kinds))
    return DealClosePlan(prov=Provenance(provider="test"), deal_ref="d1", methodology="M",
                         autonomy=AutonomyLevel.POLICY_AUTHORIZED, steps=steps)


class _KwargsOnlyRuntime(FakeRuntime):
    def create_mission(self, goal, **kw):          # accepts anything, restricts nothing
        self.calls.append({"goal": goal, **kw})
        return SimpleNamespace(id="m", state="planning")


class _IgnoringRuntime(FakeRuntime):
    def create_mission(self, goal, *, allowed_capabilities=None, **kw):
        self.calls.append({"goal": goal, **kw})
        return SimpleNamespace(id="m", state="planning", allowed_capabilities=["desk.binding_commitment"])

    def cancel_mission(self, mission_id, reason=""):
        self.cancelled = mission_id


def test_submit_fails_closed_when_the_runtime_cannot_restrict_a_mission():
    spec = to_mission_spec(_plan(K.SEND_CONTRACT), grants=["deal_closing:binding_commitment"])
    rt = _KwargsOnlyRuntime()
    with pytest.raises(AuthorityError, match="allowed_capabilities"):
        submit_spec(spec, rt, bind=BIND)
    assert rt.calls == []
    rt = _IgnoringRuntime()
    research = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    with pytest.raises(AuthorityError, match="recorded"):
        submit_spec(research, rt, bind=BIND)
    assert rt.cancelled == "m"


def test_every_mission_is_restricted_to_its_bound_capability_and_its_undo():
    undo = _cap("desk.retract_email", ActionClass.EXTERNAL_COMMUNICATION)
    email = SimpleNamespace(**{**vars(_cap("desk.email", ActionClass.EXTERNAL_COMMUNICATION)),
                               "undo": "desk.retract_email"})
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ENGAGE_ECONOMIC_BUYER), grants=ALL_GRANTS)
    rt = FakeRuntime([*DESK, email, undo])
    submit_spec(spec, rt, bind={**BIND, "engage_economic_buyer": "desk.email"})
    assert [c["allowed_capabilities"] for c in rt.calls] == [["desk.research"], ["desk.email", "desk.retract_email"]]
    assert all(c["bind_selected"] is True for c in rt.calls)


def test_a_step_is_not_created_until_every_step_it_depends_on_succeeded():
    spec = to_mission_spec(_dep_plan(K.ADVANCE_LEGAL_REVIEW, K.SEND_CONTRACT, deps={1: (0,)}), grants=ALL_GRANTS)
    assert spec.steps[1]["depends_on"] == (0,)
    rt = FakeRuntime()
    (legal,) = submit_spec(spec, rt, bind=BIND)
    assert rt.calls[0]["inputs"]["action_class"] == "negotiation"
    assert advance_spec(spec, rt, bind=BIND) == ()                        # legal review still planning
    for st in ("running", "waiting_human", "failed", "cancelled"):
        legal.state = st
        assert advance_spec(spec, rt, bind=BIND) == ()
    assert len(rt.calls) == 1
    legal.state = "succeeded"
    (contract,) = advance_spec(spec, rt, bind=BIND)
    call = rt.calls[1]
    assert call["selected_capability"] == "desk.binding_commitment"
    assert call["inputs"]["depends_on"] == [{"step": 0, "kind": "advance_legal_review", "target": "C0",
                                             "status": "succeeded"}]
    assert "depends on step 0 advance_legal_review succeeded" in call["goal"]     # what the approver sees
    assert advance_spec(spec, rt, bind=BIND) == ()                        # created once


def test_the_same_spec_cannot_be_submitted_twice():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    rt = FakeRuntime()
    submit_spec(spec, rt, bind=BIND)
    rebuilt = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])   # same content, same root
    assert rebuilt.root == spec.root
    for again in (spec, rebuilt, pickle.loads(pickle.dumps(spec))):
        with pytest.raises(AuthorityError, match="already submitted"):
            submit_spec(again, rt, bind=BIND)
    with pytest.raises(AuthorityError, match="root"):                    # a forged root is not a new spec
        submit_spec(replace(spec, root="dcs_" + "0" * 24), rt, bind=BIND)
    assert len(rt.calls) == 1
    with pytest.raises(AuthorityError, match="submitted"):
        advance_spec(retry_spec(spec), rt, bind=BIND)                     # advance needs a submitted spec


def test_a_retry_re_creates_only_failed_steps_and_never_re_runs_succeeded_ones():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ENGAGE_ECONOMIC_BUYER, K.SEND_QUOTE), grants=ALL_GRANTS,
                           budget_usd=3.0)
    rt = FakeRuntime()
    done, failed, running = submit_spec(spec, rt, bind=BIND, allot_usd=1.5)     # keep 1.5 back for retries
    assert [c["budget"].usd for c in rt.calls] == [0.5] * 3
    done.state, failed.state, running.state = "succeeded", "failed", "running"
    assert advance_spec(spec, rt, bind=BIND) == ()          # the same spec never re-runs its failed step
    retry = retry_spec(spec)
    (again,) = submit_spec(retry, rt, bind=BIND, allot_usd=0.75)
    assert rt.calls[-1]["inputs"]["step"] == 1
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(retry, rt, bind=BIND)
    again.state = "succeeded"
    running.state = "cancelled"
    second = retry_spec(retry)
    (last,) = submit_spec(second, rt, bind=BIND)
    assert rt.calls[-1]["inputs"]["step"] == 2
    assert ledger_for(rt).spent(spec.root) == pytest.approx(3.0)       # 1.5 + 0.75 + 0.75: the whole budget
    with pytest.raises(AuthorityError, match="budget"):
        last.state = "failed"
        submit_spec(retry_spec(second), rt, bind=BIND)
    runs = ledger_for(rt).missions(spec.root)
    assert [len(runs[(k, t)]) for k, t in (("verify_claim", "C0"), ("engage_economic_buyer", "C1"),
                                          ("send_quote", "C2"))] == [1, 2, 2]


def test_budget_across_the_original_retries_and_derived_specs_never_exceeds_the_spec():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ENGAGE_ECONOMIC_BUYER, K.SEND_QUOTE), grants=ALL_GRANTS,
                           budget_usd=1.0)
    rt = FakeRuntime()
    with pytest.raises(AuthorityError, match="budget"):
        submit_spec(spec, rt, bind=BIND, allot_usd=0)
    missions = submit_spec(spec, rt, bind=BIND, allot_usd=0.4)
    for attempt in range(6):
        for m in missions:
            m.state = "failed"
        spec = retry_spec(spec) if attempt % 2 == 0 else delegate_spec(spec, to_agent=f"agent-{attempt}")
        try:
            missions = submit_spec(spec, rt, bind=BIND)
        except AuthorityError as exc:
            assert "budget" in str(exc)
            break
    total = sum(c["budget"].usd for c in rt.calls)
    assert total <= 1.0
    assert ledger_for(rt).spent(spec.root) == pytest.approx(total)


def test_shares_are_floored_so_they_never_sum_past_the_budget():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ESCALATE, K.ENGAGE_ECONOMIC_BUYER), grants=ALL_GRANTS,
                           budget_usd=1.0)
    rt = FakeRuntime()
    submit_spec(spec, rt, bind=BIND)
    shares = [c["budget"].usd for c in rt.calls]
    assert shares == [0.333333] * 3 and sum(shares) <= 1.0


def test_a_decomposed_step_keeps_the_order_of_the_steps_around_it():
    spec = to_mission_spec(_dep_plan(K.ADVANCE_LEGAL_REVIEW, K.SEND_CONTRACT, deps={1: (0,)}), grants=ALL_GRANTS)
    child = decompose_step(spec, 0, [{"kind": "verify_claim"}, {"kind": "follow_up_quote"}])
    assert [st["kind"] for st in child.steps] == ["verify_claim", "follow_up_quote", "send_contract"]
    assert [st["depends_on"] for st in child.steps] == [(), (0,), (1,)]
    assert child.steps[0]["action_class"] == "negotiation"           # never below the decomposed step
