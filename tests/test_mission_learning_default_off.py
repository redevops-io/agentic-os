"""Mission LearningRouter: executor-health statistics are recorded, but by default they do not rewrite planning inputs.

The capability signal is executor-reported success (a node completed) or failure (it raised, reported a failure, or a
verifier rejected its result). It is not independently verified correctness and not owner utility, so by default it
must not flow back into ``CapabilitySpec.confidence`` (read by the cost model, simulator and plan selector) or into the
policy plane's risk score. ``LearningRouter(adaptive_confidence=True)`` / ``AGENTIC_OS_MISSION_ADAPTIVE_CONFIDENCE=1``
is the explicit research configuration that restores the write-back. See docs/MISSION_LEARNING_REVIEW.md.
"""
from __future__ import annotations

import pytest

from agentic_os.mission.executor import Executor, InMemoryOperatorClient
from agentic_os.mission.learning import ADAPTIVE_CONFIDENCE_ENV, LearningRouter
from agentic_os.mission.registry import CapabilityRegistry
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.simulator import simulate
from agentic_os.mission.types import (
    CapabilityManifest, CapabilitySpec, ExecutionIntent, IntentStep, MissionState,
)
from tests._grants import registry_grants


@pytest.fixture(autouse=True)
def _no_env_opt_in(monkeypatch):
    monkeypatch.delenv(ADAPTIVE_CONFIDENCE_ENV, raising=False)


def _charged_fleet():
    """Two providers for 'charged': A ranks first on declared metadata but always fails; B is reliable."""
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("provA", [CapabilitySpec(
        "provA.charge", "provA", provides=["charged"], side_effecting=True,
        estimated_value="high", permissions=[])]))
    reg.register(CapabilityManifest("provB", [CapabilitySpec(
        "provB.charge", "provB", provides=["charged"], side_effecting=True,
        estimated_value="medium", permissions=[])]))
    client = InMemoryOperatorClient({
        "provA.charge": lambda i: (_ for _ in ()).throw(RuntimeError("gateway down")),
        "provB.charge": lambda i: {"charge_id": "ch_1"},
    })
    return reg, client


class _ChargePlanner:
    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id,
                               steps=[IntentStep(outcome="charged", need="charge the customer")])


def _plan_fingerprint(rt, mid):
    """Everything planning decided for a mission: bindings, operators, approval flags and the projection."""
    plan = rt._plans[mid]
    nodes = [(n.capability, n.operator, n.produces, bool(n.approval_required)) for n in plan.graph.nodes]
    p = plan.projection
    return nodes, (p.expected_usd, p.expected_success, p.expected_latency_ms, p.expected_approvals, p.within_budget)


# ─── the default does not mutate confidence ──────────────────────────────────
def test_default_router_does_not_rewrite_capability_confidence():
    reg, client = _charged_fleet()
    rt = MissionRuntime(reg, Executor(client), planner=_ChargePlanner())
    assert rt.learning.adaptive_confidence is False
    declared = {c.name: c.confidence for c in reg.all()}
    m = rt.create_mission("charge", policy_refs=registry_grants(rt))
    rt.run(m.id)
    assert m.state == MissionState.FAILED
    assert {c.name: c.confidence for c in reg.all()} == declared


def test_default_router_offers_no_planning_confidence():
    reg, _ = _charged_fleet()
    lr = LearningRouter(reg)
    lr.record_capability("provA.charge", False)
    assert lr.capability_confidence("provA.charge") == 0.0      # observable
    assert lr.planning_confidence("provA.charge") is None       # not a planning input


# ─── opt-in does mutate it ────────────────────────────────────────────────────
def test_opt_in_constructor_rewrites_confidence_and_shifts_binding():
    reg, client = _charged_fleet()
    rt = MissionRuntime(reg, Executor(client), planner=_ChargePlanner(),
                        learning=LearningRouter(reg, adaptive_confidence=True))
    m1 = rt.create_mission("charge", policy_refs=registry_grants(rt))
    rt.run(m1.id)
    assert reg.get("provA.charge").confidence == 0.0
    assert rt.learning.planning_confidence("provA.charge") == 0.0
    m2 = rt.create_mission("charge", policy_refs=registry_grants(rt))
    assert rt._plans[m2.id].graph.nodes[0].capability == "provB.charge"


@pytest.mark.parametrize("value,expected", [("1", True), ("true", True), ("on", True), ("yes", True),
                                            ("", False), ("0", False), ("false", False), ("off", False)])
def test_env_opt_in_for_the_runtime_default_router(monkeypatch, value, expected):
    monkeypatch.setenv(ADAPTIVE_CONFIDENCE_ENV, value)
    reg, client = _charged_fleet()
    rt = MissionRuntime(reg, Executor(client), planner=_ChargePlanner())
    assert rt.learning.adaptive_confidence is expected
    rt.learning.record_capability("provA.charge", False)
    assert (reg.get("provA.charge").confidence == 0.0) is expected


def test_explicit_constructor_value_wins_over_env(monkeypatch):
    monkeypatch.setenv(ADAPTIVE_CONFIDENCE_ENV, "1")
    reg, _ = _charged_fleet()
    lr = LearningRouter(reg, adaptive_confidence=False)
    lr.record_capability("provA.charge", False)
    assert reg.get("provA.charge").confidence == 0.9


# ─── with the default, planner output is unchanged across repeated runs ───────
def test_default_planner_output_is_stable_across_repeated_runs():
    reg, client = _charged_fleet()
    rt = MissionRuntime(reg, Executor(client), planner=_ChargePlanner())
    prints, states = [], []
    for _ in range(4):
        m = rt.create_mission("charge", policy_refs=registry_grants(rt))
        prints.append(_plan_fingerprint(rt, m.id))
        rt.run(m.id)
        states.append(m.state)
    assert all(p == prints[0] for p in prints)
    assert prints[0][0][0][0] == "provA.charge"                   # declared metadata still decides the binding
    assert states == [MissionState.FAILED] * 4                    # ordinary execution: fails honestly, every time
    # ...and a fresh simulation of the same plan projects the same success as before any history
    m = rt.create_mission("charge", policy_refs=registry_grants(rt))
    assert simulate(rt._plans[m.id], m, reg, rt.policy).expected_success == prints[0][1][1]


# ─── the policy plane's risk score does not move with executor history by default ─
def _gate_fleet():
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("op", [CapabilitySpec(
        "op.act", "op", provides=["done"], side_effecting=True, confidence=0.3)]))
    client = InMemoryOperatorClient({"op.act": lambda i: {"ok": True}})
    return reg, client


class _ActPlanner:
    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id, steps=[IntentStep(outcome="done", need="do the thing")])


def _risk_after_approved_runs(rt, n):
    risks = []
    for _ in range(n):
        m = rt.create_mission("act", policy_refs=registry_grants(rt))
        rt.run(m.id)
        pending = rt.repo.pending_human(m.id)
        parks = [e["payload"] for e in rt.repo.timeline(m.id) if e["type"] == "NodeParked"]
        risks.append(parks[-1]["risk"] if parks else None)
        if pending:
            rt.approve(m.id, pending["node_id"], "approve")
        assert rt.repo.state(m.id) == MissionState.SUCCEEDED
    return risks


def test_default_dynamic_risk_gate_is_not_eroded_by_executor_success():
    reg, client = _gate_fleet()
    rt = MissionRuntime(reg, Executor(client), planner=_ActPlanner())
    risks = _risk_after_approved_runs(rt, 3)
    assert all(r is not None for r in risks)                       # gated every time
    assert all(r == risks[0] for r in risks)                       # same risk factors every time
    assert rt.learning.policy()["capability"]["op.act"] == 1.0    # health still recorded


def test_opt_in_lets_executor_success_lower_the_risk_score():
    """Documents what the research configuration does: approved successes raise the learned rate, which lowers the
    uncertainty and novelty terms of the next run's risk score."""
    reg, client = _gate_fleet()
    rt = MissionRuntime(reg, Executor(client), planner=_ActPlanner(),
                        learning=LearningRouter(reg, adaptive_confidence=True))
    first = _risk_after_approved_runs(rt, 1)[0]
    m = rt.create_mission("act", policy_refs=registry_grants(rt))
    second = rt.policy_plane.assess(rt._plans[m.id].graph.nodes[0], None, m, rt._plans[m.id].graph)
    assert second.uncertainty < first["uncertainty"] and second.novelty < first["novelty"]


def test_custom_learner_without_planning_confidence_keeps_the_older_reader():
    """A caller-supplied learner object that predates planning_confidence is an explicit configuration: honour it."""
    from agentic_os.mission.policy_decision import PolicyDecisionPlane

    class _Legacy:
        def capability_confidence(self, capability):
            return 0.2

    reg, _ = _gate_fleet()
    plane = PolicyDecisionPlane(reg, learning=_Legacy())
    assert plane._learned_confidence("op.act") == 0.2
    assert PolicyDecisionPlane(reg, learning=LearningRouter(reg))._learned_confidence("op.act") is None


# ─── executor-health stats are still recorded ────────────────────────────────
def test_executor_health_stats_still_recorded_by_default():
    reg, client = _charged_fleet()
    rt = MissionRuntime(reg, Executor(client), planner=_ChargePlanner())
    for _ in range(2):
        rt.run(rt.create_mission("charge", policy_refs=registry_grants(rt)).id)
    pol = rt.learning.policy()
    assert set(pol) == {"capability", "planning", "business", "verification"}
    assert pol["capability"]["provA.charge"] == 0.0
    assert len(pol["planning"]) == 1 and list(pol["planning"].values()) == [0.0]
    assert rt.learning.capability_confidence("provA.charge") == 0.0
    # the shadow-only P9b learners still observe as before
    assert rt.learners.routing.tbl.rate("charged", "provA.charge") == 0.0
    assert rt.learners.plans.tbl.subjects()
