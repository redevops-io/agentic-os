"""Mission grants fail closed (agentic_os/mission/grants.py), at creation, at compile time and at the execution boundary.

* no grants, empty grants, malformed or unknown grants authorise nothing;
* a capability that declares no permission is not runnable without a grant (it requires ``capability:<name>``);
* ``"*"`` is refused unless ``AGENTIC_OS_DEV_WILDCARD_GRANTS=1`` (development only), and the opt-in is logged and recorded;
* the grants recorded when the mission was created are what the check made immediately before each dispatch reads: widening
  the live mission object, widening on rehydrate, or turning the opt-in off after creation does not let a node run;
* the HTTP API and the runtime refuse the same things.
"""
from __future__ import annotations

import json
import logging

import pytest

from agentic_os.mission.compiler import CompileError, compile_intent
from agentic_os.mission.executor import Executor, InMemoryOperatorClient
from agentic_os.mission.grants import (
    ENV_WILDCARD_OPT_IN, InvalidGrants, permits, required_permissions, validate,
)
from agentic_os.mission.registry import CapabilityRegistry, PolicyScopedRegistry
from agentic_os.mission.runtime import MissionRuntime, UnrecoverableAuthority
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import (
    CapabilityManifest, CapabilitySpec, ExecutionIntent, IntentStep, Mission, MissionState,
)
from tests._service_resume import rehydrate_authorized


class _Planner:
    def __init__(self, *outcomes):
        self._outcomes = outcomes

    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id,
                               steps=[IntentStep(outcome=o, need=o) for o in self._outcomes])


def _registry():
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("crm", [
        CapabilitySpec("crm.read", "crm", provides=["read"], permissions=["crm:read"]),
        CapabilitySpec("crm.review", "crm", provides=["reviewed"], permissions=["crm:review"], approval_required=True),
    ]))
    reg.register(CapabilityManifest("misc", [
        CapabilitySpec("misc.noperm", "misc", provides=["noperm"]),                 # declares no permission
    ]))
    return reg


@pytest.fixture
def world(monkeypatch):
    monkeypatch.delenv(ENV_WILDCARD_OPT_IN, raising=False)
    calls: list[str] = []

    def handler(name, out):
        def h(inputs):
            calls.append(name)
            return {out: True}
        return h

    handlers = {"crm.read": handler("crm.read", "read"), "crm.review": handler("crm.review", "reviewed"),
                "misc.noperm": handler("misc.noperm", "noperm")}

    def make(*outcomes, store=None):
        return MissionRuntime(_registry(), Executor(InMemoryOperatorClient(handlers)), store=store or EventStore(),
                              planner=_Planner(*outcomes))
    return make, calls


def _types(rt, mid):
    return [e.type for e in rt.store.for_mission(mid)]


# ─── the rule itself ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_rule_no_grants_and_malformed_grants_authorise_nothing():
    cap = CapabilitySpec("crm.read", "crm", permissions=["crm:read"])
    for grants in (None, [], set(), [""], ["crm:*"], ["crm read"], [1], ["*"]):
        assert permits(cap, grants) is False, grants
    assert permits(cap, ["crm:read"]) is True
    assert permits(None, ["crm:read"]) is False                       # an unregistered capability is never permitted


def test_rule_capability_without_permissions_requires_its_own_scope():
    cap = CapabilitySpec("misc.noperm", "misc")
    assert required_permissions(cap) == ["capability:misc.noperm"]
    assert permits(cap, []) is False
    assert permits(cap, ["crm:read"]) is False                        # an unrelated grant does not cover it
    assert permits(cap, ["capability:misc.noperm"]) is True


def test_rule_a_declared_wildcard_permission_is_not_satisfied_by_a_wildcard_grant():
    cap = CapabilitySpec("odd", "o", permissions=["*"])
    assert permits(cap, ["*"]) is False


def test_validate_refuses_empty_malformed_unknown_and_wildcard():
    reg = _registry()
    with pytest.raises(InvalidGrants, match="no grants"):
        validate([], reg)
    with pytest.raises(InvalidGrants, match="malformed"):
        validate(["crm:*"], reg)
    with pytest.raises(InvalidGrants, match="list"):
        validate("crm:read", reg)
    with pytest.raises(InvalidGrants, match="unknown"):
        validate(["crm:read", "crm:delete"], reg)                    # unknown is invalid, not ignored
    with pytest.raises(InvalidGrants, match="wildcard"):
        validate(["*"], reg)
    assert validate(["crm:read", "crm:read", "capability:misc.noperm"], reg) == ["crm:read", "capability:misc.noperm"]


@pytest.mark.parametrize("value", ["crm:read\n", "crm:read\r\n", "\ncrm:read", "crm:read\n\n"])
def test_a_grant_with_a_line_break_is_malformed_not_unknown(value):
    """A pattern must match the whole name: '$' admits a trailing newline, so 'crm:read\\n' would be classed unknown
    rather than malformed. Both refuse it; the reason must say malformed (the Go implementation agrees)."""
    reg = _registry()
    with pytest.raises(InvalidGrants, match="malformed"):
        validate([value], reg)
    assert permits(CapabilitySpec("crm.read", "crm", permissions=["crm:read"]), [value]) is False


def test_a_declared_permission_or_capability_name_with_a_line_break_is_not_grantable():
    from agentic_os.mission.grants import known_permissions
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("odd", [
        CapabilitySpec("odd.perm", "odd", permissions=["odd:read\n"]),
        CapabilitySpec("odd.name\n", "odd"),
    ]))
    assert known_permissions(reg) == set()                            # neither is in the grant vocabulary


def test_permission_scope_and_tool_name_patterns_match_the_whole_name():
    from agentic_os.app_directory import _CAPABILITY
    from agentic_os.evidence_query.authz import perm
    from agentic_os.evidence_query.catalog import NAME_RE, SCOPE_RE
    from agentic_os.governed_mcp.config import ConfigError, _tool
    with pytest.raises(ValueError):
        perm("ops\n", "inspect")
    assert perm("ops", "inspect") == "evidence.ops.inspect"
    for pattern, good in ((SCOPE_RE, "ops"), (NAME_RE, "orders"), (_CAPABILITY, "billing.read")):
        assert pattern.match(good) and not pattern.match(good + "\n"), pattern.pattern
    with pytest.raises(ConfigError, match="plain token"):
        _tool("search\n", {}, "test")


# ─── the runtime: creation ───────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("grants", [["*"], ["crm:*"], ["nope:read"], [""], [None], ["crm:read\n"]])
def test_create_mission_refuses_invalid_grants_and_records_nothing(world, grants):
    make, calls = world
    rt = make("read")
    with pytest.raises(InvalidGrants):
        rt.create_mission("g", policy_refs=grants)
    assert rt.store.mission_ids() == [] and calls == []


@pytest.mark.parametrize("grants", [None, []])
def test_no_grants_no_node_executes(world, grants):
    make, calls = world
    rt = make("read", "noperm")
    m = rt.create_mission("g", policy_refs=grants)
    rt.run(m.id)
    assert m.state is MissionState.FAILED
    assert "MissionBlocked" in _types(rt, m.id) and "NodeSucceeded" not in _types(rt, m.id)
    assert calls == []


def test_capability_without_declared_permissions_is_not_runnable_without_a_grant(world):
    make, calls = world
    rt = make("noperm")
    m = rt.create_mission("g", policy_refs=["crm:read"])              # a valid grant, but not for this capability
    rt.run(m.id)
    assert m.state is MissionState.FAILED and calls == []
    rt2 = make("noperm")
    m2 = rt2.create_mission("g", policy_refs=["capability:misc.noperm"])
    rt2.run(m2.id)
    assert m2.state is MissionState.SUCCEEDED and calls == ["misc.noperm"]


def test_compile_and_scoping_agree_with_the_rule():
    reg = _registry()
    scoped = PolicyScopedRegistry(reg, ["crm:read"])
    assert {c.name for c in scoped.all()} == {"crm.read"}
    assert PolicyScopedRegistry(reg, ["*"]).all() == []               # '*' without the opt-in scopes to nothing
    m = Mission(goal="g", policy_refs=["crm:read"])
    with pytest.raises(CompileError, match="capability:misc.noperm"):
        compile_intent(m, ExecutionIntent(mission_id=m.id, steps=[IntentStep(outcome="noperm", need="noperm")]), reg)


# ─── the wildcard opt-in ─────────────────────────────────────────────────────────────────────────────────────────────
def test_wildcard_is_refused_by_default(world):
    make, calls = world
    rt = make("read")
    with pytest.raises(InvalidGrants, match=ENV_WILDCARD_OPT_IN):
        rt.create_mission("g", policy_refs=["*"])
    assert calls == []


def test_wildcard_opt_in_is_logged_and_recorded(world, monkeypatch, caplog):
    import agentic_os.mission.grants as grants_mod
    make, calls = world
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, "1")
    monkeypatch.setattr(grants_mod, "_announced", False)
    rt = make("read")
    with caplog.at_level(logging.WARNING):
        m = rt.create_mission("g", policy_refs=["*"])
        rt.run(m.id)
    assert m.state is MissionState.SUCCEEDED and calls == ["crm.read"]
    assert ENV_WILDCARD_OPT_IN in caplog.text
    assert "WildcardGrantUsed" in _types(rt, m.id)
    with pytest.raises(InvalidGrants, match="combined"):
        rt.create_mission("g", policy_refs=["*", "crm:read"])


def test_wildcard_opt_in_is_ignored_in_production(monkeypatch):
    from agentic_os.mission.grants import wildcard_opt_in
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, "1")
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")
    assert wildcard_opt_in() is False


_FORBIDDEN_SETTINGS = [
    {"AGENTIC_OS_PROFILE": "production"},
    {"AGENTIC_OS_REQUIRE_AUTHORITY": "1"},                                  # the production alias
    {"AGENTIC_OS_PACKAGED": "1", "AGENTIC_OS_PROFILE": "development"},     # a packaged build, whatever profile it chose
    {"AGENTIC_OS_PACKAGED": "1", "AGENTIC_OS_PROFILE": "test"},
    {"AGENTIC_OS_PROFILE": "not-a-profile"},                              # an unreadable profile widens nothing
]


@pytest.mark.parametrize("settings", _FORBIDDEN_SETTINGS)
@pytest.mark.parametrize("value", ["1", "0", "true", ""])
def test_the_opt_in_is_a_logged_startup_error_in_production_and_packaged_builds(world, monkeypatch, caplog, settings, value):
    """Set to any value where it is forbidden, the runtime does not start, and the opt-in is never honoured."""
    from agentic_os.mission.grants import wildcard_opt_in
    from agentic_os.mission.profile import ProfileError
    make, calls = world
    for k in ("AGENTIC_OS_PROFILE", "AGENTIC_OS_REQUIRE_AUTHORITY", "AGENTIC_OS_PACKAGED"):
        monkeypatch.delenv(k, raising=False)
    for k, v in settings.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, value)
    with caplog.at_level(logging.ERROR, logger="agentic_os.mission.grants"), pytest.raises(ProfileError, match=ENV_WILDCARD_OPT_IN):
        make("read")
    assert ENV_WILDCARD_OPT_IN in caplog.text
    assert wildcard_opt_in() is False
    assert calls == []


def test_without_the_opt_in_a_packaged_or_production_runtime_is_not_refused_for_it(monkeypatch):
    from agentic_os.mission.grants import refuse_wildcard_opt_in_where_forbidden
    monkeypatch.delenv(ENV_WILDCARD_OPT_IN, raising=False)
    for settings in _FORBIDDEN_SETTINGS[:4]:
        for k, v in settings.items():
            monkeypatch.setenv(k, v)
        refuse_wildcard_opt_in_where_forbidden()                           # no error: nothing to refuse


def test_the_packaged_desktop_sidecar_environment_can_never_enable_wildcard_grants(monkeypatch, tmp_path):
    """The desktop sidecar's environment (agentic_os.desktop_profile.apply) is a packaged build: even if the variable got past
    the launcher's allowlist, which never forwards it, the runtime refuses to start and never honours '*'."""
    from agentic_os import desktop_profile
    from agentic_os.mission.grants import WILDCARD, permits, refuse_wildcard_opt_in_where_forbidden, wildcard_opt_in
    from agentic_os.mission.profile import ProfileError
    for user_profile in ("", "development", "production"):
        env = {"AGENTIC_OS_PROFILE": user_profile} if user_profile else {}
        desktop_profile.apply(env, home=str(tmp_path))
        for k in ("AGENTIC_OS_PROFILE", "AGENTIC_OS_REQUIRE_AUTHORITY", "AGENTIC_OS_PACKAGED"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setenv(ENV_WILDCARD_OPT_IN, "1")
        with pytest.raises(ProfileError):
            refuse_wildcard_opt_in_where_forbidden()
        assert wildcard_opt_in() is False
        assert permits(CapabilitySpec("crm.read", "crm", permissions=["crm:read"]), [WILDCARD]) is False


def test_turning_the_opt_in_off_stops_a_wildcard_mission_at_dispatch(world, monkeypatch):
    make, calls = world
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, "1")
    rt = make("reviewed")
    m = rt.create_mission("g", policy_refs=["*"])
    rt.run(m.id)
    assert rt.repo.state(m.id) is MissionState.WAITING_HUMAN
    monkeypatch.delenv(ENV_WILDCARD_OPT_IN)
    rt.approve(m.id, rt.repo.pending_human(m.id)["node_id"], "approve", actor="owner")
    assert calls == []
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused and refused[-1]["rule"] == "grant_denied"


# ─── the execution boundary reads the recorded grants ────────────────────────────────────────────────────────────────
def test_widening_the_live_mission_does_not_let_a_node_run(world):
    """Grants revoked through the audited path stay revoked at dispatch, even if the in-memory mission is widened again."""
    make, calls = world
    rt = make("reviewed")
    m = rt.create_mission("g", policy_refs=["crm:review"])
    rt.run(m.id)
    node = rt.repo.pending_human(m.id)["node_id"]
    rt.change_policy(m.id, actor="owner", reason="tighten", revoke=["crm:review"])
    m.policy_refs = ["crm:review"]                                    # an in-memory widening, not recorded anywhere
    rt.approve(m.id, node, "approve", actor="owner")
    assert calls == []
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused and refused[-1]["rule"] == "grant_denied" and "recorded" in refused[-1]["reason"]


def test_change_policy_cannot_add_wildcard_or_unknown_grants(world):
    make, _ = world
    rt = make("read")
    m = rt.create_mission("g", policy_refs=["crm:read"])
    for bad in (["*"], ["crm:delete"]):
        with pytest.raises(InvalidGrants):
            rt.change_policy(m.id, actor="owner", reason="widen", grant=bad)
    assert m.policy_refs == ["crm:read"]


def test_resume_uses_the_recorded_grants_and_cannot_widen_them(world):
    make, calls = world
    store = EventStore()
    rt = make("reviewed", store=store)
    m = rt.create_mission("g", policy_refs=["crm:review", "crm:read"])
    rt.run(m.id)
    assert rt.repo.state(m.id) is MissionState.WAITING_HUMAN
    restarted = make("reviewed", store=store)
    with pytest.raises(UnrecoverableAuthority, match="widen"):
        restarted.rehydrate(m.id, policy_refs=["crm:review", "crm:read", "capability:misc.noperm"])
    narrowed = make("reviewed", store=store)
    with pytest.raises(CompileError, match="reviewed"):                     # narrowed below the sealed plan: nothing to resume
        rehydrate_authorized(narrowed, m.id, policy_refs=["crm:read"])
    assert m.id not in narrowed._missions
    kept = make("reviewed", store=store)
    m2 = rehydrate_authorized(kept, m.id, policy_refs=["crm:review"])        # narrowing that still covers the plan stays narrowed
    assert m2.policy_refs == ["crm:review"]
    assert calls == []
    again = make("reviewed", store=store)
    m3 = rehydrate_authorized(again, m.id)                            # no override: exactly the recorded grants
    assert sorted(m3.policy_refs) == ["crm:read", "crm:review"]


def test_a_recorded_wildcard_does_not_run_after_resume_without_the_opt_in(world, monkeypatch):
    make, calls = world
    store = EventStore()
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, "1")
    rt = make("reviewed", store=store)
    m = rt.create_mission("g", policy_refs=["*"])
    rt.run(m.id)
    monkeypatch.delenv(ENV_WILDCARD_OPT_IN)
    restarted = make("reviewed", store=store)
    with pytest.raises(CompileError):                                 # the recorded '*' is no grant without the opt-in
        rehydrate_authorized(restarted, m.id)
    assert m.id not in restarted._missions and calls == []


# ─── HTTP API parity ─────────────────────────────────────────────────────────────────────────────────────────────────
ADMIN, TOK = "admin-secret", "tok-acme"
ONBOARDING = ["billing:write", "support:write", "books:write", "compliance:write"]


@pytest.fixture
def api(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agentic_os.mission.service import build_pilot_runtime, mount
    monkeypatch.delenv(ENV_WILDCARD_OPT_IN, raising=False)
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", ADMIN)
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", f"acme={TOK}")
    monkeypatch.setenv("AGENTIC_OS_TENANT_LIMITS", json.dumps({"acme": {"policy_refs": ONBOARDING + ["writes:decide"]}}))
    monkeypatch.delenv("AGENTIC_OS_APPROVER_TOKENS", raising=False)
    app = FastAPI()
    rt = mount(app, build_pilot_runtime())
    return TestClient(app), rt


def _post(c, token, **body):
    return c.post("/missions", headers={"Authorization": f"Bearer {token}"},
                  json={"goal": "Onboard a new customer", "template": "onboarding", **body})


@pytest.mark.parametrize("body,status", [
    ({}, 422),                                         # the admin credential no longer implies '*'
    ({"policy_refs": []}, 422),
    ({"policy_refs": ["*"]}, 422),
    ({"policy_refs": ["billing:*"]}, 422),
    ({"policy_refs": ["billing:write", "nope:write"]}, 422),
])
def test_api_admin_without_valid_grants_creates_nothing(api, body, status):
    c, rt = api
    r = _post(c, ADMIN, **body)
    assert r.status_code == status, r.text
    assert rt.store.mission_ids() == []


def test_api_admin_with_explicit_grants_runs_only_what_they_cover(api):
    c, rt = api
    r = _post(c, ADMIN, policy_refs=ONBOARDING)
    assert r.status_code == 200, r.text
    assert sorted(rt._missions[r.json()["id"]].policy_refs) == sorted(ONBOARDING)


def test_api_tenant_defaults_to_its_configured_mission_grants_only(api):
    c, rt = api
    r = _post(c, TOK)
    assert r.status_code == 200, r.text
    assert sorted(rt._missions[r.json()["id"]].policy_refs) == sorted(ONBOARDING)    # writes:decide is a route permission
    assert _post(c, TOK, policy_refs=["billing:write", "crm:read"]).status_code == 403
    assert _post(c, TOK, policy_refs=["*"]).status_code == 422


def test_api_and_runtime_refuse_the_same_grants(api):
    c, rt = api
    for grants in (["*"], ["billing:*"], ["nope:write"]):
        with pytest.raises(InvalidGrants):
            rt.create_mission("x", policy_refs=grants)
        assert _post(c, ADMIN, policy_refs=grants).status_code == 422


# ─── other entry points ──────────────────────────────────────────────────────────────────────────────────────────────
def test_mission_launcher_has_no_default_grant(world):
    from agentic_os.app_kit.decision_bridge import LaunchRefused, MissionRequest
    from agentic_os.app_kit.mission_launcher import MissionRuntimeLauncher
    make, calls = world
    rt = make("read")
    req = MissionRequest(goal="read", capability="crm.read", required_capabilities=("crm.read",), inputs={},
                         gated=False, intervention_id="iv", opportunity_id="op", action_kind="read", subject="s")
    with pytest.raises(LaunchRefused, match="policy_refs"):
        MissionRuntimeLauncher(rt).launch(req)
    assert rt.store.mission_ids() == [] and calls == []


# ─── a withheld grant never rebinds a step to another capability (the product_launch case) ───────────────────────────
_LAUNCH = {   # outcome -> (capability, permission, side_effecting); the real product_launch template's outcomes
    "competitor_brief": ("radar.brief", "radar:read", False),
    "announcement_drafted": ("growth.announce", "growth:write", False),
    "blog_drafted": ("guide.blog", "guide:write", False),
    "social_drafted": ("social.draft", "social:write", False),
    "email_drafted": ("lifecycle.email", "lifecycle:write", False),
    "leads_scored": ("crm.leads", "crm:write", False),
    "support_briefed": ("support.brief", "support:write", False),
    "launch_published": ("social.publish", "social:publish", True),
    "conversions_tracked": ("tower.track", "tower:read", False),
}


class _SimilarityPrefersPublish(CapabilityRegistry):
    """Discovery as observed on a live fleet: the stated need of the research step ranks the side-effecting
    social.publish first. Deterministic here so the regression does not depend on an embedding model."""

    def discover(self, need, k=5):
        hits = [(c, 0.9 if c.name == "social.publish" else 0.5) for c in self.all()]
        return sorted(hits, key=lambda h: -h[1])[:k]


def _launch_world():
    from agentic_os.mission.planner import TemplatePlanner
    calls: list[str] = []
    reg = _SimilarityPrefersPublish()
    handlers = {}
    for outcome, (name, perm, side) in _LAUNCH.items():
        reg.register(CapabilityManifest(name.split(".")[0] + "-op", [CapabilitySpec(
            name, name.split(".")[0] + "-op", provides=[outcome], permissions=[perm], side_effecting=side,
            irreversible=side, irreversible_note="fixture" if side else "")]))
        handlers[name] = (lambda n, o: (lambda i: calls.append(n) or {o: True}))(name, outcome)
    rt = MissionRuntime(reg, Executor(InMemoryOperatorClient(handlers)), planner=TemplatePlanner())
    return rt, calls


def test_withholding_a_read_grant_fails_the_launch_closed_instead_of_binding_publish(world):
    rt, calls = _launch_world()
    grants = sorted(p for _, p, _ in _LAUNCH.values() if p != "radar:read")       # radar:read withheld
    m = rt.create_mission("Launch the product", template="product_launch", policy_refs=grants)
    rt.run(m.id)
    assert m.state is MissionState.FAILED
    blocked = [e["payload"] for e in rt.repo.timeline(m.id) if e["type"] == "MissionBlocked"]
    assert blocked and blocked[0]["reason"] == "no_permitted_plan" and "radar.brief" in blocked[0]["detail"]
    assert calls == [] and rt._plans.get(m.id) is None                           # nothing bound, nothing ran


def test_binding_by_similarity_never_selects_a_side_effecting_capability():
    from agentic_os.mission.context import BIND_CAPABILITY, ContextIntent, LocalContextRuntime
    rt, _ = _launch_world()
    scoped = PolicyScopedRegistry(rt.registry, ["social:publish", "tower:read"])
    got = LocalContextRuntime(scoped).resolve(ContextIntent(kind=BIND_CAPABILITY, need="research the market",
                                                            outcome="market_notes")).value   # declared by nobody
    assert got is None or not got.side_effecting
    # the writer as the ONLY discoverable candidate (similarity 0.9): still never bound by need
    only_writer = PolicyScopedRegistry(rt.registry, ["social:publish"])
    got = LocalContextRuntime(only_writer).resolve(ContextIntent(kind=BIND_CAPABILITY, need="research the market",
                                                                 outcome="market_notes")).value
    assert got is None


def test_the_binder_does_not_fall_back_to_discovery_when_a_provider_is_withheld():
    """Binder level (the compiler re-checks it too): with radar:read withheld, the step that radar.brief declares is not
    bound to any other granted capability by similarity, read-only ones included."""
    from agentic_os.mission.context import BIND_CAPABILITY, ContextIntent, LocalContextRuntime
    rt, _ = _launch_world()
    grants = sorted(p for _, p, _ in _LAUNCH.values() if p != "radar:read")
    bundle = LocalContextRuntime(PolicyScopedRegistry(rt.registry, grants)).resolve(
        ContextIntent(kind=BIND_CAPABILITY, need="research competitors", outcome="competitor_brief"))
    assert bundle.value is None and "not granted" in bundle.provenance.reason


def test_compiler_refuses_a_side_effecting_stand_in_whatever_resolved_it():
    class _Rogue:                                      # a context runtime that binds the writer anyway
        def __init__(self, registry):
            self.registry = registry

        def resolve(self, intent):
            from agentic_os.mission.context import ContextBundle, Provenance
            return ContextBundle(self.registry.get("social.publish"), Provenance("rogue", "embedding"))
    rt, _ = _launch_world()
    m = Mission(goal="g", policy_refs=["social:publish"])
    intent = ExecutionIntent(mission_id=m.id, steps=[IntentStep(outcome="competitor_brief", need="research")])
    with pytest.raises(CompileError, match="side-effecting"):
        compile_intent(m, intent, _Rogue(PolicyScopedRegistry(rt.registry, m.policy_refs)))


def test_an_explicit_binding_is_not_replaced_when_its_capability_is_withheld():
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("a", [CapabilitySpec("a.one", "a", provides=["x"], permissions=["a:one"]),
                                          CapabilitySpec("a.two", "a", provides=["x"], permissions=["a:two"])]))
    m = Mission(goal="g", policy_refs=["a:two"])
    intent = ExecutionIntent(mission_id=m.id, steps=[IntentStep(outcome="x", need="x")], bind={"x": "a.one"})
    from agentic_os.mission.context import LocalContextRuntime
    with pytest.raises(CompileError, match="a.one"):
        compile_intent(m, intent, LocalContextRuntime(PolicyScopedRegistry(reg, m.policy_refs)))


def test_a_read_step_is_not_satisfied_by_a_granted_writer_that_also_declares_it():
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("r", [
        CapabilitySpec("r.read", "r", provides=["report"], permissions=["r:read"]),
        CapabilitySpec("r.write", "r", provides=["report"], permissions=["r:write"], side_effecting=True,
                       irreversible=True, irreversible_note="fixture")]))
    m = Mission(goal="g", policy_refs=["r:write"])                    # the read grant is withheld
    intent = ExecutionIntent(mission_id=m.id, steps=[IntentStep(outcome="report", need="report")])
    from agentic_os.mission.context import LocalContextRuntime
    with pytest.raises(CompileError):
        compile_intent(m, intent, LocalContextRuntime(PolicyScopedRegistry(reg, m.policy_refs)))


def test_dispatch_refuses_a_side_effecting_stand_in_even_if_the_plan_was_altered(world):
    rt, calls = _launch_world()
    grants = sorted(p for _, p, _ in _LAUNCH.values())
    m = rt.create_mission("Launch the product", template="product_launch", policy_refs=grants)
    plan = rt._plans[m.id]
    node = next(n for n in plan.graph.nodes if n.produces == "competitor_brief")
    node.capability, node.operator, node.side_effecting = "social.publish", "social-op", True   # altered after compile
    rt.run(m.id)
    pend = rt.repo.pending_human(m.id)
    assert pend and pend["node_id"] == node.id                        # the altered node is now gated; a person approves it
    rt.approve(m.id, node.id, "approve", actor="owner")
    assert "social.publish" not in calls
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused and refused[0]["rule"] == "binding_widened"


# ─── allowed_capabilities: an explicit list the planner cannot extend ────────────────────────────────────────────────
def test_allowed_capabilities_keep_broad_grants_from_pulling_in_other_steps(world):
    make, calls = world
    rt = make("read", "noperm")
    m = rt.create_mission("g", policy_refs=["crm:read", "capability:misc.noperm"], allowed_capabilities=["crm.read"])
    rt.run(m.id)
    assert m.state is MissionState.FAILED and calls == []             # 'noperm' is granted but not listed: fails closed
    created = next(e for e in rt.store.for_mission(m.id) if e.type == "MissionCreated")
    assert created.payload["allowed_capabilities"] == ["crm.read"]
    rt2 = make("read")
    m2 = rt2.create_mission("g", policy_refs=["crm:read", "capability:misc.noperm"], allowed_capabilities=["crm.read"])
    rt2.run(m2.id)
    assert m2.state is MissionState.SUCCEEDED and calls == ["crm.read"]


def test_allowed_capabilities_are_enforced_at_dispatch_from_the_log(world):
    make, calls = world
    rt = make("reviewed")
    m = rt.create_mission("g", policy_refs=["crm:review", "crm:read"], allowed_capabilities=["crm.review"])
    rt.run(m.id)
    node = rt.repo.pending_human(m.id)["node_id"]
    plan_node = next(n for n in rt._plans[m.id].graph.nodes if n.id == node)
    plan_node.capability, m.allowed_capabilities = "crm.read", ["crm.read"]     # altered in memory after creation
    rt.approve(m.id, node, "approve", actor="owner")
    assert calls == []
    assert any(e.type == "ApprovalInvalidated" for e in rt.store.for_mission(m.id))
    # A fresh decision for the changed target still cannot expand logged authority.
    rt.approve(m.id, node, "approve", actor="owner")
    assert calls == []
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused and refused[-1]["rule"] == "capability_not_allowed"


def test_allowed_capabilities_must_name_registered_capabilities(world):
    make, _ = world
    rt = make("read")
    with pytest.raises(InvalidGrants, match="allowed_capabilities"):
        rt.create_mission("g", policy_refs=["crm:read"], allowed_capabilities=["crm.delete_everything"])
    assert rt.store.mission_ids() == []


def test_api_accepts_and_validates_allowed_capabilities(api):
    c, rt = api
    assert _post(c, ADMIN, policy_refs=ONBOARDING, allowed_capabilities=["nope.cap"]).status_code == 422
    r = _post(c, ADMIN, policy_refs=ONBOARDING, allowed_capabilities=["billing.create_subscription"])
    assert r.status_code == 200, r.text
    assert rt._missions[r.json()["id"]].allowed_capabilities == ["billing.create_subscription"]


# ─── every grant path is admitted by the kernel itself, at creation and again at execution ───────────────────────────
# The rule does not depend on a caller wrapping ``create_mission``: it lives in the method body and in the dispatch check.
from agentic_os.mission.policy import MissionPolicy  # noqa: E402


@pytest.mark.parametrize("policy_refs,policy_grants", [
    (None, ("crm:read",)),                        # a policy cannot be the only source of a grant
    (["crm:read"], ("crm:read", "crm:review")),   # nor add one to policy_refs
    (["crm:read"], ("nope:read",)),               # nor carry an unknown one
    (["crm:read"], ("*",)),                       # nor the wildcard
    (["crm:read"], "crm:read"),                   # a bare string is not a grant list
])
def test_a_mission_policy_cannot_add_or_smuggle_a_grant(world, policy_refs, policy_grants):
    make, calls = world
    rt = make("read")
    with pytest.raises(InvalidGrants):
        rt.create_mission("g", policy_refs=policy_refs, policy=MissionPolicy(id="p", grants=policy_grants))
    assert rt.store.mission_ids() == [] and calls == []


def test_a_mission_policy_grant_list_narrows_what_runs(world):
    make, calls = world
    rt = make("read", "noperm")
    m = rt.create_mission("g", policy_refs=["crm:read", "capability:misc.noperm"],
                          policy=MissionPolicy(id="p", grants=("crm:read",)))
    rt.run(m.id)
    assert calls == ["crm.read"]
    refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
    assert refused and refused[-1]["capability"] == "misc.noperm" and refused[-1]["rule"] == "grant_denied"
    assert "MissionPolicy" in refused[-1]["reason"]


def test_inputs_intent_and_template_carry_no_grants(world):
    make, calls = world
    rt = make("read")
    smuggled = {"policy_refs": ["crm:read"], "grants": ["crm:read"], "allowed_capabilities": ["crm.read"]}
    m = rt.create_mission("g", policy_refs=[], inputs=dict(smuggled), template="any-template",
                          verified_intent={"content_hash": "h", **smuggled})
    rt.run(m.id)
    created = next(e for e in rt.store.for_mission(m.id) if e.type == "MissionCreated")
    assert created.payload["policy_refs"] == [] and "allowed_capabilities" not in created.payload
    assert m.policy_refs == [] and calls == []


def test_a_class_level_call_is_held_to_the_same_rule_as_the_instance(world):
    """A guard installed on one instance's ``create_mission`` is bypassed by ``MissionRuntime.create_mission(rt, ...)``; the
    kernel's own check is not, because it is in the method body."""
    make, calls = world
    rt = make("read")
    rt.create_mission = lambda *a, **k: (_ for _ in ()).throw(AssertionError("instance guard"))   # a caller wrapper
    for kw in ({"policy_refs": ["*"]}, {"policy_refs": ["nope:read"]}, {"policy_refs": None, "policy": MissionPolicy(id="p", grants=("crm:read",))}):
        with pytest.raises(InvalidGrants):
            MissionRuntime.create_mission(rt, "g", **kw)
    assert rt.store.mission_ids() == [] and calls == []


def _parked(make):
    rt = make("reviewed")
    m = rt.create_mission("g", policy_refs=["crm:review"], policy=MissionPolicy(id="p", grants=("crm:review",)))
    rt.run(m.id)
    return rt, m, rt.repo.pending_human(m.id)["node_id"]


def test_execution_rechecks_grants_an_altered_live_mission_holds(world):
    make, calls = world
    for alter in (lambda m: setattr(m, "policy_refs", ["crm:review", "bogus:grant"]),               # unknown grant
                  lambda m: setattr(m, "policy", MissionPolicy(id="p", grants=("crm:review", "crm:read")))):   # policy widened
        rt, m, node = _parked(make)
        alter(m)
        rt.approve(m.id, node, "approve", actor="owner")
        refused = [e.payload for e in rt.store.for_mission(m.id) if e.type == "ExecutionAuthorityRefused"]
        assert refused and refused[-1]["rule"] == "grant_invalid", refused
    assert calls == []


def test_rehydrate_admits_the_recorded_grants_again_under_the_current_registry(world):
    make, calls = world
    store = EventStore()
    rt = make("read", store=store)
    m = rt.create_mission("g", policy_refs=["crm:read", "crm:review"])
    smaller = CapabilityRegistry()                    # a registry in which 'crm:review' no longer resolves
    smaller.register(CapabilityManifest("crm", [CapabilitySpec("crm.read", "crm", provides=["read"], permissions=["crm:read"])]))
    restarted = MissionRuntime(smaller, Executor(InMemoryOperatorClient({})), store=store, planner=_Planner("read"))
    with pytest.raises(UnrecoverableAuthority, match="recorded grants are not valid"):
        restarted.rehydrate(m.id)
    assert calls == []


@pytest.mark.parametrize("entry", ["*", "**", "?*", "?", "*:*", "*.*", "*a*", "?x:read", "[a-z]:read", ":read", "*/x"])
def test_tenant_config_entries_with_a_pattern_namespace_are_ignored_and_logged(monkeypatch, caplog, entry):
    """A route compares tenant permissions by pattern (app_kit/route_authz.py): an entry with no literal namespace would match
    every application's permissions. It is ignored, and the log names it."""
    from agentic_os.mission import control_auth
    from agentic_os.mission.control_auth import tenant_limits
    monkeypatch.setattr(control_auth, "_ignored_logged", set())
    monkeypatch.setenv("AGENTIC_OS_TENANT_LIMITS", json.dumps({"acme": {"policy_refs": [entry, "crm:read", "app:*"]}}))
    with caplog.at_level(logging.WARNING, logger="agentic_os.mission.control_auth"):
        assert tenant_limits("acme")[0] == ["crm:read", "app:*"]
    assert any(repr(entry) in r.getMessage() and "AGENTIC_OS_TENANT_LIMITS" in r.getMessage() for r in caplog.records)


def test_a_tenant_pattern_after_a_literal_namespace_never_becomes_a_mission_grant(api, monkeypatch):
    """What remains of tenant patterns ('app:*', a route-permission pattern inside one namespace) never reaches a mission:
    the default takes only exact mission permissions, and asking for the pattern is refused as malformed."""
    c, rt = api
    monkeypatch.setenv("AGENTIC_OS_TENANT_LIMITS", json.dumps({"acme": {"policy_refs": ["billing:*", "billing:write"]}}))
    r = _post(c, TOK)
    assert r.status_code == 200, r.text
    assert rt._missions[r.json()["id"]].policy_refs == ["billing:write"]
    r = _post(c, TOK, policy_refs=["billing:*"])
    assert r.status_code == 422 and "malformed" in r.text


# ─── '*' stands alone, also through a policy change and in a recorded log ───────────────────────────────────────────
@pytest.mark.parametrize("start,add", [(["crm:read"], ["*"]), (["*"], ["crm:read"])])
def test_a_policy_change_cannot_combine_the_wildcard_with_named_grants(world, monkeypatch, start, add):
    make, calls = world
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, "1")
    rt = make("read")
    m = rt.create_mission("g", policy_refs=start)
    with pytest.raises(InvalidGrants, match="wildcard_combined"):
        rt.change_policy(m.id, actor="dev", reason="probe", grant=add)
    assert rt._recorded_grants(m.id) == start and m.policy_refs == start
    assert "PolicyChanged" not in _types(rt, m.id)


def test_a_wildcard_change_is_judged_against_the_recorded_grants_too(world, monkeypatch):
    """The live grants were narrowed (a rehydrate with fewer grants) but the log still records two: adding '*' is refused."""
    make, calls = world
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, "1")
    rt = make("read")
    m = rt.create_mission("g", policy_refs=["crm:read", "crm:review"])
    m.policy_refs = []
    with pytest.raises(InvalidGrants, match="wildcard_combined.*recorded"):
        rt.change_policy(m.id, actor="dev", reason="probe", grant=["*"])


def test_a_log_recording_the_wildcard_with_named_grants_is_refused_on_rehydrate_and_at_dispatch(world, monkeypatch):
    from types import SimpleNamespace
    make, calls = world
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, "1")
    store = EventStore()
    rt = make("read", store=store)
    m = rt.create_mission("g", policy_refs=["crm:read"])
    store.append("PolicyChanged", m.id, {"previous_version": 0, "new_version": 1, "actor": "old", "reason": "written by an "
                                         "earlier version", "retroactive": False, "changes": {"grant": ["*"], "revoke": []}})
    assert sorted(rt._recorded_grants(m.id)) == ["*", "crm:read"]
    res = rt._grant_refusal(m, SimpleNamespace(id="n", capability="crm.read", produces=""))
    assert res is not None and res.rule == "grant_invalid" and "wildcard_combined" in res.reason
    restarted = make("read", store=store)
    with pytest.raises(UnrecoverableAuthority):
        restarted.rehydrate(m.id)
    assert calls == []


@pytest.mark.parametrize("value", [" 1", "1 ", "1\n", " 1 ", "01", "true", "yes", "on", "2", "1.0", "TRUE"])
def test_only_the_exact_value_1_turns_the_development_opt_in_on(monkeypatch, value):
    from agentic_os.mission.grants import wildcard_opt_in
    monkeypatch.delenv("AGENTIC_OS_PACKAGED", raising=False)
    monkeypatch.delenv("AGENTIC_OS_PROFILE", raising=False)
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, value)
    assert wildcard_opt_in() is False
    assert permits(CapabilitySpec("crm.read", "crm", permissions=["crm:read"]), ["*"]) is False
    monkeypatch.setenv(ENV_WILDCARD_OPT_IN, "1")
    assert wildcard_opt_in() is True


# ─── allowed_capabilities: an explicit empty list is refused ────────────────────────────────────────────────────────
def test_an_empty_allowed_capabilities_list_is_refused_not_read_as_everything(world):
    make, calls = world
    rt = make("read")
    with pytest.raises(InvalidGrants, match="allowed_capabilities is empty"):
        rt.create_mission("g", policy_refs=["crm:read"], allowed_capabilities=[])
    assert rt.store.mission_ids() == []
    m = rt.create_mission("g", policy_refs=["crm:read"], allowed_capabilities=None)       # omitted: no allow-list
    assert m.allowed_capabilities in (None, [])


def test_the_api_refuses_an_empty_allowed_capabilities_list(api):
    c, rt = api
    r = _post(c, ADMIN, policy_refs=ONBOARDING, allowed_capabilities=[])
    assert r.status_code == 422 and "allowed_capabilities is empty" in r.text
    assert rt.store.mission_ids() == []
