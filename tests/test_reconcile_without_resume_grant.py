"""Resolving an unknown outcome on a mission rebuilt from the log, when nobody has authorized resuming it: the resolution is recorded and
nothing is dispatched. With a resume authorization the mission continues as before (test_mission_park_resume.py and
test_fork_reconciliation_parity.py)."""
from __future__ import annotations

import pytest

from agentic_os.mission import fork_join
from agentic_os.mission.fork_join import branch_node_id
from agentic_os.mission.runtime import ResumeNotAuthorized
from agentic_os.mission.types import MissionState
from tests import test_fork_reconciliation_parity as forks
from tests import test_mission_park_resume as nodes
from tests._principals import authn
from tests._service_resume import TEST_SERVICE

REASON = "checked on the provider dashboard"
DISPATCH = ("NodeDispatched", "ScopeAuthorized", "BranchStarted", "ReconciliationRequired")


def count(rt, mid, *types):
    return sum(e.type in types for e in rt.store.for_mission(mid))


def authorize(rt, mid):
    rt.grant_resume(mid, principal=TEST_SERVICE.principal, ceiling=TEST_SERVICE.ceiling, scope="acme")


@pytest.fixture
def parked(tmp_path, monkeypatch):
    """A mission whose second of three steps has an unknown outcome, rebuilt by a process that was given no resume authorization."""
    w, mid, rt = nodes.crash_then_restart(tmp_path, monkeypatch)
    rt.run(mid)
    rt = w.boot()
    rt.rehydrate(mid)
    return w, mid, rt


def resolve(rt, mid, node_id, executed, **kw):
    return rt.reconcile_node(mid, node_id, executed=executed, evidence=nodes.EVIDENCE, principal=authn("ops@acme"), reason=REASON,
                             result=({"charge": "ch_b"} if ":fork:" in node_id else {"charge": "pi_second", "amount": 5}) if executed else None, **kw)


@pytest.mark.parametrize("executed", [True, False])
def test_a_step_is_resolved_and_nothing_is_dispatched(parked, executed):
    w, mid, rt = parked
    if executed:
        w.provider.apply("second")  # the provider confirms a late commit
    node_id, before = rt.repo.pending_reconciliation(mid)[0]["node_id"], count(rt, mid, *DISPATCH)
    for _ in range(2):                                                              # the same decision again changes nothing
        m = resolve(rt, mid, node_id, executed)
        assert m.state is MissionState.PAUSED and rt.repo.pending_reconciliation(mid) == []
        assert count(rt, mid, "ReconciliationResolved") == 1 and count(rt, mid, *DISPATCH) == before
        assert rt.authority.outstanding() == [] and w.provider.calls == []           # no reservation held, nothing sent
    assert rt.explain(mid)["state"] == "paused"
    with pytest.raises(ResumeNotAuthorized):
        rt.run(mid)

    again = w.boot()                                                                # what was recorded survives another restart
    again.rehydrate(mid)
    assert again._missions[mid].state is MissionState.PAUSED and again.repo.pending_reconciliation(mid) == []
    authorize(again, mid)
    assert again.run(mid).state is MissionState.SUCCEEDED
    assert w.provider.calls == (["third"] if executed else ["second", "third"])


def test_negative_control_without_the_check_a_step_is_dispatched(parked):
    w, mid, rt = parked
    w.provider.apply("second")  # the provider confirms a late commit
    before = count(rt, mid, "NodeDispatched")
    rt._may_dispatch = lambda mission_id: True
    resolve(rt, mid, rt.repo.pending_reconciliation(mid)[0]["node_id"], True)
    assert count(rt, mid, "NodeDispatched") > before and rt.authority.outstanding() != [] and w.provider.calls == []


def test_a_mission_with_a_grant_continues_at_once(parked):
    w, mid, rt = parked
    w.provider.apply("second")  # the provider confirms a late commit
    authorize(rt, mid)
    assert resolve(rt, mid, rt.repo.pending_reconciliation(mid)[0]["node_id"], True).state is MissionState.SUCCEEDED
    assert w.provider.calls == ["third"]


def test_the_api_route_records_the_resolution_and_shows_a_paused_mission(parked, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agentic_os.mission.api import build_router
    w, mid, rt = parked
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", "admin-tok")
    monkeypatch.setenv("AGENTIC_OS_APPROVER_TOKENS", "acme=appr-acme")
    app = FastAPI()
    app.include_router(build_router(rt))
    before = count(rt, mid, *DISPATCH)
    r = TestClient(app).post(f"/missions/{mid}/reconcile", json=nodes.body(rt, mid), headers=nodes.hdr("appr-acme"))
    assert r.status_code == 200 and r.json()["state"] == "paused" and r.json()["pending_reconciliation"] == []
    assert count(rt, mid, *DISPATCH) == before and rt.authority.outstanding() == [] and w.provider.calls == []


@pytest.mark.parametrize("executed", [True, False])
def test_a_fork_branch_is_resolved_and_no_branch_is_started(tmp_path, monkeypatch, executed):
    w = forks.World(tmp_path, monkeypatch)
    rt = w.boot()
    m = w.mission(rt)
    w.op.timeout_keys = {forks.key(m.id, "B")}
    w.op.applied_on_timeout = executed
    spec = forks.three(max_b=2)
    assert rt.forks.run_fork(m.id, spec).status == "awaiting_reconciliation"

    fork_join._LIVE_OWNERS.clear()
    fork_join._DRIVER_LOCKS.clear()
    rt = w.boot()
    rt.rehydrate(m.id, policy_refs=forks.GRANTS)
    rt.forks.register_spec(m.id, spec)
    before, calls = count(rt, m.id, *DISPATCH), dict(w.op.calls)
    for _ in range(2):
        out = resolve(rt, m.id, branch_node_id(m.id, forks.FID, "B"), executed)
        assert out.state is MissionState.PAUSED and rt.repo.pending_reconciliation(m.id) == []
        assert count(rt, m.id, "ReconciliationResolved") == 1 and count(rt, m.id, *DISPATCH) == before
        assert rt.authority.outstanding() == [] and forks.lease(rt.authority, m.id, "B", 2) is None and w.op.calls == calls
    with pytest.raises(ResumeNotAuthorized):
        rt.forks.run_fork(m.id, spec)
    assert count(rt, m.id, *DISPATCH) == before and rt.authority.outstanding() == []     # refused before a branch was started or reserved
    authorize(rt, m.id)
    assert rt.forks.run_fork(m.id, spec).status == "satisfied"
    assert w.op.sent(forks.key(m.id, "B", 1)) == 1 and w.op.sent(forks.key(m.id, "B", 2)) == (0 if executed else 1)
