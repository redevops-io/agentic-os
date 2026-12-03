"""The durable inbox as a work queue (integration I-1): crash recovery, concurrent workers, leases, backoff, DLQ, replay window.

FIXTURE-TESTED against SQLite files in a temporary directory; no provider, no network.
"""
from __future__ import annotations

import json
import multiprocessing
import threading

import pytest

from agentic_os.integration.durable_inbox import DurableEventInbox, LeaseLost

SECRET = "".join(["unit", "-", "secret", "-", "0003"])


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _sig(body: bytes) -> dict:
    import hashlib
    import hmac
    return {"x-signature": "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()}


def feed(ib, n):
    for i in range(n):
        body = json.dumps({"i": i}).encode()
        assert ib.ingest("acme", "thing", f"e{i}", body, headers=_sig(body)) is not None


@pytest.fixture
def clock():
    return Clock()


def mk(path, clock, **kw):
    return DurableEventInbox(str(path), secrets={"acme": SECRET}, clock=clock, **kw)


def test_an_event_accepted_but_unprocessed_at_a_crash_is_processed_once_after_restart(tmp_path, clock):
    path = tmp_path / "i.db"
    a = mk(path, clock)
    feed(a, 3)
    a.close()                                                          # the process dies after the commits, before any work
    seen = []
    b = mk(path, clock)
    stats = b.process(lambda c: seen.append(c.event.event_id), "w1")
    assert stats["done"] == 3 and sorted(seen) == ["e0", "e1", "e2"]
    c = mk(path, clock)                                                # and a third start finds nothing left to do
    assert c.process(lambda c_: seen.append(c_.event.event_id), "w2")["done"] == 0
    assert len(seen) == 3


def test_a_worker_that_dies_mid_event_leaves_it_to_be_taken_over_after_the_lease(tmp_path, clock):
    path = tmp_path / "i.db"
    a = mk(path, clock, lease_s=60)
    feed(a, 1)
    dead = a.claim("crashed-worker")                                   # claimed, then the process is gone: no complete(), no fail()
    assert dead is not None and a.claim("w2") is None                  # still leased: nobody else may take it
    clock.t += 61
    taken = a.claim("w2")
    assert taken is not None and taken.seq == dead.seq and taken.token == dead.token + 1
    with pytest.raises(LeaseLost):
        a.complete(dead)                                               # the stale worker is fenced out
    with pytest.raises(LeaseLost):
        a.fail(dead, "late")
    a.complete(taken)
    assert a.counts()["done"] == 1


def test_two_concurrent_workers_never_hold_one_event(tmp_path, clock):
    path = tmp_path / "i.db"
    feed(mk(path, clock), 40)
    handled, guard = [], threading.Lock()

    def worker(name):
        ib = mk(path, clock)                                           # its own connection, as a second process would have
        def h(c):
            with guard:
                handled.append(c.event.event_id)
        ib.process(h, name, limit=1000)
        ib.close()

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(handled) == sorted(f"e{i}" for i in range(40))      # each exactly once, none lost


def _proc_worker(path, name, out):
    ib = DurableEventInbox(path, secrets={"acme": SECRET})
    got = []
    ib.process(lambda c: got.append(c.event.event_id), name, limit=1000)
    out.put(got)


def test_two_worker_processes_never_hold_one_event(tmp_path, clock):
    path = tmp_path / "i.db"
    feed(DurableEventInbox(str(path), secrets={"acme": SECRET}), 30)
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    procs = [ctx.Process(target=_proc_worker, args=(str(path), f"p{i}", q)) for i in range(2)]
    for p in procs:
        p.start()
    got = [e for _ in procs for e in q.get(timeout=60)]
    for p in procs:
        p.join(timeout=30)
    assert sorted(got) == sorted(f"e{i}" for i in range(30))


def test_a_failing_handler_backs_off_then_lands_in_the_dlq_and_can_be_replayed(tmp_path, clock):
    ib = mk(tmp_path / "i.db", clock, max_attempts=3)
    feed(ib, 1)

    def boom(c):
        raise RuntimeError("downstream down")

    assert ib.process(boom, "w")["failed"] == 1
    assert ib.process(boom, "w")["failed"] == 0                        # backing off: not due yet
    clock.t += 5
    assert ib.process(boom, "w")["failed"] == 1
    clock.t += 10
    assert ib.process(boom, "w")["dead"] == 1                          # third attempt exhausts the budget
    dlq = ib.dlq()
    assert [(d["event_id"], d["attempts"]) for d in dlq] == [("e0", 3)] and "downstream down" in dlq[0]["last_error"]
    assert ib.process(boom, "w") == {"done": 0, "failed": 0, "dead": 0, "lost": 0}   # dead events are not retried on their own
    assert ib.requeue(dlq[0]["seq"]) is True and ib.requeue(dlq[0]["seq"]) is False
    seen = []
    assert ib.process(lambda c: seen.append(c.attempts), "w")["done"] == 1
    assert seen == [1] and ib.counts()["dead"] == 0                    # a fresh attempt budget


def test_a_poison_event_that_kills_every_worker_ends_in_the_dlq(tmp_path, clock):
    ib = mk(tmp_path / "i.db", clock, max_attempts=2, lease_s=10)
    feed(ib, 1)
    for _ in range(2):
        assert ib.claim("w") is not None                               # each claim is followed by a crash
        clock.t += 11
    assert ib.claim("w") is None                                       # the third claim finds it dead instead of handing it out again
    assert ib.counts()["dead"] == 1 and "gave up" in ib.dlq()[0]["last_error"]


def test_the_replay_window_keeps_the_dedup_key_and_prune_never_touches_unfinished_work(tmp_path, clock):
    ib = mk(tmp_path / "i.db", clock, replay_window_s=1000)
    feed(ib, 2)
    ib.process(lambda c: None, "w", limit=1)                           # e0 done, e1 pending
    clock.t += 999
    assert ib.prune() == 0                                             # still inside the window: a retry is still recognised
    body = json.dumps({"i": 0}).encode()
    assert ib.ingest("acme", "thing", "e0", body, headers=_sig(body)) is None
    clock.t += 2
    assert ib.prune() == 1                                             # e0 is past the window and done
    assert ib.counts() == {"pending": 1, "processing": 0, "done": 0, "dead": 0}   # the pending e1 is never pruned


def test_events_are_processed_in_arrival_order(tmp_path, clock):
    ib = mk(tmp_path / "i.db", clock)
    feed(ib, 5)
    seen = []
    ib.process(lambda c: seen.append(c.event.event_id), "w")
    assert seen == [f"e{i}" for i in range(5)]


def test_evidence_is_the_stored_bytes_and_detects_tampering(tmp_path, clock):
    ib = mk(tmp_path / "i.db", clock)
    feed(ib, 1)
    ev = ib.evidence("acme", "e0")
    assert ev["intact"] and ev["body"] == b'{"i": 0}' and ev["state"] == "pending"
    import sqlite3
    c = sqlite3.connect(str(tmp_path / "i.db"))
    c.execute("UPDATE inbox_events SET body=?", (b"{}",))
    c.commit()
    assert ib.evidence("acme", "e0")["intact"] is False
