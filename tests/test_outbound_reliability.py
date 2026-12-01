"""Owner requirement 3: atomic reservations and reliability. Across PROCESS RESTARTS (a real SIGKILL between the reservation and the dispatch, and between the
dispatch and the settlement), concurrent workers (threads AND processes), provider timeouts, ambiguous outcomes (never retried until reconciled) and retries:
no duplicate external action, no duplicate charge.

FIXTURE-TESTED against the SQLite simulator (provider state shared across processes) and temporary directories. Nothing is sent anywhere.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import subprocess
import sys
import threading

import pytest

from agentic_os.agent_gateway.contracts import GatewayStatus
from tests.outbound_world import T, World, chat_args, chat_policy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable


def child(root, task, *args, expect_death=False, extra_env=None):
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p), "HOME": os.environ.get("HOME", ""), "LANG": "en_US.UTF-8"}
    p = subprocess.run([PY, "-m", "tests.outbound_child", str(root), task, *map(str, args)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    if expect_death:
        assert p.returncode == -9, f"expected SIGKILL, got {p.returncode}: {p.stderr[-600:]}"
        return None
    assert p.returncode == 0, p.stderr[-800:]
    return json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else None


def standing_world(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    a = chat_args(w, "k-crash", grant_id="pc")
    path = tmp_path / "args.json"
    path.write_text(json.dumps(a))
    return w, a, path


def spent(w, pid="pc"):
    u = w.authority.ledger.used(f"standing/{T}/{pid}")
    return int(u.get("g0:amount", 0)), int(u.get("g0:calls", 0))


# ═══ real process death ══════════════════════════════════════════════════════════════════════════════
#            point             sent at the provider   lease after the kill
CRASHES = [("claimed", 0, None), ("reserved", 0, "reserved"), ("dispatched", 0, "dispatched"), ("returned", 1, "dispatched"), ("settled", 1, "settled")]


@pytest.mark.parametrize("point,delivered,lease", CRASHES, ids=[c[0] for c in CRASHES])
def test_a_process_killed_at_any_point_leaves_a_state_that_never_sends_twice_and_never_double_counts_the_spend(tmp_path, point, delivered, lease):
    w, a, path = standing_world(tmp_path)
    child(w.root, "send", path, "die_at", point, expect_death=True)

    w2 = World(w.root, fresh=False)                                       # the restart: new objects over the same files
    eid = w2.eid(a)
    assert w2.row(a)["state"] == "unknown_outcome"                         # claimed before the call: whatever happened next, nothing resends it
    assert len(w2.backend.messages()) == delivered
    assert (w2.authority.lease(eid) or {}).get("state") == lease
    # a retry (the client or a scheduler asks again) does NOT send: an unknown outcome waits for a reconcile
    r = w2.send(a, protocol="restart")
    assert r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:") and w2.receipt(a)["next"] == "reconcile_before_any_retry"
    assert len(w2.backend.messages()) == delivered
    # the reconcile asks the provider (the simulator's lookup) and records what it said
    rc = w2.boundary.reconcile(T, eid)
    if delivered:
        assert rc["state"] == "confirmed" and rc["provider_ref"].startswith("msg_")
        assert spent(w2) == (25, 1) and w2.authority.lease(eid)["state"] == "settled"
        assert w2.send(a, protocol="restart").status is GatewayStatus.OK and w2.receipt(a)["state"] == "confirmed" and len(w2.backend.messages()) == 1
    else:
        assert rc["state"] == "failed" and rc["code"] == "absent_at_reconcile"
        assert spent(w2) == (0, 0)                                          # the allowance went back: it was never used
        assert w2.state(w2.send(a, protocol="restart"), a) == "failed"           # still not resent: only a person can release it
        assert len(w2.backend.messages()) == 0
        assert w2.boundary.release_for_retry(T, eid, actor="person:owner", reason="provider has no trace; send it once more")
        w2.clock.t += 10                                                     # the provider's per-recipient pacing (one message per 6 s) took its slot at the first attempt
        r = w2.send(a, protocol="restart")
        assert r.output["state"] == "sent" and len(w2.backend.messages()) == 1 and spent(w2) == (25, 1)
        assert w2.send(a, protocol="restart").output["state"] == "sent" and len(w2.backend.messages()) == 1
    assert w2.backend.billed_total() == 25 * len(w2.backend.messages())


def test_a_process_killed_between_dispatch_and_settle_on_the_approval_path_does_not_spend_the_approval_twice(tmp_path):
    w = World(tmp_path / "w")
    a = w.args("k-crash-appr")
    w.send(a)
    w.approve(a)
    path = tmp_path / "a.json"
    path.write_text(json.dumps(a))
    child(w.root, "send", path, "die_at", "returned", expect_death=True)
    w2 = World(w.root, fresh=False)
    assert len(w2.backend.messages()) == 1 and w2.approvals.get(T, w2.eid(a))["status"] == "consumed"
    assert w2.state(w2.send(a, protocol="restart"), a) == "unknown_outcome"
    assert w2.boundary.reconcile(T, w2.eid(a))["state"] == "confirmed"
    assert len(w2.backend.messages()) == 1


# ═══ concurrency ═════════════════════════════════════════════════════════════════════════════════════
def test_many_threads_asking_for_the_same_effect_send_it_once(tmp_path):
    w = World(tmp_path / "w")
    w.standing_policy("p1")
    a = dict(w.args("k-same"), grant_id="p1")
    out, lock = [], threading.Lock()

    def go():
        r = World(w.root, fresh=False).send(a, protocol="thread")          # each thread has its own connections to the same files
        with lock:
            out.append((r.status.value, (r.output or {}).get("state")))
    ts = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(w.backend.messages()) == 1
    assert sum(1 for s, st in out if st == "sent") >= 1
    assert w.outbox.counts()["sent"] + w.outbox.counts()["unknown_outcome"] + w.outbox.counts()["confirmed"] == 1
    assert int(w.authority.ledger.used(f"standing/{T}/p1").get("g0:calls", 0)) == 1


def test_many_threads_with_distinct_messages_cannot_overspend_a_standing_policy(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc", spend_limit_minor=100, max_calls=50)               # 25 each: exactly four fit
    jobs = [chat_args(w, f"k-t{i}", grant_id="pc") for i in range(16)]
    res, lock = [], threading.Lock()

    def go(a):
        r = World(w.root, fresh=False).send(a, protocol="thread")
        with lock:
            res.append((r.output or {}).get("state"))
    ts = [threading.Thread(target=go, args=(a,)) for a in jobs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert res.count("sent") == 4 and res.count("refused") == 12
    assert len(w.backend.messages()) == 4 and w.backend.billed_total() == 100 and spent(w) == (100, 4)


def _proc_send(args):
    root, a = args
    w = World(root, fresh=False)
    r = w.send(a, protocol="process")
    return (r.output or {}).get("state")


def test_many_processes_with_distinct_messages_cannot_overspend_a_standing_policy(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc", spend_limit_minor=100, max_calls=50)
    jobs = [(w.root, chat_args(w, f"k-p{i}", grant_id="pc")) for i in range(12)]
    with mp.get_context("spawn").Pool(4) as pool:
        res = pool.map(_proc_send, jobs)
    assert res.count("sent") == 4 and res.count("refused") == 8
    assert len(w.backend.messages()) == 4 and w.backend.billed_total() == 100 and spent(w) == (100, 4)


def test_many_processes_retrying_one_effect_send_it_once(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    a = chat_args(w, "k-one", grant_id="pc")
    path = tmp_path / "a.json"
    path.write_text(json.dumps(a))
    procs = [subprocess.Popen([PY, "-m", "tests.outbound_child", w.root, "send_many", str(path), "5"], cwd=ROOT,
                              env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p), "HOME": os.environ.get("HOME", "")},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(6)]
    outs = [p.communicate(timeout=180) for p in procs]
    assert all(p.returncode == 0 for p in procs), [o[1][-300:] for o in outs]
    assert len(w.backend.messages()) == 1 and spent(w) == (25, 1)


def test_a_lost_race_for_the_last_slot_returns_the_allowance(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc", max_calls=1)
    a, b = chat_args(w, "k-race-a", grant_id="pc"), chat_args(w, "k-race-b", grant_id="pc")
    assert w.send(a).output["state"] == "sent"
    r = w.send(b)
    assert r.output["state"] == "refused" and r.output["code"] == "standing_call_limit" and spent(w) == (25, 1)


# ═══ ambiguous outcomes, timeouts, retries ═══════════════════════════════════════════════════════════
def test_a_timeout_after_the_provider_accepted_is_unknown_never_retried_and_confirmed_by_the_lookup(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    a = chat_args(w, "k-ta", grant_id="pc")
    w.backend.arm_fault("messages", "timeout_after_accept")
    r = w.send(a)
    assert r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:")
    rc = w.receipt(a)
    assert rc["state"] == "unknown_outcome" and rc["executed"] is False and rc["outcome_known"] is False
    assert len(w.backend.messages()) == 1
    for _ in range(5):                                                      # a retrying client, a scheduler and a restart: none of them resends
        assert w.state(w.send(a), a) == "unknown_outcome"
    assert w.outbox.run_pending({"whatsapp_business": lambda e, t: None}, w.guard)["unknown_outcome"] == 0
    assert len(w.backend.messages()) == 1 and w.backend.billed_total() == 25
    assert w.boundary.reconcile(T, w.eid(a))["state"] == "confirmed"
    assert spent(w) == (25, 1) and len(w.backend.messages()) == 1


def test_a_timeout_before_the_provider_took_it_is_reconciled_to_absent_then_released_by_a_person_and_sent_once(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    a = chat_args(w, "k-tb", grant_id="pc")
    w.backend.arm_fault("messages", "timeout_before_accept")
    assert w.state(w.send(a), a) == "unknown_outcome" and len(w.backend.messages()) == 0
    assert spent(w) == (25, 1)                                              # kept spent while the outcome is unknown: the allowance is not guessed back
    assert w.boundary.reconcile(T, w.eid(a))["code"] == "absent_at_reconcile" and spent(w) == (0, 0)
    assert w.state(w.send(a), a) == "failed" and len(w.backend.messages()) == 0
    assert w.boundary.release_for_retry(T, w.eid(a), actor="person:owner", reason="confirmed with the provider's dashboard that nothing was sent")
    w.clock.t += 10                                                         # the per-recipient pacing slot of the first attempt (6 s) has passed
    assert w.send(a).output["state"] == "sent" and len(w.backend.messages()) == 1 and spent(w) == (25, 1)


def test_a_server_error_after_the_work_is_also_unknown(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    a = chat_args(w, "k-5xx", grant_id="pc")
    w.backend.arm_fault("messages", "server_error_after_accept")
    assert w.state(w.send(a), a) == "unknown_outcome"
    assert w.boundary.reconcile(T, w.eid(a))["state"] == "confirmed" and len(w.backend.messages()) == 1


def test_a_definite_refusal_returns_the_allowance_and_is_not_retried_by_itself(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    a = chat_args(w, "k-rej", grant_id="pc")
    w.backend.arm_fault("messages", "reject")
    r = w.send(a)
    assert r.output["state"] == "failed" and r.output["code"] == "rejected" and spent(w) == (0, 0) and len(w.backend.messages()) == 0
    assert w.send(a).output["state"] == "failed" and len(w.backend.messages()) == 0     # the same key: the same answer, not a second try
    w.clock.t += 10
    assert w.send(dict(a, idempotency_key="k-rej-2")).output["state"] == "sent"         # a new decision by the sender is a new effect


def test_a_reconcile_that_cannot_tell_leaves_the_outcome_unknown_and_resends_nothing(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    a = chat_args(w, "k-inc", grant_id="pc")
    w.backend.arm_fault("messages", "timeout_after_accept")
    w.send(a)
    from agentic_os.integration.outbox import LookupResult
    w.boundary.lookups["whatsapp_business"] = lambda e: LookupResult(None, error="provider lookup unavailable")
    for _ in range(3):
        assert w.boundary.reconcile(T, w.eid(a))["state"] == "unknown_outcome"
    assert len(w.backend.messages()) == 1 and spent(w) == (25, 1)
    del w.boundary.lookups["whatsapp_business"]
    assert w.boundary.reconcile(T, w.eid(a))["state"] == "confirmed"


def test_reconcile_pending_resolves_every_unknown_outcome_of_a_tenant(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    w.backend.arm_fault("messages", "timeout_after_accept", 1)
    a1 = chat_args(w, "k-r1", grant_id="pc")
    w.send(a1)
    w.backend.arm_fault("messages", "timeout_before_accept", 1)
    a2 = chat_args(w, "k-r2", grant_id="pc")
    w.send(a2)
    assert w.boundary.reconcile_pending(T) == {w.eid(a1): "confirmed", w.eid(a2): "failed"}
    assert len(w.backend.messages()) == 1 and spent(w) == (25, 1)


def test_the_same_key_with_different_content_is_refused_not_sent(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    a = chat_args(w, "k-idem", grant_id="pc")
    assert w.send(a).output["state"] == "sent"
    r = w.send(dict(a, body="A different message under the same key"))
    assert r.status is GatewayStatus.ERROR and r.error == "idempotency_conflict" or (r.output or {}).get("code") == "idempotency_conflict"
    assert len(w.backend.messages()) == 1


def test_a_provider_that_deduplicates_on_the_token_is_handed_the_same_token_on_every_attempt(tmp_path):
    w = World(tmp_path / "w", dedup=True)
    chat_policy(w, "pc")
    a = chat_args(w, "k-tok", grant_id="pc")
    w.backend.arm_fault("messages", "timeout_after_accept")
    w.send(a)
    w.boundary.reconcile(T, w.eid(a))
    toks = {m["token"] for m in w.backend.messages()}
    assert toks == {"aos-" + w.eid(a)[:40]}
