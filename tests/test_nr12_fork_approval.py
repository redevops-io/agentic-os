"""A fork approval covers the reviewed dispatch only."""
import pytest

from tests.test_dispatch_safety import (COMMIT, FID, World, approved_fork, authn, branch_node_id,
                                        events, one_branch)
from agentic_os.mission.runtime import ApprovalError


def approve(rt, m, nid, **kw):
    return rt.approve(m.id, nid, "approve", principal=authn("alice", tenant="acme"), **kw)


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
