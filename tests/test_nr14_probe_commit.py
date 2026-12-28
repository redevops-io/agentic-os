"""Normal serial and fork answers need a bound observation when a write has a registered probe."""
import time

import pytest

from agentic_os.mission.probes import ProbeOutcome, ProbeRegistry, ProbeResult, Qualification
from agentic_os.mission.types import MissionState
from tests.test_dispatch_safety import COMMIT, KEY, World, events, one_branch


@pytest.mark.parametrize("fork", [False, True])
@pytest.mark.parametrize("mode", ["confirmed", "missing", "unreadable", "partial", "swapped", "stale",
                                  "mismatch", "unsupported", "revoked", "removed", "takeover", "not_applied"])
def test_probe_backed_write_requires_independent_confirmation(tmp_path, fork, mode):
    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    w.provider.results[COMMIT] = {"ok": True, "executed": True, "provider_ref": "operation-7", "amount": 19}
    # The external ledger is deliberately independent of the handler's plausible answer.
    ledger = {} if mode == "missing" else {"order-7": {"ok": True, "executed": True,
                                                      "provider_ref": "operation-7", "amount": 19}}
    if mode == "partial":
        del ledger["order-7"]["amount"]
    if mode == "mismatch":
        ledger["order-7"]["amount"] = 20
    calls = []

    def lookup(ctx):
        calls.append(ctx.effect_ref)
        if mode == "unreadable":
            raise TimeoutError("fixture ledger unavailable")
        if mode == "revoked":
            w.envelopes.revoke(KEY)
        row = ledger.get(ctx.effect_ref["target"])
        if row is None:
            return ProbeResult(ProbeOutcome.INCONCLUSIVE)
        meta = ctx.lease["meta"]
        evidence = {k: meta[k] for k in ("tenant", "mission_id", "capability", "node_id", "attempt", "action_sha256")}
        evidence.update(kind="provider_record", reference="observation-7", effect_ref=ctx.effect_ref,
                        lease_id="another-dispatch" if mode == "swapped" else ctx.lease["lease_id"])
        return ProbeResult(ProbeOutcome.CONFIRMED_EXECUTED, evidence=evidence, provider_ref=row["provider_ref"],
                           observed_at=ctx.dispatched_at - 1 if mode == "stale" else time.time(), result=row)

    rt.probe_refs = ProbeRegistry()
    rt.probe_refs.register(COMMIT, lookup, Qualification("fixture", supports_lookup=mode != "unsupported"),
                           ref_derive=lambda inputs: {"target": "order-7"})
    if mode == "takeover":
        verify = rt.verifier.verify

        def supersede(node, *args):
            if node.capability == COMMIT:
                lid = w.provider.sent[-1][2]["lease_id"]
                assert w.guard.reconcile(lid, executed=False)
            return verify(node, *args)

        rt.verifier.verify = supersede
    if mode == "not_applied":
        def fail(cap):
            if cap == COMMIT:
                error = TimeoutError("lost reply")
                error.not_applied = True
                raise error
        w.provider.after = fail
    if mode == "removed":
        def detach(cap):
            if cap == COMMIT:
                rt.probe_refs = None
        w.provider.after = detach
    if fork:
        status = rt.forks.run_fork(m.id, one_branch()).status
        succeeded = events(rt, m.id, "BranchSucceeded")
    else:
        status = rt.run(m.id).state
        succeeded = [p for p in events(rt, m.id, "NodeSucceeded") if p["capability"] == COMMIT]
    assert w.provider.count(COMMIT) == 1
    lid = next(claims["lease_id"] for cap, _, claims in w.provider.sent if cap == COMMIT)
    lease = w.guard.lease(lid)
    assert calls == ([] if mode in ("removed", "unsupported", "not_applied") else [{"target": "order-7"}])
    if mode == "confirmed":
        assert status == ("satisfied" if fork else MissionState.SUCCEEDED)
        assert len(succeeded) == 1 and lease["state"] == "settled"
        assert lease["meta"]["readback_evidence"] == ["observation-7"]
        return
    assert status == ("awaiting_reconciliation" if fork else MissionState.WAITING_RECONCILIATION)
    assert not succeeded and not events(rt, m.id, "VerificationFailed")
    assert lease["state"] == ("released" if mode == "takeover" else "unknown")
    assert rt.repo.pending_reconciliation(m.id)[0]["lease_id"] == lid
    assert not w.provider.count("w.notify")
    if fork:
        rt.forks.run_fork(m.id, one_branch())
    else:
        assert not rt._world(m.id).get("committed")
        rt.run(m.id)
    assert w.provider.count(COMMIT) == 1


@pytest.mark.parametrize("lost_evidence", [False, "readback_sha256", "resolution_digest", "dispatched"])
def test_assertion_override_after_restart_requires_original_readback(tmp_path, lost_evidence, monkeypatch):
    from tests._principals import authn
    from tests.test_dispatch_safety import Escalate

    w = World(tmp_path, verifier=Escalate())
    rt = w.boot()
    m = w.mission(rt)

    def lookup(ctx):
        meta = ctx.lease["meta"]
        evidence = {k: meta[k] for k in ("tenant", "mission_id", "capability", "node_id", "attempt", "action_sha256")}
        evidence.update(kind="provider_record", reference="record-2", effect_ref=ctx.effect_ref,
                        lease_id=ctx.lease["lease_id"])
        return ProbeResult(ProbeOutcome.CONFIRMED_EXECUTED, evidence=evidence, provider_ref="p2",
                           observed_at=time.time(), result={"ok": True, "executed": True, "provider_ref": "p2"})

    rt.probe_refs = ProbeRegistry()
    rt.probe_refs.register(COMMIT, lookup, Qualification("fixture"))
    assert rt.run(m.id).state is MissionState.WAITING_HUMAN
    lid = w.provider.sent[-1][2]["lease_id"]
    if lost_evidence:
        # The ledger now refuses annotation after verified settlement. Simulate
        # reading inconsistent storage without weakening that protection.
        original = w.guard.lease
        w.guard.annotate(lid, readback_sha256="mismatched")
        assert original(lid)["meta"]["readback_sha256"] != "mismatched"

        def damaged(key):
            row = original(key)
            if key == lid:
                if lost_evidence == "dispatched":
                    return {**row, "state": "dispatched"}
                return {**row, "meta": {**row["meta"], lost_evidence: "mismatched"}}
            return row

        monkeypatch.setattr(w.guard, "lease", damaged)
    rt = w.restart(m.id)
    pending = rt.repo.pending_human(m.id)
    rt.approve(m.id, pending["node_id"], "accept", principal=authn("alice", tenant="acme", roles=("approver",)))
    assert rt.repo.state(m.id) is (MissionState.WAITING_RECONCILIATION if lost_evidence else MissionState.SUCCEEDED)
    assert w.provider.count(COMMIT) == 1 and w.provider.count("w.notify") == int(not lost_evidence)


@pytest.mark.parametrize("fork", [False, True])
@pytest.mark.parametrize("policy", ["declared", "configured"])
def test_external_write_without_its_adapter_is_refused_before_send(tmp_path, fork, policy):
    w = World(tmp_path)
    rt = w.boot()
    if policy == "declared":
        rt.registry.get(COMMIT).isolation_class = "external-provider"
    else:
        rt._readback_required = frozenset({COMMIT})
    m = w.mission(rt)
    if fork:
        rt.forks.run_fork(m.id, one_branch())
        assert not events(rt, m.id, "BranchStarted")
    else:
        rt.run(m.id)
        assert not [e for e in events(rt, m.id, "NodeDispatched") if e["capability"] == COMMIT]
    assert not w.provider.count(COMMIT)


def test_spoofed_module_name_does_not_establish_mcp_readback(tmp_path):
    from types import SimpleNamespace
    from agentic_os.mission.operator_sdk import LocalOperatorClient

    rt = World(tmp_path).boot()
    rt.registry.get(COMMIT).isolation_class = "external-provider"

    def fake(inputs):
        return {"ok": True}

    fake.__module__ = "agentic_os.governed_mcp.operator"
    rt.executor.client = LocalOperatorClient({"w": SimpleNamespace(_handlers={COMMIT: fake})})
    assert rt._requires_external_readback(SimpleNamespace(capability=COMMIT, operator="w", side_effecting=True))


@pytest.mark.parametrize("loss", ["takeover", "expiry", "while_waiting", "before_commit"])
def test_generation_change_during_verification_fences_commit_and_late_answer(tmp_path, monkeypatch, loss):
    from agentic_os.mission.fork_join import Superseded

    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    spec = one_branch()
    captured = {}
    commit = rt.forks._commit
    verify = rt.verifier.verify

    def lookup(ctx):
        meta = ctx.lease["meta"]
        evidence = {k: meta[k] for k in ("tenant", "mission_id", "capability", "node_id", "attempt", "action_sha256")}
        evidence.update(kind="provider_record", reference="record-2", effect_ref=ctx.effect_ref,
                        lease_id=ctx.lease["lease_id"])
        return ProbeResult(ProbeOutcome.CONFIRMED_EXECUTED, evidence=evidence, provider_ref="p1",
                           observed_at=time.time(), result={"ok": True, "executed": True, "provider_ref": "p1"})

    rt.probe_refs = ProbeRegistry()
    rt.probe_refs.register(COMMIT, lookup, Qualification("fixture"))

    def capture(mission, st, branch, node, future):
        captured.update(st=st, bs=st.branches[branch.branch_id], node=node, fut=future)
        return commit(mission, st, branch, node, future)

    def takeover(node, *args):
        st = captured["st"]
        if loss in ("while_waiting", "before_commit"):
            original_tx = w.ledger._tx
            def expire_in_transaction(fn, **kwargs):
                if not kwargs.get("fork_deadline"):
                    return original_tx(fn, **kwargs)
                def expire():
                    monkeypatch.setattr(rt.forks, "clock", lambda: st.claim["lease_expires_at"])
                if loss == "while_waiting":
                    expire()
                def wrapped(c):
                    result = fn(c)
                    if loss == "before_commit":
                        expire()
                    return result
                return original_tx(wrapped, **kwargs)
            monkeypatch.setattr(w.ledger, "_tx", expire_in_transaction)
            return verify(node, *args)
        if loss == "expiry":
            monkeypatch.setattr(rt.forks, "clock", lambda: st.claim["lease_expires_at"])
            return verify(node, *args)
        rt.store.append("ForkDriverClaimed", m.id, {
            "fork_id": st.fork_id, "generation": st.generation + 1, "owner": "new-owner",
            "lease_expires_at": time.time() + 60})
        return verify(node, *args)

    monkeypatch.setattr(rt.forks, "_commit", capture)
    monkeypatch.setattr(rt.verifier, "verify", takeover)
    with pytest.raises(Superseded):
        rt.forks.run_fork(m.id, spec)
    lid = w.provider.sent[-1][2]["lease_id"]
    assert w.guard.lease(lid)["state"] == "dispatched"
    assert "readback_evidence" not in w.guard.lease(lid)["meta"]
    rt.forks._late(m, **captured)
    assert w.guard.lease(lid)["state"] == "dispatched"
    assert not events(rt, m.id, "BranchSucceeded")
    assert not rt.repo.pending_reconciliation(m.id)

def test_lower_generation_and_expired_renewal_cannot_revive_driver(tmp_path, monkeypatch):
    from agentic_os.mission.fork_join import Superseded
    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    spec = one_branch()
    rt.forks._open(m, spec)
    fid = spec.fork_id
    for generation, owner in ((2, "current"), (1, "expired")):
        rt.store.append("ForkDriverClaimed", m.id, dict(fork_id=fid, generation=generation, owner=owner, lease_expires_at=99))
    assert rt.forks.state(m.id, fid).claim["owner"] == "current"
    monkeypatch.setattr(rt.forks, "clock", lambda: 99)
    with pytest.raises(Superseded):
        rt.forks._renew(m, fid, 2, "current")
    assert len(events(rt, m.id, "ForkDriverClaimed")) == 2


@pytest.mark.parametrize("error", [False, True, "expiry_during_unknown"])
def test_cancelled_write_after_release_still_requires_reconciliation(tmp_path, monkeypatch, error):
    w = World(tmp_path)
    rt = w.boot()
    m = w.mission(rt)
    spec = one_branch()
    captured = {}
    rt.probe_refs = ProbeRegistry()
    rt.probe_refs.register(COMMIT, lambda ctx: ProbeResult(ProbeOutcome.INCONCLUSIVE), Qualification("fixture"))

    def cancel(mission, st, branch, node, future):
        captured.update(st=st, bs=st.branches[branch.branch_id], node=node, fut=future)
        rt.forks.cancel_branch(m.id, st.fork_id, branch.branch_id)

    monkeypatch.setattr(rt.forks, "_commit", cancel)
    rt.forks.run_fork(m.id, spec)
    assert not rt.forks.state(m.id, spec.fork_id).claim
    if error == "expiry_during_unknown":
        unknown = rt.authority.unknown
        def expire(lid):
            assert rt.repo.pending_reconciliation(m.id)
            monkeypatch.setattr(rt.forks, "clock", lambda: captured["st"].claim["lease_expires_at"])
            return unknown(lid)
        monkeypatch.setattr(rt.authority, "unknown", expire)
    elif error:
        from concurrent.futures import Future
        captured["fut"] = Future()
        captured["fut"].set_exception(TimeoutError())
    for _ in range(2):
        rt.forks._late(m, **captured)
    assert len(w.provider.sent) == 1
    assert w.guard.lease(w.provider.sent[0][2]["lease_id"])["state"] == "unknown"
    assert len(events(rt, m.id, "ReconciliationRequired")) == 1
    assert rt.repo.pending_reconciliation(m.id)
    assert not events(rt, m.id, "BranchSucceeded")
