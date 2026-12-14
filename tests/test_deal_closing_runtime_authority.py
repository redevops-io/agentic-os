"""Deal closing against the real Mission Runtime (security regression).

The deal-closing checks are worth nothing if the runtime can execute more than the spec states. These tests
drive a real :class:`MissionRuntime` over the demo fleet (billing, support, books, compliance) plus a small
deal desk that declares one capability per action class, and prove what the runtime itself enforces:

- a spec cannot carry pass-through permissions (the reviewer's repro: a research spec that also handed the
  runtime ``billing:write``, ``support:write``, ``books:write`` and ``compliance:write``, after which the
  runtime planned and could run billing, onboarding, revenue and consent capabilities);
- each mission runs exactly the one capability bound to its step, and the runtime's own scoping refuses any
  capability outside the step class's permissions;
- external communication and binding commitments park for a human and nothing is sent;
- the budget reaches the runtime as a ``Budget``.
"""
from __future__ import annotations

import pytest

from agentic_os.deal_closing import (
    ActionClass, ActionDisposition, AuthorityError, AutonomyLevel, DealClosePlan, InterventionKind, PlannedStep,
    classify, delegate_spec, handoff, to_mission_spec, validate_spec,
)
from agentic_os.deal_closing.candidates import CandidateAction
from agentic_os.deal_closing.close_plan import ClosePlanMissionSpec, submit_spec
from agentic_os.deal_closing.contracts import Provenance
from agentic_os.mission.demo import DEMO_POLICY, build_fleet
from agentic_os.mission.executor import Executor, InMemoryOperatorClient
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import Budget, CapabilityManifest, CapabilitySpec, MissionState

K = InterventionKind
DEMO_CAPS = {"billing.create_subscription", "billing.cancel_subscription", "support.send_onboarding",
             "books.record_revenue", "books.reverse_entry", "compliance.file_consent"}
BIND = {"verify_claim": "desk.verify_claim", "escalate": "desk.escalate",
        "engage_economic_buyer": "desk.email_buyer", "advance_legal_review": "desk.send_redlines",
        "send_contract": "desk.send_contract"}


def _desk():
    def spec(name, cls, **kw):
        return CapabilitySpec(name, "deal-desk", provides=[name.split(".")[1] + "_done"],
                              permissions=[f"deal_closing:{cls.token}"], **kw)
    sent = {"side_effecting": True, "irreversible": True, "irreversible_note": "a message cannot be unsent"}
    return CapabilityManifest("deal-desk", [
        spec("desk.verify_claim", ActionClass.RESEARCH),
        spec("desk.escalate", ActionClass.DRAFTING),
        spec("desk.email_buyer", ActionClass.EXTERNAL_COMMUNICATION, **sent),
        spec("desk.send_redlines", ActionClass.NEGOTIATION, **sent),
        spec("desk.send_contract", ActionClass.BINDING_COMMITMENT, approval_required=True, **sent),
    ])


@pytest.fixture()
def runtime():
    reg, demo_client = build_fleet()
    reg.register(_desk())
    handlers = dict(demo_client._handlers)
    handlers.update({name: (lambda i: {"done": True}) for name in BIND.values()})
    client = InMemoryOperatorClient(handlers)
    rt = MissionRuntime(reg, Executor(client), store=EventStore(), test_policy=DEMO_POLICY)
    return rt, client


def _plan(*kinds, autonomy=AutonomyLevel.POLICY_AUTHORIZED):
    steps = tuple(PlannedStep(action=CandidateAction(kind=k, deal_ref="d1", target_condition="C",
                                                     verification_condition="C"),
                              disposition=ActionDisposition.REQUEST_APPROVAL, priority_total=1.0, rationale="",
                              action_class=classify(k)) for k in kinds)
    return DealClosePlan(prov=Provenance(provider="test"), deal_ref="d1", methodology="M", autonomy=autonomy,
                         steps=steps)


def _capabilities(rt, mission):
    plan = rt._plans.get(mission.id)
    return [n.capability for n in plan.graph.nodes] if plan else []


# ── the reviewer's repro ─────────────────────────────────────────────────────────────────────────────
def test_research_spec_cannot_hand_the_runtime_write_permissions(runtime):
    rt, client = runtime
    repro = ClosePlanMissionSpec(
        goal="Onboard a new customer", deal_ref="d", autonomy="APPROVAL_GATED",
        constraints=("approval:side_effecting",),
        steps=({"kind": "verify_claim", "target": "t", "action_class": "research"},),
        grants=("deal_closing:research", "billing:write", "support:write", "books:write", "compliance:write"),
        policy_refs=("deal_closing:research", "billing:write", "support:write", "books:write",
                     "compliance:write"))
    with pytest.raises(AuthorityError):
        validate_spec(repro)
    with pytest.raises(AuthorityError):
        submit_spec(repro, rt, bind=BIND)
    # with the grants it is allowed, the research mission plans and runs only the research capability
    spec = validate_spec(ClosePlanMissionSpec(**{**repro.__dict__, "grants": ("deal_closing:research",),
                                                 "policy_refs": ("deal_closing:research",)}))
    (m,) = submit_spec(spec, rt, bind=BIND)
    assert _capabilities(rt, m) == ["desk.verify_claim"]
    rt.run(m.id)
    assert m.state is MissionState.SUCCEEDED
    assert [c for c, _ in client.calls] == ["desk.verify_claim"]
    assert not DEMO_CAPS & {c for c, _ in client.calls}


def test_binding_a_research_step_to_a_write_capability_is_refused(runtime):
    rt, client = runtime
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    for cap in sorted(DEMO_CAPS):
        with pytest.raises(AuthorityError):
            submit_spec(spec, rt, bind={"verify_claim": cap})
    assert rt._missions == {} and client.calls == []


def test_the_runtime_itself_refuses_a_capability_outside_the_class_permissions(runtime):
    """Even a caller that skipped the deal-closing checks and asked the runtime directly, with the derived
    policy_refs, cannot get a write capability planned: stage-1 scoping refuses it."""
    rt, client = runtime
    for cap in ("billing.create_subscription", "desk.send_contract"):
        m = rt.create_mission("Advance deal d1", constraints=["approval:side_effecting"],
                              policy_refs=["deal_closing:research"], budget=Budget(usd=1.0),
                              selected_capability=cap, bind_selected=True)
        assert m.state is MissionState.FAILED and _capabilities(rt, m) == []
    assert client.calls == []


# ── each class at the runtime ────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("kind,ran", [(K.VERIFY_CLAIM, True), (K.ESCALATE, True),
                                      (K.ENGAGE_ECONOMIC_BUYER, False), (K.ADVANCE_LEGAL_REVIEW, False),
                                      (K.SEND_CONTRACT, False)])
def test_each_class_runs_exactly_its_capability_under_its_approval_floor(runtime, kind, ran):
    rt, client = runtime
    cls = classify(kind)
    spec, (m,) = handoff(_plan(kind), rt, grants=[f"deal_closing:{cls.token}"], bind=BIND, budget_usd=2.0)
    assert _capabilities(rt, m) == [BIND[kind.value]]
    assert isinstance(m.budget, Budget) and m.budget.usd == 2.0
    assert m.policy_refs == [f"deal_closing:{cls.token}"]
    rt.run(m.id)
    if ran:
        assert m.state is MissionState.SUCCEEDED
        assert [c for c, _ in client.calls] == [BIND[kind.value]]
    else:
        assert m.state is MissionState.WAITING_HUMAN          # a human decides before anything is sent
        assert client.calls == []


def test_a_binding_commitment_never_runs_unattended(runtime):
    rt, client = runtime
    spec, missions = handoff(_plan(K.VERIFY_CLAIM, K.SEND_CONTRACT), rt,
                             grants=["deal_closing:research", "deal_closing:binding_commitment"], bind=BIND)
    assert all(m.constraints == ["approval:all"] for m in missions)
    for m in missions:
        rt.run(m.id)
        assert m.state is MissionState.WAITING_HUMAN           # approval:all parks even the research step
    assert client.calls == []
    assert sum(m.budget.usd for m in missions) == pytest.approx(spec.budget_usd)


def test_a_narrowed_delegate_reaches_the_runtime_with_only_its_classes(runtime):
    rt, client = runtime
    parent = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ENGAGE_ECONOMIC_BUYER),
                             grants=["deal_closing:research", "deal_closing:external_communication"])
    with pytest.raises(AuthorityError):                    # cannot drop a grant a step needs
        delegate_spec(parent, to_agent="agent-b", grants=["deal_closing:research"])
    child = delegate_spec(parent, to_agent="agent-b", budget_usd=1.0)
    missions = submit_spec(child, rt, bind=BIND)
    assert [m.policy_refs for m in missions] == [["deal_closing:research"],
                                                 ["deal_closing:external_communication"]]
    assert sum(m.budget.usd for m in missions) == pytest.approx(1.0)


def test_a_capability_that_compensates_with_a_write_capability_is_refused(runtime):
    rt, client = runtime
    rt.registry.register(CapabilityManifest("deal-desk-2", [
        CapabilitySpec("desk.email_and_bill", "deal-desk-2", provides=["billed"], side_effecting=True,
                       undo="billing.cancel_subscription",
                       permissions=["deal_closing:external_communication"])]))
    spec = to_mission_spec(_plan(K.ENGAGE_ECONOMIC_BUYER), grants=["deal_closing:external_communication"])
    with pytest.raises(AuthorityError, match="compensates"):
        submit_spec(spec, rt, bind={"engage_economic_buyer": "desk.email_and_bill"})
    assert rt._missions == {} and client.calls == []
