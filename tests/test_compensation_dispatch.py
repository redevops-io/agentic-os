"""Every compensation that is sent passes current authority and holds a ledger reservation, like a forward step.

Whoever asks (the saga, a ``retry``, an approved compensation, ``compensate()``) and whatever credential they hold, an undo the
owner's envelope does not allow now (out of scope, revoked, a full limit) is not sent. A person's permission is an additional
condition, never a substitute. Production profile, durable envelope store and ledger; operators are in-process stubs."""
from __future__ import annotations

import time

import pytest

from agentic_os.evidence_query.authz import StaticCeiling
from agentic_os.mission.authority import (AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant, SqliteEnvelopeStore,
                                          SqliteLedger)
from agentic_os.mission.executor import Executor, InMemoryOperatorClient
from agentic_os.mission.planner import ExecutionIntent, IntentStep
from agentic_os.mission.registry import CapabilityRegistry
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import CapabilityManifest, CapabilitySpec, MissionState
from tests._principals import authn
from tests._grants import registry_grants

KEY = "env-1"
ADMIN, REQUESTER, APPROVER = "adm-synthetic-token", "req-synthetic-token", "apr-synthetic-token"


class NotApplied(RuntimeError):
    not_applied = True


class Plan:
    def plan(self, mission_id, goal, context):
        return ExecutionIntent(mission_id=mission_id, steps=[
            IntentStep(outcome="a", need="do a"), IntentStep(outcome="finished", need="do finished", inputs_from=["a"])])


def spec(name, provides, **kw):
    if kw.get("irreversible"):
        kw["irreversible_note"] = "fixture"
    return CapabilitySpec(name, name.split(".")[0], provides=[provides] if provides else [], **kw)


class World:
    def __init__(self, tmp_path, *, grants, budget=None, revoke_on_failure=False, undo_needs_approval=False, shrink_on_failure=None):
        self.undone: list = []
        self.envelopes = SqliteEnvelopeStore(str(tmp_path / "authority.db"))
        self.ledger = SqliteLedger(str(tmp_path / "usage.db"))
        self.guard = AuthorityGuard(self.envelopes, self.ledger)
        self.envelope(grants, budget)

        def undo(_):
            self.undone.append("a")
            return {"undone": True, "executed": True}

        def finish(_):
            if revoke_on_failure:
                self.envelopes.revoke(KEY)
            if shrink_on_failure is not None:
                self.envelope(grants, shrink_on_failure)           # the owner lowers the budget while the mission is failing
            raise NotApplied("downstream failed")
        compensation = {"supported": True, "capability": "res.undo_a", "verify": "res.verify",
                        **({"requires_approval": True} if undo_needs_approval else {})}
        registry = CapabilityRegistry()
        registry.register(CapabilityManifest("m", [
            spec("res.a", "a", side_effecting=True, compensation=compensation),
            spec("res.undo_a", None, side_effecting=True, irreversible=True), spec("res.verify", None),
            spec("crm.finish", "finished", side_effecting=True, irreversible=True)]))
        client = InMemoryOperatorClient({
            "res.a": lambda i: {"executed": True, "a": 1}, "res.undo_a": undo,
            "res.verify": lambda i: {"verified": True, "observed": {"gone": True}}, "crm.finish": finish})
        self.client = client
        self.boot = lambda: MissionRuntime(registry, Executor(client), planner=Plan(), store=EventStore(str(tmp_path / "events.jsonl")),
                                           authority=self.guard, authority_key=lambda m: KEY)
        self.rt = self.boot()

    def envelope(self, grants, budget=None):
        now = time.time()
        self.envelopes.put(AuthorityEnvelope(tenant="acme", principal="owner", mission_id=KEY, issued_at=now - 10, expires_at=now + 3600,
                                             grants=tuple(grants), budget=budget or AutonomyBudget(usd=100, max_actions=100)))

    def run(self):
        m = self.rt.create_mission("go", policy_refs=registry_grants(self.rt), failure_policy="COMPENSATE_DECLARED", tenant="acme")
        self.rt.run(m.id)
        while m.state is MissionState.WAITING_HUMAN:
            self.rt.approve(m.id, self.rt.repo.pending_human(m.id)["node_id"], "approve", principal=authn("boss", tenant="acme", roles=("approver",)))
        self.m = m
        self.node = next(n for n in self.rt._plans[m.id].graph.nodes if n.capability == "res.a")
        return m

    def events(self, kind):
        return [e.payload for e in self.rt.store.for_mission(self.m.id) if e.type == kind]

    def lease(self, attempt):
        return self.guard.lease(f"{self.m.id}:{self.node.id}:undo:a{attempt}")

    def retry(self, who="ops"):
        return self.rt.compensation_intervention(self.m.id, "retry", reason="try the undo again", principal=self.decider(who))

    @staticmethod
    def decider(who="ops"):
        return authn(who, tenant="acme", roles=("approver",), method="control-token")      # an approver credential: may decide that an unanswered undo did not take effect


@pytest.fixture(autouse=True)
def production(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")
    monkeypatch.setenv("AGENTIC_OS_REPLAY_DB", str(tmp_path / "replay.db"))


FORWARD_ONLY = (Grant("*"),)
WITH_UNDO = (Grant("*"), Grant("compensate:*"))


@pytest.mark.parametrize("grants,revoke,rule", [(FORWARD_ONLY, False, "out_of_scope"), (WITH_UNDO, True, "revoked")],
                         ids=["out-of-scope", "revoked"])
def test_neither_retry_nor_compensate_overrides_a_current_denial(tmp_path, grants, revoke, rule):
    w = World(tmp_path, grants=grants, revoke_on_failure=revoke)
    m = w.run()
    assert w.undone == [] and [d["rule"] for d in w.events("CompensationDenied")] == [rule]
    w.retry()
    w.rt.compensate(m.id, principal=authn("ops", tenant="acme"), ceiling=StaticCeiling({"mission.acme.compensate"}),
                    reason="an operator asks for the undo")
    assert w.undone == [] and not w.events("CompensationAuthorized") and w.lease(1) is None and w.lease(2) is None
    assert m.state is MissionState.COMPENSATION_FAILED and m.outcome["rolled_back"] is False


@pytest.mark.parametrize("token,approvers", [(ADMIN, True), (REQUESTER, True), (REQUESTER, False), (APPROVER, True)],
                         ids=["admin", "tenant-requester", "no-approver-configured", "approver"])
@pytest.mark.parametrize("grants,revoke", [(FORWARD_ONLY, False), (WITH_UNDO, True)], ids=["out-of-scope", "revoked"])
def test_no_credential_overrides_the_envelope_over_http(tmp_path, monkeypatch, token, approvers, grants, revoke):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agentic_os.mission.service import mount
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", ADMIN)
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", f"acme={REQUESTER}")
    if approvers:
        monkeypatch.setenv("AGENTIC_OS_APPROVER_TOKENS", f"acme={APPROVER}")
    else:
        monkeypatch.delenv("AGENTIC_OS_APPROVER_TOKENS", raising=False)
    w = World(tmp_path, grants=grants, revoke_on_failure=revoke)
    app = FastAPI()
    mount(app, w.rt)
    m = w.run()
    client = TestClient(app)
    for action in ("retry", "approve"):
        r = client.post(f"/missions/{m.id}/compensation/{action}", headers={"Authorization": f"Bearer {token}"},
                        json={"node_id": w.node.id, "reason": "run the undo"})
        assert r.status_code in (200, 403, 409), r.text
    assert w.undone == [] and not w.events("CompensationAuthorized")


def test_an_allowed_undo_holds_a_reservation_and_settles_it(tmp_path):
    w = World(tmp_path, grants=WITH_UNDO)
    w.run()
    assert w.undone == ["a"]
    lease = w.lease(1)
    assert lease["state"] == "settled" and lease["meta"]["kind"] == "compensation" and lease["meta"]["capability"] == "res.undo_a"
    assert w.events("CompensationAuthorized")[0]["lease_id"] == lease["lease_id"]
    # the applied forward step and the undo (the step that was not applied returned its reservation)
    assert w.ledger.used(KEY)["actions"] == 2 and w.ledger.used(KEY)["g1:calls"] == 1


@pytest.mark.parametrize("limit", ["max_actions", "max_calls"])
def test_a_full_limit_refuses_an_undo_and_a_retry_does_not_pass_it(tmp_path, limit):
    grants = (Grant("*"), Grant("compensate:*", max_calls=0 if limit == "max_calls" else None))
    shrunk = AutonomyBudget(usd=100, max_actions=1) if limit == "max_actions" else None    # the applied step uses that one
    w = World(tmp_path, grants=grants, shrink_on_failure=shrunk)
    w.run()
    rule = "grant_limit" if limit == "max_calls" else "action_budget"
    assert w.undone == [] and [d["rule"] for d in w.events("CompensationDenied")] == [rule]
    w.retry()
    assert w.undone == []
    w.envelope(WITH_UNDO)                                      # the owner extends
    w.retry()
    assert w.undone == ["a"]


def test_a_retry_after_the_owner_grants_the_undo_sends_it_once(tmp_path):
    w = World(tmp_path, grants=FORWARD_ONLY)
    w.run()
    w.envelope(WITH_UNDO)
    w.retry()
    assert w.undone == ["a"] and w.m.outcome["rolled_back"] is True


@pytest.mark.parametrize("revoked", [False, True], ids=["allowed", "revoked"])
def test_an_approved_compensation_still_needs_current_authority(tmp_path, revoked):
    w = World(tmp_path, grants=WITH_UNDO, undo_needs_approval=True)
    m = w.run()
    assert w.undone == [] and w.events("CompensationApprovalRequired") and w.lease(1) is None      # nothing held while it waits
    if revoked:
        w.envelopes.revoke(KEY)
    w.rt.compensation_intervention(m.id, "approve", node_id=w.node.id, reason="approve the undo", principal=authn("ops", tenant="acme"))
    if revoked:
        assert w.undone == [] and [d["rule"] for d in w.events("CompensationDenied")] == ["revoked"] and w.lease(1) is None
    else:
        assert w.undone == ["a"] and w.lease(1)["state"] == "settled"


def test_revocation_between_the_check_and_the_send_is_seen_by_the_reservation(tmp_path):
    w = World(tmp_path, grants=WITH_UNDO)
    real = w.rt._compensation_authority

    def allowed_then_revoked(*a, **k):
        out = real(*a, **k)
        w.envelopes.revoke(KEY)
        return out
    w.rt._compensation_authority = allowed_then_revoked
    w.run()
    assert w.undone == [] and [d["rule"] for d in w.events("CompensationDenied")] == ["revoked"]


def test_an_undo_that_raises_stays_counted_as_unknown(tmp_path):
    w = World(tmp_path, grants=WITH_UNDO)
    client = w.rt.executor.client

    def lost(_):
        raise ConnectionError("reply lost")
    client._handlers["res.undo_a"] = lost
    w.run()
    assert w.lease(1)["state"] == "unknown" and w.m.state is MissionState.COMPENSATION_FAILED
