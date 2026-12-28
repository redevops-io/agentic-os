"""Synthetic delegated write through approval, provider commit, lost reply and independent read-back."""
from dataclasses import replace
import time

import pytest

from agentic_os.agent_gateway import (
    AgentGateway, DevTokenVerifier, GatewayRequest, GatewayStatus, MissionRuntimeAdapter,
    register_mission_capabilities,
)
from agentic_os.agent_gateway.registry import CapabilityRegistry
from agentic_os.evidence_query.authz import StaticCeiling
from agentic_os.mission.authority import (
    AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant, SqliteEnvelopeStore, SqliteLedger,
)
from agentic_os.mission.executor import Executor
from agentic_os.mission.principal import PrincipalError
from agentic_os.mission.reconcile import ReconciliationError
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import MissionState
from tests._grants import registry_grants
from tests._mission_readback import VerifiedProvider
from tests._principals import authn
from tests.test_dispatch_safety import COMMIT, Crash, Plan, Provider, events, registry


def test_delegated_approved_write_survives_lost_reply_and_requires_verified_result(tmp_path, monkeypatch):
    provider = Provider()  # deliberately does no deduplication
    key = "acme:planner"
    now = time.time()
    envelope = AuthorityEnvelope(
        tenant="acme", principal="planner", mission_id=key, issued_at=now - 5, expires_at=now + 3600,
        grants=(Grant("missions.delegate_goal"), Grant("w.*", covers_dynamic_risk=True)),
        may_delegate=True, budget=AutonomyBudget(usd=100, max_actions=10, max_children=1, max_depth=1))
    SqliteEnvelopeStore(str(tmp_path / "authority.db")).put(envelope)
    observations = {}
    verified = {"receipt": "provider-receipt-2", "executed": True}

    def boot():
        guard = AuthorityGuard(SqliteEnvelopeStore(str(tmp_path / "authority.db")),
                               SqliteLedger(str(tmp_path / "usage.db")))
        verifier = VerifiedProvider(lambda *binding: observations.get(binding, "unknown"), verified, "p2")
        return MissionRuntime(registry(approval=True), Executor(provider), authority=guard, planner=Plan(),
                              store=EventStore(str(tmp_path / "events.jsonl")), evidence_verifier=verifier)

    rt = boot()
    grants = tuple(registry_grants(rt))
    monkeypatch.setenv("AGENTIC_OS_MISSION_GRANTS_GATEWAY", ",".join(grants))
    permissions = ("missions.delegate", *grants)
    auth = DevTokenVerifier()
    token = auth.issue("planner", tenant="acme", client_id="planning-app", grants=permissions, scopes=permissions)
    port = MissionRuntimeAdapter(rt)
    gateway = AgentGateway(registry=register_mission_capabilities(CapabilityRegistry(), port),
                           authorize=auth.authorize, mission=port, authority=rt.authority)
    req = GatewayRequest(auth.verify(token), "missions.delegate_goal", {"goal": "commit the prepared item"},
                         idempotency_key="single-write")
    denied = gateway.invoke(replace(req, principal=replace(req.principal, scopes=("missions.delegate",)),
                                    request_id="no-downstream-access"))
    assert not denied.ok and not rt.store.mission_ids() and not provider.sent
    response = gateway.invoke(req)
    assert response.status is GatewayStatus.OK and response.output["needs_approval"]
    mid = response.mission_id
    origin = events(rt, mid, "MissionCreated")[0]["gateway_origin"]
    assert (origin["request_id"], origin["authority_digest"]) == (req.request_id, envelope.digest())
    assert gateway.invoke(replace(req, request_id="retry")).mission_id == mid
    assert rt.authority.ledger.used(key)["children"] == 1 and provider.count("w.prepare") == 1
    node = rt.repo.pending_human(mid)["node_id"]
    with pytest.raises(PrincipalError):
        rt.approve(mid, node, principal=authn("reviewer", tenant="other", roles=("approver",)))
    assert not events(rt, mid, "ApprovalGranted") and not provider.count(COMMIT)

    def lose_reply(capability):
        if capability == COMMIT:
            provider.after = None
            raise Crash("provider committed before the reply arrived")

    provider.after = lose_reply
    with pytest.raises(Crash):
        rt.approve(mid, node, principal=authn("reviewer", tenant="acme", roles=("approver",)))
    assert events(rt, mid, "ApprovalGranted")[0]["approver"] == "reviewer"
    assert provider.count(COMMIT) == 1 and not provider.count("w.notify")
    lid = provider.sent[-1][2]["lease_id"]
    digest = rt.authority.lease(lid)["meta"]["action_sha256"]

    recovered = boot()
    mission = recovered.rehydrate(mid)
    assert (mission.tenant, mission.principal) == ("acme", "planner")
    recovered.grant_resume(mid, principal=authn("owner"), ceiling=StaticCeiling({"evidence.acme"}), scope="acme")
    for _ in range(2):
        assert recovered.run(mid).state is MissionState.WAITING_RECONCILIATION
    assert recovered.repo.pending_reconciliation(mid)[0]["lease_id"] == lid
    evidence = {"kind": "provider_record", "reference": "record-2", "provider_ref": "p2"}

    def settle(result):
        return recovered.reconcile_node(mid, node, principal=authn("auditor", tenant="acme"),
                                        reason="read provider record", evidence=evidence, executed=True, result=result)

    with pytest.raises(ReconciliationError):
        settle(dict(verified))
    observations[("record-2", "acme", COMMIT, digest, lid)] = "applied"
    with pytest.raises(ReconciliationError):
        settle({**verified, "receipt": "forged"})
    assert recovered.repo.pending_reconciliation(mid) and not events(recovered, mid, "ReconciliationResolved")
    assert recovered.authority.lease(lid)["state"] in ("dispatched", "unknown")
    assert provider.count(COMMIT) == 1 and not provider.count("w.notify")
    for _ in range(2):
        assert settle(dict(verified)).state is MissionState.SUCCEEDED
    assert recovered.authority.lease(lid)["state"] == "settled"
    assert len(events(recovered, mid, "ReconciliationResolved")) == 1
    assert recovered._world(mid).get("committed")["receipt"] == verified["receipt"]
    assert [cap for cap, _, _ in provider.sent] == ["w.prepare", COMMIT, "w.notify"]
