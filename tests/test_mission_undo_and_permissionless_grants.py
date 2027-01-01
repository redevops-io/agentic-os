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
    """Read again immediately before the undo is sent: allowed_capabilities and the binding apply as they are now, so a mission
    whose allow-list no longer names the undo leaves the effect in place (recorded, a person decides) rather than running it."""
    rt, calls = _charge_world()
    m = rt.create_mission("charge", policy_refs=["ops:write", "billing:write"], failure_policy=OPT_IN)
    real = rt._grant_refusal

    def narrowed(mission, node, **kw):                                        # the allow-list as it is at the undo's dispatch
        if node.capability == "billing.refund":
            mission.allowed_capabilities = ["ops.charge", "ops.report"]
        return real(mission, node, **kw)
    rt._grant_refusal = narrowed
    _drive(rt, m)
    assert "billing.refund" not in calls and calls[:1] == ["ops.charge"]
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused and refused[-1]["phase"] == "compensate" and refused[-1]["capability"] == "billing.refund"
    assert refused[-1]["rule"] == "capability_not_allowed"
    denied = [e.payload for e in rt.store.for_mission(m.id) if e.type == "CompensationDenied"]
    assert denied and denied[-1]["effect_remains"] is True


# ─── the undo uses the grants recorded with its forward step's dispatch ─────────────────────────────────────────────
class _Plan2:
    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id, steps=[IntentStep(outcome="charged", need="charged"),
                                                             IntentStep(outcome="reviewed", need="reviewed")])


def _bill_world(store=None):
    """The review's repro: charge and refund share billing:write; the review that follows waits for a person."""
    calls: list[str] = []
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("bill", [
        CapabilitySpec("bill.charge", "bill", provides=["charged"], permissions=["billing:write"], side_effecting=True,
                       undo="bill.refund"),
        CapabilitySpec("bill.refund", "bill", permissions=["billing:write"], side_effecting=True),
        CapabilitySpec("bill.review", "bill", provides=["reviewed"], permissions=["billing:review"], approval_required=True),
    ]))
    h = {"bill.charge": lambda i: (calls.append("charge"), {"charged": True})[1],
         "bill.refund": lambda i: (calls.append("refund"), {"undone": True})[1],
         "bill.review": lambda i: (calls.append("review"), {"reviewed": True})[1]}
    rt = MissionRuntime(reg, Executor(InMemoryOperatorClient(h)), store=store or EventStore(), planner=_Plan2())
    return rt, calls


def _dispatches(rt, mid):
    return [e.payload for e in rt.store.for_mission(mid) if e.type in ("NodeDispatched", "BranchStarted")]


def test_a_retroactive_revoke_of_the_shared_permission_compensates_the_charge():
    rt, calls = _bill_world()
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    assert calls == ["charge"] and m.state is MissionState.WAITING_HUMAN
    assert sorted(_dispatches(rt, m.id)[0]["grants"]) == ["billing:review", "billing:write"]   # the snapshot, on the dispatch event
    rt.change_policy(m.id, actor="owner", reason="the charge was not allowed", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge", "refund"] and m.state is MissionState.FAILED
    assert "CompensationDenied" not in [e.type for e in rt.store.for_mission(m.id)]


def test_an_undo_never_uses_a_grant_added_after_its_forward_step_was_dispatched():
    """Dispatched under grants that were narrowed first, the undo stays bounded by that dispatch's own snapshot, even once
    the current grants would cover it again: a grant never reaches back to an earlier step's undo."""
    rt, calls = _bill_world()
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    real = rt.store.append

    def append(kind, mid, payload, *a, **kw):  # the grants in force when the charge was dispatched lacked billing:write
        if kind == "NodeDispatched":
            payload = {**payload, "grants": ["billing:review"]}
        return real(kind, mid, payload, *a, **kw)
    rt.store.append = append
    rt.run(m.id)
    rt.store.append = real
    assert calls == ["charge"] and _dispatches(rt, m.id)[0]["grants"] == ["billing:review"]
    rt.approve(m.id, rt.repo.pending_human(m.id)["node_id"], "reject", actor="owner")      # a reject compensates
    assert "refund" not in calls                                             # the current grants (billing:write) do not count
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused[-1]["phase"] == "compensate" and refused[-1]["rule"] == "grant_denied"
    assert "dispatch-time" in refused[-1]["reason"]


def test_after_a_restart_the_undo_uses_the_snapshot_recorded_in_the_log(tmp_path):
    from tests._service_resume import rehydrate_authorized
    path = str(tmp_path / "ev.jsonl")
    rt, calls = _bill_world(EventStore(path))
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    node = _dispatches(rt, m.id)[0]["node_id"]
    restarted, calls2 = _bill_world(EventStore(path))
    rehydrate_authorized(restarted, m.id)
    restarted.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    snap, why = restarted._grants_at_dispatch(m.id, node)
    assert sorted(snap) == ["billing:review", "billing:write"] and why == ""
    assert calls2 == ["refund"]                                              # read from the log, not the (revoked) current grants


def _bill_world_with_refund_scope(store=None):
    """bill.refund needs its own permission (billing:refund), so a mission can hold the charge without the refund."""
    calls: list[str] = []
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("bill", [
        CapabilitySpec("bill.charge", "bill", provides=["charged"], permissions=["billing:write"], side_effecting=True,
                       undo="bill.refund"),
        CapabilitySpec("bill.refund", "bill", permissions=["billing:refund"], side_effecting=True),
        CapabilitySpec("bill.review", "bill", provides=["reviewed"], permissions=["billing:review"], approval_required=True),
    ]))
    h = {"bill.charge": lambda i: (calls.append("charge"), {"charged": True})[1],
         "bill.refund": lambda i: (calls.append("refund"), {"undone": True})[1],
         "bill.review": lambda i: (calls.append("review"), {"reviewed": True})[1]}
    return MissionRuntime(reg, Executor(InMemoryOperatorClient(h)), store=store or EventStore(), planner=_Plan2()), calls


def test_the_snapshot_is_the_grants_in_force_when_a_rehydrate_narrowed_the_live_grants(tmp_path):
    """rehydrate(policy_refs=narrower) narrows the live grants without writing to the log. The forward step runs under the
    recorded AND the live grants, and that is what its dispatch records: the undo may not use billing:refund, which the
    live mission did not hold when the charge was sent."""
    from tests._service_resume import rehydrate_authorized
    path = str(tmp_path / "ev.jsonl")
    rt, _ = _bill_world_with_refund_scope(EventStore(path))
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:refund", "billing:review"], failure_policy=OPT_IN)
    restarted, calls = _bill_world_with_refund_scope(EventStore(path))
    rehydrate_authorized(restarted, m.id, ["billing:write", "billing:review"])
    restarted.run(m.id)
    assert calls == ["charge"]
    assert sorted(_dispatches(restarted, m.id)[0]["grants"]) == ["billing:review", "billing:write"]
    restarted.approve(m.id, restarted.repo.pending_human(m.id)["node_id"], "reject", actor="owner")
    assert "refund" not in calls
    refused = [e.payload for e in restarted.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused[-1]["phase"] == "compensate" and refused[-1]["rule"] == "grant_denied"


def test_a_snapshot_naming_a_grant_the_log_did_not_record_is_refused():
    """Defence in depth against a dispatch event written by something other than the runtime."""
    rt, calls = _bill_world()
    real = rt.store.append

    def append(kind, mid, payload, *a, **kw):
        if kind == "NodeDispatched":
            payload = {**payload, "grants": list(payload["grants"]) + ["billing:everything"]}
        return real(kind, mid, payload, *a, **kw)
    rt.store.append = append
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.store.append = real
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge"]
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused[-1]["rule"] == "undo_grants_malformed"


def test_the_snapshot_is_the_dispatch_that_produced_the_effect_not_a_later_one():
    """A later dispatch of the same node (a re-execution, after the success) is not the call whose effect is undone."""
    rt, calls = _bill_world()
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    node = _dispatches(rt, m.id)[0]["node_id"]
    rt.store.append("NodeDispatched", m.id, {"node_id": node, "capability": "bill.charge", "grants": ["billing:review"]})
    rt.store.append("NodeSucceeded", m.id, {"node_id": node, "capability": "bill.charge", "result": {"charged": True}})
    assert sorted(rt._grants_at_dispatch(m.id, node)[0]) == ["billing:review", "billing:write"]
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge", "refund"]


def _undo_node(rt, mid):
    from types import SimpleNamespace
    d = _dispatches(rt, mid)[0]
    return SimpleNamespace(id=d["node_id"], capability="bill.charge", undo="bill.refund")


def test_a_step_that_never_dispatched_gets_no_undo_authority():
    from types import SimpleNamespace
    rt, calls = _bill_world()
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    res = rt._undo_refusal(m, SimpleNamespace(id="never-sent", capability="bill.charge", undo="bill.refund"))
    assert res is not None and res.rule == "undo_never_dispatched"


def test_only_the_forward_capability_s_own_registered_undo_may_run():
    from types import SimpleNamespace
    rt, calls = _bill_world()
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    d = _dispatches(rt, m.id)[0]
    res = rt._undo_refusal(m, SimpleNamespace(id=d["node_id"], capability="bill.charge", undo="bill.review"))
    assert res is not None and res.rule == "undo_not_declared"
    assert rt._undo_refusal(m, _undo_node(rt, m.id)) is None


@pytest.mark.parametrize("snapshot,rule", [(None, "undo_grants_unrecorded"), ("billing:write", "undo_grants_malformed"),
                                           ([""], "undo_grants_malformed")])
def test_a_missing_or_malformed_snapshot_refuses_the_undo_and_asks_a_person(snapshot, rule):
    """A log written before grant snapshots (a mission in flight at the upgrade) or an unreadable one: the undo is refused,
    recorded, and the denial is a compensation intervention. Nothing falls back to the current grants."""
    from agentic_os.mission.compensation_runner import attention_items
    rt, calls = _bill_world()
    real = rt.store.append

    def append(kind, mid, payload, *a, **kw):
        if kind == "NodeDispatched":
            payload = {k: v for k, v in payload.items() if k != "grants"}
            if snapshot is not None:
                payload["grants"] = snapshot
        return real(kind, mid, payload, *a, **kw)
    rt.store.append = append
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge"]
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused[-1]["rule"] == rule and refused[-1]["phase"] == "compensate"
    items = attention_items(rt, m.id)
    assert any(i["kind"] == "compensation_denied" and rule in i["why"] for i in items), items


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


# ─── the dispatch check on every path: a concurrent wave and a fork branch ──────────────────────────────────────────
class _Parallel:
    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id, steps=[IntentStep(outcome="a", need="a"), IntentStep(outcome="b", need="b")])


def _wide_world():
    calls: list[str] = []
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("r", [CapabilitySpec("r.a", "r", provides=["a"], permissions=["r:read"]),
                                          CapabilitySpec("w.b", "r", provides=["b"], permissions=["w:read"])]))
    h = {"r.a": lambda i: calls.append("r.a") or {"a": 1}, "w.b": lambda i: calls.append("w.b") or {"b": 1}}
    rt = MissionRuntime(reg, Executor(InMemoryOperatorClient(h)), store=EventStore(), planner=_Parallel(), max_concurrency=4)
    m = rt.create_mission("g", policy_refs=["r:read", "w:read"])
    real = rt._recorded_grants          # the live mission holds a grant its log does not: only the log authorises
    rt._recorded_grants = lambda mid, events=None: [g for g in (real(mid, events) or []) if g != "w:read"]
    return rt, m, calls


def test_a_concurrent_wave_rechecks_each_node_against_the_recorded_grants():
    rt, m, calls = _wide_world()
    waves = []
    real = rt._execute_wave
    rt._execute_wave = lambda *a, **kw: waves.append([n.capability for n in a[3]]) or real(*a, **kw)
    rt.run(m.id)
    assert ["r.a", "w.b"] in waves                                            # both went to one concurrent wave
    assert "w.b" not in calls
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused and refused[0]["capability"] == "w.b" and refused[0]["rule"] == "grant_denied"


def test_a_fork_branch_is_rechecked_against_the_recorded_grants_at_dispatch():
    rt, m, calls = _wide_world()
    try:
        rt.forks.run_fork(m.id, _fork("w.b"))                                 # admitted on the live grants
    except Exception:  # noqa: BLE001 — the join may fail the fork; what matters is that nothing was sent
        pass
    assert "w.b" not in calls
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused and refused[0]["capability"] == "w.b" and refused[0]["rule"] == "grant_denied"


def test_a_fork_branch_dispatch_records_the_grants_in_force_too(tmp_path):
    """The fork/join path records the same snapshot as a serial dispatch: the recorded grants the live mission holds."""
    from types import SimpleNamespace
    from tests._service_resume import rehydrate_authorized
    path = str(tmp_path / "ev.jsonl")
    rt, _ = _bill_world_with_refund_scope(EventStore(path))
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:refund", "billing:review"], failure_policy=OPT_IN)
    restarted, calls = _bill_world_with_refund_scope(EventStore(path))
    rehydrate_authorized(restarted, m.id, ["billing:write", "billing:review"])
    try:
        restarted.forks.run_fork(m.id, _fork("bill.charge"))
    except Exception:  # noqa: BLE001 — the join outcome does not matter here; the dispatch record does
        pass
    started = [e.payload for e in restarted.store.for_mission(m.id) if e.type == "BranchStarted"]
    assert started and sorted(started[0]["grants"]) == ["billing:review", "billing:write"], started
    res = restarted._undo_refusal(restarted._missions[m.id],
                                  SimpleNamespace(id=started[0]["node_id"], capability="bill.charge", undo="bill.refund"))
    assert res is not None and res.rule == "grant_denied"


# ─── a retroactive revoke of capability:<name> is a violation of the permissionless step that ran under it ───────────
class _NukeThenReview:
    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id, steps=[IntentStep(outcome="nuked", need="nuked"),
                                                             IntentStep(outcome="reviewed", need="reviewed")])


def test_revoking_the_scope_of_a_completed_permissionless_side_effect_compensates_it():
    calls: list[str] = []
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("ops", [
        CapabilitySpec("ops.nuke", "ops", provides=["nuked"], side_effecting=True, undo="ops.unnuke"),    # declares no permission
        CapabilitySpec("ops.unnuke", "ops", side_effecting=True),
        CapabilitySpec("ops.review", "ops", provides=["reviewed"], permissions=["ops:review"], approval_required=True),
    ]))
    h = {"ops.nuke": lambda i: calls.append("nuke") or {"nuked": True},
         "ops.unnuke": lambda i: calls.append("unnuke") or {"undone": True},
         "ops.review": lambda i: calls.append("review") or {"reviewed": True}}
    rt = MissionRuntime(reg, Executor(InMemoryOperatorClient(h)), store=EventStore(), planner=_NukeThenReview())
    m = rt.create_mission("g", policy_refs=["capability:ops.nuke", "capability:ops.unnuke", "ops:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    assert calls == ["nuke"]
    rt.change_policy(m.id, actor="owner", reason="that was not allowed", revoke=["capability:ops.nuke"], retroactive=True)
    violations = [e.payload for e in rt.store.for_mission(m.id) if e.type == "PolicyViolationDetected"]
    assert violations and violations[0]["revoked"] == ["capability:ops.nuke"]
    assert calls == ["nuke", "unnuke"] and m.state is MissionState.FAILED


# ─── compensation read-backs (verify, preconditions) are held to the step's grants too ──────────────────────────────
def _audit_world(comp_extra, audit_side_effecting=False):
    """bill.charge's compensation declares a read-back, bill.audit, that needs billing:audit."""
    calls: list[str] = []
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("bill", [
        CapabilitySpec("bill.charge", "bill", provides=["charged"], permissions=["billing:write"], side_effecting=True,
                       compensation={"supported": True, "capability": "bill.refund", **comp_extra}),
        CapabilitySpec("bill.refund", "bill", permissions=["billing:write"], side_effecting=True),
        CapabilitySpec("bill.audit", "bill", permissions=["billing:audit"], side_effecting=audit_side_effecting),
        CapabilitySpec("bill.review", "bill", provides=["reviewed"], permissions=["billing:review"], approval_required=True),
    ]))
    h = {"bill.charge": lambda i: (calls.append("charge"), {"charged": True})[1],
         "bill.refund": lambda i: (calls.append("refund"), {"undone": True})[1],
         "bill.audit": lambda i: (calls.append("audit"), {"verified": True, "holds": True, "observed": {"refunded": True}})[1],
         "bill.review": lambda i: (calls.append("review"), {"reviewed": True})[1]}
    return MissionRuntime(reg, Executor(InMemoryOperatorClient(h)), store=EventStore(), planner=_Plan2()), calls


def _refusals(rt, mid, phase):
    return [e.payload for e in rt.store.for_mission(mid) if e.type == "ExecutionAuthorityRefused" and e.payload["phase"] == phase]


def test_a_verify_read_back_the_mission_was_not_granted_is_refused_recorded_and_never_verified():
    rt, calls = _audit_world({"verify": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge", "refund"]                                       # the undo ran; its read-back did not
    refused = _refusals(rt, m.id, "verify")
    assert refused and refused[0]["capability"] == "bill.audit" and refused[0]["rule"] == "grant_denied"
    types = [e.type for e in rt.store.for_mission(m.id)]
    assert "NodeCompensated" not in types and "CompensationVerified" not in types
    failed = [e.payload for e in rt.store.for_mission(m.id) if e.type == "CompensationFailed"]
    assert failed and "refused (grant_denied)" in failed[-1]["reason"]
    from agentic_os.mission.compensation_runner import attention_items
    items = [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_failed"]   # surfaced for a person
    assert items and "refused (grant_denied)" in items[0]["why"]


def test_a_granted_read_only_verify_read_back_runs_and_verifies():
    rt, calls = _audit_world({"verify": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge", "refund", "audit"] and not _refusals(rt, m.id, "verify")
    assert "NodeCompensated" in [e.type for e in rt.store.for_mission(m.id)]


def test_a_preconditions_read_back_the_mission_was_not_granted_is_refused_and_the_effect_retained():
    rt, calls = _audit_world({"preconditions": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge"]                                                 # neither the read-back nor the undo ran
    refused = _refusals(rt, m.id, "preconditions")
    assert refused and refused[0]["rule"] == "grant_denied"
    skipped = [e.payload for e in rt.store.for_mission(m.id) if e.type == "CompensationSkipped"]
    assert skipped and "precondition_unevaluable" in skipped[-1]["reason"]
    from agentic_os.mission.compensation_runner import attention_items
    items = [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_skipped"]  # surfaced for a person
    assert items and "refused (grant_denied)" in items[0]["why"]


def test_a_granted_preconditions_read_back_runs_before_the_undo():
    rt, calls = _audit_world({"preconditions": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge", "audit", "refund"] and not _refusals(rt, m.id, "preconditions")


@pytest.mark.parametrize("phase,extra", [("verify", {"verify": "bill.audit"}), ("preconditions", {"preconditions": "bill.audit"})])
def test_a_read_back_that_declares_an_effect_is_never_invoked(phase, extra):
    rt, calls = _audit_world(extra, audit_side_effecting=True)
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert "audit" not in calls
    assert _refusals(rt, m.id, phase)[0]["rule"] == "probe_not_read_only"


def test_a_read_back_outside_allowed_capabilities_is_refused():
    rt, calls = _audit_world({"verify": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], failure_policy=OPT_IN,
                          allowed_capabilities=["bill.charge", "bill.refund", "bill.review"])
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert "audit" not in calls and _refusals(rt, m.id, "verify")[0]["rule"] == "capability_not_allowed"


def _probe(rt, m, node_cap, probe, snapshot=(["billing:write", "billing:review", "billing:audit"], "")):
    from types import SimpleNamespace
    rt._grants_at_dispatch = lambda mid, nid: snapshot
    return rt._probe_refusal(m, SimpleNamespace(id="n1", capability=node_cap), probe, "verify")


def test_a_bound_mission_s_own_step_may_read_back_and_no_other_step_s_read_back_joins_the_binding():
    rt, _ = _audit_world({"verify": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], selected_capability="bill.charge",
                          bind_selected=True)
    assert _probe(rt, m, "bill.charge", "bill.audit") is None                       # the bound step's read-back belongs to it
    res = _probe(rt, m, "bill.review", "bill.audit")                                 # a step outside the binding brings nothing in
    assert res is not None and res.rule == "capability_not_allowed"


def test_an_unregistered_read_back_or_one_without_a_recorded_dispatch_is_refused_and_recorded():
    rt, _ = _audit_world({"verify": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"])
    assert _probe(rt, m, "bill.charge", "bill.nothing").rule == "probe_unregistered"
    assert _probe(rt, m, "bill.charge", "bill.audit", snapshot=(None, "undo_grants_unrecorded")).rule == "undo_grants_unrecorded"
    assert _probe(rt, m, "bill.charge", "bill.audit", snapshot=(["billing:write"], "")).rule == "grant_denied"
    assert _probe(rt, m, "bill.charge", "bill.audit") is None
    assert [e.payload["rule"] for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused" and e.payload["phase"] == "verify"] \
        == ["probe_unregistered", "undo_grants_unrecorded", "grant_denied"]


# ─── follow-ups: a refused read-back no retry can cure, approval-gated read-backs, snapshot shape, unregistered undo ─────────
def _refused_verify_mission(extra=None, grants=("billing:write", "billing:review"), audit_side_effecting=False):
    rt, calls = _audit_world(extra or {"verify": "bill.audit"}, audit_side_effecting=audit_side_effecting)
    m = rt.create_mission("g", policy_refs=list(grants), failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    return rt, m, calls


def test_a_read_back_refused_under_the_dispatch_grants_offers_only_acknowledge_and_a_retry_is_refused():
    from agentic_os.mission.compensation_runner import InterventionError, attention_items
    rt, m, calls = _refused_verify_mission()
    assert calls == ["charge", "refund"]
    [item] = [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_failed"]
    assert item["decisions"] == ["acknowledge"]                          # nothing a retry can change
    with pytest.raises(InterventionError, match=r"cannot be retried: its read-back was refused \(grant_denied\)"):
        rt.compensation_intervention(m.id, "retry", actor="alice", node_id=item["node_id"])
    with pytest.raises(InterventionError, match="acknowledge it instead"):
        rt.compensation_intervention(m.id, "retry", actor="alice")
    requested = [e for e in rt.store.for_mission(m.id) if e.type == "CompensationRequested"]
    rt._run_compensation(m, rt._plans[m.id], None)                       # the saga run again does not re-send the undo either
    from agentic_os.mission.compensation_policy import FailurePolicy
    from agentic_os.mission.compensation_runner import _compensate_node
    node = rt._plans[m.id].graph.by_id(item["node_id"])                  # nor does the undo path itself, whoever reaches it
    _compensate_node(rt, m, node, FailurePolicy.COMPENSATE_DECLARED, set())
    assert calls == ["charge", "refund"]
    assert [e for e in rt.store.for_mission(m.id) if e.type == "CompensationRequested"] == requested     # no new attempt
    assert not [e for e in rt.store.for_mission(m.id) if e.type == "CompensationRetryRequested"]
    rt.compensation_intervention(m.id, "acknowledge", actor="alice", reason="refund checked by hand")
    assert not [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_failed"]


def test_a_refused_preconditions_read_back_under_the_dispatch_grants_offers_only_acknowledge():
    from agentic_os.mission.compensation_runner import InterventionError, attention_items
    rt, m, calls = _refused_verify_mission({"preconditions": "bill.audit"})
    [item] = [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_skipped"]
    assert item["decisions"] == ["acknowledge"] and calls == ["charge"]
    with pytest.raises(InterventionError, match=r"\(grant_denied\)"):
        rt.compensation_intervention(m.id, "retry", actor="alice", node_id=item["node_id"])
    assert calls == ["charge"]


def test_a_read_back_refused_for_its_registration_may_still_be_retried():
    """probe_not_read_only depends on the registry, which a deployment can change: a retry stays on offer."""
    from agentic_os.mission.compensation_runner import attention_items
    rt, m, calls = _refused_verify_mission(grants=("billing:write", "billing:review", "billing:audit"), audit_side_effecting=True)
    [item] = [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_failed"]
    assert "probe_not_read_only" in item["why"] and "retry_compensation" in item["decisions"]


@pytest.mark.parametrize("how", ["registered", "constraint_cap", "constraint_all"])
def test_a_read_back_that_needs_approval_is_refused_never_run_unapproved(how):
    rt, calls = _audit_world({"verify": "bill.audit"})
    if how == "registered":
        rt.registry.get("bill.audit").approval_required = True
    constraints = {"registered": [], "constraint_cap": ["approval:cap:bill.audit"], "constraint_all": []}[how]
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], failure_policy=OPT_IN,
                          constraints=constraints)
    rt.run(m.id)
    if how == "constraint_all":                                  # the forward steps ran under the gate; only the read-back is judged here
        m.constraints = ["approval:all"]
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert "audit" not in calls
    assert _refusals(rt, m.id, "verify")[0]["rule"] == "probe_requires_approval"
    assert "NodeCompensated" not in [e.type for e in rt.store.for_mission(m.id)]


def test_a_read_back_the_mission_policy_denies_is_refused():
    from agentic_os.mission.policy import Effect, MissionPolicy, PolicyRule
    rt, calls = _audit_world({"verify": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], failure_policy=OPT_IN)
    rt.run(m.id)
    m.policy = MissionPolicy(id="p", rules=(PolicyRule("no_audit", Effect.DENY, "cap:bill.audit"),))
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert "audit" not in calls and _refusals(rt, m.id, "verify")[0]["rule"] == "probe_denied_by_policy"


def test_a_permissionless_read_only_read_back_needs_its_capability_scope():
    """Upgrade note: a read-back that declares no permission requires capability:<name> like any other capability."""
    def world():
        rt, calls = _audit_world({"verify": "bill.audit"})
        rt.registry.get("bill.audit").permissions = []
        return rt, calls
    rt, calls = world()
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert "audit" not in calls and _refusals(rt, m.id, "verify")[0]["rule"] == "grant_denied"
    rt, calls = world()
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "capability:bill.audit"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls[-1] == "audit" and not _refusals(rt, m.id, "verify")


@pytest.mark.parametrize("grants,why,read", [
    (5, "undo_grants_malformed", None), (None, "undo_grants_malformed", None), ("billing:write", "undo_grants_malformed", None),
    ({"billing:write": True}, "undo_grants_malformed", None), (["billing:write", ""], "undo_grants_malformed", None),
    (["billing:write", 7], "undo_grants_malformed", None),
    (["billing:write", "billing:write"], "", ["billing:write"]),             # a repeat is read once: it widens nothing
    (["billing:write"], "", ["billing:write"]),
])
def test_a_dispatch_snapshot_must_be_a_list_of_names_and_a_repeat_is_read_once(grants, why, read):
    rt, _ = _audit_world({})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"])
    rt.store.append("NodeDispatched", m.id, {"node_id": "n9", "capability": "bill.charge", "grants": grants})
    assert rt._grants_at_dispatch(m.id, "n9") == (read, why)


def test_an_undo_runs_under_a_snapshot_an_earlier_kernel_wrote_with_a_repeated_grant():
    """Kernels up to 0.8.3 could copy a repeated recorded grant into the dispatch snapshot; a mission in flight across the
    upgrade still has its undo."""
    rt, calls = _audit_world({})
    real = rt.store.append

    def append(kind, mid, payload, *a, **kw):
        if kind == "NodeDispatched":
            payload = {**payload, "grants": ["billing:write", "billing:write", "billing:review"]}
        return real(kind, mid, payload, *a, **kw)
    rt.store.append = append
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.store.append = real
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge", "refund"]
    assert not [e for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]


def test_the_runtime_records_each_grant_once_in_a_snapshot():
    rt, _ = _audit_world({})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"])
    rt._recorded_grants = lambda mid, events=None: ["billing:write", "billing:review", "billing:write"]
    assert rt._grants_in_force(m) == ["billing:write", "billing:review"]


def test_an_undo_naming_no_registered_capability_is_refused_and_recorded():
    from types import SimpleNamespace
    rt, _ = _audit_world({})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"])
    res = rt._undo_refusal(m, SimpleNamespace(id="n1", capability="bill.charge", undo="bill.ghost"))
    assert res.rule == "undo_unregistered"
    assert [e.payload["rule"] for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"] == ["undo_unregistered"]


def test_the_binding_is_read_from_the_log_when_the_live_mission_was_altered():
    from types import SimpleNamespace
    rt, _ = _bound_world()
    m = rt.create_mission("research", policy_refs=["r:read", "capability:y.blast_email"], selected_capability="r.research",
                          bind_selected=True)
    m.bind_selected, m.selected_capability = False, ""                 # the live object no longer says it is bound
    res = rt._grant_refusal(m, SimpleNamespace(id="n", capability="r.other", produces=""))
    assert res is not None and res.rule == "capability_not_allowed"


def test_a_read_back_gated_by_an_approval_constraint_is_refused_even_with_a_mission_policy():
    """The read-back gate is the forward gate's decision: the approval: constraints are read whether or not a MissionPolicy is set."""
    from agentic_os.mission.policy import Effect, MissionPolicy, PolicyRule
    rt, calls = _audit_world({"verify": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], failure_policy=OPT_IN,
                          policy=MissionPolicy(id="p", rules=(PolicyRule("unrelated", Effect.REQUIRE_APPROVAL, "cap:bill.other"),)),
                          constraints=["approval:cap:bill.audit"])
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert "audit" not in calls and _refusals(rt, m.id, "verify")[0]["rule"] == "probe_requires_approval"


def _restartable(store, calls, *, side_effecting, comp):
    from agentic_os.mission.executor import Executor, InMemoryOperatorClient
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("bill", [
        CapabilitySpec("bill.charge", "bill", provides=["charged"], permissions=["billing:write"], side_effecting=True,
                       compensation={"supported": True, "capability": "bill.refund", **comp}),
        CapabilitySpec("bill.refund", "bill", permissions=["billing:write"], side_effecting=True),
        CapabilitySpec("bill.audit", "bill", permissions=["billing:audit"], side_effecting=side_effecting),
        CapabilitySpec("bill.review", "bill", provides=["reviewed"], permissions=["billing:review"], approval_required=True),
    ]))
    h = {"bill.charge": lambda i: (calls.append("charge"), {"charged": True})[1],
         "bill.refund": lambda i: (calls.append("refund"), {"undone": True})[1],
         "bill.audit": lambda i: (calls.append("audit"), {"verified": True, "holds": True, "observed": {"refunded": True}})[1],
         "bill.review": lambda i: (calls.append("review"), {"reviewed": True})[1]}
    return MissionRuntime(reg, Executor(InMemoryOperatorClient(h)), store=store, planner=_Plan2())


@pytest.mark.parametrize("restart", [False, True])
def test_a_retry_after_the_undo_executed_runs_only_the_read_back_never_the_undo_again(restart, tmp_path):
    """The verify read-back was refused for its registration (it declared a side effect); the deployment fixes the registration
    and a person retries. The undo already ran (CompensationExecuted): only the read-back runs again."""
    from agentic_os.mission.compensation_runner import attention_items
    from tests._service_resume import rehydrate_authorized
    path, calls = str(tmp_path / "ev.jsonl"), []
    rt = _restartable(EventStore(path), calls, side_effecting=True, comp={"verify": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge", "refund"]
    if restart:                                                    # a new process, with the registration fixed
        rt = _restartable(EventStore(path), calls, side_effecting=False, comp={"verify": "bill.audit"})
        rehydrate_authorized(rt, m.id)
    else:
        rt.registry.get("bill.audit").side_effecting = False
    [item] = [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_failed"]
    assert "probe_not_read_only" in item["why"] and "retry_compensation" in item["decisions"]
    rt.compensation_intervention(m.id, "retry", actor="alice", node_id=item["node_id"])
    assert calls == ["charge", "refund", "audit"]                  # exactly one refund
    evs = list(rt.store.for_mission(m.id))
    assert [e.payload["attempt"] for e in evs if e.type == "CompensationExecuted"] == [1]
    assert "NodeCompensated" in [e.type for e in evs]


def test_a_retry_of_a_skipped_compensation_runs_the_preconditions_then_the_undo_once():
    """A skipped compensation never ran its undo, so a retry runs the preconditions read-back and then the undo, once."""
    from agentic_os.mission.compensation_runner import attention_items
    calls = []
    rt = _restartable(EventStore(), calls, side_effecting=True, comp={"preconditions": "bill.audit"})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review", "billing:audit"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge"]
    rt.registry.get("bill.audit").side_effecting = False
    [item] = [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_skipped"]
    rt.compensation_intervention(m.id, "retry", actor="alice", node_id=item["node_id"])
    assert calls == ["charge", "audit", "refund"]


def test_an_undo_refused_under_its_dispatch_snapshot_offers_only_acknowledge_and_records_nothing_again():
    from agentic_os.mission.compensation_runner import InterventionError, attention_items
    rt, calls = _audit_world({})
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt._grants_at_dispatch = lambda mid, nid: (None, "undo_grants_unrecorded")    # a step dispatched before grant snapshots
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    assert calls == ["charge"]
    [item] = [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_denied"]
    assert item["decisions"] == ["acknowledge"]
    refusals = lambda: [e for e in rt.store.for_mission(m.id) if e.type in ("ExecutionAuthorityRefused", "CompensationDenied")]  # noqa: E731
    before = refusals()
    with pytest.raises(InterventionError, match=r"its undo was refused \(undo_grants_unrecorded\)"):
        rt.compensation_intervention(m.id, "retry", actor="alice", node_id=item["node_id"])
    rt._run_compensation(m, rt._plans[m.id], None)
    assert refusals() == before and calls == ["charge"]


def test_an_unregistered_undo_offers_only_acknowledge(monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_STRICT_UNDO_TARGETS", "0")   # pre-sunset tolerance: after 2027-01-01 the plan itself is refused
    from agentic_os.mission.compensation_runner import attention_items
    calls = []
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("bill", [
        CapabilitySpec("bill.charge", "bill", provides=["charged"], permissions=["billing:write"], side_effecting=True, undo="bill.ghost"),
        CapabilitySpec("bill.review", "bill", provides=["reviewed"], permissions=["billing:review"], approval_required=True),
    ]))
    from agentic_os.mission.executor import Executor, InMemoryOperatorClient
    rt = MissionRuntime(reg, Executor(InMemoryOperatorClient({"bill.charge": lambda i: calls.append("charge") or {"charged": True},
                                                              "bill.review": lambda i: {"reviewed": True}})),
                        store=EventStore(), planner=_Plan2())
    m = rt.create_mission("g", policy_refs=["billing:write", "billing:review"], failure_policy=OPT_IN)
    rt.run(m.id)
    rt.change_policy(m.id, actor="owner", reason="r", revoke=["billing:write"], retroactive=True)
    [item] = [i for i in attention_items(rt, m.id) if i["kind"] == "compensation_denied"]
    assert "undo_unregistered" in item["why"] and item["decisions"] == ["acknowledge"]
