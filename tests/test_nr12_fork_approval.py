"""A fork approval covers the reviewed dispatch only."""
import pytest

from tests.test_dispatch_safety import (COMMIT, FID, World, approved_fork, authn, branch_node_id,
                                        events, one_branch)
from agentic_os.mission.runtime import ApprovalError


def approve(rt, m, nid, **kw):
    return rt.approve(m.id, nid, "approve", principal=authn("alice", tenant="acme", roles=("approver",)), **kw)


def test_fork_resolved_target_drift_requires_fresh_request(tmp_path):
    w = World(tmp_path, approval=True)
    rt = w.boot()
    m = w.mission(rt)
    spec = one_branch()
    spec.branches[0].inputs["target"] = {"$from_world": "record"}
    rt._world(m.id).observe("record", "first", source="test", confidence=0.1)
    assert rt.forks.run_fork(m.id, spec).status == "parked"
    rt._world(m.id).observe("record", "second", source="test", confidence=1.0)
    with pytest.raises(ApprovalError, match="inputs changed"):
        approve(rt, m, branch_node_id(m.id, FID, "A"))
    assert w.provider.count(COMMIT) == 0
    assert rt.forks.run_fork(m.id, spec).status == "parked"
    requests = events(rt, m.id, "NodeParked")
    assert requests[0]["inputs_sha256"] != requests[-1]["inputs_sha256"]


def test_fork_request_expiry(tmp_path, monkeypatch):
    w, rt, m, nid = approved_fork(tmp_path)
    monkeypatch.setenv("AGENTIC_OS_APPROVAL_TTL_S", "0.0000001")
    with pytest.raises(ApprovalError, match="expired"):
        approve(rt, m, nid)
    assert not events(rt, m.id, "ApprovalGranted")
    assert w.provider.count(COMMIT) == 0


@pytest.mark.parametrize("change", ["attempt", "tenant", "expiry"])
def test_grant_cannot_authorize_changed_dispatch(tmp_path, monkeypatch, change):
    w, rt, m, nid = approved_fork(tmp_path)
    spec = one_branch()
    with monkeypatch.context() as scoped:
        scoped.setattr(rt.forks, "run_fork", lambda *args: None)
        approve(rt, m, nid)
    bs = rt.forks.state(m.id, FID).branches["A"]
    node = rt.forks._branch_node(m, FID, spec.branches[0])
    inputs = rt.forks._inputs(m, spec.branches[0], node, bs)
    assert rt.forks._grant_matches(m, node, bs, 1, inputs)
    if change == "tenant":
        m.tenant = "other"
    if change == "expiry":
        bs.approval_grant["expires_at"] = 0
    assert not rt.forks._grant_matches(m, node, bs, 2 if change == "attempt" else 1, inputs)
    assert w.provider.count(COMMIT) == 0


def test_fork_entry_cannot_accept_asserted_identity(tmp_path):
    w, rt, m, nid = approved_fork(tmp_path)
    from agentic_os.mission.principal import PrincipalError

    with pytest.raises(PrincipalError):
        rt.forks.approve_branch(m.id, nid, principal=authn("alice", tenant="acme", roles=()))
    with pytest.raises(TypeError):
        rt.forks.approve_branch(m.id, nid, identity={"approver": "alice", "authenticated": True})
    assert not events(rt, m.id, "ApprovalGranted")
    assert w.provider.count(COMMIT) == 0


@pytest.mark.parametrize("change", ["expired", "revoked"])
def test_fork_grant_lost_during_reservation(tmp_path, monkeypatch, change):
    from unittest.mock import Mock
    from agentic_os.mission import fork_join

    w, rt, m, nid = approved_fork(tmp_path)
    reserve = rt._dispatch_reservation
    clock = Mock(wraps=fork_join.time)
    monkeypatch.setattr(fork_join, "time", clock)

    def delayed(*args, **kwargs):
        outcome = reserve(*args, **kwargs)
        if change == "revoked":
            rt.store.append("ApprovalInvalidated", m.id, {"node_id": nid, "fork_id": FID, "reason": "revoked"})
        else:
            clock.time.return_value = events(rt, m.id, "ApprovalGranted")[-1]["expires_at"]
        return outcome

    with monkeypatch.context() as scoped:
        scoped.setattr(rt, "_dispatch_reservation", delayed)
        approve(rt, m, nid)
    assert events(rt, m.id, "ApprovalInvalidated")
    assert not events(rt, m.id, "BranchStarted")
    assert w.provider.count(COMMIT) == 0
    assert w.guard.lease(f"{m.id}:{nid}:a1")["state"] == "released"
    assert rt.forks.state(m.id, FID).branches["A"].parked
    approve(rt, m, nid)
    assert w.provider.count(COMMIT) == 1
