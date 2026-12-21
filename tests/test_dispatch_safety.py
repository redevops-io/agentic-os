"""Dispatch safety of a side effect, across process death.

Two properties, on the serial, concurrent-wave and fork-branch paths, for a runtime that has an authority guard:

* a request that may have been sent and has no recorded outcome is not sent again: a restarted runtime records it from what the log
  already holds, or parks the mission for reconciliation (this is not an exactly-once claim: the provider may still receive nothing);
* every side-effecting dispatch, a human-approved one included, holds a reservation in the authority ledger, so current authority and
  the envelope's cumulative limits apply to it.

A death is simulated by an exception the runtime cannot catch, raised at a named step; the "restart" is a new runtime over the same
durable log, envelope store and ledger."""
from __future__ import annotations

import time

import pytest
from tests._mission_readback import VerifiedProvider

from agentic_os.evidence_query.authz import StaticCeiling
from agentic_os.mission.authority import (AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant, SqliteEnvelopeStore,
                                          SqliteLedger)
from agentic_os.mission.executor import Executor
from agentic_os.mission import fork_join
from agentic_os.mission.fork_join import BranchSpec, ForkSpec, JoinSpec, branch_node_id
from agentic_os.mission.policy import Effect, MissionPolicy, PolicyRule
from agentic_os.mission.reconcile import Finding, Outcome, Reconciler
from agentic_os.mission.registry import CapabilityRegistry
from agentic_os.mission.runtime import CeilingHeld, MissionRuntime, ReplanRefused
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import (CapabilityManifest, CapabilitySpec, ExecutionIntent, IntentStep, MissionState, NodeCost,
                                      VerificationDecision, VerificationResult)
from tests._principals import authn
from tests._grants import registry_grants

KEY = "env-1"
COMMIT = "w.commit"


class Crash(BaseException):
    """The process is gone: nothing may catch it."""


class Provider:
    """Counts what reaches the outside. It deliberately does not deduplicate by idempotency key."""

    def __init__(self):
        self.sent: list = []                  # (capability, idempotency_key, execution claims)
        self.results: dict = {}
        self.after = None                     # callable(capability) run after the effect, before the reply is returned

    def invoke(self, operator, capability, inputs, idempotency_key, **kw):
        self.sent.append((capability, idempotency_key, dict(inputs.get("_exec_auth") or {})))
        if self.after is not None:
            self.after(capability)
        return self.results.get(capability, {"ok": True, "executed": True, "provider_ref": f"p{len(self.sent)}"})

    def count(self, capability):
        return sum(1 for c, _, _ in self.sent if c == capability)


class Plan:
    def __init__(self, shape="chain"):
        self.shape = shape

    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id, steps=[
            IntentStep(outcome="prepared", need="prepare"),
            IntentStep(outcome="committed", need="commit", inputs_from=["prepared"]),
            IntentStep(outcome="notified", need="notify", inputs_from=["prepared" if self.shape == "fan" else "committed"])])


def registry(approval=False, commit_usd=0.0):
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("w", [
        CapabilitySpec("w.prepare", "w", provides=["prepared"], side_effecting=True),
        CapabilitySpec("w.commit", "w", provides=["committed"], side_effecting=True, approval_required=approval, undo="w.undo",
                       cost=NodeCost(usd=commit_usd)),
        CapabilitySpec("w.undo", "w", side_effecting=True),
        CapabilitySpec("w.notify", "w", provides=["notified"], side_effecting=True)]))
    return reg


def grant(capability, **kw):
    return Grant(capability, covers_dynamic_risk=True, **kw)


class World:
    def __init__(self, tmp_path, *, approval=False, shape="chain", concurrency=1, grants=None, budget=None, verifier=None,
                 commit_usd=0.0):
        self.tmp, self.approval, self.shape, self.concurrency, self.verifier = tmp_path, approval, shape, concurrency, verifier
        self.commit_usd = commit_usd
        self.provider = Provider()
        self.envelopes = SqliteEnvelopeStore(str(tmp_path / "authority.db"))
        self.ledger = SqliteLedger(str(tmp_path / "usage.db"))
        self.guard = AuthorityGuard(self.envelopes, self.ledger)
        self.envelope(grants, budget)

    def envelope(self, grants=None, budget=None):
        now = time.time()
        self.envelopes.put(AuthorityEnvelope(
            tenant="acme", principal="owner", mission_id=KEY, issued_at=now - 10, expires_at=now + 3600,
            grants=tuple(grants or (grant("w.*"),)),
            budget=budget or AutonomyBudget(usd=1000, max_actions=1000)))

    def boot(self):
        extra = {"verifier": self.verifier} if self.verifier is not None else {}
        rt = MissionRuntime(registry(self.approval, self.commit_usd), Executor(self.provider),
                            evidence_verifier=VerifiedProvider(lambda ref, tenant, cap, digest, lid: "applied" if self.provider.count(cap) else "not_applied", {"ok": True, "executed": True}, "p2"),
                            store=EventStore(str(self.tmp / "events.jsonl")),
                            planner=Plan(self.shape), authority=self.guard, authority_key=lambda m: KEY,
                            max_concurrency=self.concurrency, **extra)
        rt.forks.poll_s = 0.002
        return rt

    def mission(self, rt, **kw):
        return rt.create_mission("x", policy_refs=registry_grants(rt), tenant="acme", principal="owner", **kw)

    def restart(self, mission_id):
        rt = self.boot()
        rt.rehydrate(mission_id)
        rt.grant_resume(mission_id, principal=authn("owner"), ceiling=StaticCeiling({"evidence.acme"}), scope="acme")
        return rt


def events(rt, mid, kind):
    return [e.payload for e in rt.store.for_mission(mid) if e.type == kind]


def node_of(rt, mid, capability=COMMIT):
    return next(n for n in rt._plans[mid].graph.nodes if n.capability == capability)


def lease_of(world, rt, mid, capability=COMMIT, attempt=1):
    return world.guard.lease(f"{mid}:{node_of(rt, mid, capability).id}:a{attempt}")


def approve(rt, mid, **kw):
    pend = rt.repo.pending_human(mid)
    return rt.approve(mid, pend["node_id"], "approve", principal=authn("alice", tenant="acme", roles=("approver",)), **kw)


def die_before_append(rt, event_type, capability=COMMIT):
    real = rt.store.append

    def append(type, mission_id, payload):
        if type == event_type and payload.get("capability") == capability:
            raise Crash(f"before {type}")
        return real(type, mission_id, payload)
    rt.store.append = append


def die_after_settle(world, monkeypatch, capability=COMMIT):
    real = SqliteLedger.lease_settle

    def settle(self, lease_id, actual=None):
        out = real(self, lease_id, actual)
        if (self.lease_get(lease_id) or {}).get("meta", {}).get("capability") == capability:
            raise Crash("after settle")
        return out
    monkeypatch.setattr(SqliteLedger, "lease_settle", settle)


def die_after_effect(world, capability=COMMIT):
    def after(c):
        if c == capability:
            world.provider.after = None
            raise Crash("after the effect")
    world.provider.after = after


def reconcile(rt, mid, node_id, executed):
    result = {"ok": True, "executed": True} if executed else None          # later steps read what this step produced
    m = rt.reconcile_node(mid, node_id, executed=executed, evidence={"kind": "provider_record", "reference": "provider record r-1001"},
                          reason="checked with the provider", principal=authn("alice", tenant="acme"), result=result)
    pend = rt.repo.pending_human(mid) or {}
    if pend.get("kind") == "disambiguation":
        # a death after the world observation leaves two readings of one fact (the operator's and the reconciled one): a person picks
        m = rt.approve(mid, pend["node_id"], "approve", edit={"value": result}, principal=authn("alice", tenant="acme", roles=("approver",)))
    return m


def assert_parked_and_not_resent(world, rt, mid, capability=COMMIT):
    rt.run(mid)
    rt.run(mid)                                                              # running again changes nothing
    assert world.provider.count(capability) == 1
    assert rt._missions[mid].state is MissionState.WAITING_RECONCILIATION
    pending = rt.repo.pending_reconciliation(mid)
    assert [p["capability"] for p in pending] == [capability]
    assert world.guard.lease(pending[0]["lease_id"]) is not None            # there is something to reconcile
    return pending[0]


# ── a sent request with no recorded success is never sent again ──────────────────────────────────────────────────────
@pytest.mark.parametrize("approval", [False, True], ids=["envelope", "approved"])
@pytest.mark.parametrize("point", ["effect", "before_success_record", "after_settle"])
def test_a_death_around_the_success_record_never_resends(tmp_path, monkeypatch, approval, point):
    w = World(tmp_path, approval=approval)
    rt = w.boot()
    m = w.mission(rt)
    if approval:
        rt.run(m.id)
    if point == "effect":
        die_after_effect(w)
    elif point == "before_success_record":
        die_before_append(rt, "NodeSucceeded")
    else:
        die_after_settle(w, monkeypatch)
    with pytest.raises(Crash):
        approve(rt, m.id) if approval else rt.run(m.id)
    monkeypatch.undo() if point == "after_settle" else None
    rt2 = w.restart(m.id)
    rt2.run(m.id)
    assert w.provider.count(COMMIT) == 1
    if rt2._missions[m.id].state is MissionState.WAITING_RECONCILIATION:
        node = node_of(rt2, m.id)
        reconcile(rt2, m.id, node.id, True)
    assert rt2._missions[m.id].state is MissionState.SUCCEEDED
    assert w.provider.count(COMMIT) == 1 and w.provider.count("w.notify") == 1
    assert w.guard.outstanding(KEY) == []                                    # nothing is left held once the outcome is recorded


@pytest.mark.parametrize("approval", [False, True], ids=["envelope", "approved"])
def test_a_settled_reservation_with_no_success_record_parks(tmp_path, approval):
    """A state a log and ledger can be in (an operator settles its own reservation, or they were written that way): settled, unrecorded."""
    w = World(tmp_path, approval=approval)
    rt = w.boot()
    m = w.mission(rt)
    if approval:
        rt.run(m.id)
    die_before_append(rt, "NodeSucceeded")
    with pytest.raises(Crash):
        approve(rt, m.id) if approval else rt.run(m.id)
    node = node_of(rt, m.id)
    assert w.guard.settle(f"{m.id}:{node.id}:a1")                            # settled by someone else, success never recorded
    rt2 = w.restart(m.id)
    parked = assert_parked_and_not_resent(w, rt2, m.id)
    assert w.guard.lease(parked["lease_id"])["state"] == "settled"
    reconcile(rt2, m.id, node.id, True)
    assert rt2._missions[m.id].state is MissionState.SUCCEEDED and w.provider.count(COMMIT) == 1


def test_the_gate_never_takes_a_new_reservation_over_a_settled_unrecorded_one(tmp_path):
    """The second layer behind the log check: the attempt number itself is not advanced past a settled side effect."""
    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    die_before_append(rt, "NodeSucceeded")
    with pytest.raises(Crash):
        rt.run(m.id)
    w.guard.settle(f"{m.id}:{node_of(rt, m.id).id}:a1")
    rt2 = w.restart(m.id)
    node = node_of(rt2, m.id)
    assert node.attempts == 1 and rt2._attempt_number(rt2._missions[m.id], node) == 1
    node.side_effecting = False                                              # a read may simply be run again
    assert rt2._attempt_number(rt2._missions[m.id], node) == 2


def test_a_success_recorded_before_the_ledger_was_settled_is_settled_on_restart(tmp_path):
    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    real = rt.store.append

    def append(type, mission_id, payload):
        out = real(type, mission_id, payload)
        if type == "NodeSucceeded" and payload.get("capability") == COMMIT:
            raise Crash("recorded, not settled")
        return out
    rt.store.append = append
    with pytest.raises(Crash):
        rt.run(m.id)
    assert lease_of(w, rt, m.id)["state"] == "dispatched"
    rt2 = w.restart(m.id)
    rt2.run(m.id)
    assert rt2._missions[m.id].state is MissionState.SUCCEEDED and w.provider.count(COMMIT) == 1
    assert lease_of(w, rt2, m.id)["state"] == "settled" and w.guard.outstanding(KEY) == []


def test_the_concurrent_wave_does_not_resend(tmp_path):
    w = World(tmp_path, shape="fan", concurrency=2)
    rt = w.boot()
    m = w.mission(rt)
    die_before_append(rt, "NodeSucceeded")
    with pytest.raises(Crash):
        rt.run(m.id)
    for capability in (COMMIT, "w.notify"):                                  # both settled, neither recorded
        w.guard.settle(f"{m.id}:{node_of(rt, m.id, capability).id}:a1")
    rt2 = w.restart(m.id)
    rt2.run(m.id)
    rt2.run(m.id)
    # neither member of the wave has a recorded success: both wait, neither is sent again
    assert w.provider.count(COMMIT) == 1 and w.provider.count("w.notify") == 1
    assert sorted(p["capability"] for p in rt2.repo.pending_reconciliation(m.id)) == [COMMIT, "w.notify"]


def test_a_reply_lost_after_the_operator_settled_parks_instead_of_failing(tmp_path):
    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)

    def settle_then_lose_the_reply(capability):
        if capability == COMMIT:
            w.provider.after = None
            w.guard.settle(w.provider.sent[-1][2]["lease_id"])               # an operator sharing the ledger settles what it executed
            raise ConnectionError("reply lost")
    w.provider.after = settle_then_lose_the_reply
    rt.run(m.id)
    assert m.state is MissionState.WAITING_RECONCILIATION and not events(rt, m.id, "NodeFailed")
    rt.run(m.id)
    assert w.provider.count(COMMIT) == 1


# ── verification escalation: a result a person is asked about is not sent for again ─────────────────────────────────
class Escalate:
    def __init__(self, decision=VerificationDecision.ESCALATE):
        self.decision = decision

    def verify(self, node, result, world, mission):
        d = self.decision if node.capability == COMMIT else VerificationDecision.ACCEPT
        return VerificationResult(decision=d, checks=[
            {"stage": "assertion", "passed": d is VerificationDecision.ACCEPT, "detail": "needs review"}])


def verification_parked(tmp_path, approval=False):
    w = World(tmp_path, verifier=Escalate(), approval=approval)
    rt = w.boot()
    m = w.mission(rt)
    rt.run(m.id)
    if approval:
        approve(rt, m.id)
    assert rt.repo.pending_human(m.id)["kind"] == "verification"
    return w, rt, m


@pytest.mark.parametrize("approval", [False, True], ids=["envelope", "approved"])
def test_running_a_mission_parked_on_verification_does_not_send_again(tmp_path, approval):
    w, rt, m = verification_parked(tmp_path, approval)
    rt.run(m.id)
    assert w.provider.count(COMMIT) == 1 and rt.repo.state(m.id) is MissionState.WAITING_HUMAN
    rt2 = w.restart(m.id)
    rt2.run(m.id)
    assert w.provider.count(COMMIT) == 1 and rt2.repo.pending_human(m.id)["kind"] == "verification"


@pytest.mark.parametrize("restart", [False, True], ids=["same-process", "restarted"])
def test_accepting_an_escalated_result_commits_it_without_sending_again(tmp_path, restart):
    w, rt, m = verification_parked(tmp_path)
    if restart:
        rt = w.restart(m.id)
    pend = rt.repo.pending_human(m.id)
    rt.approve(m.id, pend["node_id"], "accept", principal=authn("alice", tenant="acme", roles=("approver",)))
    assert rt.repo.state(m.id) is MissionState.SUCCEEDED and w.provider.count(COMMIT) == 1
    recorded = [p for p in events(rt, m.id, "NodeSucceeded") if p["capability"] == COMMIT]
    assert recorded[0]["result"]["provider_ref"] == "p2"                     # the result of the one call that was made


def test_an_override_of_a_log_that_kept_no_result_parks_for_reconciliation(tmp_path):
    w, rt, m = verification_parked(tmp_path)
    node = node_of(rt, m.id)
    real = rt.store.for_mission

    def without_result(mid):                                                  # a log whose VerificationFailed holds no result
        out = []
        for e in real(mid):
            if e.type == "VerificationFailed":
                e = type(e)(**{**e.__dict__, "payload": {k: v for k, v in e.payload.items() if k != "result"}})
            out.append(e)
        return out
    rt.store.for_mission = without_result                                     # existing logs keep folding
    rt.approve(m.id, node.id, "accept", principal=authn("alice", tenant="acme", roles=("approver",)))
    assert w.provider.count(COMMIT) == 1 and rt._missions[m.id].state is MissionState.WAITING_RECONCILIATION


def test_a_death_while_rejecting_a_result_finishes_the_rejection_without_sending(tmp_path):
    w = World(tmp_path, verifier=Escalate(VerificationDecision.REJECT))
    rt = w.boot()
    m = w.mission(rt)
    rt._saga = lambda *a, **k: (_ for _ in ()).throw(Crash("rejected, not yet failed"))
    with pytest.raises(Crash):
        rt.run(m.id)
    rt2 = w.restart(m.id)
    rt2.run(m.id)
    assert w.provider.count(COMMIT) == 1 and rt2._missions[m.id].state is MissionState.FAILED


def test_an_undo_that_may_have_been_sent_waits_for_an_explicit_retry(tmp_path):
    w = World(tmp_path, grants=(grant("w.*"), Grant("compensate:w.commit")))
    rt = w.boot()
    m = w.mission(rt, failure_policy="COMPENSATE_DECLARED")
    rt.run(m.id)
    assert m.state is MissionState.SUCCEEDED
    plan = rt._plans[m.id]
    from agentic_os.mission.compensation_runner import run_saga
    die_after_effect(w, "w.undo")
    with pytest.raises(Crash):
        run_saga(rt, m, plan)
    assert w.provider.count("w.undo") == 1
    run_saga(rt, m, plan)                                                    # a later saga: the undo may already have happened
    run_saga(rt, m, plan)
    assert w.provider.count("w.undo") == 1
    failed = events(rt, m.id, "CompensationFailed")
    assert failed and failed[-1]["uncertain"] is True and "outcome_unknown" in failed[-1]["reason"]
    rt._set_state(m, MissionState.FAILED)
    rt.compensation_intervention(m.id, "retry", reason="checked: not undone", principal=authn("alice", tenant="acme"))
    assert w.provider.count("w.undo") == 2                                   # a person's explicit retry


# ── a new plan revision, and a ledger-only release, do not turn a sent step into one to send again ───────────────────
def test_a_new_plan_revision_is_refused_while_a_step_has_no_recorded_outcome(tmp_path):
    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    die_after_effect(w)
    with pytest.raises(Crash):
        rt.run(m.id)
    rt2 = w.restart(m.id)
    rt2.grant_resume(m.id, principal=authn("owner"), ceiling=StaticCeiling({"evidence.acme"}), scope="acme", action="reexecute")
    with pytest.raises(ReplanRefused, match="reconcile"):
        rt2.re_evaluate(m.id, cause="the evidence changed")
    assert w.provider.count(COMMIT) == 1 and not events(rt2, m.id, "PlanReevaluated")
    pend = assert_parked_and_not_resent(w, rt2, m.id)
    with pytest.raises(ReplanRefused):                                       # a step waiting for reconciliation counts too
        rt2.re_evaluate(m.id, cause="the evidence changed")
    reconcile(rt2, m.id, pend["node_id"], True)                               # a person settles it: planning is allowed again
    assert rt2.re_evaluate(m.id, cause="the evidence changed") is not None


def test_a_probe_that_released_the_reservation_only_in_the_ledger_does_not_let_the_step_be_sent_again(tmp_path):
    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    die_after_effect(w)
    with pytest.raises(Crash):
        rt.run(m.id)
    lease_id = f"{m.id}:{node_of(rt, m.id).id}:a1"
    assert w.guard.lease(lease_id)["state"] == "dispatched"
    rep = Reconciler(w.guard, {"w.*": lambda lease: Finding(Outcome.NOT_EXECUTED, reason="the lookup found nothing")}).run_once()
    assert rep.released == [lease_id] and w.guard.lease(lease_id)["state"] == "released"
    rt2 = w.restart(m.id)
    pend = assert_parked_and_not_resent(w, rt2, m.id)                        # nothing in the mission log says it did not happen
    assert pend["lease_id"] == lease_id
    from agentic_os.mission.reconcile import ReconciliationError
    with pytest.raises(ReconciliationError, match="independent evidence"):
        reconcile(rt2, m.id, pend["node_id"], False)
    assert w.provider.count(COMMIT) == 1 and rt2.repo.pending_reconciliation(m.id)


# ── an approved step holds a reservation ───────────────────────────────────────────────────────────────────────────
def parked(tmp_path, **kw):
    w = World(tmp_path, approval=True, **kw)
    rt = w.boot()
    m = w.mission(rt)
    rt.run(m.id)
    assert rt.repo.pending_human(m.id)["capability"] == COMMIT
    return w, rt, m


def test_an_approved_step_is_dispatched_under_a_reservation(tmp_path):
    w, rt, m = parked(tmp_path)
    assert lease_of(w, rt, m.id) is None                                     # nothing is held while a person decides
    approve(rt, m.id)
    lease = lease_of(w, rt, m.id)
    claims = next(c for cap, _, c in w.provider.sent if cap == COMMIT)
    assert lease["state"] == "settled" and claims["lease_id"] == lease["lease_id"]
    assert w.ledger.used(KEY)["actions"] == 3                                # the approved step counts like the other two


@pytest.mark.parametrize("limit", ["max_actions", "max_calls"])
def test_an_approval_does_not_pass_a_cumulative_limit(tmp_path, limit):
    grants = (grant("w.prepare"), grant("w.notify"), grant("w.commit", max_calls=0 if limit == "max_calls" else None))
    budget = AutonomyBudget(usd=1000, max_actions=1 if limit == "max_actions" else 100)       # 1: the first step uses it up
    w, rt, m = parked(tmp_path, grants=grants, budget=budget)
    # the waiting prompt says what holds the step, and the approval is refused, not recorded
    pend = rt.repo.pending_human(m.id)
    assert pend["prompt"].startswith("Held: ") and "put-envelope --replace" in pend["prompt"]
    with pytest.raises(CeilingHeld) as e:
        approve(rt, m.id)
    assert e.value.ceiling["rule"] == ("grant_limit" if limit == "max_calls" else "action_budget")
    assert not events(rt, m.id, "ApprovalGranted") and m.state is MissionState.WAITING_HUMAN
    # behind that answer the dispatch path still refuses on its own (the ceiling filled between the answer and the dispatch)
    rt._ceiling_hold = lambda *a, **k: None
    approve(rt, m.id)
    assert w.provider.count(COMMIT) == 0
    assert m.state is MissionState.WAITING_HUMAN and rt.repo.pending_human(m.id)["capability"] == COMMIT
    refused = events(rt, m.id, "ExecutionAuthorityRefused")[-1]
    assert refused["approved"] is True and refused["rule"] == ("grant_limit" if limit == "max_calls" else "action_budget")
    assert events(rt, m.id, "ApprovalInvalidated")                           # the spent approval does not run it later by itself
    rt.run(m.id)
    assert w.provider.count(COMMIT) == 0
    del rt._ceiling_hold
    w.envelope()                                                             # the owner extends, a person approves again
    approve(rt, m.id)
    assert m.state is MissionState.SUCCEEDED and w.provider.count(COMMIT) == 1


@pytest.mark.parametrize("ceiling", ["usd", "actions"])
def test_a_step_held_by_an_envelope_ceiling_says_so_and_refuses_approval(tmp_path, ceiling):
    """0.8.0rc1 qualification: approving a step held by the owner's usd/action ceiling answered 200, ran nothing and asked again,
    forever. The ceiling stays; the prompt and the refusal now say what holds the step and the two ways out."""
    # no approval gate on the step: the ceiling alone parks it, as in the qualification's onboarding missions
    budget = AutonomyBudget(usd=0.005, max_actions=100) if ceiling == "usd" else AutonomyBudget(usd=1000, max_actions=1)
    w = World(tmp_path, budget=budget, commit_usd=0.01)
    rt = w.boot()
    m = w.mission(rt)
    rt.run(m.id)
    pend = rt.repo.pending_human(m.id)
    assert pend["capability"] == COMMIT and pend["prompt"].startswith("Held: ")
    assert ceiling in pend["prompt"] and "Reject the step" in pend["prompt"] and "put-envelope --replace" in pend["prompt"]
    parked_ev = events(rt, m.id, "NodeParked")[-1]
    assert parked_ev["held_by_ceiling"]["counter"] == ceiling
    for _ in range(2):                                                       # asked again, the same refusal; nothing recorded
        with pytest.raises(CeilingHeld) as e:
            approve(rt, m.id)
        assert "put-envelope --replace" in str(e.value) and "Reject the step" in str(e.value)
    assert w.provider.count(COMMIT) == 0 and not events(rt, m.id, "ApprovalGranted")
    assert m.state is MissionState.WAITING_HUMAN
    # rejecting is one way out
    rt.approve(m.id, pend["node_id"], "reject", principal=authn("alice", tenant="acme", roles=("approver",)))
    assert m.state is MissionState.FAILED and w.provider.count(COMMIT) == 0


def test_after_the_owner_replaces_the_envelope_the_held_step_can_be_approved(tmp_path):
    w, rt, m = parked(tmp_path, budget=AutonomyBudget(usd=1000, max_actions=1))
    with pytest.raises(CeilingHeld):
        approve(rt, m.id)
    w.envelope(budget=AutonomyBudget(usd=1000, max_actions=10))              # the other way out: a higher ceiling
    approve(rt, m.id)
    assert m.state is MissionState.SUCCEEDED and w.provider.count(COMMIT) == 1


def test_an_ordinary_approval_with_room_under_the_ceiling_is_unchanged(tmp_path):
    w, rt, m = parked(tmp_path, budget=AutonomyBudget(usd=1000, max_actions=3))
    pend = rt.repo.pending_human(m.id)
    assert pend["prompt"].startswith("Approve ") and "held_by_ceiling" not in events(rt, m.id, "NodeParked")[-1]
    approve(rt, m.id)
    assert m.state is MissionState.SUCCEEDED and w.provider.count(COMMIT) == 1


def test_an_approval_extends_a_per_action_limit_but_not_the_total(tmp_path):
    def run(total):
        grants = (grant("w.prepare"), grant("w.notify"), grant("w.commit", max_amount=10, max_total_amount=total))
        w = World(tmp_path / str(total), approval=True, grants=grants)
        rt = w.boot()
        m = w.mission(rt)
        node_of(rt, m.id).inputs["amount"] = 50
        rt.run(m.id)
        return w, rt, m
    (tmp_path / "100").mkdir()
    (tmp_path / "20").mkdir()
    w, rt, m = run(100)
    approve(rt, m.id)
    assert m.state is MissionState.SUCCEEDED and w.provider.count(COMMIT) == 1 and w.ledger.used(KEY)["g2:amount"] == 50
    w, rt, m = run(20)
    with pytest.raises(CeilingHeld) as e:                                     # the total is a ceiling: the approval is refused
        approve(rt, m.id)
    assert e.value.ceiling["counter"] == "g2:amount" and w.provider.count(COMMIT) == 0
    rt._ceiling_hold = lambda *a, **k: None                                  # and the dispatch path refuses on its own
    approve(rt, m.id)
    assert w.provider.count(COMMIT) == 0 and events(rt, m.id, "ExecutionAuthorityRefused")[-1]["rule"] == "grant_limit"


def test_the_authority_is_checked_against_the_values_an_approval_edits(tmp_path):
    grants = (grant("w.prepare"), grant("w.notify"), grant("w.commit", resources=(("to", ("*@customer.com",)),)))
    w = World(tmp_path, approval=True, grants=grants)
    rt = w.boot()
    m = w.mission(rt)
    node_of(rt, m.id).inputs["to"] = "a@customer.com"
    rt.run(m.id)
    approve(rt, m.id, edit={"to": "x@elsewhere.test"})
    assert w.provider.count(COMMIT) == 0 and m.state is MissionState.FAILED
    assert events(rt, m.id, "ExecutionAuthorityRefused")[-1]["rule"] == "resource_out_of_scope"


def test_a_policy_denial_that_applies_now_is_not_passed_by_an_earlier_approval(tmp_path):
    w, rt, m = parked(tmp_path)
    m.policy = MissionPolicy(id="p", version="1", rules=(PolicyRule("stop", Effect.DENY, f"cap:{COMMIT}", reason="stopped"),))
    approve(rt, m.id)
    assert w.provider.count(COMMIT) == 0 and m.state is MissionState.FAILED and events(rt, m.id, "PolicyDenied")


def test_a_log_that_dispatched_an_approved_step_without_a_reservation_parks(tmp_path):
    """A log with NodeDispatched for an approved step, no reservation in the ledger and no outcome."""
    w, rt, m = parked(tmp_path)
    rt._dispatch_reservation = lambda *a, **k: ("unaccounted", None)         # write that state: dispatch without reserving
    die_after_effect(w)
    with pytest.raises(Crash):
        approve(rt, m.id)
    assert lease_of(w, rt, m.id) is None and events(rt, m.id, "NodeDispatched")[-1]["capability"] == COMMIT
    rt2 = w.restart(m.id)
    pend = assert_parked_and_not_resent(w, rt2, m.id)
    lease = w.guard.lease(pend["lease_id"])
    assert lease["state"] == "unknown" and lease["meta"]["idempotency_key"]
    reconcile(rt2, m.id, node_of(rt2, m.id).id, True)
    assert rt2._missions[m.id].state is MissionState.SUCCEEDED and w.provider.count(COMMIT) == 1
    assert lease_of(w, rt2, m.id, attempt=1)["state"] == "settled"


@pytest.mark.parametrize("concurrency", [1, 2])
def test_a_side_effect_with_no_reservation_is_not_dispatched(tmp_path, concurrency):
    w = World(tmp_path, shape="fan", concurrency=concurrency)
    rt = w.boot()
    m = w.mission(rt)
    rt._lease_of = lambda mission, node_id: None                             # whatever loses the reservation, the answer is no
    rt.run(m.id)
    assert w.provider.sent == [] and m.state is MissionState.FAILED and m.outcome["rule"] == "no_reservation"


# ── fork branches ──────────────────────────────────────────────────────────────────────────────────────────────────
FID = "f1"


def die_in_branch(world):
    def after(capability):                                  # a branch call runs on its own thread: the controller's own crash type
        world.provider.after = None                          # is the one that travels from there as a process death
        raise fork_join.SimulatedCrash("after the effect")
    world.provider.after = after


def one_branch():
    return ForkSpec(FID, [BranchSpec("A", COMMIT, inputs={"tag": "a"})], JoinSpec("all", None, None, "fail", True))


def approved_fork(tmp_path, **kw):
    w = World(tmp_path, approval=True, **kw)
    rt = w.boot()
    m = w.mission(rt)
    assert rt.forks.run_fork(m.id, one_branch()).status == "parked"
    return w, rt, m, branch_node_id(m.id, FID, "A")


def test_an_approved_branch_is_dispatched_under_a_reservation_and_is_not_resent(tmp_path):
    w, rt, m, nid = approved_fork(tmp_path)
    die_in_branch(w)
    with pytest.raises(fork_join.SimulatedCrash):
        rt.approve(m.id, nid, "approve", principal=authn("alice", tenant="acme", roles=("approver",)))
        rt.forks.run_fork(m.id, one_branch())
    assert w.guard.lease(f"{m.id}:{nid}:a1")["state"] == "dispatched" and w.provider.count(COMMIT) == 1
    fork_join._LIVE_OWNERS.clear()
    rt2 = w.restart(m.id)
    assert rt2.forks.run_fork(m.id, one_branch()).status == "awaiting_reconciliation"
    assert w.provider.count(COMMIT) == 1


def test_a_branch_in_flight_with_no_reservation_is_not_resent(tmp_path):
    """A log with BranchStarted for an approved branch, no reservation in the ledger and no outcome."""
    w, rt, m, nid = approved_fork(tmp_path)
    rt._dispatch_reservation = lambda *a, **k: ("unaccounted", None)
    die_in_branch(w)
    with pytest.raises(fork_join.SimulatedCrash):
        rt.approve(m.id, nid, "approve", principal=authn("alice", tenant="acme", roles=("approver",)))
        rt.forks.run_fork(m.id, one_branch())
    assert w.guard.lease(f"{m.id}:{nid}:a1") is None and w.provider.count(COMMIT) == 1
    fork_join._LIVE_OWNERS.clear()
    rt2 = w.restart(m.id)
    assert rt2.forks.run_fork(m.id, one_branch()).status == "awaiting_reconciliation"
    assert w.provider.count(COMMIT) == 1
    assert w.guard.lease(f"{m.id}:{nid}:a1")["state"] == "unknown"


def test_a_branch_approval_does_not_pass_a_cumulative_limit(tmp_path):
    w, rt, m, nid = approved_fork(tmp_path, grants=(grant("w.commit", max_calls=0),))
    parked_ev = events(rt, m.id, "NodeParked")[-1]
    assert parked_ev["held_by_ceiling"]["rule"] == "grant_limit" and parked_ev["human_task"]["prompt"].startswith("Held (branch A")
    with pytest.raises(CeilingHeld):
        rt.approve(m.id, nid, "approve", principal=authn("alice", tenant="acme", roles=("approver",)))
    assert not events(rt, m.id, "ApprovalGranted")
    rt.forks._branch_ceiling = lambda *a, **k: None                          # the dispatch path refuses on its own too
    rt.approve(m.id, nid, "approve", principal=authn("alice", tenant="acme", roles=("approver",)))
    res = rt.forks.run_fork(m.id, one_branch())
    assert w.provider.count(COMMIT) == 0 and res.status == "parked"
    assert events(rt, m.id, "ExecutionAuthorityRefused")[-1]["rule"] == "grant_limit"


def test_a_policy_denial_that_applies_now_is_not_passed_by_an_earlier_branch_approval(tmp_path):
    w, rt, m, nid = approved_fork(tmp_path)
    m.policy = MissionPolicy(id="p", version="1", rules=(PolicyRule("stop", Effect.DENY, f"cap:{COMMIT}", reason="stopped"),))
    rt.approve(m.id, nid, "approve", principal=authn("alice", tenant="acme", roles=("approver",)))
    rt.forks.run_fork(m.id, one_branch())
    assert w.provider.count(COMMIT) == 0 and w.guard.lease(f"{m.id}:{nid}:a1") is None
    assert [p["reason"] for p in events(rt, m.id, "BranchFailed")] == ["policy_denied"]


def test_a_reservation_priced_on_other_values_is_taken_again_on_the_values_that_are_sent(tmp_path):
    grants = (grant("w.prepare"), grant("w.notify"), grant("w.commit", max_amount=100, max_total_amount=100))
    w = World(tmp_path, grants=grants)
    rt = w.boot()
    m = w.mission(rt)
    node = node_of(rt, m.id)
    assert rt._dispatch_reservation(m, node, {"amount": 60, "_mission": m.id}, False, attempt=1)[0] == "ok"
    lease_id = f"{m.id}:{node.id}:a1"
    assert w.guard.lease(lease_id)["state"] == "reserved" and w.ledger.used(KEY)["g2:amount"] == 60
    assert rt._dispatch_reservation(m, node, {"amount": 30, "_mission": m.id}, False, attempt=1)[0] == "ok"
    assert w.guard.lease(lease_id)["state"] == "reserved" and w.ledger.used(KEY)["g2:amount"] == 30    # not 90
    # a reservation that has been sent is never re-priced
    assert w.guard.dispatch_once(lease_id)
    status, _ = rt._dispatch_reservation(m, node, {"amount": 10, "_mission": m.id}, False, attempt=1)
    assert w.guard.lease(lease_id)["state"] == "dispatched" and w.ledger.used(KEY)["g2:amount"] == 30


def test_an_invalidated_approval_no_longer_satisfies_an_escalation(tmp_path):
    grants = (grant("w.prepare"), grant("w.notify"), grant("w.commit", max_tier=0))      # a person must extend the tier
    w, rt, m = parked(tmp_path, grants=grants)
    node = node_of(rt, m.id)
    rt.store.append("ApprovalGranted", m.id, {"node_id": node.id, "capability": COMMIT})
    assert rt._execution_refusal(m, node, {"_mission": m.id}) is None
    rt.store.append("ApprovalInvalidated", m.id, {"node_id": node.id, "reason": "policy_tightened"})
    refused = rt._execution_refusal(m, node, {"_mission": m.id})
    assert refused is not None and refused.rule == "tier_over_grant"


def test_crash_between_ledger_release_and_annotation(tmp_path):
    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    die_after_effect(w)
    with pytest.raises(Crash):
        rt.run(m.id)
    lease_id = f"{m.id}:{node_of(rt, m.id).id}:a1"
    assert w.guard.lease(lease_id)["state"] == "dispatched"
    assert w.guard.reconcile(lease_id, executed=False)
    rt2 = w.restart(m.id)
    pend = assert_parked_and_not_resent(w, rt2, m.id)                        # nothing in the mission log says it did not happen
    assert pend["lease_id"] == lease_id


@pytest.mark.parametrize("ref", [None, {}, True, 12345])
def test_invalid_evidence_reference(ref):
    from agentic_os.mission.reconcile import ReconciliationError, validate_evidence
    with pytest.raises(ReconciliationError):
        validate_evidence({"kind": "provider_record", "reference": ref})


def test_manual_resolution_requires_independent_verdict_in_production(tmp_path, monkeypatch):
    from agentic_os.mission.reconcile import ReconciliationError

    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    die_after_effect(w)
    with pytest.raises(Crash):
        rt.run(m.id)
    rt = w.restart(m.id)
    rec = assert_parked_and_not_resent(w, rt, m.id)
    monkeypatch.setattr("agentic_os.mission.profile.is_production", lambda: True)
    for verifier in (None, lambda *args: "unknown", lambda *args: "not_applied"):
        rt._evidence_verifier = verifier
        with pytest.raises(ReconciliationError, match="independent evidence"):
            reconcile(rt, m.id, rec["node_id"], True)
        assert rt.repo.pending_reconciliation(m.id)
    seen = []
    rt._evidence_verifier = VerifiedProvider(lambda *args: seen.append(args) or "applied", {"ok": True, "executed": True})
    reconcile(rt, m.id, rec["node_id"], True)
    assert seen == [("provider record r-1001", "acme", rec["capability"],
                     w.guard.lease(rec["lease_id"])["meta"]["action_sha256"], rec["lease_id"])]
    assert w.provider.count(COMMIT) == 1
