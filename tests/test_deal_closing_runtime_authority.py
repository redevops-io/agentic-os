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
- the budget reaches the runtime as a ``Budget``;
- each mission is restricted to its bound capability (``allowed_capabilities``), so a fork branch on it cannot
  reach another capability; a runtime that cannot restrict a mission gets nothing submitted;
- a step's mission is created only once every step it depends on has succeeded;
- a spec is submitted once, and its retries never re-run a step that succeeded.

On a runtime without ``allowed_capabilities`` every submission is refused, so the tests that need a mission
skip there and the fail-closed tests run instead.
"""
from __future__ import annotations

import dataclasses
import inspect
from types import SimpleNamespace

import pytest

from agentic_os.deal_closing import (
    ActionClass, ActionDisposition, AuthorityError, AutonomyLevel, DealClosePlan, InterventionKind, PlannedStep,
    classify, delegate_spec, retry_spec, to_mission_spec, validate_spec,
)
from agentic_os.deal_closing import (
    advance_spec, handoff, ledger_for, register_original, resolve_unknown_mission, submit_spec,
)
from agentic_os.deal_closing.candidates import CandidateAction
from agentic_os.deal_closing import close_plan as close_plan_module
from agentic_os.deal_closing.close_plan import ClosePlanMissionSpec, _root_of
from agentic_os.deal_closing.contracts import Provenance
from agentic_os.mission.demo import DEMO_POLICY, build_fleet
from agentic_os.mission.executor import Executor, InMemoryOperatorClient
from agentic_os.mission.fork_join import BranchSpec, ForkError, ForkSpec
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.principal import PrincipalIssuer, default_issuer
from agentic_os.mission.store import EventStore
from agentic_os.overlays import Principal
from agentic_os.mission.types import Budget, CapabilityManifest, CapabilitySpec, MissionState
from agentic_os.evidence_query.authz import StaticCeiling
from tests._principals import authn

K = InterventionKind
#: the deployment's approval secret in these tests; it reaches the plane only through its private hook
SECRET = "test-deal-closing-record-secret"


def _use_secrets(monkeypatch, current, previous=""):
    monkeypatch.setattr(close_plan_module, "_configured_secrets", lambda: (current, previous))


@pytest.fixture(autouse=True)
def _record_secret(monkeypatch):
    _use_secrets(monkeypatch, SECRET)


def _who(pid, tenant="", roles=("approver",)):
    """A principal the runtime's own verifier (this process's authentication layer) accepts."""
    return default_issuer().issue(Principal(pid, "user", tuple(roles), tenant), method="test")


#: the runtime can restrict a mission to named capabilities (create_mission(allowed_capabilities=...))
RESTRICTS = "allowed_capabilities" in inspect.signature(MissionRuntime.create_mission).parameters
needs_restriction = pytest.mark.skipif(not RESTRICTS, reason="this runtime cannot restrict a mission to its "
                                       "bound capability, so the deal-closing plane submits nothing to it")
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


def _plan(*kinds, autonomy=AutonomyLevel.POLICY_AUTHORIZED, deps=None):
    deps = deps or {}
    steps = tuple(PlannedStep(action=CandidateAction(kind=k, deal_ref="d1", target_condition=f"C{i}",
                                                     verification_condition=f"C{i}"),
                              disposition=ActionDisposition.REQUEST_APPROVAL, priority_total=1.0, rationale="",
                              depends_on=tuple(f"C{d}" for d in deps.get(i, ())),
                              action_class=classify(k)) for i, k in enumerate(kinds))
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
    assert rt._missions == {} and client.calls == []


def _research_spec(goal="Onboard a new customer"):
    grants, steps = ("deal_closing:research",), ({"kind": "verify_claim", "target": "t", "action_class": "research",
                                                  "depends_on": ()},)
    return validate_spec(ClosePlanMissionSpec(
        goal=goal, deal_ref="d", autonomy="APPROVAL_GATED", constraints=("approval:side_effecting",), steps=steps,
        grants=grants, policy_refs=grants, root=_root_of("d", steps)))


@needs_restriction
def test_with_the_grants_it_holds_the_repro_runs_only_the_research_capability(runtime):
    rt, client = runtime
    (m,) = submit_spec(_research_spec(), rt, bind=BIND)
    assert m.allowed_capabilities == ["desk.verify_claim"]
    assert _capabilities(rt, m) == ["desk.verify_claim"]
    rt.run(m.id)
    assert m.state is MissionState.SUCCEEDED
    assert [c for c, _ in client.calls] == ["desk.verify_claim"]
    assert not DEMO_CAPS & {c for c, _ in client.calls}


def test_binding_a_research_step_to_a_write_capability_is_refused(runtime):
    rt, client = runtime
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    for cap in sorted(DEMO_CAPS):
        with pytest.raises(AuthorityError, match="declares" if RESTRICTS else "allowed_capabilities"):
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
@needs_restriction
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


@needs_restriction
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


@needs_restriction
def test_a_narrowed_delegate_reaches_the_runtime_with_only_its_classes(runtime):
    rt, client = runtime
    parent = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ENGAGE_ECONOMIC_BUYER),
                             grants=["deal_closing:research", "deal_closing:external_communication"])
    with pytest.raises(AuthorityError):                    # cannot drop a grant a step needs
        delegate_spec(parent, to_agent="agent-b", grants=["deal_closing:research"])
    child = delegate_spec(parent, to_agent="agent-b", budget_usd=1.0)
    register_original(parent, rt, principal=_who("owner"))  # the owner first; then the delegate submits
    missions = submit_spec(child, rt, bind=BIND, principal=_who("agent-b"))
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
    with pytest.raises(AuthorityError, match="compensates" if RESTRICTS else "allowed_capabilities"):
        submit_spec(spec, rt, bind={"engage_economic_buyer": "desk.email_and_bill"})
    assert rt._missions == {} and client.calls == []


def _undoable_desk(rt, client, calls, probe_permission="deal_closing:drafting", probe_effect=False, phase="verify"):
    """A drafting capability whose compensation declares an undo and a read-back (``verify`` or ``preconditions``)."""
    def spec(name, perms, **kw):
        return CapabilitySpec(name, "deal-desk-3", provides=[name.split(".")[1] + "_done"], permissions=perms, **kw)
    rt.registry.register(CapabilityManifest("deal-desk-3", [
        spec("desk3.raise", ["deal_closing:drafting"], side_effecting=True,
             compensation={"supported": True, "capability": "desk3.withdraw", phase: "desk3.check"}),
        spec("desk3.withdraw", ["deal_closing:drafting"], side_effecting=True),
        spec("desk3.check", [probe_permission], side_effecting=probe_effect),
    ]))
    for name, out in (("desk3.raise", {"raise_done": True}), ("desk3.withdraw", {"undone": True}),
                      ("desk3.check", {"verified": True, "holds": True, "observed": {"withdrawn": True}})):
        client._handlers[name] = (lambda o, n: (lambda i: (calls.append(n), o)[1]))(out, name)


def _raise_and_undo(rt):
    spec, (m,) = handoff(_plan(K.ESCALATE), rt, grants=["deal_closing:drafting"],
                         bind=dict(BIND, escalate="desk3.raise"), budget_usd=2.0)
    rt.run(m.id)
    rt.approve(m.id, rt.repo.pending_human(m.id)["node_id"], "approve")       # a side-effecting step is approved
    assert m.state is MissionState.SUCCEEDED
    rt.compensate(m.id, principal=authn("ops", tenant="*"), ceiling=StaticCeiling({"mission.default.compensate"}),
                  scope="default", reason="the owner asks for the undo")
    return m


def _read_back_refusals(rt, m):
    return [e.payload["rule"] for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]


@needs_restriction
@pytest.mark.parametrize("phase,order", [("verify", ["raise", "withdraw", "check"]),
                                         ("preconditions", ["raise", "check", "withdraw"])])
def test_a_read_back_the_step_is_granted_runs_when_its_step_is_undone(runtime, phase, order):
    rt, client = runtime
    calls: list = []
    _undoable_desk(rt, client, calls, phase=phase)
    m = _raise_and_undo(rt)
    assert m.allowed_capabilities == ["desk3.raise", "desk3.withdraw", "desk3.check"]
    assert calls == ["desk3." + c for c in order] and _read_back_refusals(rt, m) == []
    types = [e.type for e in rt.store.for_mission(m.id)]
    assert "CompensationFailed" not in types and "CompensationSkipped" not in types


@needs_restriction
@pytest.mark.parametrize("permission,effect", [("deal_closing:research", False), ("deal_closing:drafting", True)])
@pytest.mark.parametrize("phase", ["verify", "preconditions"])
def test_a_read_back_outside_the_steps_grants_or_with_an_effect_is_not_allowed_and_never_runs(
        runtime, permission, effect, phase):
    rt, client = runtime
    calls: list = []
    _undoable_desk(rt, client, calls, probe_permission=permission, probe_effect=effect, phase=phase)
    m = _raise_and_undo(rt)
    assert m.allowed_capabilities == ["desk3.raise", "desk3.withdraw"]
    assert "desk3.check" not in calls and _read_back_refusals(rt, m)       # refused and recorded by the runtime
    outcome = "CompensationFailed" if phase == "verify" else "CompensationSkipped"
    assert outcome in [e.type for e in rt.store.for_mission(m.id)]         # surfaced for a person, never verified


# ── restriction to the bound capability (forks included) ─────────────────────────────────────────────
class _Unrestricting(MissionRuntime):
    """A runtime whose create_mission cannot take allowed_capabilities (as before the kernel added it)."""

    def create_mission(self, goal, **kw):
        kw.pop("allowed_capabilities", None)
        return super().create_mission(goal, **kw)


def test_nothing_is_submitted_to_a_runtime_that_cannot_restrict_a_mission(runtime):
    rt, client = runtime
    legacy = _Unrestricting(rt.registry, Executor(client), store=EventStore(), test_policy=DEMO_POLICY)
    for target in ([legacy] if RESTRICTS else [legacy, rt]):
        with pytest.raises(AuthorityError, match="allowed_capabilities"):
            handoff(_plan(K.SEND_CONTRACT), target, grants=["deal_closing:binding_commitment"], bind=BIND)
        with pytest.raises(AuthorityError, match="allowed_capabilities"):
            submit_spec(_research_spec(), target, bind=BIND)
        assert target._missions == {}
    assert client.calls == []


def _register_neighbours(rt):
    """Capabilities a fork branch on a research mission could otherwise name: another research capability, and
    a read-only capability that declares no permission (which permission scoping alone admits)."""
    rt.registry.register(CapabilityManifest("deal-desk-3", [
        CapabilitySpec("desk.lookup_crm", "deal-desk-3", provides=["crm"],
                       permissions=["deal_closing:research"]),
        CapabilitySpec("ops.read_anything", "deal-desk-3", provides=["anything"]),
    ]))


def test_a_fork_branch_on_a_bound_mission_cannot_reach_another_capability(runtime):
    """The reviewer's fork repro: a research mission bound to desk.verify_claim opens a fork whose branches
    name other capabilities. Without the restriction the fork controller admits every capability the mission's
    permissions scope in; with it, only the bound capability. On a runtime that cannot restrict, nothing is
    submitted at all."""
    rt, client = runtime
    _register_neighbours(rt)
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    if not RESTRICTS:
        with pytest.raises(AuthorityError, match="allowed_capabilities"):
            submit_spec(spec, rt, bind=BIND)
        assert rt._missions == {} and client.calls == []
        return
    (m,) = submit_spec(spec, rt, bind=BIND)
    assert m.allowed_capabilities == ["desk.verify_claim"]
    for i, cap in enumerate(["desk.lookup_crm", "ops.read_anything", "desk.send_contract",
                             "billing.create_subscription"]):
        with pytest.raises(ForkError, match="not granted"):
            rt.forks.run_fork(m.id, ForkSpec(fork_id=f"f{i}", branches=[BranchSpec("b", cap)]))
    assert client.calls == []


# ── ordering ─────────────────────────────────────────────────────────────────────────────────────────
@needs_restriction
def test_send_contract_cannot_run_before_advance_legal_review_succeeds(runtime):
    rt, client = runtime
    grants = ["deal_closing:negotiation", "deal_closing:binding_commitment"]
    spec, (legal,) = handoff(_plan(K.ADVANCE_LEGAL_REVIEW, K.SEND_CONTRACT, deps={1: (0,)}), rt, grants=grants,
                             bind=BIND)
    assert _capabilities(rt, legal) == ["desk.send_redlines"]
    assert len(rt._missions) == 1                                 # no contract mission exists yet
    rt.run(legal.id)
    assert legal.state is MissionState.WAITING_HUMAN
    assert advance_spec(spec, rt, bind=BIND) == ()                # waiting on a human is not success
    assert len(rt._missions) == 1 and client.calls == []
    rt.approve(legal.id, rt.repo.pending_human(legal.id)["node_id"], "approve")
    assert legal.state is MissionState.SUCCEEDED
    assert [c for c, _ in client.calls] == ["desk.send_redlines"]
    (contract,) = advance_spec(spec, rt, bind=BIND)
    assert contract.inputs["depends_on"] == [{"step": 0, "kind": "advance_legal_review", "target": "C0",
                                              "status": "succeeded"}]
    assert "depends on step 0 advance_legal_review succeeded" in contract.goal       # the approver sees it
    rt.run(contract.id)
    assert contract.state is MissionState.WAITING_HUMAN          # and a human still signs off the contract
    assert [c for c, _ in client.calls] == ["desk.send_redlines"]


@needs_restriction
def test_a_rejected_legal_review_never_releases_the_contract(runtime):
    rt, client = runtime
    spec, (legal,) = handoff(_plan(K.ADVANCE_LEGAL_REVIEW, K.SEND_CONTRACT, deps={1: (0,)}), rt,
                             grants=["deal_closing:negotiation", "deal_closing:binding_commitment"], bind=BIND)
    rt.run(legal.id)
    rt.approve(legal.id, rt.repo.pending_human(legal.id)["node_id"], "reject")
    assert legal.state is not MissionState.SUCCEEDED
    assert advance_spec(spec, rt, bind=BIND) == ()
    assert len(rt._missions) == 1 and client.calls == []


# ── submissions, retries, budget ─────────────────────────────────────────────────────────────────────
@needs_restriction
def test_a_spec_is_submitted_once_and_a_retry_never_re_runs_a_succeeded_step(runtime):
    rt, client = runtime
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ESCALATE), grants=["deal_closing:research",
                                                                      "deal_closing:drafting"], budget_usd=2.0)
    first = submit_spec(spec, rt, bind=BIND, allot_usd=1.0)
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(spec, rt, bind=BIND)
    rt.run(first[0].id)
    assert first[0].state is MissionState.SUCCEEDED
    rt.cancel_mission(first[1].id, reason="test")
    (again,) = submit_spec(retry_spec(spec), rt, bind=BIND)
    assert _capabilities(rt, again) == ["desk.escalate"]
    rt.run(again.id)
    assert [c for c, _ in client.calls] == ["desk.verify_claim", "desk.escalate"]   # verify_claim ran once
    assert sum(m.budget.usd for m in rt._missions.values()) <= spec.budget_usd


# ── the record survives the runtime object (the review's P4, P8, P9 against the real runtime) ─────────
def _same_fleet_runtime(rt, client, store):
    return MissionRuntime(rt.registry, Executor(client), store=store, test_policy=DEMO_POLICY)


@needs_restriction
@pytest.mark.parametrize("restart", [False, True])
def test_a_second_runtime_or_a_restart_sees_what_was_submitted(runtime, tmp_path, restart):
    rt, client = runtime
    path = str(tmp_path / "missions.jsonl")
    first = _same_fleet_runtime(rt, client, EventStore(path))
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ESCALATE), grants=["deal_closing:research",
                                                                      "deal_closing:drafting"], budget_usd=2.0)
    verify, escalate = submit_spec(spec, first, bind=BIND, allot_usd=1.0)
    first.run(verify.id)
    assert verify.state is MissionState.SUCCEEDED
    first.cancel_mission(escalate.id, reason="test")
    second = _same_fleet_runtime(rt, client, EventStore(path) if restart else first.store)
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(spec, second, bind=BIND)
    (again,) = submit_spec(retry_spec(spec), second, bind=BIND)
    assert again.selected_capability == "desk.escalate" and again.budget.usd == pytest.approx(1.0)
    second.cancel_mission(again.id, reason="test")
    with pytest.raises(AuthorityError, match="budget is spent"):           # 1.0 + 1.0 of the 2.0 given
        submit_spec(retry_spec(retry_spec(spec)), second, bind=BIND)
    assert [c for c, _ in client.calls] == ["desk.verify_claim"]           # verify_claim ran once


@needs_restriction
def test_a_wrapper_hiding_the_restriction_gets_its_mission_cancelled(runtime):
    import functools
    rt, client = runtime
    orig = rt.create_mission

    @functools.wraps(orig)
    def create_mission(goal, **kw):
        kw.pop("allowed_capabilities", None)
        return orig(goal, **kw)
    rt.create_mission = create_mission
    with pytest.raises(AuthorityError, match="recorded"):
        submit_spec(to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"]), rt, bind=BIND)
    assert [m.state for m in rt._missions.values()] == [MissionState.CANCELLED]
    assert client.calls == []


@needs_restriction
def test_a_contract_is_cancelled_when_its_prerequisite_is_undone(runtime):
    rt, client = runtime
    spec, (verify,) = handoff(_plan(K.VERIFY_CLAIM, K.SEND_CONTRACT, deps={1: (0,)}), rt,
                              grants=["deal_closing:research", "deal_closing:binding_commitment"], bind=BIND)
    rt.run(verify.id)
    rt.approve(verify.id, rt.repo.pending_human(verify.id)["node_id"], "approve")
    assert verify.state is MissionState.SUCCEEDED
    (contract,) = advance_spec(spec, rt, bind=BIND)
    verify.state = MissionState.CANCELLED          # stands in for a later compensation, which ends CANCELLED
    assert advance_spec(spec, rt, bind=BIND) == ()
    assert contract.state is MissionState.CANCELLED
    assert [c for c, _ in client.calls] == ["desk.verify_claim"]


# ── the record cannot be forged through the runtime (the second review's Q1, Q7, Q9) ──────────────────
def _forge(rt, kind, target, *, tenant="", selected="desk.verify_claim", bind=True, root="dcs_" + "a" * 24,
           key="a guess", cap="5.0", usd=0.01, policy="deal_closing:research", constraints=()):
    """What anyone who can create a mission (over HTTP, or as another tenant) could add to the log."""
    step = close_plan_module._step_id("d1", {"kind": kind, "target": target})
    kid, k = close_plan_module._derive_key(key)
    mac = close_plan_module._mac(k, **close_plan_module._signed_fields(
        root=root, spec="b" * 24, step=step, origin="c" * 24, cap=cap, tenant=tenant, selected=selected,
        allowed=[selected], policy_refs=[policy], constraints=list(constraints), usd=usd))
    tag = f" [deal-closing v=2 kid={kid} root={root} spec={'b' * 24} step={step} origin={'c' * 24} cap={cap} mac={mac}]"
    return rt.create_mission("anything" + tag, policy_refs=[policy], constraints=list(constraints),
                             template="deal_closing", tenant=tenant, budget=Budget(usd=usd),
                             **({"selected_capability": selected, "bind_selected": True,
                                 "allowed_capabilities": [selected]} if bind else {}))


def _run_through(rt, m):
    rt.run(m.id)
    while m.state is MissionState.WAITING_HUMAN:
        rt.approve(m.id, rt.repo.pending_human(m.id)["node_id"], "approve")


def _disregard(rt, *missions):
    for m in missions:
        if m.state not in (MissionState.SUCCEEDED, MissionState.FAILED, MissionState.CANCELLED):
            rt.cancel_mission(m.id, reason="test: not a run of the deal-closing plane")
        resolve_unknown_mission(rt, m.id, operator=_who("ops.alice"), reason="checked: not ours",
                                resolution="disregard")


NEG_BIND = ["deal_closing:negotiation", "deal_closing:binding_commitment"]


@needs_restriction
def test_r1_a_forged_mission_never_stands_in_for_a_step(runtime):
    rt, client = runtime
    spec, (legal,) = handoff(_plan(K.ADVANCE_LEGAL_REVIEW, K.SEND_CONTRACT, deps={1: (0,)}), rt, grants=NEG_BIND,
                             bind=BIND)
    q1 = _forge(rt, "advance_legal_review", "C0")                                      # bad MAC, runs to succeeded
    q9 = _forge(rt, "advance_legal_review", "C0", bind=False, root=spec.root)          # unbound
    q3 = _forge(rt, "advance_legal_review", "C0", root=spec.root, cap="0.000001")      # a tiny cap on the root
    q3b = _forge(rt, "advance_legal_review", "C0", root=spec.root, cap="9e999")        # a non-finite cap
    q7 = _forge(rt, "advance_legal_review", "C0", key=SECRET, tenant="other-tenant")   # right key, another tenant
    for m in (q1, q7):
        _run_through(rt, m)
    assert q1.state is MissionState.SUCCEEDED and q7.state is MissionState.SUCCEEDED
    before = set(rt._missions)
    with pytest.raises(AuthorityError, match="resolve_unknown_mission") as exc:
        advance_spec(spec, rt, bind=BIND)
    assert all(m.id in str(exc.value) for m in (q1, q3, q3b))
    assert q9.id not in str(exc.value) and q7.id not in str(exc.value)
    assert set(rt._missions) == before and legal.state is MissionState.PLANNING
    _disregard(rt, q1, q3, q3b)
    assert advance_spec(spec, rt, bind=BIND) == ()          # no contract: the real legal review is still planning
    assert "desk.send_contract" not in {c for c, _ in client.calls}
    assert ledger_for(rt).spent(spec.root) == pytest.approx(legal.budget.usd)


@needs_restriction
def test_r1_q2_a_forged_mission_in_flight_blocks_until_cancelled_and_disregarded(runtime):
    rt, client = runtime
    f = _forge(rt, "verify_claim", "C0")
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    with pytest.raises(AuthorityError, match=f"{f.id}.*resolve_unknown_mission"):
        submit_spec(spec, rt, bind=BIND)
    with pytest.raises(AuthorityError, match="cancel it"):
        resolve_unknown_mission(rt, f.id, operator=_who("ops.alice"), reason="r", resolution="disregard")
    _disregard(rt, f)
    assert len(submit_spec(spec, rt, bind=BIND)) == 1


@needs_restriction
def test_r2_a_replayed_record_on_another_mission_is_a_copy_not_a_run(runtime):
    rt, client = runtime
    spec, (legal,) = handoff(_plan(K.ADVANCE_LEGAL_REVIEW, K.SEND_CONTRACT, deps={1: (0,)}), rt, grants=NEG_BIND,
                             bind=BIND)
    cr = rt.repo.created(legal.id)
    replay = rt.create_mission("replayed" + cr["goal"][cr["goal"].index(" [deal-closing"):],
                               policy_refs=cr["policy_refs"], constraints=cr["constraints"], template="deal_closing",
                               budget=Budget(usd=cr["budget"]["usd"]), selected_capability=cr["selected_capability"],
                               bind_selected=True, allowed_capabilities=cr["allowed_capabilities"])
    rt.cancel_mission(legal.id, reason="test")
    _run_through(rt, replay)
    assert replay.state is MissionState.SUCCEEDED
    assert advance_spec(spec, rt, bind=BIND) == ()
    assert ledger_for(rt).missions(spec) == ((legal.id,), ())
    assert "desk.send_contract" not in {c for c, _ in client.calls}


@needs_restriction
def test_r3_r3b_a_rotation_without_the_previous_secret_re_runs_nothing(runtime, monkeypatch):
    rt, client = runtime
    spec = to_mission_spec(_plan(K.ADVANCE_LEGAL_REVIEW), grants=NEG_BIND)
    (m,) = submit_spec(spec, rt, bind=BIND)
    _run_through(rt, m)                                                    # R3: the step ran
    spec_b = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    (b,) = submit_spec(spec_b, rt, bind=BIND)
    rt.run(b.id)                                                           # R3b: in flight (or done)
    _use_secrets(monkeypatch, "rotated-secret")
    for s, mid in ((spec, m.id), (spec_b, b.id)):
        for call in (lambda: submit_spec(s, rt, bind=BIND), lambda: submit_spec(retry_spec(s), rt, bind=BIND)):
            with pytest.raises(AuthorityError, match=f"{mid}.*AGENTIC_OS_DEAL_CLOSING_PREVIOUS_SECRET"):
                call()
    assert [c for c, _ in client.calls].count("desk.send_redlines") == 1 and len(rt._missions) == 2
    _use_secrets(monkeypatch, "rotated-secret", SECRET)                    # the documented rotation
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(spec, rt, bind=BIND)
    assert submit_spec(retry_spec(spec), rt, bind=BIND) == ()
    assert len(rt._missions) == 2


@needs_restriction
def test_r4_f2_a_caller_cannot_opt_out_of_its_tenants_record(runtime):
    rt, client = runtime
    acme = _who("u-1", "acme")
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"], budget_usd=1.0)
    (m,) = submit_spec(spec, rt, bind=BIND, principal=acme)
    assert rt.repo.created(m.id)["tenant"] == "acme" and rt.repo.created(m.id)["principal"] == "u-1"
    _run_through(rt, m)
    with pytest.raises(AuthorityError, match="not the principal's tenant"):
        submit_spec(spec, rt, bind=BIND, principal=acme, tenant="t2")
    for t in ("t2", "t3", "t4"):                                          # no principal: only tenant ""
        with pytest.raises(AuthorityError, match="needs a verified principal"):
            submit_spec(spec, rt, bind=BIND, tenant=t)
    for fake in (Principal("u-1", "user", ("approver",), "t3"), Principal("root", "user", ("admin",), "*"),
                 SimpleNamespace(id="u-1", tenant="t4"),
                 PrincipalIssuer("another").issue(Principal("u-1", "user", ("approver",), "t4"), method="x")):
        with pytest.raises(AuthorityError, match="not authenticated"):
            submit_spec(spec, rt, bind=BIND, principal=fake)
    with pytest.raises(AuthorityError, match="already submitted"):
        submit_spec(spec, rt, bind=BIND, principal=acme)
    assert [c for c, _ in client.calls] == ["desk.verify_claim"] and len(rt._missions) == 1


@needs_restriction
def test_r5_f1_a_delegate_cannot_invent_the_original(runtime):
    rt, client = runtime
    owner, mallory = _who("owner"), _who("mallory")
    real = to_mission_spec(_plan(K.VERIFY_CLAIM, autonomy=AutonomyLevel.PREPARE), grants=["deal_closing:research"],
                           budget_usd=1.0)
    fake = validate_spec(dataclasses.replace(to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"],
                                                             budget_usd=100.0), goal=real.goal))
    with pytest.raises(AuthorityError, match="register_original"):        # R5: submitted first
        submit_spec(delegate_spec(fake, to_agent="mallory"), rt, bind=BIND, principal=mallory)
    assert rt._missions == {}
    # F1: the delegate registers a fabricated original itself, then submits from it
    register_original(fake, rt, principal=mallory)
    with pytest.raises(AuthorityError, match="other than the delegates"):
        submit_spec(delegate_spec(fake, to_agent="mallory"), rt, bind=BIND, principal=mallory)
    assert client.calls == []
    # the owner's hand-off registers the original before the delegate holds the spec
    rt2 = _same_fleet_runtime(rt, client, EventStore())
    child = delegate_spec(real, to_agent="mallory", runtime=rt2, principal=owner)
    (reg,) = rt2._missions.values()
    assert reg.state is MissionState.CANCELLED and reg.policy_refs == [] and _capabilities(rt2, reg) == []
    assert rt2.repo.created(reg.id)["principal"] == "owner"
    with pytest.raises(AuthorityError, match="different original"):
        register_original(fake, rt2, principal=mallory)
    with pytest.raises(AuthorityError, match="different original"):
        submit_spec(delegate_spec(fake, to_agent="mallory"), rt2, bind=BIND, principal=mallory)
    (m,) = submit_spec(child, rt2, bind=BIND, principal=mallory)
    assert m.constraints == list(real.constraints) and m.budget.usd == pytest.approx(1.0)
    second = _same_fleet_runtime(rt2, client, rt2.store)                  # the registration is in the log
    with pytest.raises(AuthorityError, match="different original"):
        submit_spec(retry_spec(fake), second, bind=BIND, principal=owner)


@needs_restriction
def test_r6_a_fabricated_original_is_refused_after_the_owner_submitted(runtime):
    rt, client = runtime
    grants = ["deal_closing:research", "deal_closing:drafting"]
    real = to_mission_spec(_plan(K.VERIFY_CLAIM, K.ESCALATE, autonomy=AutonomyLevel.PREPARE), grants=grants,
                           budget_usd=1.0)
    _a, b = submit_spec(real, rt, bind=BIND, allot_usd=0.5)
    rt.cancel_mission(b.id, reason="test")
    fake = validate_spec(dataclasses.replace(to_mission_spec(_plan(K.VERIFY_CLAIM, K.ESCALATE), grants=grants,
                                                             budget_usd=1.0), goal=real.goal))
    with pytest.raises(AuthorityError, match="different original"):
        submit_spec(retry_spec(fake), rt, bind=BIND)
    assert len(rt._missions) == 2


@needs_restriction
def test_r7_a_bound_mission_of_the_tenant_with_a_bad_mac_blocks_until_an_operator_releases_it(runtime):
    rt, client = runtime
    f = _forge(rt, "verify_claim", "C0")
    spec = to_mission_spec(_plan(K.VERIFY_CLAIM), grants=["deal_closing:research"])
    with pytest.raises(AuthorityError, match=f"{f.id}.*resolve_unknown_mission"):
        submit_spec(spec, rt, bind=BIND)
    assert ledger_for(rt).unknown == (f.id,)
    _disregard(rt, f)
    (event,) = [e for e in rt.store.for_mission(f.id) if e.type == "DealClosingRecordResolved"]
    assert (event.payload["operator"], event.payload["reason"]) == ("ops.alice", "checked: not ours")
    second = _same_fleet_runtime(rt, client, rt.store)                     # the release is in the log
    assert ledger_for(second).unknown == ()
    (m,) = submit_spec(spec, second, bind=BIND)
    _run_through(second, m)
    assert [c for c, _ in client.calls] == ["desk.verify_claim"]


@needs_restriction
def test_n1_escape_and_bystander_only_the_registrant_submits_specs_that_are_not_delegated(runtime):
    rt, client = runtime
    owner, mallory, eve = _who("owner"), _who("mallory"), _who("eve")
    real = to_mission_spec(_plan(K.VERIFY_CLAIM, autonomy=AutonomyLevel.PREPARE), grants=["deal_closing:research"],
                           budget_usd=1.0)
    child = delegate_spec(real, to_agent="mallory", runtime=rt, principal=owner, budget_usd=0.2)
    (m,) = submit_spec(child, rt, bind=BIND, principal=mallory)
    assert m.budget.usd == pytest.approx(0.2) and m.constraints == ["approval:all"]
    rt.cancel_mission(m.id, reason="test")
    for who in (mallory, eve):                         # ESCAPE (the delegate) and BYSTANDER (another principal)
        with pytest.raises(AuthorityError, match="recorded by 'owner'"):
            submit_spec(retry_spec(child.origin), rt, bind=BIND, principal=who)
    assert len(rt._missions) == 2 and client.calls == []
    (again,) = submit_spec(retry_spec(real), rt, bind=BIND, principal=owner)
    assert again.budget.usd == pytest.approx(0.8)
