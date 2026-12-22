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
from agentic_os.mission.compensation_runner import run_saga
from agentic_os.mission.executor import Executor
from agentic_os.mission.fork_join import BranchSpec, ForkSpec, JoinSpec, branch_node_id
from agentic_os.mission.policy import Effect, MissionPolicy, PolicyRule
from agentic_os.mission.registry import CapabilityRegistry
from agentic_os.mission.runtime import CeilingHeld, CompensationNotAuthorized, MissionRuntime
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import CapabilityManifest, CapabilitySpec, ExecutionIntent, IntentStep, MissionState
from tests._principals import authn
from tests._grants import registry_grants

FIXTURE = json.loads((Path(__file__).parent / "dispatch_conformance.json").read_text(encoding="utf-8"))
CASES = {c["id"]: c for c in FIXTURE["cases"]}
KEY, TENANT = FIXTURE["model"]["envelope_key"], FIXTURE["model"]["tenant"]
GIVEN_FIELDS = {"envelope", "log", "ledger", "reached_by", "approval_required", "revoked_before_request", "arguments",
                "policy_deny_before_request", "forward", "history", "undo_requires_approval", "undo_authorization", "newer_version", "expired_before_request",
                "undo_reports"}
FID = "f1"


class Crash(BaseException):
    pass


class NotApplied(RuntimeError):
    not_applied = True


class Provider:
    def __init__(self):
        self.calls: list = []                    # (capability, execution claims)
        self.die_on = ""
        self.not_applied_on = ""
        self.on_failing_step = lambda: None

    def invoke(self, operator, capability, inputs, idempotency_key, **kw):
        self.calls.append((capability, dict(inputs.get("_exec_auth") or {})))
        if capability == self.die_on:
            self.die_on = ""
            raise Crash()
        if capability == self.not_applied_on:
            raise NotApplied("nothing was applied")
        if capability == "w.after":
            self.on_failing_step()
            raise NotApplied("nothing was applied")
        if capability == "w.verify":
            return {"verified": True, "observed": {"gone": True}}
        return {"ok": True, "executed": True, "undone": True}

    def count(self, capability):
        return sum(1 for c, _ in self.calls if c == capability)


class Plan:
    def __init__(self, compensation):
        self.compensation = compensation

    def plan(self, mission_id, goal, context):
        steps = [IntentStep(outcome="acted", need="act")]
        if self.compensation:
            steps.append(IntentStep(outcome="finished", need="after", inputs_from=["acted"]))
        return ExecutionIntent(mission_id=mission_id, steps=steps)


class World:
    def __init__(self, tmp_path, given):
        assert not set(given) - GIVEN_FIELDS, f"the driver does not know {set(given) - GIVEN_FIELDS}"
        self.tmp, self.given, self.provider = tmp_path, given, Provider()
        self.compensation = given.get("forward") == "applied"
        self.envelopes = SqliteEnvelopeStore(str(tmp_path / "authority.db"))
        self.ledger = SqliteLedger(str(tmp_path / "usage.db"))
        self.guard = AuthorityGuard(self.envelopes, self.ledger)
        if given["envelope"] is not None:
            self.envelope(given["envelope"])

    def envelope(self, declared):
        now = time.time()
        grants = tuple(Grant(**{**g, "resources": tuple((k, tuple(v)) for k, v in g.get("resources", []))}) for g in declared["grants"])
        self.envelopes.put(AuthorityEnvelope(tenant=TENANT, principal="owner", mission_id=KEY, issued_at=now - 10, expires_at=now + 3600,
                                             grants=grants, forbidden=tuple(declared.get("forbidden", ())),
                                             budget=AutonomyBudget(**declared["budget"])))

    def boot(self):
        undo = {"supported": True, "capability": "w.undo", "verify": "w.verify",
                **({"requires_approval": True} if self.given.get("undo_requires_approval") else {})}
        reg = CapabilityRegistry()
        reg.register(CapabilityManifest("w", [
            CapabilitySpec("w.act", "w", provides=["acted"], side_effecting=True,
                           approval_required=bool(self.given.get("approval_required")),
                           **({"compensation": undo} if self.compensation else {})),
            CapabilitySpec("w.undo", "w", side_effecting=True), CapabilitySpec("w.verify", "w"),
            CapabilitySpec("w.after", "w", provides=["finished"], side_effecting=True, irreversible=True, irreversible_note="fixture")]))
        rt = MissionRuntime(reg, Executor(self.provider), store=EventStore(str(self.tmp / "events.jsonl")),
                            planner=Plan(self.compensation), authority=self.guard, authority_key=lambda m: KEY)
        rt.forks.poll_s = 0.002
        return rt

    def mission(self, rt):
        m = rt.create_mission("conformance", policy_refs=registry_grants(rt), tenant=TENANT, principal="owner",
                              failure_policy="COMPENSATE_DECLARED" if self.compensation else "")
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
               if e.type in ("ExecutionAuthorityRefused", "CompensationDenied", "AuthorityDeclined", "StandingGrantDeclined")]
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
        try:
            rt.approve(m.id, node.id, "approve", edit=edit, principal=authn("alice", tenant=TENANT, roles=("approver",)))
        except CeilingHeld as held:
            # a full cumulative limit refuses the approval itself: nothing is recorded and the step stays parked, held by that limit
            assert not [e for e in rt.store.for_mission(m.id) if e.type == "ApprovalGranted"]
            return observe(world, rt, m.id, "w.act", attempt_id, 0, extra_rule=held.ceiling["rule"])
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


def drive_compensation(world, case):
    given, request, history = world.given, case["request"], world.given.get("history")
    rt = world.boot()
    final = given["envelope"]
    if history in ("denied", "denied_then_granted"):
        world.envelope({"grants": [g for g in final["grants"] if not g["capability"].startswith("compensate:")], "budget": final["budget"]})
    if history in ("authorized_without_result", "uncertain"):
        world.provider.die_on = "w.undo"
    if given.get("undo_reports") == "not_applied":
        world.provider.not_applied_on = "w.undo"
    if history == "executed_not_settled":
        real = rt.store.append

        def append(type, mission_id, payload):
            out = real(type, mission_id, payload)
            if type == "CompensationExecuted":
                raise Crash()
            return out
        rt.store.append = append
    if given.get("expired_before_request"):
        world.provider.on_failing_step = lambda: setattr(world.guard, "clock", lambda: time.time() + 7200)
    if given.get("revoked_before_request") and history is None:
        # the forward step has run; the owner revokes while the later step is failing, before the saga
        world.provider.on_failing_step = lambda: world.envelopes.revoke(KEY)
    m, node = world.mission(rt)
    attempt_id = f"{m.id}:{node.id}:undo:a{case['expect']['reservation']['attempt']}"
    interrupted = history in ("authorized_without_result", "uncertain", "executed_not_settled")
    if request in ("saga", "run") and history is None:
        rt.run(m.id)                                             # the later step fails: the saga is the request
        return observe_undo(world, rt, m, attempt_id, 0)
    if interrupted:
        with pytest.raises(Crash):
            rt.run(m.id)
        assert world.guard.lease(f"{m.id}:{node.id}:undo:a1")["state"] == "dispatched"
        if history == "uncertain":
            rt.run(m.id)                                          # the next run records it uncertain and stops for a person
            assert rt.repo.state(m.id) is MissionState.COMPENSATION_FAILED
    else:
        rt.run(m.id)
    if request == "compensate" and history is None:
        pass                                                     # the saga was denied; now a person asks
    if history == "denied_then_granted":
        world.envelope(final)
    if given.get("revoked_before_request") and history is not None:
        world.envelopes.revoke(KEY)
    if given.get("newer_version"):
        world.envelope(final)                                    # a newer authority version, put after the revocation
    if given.get("undo_authorization"):
        rt.authorize_undo(m.id, principal=authn("owner", tenant=TENANT, method="projects-sign-in"), ceiling=StaticCeiling({f"mission.{TENANT}.authorize_undo"}),
                          reason="the owner authorizes the undo of what was applied", ttl_s=86400)
    if history == "approval_required":
        assert any(e.type == "CompensationApprovalRequired" for e in rt.store.for_mission(m.id))
    before = world.provider.count("w.undo")
    who = authn("ops", tenant=TENANT)
    mark = len(rt.store.for_mission(m.id))
    extra = None
    if request == "saga":
        run_saga(rt, m, rt._plans[m.id])
    elif request == "run":
        rt.run(m.id)
    elif request == "retry":
        rt.compensation_intervention(m.id, "retry", reason="try the undo again", principal=who)
    elif request == "approve_compensation":
        rt.compensation_intervention(m.id, "approve", node_id=node.id, reason="approve the undo", principal=who)
    elif request in ("compensate", "compensate_without_permission"):
        permitted = {f"mission.{TENANT}.compensate"} if request == "compensate" else {"mission.other.inspect"}
        try:
            rt.compensate(m.id, principal=who, ceiling=StaticCeiling(permitted), reason="a person asks for the undo")
        except CompensationNotAuthorized:
            extra = [e.payload["reason"] for e in rt.store.for_mission(m.id)[mark:] if e.type == "CompensationOperatorRefused"][-1]
    else:
        raise AssertionError(f"unknown request {request!r}")
    return observe_undo(world, rt, m, attempt_id, before, extra_rule=extra)


def observe_undo(world, rt, m, attempt_id, before, *, extra_rule=None):
    sends = world.provider.count("w.undo") - before
    lease = (world.guard.lease(attempt_id) or {}).get("state", "none")
    events = rt.store.for_mission(m.id)
    status = None
    from agentic_os.mission.compensation import fold_compensation
    for st in fold_compensation(events).values():
        status = st
    if sends:
        return "dispatch", None, sends, lease
    if extra_rule:
        return "refuse", extra_rule, 0, lease
    if status and status.get("uncertain"):
        return "park_reconciliation", None, 0, lease
    if status and status["status"] in ("compensated", "executed_unverified"):
        return "record_without_dispatch", None, 0, lease
    denied = [e.payload["rule"] for e in events if e.type == "CompensationDenied"]
    return "refuse", denied[-1] if denied else None, 0, lease


def test_the_fixture_is_well_formed():
    assert FIXTURE["schema"] == "agentic-os.dispatch-conformance/v1" and len(CASES) == len(FIXTURE["cases"])
    decisions = set(FIXTURE["model"]["decisions"])
    for case in CASES.values():
        assert set(case) == {"id", "title", "given", "request", "expect"} and case["expect"]["decision"] in decisions
        assert set(case["expect"]) == {"decision", "rule", "sends", "reservation", "why"}
        assert (case["expect"]["sends"] > 0) == (case["expect"]["decision"] == "dispatch")
    # both sides of every area: what is sent and what is not
    for area in ("DS-R", "DS-B", "DS-Q", "DS-C"):
        seen = {c["expect"]["decision"] == "dispatch" for i, c in CASES.items() if i.startswith(area)}
        assert seen == {True, False}, area


@pytest.mark.parametrize("case_id", sorted(CASES))
def test_conformance(case_id, tmp_path):
    case = CASES[case_id]
    world = World(tmp_path, case["given"])
    drive = drive_compensation if world.compensation else drive_branch if case["request"] == "run_fork" else drive_step
    decision, rule, sends, reservation = drive(world, case)
    want = case["expect"]
    assert (decision, sends, reservation) == (want["decision"], want["sends"], want["reservation"]["state"]), want["why"]
    if want["rule"] is not None:
        assert rule == want["rule"], want["why"]
