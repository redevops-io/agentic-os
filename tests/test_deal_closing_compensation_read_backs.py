"""Deal closing's compensation read-backs under the kernel's read-back rules (real Mission Runtime).

The deal-closing plane adds a step's compensation read-backs (``verify``, ``preconditions``) to the mission's
``allowed_capabilities`` when they declare no effect and the step's class grant covers them. The kernel then judges
each read-back with the forward gate's own decision, so these tests pin, on a real runtime:

- (a) under an ``approval:`` constraint (``approval:all`` from an autonomy level below APPROVAL_GATED, or
  ``approval:cap:<read-back>``) a read-back never runs unattended: the forward gate would hold it as a step, and as
  a read-back it is refused and surfaced for a person;
- (b) one within the grant runs when no approval is required (``approval:side_effecting`` does not gate a read-only
  step);
- (c) one outside the grant, or one with an effect, is refused and never runs;
- (d) a retry after a restart runs only the read-back again, never the undo;
- (e) missing or insufficient grants, a revoked grant and an expired approval still refuse the forward step.
"""
from __future__ import annotations

import dataclasses
import time

import pytest

from agentic_os.deal_closing import AuthorityError, AutonomyLevel, submit_spec, to_mission_spec
from agentic_os.evidence_query.authz import StaticCeiling
from agentic_os.mission.compensation_runner import attention_items
from agentic_os.mission.runtime import ApprovalError
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import CapabilityManifest, CapabilitySpec, MissionState, Node
from tests._principals import authn
from tests.test_deal_closing_runtime_authority import (  # noqa: F401 (runtime, _record_secret: fixtures)
    BIND, K, _plan, _record_secret, _same_fleet_runtime, needs_restriction, runtime,
)

BIND4 = dict(BIND, escalate="desk4.raise")
DRAFTING = ["deal_closing:drafting"]


def _desk(rt, client, calls, *, phase="verify", probe_permission="deal_closing:drafting", probe_effect=False,
          check_ok=lambda: True):
    """A drafting capability whose compensation declares an undo and one read-back (``phase``)."""
    def spec(name, perms, **kw):
        return CapabilitySpec(name, "deal-desk-4", provides=[name.split(".")[1] + "_done"], permissions=perms, **kw)
    rt.registry.register(CapabilityManifest("deal-desk-4", [
        spec("desk4.raise", DRAFTING, side_effecting=True,
             compensation={"supported": True, "capability": "desk4.withdraw", phase: "desk4.check"}),
        spec("desk4.withdraw", DRAFTING, side_effecting=True),
        spec("desk4.check", [probe_permission], side_effecting=probe_effect),
    ]))

    def check(_):
        calls.append("check")
        if not check_ok():
            raise RuntimeError("the record system did not answer")
        return {"verified": True, "holds": True, "observed": {"withdrawn": True}}
    client._handlers.update({"desk4.raise": lambda i: (calls.append("raise"), {"raise_done": True})[1],
                             "desk4.withdraw": lambda i: (calls.append("withdraw"), {"undone": True})[1],
                             "desk4.check": check})


def _raise(rt, *, autonomy=AutonomyLevel.POLICY_AUTHORIZED, constraints=(), grants=DRAFTING):
    spec = to_mission_spec(_plan(K.ESCALATE, autonomy=autonomy), grants=grants, budget_usd=2.0)
    if constraints:                                                    # a stronger approval constraint, never weaker
        spec = dataclasses.replace(spec, constraints=(*spec.constraints, *constraints))
    (m,) = submit_spec(spec, rt, bind=BIND4)
    rt.run(m.id)
    assert m.state is MissionState.WAITING_HUMAN                      # the side-effecting step waits for a person
    rt.approve(m.id, rt.repo.pending_human(m.id)["node_id"], "approve")
    assert m.state is MissionState.SUCCEEDED
    return m


def _undo(rt, m):
    rt.compensate(m.id, principal=authn("ops", tenant="*"), ceiling=StaticCeiling({"mission.default.compensate"}),
                  scope="default", reason="the owner asks for the undo")


def _forward_gate_holds(rt, m, capability):
    """Whether the forward gate would hold ``capability`` as a read-only step of this mission."""
    probe = Node(id="forward-probe", capability=capability, operator=rt.registry.get(capability).operator,
                 side_effecting=False)
    return bool(rt.policy_plane.decide(probe, rt._world(m.id), m, rt._plans[m.id].graph).required)


def _events(rt, m, kind):
    return [e.payload for e in rt.store.for_mission(m.id) if e.type == kind]


# ── (a) an approval: constraint: never unattended ────────────────────────────────────────────────────────────────────────
@needs_restriction
@pytest.mark.parametrize("phase", ["verify", "preconditions"])
@pytest.mark.parametrize("autonomy,constraints,token", [
    (AutonomyLevel.PREPARE, (), "approval:all"),                                         # the autonomy floor
    (AutonomyLevel.POLICY_AUTHORIZED, ("approval:cap:desk4.check",), "approval:cap:desk4.check"),
], ids=["approval_all", "approval_cap"])
def test_a_read_back_under_an_approval_constraint_never_runs_unattended(runtime, phase, autonomy, constraints, token):
    rt, client = runtime
    calls: list = []
    _desk(rt, client, calls, phase=phase)
    m = _raise(rt, autonomy=autonomy, constraints=constraints)
    assert token in m.constraints and "desk4.check" in m.allowed_capabilities   # the plane allowed the read-back
    assert _forward_gate_holds(rt, m, "desk4.check")                  # as a forward step it would wait for a person
    _undo(rt, m)
    assert "check" not in calls
    assert [r["rule"] for r in _events(rt, m, "ExecutionAuthorityRefused")] == ["probe_requires_approval"]
    assert not _events(rt, m, "CompensationVerified") and not _events(rt, m, "NodeCompensated")
    if phase == "verify":                                              # the undo ran; it is never read as verified
        assert calls == ["raise", "withdraw"] and _events(rt, m, "CompensationFailed")
    else:                                                              # unevaluable preconditions: the effect stays
        assert calls == ["raise"] and _events(rt, m, "CompensationSkipped")
    [item] = [i for i in attention_items(rt, m.id) if i["kind"].startswith("compensation_")]
    assert "probe_requires_approval" in item["why"]                   # surfaced for a person


# ── (b) within the grant, no approval required: it runs ──────────────────────────────────────────────────────────────
@needs_restriction
@pytest.mark.parametrize("phase,order", [("verify", ["raise", "withdraw", "check"]),
                                         ("preconditions", ["raise", "check", "withdraw"])])
def test_a_read_back_within_the_grant_runs_when_no_approval_is_required(runtime, phase, order):
    rt, client = runtime
    calls: list = []
    _desk(rt, client, calls, phase=phase)
    m = _raise(rt)
    assert m.constraints == ["approval:side_effecting"] and not _forward_gate_holds(rt, m, "desk4.check")
    _undo(rt, m)
    assert calls == order and not _events(rt, m, "ExecutionAuthorityRefused")
    assert _events(rt, m, "CompensationExecuted") and not _events(rt, m, "CompensationFailed")
    assert not _events(rt, m, "CompensationSkipped")
    if phase == "verify":
        assert _events(rt, m, "NodeCompensated")                       # verified by the read-back


# ── (c) outside the grant or with an effect: refused ─────────────────────────────────────────────────────────────────
@needs_restriction
@pytest.mark.parametrize("permission,effect", [("deal_closing:research", False), ("deal_closing:drafting", True)])
@pytest.mark.parametrize("phase", ["verify", "preconditions"])
def test_a_read_back_outside_the_grant_or_with_an_effect_is_refused(runtime, phase, permission, effect):
    rt, client = runtime
    calls: list = []
    _desk(rt, client, calls, phase=phase, probe_permission=permission, probe_effect=effect)
    m = _raise(rt)
    assert "desk4.check" not in m.allowed_capabilities
    _undo(rt, m)
    assert "check" not in calls and _events(rt, m, "ExecutionAuthorityRefused")
    assert not _events(rt, m, "NodeCompensated")


# ── (d) a retry after a restart: the read-back again, never the undo ────────────────────────────────────────────────
@needs_restriction
def test_a_retry_after_a_restart_runs_only_the_read_back_never_the_undo_again(runtime, tmp_path):
    rt, client = runtime
    path, calls, up = str(tmp_path / "missions.jsonl"), [], {"ok": False}
    first = _same_fleet_runtime(rt, client, EventStore(path))
    _desk(first, client, calls, check_ok=lambda: up["ok"])
    m = _raise(first)
    _undo(first, m)
    assert calls == ["raise", "withdraw", "check"] and _events(first, m, "CompensationFailed")
    up["ok"] = True                                                    # the record system answers again
    second = _same_fleet_runtime(rt, client, EventStore(path))         # a new process over the same log
    second.rehydrate(m.id)
    second.grant_resume(m.id, principal=authn("ops", tenant="*"), ceiling=StaticCeiling({"evidence.default.resume"}),
                        scope="default")
    _undo(second, second._missions[m.id])                              # the owner asks again
    assert calls == ["raise", "withdraw", "check", "check"]           # exactly one withdraw
    assert [e["attempt"] for e in _events(second, m, "CompensationExecuted")] == [1]
    assert _events(second, m, "NodeCompensated")


# ── (e) missing, insufficient, revoked or expired authority still refuses ───────────────────────────────────────────
@needs_restriction
@pytest.mark.parametrize("grants", [None, [], ["deal_closing:research"]])
def test_missing_or_insufficient_grants_refuse_and_create_nothing(runtime, grants):
    rt, client = runtime
    calls: list = []
    _desk(rt, client, calls)
    with pytest.raises(AuthorityError):
        _raise(rt, grants=grants)
    assert not rt._missions and calls == []


@needs_restriction
def test_a_revoked_grant_refuses_the_forward_step(runtime):
    rt, client = runtime
    calls: list = []
    _desk(rt, client, calls)
    (m,) = submit_spec(to_mission_spec(_plan(K.ESCALATE), grants=DRAFTING, budget_usd=2.0), rt, bind=BIND4)
    rt.change_policy(m.id, actor="owner", reason="the deal was paused", revoke=DRAFTING)
    rt.run(m.id)
    assert calls == [] and m.state is not MissionState.SUCCEEDED


@needs_restriction
def test_an_expired_approval_refuses_the_forward_step(runtime, monkeypatch):
    rt, client = runtime
    calls: list = []
    _desk(rt, client, calls)
    monkeypatch.setenv("AGENTIC_OS_APPROVAL_TTL_S", "0.05")
    (m,) = submit_spec(to_mission_spec(_plan(K.ESCALATE), grants=DRAFTING, budget_usd=2.0), rt, bind=BIND4)
    rt.run(m.id)
    assert m.state is MissionState.WAITING_HUMAN
    time.sleep(0.1)
    with pytest.raises(ApprovalError, match="expired"):
        rt.approve(m.id, rt.repo.pending_human(m.id)["node_id"], "approve")
    assert calls == [] and _events(rt, m, "ApprovalExpired")
