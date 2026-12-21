"""Several processes opening the same fresh SQLite store at once all get a working store.

Found on main CI (test_gateway_resend_guard: four gateway processes started together, one died at start-up in
``SqliteLedger.__init__`` at ``PRAGMA journal_mode=WAL`` with "database is locked"). SQLite does not call the busy handler when
waiting could deadlock, so switching a fresh file to WAL can fail at once whatever ``timeout`` the connection has. The stores
now open through ``agentic_os.sqlite_open``, which waits out the concurrent opener instead.

The race is made reliable rather than left to chance: worker processes are started once, then released together by a barrier
for every round, each round on a new file. Before the fix most rounds lost at least one worker.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import textwrap

import pytest

from agentic_os import sqlite_open
from tests._proc_support import child_env

DRIVER = textwrap.dedent(r'''
    import json, multiprocessing as mp, os, sys, traceback

    KINDS = sys.argv[4].split(",")

    def open_store(kind, path):
        if kind == "ledger":
            from agentic_os.mission.authority import SqliteLedger
            SqliteLedger(path).identity()
        elif kind == "envelopes":
            from agentic_os.mission.authority import SqliteEnvelopeStore
            SqliteEnvelopeStore(path, anchor=False)
        elif kind == "leases":
            from agentic_os.mission.ownership import MissionLeases
            MissionLeases(path, heartbeat=False)
        elif kind == "children":
            from agentic_os.mission.children import ChildRegistry
            ChildRegistry(path)
        elif kind == "reconcile":
            from agentic_os.mission.reconcile_jobs import ReconcileJobs
            ReconcileJobs(path)
        elif kind == "oplog":
            from agentic_os.integrations.aosdd.oplog import OpLog
            OpLog(path, anchor=False)
        elif kind == "outbox":
            from agentic_os.mission.gate_notify import Outbox
            Outbox(path)
        else:
            raise ValueError(kind)

    def worker(d, rounds, barrier, q):
        for kind in KINDS:                        # import before the race, so every round starts at the same moment
            try:
                open_store(kind, os.path.join(d, "warm-%d-%s.db" % (os.getpid(), kind)))
            except Exception:
                pass
        failures = []
        for r in range(rounds):
            kind = KINDS[r % len(KINDS)]
            barrier.wait(60)
            try:
                open_store(kind, os.path.join(d, "r%d-%s.db" % (r, kind)))
            except Exception as e:
                failures.append([r, kind, repr(e), traceback.format_exc().strip().splitlines()[-3].strip()])
        q.put(failures)

    if __name__ == "__main__":
        d, procs, rounds = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
        ctx = mp.get_context("spawn")
        barrier, q = ctx.Barrier(procs), ctx.Queue()
        ps = [ctx.Process(target=worker, args=(d, rounds, barrier, q)) for _ in range(procs)]
        for p in ps:
            p.start()
        failures = [f for _ in ps for f in q.get(timeout=120)]
        for p in ps:
            p.join(30)
        print(json.dumps({"failures": failures, "exit": [p.exitcode for p in ps]}))
''')


def _race(tmp_path, kinds: str, *, procs: int = 8, rounds: int = 24) -> dict:
    script = tmp_path / "driver.py"
    script.write_text(DRIVER, encoding="utf-8")
    d = tmp_path / "db"
    d.mkdir()
    p = subprocess.run([sys.executable, str(script), str(d), str(procs), str(rounds), kinds], capture_output=True, text=True,
                       timeout=180, env=child_env())
    assert p.returncode == 0, p.stderr[-2000:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_processes_opening_a_fresh_ledger_and_envelope_store_together_all_succeed(tmp_path):
    out = _race(tmp_path, "ledger,envelopes")
    assert out["exit"] == [0] * 8
    assert out["failures"] == [], out["failures"][:4]


def test_processes_opening_the_other_mission_stores_together_all_succeed(tmp_path):
    out = _race(tmp_path, "leases,children,reconcile,oplog,outbox", rounds=20)
    assert out["exit"] == [0] * 8
    assert out["failures"] == [], out["failures"][:4]


# ── the helper on its own ──

def test_connect_leaves_a_wal_file_in_wal_without_switching_again(tmp_path, monkeypatch):
    path = str(tmp_path / "s.db")
    sqlite_open.connect(path).close()
    with sqlite3.connect(path) as raw:
        assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    seen = []
    c = sqlite_open.connect(path)
    c.set_trace_callback(seen.append)
    sqlite_open.ensure_wal(c)
    c.close()
    assert seen == ["PRAGMA journal_mode"]                 # read only: no lock-taking switch on a file already in WAL


def test_connect_keeps_the_mode_of_a_database_that_cannot_be_wal():
    c = sqlite_open.connect(":memory:")
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
    c.close()


def test_retry_busy_waits_out_a_lock_and_gives_up_at_the_timeout():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 4:
            raise sqlite3.OperationalError("database is locked")
        return "ok"
    assert sqlite_open.retry_busy(flaky, 5) == "ok" and len(calls) == 4

    def always():
        raise sqlite3.OperationalError("database is locked")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        sqlite_open.retry_busy(always, 0.05)

    def other():
        calls.append(1)
        raise sqlite3.OperationalError("no such table: x")
    calls.clear()
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        sqlite_open.retry_busy(other, 5)
    assert len(calls) == 1                                  # only a busy refusal is retried


@pytest.mark.parametrize("kind", ["ledger", "envelopes"])
def test_interrupted_schema_creation_rolls_back_as_a_unit(tmp_path, monkeypatch, kind):
    from agentic_os.mission.authority import SqliteEnvelopeStore, SqliteLedger

    path = str(tmp_path / "partial.db")
    store = SqliteLedger if kind == "ledger" else SqliteEnvelopeStore
    original = store._conn
    target = "leases_k_state" if kind == "ledger" else "authority_log_kind_key"

    def fail_during_index_creation(self):
        connection = original(self)
        connection.set_authorizer(lambda op, name, *_: sqlite3.SQLITE_DENY
                                  if op == sqlite3.SQLITE_CREATE_INDEX and name == target else sqlite3.SQLITE_OK)
        return connection

    with monkeypatch.context() as scoped:
        scoped.setattr(store, "_conn", fail_during_index_creation)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            store(path)
    db = sqlite3.connect(path)
    try:
        assert not db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    finally:
        db.close()
    reopened = store(path)
    if kind == "ledger":
        assert reopened.identity() == store(path).identity()
    else:
        assert reopened.get("absent") is None
