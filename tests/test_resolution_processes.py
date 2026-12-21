"""Real process boundaries around the authority transaction. No provider network."""
import multiprocessing as mp
import os

import pytest

from agentic_os.mission.authority import AuthorityGuard, MemoryEnvelopeStore, ReconciliationClaim, SqliteLedger
from agentic_os.mission.ownership import MissionLeases
from agentic_os.mission.reconcile_jobs import ReconcileJobs

CTX = mp.get_context("spawn")
BINDING = ("m:n:a1", "m", "n", "charge", "acme")
LID = BINDING[0]
META = dict(mission_id="m", node_id="n", capability="charge", tenant="acme", action_sha256="bound")


def setup_files(root):
    ledger = SqliteLedger(str(root / "usage"))
    ledger.reserve_lease(LID, "account", {"actions": 1}, {}, meta=META)
    assert ledger.lease_dispatch_once(LID)
    assert ledger.lease_unknown(LID)
    jobs = ReconcileJobs(str(root / "jobs"))
    jobs.enqueue(LID, mission_id="m", node_id="n", capability="charge", tenant="acme",
                 first_at=0, max_attempts=3, now=0)
    assert jobs.claim_due("first", 1, claim_s=10)[0]["claim_token"] == 1
    return ledger, jobs


def worker(root, pipe, executed, mode, token):
    ledger = SqliteLedger(str(root / "usage"))
    jobs = ReconcileJobs(str(root / "jobs"))
    guard = AuthorityGuard(MemoryEnvelopeStore(), ledger)
    owner = "first" if token == 1 else "next"
    assert jobs.get(LID)["claim_token"] == token
    mission = None
    if mode == "mission":
        mission = MissionLeases(str(root / "owners"), clock=lambda: 2, heartbeat=False).acquire("m", owner, ttl_s=4)
    ticks = iter([2, 12] if mode == "expire_inside" else [2, 2])
    claim = ReconciliationClaim(jobs.path, owner, token, lambda: next(ticks) if token == 1 else 13, mission, "bound")
    if mode == "before":
        connect = ledger._conn

        def intercept():
            c = connect()
            c.set_trace_callback(lambda sql: os._exit(71) if sql == "COMMIT" else None)
            return c
        ledger._conn = intercept
    pipe.send(os.getpid())
    now = pipe.recv()
    if mode == "expire":
        claim = ReconciliationClaim(jobs.path, owner, token, lambda: now, action_sha256="bound")
    fields = dict(action_sha256="bound", resolution_digest=str(executed), resolved_by=owner, claim_token=token)
    ok = guard.resolve_dispatch(BINDING, executed, fields, claim=claim)
    if mode == "after":
        os._exit(72)
    pipe.send(ok)


def start(root, executed=False, mode="", token=1):
    host, child = CTX.Pipe()
    proc = CTX.Process(target=worker, args=(root, child, executed, mode, token))
    proc.start()
    assert host.poll(30) and host.recv() == proc.pid != os.getpid()
    return proc, host


def finish(pair, code=0):
    proc, host = pair
    proc.join(30)
    assert proc.exitcode == code
    return host.recv() if not code else None


@pytest.mark.parametrize("mode", ["revoke", "takeover", "expire", "expire_inside", "mission"])
def test_revoked_or_expired_worker_cannot_release(tmp_path, mode):
    ledger, jobs = setup_files(tmp_path)
    pair = start(tmp_path, mode=mode)
    if mode == "revoke":
        assert jobs.release_claim(LID, "first", 1, 2, retry_at=3)
    elif mode == "takeover":
        assert jobs.claim_due("next", 12)[0]["claim_token"] == 2
    elif mode == "mission":
        assert MissionLeases(str(tmp_path / "owners"), clock=lambda: 9, heartbeat=False).acquire("m", "new").token == 2
    pair[1].send(12)
    assert not finish(pair)
    assert ledger.lease_state(LID) == "unknown" and ledger.used("account")["actions"] == 1
    assert ledger.lease_get(LID)["meta"] == META


def test_conflicting_processes_one_decision_and_no_late_overwrite(tmp_path):
    ledger, jobs = setup_files(tmp_path)
    pairs = [start(tmp_path, value) for value in (False, True)]
    for _, pipe in pairs:
        pipe.send(2)
    winners = [finish(p) for p in pairs]
    assert sum(winners) == 1
    snapshot = ledger.lease_get(LID)
    assert snapshot["state"] == ("settled" if winners[1] else "released")
    assert ledger.used("account")["actions"] == int(winners[1])
    assert jobs.claim_due("next", 12)
    late = start(tmp_path, not winners[1], token=2)
    late[1].send(13)
    assert not finish(late)
    assert not ledger.lease_annotate(LID, resolved_by="late handler")
    assert ledger.lease_get(LID) == snapshot


@pytest.mark.parametrize("mode,code", [("before", 71), ("after", 72)])
def test_process_death_at_commit_and_restart_duplicate(tmp_path, mode, code):
    ledger, jobs = setup_files(tmp_path)
    pair = start(tmp_path, mode=mode)
    pair[1].send(2)
    finish(pair, code)
    assert ledger.lease_state(LID) == ("unknown" if mode == "before" else "released")
    assert jobs.claim_due("next", 12)
    for _ in range(2):
        retry = start(tmp_path, token=2)
        retry[1].send(13)
        assert finish(retry)
        assert ledger.used("account")["actions"] == 0
        assert ledger.lease_get(LID)["meta"]["claim_token"] == (2 if mode == "before" else 1)


@pytest.mark.parametrize("executed", [True, False])
@pytest.mark.parametrize("durable", [True, False])
def test_reference_arriving_during_verification_is_preserved(tmp_path, executed, durable):
    guard = AuthorityGuard(MemoryEnvelopeStore(), SqliteLedger(str(tmp_path / "usage")) if durable else None)
    ledger = guard.ledger
    ledger.reserve_lease(LID, "account", {"actions": 1}, {}, meta=META)
    assert ledger.lease_dispatch_once(LID)
    fields = dict(action_sha256="bound", resolution_digest="answer", provider_ref="other" if executed else None)
    assert ledger.lease_annotate(LID, provider_ref="confirmed")
    assert not guard.resolve_dispatch(BINDING, executed, fields)
    assert ledger.lease_get(LID)["meta"]["provider_ref"] == "confirmed"
    assert ledger.lease_state(LID) == "dispatched" and ledger.used("account")["actions"] == 1
