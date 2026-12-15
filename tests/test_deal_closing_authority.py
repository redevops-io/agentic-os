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
import functools
from types import SimpleNamespace

import pytest

from agentic_os.agent_gateway.contracts import RiskTier
from agentic_os.deal_closing import (
    CLASS_POLICY, ActionClass, ActionDisposition, ApprovalScope, AuthorityError, AutomationBounds,
    AutomationGovernor, AutonomyLevel, ConditionState, DealClosePlan, InterventionKind, PlannedStep,
    UnknownActionClass, classify, compile_close_plan, decompose_step, delegate_spec, meddicc,
    retry_spec, to_mission_spec, validate_grants, validate_spec,
)
from agentic_os.deal_closing import (
    advance_spec, handoff, ledger_for, register_original, resolve_unknown_mission, submit_spec,
)
from agentic_os.deal_closing.close_plan import ClosePlanMissionSpec
from agentic_os.deal_closing import close_plan as close_plan_module
from agentic_os.mission.principal import PrincipalIssuer
from agentic_os.mission.types import Budget
from agentic_os.overlays import Principal

#: the deployment's approval secret in these tests; it reaches the plane only through its private hook
SECRET = "test-deal-closing-record-secret"
_CONFIGURED_SECRETS = close_plan_module._configured_secrets


def _use_secrets(monkeypatch, current, previous=""):
    monkeypatch.setattr(close_plan_module, "_configured_secrets", lambda: (current, previous))


@pytest.fixture(autouse=True)
def _record_secret(monkeypatch):
    _use_secrets(monkeypatch, SECRET)


#: the runtime's principal verifier in these tests (the authentication layer that issued every principal below)
ISSUER = PrincipalIssuer("deal-closing-tests")


def _who(pid, tenant="", roles=("approver",)):
    """A principal the runtime's verifier accepts."""
    return ISSUER.issue(Principal(pid, "user", tuple(roles), tenant), method="test")


OWNER = _who("owner")
OPS = _who("ops.alice")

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


class FakeStore:
    """The part of the mission log the deal-closing plane reads: the ids, oldest first, and appended events."""

    def __init__(self):
        self.created = {}
        self.missions = {}        # mission id -> its current state, as the log folds it
        self.events = []          # events appended after creation (an operator's resolution)

    def mission_ids(self):
        return list(self.created)

    def for_mission(self, mission_id):
        return [e for e in self.events if e.mission_id == mission_id]

    def append(self, type, mission_id, payload):
        ev = SimpleNamespace(type=type, mission_id=mission_id, payload=dict(payload), seq=len(self.events) + 1)
        self.events.append(ev)
        return ev


class FakeRepo:
    def __init__(self, rt):
        self.rt = rt

    def created(self, mission_id):
        return self.rt.store.created.get(mission_id, {})

    def state(self, mission_id):
        return self.rt.store.missions[mission_id].state


class FakeRuntime:
    def __init__(self, caps=DESK, store=None):
        self.calls = []
        self.cancelled = []
        self.registry = FakeRegistry(caps)
        self.store = store or FakeStore()
        self.repo = FakeRepo(self)
        self._missions = {}

    def principal_verifier(self):
        return ISSUER

    def create_mission(self, goal, *, allowed_capabilities=None, **kw):
        self.calls.append({"goal": goal, "allowed_capabilities": allowed_capabilities, **kw})
        mid = f"m{len(self.store.created) + 1}"
        m = SimpleNamespace(id=mid, state="planning", allowed_capabilities=list(allowed_capabilities or ()),
                            goal=goal)
        self._missions[mid] = self.store.missions[mid] = m
        self.store.created[mid] = {           # what MissionCreated records
            "goal": goal, "template": kw.get("template"), "budget": {"usd": kw["budget"].usd},
            "tenant": kw.get("tenant") or None, "policy_refs": list(kw.get("policy_refs") or []),
            "principal": getattr(kw.get("principal"), "id", kw.get("principal")) or None,
            "constraints": list(kw.get("constraints") or []),
            "selected_capability": kw.get("selected_capability", ""), "bind_selected": bool(kw.get("bind_selected")),
            **({"allowed_capabilities": list(allowed_capabilities)} if allowed_capabilities else {})}
        return m

    def cancel_mission(self, mission_id, reason=""):
        self.cancelled.append((mission_id, reason))
        self._missions[mission_id].state = "cancelled"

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
    register_original(parent, rt, principal=OWNER)              # a delegate submits only after the owner
    submit_spec(narrow, rt, bind=BIND, principal=_who("agent-b"))
    assert [c["policy_refs"] for c in rt.calls[1:]] == [["deal_closing:external_communication"],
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
        m = super().create_mission(goal, allowed_capabilities=allowed_capabilities, **kw)
        m.allowed_capabilities = self.records
        return m


class _ForgetfulRuntime(FakeRuntime):
    def create_mission(self, goal, *, allowed_capabilities=None, **kw):   # the log keeps a shortened goal
        m = super().create_mission(goal, allowed_capabilities=allowed_capabilities, **kw)
        self.store.created[m.id]["goal"] = goal[:40]
        return m


def test_submit_fails_closed_when_the_runtime_cannot_restrict_a_mission():
    spec = to_mission_spec(_plan(K.SEND_CONTRACT), grants=["deal_closing:binding_commitment"])
    rt = _KwargsOnlyRuntime()
    with pytest.raises(AuthorityError, match="allowed_capabilities"):
        submit_spec(spec, rt, bind=BIND)
    assert rt.calls == []
    research = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    for records in (["desk.binding_commitment"], None):          # a different list, or none at all
        rt = _IgnoringRuntime()
        rt.records = records
        with pytest.raises(AuthorityError, match="recorded"):
            submit_spec(research, rt, bind=BIND)
        assert [c[0] for c in rt.cancelled] == ["m1"]
    rt = _ForgetfulRuntime()
    with pytest.raises(AuthorityError, match="log"):
        submit_spec(research, rt, bind=BIND)
    assert [c[0] for c in rt.cancelled] == ["m1"]
    bare = FakeRuntime()
    del bare.repo
    with pytest.raises(AuthorityError, match="log"):
        submit_spec(research, bare, bind=BIND)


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
    assert [len(ids) for ids in ledger_for(rt).missions(spec)] == [1, 2, 2]


def test_budget_across_the_original_retries_and_derived_specs_never_exceeds_the_spec():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ENGAGE_ECONOMIC_BUYER, K.SEND_QUOTE), grants=ALL_GRANTS,
                           budget_usd=1.0)
    rt = FakeRuntime()
    with pytest.raises(AuthorityError, match="budget"):
        submit_spec(spec, rt, bind=BIND, allot_usd=0)
    missions = submit_spec(spec, rt, bind=BIND, allot_usd=0.4, principal=OWNER)
    for attempt in range(6):
        for m in missions:
            m.state = "failed"
        spec = retry_spec(spec) if attempt % 2 == 0 else delegate_spec(spec, to_agent=f"agent-{attempt}")
        try:
            missions = submit_spec(spec, rt, bind=BIND, principal=_who(spec.delegate) if spec.delegate else OWNER)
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


# ── the review's bypass probes (P1-P10) and follow-ups (F5-F7) ───────────────────────────────────────
LEGAL_THEN_CONTRACT = dict(deps={1: (0,)})


def _legal_contract(budget_usd=5.0):
    return to_mission_spec(_dep_plan(K.ADVANCE_LEGAL_REVIEW, K.SEND_CONTRACT, **LEGAL_THEN_CONTRACT),
                           grants=ALL_GRANTS, budget_usd=budget_usd)


def test_p1_a_forged_retry_cannot_drop_the_order():
    spec = _legal_contract()
    rt = FakeRuntime()
    (legal,) = submit_spec(spec, rt, bind=BIND)
    unordered = tuple({**dict(st), "depends_on": ()} for st in spec.steps)
    with pytest.raises(AuthorityError, match="origin"):           # a lineage without its original
        submit_spec(replace(spec, steps=unordered, lineage=("retry",), attempt=2), rt, bind=BIND)
    with pytest.raises(AuthorityError, match="must still come after"):
        submit_spec(replace(spec, steps=unordered, lineage=("retry",), attempt=2, origin=spec), rt, bind=BIND)
    other_origin = to_mission_spec(_dep_plan(K.ADVANCE_LEGAL_REVIEW, K.SEND_CONTRACT), grants=ALL_GRANTS)
    with pytest.raises(AuthorityError, match="origin"):           # an unordered origin has another root
        submit_spec(replace(spec, steps=unordered, lineage=("retry",), attempt=2, origin=other_origin), rt,
                    bind=BIND)
    assert len(rt.calls) == 1 and legal.state == "planning"


def test_p2_a_forged_root_or_budget_gets_nothing_more():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"], budget_usd=1.0)
    rt = FakeRuntime()
    (m,) = submit_spec(spec, rt, bind=BIND)
    m.state = "failed"
    with pytest.raises(AuthorityError):
        submit_spec(replace(spec, lineage=("retry",), attempt=2, root="dcs_" + "0" * 24, budget_usd=1000.0), rt,
                    bind=BIND)
    with pytest.raises(AuthorityError, match="larger budget"):
        submit_spec(replace(spec, lineage=("retry",), attempt=2, budget_usd=1000.0, origin=spec), rt, bind=BIND)
    rich = replace(spec, budget_usd=1000.0)                         # same steps: same root, a bigger budget
    assert rich.root == spec.root
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(rich, rt, bind=BIND)
    with pytest.raises(AuthorityError, match="different original"):   # a retry must derive from what ran
        submit_spec(retry_spec(rich), rt, bind=BIND)
    assert [c["budget"].usd for c in rt.calls] == [1.0]


def test_p3_the_same_steps_with_another_budget_goal_or_grant_order_are_the_same_spec():
    plan = _plan(K.VERIFY_CLAIM, K.ESCALATE)
    rt = FakeRuntime()
    first = to_mission_spec(plan, grants=["deal_closing:research", "deal_closing:drafting"], budget_usd=1.0)
    submit_spec(first, rt, bind=BIND)
    for again in (to_mission_spec(plan, grants=["deal_closing:research", "deal_closing:drafting"],
                                  budget_usd=1.000001),
                  to_mission_spec(plan, grants=["deal_closing:drafting", "deal_closing:research"], budget_usd=1.0),
                  to_mission_spec(plan, grants=ALL_GRANTS, budget_usd=1.0)):
        assert again.root == first.root
        with pytest.raises(AuthorityError, match="already submitted"):
            submit_spec(again, rt, bind=BIND)
    assert len(rt.calls) == 2


def test_p3_a_step_that_succeeded_never_runs_again_under_another_spec():
    rt = FakeRuntime()
    (verify,) = submit_spec(to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS), rt, bind=BIND)
    verify.state = "succeeded"
    other = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ESCALATE), grants=ALL_GRANTS)   # another root, same step
    assert other.root != rt.calls[0]["inputs"]["spec_root"]
    (escalate,) = submit_spec(other, rt, bind=BIND)              # only the step that has not run
    assert escalate.goal.split(": step ")[1].startswith("1 escalate")
    assert [c["selected_capability"] for c in rt.calls] == ["desk.research", "desk.drafting"]


def test_p4_the_record_is_read_from_the_log_not_kept_by_the_runtime_object():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ESCALATE), grants=ALL_GRANTS, budget_usd=2.0)
    rt = FakeRuntime()
    done, failed = submit_spec(spec, rt, bind=BIND, allot_usd=1.0)
    done.state, failed.state = "succeeded", "failed"
    restarted = FakeRuntime(store=rt.store)                      # a second runtime object, or after a restart
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(spec, restarted, bind=BIND)
    (again,) = submit_spec(retry_spec(spec), restarted, bind=BIND)
    assert restarted.calls[0]["selected_capability"] == "desk.drafting"
    assert restarted.calls[0]["budget"].usd == pytest.approx(1.0)  # what the first runtime left of the 2.0
    assert ledger_for(restarted).spent(spec.root) == pytest.approx(2.0)


def test_p5_p10_a_sub_step_cannot_move_to_another_target_or_duplicate_a_step():
    three = to_mission_spec(_dep_plan(K.ADVANCE_LEGAL_REVIEW, K.ADVANCE_LEGAL_REVIEW, K.SEND_CONTRACT,
                                      deps={1: (0,), 2: (1,)}), grants=ALL_GRANTS)
    for index, sub in ((1, {"kind": "advance_legal_review", "target": "C0"}),
                       (0, {"kind": "verify_claim", "target": "something_trivial"}),
                       (1, {"kind": "follow_up_quote", "target": "C0"})):
        with pytest.raises(AuthorityError, match="decomposed step's target"):
            decompose_step(three, index, [sub])
    # and a hand-made decomposition that moves the work is refused by the derivation check
    moved = replace(three, steps=(three.steps[0], {**dict(three.steps[1]), "kind": "follow_up_quote", "target": "C0"},
                                  three.steps[2]), lineage=("decompose:1",), origin=three)
    with pytest.raises(AuthorityError, match="must still come after"):
        validate_spec(moved)
    with pytest.raises(AuthorityError, match="share a kind and target"):
        decompose_step(three, 1, [{"kind": "follow_up_quote"}, {"kind": "follow_up_quote"}])
    clash = replace(three, steps=(three.steps[0], {**dict(three.steps[1]), "target": "C0"}, three.steps[2]))
    with pytest.raises(AuthorityError, match="share a kind and target"):
        validate_spec(clash)
    child = decompose_step(three, 1, [{"kind": "follow_up_quote"}])
    assert [(st["kind"], st["target"]) for st in child.steps] == [
        ("advance_legal_review", "C0"), ("follow_up_quote", "C1"), ("send_contract", "C2")]


def test_p6_a_spec_changed_after_submission_cannot_advance():
    original = _legal_contract()
    spec = retry_spec(original)
    rt = FakeRuntime()
    register_original(original, rt, principal=OWNER)
    (legal,) = submit_spec(spec, rt, bind=BIND, principal=OWNER)
    dict.__setitem__(spec.steps[1], "depends_on", ())             # bypass the read-only steps
    with pytest.raises(AuthorityError):
        advance_spec(spec, rt, bind=BIND, principal=OWNER)
    assert len(rt.calls) == 2                                      # the registration and the legal review


def test_p7_allotments_are_checked_and_never_exceed_the_spec():
    spec = to_mission_spec(_plan(K.SEND_CONTRACT), grants=["deal_closing:binding_commitment"], budget_usd=5.0)
    for bad in (float("nan"), float("inf"), -1, 0, True):
        with pytest.raises(AuthorityError, match="budget"):
            submit_spec(spec, FakeRuntime(), bind=BIND, allot_usd=bad)
    rt = FakeRuntime()
    submit_spec(spec, rt, bind=BIND, allot_usd=1e9)
    assert [c["budget"].usd for c in rt.calls] == [5.0]


def test_p8_a_wrapper_that_hides_the_restriction_is_caught_after_creation():
    rt = FakeRuntime()
    orig = rt.create_mission

    @functools.wraps(orig)
    def create_mission(goal, **kw):
        kw.pop("allowed_capabilities", None)
        return orig(goal, **kw)
    rt.create_mission = create_mission
    with pytest.raises(AuthorityError, match="recorded"):
        submit_spec(to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS), rt, bind=BIND)
    assert [c[0] for c in rt.cancelled] == ["m1"]


def test_p9_a_dependant_is_cancelled_when_its_dependency_no_longer_succeeded():
    spec = _legal_contract()
    rt = FakeRuntime()
    (legal,) = submit_spec(spec, rt, bind=BIND)
    legal.state = "succeeded"
    (contract,) = advance_spec(spec, rt, bind=BIND)
    legal.state = "cancelled"                                    # compensated after the contract was created
    assert advance_spec(spec, rt, bind=BIND) == ()
    assert contract.state == "cancelled" and rt.cancelled[-1][0] == contract.id


def test_f6_the_compensation_declared_in_a_spec_is_checked_like_undo():
    email = SimpleNamespace(**{**vars(_cap("desk.email", ActionClass.EXTERNAL_COMMUNICATION)),
                               "compensation": {"supported": True, "capability": "desk.binding_commitment"}})
    spec = to_mission_spec(_plan(K.ENGAGE_ECONOMIC_BUYER), grants=ALL_GRANTS)
    rt = FakeRuntime([*DESK, email])
    with pytest.raises(AuthorityError, match="compensates"):
        submit_spec(spec, rt, bind={**BIND, "engage_economic_buyer": "desk.email"})
    retract = _cap("desk.retract", ActionClass.EXTERNAL_COMMUNICATION)
    email.compensation = {"supported": True, "capability": "desk.retract"}
    rt = FakeRuntime([*DESK, email, retract])
    submit_spec(spec, rt, bind={**BIND, "engage_economic_buyer": "desk.email"})
    assert rt.calls[0]["allowed_capabilities"] == ["desk.email", "desk.retract"]


def test_f7_a_step_whose_compensation_failed_is_never_re_run():
    spec = to_mission_spec(_plan(K.ENGAGE_ECONOMIC_BUYER), grants=ALL_GRANTS)
    rt = FakeRuntime()
    (m,) = submit_spec(spec, rt, bind=BIND, allot_usd=1.0)
    m.state = "compensation_failed"
    assert submit_spec(retry_spec(spec), rt, bind=BIND) == ()
    assert len(rt.calls) == 1


# ── the second review's probes (Q1-Q9): the record cannot be forged ──────────────────────────────────
def _forge(rt, deal, kind, target, *, key="not-the-secret", root="dcs_" + "a" * 24, cap="5.0", tenant="",
           selected="desk.research", policy="deal_closing:research", constraints=(), usd=1.0, bind_selected=True,
           state="succeeded", spec_id="b" * 24, origin="c" * 24):
    """A mission someone else created with a deal-closing tag, as the HTTP API or another tenant could."""
    step = close_plan_module._step_id(deal, {"kind": kind, "target": target})
    fields = close_plan_module._signed_fields(root=root, spec=spec_id, step=step, origin=origin, cap=cap,
                                              tenant=tenant, selected=selected, allowed=[selected],
                                              policy_refs=[policy], constraints=list(constraints), usd=usd)
    kid, k = close_plan_module._derive_key(key)
    mac = close_plan_module._mac(k, **fields)
    tag = f" [deal-closing v=2 kid={kid} root={root} spec={spec_id} step={step} origin={origin} cap={cap} mac={mac}]"
    m = rt.create_mission("forged" + tag, policy_refs=[policy], constraints=list(constraints), template="deal_closing",
                          selected_capability=selected, bind_selected=bind_selected, allowed_capabilities=[selected],
                          budget=Budget(usd=usd), tenant=tenant)
    m.state = state
    return m


def _disregard(rt, *missions):
    for m in missions:
        resolve_unknown_mission(rt, m.id, operator=OPS, reason="not made by the deal-closing plane",
                                resolution="disregard")


def test_q7_q9_another_tenants_or_an_unbound_mission_is_ignored():
    spec = _legal_contract()
    rt = FakeRuntime()
    (legal,) = submit_spec(spec, rt, bind=BIND)
    _forge(rt, "d1", "advance_legal_review", "C0", key=SECRET, tenant="other-tenant")   # Q7: another tenant
    _forge(rt, "d1", "advance_legal_review", "C0", key=SECRET, bind_selected=False, state="failed")  # Q9: unbound
    _forge(rt, "d1", "advance_legal_review", "C0", bind_selected=False)                 # unbound, unsigned
    assert advance_spec(spec, rt, bind=BIND) == ()                     # the contract still waits on the real review
    assert legal.state == "planning"
    assert ledger_for(rt).unknown == ()
    assert [len(ids) for ids in ledger_for(rt).missions(spec)] == [1, 0]
    legal.state = "failed"
    (again,) = submit_spec(retry_spec(spec), rt, bind=BIND)             # re-created: no forged run counts
    assert again.allowed_capabilities == ["desk.negotiation"]


def test_q1_r7_a_bound_mission_of_the_tenant_no_key_verifies_blocks_until_an_operator_resolves_it():
    spec = _legal_contract()
    rt = FakeRuntime()
    (legal,) = submit_spec(spec, rt, bind=BIND)
    forged = [_forge(rt, "d1", "advance_legal_review", "C0"),                                   # Q1: bad MAC
              _forge(rt, "d1", "advance_legal_review", "C0", key=SECRET, policy="billing:write"),  # no class perm
              _forge(rt, "d1", "advance_legal_review", "C0", key=SECRET,
                     policy="deal_closing:negotiation")]                                         # below the floor
    ids = [m.id for m in forged]
    assert set(ledger_for(rt).unknown) == set(ids)
    for call in (lambda: advance_spec(spec, rt, bind=BIND), lambda: submit_spec(retry_spec(spec), rt, bind=BIND)):
        with pytest.raises(AuthorityError, match="resolve_unknown_mission") as exc:
            call()
        assert all(mid in str(exc.value) for mid in ids)
    assert legal.state == "planning" and len(rt.calls) == 4           # nothing created, nothing cancelled
    _disregard(rt, *forged)
    assert ledger_for(rt).unknown == ()
    assert advance_spec(spec, rt, bind=BIND) == ()                     # still waits on the real review
    legal.state = "succeeded"
    (contract,) = advance_spec(spec, rt, bind=BIND)
    assert contract.allowed_capabilities == ["desk.binding_commitment"]
    ev = rt.store.events[0]
    assert ev.type == "DealClosingRecordResolved" and ev.mission_id == ids[0]
    assert (ev.payload["operator"], ev.payload["reason"], ev.payload["resolution"]) == (
        "ops.alice", "not made by the deal-closing plane", "disregard")


def test_q2_a_forged_mission_in_flight_blocks_its_step_and_cannot_be_disregarded_until_it_ends():
    rt = FakeRuntime()
    f = _forge(rt, "d1", "verify_claim", "C0", state="planning")
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS)
    with pytest.raises(AuthorityError, match=f"{f.id}.*resolve_unknown_mission"):
        submit_spec(spec, rt, bind=BIND)
    assert len(rt.calls) == 1
    with pytest.raises(AuthorityError, match="cancel it"):
        _disregard(rt, f)
    rt.cancel_mission(f.id)
    _disregard(rt, f)
    assert len(submit_spec(spec, rt, bind=BIND)) == 1


def test_q3_a_forged_cap_under_the_root_blocks_it_and_once_resolved_spends_nothing():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS, budget_usd=1.0)
    rt = FakeRuntime()
    small = _forge(rt, "d1", "escalate", "Z", root=spec.root, cap="0.000001", state="planning")
    huge = _forge(rt, "d1", "escalate", "Y", root=spec.root, cap="9e999", key=SECRET, state="planning")  # non-finite
    with pytest.raises(AuthorityError, match="resolve_unknown_mission"):
        submit_spec(spec, rt, bind=BIND)
    with pytest.raises(AuthorityError, match="cannot be adopted"):
        resolve_unknown_mission(rt, huge.id, operator=OPS, reason="r", resolution="adopt")
    for m in (small, huge):
        rt.cancel_mission(m.id)
    _disregard(rt, small, huge)
    (m,) = submit_spec(spec, rt, bind=BIND, allot_usd=0.5)
    assert rt.calls[-1]["budget"].usd == 0.5
    total, s = 0.5, spec
    for _ in range(5):
        m.state = "failed"
        s = retry_spec(s)
        try:
            (m,) = submit_spec(s, rt, bind=BIND)
        except AuthorityError as exc:
            assert "budget is spent" in str(exc)
            break
        total += rt.calls[-1]["budget"].usd
    assert total <= 1.0 and ledger_for(rt).spent(spec.root) == pytest.approx(total)


def test_q4_the_first_submission_fixes_the_original_every_later_spec_must_carry():
    real = to_mission_spec(_plan(K.VERIFY_CLAIM, autonomy=AutonomyLevel.PREPARE), grants=ALL_GRANTS, budget_usd=1.0)
    fake = to_mission_spec(_plan(K.VERIFY_CLAIM, autonomy=AutonomyLevel.POLICY_AUTHORIZED), grants=ALL_GRANTS,
                           budget_usd=100.0)
    fake = validate_spec(replace(fake, goal=real.goal))
    assert fake.root == real.root and fake.constraints != real.constraints
    # Q4b / R6: the real original first; a retry of a fabricated, weaker original is refused
    rt = FakeRuntime()
    (m,) = submit_spec(real, rt, bind=BIND, allot_usd=0.5, principal=OWNER)
    m.state = "failed"
    with pytest.raises(AuthorityError, match="different original"):
        submit_spec(retry_spec(fake), rt, bind=BIND, principal=OWNER)
    with pytest.raises(AuthorityError, match="different original"):
        submit_spec(delegate_spec(fake, to_agent="mallory"), rt, bind=BIND, principal=_who("mallory"))
    (again,) = submit_spec(retry_spec(real), rt, bind=BIND, principal=OWNER)
    assert rt.calls[-1]["constraints"] == list(real.constraints)


def _real_and_fake():
    real = to_mission_spec(_plan(K.VERIFY_CLAIM, autonomy=AutonomyLevel.PREPARE), grants=ALL_GRANTS, budget_usd=1.0)
    fake = validate_spec(replace(to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS, budget_usd=100.0),
                                 goal=real.goal))
    assert fake.root == real.root and fake.constraints != real.constraints
    return real, fake


MALLORY, BOB = _who("mallory"), _who("bob")


def test_s2_r5_a_derived_spec_cannot_be_submitted_first_and_so_cannot_invent_the_original():
    real, fake = _real_and_fake()
    rt = FakeRuntime()
    for derived, who in ((delegate_spec(fake, to_agent="mallory"), MALLORY), (retry_spec(fake), MALLORY),
                         (delegate_spec(real, to_agent="bob"), BOB)):
        with pytest.raises(AuthorityError, match="register_original"):
            submit_spec(derived, rt, bind=BIND, principal=who)
    assert rt.calls == []
    # the owner registers the original: one record, no work, nothing a capability could run
    register_original(real, rt, principal=OWNER)
    (reg,) = rt.calls
    assert reg["policy_refs"] == [] and reg["constraints"] == ["approval:all"] and "selected_capability" not in reg
    assert rt.store.created["m1"]["principal"] == "owner"
    assert rt.cancelled == [("m1", "deal closing: a registration record only; it does no work")]
    register_original(real, rt, principal=OWNER)                   # the same original again: nothing new
    assert len(rt.calls) == 1
    with pytest.raises(AuthorityError, match="different original"):
        register_original(fake, rt, principal=MALLORY)
    with pytest.raises(AuthorityError, match="only an original"):
        register_original(retry_spec(real), rt, principal=OWNER)
    with pytest.raises(AuthorityError, match="different original"):
        submit_spec(delegate_spec(fake, to_agent="mallory"), rt, bind=BIND, principal=MALLORY)
    (m,) = submit_spec(delegate_spec(real, to_agent="bob"), rt, bind=BIND, principal=BOB)
    assert rt.calls[-1]["constraints"] == list(real.constraints) and rt.calls[-1]["budget"].usd == 1.0
    assert ledger_for(rt).spent(real.root) == pytest.approx(1.0)        # the registration spends nothing


def test_s2_submitting_the_original_registers_it():
    real = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS, budget_usd=1.0)
    rt = FakeRuntime()
    (m,) = submit_spec(real, rt, bind=BIND, allot_usd=0.5, principal=OWNER)
    register_original(real, rt, principal=OWNER)                   # already recorded by the submission
    assert len(rt.calls) == 1
    m.state = "failed"
    assert len(submit_spec(delegate_spec(real, to_agent="bob"), rt, bind=BIND, principal=BOB)) == 1


def test_f1_a_delegate_cannot_register_an_original_of_its_own_and_submit_from_it():
    real, fake = _real_and_fake()
    # the review's F1: no hand-off yet; the delegate registers a fabricated original itself
    rt = FakeRuntime()
    register_original(fake, rt, principal=MALLORY)
    with pytest.raises(AuthorityError, match="other than the delegates"):
        submit_spec(delegate_spec(fake, to_agent="mallory"), rt, bind=BIND, principal=MALLORY)
    with pytest.raises(AuthorityError, match="submitted by that delegate"):       # nor in someone else's name
        submit_spec(delegate_spec(fake, to_agent="eve"), rt, bind=BIND, principal=MALLORY)
    assert len(rt.calls) == 1                                      # only mallory's registration
    # the owner's hand-off registers the original first, so the fabricated one is refused
    rt = FakeRuntime()
    child = delegate_spec(real, to_agent="mallory", runtime=rt, principal=OWNER)
    assert rt.store.created["m1"]["principal"] == "owner"
    with pytest.raises(AuthorityError, match="different original"):
        register_original(fake, rt, principal=MALLORY)
    with pytest.raises(AuthorityError, match="different original"):
        submit_spec(delegate_spec(fake, to_agent="mallory"), rt, bind=BIND, principal=MALLORY)
    with pytest.raises(AuthorityError, match="submitted by that delegate"):
        submit_spec(child, rt, bind=BIND, principal=OWNER)
    with pytest.raises(AuthorityError, match="submitted by that delegate"):
        submit_spec(child, rt, bind=BIND)
    (m,) = submit_spec(child, rt, bind=BIND, principal=MALLORY)
    assert rt.calls[-1]["constraints"] == ["approval:all"] and rt.calls[-1]["budget"].usd == 1.0


def test_f1_the_hand_off_needs_the_owners_verified_principal():
    real, _fake = _real_and_fake()
    rt = FakeRuntime()
    unverified = (None, Principal("owner", "user", ("approver",), ""), SimpleNamespace(id="owner", tenant=""),
                  PrincipalIssuer("another-issuer").issue(Principal("owner", "user", ("approver",), ""), method="x"))
    for bad in (*unverified, MALLORY):                             # the delegate itself is not the owner either
        with pytest.raises(AuthorityError):
            delegate_spec(real, to_agent="mallory", runtime=rt, principal=bad)
    for bad in unverified:
        with pytest.raises(AuthorityError):
            register_original(real, rt, principal=bad)
    assert rt.calls == []
    # an original submitted without a principal names no owner, so nothing can be delegated from it
    (m,) = submit_spec(real, rt, bind=BIND, allot_usd=0.5)
    m.state = "failed"
    with pytest.raises(AuthorityError, match="other than the delegates"):
        submit_spec(delegate_spec(real, to_agent="bob"), rt, bind=BIND, principal=BOB)
    assert len(submit_spec(retry_spec(real), rt, bind=BIND)) == 1   # the owner's own retry is still accepted


def test_q5_an_origin_must_itself_be_an_original():
    r = retry_spec(to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS))
    with pytest.raises(AuthorityError, match="original"):
        validate_spec(replace(r, origin=r))


def test_q8_tag_text_in_the_deal_or_goal_is_not_read_as_the_record():
    evil = "d1 [deal-closing v=2 kid=" + "a" * 8 + " root=dcs_" + "c" * 24 + " spec=" + "d" * 24 + " step=" + \
           "e" * 24 + " origin=" + "f" * 24 + " cap=1e-9 mac=" + "0" * 64 + "]\n"
    plan = replace(_plan(K.VERIFY_CLAIM), deal_ref=evil)
    spec = to_mission_spec(plan, grants=ALL_GRANTS)
    rt = FakeRuntime()
    submit_spec(spec, rt, bind=BIND)
    (run,) = ledger_for(rt)._runs
    assert run.root == spec.root and run.cap == spec.budget_usd


def test_a_copy_of_a_signed_mission_is_not_a_second_run():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS, budget_usd=1.0)
    rt = FakeRuntime()
    (m,) = submit_spec(spec, rt, bind=BIND)
    call = dict(rt.calls[0])
    goal = call.pop("goal")
    rt.create_mission(goal, **call)                                # replays the signed record
    assert ledger_for(rt).spent(spec.root) == pytest.approx(1.0)
    assert [len(ids) for ids in ledger_for(rt).missions(spec)] == [1]


def test_the_record_is_scoped_by_tenant():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS)
    rt = FakeRuntime()
    acme, globex = _who("u1", "acme"), _who("u2", "globex")
    (a,) = submit_spec(spec, rt, bind=BIND, principal=acme)
    a.state = "succeeded"
    (b,) = submit_spec(spec, rt, bind=BIND, principal=globex)      # another tenant's deal "d1" is its own
    assert rt.calls[-1]["tenant"] == "globex"
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(spec, rt, bind=BIND, principal=acme)


def test_n3_only_this_roots_unstarted_runs_are_cancelled():
    rt = FakeRuntime()
    other = to_mission_spec(_dep_plan(K.ESCALATE, K.SEND_CONTRACT), grants=ALL_GRANTS)     # contract on C1, no deps
    _esc, contract = submit_spec(other, rt, bind=BIND)
    mine = _legal_contract()                                       # contract on C1 after a legal review on C0
    submit_spec(mine, rt, bind=BIND)
    assert contract.state == "planning" and rt.cancelled == []


def test_without_a_signing_secret_nothing_is_submitted(monkeypatch, tmp_path):
    monkeypatch.setattr(close_plan_module, "_configured_secrets", _CONFIGURED_SECRETS)   # the deployment's own
    monkeypatch.delenv("AGENTIC_OS_APPROVAL_SECRET", raising=False)
    monkeypatch.delenv(close_plan_module.PREVIOUS_SECRET_ENV, raising=False)
    monkeypatch.setenv("REDEVOPS_SECRETS_FILE", str(tmp_path / "absent.env"))
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS)
    rt = FakeRuntime()
    for call in (lambda: submit_spec(spec, rt, bind=BIND), lambda: register_original(spec, rt, principal=OWNER),
                 lambda: ledger_for(rt)):
        with pytest.raises(AuthorityError, match="AGENTIC_OS_APPROVAL_SECRET"):
            call()
    assert rt.calls == []
    monkeypatch.setenv("AGENTIC_OS_APPROVAL_SECRET", "from-the-deployment")
    (m,) = submit_spec(spec, rt, bind=BIND)
    assert ledger_for(rt).spent(spec.root) > 0
    _use_secrets(monkeypatch, SECRET)                              # another key, no previous one: unknown
    assert ledger_for(rt).unknown == (m.id,)


# ── the third review: rotation (S1), registration (S2), opting out (S3), the tenant guards (S4) ───────
def test_s3_no_entry_point_takes_a_secret():
    for fn in (submit_spec, advance_spec, handoff, ledger_for, register_original, resolve_unknown_mission):
        assert "secret" not in inspect.signature(fn).parameters, fn.__name__


def test_s1_the_tag_names_the_key_it_was_signed_with():
    rt = FakeRuntime()
    submit_spec(to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS), rt, bind=BIND)
    kid, _ = close_plan_module._derive_key(SECRET)
    assert f" [deal-closing v=2 kid={kid} " in rt.calls[0]["goal"]
    assert kid != close_plan_module._derive_key("another secret")[0] and len(kid) == 8


def test_s1_r3_r3b_after_a_rotation_without_the_previous_secret_nothing_is_re_run(monkeypatch):
    spec = to_mission_spec(_plan(K.ADVANCE_LEGAL_REVIEW), grants=ALL_GRANTS, budget_usd=1.0)
    for state in ("succeeded", "running"):                         # R3: it ran; R3b: it is in flight
        rt = FakeRuntime()
        _use_secrets(monkeypatch, SECRET)
        (m,) = submit_spec(spec, rt, bind=BIND)
        m.state = state
        _use_secrets(monkeypatch, "rotated-secret")
        for call in (lambda: submit_spec(spec, rt, bind=BIND), lambda: submit_spec(retry_spec(spec), rt, bind=BIND),
                     lambda: advance_spec(spec, rt, bind=BIND)):
            with pytest.raises(AuthorityError, match=f"{m.id}.*AGENTIC_OS_DEAL_CLOSING_PREVIOUS_SECRET"):
                call()
        assert len(rt.calls) == 1 and ledger_for(rt).unknown == (m.id,)


def test_s1_the_previous_secret_keeps_the_record_across_a_rotation(monkeypatch):
    spec = _legal_contract(1.0)
    rt = FakeRuntime()
    (legal,) = submit_spec(spec, rt, bind=BIND, allot_usd=0.5)
    _use_secrets(monkeypatch, "rotated-secret", SECRET)
    assert ledger_for(rt).unknown == () and ledger_for(rt).spent(spec.root) == pytest.approx(0.25)
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(spec, rt, bind=BIND)
    legal.state = "succeeded"
    (contract,) = advance_spec(spec, rt, bind=BIND)                # the old run counts; the new one is signed anew
    new_kid, _ = close_plan_module._derive_key("rotated-secret")
    assert f"kid={new_kid} " in rt.calls[-1]["goal"]
    _use_secrets(monkeypatch, "rotated-secret")                    # once the previous secret is dropped
    assert ledger_for(rt).unknown == (legal.id,)
    # a run signed with the previous key cannot be passed off as one of the current key
    created = rt.store.created[legal.id]
    old_kid = close_plan_module._derive_key(SECRET)[0]
    rt.store.created[legal.id] = {**created, "goal": created["goal"].replace(f"kid={old_kid}", f"kid={new_kid}")}
    close_plan_module._CREATED_CACHE.pop(rt.store, None)          # a log never changes; this test rewrites one
    _use_secrets(monkeypatch, "rotated-secret", SECRET)
    assert legal.id in ledger_for(rt).unknown


def test_s1_an_operator_can_adopt_a_run_the_old_key_signed(monkeypatch):
    spec = to_mission_spec(_plan(K.ADVANCE_LEGAL_REVIEW), grants=ALL_GRANTS, budget_usd=1.0)
    rt = FakeRuntime()
    (m,) = submit_spec(spec, rt, bind=BIND, allot_usd=0.5)
    m.state = "succeeded"
    _use_secrets(monkeypatch, "rotated-secret")
    with pytest.raises(AuthorityError, match="no registered original"):    # its registration is unread too
        resolve_unknown_mission(rt, m.id, operator=OPS, reason="ours, signed before the rotation",
                                resolution="adopt")
    register_original(spec, rt, principal=OWNER)                   # the owner records the original again
    resolve_unknown_mission(rt, m.id, operator=OPS, reason="ours, signed before the rotation",
                            resolution="adopt")
    led = ledger_for(rt)
    assert led.unknown == () and led.spent(spec.root) == pytest.approx(0.5) and led.submitted(spec)
    assert submit_spec(retry_spec(spec), rt, bind=BIND, principal=OWNER) == ()   # the step succeeded: never re-run
    with pytest.raises(AuthorityError, match="not an unknown"):     # nothing left to resolve
        resolve_unknown_mission(rt, m.id, operator=OPS, reason="again", resolution="disregard")


def test_s1_a_resolution_is_only_what_the_operator_path_signed(monkeypatch):
    rt = FakeRuntime()
    f = _forge(rt, "d1", "verify_claim", "C0", state="cancelled")
    rt.store.append("DealClosingRecordResolved", f.id, {"resolution": "disregard", "operator": "mallory",
                                                        "reason": "x", "kid": "0" * 8, "mac": "0" * 64})
    assert ledger_for(rt).unknown == (f.id,)
    _disregard(rt, f)
    assert ledger_for(rt).unknown == ()
    _use_secrets(monkeypatch, "rotated-secret")                    # the resolution is signed too
    assert ledger_for(rt).unknown == (f.id,)


def test_s1_f3_the_operator_path_refuses_what_it_should():
    rt = FakeRuntime()
    f = _forge(rt, "d1", "verify_claim", "C0", state="failed")
    mine = _forge(rt, "d1", "verify_claim", "C1", key=SECRET, state="failed",
                  root=to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS).root)
    ok = {"operator": OPS, "reason": "checked by hand", "resolution": "disregard"}
    hand_built = Principal("ops.alice", "user", ("admin",), "")
    for bad, match in [({"resolution": "release"}, "resolution must be"),
                       ({"operator": "ops.alice"}, "not authenticated"),             # a name is not an identity
                       ({"operator": hand_built}, "not authenticated"),
                       ({"operator": PrincipalIssuer("x").issue(hand_built, method="x")}, "not authenticated"),
                       ({"operator": _who("req", roles=("requester",))}, "may not resolve"),
                       ({"operator": _who("viewer", roles=("viewer",))}, "may not resolve"),
                       ({"operator": _who("both", roles=("approver", "requester"))}, "may not resolve"),
                       ({"operator": _who("ops.globex", "globex")}, "not an unknown"),   # another tenant's view
                       ({"reason": ""}, "reason"), ({"reason": "   "}, "reason"), ({"reason": "x" * 1001}, "reason")]:
        with pytest.raises(AuthorityError, match=match):
            resolve_unknown_mission(rt, f.id, **{**ok, **bad})
    for mid in (mine.id, "m404"):                                  # a verified run, or no mission at all
        with pytest.raises(AuthorityError, match="not an unknown"):
            resolve_unknown_mission(rt, mid, **ok)
    with pytest.raises(AuthorityError, match="not the principal's tenant"):
        resolve_unknown_mission(rt, f.id, tenant="globex", **ok)
    assert rt.store.events == []
    resolve_unknown_mission(rt, f.id, operator=_who("root", "*", roles=("admin",)), reason="checked",
                            resolution="disregard")              # an all-tenant admin acts for the tenant it names
    (ev,) = rt.store.events
    assert ev.payload["operator"] == "root" and ev.payload["operator_principal"]["method"] == "test"
    assert "proof" not in ev.payload["operator_principal"]
    assert "resolve" not in inspect.signature(submit_spec).parameters
    assert set(inspect.signature(advance_spec).parameters) == {"spec", "runtime", "bind", "tenant", "principal"}


def test_s3_f2_r4_only_a_verified_principal_chooses_a_tenant():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS, budget_usd=1.0)
    rt = FakeRuntime()
    acme = _who("u-acme", "acme")
    (m,) = submit_spec(spec, rt, bind=BIND, principal=acme)
    assert rt.calls[-1]["tenant"] == "acme" and rt.calls[-1]["principal"] is acme
    m.state = "succeeded"
    for call in (lambda: submit_spec(spec, rt, bind=BIND, principal=acme, tenant="t2"),
                 lambda: advance_spec(spec, rt, bind=BIND, principal=acme, tenant="t2"),
                 lambda: register_original(spec, rt, principal=acme, tenant="t2"),
                 lambda: ledger_for(rt, principal=acme, tenant="t2")):
        with pytest.raises(AuthorityError, match="not the principal's tenant"):
            call()
    # F2: without a verified principal only the single tenant "" is accepted
    for t in ("t3", "t4", "acme"):
        for call in (lambda: submit_spec(spec, rt, bind=BIND, tenant=t),
                     lambda: advance_spec(spec, rt, bind=BIND, tenant=t),
                     lambda: ledger_for(rt, tenant=t)):
            with pytest.raises(AuthorityError, match="needs a verified principal"):
                call()
    # a hand-built principal, an object with a tenant, or one another issuer signed is not an identity
    for fake in (Principal("u-acme", "user", ("approver",), "acme"), Principal("x", "user", ("admin",), "*"),
                 SimpleNamespace(id="u-acme", tenant="acme"), SimpleNamespace(tenant="*"),
                 PrincipalIssuer("x").issue(Principal("u-acme", "user", ("approver",), "t3"), method="x")):
        for t in ("", "t3", "t4"):
            with pytest.raises(AuthorityError, match="not authenticated"):
                submit_spec(spec, rt, bind=BIND, principal=fake, tenant=t)
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(spec, rt, bind=BIND, principal=acme, tenant="acme")
    assert len(rt.calls) == 1
    assert ledger_for(rt, principal=acme).submitted(spec) and not ledger_for(rt).submitted(spec)
    admin = _who("root", "*", roles=("admin",))                   # a verified all-tenant principal names the tenant
    assert ledger_for(rt, principal=admin, tenant="acme").submitted(spec)
    assert not ledger_for(rt, principal=admin, tenant="t3").submitted(spec)


class _UnverifyingRuntime(FakeRuntime):
    def principal_verifier(self):
        return PrincipalIssuer("someone-else")


def test_f2_the_runtimes_own_verifier_decides():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS)
    rt = _UnverifyingRuntime()
    with pytest.raises(AuthorityError, match="not authenticated"):
        submit_spec(spec, rt, bind=BIND, principal=OWNER)
    no_verifier = FakeRuntime()
    no_verifier.principal_verifier = None
    with pytest.raises(AuthorityError, match="cannot verify"):
        submit_spec(spec, no_verifier, bind=BIND, principal=OWNER)
    assert rt.calls == [] and no_verifier.calls == []


def test_f3_res_adopt_needs_a_registered_original_and_takes_its_original_and_cap():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ESCALATE), grants=ALL_GRANTS, budget_usd=1.0)
    rt = FakeRuntime()
    # a forged run under the spec's root, claiming another original and a cap of 1e9
    f = _forge(rt, "d1", "verify_claim", "C0", root=spec.root, cap="1000000000.0", origin="9" * 24, usd=0.25,
               state="succeeded")
    with pytest.raises(AuthorityError) as exc:
        submit_spec(spec, rt, bind=BIND, principal=OWNER)
    for claim in (f.id, f"root={spec.root}", "origin=" + "9" * 24, "cap=1000000000.0", "step="):
        assert claim in str(exc.value)                            # the operator sees what they would adopt
    with pytest.raises(AuthorityError, match="no registered original"):
        resolve_unknown_mission(rt, f.id, operator=OPS, reason="ours", resolution="adopt")
    register_original(spec, rt, principal=OWNER)                   # the root's original and cap: 1.0
    resolve_unknown_mission(rt, f.id, operator=OPS, reason="ours", resolution="adopt")
    (run,) = ledger_for(rt)._runs
    assert run.mission_id == f.id and run.adopted
    assert run.origin == close_plan_module._origin_digest(spec) and run.cap == 1.0       # RES-cap: clamped
    assert run.principal == "owner"
    # the adopted run counts as the verify step done and spends its share of the 1.0, never the tag's 1e9
    with pytest.raises(AuthorityError, match="already submitted"):     # the adopted run is under the root
        submit_spec(spec, rt, bind=BIND, principal=OWNER)
    (esc,) = submit_spec(retry_spec(spec), rt, bind=BIND, principal=OWNER)
    assert esc.allowed_capabilities == ["desk.drafting"]           # verify_claim is done
    assert rt.calls[-1]["budget"].usd == pytest.approx(0.75)
    esc.state = "failed"
    with pytest.raises(AuthorityError, match="budget is spent"):
        submit_spec(retry_spec(retry_spec(spec)), rt, bind=BIND, principal=OWNER)
    assert ledger_for(rt).spent(spec.root) == pytest.approx(1.0)


def test_f3_res_cap_an_adopted_run_never_sets_a_roots_cap_or_original(monkeypatch):
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS, budget_usd=1.0)
    rt = FakeRuntime()
    big = _forge(rt, "d1", "verify_claim", "C0", root=spec.root, cap="100.0", origin="9" * 24, usd=0.5,
                 state="failed")
    register_original(spec, rt, principal=OWNER)
    resolve_unknown_mission(rt, big.id, operator=OPS, reason="ours", resolution="adopt")
    (first,) = [e for e in close_plan_module._read_record(rt, close_plan_module._keys(), "").entries
                if e.root == spec.root][:1]
    assert first.cap == 1.0 and first.origin == close_plan_module._origin_digest(spec)
    m = submit_spec(retry_spec(spec), rt, bind=BIND, principal=OWNER)          # what is left of 1.0, not of 100
    assert rt.calls[-1]["budget"].usd == pytest.approx(0.5) and len(m) == 1
    # after a rotation without the previous secret the registration and the runs are unknown or unread; adopting
    # needs the owner to register again, and then the run takes that registration's cap
    _use_secrets(monkeypatch, "rotated-secret")
    run = m[0]
    run.state = "succeeded"
    with pytest.raises(AuthorityError, match="no registered original"):
        resolve_unknown_mission(rt, run.id, operator=OPS, reason="ours", resolution="adopt")
    register_original(spec, rt, principal=OWNER)
    resolve_unknown_mission(rt, run.id, operator=OPS, reason="ours", resolution="adopt")
    adopted = [r for r in ledger_for(rt)._runs if r.mission_id == run.id]
    assert adopted and adopted[0].cap == 1.0


def test_o1_a_resolution_copied_to_another_mission_with_the_same_goal_releases_nothing():
    rt = FakeRuntime()
    a = _forge(rt, "d1", "verify_claim", "C0", state="cancelled")
    b = _forge(rt, "d1", "verify_claim", "C0", state="cancelled")
    assert rt.store.created[a.id]["goal"] == rt.store.created[b.id]["goal"]
    _disregard(rt, a)
    (ev,) = rt.store.events
    rt.store.append(ev.type, b.id, ev.payload)                     # the same signed payload on b's stream
    assert ledger_for(rt).unknown == (b.id,)


def test_o6_the_record_reader_never_adopts_a_non_finite_cap():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS)
    rt = FakeRuntime()
    register_original(spec, rt, principal=OWNER)
    f = _forge(rt, "d1", "verify_claim", "C0", root=spec.root, cap="9e999", state="succeeded")
    keys = close_plan_module._keys()
    fields = close_plan_module._resolution_fields(mission_id=f.id, goal=rt.store.created[f.id]["goal"], tenant="",
                                                  resolution="adopt", operator="ops.alice", reason="r")
    rt.store.append("DealClosingRecordResolved", f.id, {"resolution": "adopt", "operator": "ops.alice",
                                                        "reason": "r", "kid": keys.kid,
                                                        "mac": close_plan_module._mac(keys.key, **fields)})
    assert ledger_for(rt).unknown == (f.id,)                       # a signed adopt does not make it a run


class _NotRecordingRuntime(FakeRuntime):
    """Creates the registration mission but its log does not hold what was asked for."""

    def __init__(self, mangle):
        super().__init__()
        self.mangle = mangle

    def create_mission(self, goal, *, allowed_capabilities=None, **kw):
        m = super().create_mission(goal, allowed_capabilities=allowed_capabilities, **kw)
        if "deal-closing-original" in goal:
            self.mangle(self.store.created, m.id)
        return m


@pytest.mark.parametrize("mangle", [
    lambda c, mid: c.__setitem__(mid, {}),                                       # not recorded
    lambda c, mid: c[mid].__setitem__("principal", None),                        # the registrant dropped
    lambda c, mid: c[mid].__setitem__("principal", "someone-else"),              # another registrant
    lambda c, mid: c[mid].__setitem__("tenant", "another-tenant"),                # recorded for another tenant
    lambda c, mid: c[mid].__setitem__("goal", c[mid]["goal"].replace("cap=5.0 ", "cap=6.0 ")),   # changed tag
])
def test_a6_a_runtime_that_does_not_record_the_registration_gets_none(mangle):
    rt = _NotRecordingRuntime(mangle)
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS)
    with pytest.raises(AuthorityError, match="does not hold the signed registration"):
        register_original(spec, rt, principal=OWNER)
    assert [mid for mid, _ in rt.cancelled] == ["m1"]
    with pytest.raises(AuthorityError, match="register_original"):
        submit_spec(delegate_spec(spec, to_agent="bob"), rt, bind=BIND, principal=BOB)


def _created(rt, mid):
    return dict(rt.store.created[mid])


def _signed_for(tenant, *, mac_tenant, omit_tenant=False):
    """A run's MissionCreated payload recorded for ``tenant`` whose MAC was made for ``mac_tenant`` (or over
    fields without the tenant at all), with no earlier original under its root."""
    rt = FakeRuntime()
    submit_spec(to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS), rt, bind=BIND,
                principal=_who("u", mac_tenant) if mac_tenant else None)
    created = _created(rt, "m1")
    kid, root, spec, step, origin, cap, _mac = close_plan_module._RUN_TAG.search(created["goal"]).groups()
    fields = close_plan_module._signed_fields(root=root, spec=spec, step=step, origin=origin, cap=cap,
                                              tenant=mac_tenant, selected=created["selected_capability"],
                                              allowed=created["allowed_capabilities"],
                                              policy_refs=created["policy_refs"],
                                              constraints=created["constraints"], usd=created["budget"]["usd"],
                                              principal=created["principal"])
    if omit_tenant:
        fields.pop("tenant", None)
    mac = close_plan_module._mac(close_plan_module._derive_key(SECRET)[1], **fields)
    created["goal"] = created["goal"][:-65] + mac + "]"
    created["tenant"] = tenant or None
    return created


def test_s4_each_tenant_guard_holds_on_its_own():
    keys = close_plan_module._keys()
    valid = close_plan_module._validated
    assert valid(_signed_for("acme", mac_tenant="acme"), keys, "acme") is not None       # the control
    # recorded for tenant B (globex) with a MAC made for tenant A (acme), read by A: the MAC verifies for A, so
    # only the recorded tenant catches it
    assert valid(_signed_for("globex", mac_tenant="acme"), keys, "acme") is None
    # the same payload read by B: the recorded tenant matches, so only the MAC's tenant catches it
    assert valid(_signed_for("globex", mac_tenant="acme"), keys, "globex") is None
    # a MAC over the fields without the tenant: the recorded tenant matches, so only the MAC catches it
    assert valid(_signed_for("acme", mac_tenant="acme", omit_tenant=True), keys, "acme") is None
    assert valid(_signed_for("", mac_tenant="", omit_tenant=True), keys, "") is None


def test_any_run_in_flight_blocks_the_step_not_only_the_latest():
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS, budget_usd=1.0)
    rt = FakeRuntime()
    (m,) = submit_spec(spec, rt, bind=BIND, allot_usd=0.5)            # in flight
    # a later signed run of the same step (by a holder of the secret) that failed does not unblock it
    _forge(rt, "d1", "verify_claim", "C0", key=SECRET, root=spec.root, state="failed",
           origin=close_plan_module._origin_digest(spec), cap=repr(1.0), usd=0.1)
    assert submit_spec(retry_spec(spec), rt, bind=BIND) == ()
    assert len(rt.calls) == 2                                      # the real run and the signed failed one


def test_s4_each_tenant_guard_holds_on_its_own_for_a_registration():
    keys = close_plan_module._keys()
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS)

    def registered(tenant, *, mac_tenant, omit_tenant=False):
        rt = FakeRuntime()
        register_original(spec, rt, principal=_who("owner", mac_tenant))
        created = _created(rt, "m1")
        kid, root, origin, cap, _mac = close_plan_module._ORIGINAL_TAG.search(created["goal"]).groups()
        fields = close_plan_module._original_fields(root=root, origin=origin, cap=cap, tenant=mac_tenant,
                                                    principal="owner")
        if omit_tenant:
            fields.pop("tenant", None)
        created["goal"] = created["goal"][:-65] + close_plan_module._mac(keys.key, **fields) + "]"
        created["tenant"] = tenant or None
        return created

    valid = close_plan_module._validated_original
    assert valid(registered("acme", mac_tenant="acme"), keys, "acme") is not None
    assert valid(registered("globex", mac_tenant="acme"), keys, "acme") is None
    assert valid(registered("globex", mac_tenant="acme"), keys, "globex") is None
    assert valid(registered("acme", mac_tenant="acme", omit_tenant=True), keys, "acme") is None


def test_f1_a_registration_names_its_registrant():
    """A registration signed with the right key but recorded without a principal (or with another one) is not a
    registration: the registrant is what a delegated spec is checked against."""
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=ALL_GRANTS)
    keys = close_plan_module._keys()
    origin, cap = close_plan_module._origin_digest(spec), repr(float(spec.budget_usd))
    rt = FakeRuntime()
    for recorded, signed in ((None, None), (None, "owner"), ("mallory", "owner")):
        mac = close_plan_module._mac(keys.key, **close_plan_module._original_fields(
            root=spec.root, origin=origin, cap=cap, tenant="", principal=signed))
        tag = f" [deal-closing-original v=2 kid={keys.kid} root={spec.root} origin={origin} cap={cap} mac={mac}]"
        m = rt.create_mission("x" + tag, constraints=["approval:all"], policy_refs=[], budget=Budget(usd=1.0),
                              template="deal_closing", principal=recorded)
        assert close_plan_module._validated_original(rt.store.created[m.id], keys, "") is None
    with pytest.raises(AuthorityError, match="register_original"):
        submit_spec(delegate_spec(spec, to_agent="bob"), rt, bind=BIND, principal=BOB)


def test_n1_escape_a_delegate_cannot_retry_the_original_to_get_its_full_authority():
    real, _fake = _real_and_fake()                                  # approval:all (PREPARE), $1.00
    rt = FakeRuntime()
    child = delegate_spec(real, to_agent="mallory", runtime=rt, principal=OWNER, budget_usd=0.2)
    (m,) = submit_spec(child, rt, bind=BIND, principal=MALLORY)
    assert rt.calls[-1]["budget"].usd == pytest.approx(0.2)
    m.state = "failed"
    for escape in (retry_spec(real), retry_spec(retry_spec(real)), retry_spec(child.origin)):
        with pytest.raises(AuthorityError, match="recorded by 'owner'"):
            submit_spec(escape, rt, bind=BIND, principal=MALLORY)
    with pytest.raises(AuthorityError):                            # the original itself: already submitted
        submit_spec(real, rt, bind=BIND, principal=MALLORY)
    assert len(rt.calls) == 2                                      # the registration and the $0.20 run
    (again,) = submit_spec(retry_spec(child), rt, bind=BIND, principal=MALLORY)   # its own spec, retried
    assert rt.calls[-1]["constraints"] == ["approval:all"]
    again.state = "failed"
    (own,) = submit_spec(retry_spec(real), rt, bind=BIND, principal=OWNER)       # the owner still can
    assert ledger_for(rt).spent(real.root) <= 1.0 + 1e-9


def test_n1_bystander_another_principal_of_the_tenant_cannot_use_the_owners_original():
    real = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ESCALATE), grants=ALL_GRANTS, budget_usd=1.0)
    eve = _who("eve")
    rt = FakeRuntime()
    register_original(real, rt, principal=OWNER)
    for call in (lambda: submit_spec(real, rt, bind=BIND, principal=eve),
                 lambda: submit_spec(retry_spec(real), rt, bind=BIND, principal=eve),
                 lambda: submit_spec(decompose_step(real, 0, [{"kind": "verify_claim"}]), rt, bind=BIND, principal=eve),
                 lambda: submit_spec(retry_spec(real), rt, bind=BIND)):                   # nor with no principal
        with pytest.raises(AuthorityError, match="recorded by 'owner'"):
            call()
    assert len(rt.calls) == 1
    verify, esc = submit_spec(real, rt, bind=BIND, principal=OWNER)
    with pytest.raises(AuthorityError, match="recorded by 'owner'"):
        advance_spec(real, rt, bind=BIND, principal=eve)
    assert len(rt.calls) == 3
