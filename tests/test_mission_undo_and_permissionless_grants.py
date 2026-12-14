"""Two execution-boundary rules (findings H1 and H2 of the deal-closing review).

H1: a capability that declares no permission is invisible to the planner (stage-1 scoping) and is refused at dispatch
unless the mission holds ``capability:<its name>``, side-effecting or not.

H2: an undo is a side effect, so it is held to the mission's grants and ``allowed_capabilities`` like a forward step: an
undo the mission may not use refuses the plan before the forward step runs (``compensation_not_granted``), and the check is
made again immediately before the undo is dispatched (``ExecutionAuthorityRefused``, phase ``compensate``).
"""
from __future__ import annotations

import pytest

from agentic_os.mission.executor import Executor, InMemoryOperatorClient
from agentic_os.mission.grants import ENV_WILDCARD_OPT_IN
from agentic_os.mission.registry import CapabilityRegistry, PolicyScopedRegistry
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import CapabilityManifest, CapabilitySpec, MissionState

from agentic_os.mission.types import ExecutionIntent, IntentStep

OPT_IN = "COMPENSATE_DECLARED"          # compensation is an explicit opt-in


class _Planner:
    def __init__(self, *outcomes):
        self.outcomes = outcomes

    def plan(self, mission_id, goal, context):
        steps, prev = [], []
        for o in self.outcomes:
            steps.append(IntentStep(outcome=o, need=f"do {o}", inputs_from=list(prev)))
            prev = [o]
        return ExecutionIntent(mission_id=mission_id, steps=steps)


@pytest.fixture(autouse=True)
def _no_wildcard(monkeypatch):
    monkeypatch.delenv(ENV_WILDCARD_OPT_IN, raising=False)


# ─── H1: a permissionless capability needs its own scope, in planning and at dispatch ────────────────────────────────
def _nuke_registry():
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("ops", [
        CapabilitySpec("ops.read", "ops", provides=["status"], permissions=["ops:read"]),
        CapabilitySpec("ops.nuke", "ops", provides=["nuked"], side_effecting=True),          # declares no permission
    ]))
    return reg


def test_stage1_scoping_hides_a_permissionless_side_effecting_capability_without_its_scope():
    reg = _nuke_registry()
    for grants in ([], ["ops:read"], ["ops:read", "capability:ops.read"]):
        scoped = PolicyScopedRegistry(reg, grants)
        assert scoped.get("ops.nuke") is None and scoped.providing("nuked") == []
        assert "ops.nuke" not in [c.name for c in scoped.all()]
        assert "ops.nuke" not in [c.name for c, _ in scoped.discover("nuke everything", k=5)]
    scoped = PolicyScopedRegistry(reg, ["capability:ops.nuke"])
    assert scoped.get("ops.nuke") is not None


def test_a_permissionless_side_effecting_capability_is_never_planned_or_run_without_its_scope():
    calls = []
    rt = MissionRuntime(_nuke_registry(), Executor(InMemoryOperatorClient({"ops.nuke": lambda i: calls.append("nuke") or {"nuked": True}})),
                        store=EventStore(), planner=_Planner("nuked"))
    m = rt.create_mission("nuke", policy_refs=["ops:read"])
    rt.run(m.id)
    assert m.state is MissionState.FAILED and calls == []
    blocked = [e.payload for e in rt.store.for_mission(m.id) if e.type == "MissionBlocked"]
    assert blocked and blocked[0]["reason"] == "no_permitted_plan"
    # with its explicit scope it can be planned (and then runs only through the usual gates)
    m2 = rt.create_mission("nuke", policy_refs=["capability:ops.nuke"])
    assert "MissionBlocked" not in [e.type for e in rt.store.for_mission(m2.id)]


# ─── H2: an undo is held to the mission's grants ─────────────────────────────────────────────────────────────────────
def _charge_world(fail_report=True):
    calls: list[str] = []

    def rec(name, out):
        def h(i):
            calls.append(name)
            if isinstance(out, Exception):
                raise out
            return out
        return h

    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("m", [
        CapabilitySpec("ops.charge", "ops", provides=["charged"], permissions=["ops:write"], side_effecting=True,
                       compensation={"supported": True, "capability": "billing.refund", "authorization_policy": "EVIDENCE_BOUND"}),
        CapabilitySpec("billing.refund", "billing", provides=[], permissions=["billing:write"], side_effecting=True),
        CapabilitySpec("ops.report", "ops", provides=["reported"], permissions=["ops:write"], side_effecting=True),
    ]))
    handlers = {"ops.charge": rec("ops.charge", {"charged": True, "executed": True}),
                "billing.refund": rec("billing.refund", {"refunded": True, "executed": True}),
                "ops.report": rec("ops.report", RuntimeError("downstream failed") if fail_report else {"reported": True})}
    rt = MissionRuntime(reg, Executor(InMemoryOperatorClient(handlers)), store=EventStore(), planner=_Planner("charged", "reported"))
    return rt, calls


def _drive(rt, m):
    rt.run(m.id)
    while m.state == MissionState.WAITING_HUMAN:
        rt.approve(m.id, rt.repo.pending_human(m.id)["node_id"])


def _blocked(rt, m):
    return [e.payload for e in rt.store.for_mission(m.id) if e.type == "MissionBlocked"]


def test_an_undo_on_a_billing_capability_the_mission_was_not_granted_refuses_the_plan():
    rt, calls = _charge_world()
    m = rt.create_mission("charge", policy_refs=["ops:write"], failure_policy=OPT_IN)
    _drive(rt, m)
    assert m.state is MissionState.FAILED and calls == []                     # not even the forward charge
    b = _blocked(rt, m)
    assert b and b[0]["reason"] == "compensation_not_granted" and "billing.refund" in b[0]["notes"][0]


def test_an_undo_outside_allowed_capabilities_refuses_the_plan():
    rt, calls = _charge_world()
    m = rt.create_mission("charge", policy_refs=["ops:write", "billing:write"], failure_policy=OPT_IN,
                          allowed_capabilities=["ops.charge", "ops.report"])
    _drive(rt, m)
    assert calls == [] and _blocked(rt, m)[0]["reason"] == "compensation_not_granted"


def test_a_granted_undo_runs():
    rt, calls = _charge_world()
    m = rt.create_mission("charge", policy_refs=["ops:write", "billing:write"], failure_policy=OPT_IN)
    _drive(rt, m)
    assert calls == ["ops.charge", "ops.report", "billing.refund"]


def test_the_undo_is_checked_again_at_dispatch():
    """The grants are read again immediately before the undo is sent: a mission whose grants no longer cover the undo leaves
    the effect in place (recorded) rather than running it."""
    rt, calls = _charge_world()
    m = rt.create_mission("charge", policy_refs=["ops:write", "billing:write"], failure_policy=OPT_IN)
    real = rt._grant_refusal

    def narrowed(mission, node):                                              # the grants as they are at the undo's dispatch
        if node.capability == "billing.refund":
            mission.policy_refs = ["ops:write"]
        return real(mission, node)
    rt._grant_refusal = narrowed
    _drive(rt, m)
    assert "billing.refund" not in calls and calls[:1] == ["ops.charge"]
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused and refused[-1]["phase"] == "compensate" and refused[-1]["capability"] == "billing.refund"
    assert refused[-1]["rule"] == "grant_denied"
    denied = [e.payload for e in rt.store.for_mission(m.id) if e.type == "CompensationDenied"]
    assert denied and denied[-1]["effect_remains"] is True


# ─── D1: forks of a bound mission use the bound capability only, and every fork dispatch is re-checked ───────────────
def _bound_world():
    from agentic_os.mission.planner import ExplicitCapabilityPlanner  # noqa: F401  (the runtime plans a bound mission with it)
    calls: list[str] = []
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("r", [
        CapabilitySpec("r.research", "r", provides=["research"], permissions=["r:read"]),
        CapabilitySpec("r.other", "r", provides=["other"], permissions=["r:read"], side_effecting=True),   # same permission
        CapabilitySpec("y.blast_email", "r", provides=["blast"], side_effecting=True),                       # no permission
    ]))
    handlers = {n: (lambda n: lambda i: calls.append(n) or {"ok": True})(n) for n in ("r.research", "r.other", "y.blast_email")}
    rt = MissionRuntime(reg, Executor(InMemoryOperatorClient(handlers)), store=EventStore())
    return rt, calls


def _fork(cap):
    from agentic_os.mission.fork_join import BranchSpec, ForkSpec, JoinSpec
    return ForkSpec("f1", [BranchSpec("b0", cap, inputs={})], JoinSpec("all", None, None, "fail", True))


@pytest.mark.parametrize("grants", [["r:read"], ["r:read", "capability:y.blast_email"]])
@pytest.mark.parametrize("cap", ["y.blast_email", "r.other"])
def test_a_fork_of_a_bound_mission_cannot_run_another_capability(grants, cap):
    """The #1129 repro: a side-effecting, permissionless y.blast_email (and a same-permission writer) in a fork of a bound
    research mission with approval:side_effecting. Refused when the fork is opened, whatever the grants."""
    from agentic_os.mission.fork_join import ForkError
    rt, calls = _bound_world()
    m = rt.create_mission("research", policy_refs=grants, selected_capability="r.research", bind_selected=True,
                          constraints=["approval:side_effecting"])
    with pytest.raises(ForkError, match="not granted"):
        rt.forks.run_fork(m.id, _fork(cap))
    assert calls == []


def test_the_bound_capability_alone_is_admitted_and_the_dispatch_check_refuses_anything_else():
    from types import SimpleNamespace
    rt, _ = _bound_world()
    m = rt.create_mission("research", policy_refs=["r:read", "capability:y.blast_email"], selected_capability="r.research",
                          bind_selected=True)
    scoped = rt._scoped(m)
    assert scoped.get("r.research") is not None and scoped.get("r.other") is None and scoped.get("y.blast_email") is None
    for cap in ("r.other", "y.blast_email"):           # the check made immediately before every dispatch, forks included
        res = rt._grant_refusal(m, SimpleNamespace(id="n", capability=cap, produces=""))
        assert res is not None and res.rule == "capability_not_allowed"
    assert rt._grant_refusal(m, SimpleNamespace(id="n", capability="r.research", produces="")) is None


def test_a_fork_of_a_mission_with_allowed_capabilities_uses_only_that_list():
    from agentic_os.mission.fork_join import ForkError
    rt, calls = _bound_world()
    m = rt.create_mission("research", policy_refs=["r:read", "capability:y.blast_email"], allowed_capabilities=["r.research"])
    for cap in ("r.other", "y.blast_email"):
        with pytest.raises(ForkError, match="not granted"):
            rt.forks.run_fork(m.id, _fork(cap))
    assert calls == []
