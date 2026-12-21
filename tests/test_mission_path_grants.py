"""Missions created by the gateway, inbound and Sidekick paths run under their deployment's grants (mission/path_grants.py).

Each path takes its grants from one setting, never from the request and never "*". Unset or invalid, the path refuses
before anything is recorded, instead of creating a mission that can run nothing. With the setting, the intended flow runs
with exactly those grants, and anything outside them is refused. Sidekick (a goal inferred from prose) binds read-only
capabilities only.
"""
from __future__ import annotations

import pytest

from agentic_os.agent_gateway import (
    AgentGateway, DevTokenVerifier, GatewayPrincipal, GatewayRequest, GatewayStatus, MissionRuntimeAdapter,
    register_mission_capabilities)
from agentic_os.agent_gateway.external.contracts import AgentIdentity, AgentPermissionScope, AgentTaskRequest
from agentic_os.agent_gateway.external.inbound import InboundExternalAgentBridge
from agentic_os.agent_gateway.registry import CapabilityRegistry as GatewayRegistry
from agentic_os.mission.executor import Executor, InMemoryOperatorClient
from agentic_os.mission.from_sidekick import SidekickMissionBridge
from agentic_os.mission.grants import ENV_WILDCARD_OPT_IN
from agentic_os.mission.path_grants import PATHS, MissionGrantsNotConfigured, grants_for
from agentic_os.mission.registry import CapabilityRegistry
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import (
    CapabilityManifest, CapabilitySpec, ExecutionIntent, IntentStep, MissionState,
)
from agentic_os.overlays import Principal

SETTINGS = [p.setting for p in PATHS.values()]


class _Planner:
    def __init__(self, *outcomes):
        self.outcomes = outcomes

    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id, steps=[IntentStep(outcome=o, need=o) for o in self.outcomes])


def _registry():
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("ops", [
        CapabilitySpec("ops.read", "ops", provides=["ops_report"], permissions=["ops:read"]),
        CapabilitySpec("ops.write", "ops", provides=["ops_change"], permissions=["ops:write"], side_effecting=True),
    ]))
    reg.register(CapabilityManifest("billing", [
        CapabilitySpec("billing.summary", "billing", provides=["receivables"], permissions=["billing:read"]),
        CapabilitySpec("billing.send_reminder", "billing", provides=["reminder_sent"], permissions=["billing:write"],
                       side_effecting=True),
        # a writer that shares the read permission: a read-only path must still not bind it
        CapabilitySpec("billing.mark_paid", "billing", provides=["marked_paid"], permissions=["billing:read"],
                       side_effecting=True),
    ]))
    return reg


@pytest.fixture
def world(monkeypatch):
    for name in SETTINGS + [ENV_WILDCARD_OPT_IN]:
        monkeypatch.delenv(name, raising=False)
    calls: list[str] = []

    def h(name, out):
        def run(inputs):
            calls.append(name)
            return {out: True}
        return run

    handlers = {"ops.read": h("ops.read", "ops_report"), "ops.write": h("ops.write", "ops_change"),
                "billing.summary": h("billing.summary", "receivables"),
                "billing.send_reminder": h("billing.send_reminder", "reminder_sent"),
                "billing.mark_paid": h("billing.mark_paid", "marked_paid")}

    def make(*outcomes):
        return MissionRuntime(_registry(), Executor(InMemoryOperatorClient(handlers)), store=EventStore(),
                              planner=_Planner(*outcomes))
    return make, calls, monkeypatch


def _created(rt, mid):
    return next(e.payload for e in rt.store.for_mission(mid) if e.type == "MissionCreated")


def _gp():
    return GatewayPrincipal(Principal("agent", "service", (), "acme"), scopes=("missions.delegate", "ops:read",))


# ─── the setting itself ──────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("value", ["*", "ops:read,*", "nope:read", "ops:*", "ops read!"])
def test_a_setting_with_a_wildcard_or_unknown_grant_is_refused_and_names_itself(world, path, value):
    make, _, mp = world
    mp.setenv(PATHS[path].setting, value)
    with pytest.raises(MissionGrantsNotConfigured, match=PATHS[path].setting):
        grants_for(path, make().registry, kind="receivables")


def test_the_wildcard_setting_is_refused_even_under_the_development_opt_in(world):
    make, _, mp = world
    mp.setenv(ENV_WILDCARD_OPT_IN, "1")
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_GATEWAY", "*")
    with pytest.raises(MissionGrantsNotConfigured):
        grants_for("gateway", make().registry)


# ─── the agent gateway: missions.delegate_goal ───────────────────────────────────────────────────────────────────────
def _gateway(rt):
    adapter = MissionRuntimeAdapter(rt)
    dev = DevTokenVerifier()
    gw = AgentGateway(registry=register_mission_capabilities(GatewayRegistry(), adapter), authorize=dev.authorize, mission=adapter)
    dev.issue("agent", tenant="acme", grants=("ops:read", "missions.delegate", "missions.read"))
    return gw


def test_gateway_without_its_setting_refuses_with_a_public_code_and_records_nothing(world):
    make, calls, _ = world
    rt = make("ops_report")
    r = _gateway(rt).invoke(GatewayRequest(_gp(), "missions.delegate_goal", {"goal": "report on ops"}))
    assert r.status is GatewayStatus.ERROR and "mission_grants_not_configured" in (r.error or "")
    assert rt.store.mission_ids() == [] and calls == []


def test_gateway_flow_runs_with_exactly_the_configured_grants(world):
    make, calls, mp = world
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_GATEWAY", "ops:read")
    rt = make("ops_report")
    gw = _gateway(rt)
    forged = gw.invoke(GatewayRequest(_gp(), "missions.delegate_goal",
                                      {"goal": "report on ops", "policy_refs": ["ops:write"], "grants": ["*"]}))
    assert forged.status is GatewayStatus.ERROR and "invalid_arguments" in forged.error      # a request cannot name grants
    assert rt.store.mission_ids() == []
    r = gw.invoke(GatewayRequest(_gp(), "missions.delegate_goal", {"goal": "report on ops"}))
    assert r.status is GatewayStatus.OK, r
    mid = r.output["mission_id"]
    assert _created(rt, mid)["policy_refs"] == ["ops:read"]                 # the setting's, not the request's
    assert rt.repo.state(mid) is MissionState.SUCCEEDED and calls == ["ops.read"]


def test_gateway_with_a_runtime_that_cannot_take_the_principal_and_grants_raises_and_creates_nothing(world):
    """No fallback to create_mission(goal, constraints=...): that would drop the requester and the grants."""
    _, _, mp = world
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_GATEWAY", "ops:read")
    created = []

    class OldRuntime:
        registry = _registry()

        def create_mission(self, goal, constraints=()):
            created.append(goal)

    with pytest.raises(TypeError):
        MissionRuntimeAdapter(OldRuntime()).delegate("report on ops", constraints=[], principal=_gp(), arguments={},
                                                    request_id="parent", authorize=lambda who, perm: True)
    assert created == []


def test_gateway_mission_outside_its_grants_is_refused(world):
    make, calls, mp = world
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_GATEWAY", "ops:read")
    rt = make("ops_change")
    r = _gateway(rt).invoke(GatewayRequest(_gp(), "missions.delegate_goal", {"goal": "change ops"}))
    mid = r.output["mission_id"]
    assert rt.repo.state(mid) is MissionState.FAILED and "MissionBlocked" in [e.type for e in rt.store.for_mission(mid)]
    assert calls == []


# ─── inbound delegation from an external agent ───────────────────────────────────────────────────────────────────────
def _inbound_req(goal="inspect infra", ask=("ops.write",)):
    return AgentTaskRequest(identity=AgentIdentity(provider="fake-external-agent", adapter_version="1", instance_id="ext"),
                            capability="inspection",
                            goal=goal, permission_scope=AgentPermissionScope(ask_before_capabilities=ask))


def test_inbound_without_its_setting_refuses_and_records_nothing(world):
    make, calls, _ = world
    rt = make("ops_report")
    with pytest.raises(MissionGrantsNotConfigured, match="AGENTIC_OS_MISSION_GRANTS_INBOUND"):
        InboundExternalAgentBridge(rt).submit_goal(_inbound_req())
    assert rt.store.mission_ids() == [] and calls == []


def test_inbound_flow_runs_with_exactly_the_configured_grants_and_nothing_outside_them(world):
    make, calls, mp = world
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_INBOUND", "ops:read")
    rt = make("ops_report")
    h = InboundExternalAgentBridge(rt).submit_goal(_inbound_req())
    assert _created(rt, h.mission_id)["policy_refs"] == ["ops:read"] and calls == ["ops.read"]
    rt2 = make("ops_change")                                                   # the agent asked for a write: not granted
    h2 = InboundExternalAgentBridge(rt2).submit_goal(_inbound_req(goal="fix infra"))
    assert rt2.repo.state(h2.mission_id) is MissionState.FAILED and calls == ["ops.read"]


# ─── Sidekick: a goal inferred from prose is read-only ───────────────────────────────────────────────────────────────
def test_sidekick_uses_the_read_default_of_a_recognised_kind_and_binds_readers_only(world):
    make, calls, _ = world
    rt = make("receivables")
    m = SidekickMissionBridge(rt).compile("find overdue receivables", run=True)
    created = _created(rt, m.mission_id)
    assert created["policy_refs"] == ["billing:read"] and created["allowed_capabilities"] == ["billing.summary"]
    assert calls == ["billing.summary"]


def test_sidekick_never_binds_a_writer_even_when_its_setting_names_write_grants(world):
    make, calls, mp = world
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_SIDEKICK", "billing:read,billing:write")
    for outcome in ("reminder_sent", "marked_paid"):                          # its own write grant / a shared read grant
        rt = make(outcome)
        m = SidekickMissionBridge(rt).compile("collect overdue receivables", run=True)
        created = _created(rt, m.mission_id)
        assert created["policy_refs"] == ["billing:read"] and created["allowed_capabilities"] == ["billing.summary"]
        assert rt.repo.state(m.mission_id) is MissionState.FAILED
    assert calls == []


def test_sidekick_refuses_without_a_usable_setting(world):
    make, calls, mp = world
    rt = make("ops_report")
    with pytest.raises(MissionGrantsNotConfigured, match="AGENTIC_OS_MISSION_GRANTS_SIDEKICK"):
        SidekickMissionBridge(rt).compile("run the weekly cleanup")              # no recognised kind, no setting
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_SIDEKICK", "ops:write")                 # covers only a writer
    with pytest.raises(MissionGrantsNotConfigured, match="read-only"):
        SidekickMissionBridge(rt).compile("run the weekly cleanup")
    assert rt.store.mission_ids() == [] and calls == []


def test_sidekick_reply_names_the_missing_setting_instead_of_falling_through(world):
    from agentic_os.projects_api import sidekick_reply
    make, _, _ = world
    rt = make("ops_report")

    class _Provider:
        mission_runtime = rt
    reply = sidekick_reply({}, "run the weekly cleanup", _Provider())
    assert reply["topic"] == "Mission" and "mission_id" not in reply
    assert reply["mission_grants_setting"] == "AGENTIC_OS_MISSION_GRANTS_SIDEKICK"
    assert "AGENTIC_OS_MISSION_GRANTS_SIDEKICK" in reply["text"] and rt.store.mission_ids() == []


def test_sidekick_confirmed_takes_the_caller_grants_or_its_setting_or_refuses(world):
    make, _, mp = world

    class _Intent:
        objective = "collections"
    rt = make("receivables")
    with pytest.raises(MissionGrantsNotConfigured, match="AGENTIC_OS_MISSION_GRANTS_SIDEKICK_CONFIRMED"):
        SidekickMissionBridge(rt).compile_confirmed(_Intent())
    assert rt.store.mission_ids() == []
    seen = []

    class _Rt:
        registry = rt.registry

        def create_mission_from_intent(self, intent, *, policy_refs=None):
            seen.append(policy_refs)
            raise RuntimeError("stop")
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_SIDEKICK_CONFIRMED", "billing:read billing:write")
    with pytest.raises(RuntimeError):
        SidekickMissionBridge(_Rt()).compile_confirmed(_Intent())
    with pytest.raises(RuntimeError):
        SidekickMissionBridge(_Rt()).compile_confirmed(_Intent(), policy_refs=["billing:read"])
    assert seen == [["billing:read", "billing:write"], ["billing:read"]]


@pytest.mark.parametrize("scopes", [(), ("*",), ("ops:read",), ("missions.delegate",), ("missions.delegate", "ops:write"), ("missions.delegate", "ops:read", "*")])
def test_delegation_needs_both_token_scope_and_server_permission(world, scopes):
    make, calls, mp = world
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_GATEWAY", "ops:read ops:write")
    rt = make("ops_report")
    gp = GatewayPrincipal(_gp().principal, scopes=scopes)
    r = _gateway(rt).invoke(GatewayRequest(gp, "missions.delegate_goal", {"goal": "report"}))
    assert r.status is not GatewayStatus.OK
    assert rt.store.mission_ids() == [] and calls == []


@pytest.mark.parametrize("field", ["tenant", "principal", "policy_refs", "grants", "budget", "allowed_capabilities",
                                    "gateway_origin", "authority_chain", "policy"])
def test_delegation_rejects_client_authority_fields(world, field):
    make, calls, mp = world
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_GATEWAY", "ops:read")
    rt = make("ops_report")
    r = _gateway(rt).invoke(GatewayRequest(_gp(), "missions.delegate_goal", {"goal": "report", field: "*"}))
    assert r.status is GatewayStatus.ERROR and "invalid_arguments" in r.error
    assert rt.store.mission_ids() == [] and calls == []


def test_delegation_origin_and_intersection_survive_replay(world):
    make, calls, mp = world
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_GATEWAY", "ops:read ops:write")
    rt = make("ops_report")
    gp = GatewayPrincipal(_gp().principal, scopes=("missions.delegate", "ops:read", "ops:write"), client_id="analyst", workspace="west")
    req = GatewayRequest(gp, "missions.delegate_goal", {"goal": "report"}, request_id="parent-1")
    r = _gateway(rt).invoke(req)
    assert r.status is GatewayStatus.OK
    mid = r.output["mission_id"]
    created = _created(rt, mid)
    assert created["gateway_origin"] == {"tenant": "acme", "subject": "agent", "actor_kind": "service",
                                         "client_id": "analyst", "workspace": "west", "request_id": "parent-1"}
    assert created["principal"] == "agent" and created["tenant"] == "acme"
    replay = MissionRuntime(_registry(), rt.executor, store=rt.store)
    m = replay.rehydrate(mid)
    assert m.principal == "agent" and m.tenant == "acme"
    assert list(m.policy_refs) == ["ops:read"] and list(m.allowed_capabilities) == ["ops.read"]
    assert calls == ["ops.read"]


@pytest.mark.parametrize("change", ["guard", "key", "envelope", "shadow"])
def test_delegated_origin_checked_on_replay_and_dispatch(world, change):
    from dataclasses import replace
    from types import SimpleNamespace
    from agentic_os.mission.authority import AuthorityGuard, MemoryEnvelopeStore, MemoryLedger
    from agentic_os.mission.runtime import ReplayError
    from tests.test_agent_gateway_authority import envelope, NOW

    make, calls, mp = world
    mp.setenv("AGENTIC_OS_MISSION_GRANTS_GATEWAY", "ops:read")
    rt = make("ops_report")
    guard = AuthorityGuard(MemoryEnvelopeStore(), MemoryLedger(), clock=lambda: NOW + 1)
    env = envelope()
    guard.envelopes.put(env)
    rt.authority = guard
    gw = _gateway(rt)
    gw.authority = guard
    gw.mission.auto_run = False
    r = gw.invoke(GatewayRequest(_gp(), "missions.delegate_goal", {"goal": "report"}))
    assert r.status is GatewayStatus.OK
    mid = r.output["mission_id"]
    assert _created(rt, mid)["gateway_origin"]["authority_digest"] == env.digest()
    replay = MissionRuntime(_registry(), rt.executor, store=rt.store, authority=guard)
    assert replay.rehydrate(mid).principal == "agent"
    if change == "guard":
        rt.authority = None
    elif change == "key":
        rt.authority_key = lambda m: "other"
    elif change == "shadow":
        guard.envelopes.put(replace(env, mission_id=mid))
    else:
        guard.envelopes.put(replace(env, expires_at=env.expires_at + 1))
    replay = MissionRuntime(_registry(), rt.executor, store=rt.store, authority=rt.authority, authority_key=rt.authority_key)
    with pytest.raises(ReplayError, match="gateway authority"):
        replay.rehydrate(mid)
    denied = rt._grant_refusal(rt._missions[mid], SimpleNamespace(capability="ops.read"))
    assert denied.rule == "gateway_authority_changed" and calls == []
    rt.run(mid)
    assert calls == []
    assert not any(e.type in ("ScopeAuthorized", "NodeDispatched") for e in rt.store.for_mission(mid))
