"""Drive ``tests/dispatch_conformance.json`` against the Python Mission Runtime.

The JSON file states the rules without naming any implementation: a given state (envelope, log tail, ledger state), a request, and
the expected decision. This driver builds that state, checks that what it built is what the case declares, issues the request and
compares. A case the driver cannot build, or a declared field it does not know, fails: the fixture and the runtime cannot drift."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from agentic_os.evidence_query.authz import StaticCeiling
from agentic_os.mission import fork_join
from agentic_os.mission.authority import (Action, AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant, SqliteEnvelopeStore,
                                          SqliteLedger)
from agentic_os.mission.executor import Executor
from agentic_os.mission.fork_join import BranchSpec, ForkSpec, JoinSpec, branch_node_id
from agentic_os.mission.policy import Effect, MissionPolicy, PolicyRule
from agentic_os.mission.registry import CapabilityRegistry
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import CapabilityManifest, CapabilitySpec, ExecutionIntent, IntentStep, MissionState
from tests._principals import authn

FIXTURE = json.loads((Path(__file__).parent / "dispatch_conformance.json").read_text(encoding="utf-8"))
CASES = {c["id"]: c for c in FIXTURE["cases"]}
KEY, TENANT = FIXTURE["model"]["envelope_key"], FIXTURE["model"]["tenant"]
GIVEN_FIELDS = {"envelope", "log", "ledger", "reached_by", "approval_required", "revoked_before_request", "arguments",
                "policy_deny_before_request"}
FID = "f1"


class Provider:
    def __init__(self):
        self.calls: list = []                    # (capability, execution claims)

    def invoke(self, operator, capability, inputs, idempotency_key, **kw):
        self.calls.append((capability, dict(inputs.get("_exec_auth") or {})))
        return {"ok": True, "executed": True}

    def count(self, capability):
        return sum(1 for c, _ in self.calls if c == capability)


class Plan:
    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id, steps=[IntentStep(outcome="acted", need="act")])


class World:
    def __init__(self, tmp_path, given):
        assert not set(given) - GIVEN_FIELDS, f"the driver does not know {set(given) - GIVEN_FIELDS}"
        self.tmp, self.given, self.provider = tmp_path, given, Provider()
        self.envelopes = SqliteEnvelopeStore(str(tmp_path / "authority.db"))
        self.ledger = SqliteLedger(str(tmp_path / "usage.db"))
        self.guard = AuthorityGuard(self.envelopes, self.ledger)
        if given["envelope"] is not None:
            self.envelope(given["envelope"])

    def envelope(self, declared):
        now = time.time()
        grants = tuple(Grant(**{**g, "resources": tuple((k, tuple(v)) for k, v in g.get("resources", []))}) for g in declared["grants"])
        self.envelopes.put(AuthorityEnvelope(tenant=TENANT, principal="owner", mission_id=KEY, issued_at=now - 10, expires_at=now + 3600,
                                             grants=grants, budget=AutonomyBudget(**declared["budget"])))

    def boot(self):
        reg = CapabilityRegistry()
        reg.register(CapabilityManifest("w", [
            CapabilitySpec("w.act", "w", provides=["acted"], side_effecting=True,
                           approval_required=bool(self.given.get("approval_required")))]))
        rt = MissionRuntime(reg, Executor(self.provider), store=EventStore(str(self.tmp / "events.jsonl")),
                            planner=Plan(), authority=self.guard, authority_key=lambda m: KEY)
        rt.forks.poll_s = 0.002
        return rt

    def mission(self, rt):
        m = rt.create_mission("conformance", policy_refs=["*"], tenant=TENANT, principal="owner")
        node = next(n for n in rt._plans[m.id].graph.nodes if n.capability == "w.act")
        node.inputs.update(self.given.get("arguments") or {})
        return m, node

    def restart(self, mid):
        rt = self.boot()
        rt.rehydrate(mid)
        rt.grant_resume(mid, principal=authn("owner"), ceiling=StaticCeiling({f"evidence.{TENANT}"}), scope=TENANT)
        return rt


@pytest.fixture(autouse=True)
def profile(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTIC_OS_PROFILE", FIXTURE["model"]["profile"])
    monkeypatch.setenv("AGENTIC_OS_REPLAY_DB", str(tmp_path / "replay.db"))


def set_ledger(world, lease_id, state):
    """Bring the reservation to the declared state through the ledger's own transitions."""
    if state == "none":
        assert world.guard.lease(lease_id) is None
        return
    if world.guard.lease(lease_id) is None:
        action = Action(capability="w.act", arguments={}, risk_tier=1, side_effecting=True)
        assert world.guard.authorize(KEY, TENANT, action, lease_id=lease_id,
                                     lease_meta={"kind": "mission", "idempotency_key": "k"}).allowed
    if state in ("dispatched", "unknown", "settled"):
        world.guard.dispatch_once(lease_id)
    if state == "unknown":
        world.guard.unknown(lease_id)
    if state == "settled":
        world.guard.settle(lease_id)
    if state == "released":
        world.guard.release(lease_id)
    assert world.guard.lease(lease_id)["state"] == state


def event_of(declared, node):
    kind, _, qualifier = declared.partition(":")
    payload = {"node_id": node.id, "capability": node.capability}
    if kind == "NodeSucceeded":
        payload["result"] = {"ok": True, "executed": True}
    elif kind == "VerificationFailed":
        decision, _, held = qualifier.partition(":")
        payload.update(decision=decision, checks=[{"stage": "assertion", "passed": False, "detail": "review"}])
        if held == "with_result":
            payload["result"] = {"ok": True, "executed": True}
    elif kind == "NodeParked":
        payload["human_task"] = {"id": "h1", "kind": qualifier, "prompt": "verify", "options": ["accept", "reject"]}
    elif kind == "ReconciliationRequired":
        payload.update(lease_id=f"{node.mission}:{node.id}:a1", attempt=1, reason="x")
    elif kind == "ReconciliationResolved":
        assert qualifier == "not_executed"
        payload.update(executed=False, lease_id=f"{node.mission}:{node.id}:a1")
    else:
        assert kind in ("NodeDispatched", "NodeResumed", "VerificationOverridden", "ApprovalGranted", "ApprovalInvalidated"), declared
    return kind, payload


def observe(world, rt, mid, capability, attempt_id, before, *, extra_rule=None):
    """(decision, rule, sends, reservation state) as the fixture names them."""
    sends = world.provider.count(capability) - before
    lease = world.guard.lease(attempt_id)
    events = rt.store.for_mission(mid)
    refused = [e.payload.get("rule") for e in events
               if e.type in ("ExecutionAuthorityRefused", "AuthorityDeclined", "StandingGrantDeclined")]
    pending = rt.repo.pending_human(mid)
    state = rt.repo.state(mid)
    rule = extra_rule or (refused[-1] if refused else None)
    if sends:
        claims = next(c for cap, c in reversed(world.provider.calls) if cap == capability)
        if capability == "w.act":
            assert claims.get("lease_id") == attempt_id, "a request was sent without the reservation it must hold"
        decision, rule = "dispatch", None
    elif rt.repo.pending_reconciliation(mid):
        decision, rule = "park_reconciliation", None
    elif pending and pending.get("kind") == "verification":
        decision = "wait_verification"
    elif pending:
        decision = "park_approval"
    elif any(e.type == "PolicyDenied" for e in events):
        decision, rule = "refuse", "policy_denied"
    elif any(e.type == "VerificationFailed" and e.payload.get("decision") == "reject" for e in events):
        decision, rule = "refuse", "verification_rejected"
    elif state is MissionState.SUCCEEDED:
        decision, rule = "record_without_dispatch", None
    else:
        decision = "refuse"
    return decision, rule, sends, (lease or {}).get("state", "none")


def drive_step(world, case):
    given, request = world.given, case["request"]
    rt = world.boot()
    m, node = world.mission(rt)
    node.mission = m.id
    attempt = case["expect"]["reservation"]["attempt"]
    attempt_id = f"{m.id}:{node.id}:a{attempt}"
    if "ledger" in given:                                      # a restart over a given log tail and ledger state
        set_ledger(world, f"{m.id}:{node.id}:a1", given["ledger"])
        for declared in given["log"]:
            kind, payload = event_of(declared, node)
            rt.store.append(kind, m.id, payload)
        assert [e.type for e in rt.store.for_mission(m.id) if e.payload.get("node_id") == node.id] == [d.split(":")[0] for d in given["log"]]
        rt2 = world.restart(m.id)
        rt2.run(m.id)
        return observe(world, rt2, m.id, "w.act", attempt_id, 0)
    for declared in given.get("log", []):
        kind, payload = event_of(declared, node)
        rt.store.append(kind, m.id, payload)
    if given.get("approval_required") and request != "run":
        rt.run(m.id)
        assert rt.repo.pending_human(m.id) is not None and world.provider.calls == []
    if given.get("revoked_before_request"):
        world.envelopes.revoke(KEY)
    if given.get("policy_deny_before_request"):
        m.policy = MissionPolicy(id="p", version="1", rules=(PolicyRule("stop", Effect.DENY, "cap:w.act", reason="stopped"),))
    if request == "run":
        rt.run(m.id)
    else:
        edit = None if request == "approve" else request["approve"]["edit"]
        rt.approve(m.id, node.id, "approve", edit=edit, principal=authn("alice", tenant=TENANT))
    return observe(world, rt, m.id, "w.act", attempt_id, 0)


def drive_branch(world, case):
    rt = world.boot()
    m, _ = world.mission(rt)
    nid = branch_node_id(m.id, FID, "A")
    spec = ForkSpec(FID, [BranchSpec("A", "w.act")], JoinSpec("all", None, None, "fail", True))
    state = world.given["ledger"]

    def die(*a, **k):
        raise fork_join.SimulatedCrash("recorded started, not yet marked dispatched")
    rt._lease_dispatched = die
    if state == "none":                                   # write the state: a start recorded with nothing reserved
        rt._authority_gate = lambda *a, **k: ("run", None)
        rt._dispatch_reservation = lambda *a, **k: ("unaccounted", None)
    with pytest.raises(fork_join.SimulatedCrash):
        rt.forks.run_fork(m.id, spec)
    assert [e.type for e in rt.store.for_mission(m.id) if e.type.startswith("Branch")] == world.given["log"]
    set_ledger(world, f"{m.id}:{nid}:a1", state)
    fork_join._LIVE_OWNERS.clear()
    rt2 = world.restart(m.id)
    result = rt2.forks.run_fork(m.id, spec)
    attempt_id = f"{m.id}:{nid}:a{case['expect']['reservation']['attempt']}"
    sends = world.provider.count("w.act")
    lease = (world.guard.lease(attempt_id) or {}).get("state", "none")
    failed = [e.payload["reason"] for e in rt2.store.for_mission(m.id) if e.type == "BranchFailed"]
    if sends:
        return "dispatch", None, sends, lease
    if result.status == "awaiting_reconciliation":
        return "park_reconciliation", None, 0, lease
    return "refuse", failed[-1] if failed else None, 0, lease


def test_the_fixture_is_well_formed():
    assert FIXTURE["schema"] == "agentic-os.dispatch-conformance/v1" and len(CASES) == len(FIXTURE["cases"])
    decisions = set(FIXTURE["model"]["decisions"])
    for case in CASES.values():
        assert set(case) == {"id", "title", "given", "request", "expect"} and case["expect"]["decision"] in decisions
        assert set(case["expect"]) == {"decision", "rule", "sends", "reservation", "why"}
        assert (case["expect"]["sends"] > 0) == (case["expect"]["decision"] == "dispatch")
    # both sides of every area: what is sent and what is not
    for area in ("DS-R", "DS-B", "DS-Q"):
        seen = {c["expect"]["decision"] == "dispatch" for i, c in CASES.items() if i.startswith(area)}
        assert seen == {True, False}, area


@pytest.mark.parametrize("case_id", sorted(CASES))
def test_conformance(case_id, tmp_path):
    case = CASES[case_id]
    world = World(tmp_path, case["given"])
    drive = drive_branch if case["request"] == "run_fork" else drive_step
    decision, rule, sends, reservation = drive(world, case)
    want = case["expect"]
    assert (decision, sends, reservation) == (want["decision"], want["sends"], want["reservation"]["state"]), want["why"]
    if want["rule"] is not None:
        assert rule == want["rule"], want["why"]
