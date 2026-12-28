"""The DuckDB and Postgres event stores prove their log: the same guarantees as the JSONL log, and missions run on them.

Every test runs on DuckDB. It also runs on a real Postgres when ``AGENTIC_OS_TEST_POSTGRES_DSN`` names a THROWAWAY server (each test
makes a schema of its own and drops it); without the variable those cases are skipped:

    docker run -d --rm --name pg-test -e POSTGRES_HOST_AUTH_METHOD=trust -p 127.0.0.1:35432:5432 postgres:16-alpine
    AGENTIC_OS_TEST_POSTGRES_DSN="host=127.0.0.1 port=35432 user=postgres dbname=postgres" pytest tests/test_sql_log_integrity.py
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import duckdb
import pytest

from agentic_os.cli import main as cli
from agentic_os.mission.demo import DEMO_POLICY, build_fleet
from agentic_os.mission.event_backends import DuckDBEventStore, PostgresEventStore
from agentic_os.mission.executor import Executor
from agentic_os.mission.integrity import LogIntegrityError, prove_integrity
from agentic_os.mission.runtime import MissionRuntime, ReplayRefusedUnverified
from agentic_os.mission.types import MissionState

DSN = os.environ.get("AGENTIC_OS_TEST_POSTGRES_DSN", "")
ROOT = Path(__file__).resolve().parent.parent


class Duck:
    name = "duckdb"

    def __init__(self, tmp_path):
        self.path = str(tmp_path / "events.duckdb")
        self.args = ["--log", self.path]

    def open(self):
        return DuckDBEventStore(self.path)

    def sql(self, *statements):
        con = duckdb.connect(self.path)
        try:
            for s in statements:
                out = con.execute(s).fetchall()
            return out
        finally:
            con.close()

    def drop_anchor(self):
        os.unlink(self.path + ".anchor")

    def anchor(self):
        return Path(self.path + ".anchor").read_text() if os.path.exists(self.path + ".anchor") else None

    OLD_SCHEMA = ("CREATE TABLE IF NOT EXISTS events (seq BIGINT PRIMARY KEY, ts DOUBLE, type VARCHAR, mission_id VARCHAR, payload JSON)",
                  "CREATE SEQUENCE IF NOT EXISTS event_seq START 1")

    def old_write(self, n=1, mission="old"):
        """Exactly the statements of the store from before the chain."""
        self.sql(*self.OLD_SCHEMA, *[f"INSERT INTO events (seq, ts, type, mission_id, payload) VALUES (nextval('event_seq'), 1.5, 'Old', '{mission}', "
                                     f"'{{\"n\": {i}}}')" for i in range(n)])

    def close(self):
        pass


class Pg:
    name = "postgres"

    def __init__(self, tmp_path):
        import psycopg
        self.schema = "t" + uuid.uuid4().hex[:12]
        with psycopg.connect(DSN, autocommit=True) as con:
            con.execute(f"CREATE SCHEMA {self.schema}")
        self.dsn = f"{DSN} options='-c search_path={self.schema}'"
        self.args = ["--postgres"]

    def open(self):
        return PostgresEventStore(self.dsn)

    def sql(self, *statements):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as con:
            for s in statements:
                cur = con.execute(s)
            return cur.fetchall() if cur.description else []

    def drop_anchor(self):
        self.sql("DELETE FROM events_anchor")

    def anchor(self):
        rows = self.sql("SELECT record FROM events_anchor")
        return rows[0][0] if rows else None

    OLD_SCHEMA = ("CREATE TABLE IF NOT EXISTS events (seq BIGSERIAL PRIMARY KEY, ts DOUBLE PRECISION, type TEXT, mission_id TEXT, payload JSONB)",
                  "CREATE INDEX IF NOT EXISTS events_mission_idx ON events (mission_id, seq)")

    def old_write(self, n=1, mission="old"):
        self.sql(*self.OLD_SCHEMA, *[f"INSERT INTO events (ts, type, mission_id, payload) VALUES (EXTRACT(EPOCH FROM now()), 'Old', '{mission}', "
                                     f"'{{\"n\": {i}}}')" for i in range(n)])

    def close(self):
        import psycopg
        with psycopg.connect(DSN, autocommit=True) as con:
            con.execute(f"DROP SCHEMA {self.schema} CASCADE")


@pytest.fixture(params=[Duck, pytest.param(Pg, marks=pytest.mark.skipif(not DSN, reason="AGENTIC_OS_TEST_POSTGRES_DSN is not set"))],
                ids=["duckdb", "postgres"])
def db(request, tmp_path, monkeypatch):
    backend = request.param(tmp_path)
    if backend.name == "postgres":
        monkeypatch.setenv("MISSION_EVENT_DSN", backend.dsn)
    yield backend
    backend.close()


def runtime(store):
    reg, client = build_fleet()
    return MissionRuntime(reg, Executor(client), store=store, test_policy=DEMO_POLICY)


def filled(db, n=4):
    """A closed log: ``n`` records of mission m1, then two of m2."""
    store = db.open()
    for i in range(n):
        store.append("A", "m1", {"n": i})
    for i in range(2):
        store.append("B", "m2", {"n": i})
    assert store.check_integrity().status == "ok" and store.check_integrity().count == n + 2
    store.close()


def reopened(db):
    store = db.open()
    try:
        return prove_integrity(store)
    finally:
        store.close()


# ── missions run ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_mission_runs_and_is_restored_by_another_process_s_store(db):
    store = db.open()
    rt = runtime(store)
    m = rt.create_mission("Onboard a new customer", policy_refs=["billing:write", "support:write", "books:write", "compliance:write"],
                          template="onboarding")
    rt.run(m.id)
    state = rt.repo.state(m.id)
    assert state in (MissionState.SUCCEEDED, MissionState.WAITING_HUMAN) and any(e.type == "NodeSucceeded" for e in store.all())
    store.close()
    again = db.open()
    rt2 = runtime(again)
    assert rt2.repo.state(m.id) == state and prove_integrity(again).ok
    assert rt2.rehydrate(m.id).id == m.id
    again.close()


def test_what_is_read_back_is_what_was_hashed(db):
    """A database may give a number back in another form than it was given."""
    store = db.open()
    payload = {"z": 1, "a": [1e16, 1.0, -0.0, 5e-324, 1.7976931348623157e308, 0.1, 10 ** 30], "é": "\U0001f600 \\ \" \n", "n": None, "b": True}
    ev = store.append("A", "m1", payload)
    assert store.for_mission("m1")[0].payload == ev.payload and ev.payload["é"] == payload["é"]
    store.close()
    again = db.open()
    assert again.for_mission("m1")[0] == ev and prove_integrity(again).ok
    again.close()


def test_opening_again_changes_nothing(db):
    filled(db)
    before = db.sql("SELECT * FROM events ORDER BY seq")
    anchor = db.anchor()
    for _ in range(2):
        assert reopened(db).ok
    assert db.sql("SELECT * FROM events ORDER BY seq") == before and db.anchor() == anchor


# ── tampering, found when the log is opened again ───────────────────────────────────────────────────────────────────
TAMPER = {
    "edited": "UPDATE events SET payload = '{\"n\": 99}' WHERE seq = 2",
    "retimed": "UPDATE events SET ts = ts + 1 WHERE seq = 2",
    "relabelled_tail": "UPDATE events SET mission_id = 'other' WHERE seq IN (5, 6)",
    "relabelled_one": "UPDATE events SET mission_id = 'other' WHERE seq = 4",
    "removed_from_the_middle": "DELETE FROM events WHERE seq = 2",
    "removed_whole_mission": "DELETE FROM events WHERE mission_id = 'm2'",
    "truncated": "DELETE FROM events WHERE seq > 4",
    "emptied": "DELETE FROM events",
    "unhashed": "UPDATE events SET hash = ' ' WHERE seq = 3",
}


@pytest.mark.parametrize("how", TAMPER)
def test_a_tampered_log_is_refused(how, db):
    filled(db)
    db.sql(TAMPER[how])
    rep = reopened(db)
    assert not rep.ok and rep.status in ("chain", "truncated", "mismatch"), rep
    store = db.open()
    with pytest.raises(ReplayRefusedUnverified, match="integrity check"):
        runtime(store).rehydrate("m1")
    assert store.all() or how == "emptied"                       # reading is not refused
    store.close()


def test_reordered_records_are_found(db):
    filled(db)
    db.sql("UPDATE events SET seq = 100 WHERE seq = 1", "UPDATE events SET seq = 1 WHERE seq = 2", "UPDATE events SET seq = 2 WHERE seq = 100")
    assert not reopened(db).ok


def test_a_record_rewritten_with_a_valid_hash_of_its_own_is_found(db):
    """Re-chaining the edited mission makes the chain valid again: the anchor still knows the old head."""
    from agentic_os.mission.store import entry_hash
    filled(db)
    ts, = db.sql("SELECT ts FROM events WHERE seq = 6")[0]
    prev, = db.sql("SELECT prev FROM events WHERE seq = 6")[0]
    db.sql(f"UPDATE events SET payload = '{{\"n\": 99}}', hash = '{entry_hash(prev, 6, ts, 'B', 'm2', {'n': 99})}' WHERE seq = 6")
    assert reopened(db).status == "mismatch"


def test_records_removed_under_a_running_store_stop_it_at_once(db):
    store = db.open()
    for i in range(4):
        store.append("A", "m1", {"n": i})
    if db.name == "duckdb":
        store._con.execute("DELETE FROM events WHERE seq > 2")                # nothing else can open the file meanwhile
    else:
        db.sql("DELETE FROM events WHERE seq > 2")
    assert prove_integrity(store).status == "truncated"
    with pytest.raises(LogIntegrityError, match="nothing was written"):
        store.append("A", "m1", {"n": 9})
    store.close()


def test_damage_found_under_a_running_store_stays_found(db):
    """A record removed from the middle: the append that follows looks only at the end, and must not make the log look whole again."""
    store = db.open()
    for i in range(4):
        store.append("A", "m1", {"n": i})
    sql = "DELETE FROM events WHERE seq = 2"
    store._con.execute(sql) if db.name == "duckdb" else db.sql(sql)
    assert prove_integrity(store).status == "truncated"
    for _ in range(2):
        with pytest.raises(LogIntegrityError, match="nothing was written"):
            store.append("A", "m1", {"n": 9})
        assert not store.integrity.ok and prove_integrity(store).status == "truncated"
    assert len(db.sql("SELECT seq FROM events") if db.name == "postgres" else store._con.execute("SELECT seq FROM events").fetchall()) == 3
    store.close()
    assert not reopened(db).ok


@pytest.mark.parametrize("hash_", ["f" * 64, "valid"])
def test_a_forged_record_is_never_returned_by_a_store_that_checked_the_log(hash_, db):
    from agentic_os.mission.store import entry_hash
    if db.name == "duckdb" and hash_ == "valid":
        pytest.skip("one chained record beyond the anchor is what an interrupted DuckDB write leaves")
    store = db.open()
    for i in range(3):
        store.append("A", "m1", {"n": i})
    assert prove_integrity(store).ok
    prev = store.head("m1")
    h = entry_hash(prev, 4, 1.5, "Forged", "m1", {}) if hash_ == "valid" else hash_       # "valid": it chains, and the anchor does not know it
    cols, vals = ("seq, ts, type, mission_id, payload, prev, hash", f"4, 1.5, 'Forged', 'm1', '{{}}', '{prev}', '{h}'")
    if db.name == "duckdb":
        store._con.execute(f"INSERT INTO events ({cols}, chained) VALUES ({vals}, true)")
    else:
        db.sql(f"INSERT INTO events ({cols}) VALUES ({vals})")
    assert [e.type for e in store.for_mission("m1")] == ["A"] * 3 == [e.type for e in store.all()] and store.head("m1") == prev
    assert not prove_integrity(store).ok
    with pytest.raises(LogIntegrityError, match="nothing was written"):
        store.append("A", "m1", {})
    store.close()


# ── the anchor is never made again by accident ──────────────────────────────────────────────────────────────────────
def test_a_deleted_anchor_is_not_made_again_by_a_restart_or_a_write(db):
    filled(db)
    db.sql("DELETE FROM events WHERE seq > 4")
    db.drop_anchor()
    for _ in range(2):
        store = db.open()
        rep = prove_integrity(store)
        assert (rep.ok, rep.status) == (False, "unanchored") and "adopt-checkpoint" in rep.reason
        with pytest.raises(LogIntegrityError, match="nothing was written"):
            store.append("A", "m1", {})
        store.close()
        assert db.anchor() is None
    assert len(db.sql("SELECT seq FROM events")) == 4


def test_a_log_that_was_used_and_is_now_empty_without_its_anchor_is_not_a_new_log(db):
    filled(db)
    db.sql("DELETE FROM events")
    db.drop_anchor()
    store = db.open()
    assert not prove_integrity(store).ok
    with pytest.raises(LogIntegrityError, match="now empty"):
        store.append("A", "m1", {})
    store.close()
    assert db.anchor() is None


def test_an_anchor_made_without_the_configured_key_is_refused(db, monkeypatch):
    filled(db)
    monkeypatch.setenv("AGENTIC_OS_ANCHOR_KEY", "k" * 32)
    rep = reopened(db)
    assert (rep.ok, rep.status) == (False, "invalid") and "MAC" in rep.reason


# ── records from before the chain ───────────────────────────────────────────────────────────────────────────────────
def test_old_rows_are_readable_not_trusted_not_rewritten_and_adopted_only_on_purpose(db, capsys):
    db.old_write(3)
    before = db.sql("SELECT seq, ts, type, mission_id, payload FROM events ORDER BY seq")
    store = db.open()
    assert [e.payload for e in store.for_mission("old")] == [{"n": 0}, {"n": 1}, {"n": 2}]
    assert prove_integrity(store).status == "unanchored"
    with pytest.raises(LogIntegrityError):
        store.append("A", "m1", {})
    with pytest.raises(ReplayRefusedUnverified):
        runtime(store).rehydrate("old")
    store.close()
    db.old_write(1)                                               # opening it did not stop the old version, so going back is possible
    assert reopened(db).count == 4

    assert cli(["ledger", "adopt-checkpoint", *db.args]) == 2     # shows, changes nothing
    said = capsys.readouterr().out
    digest = said.split("SHA-256:")[1].split()[0]
    assert "Not covered by any hash: 4" in said and "No record was changed" in said and db.anchor() is None
    assert cli(["ledger", "adopt-checkpoint", *db.args, "--confirm", "0" * 64, "--by", "Ann"]) == 1
    assert cli(["ledger", "adopt-checkpoint", *db.args, "--confirm", digest]) == 1
    db.old_write(1)                                               # the log moved on since it was looked at
    assert cli(["ledger", "adopt-checkpoint", *db.args, "--confirm", digest, "--by", "Ann"]) == 1
    assert db.anchor() is None
    capsys.readouterr()
    assert cli(["ledger", "adopt-checkpoint", *db.args]) == 2
    digest = capsys.readouterr().out.split("SHA-256:")[1].split()[0]
    assert cli(["ledger", "adopt-checkpoint", *db.args, "--confirm", digest, "--by", "Ann"]) == 0
    assert cli(["ledger", "adopt-checkpoint", *db.args, "--confirm", digest, "--by", "Ann"]) == 1       # never a second time

    assert db.sql("SELECT seq, ts, type, mission_id, payload FROM events ORDER BY seq")[:3] == before
    assert {r[0] for r in db.sql("SELECT hash FROM events WHERE seq <= 5")} == {None}                    # no hash was invented for them
    store = db.open()
    assert prove_integrity(store).ok and store.all()[-1].type == "CheckpointAdopted" and store.all()[-1].payload["by"] == "Ann"
    store.append("A", "old", {"n": 5})
    store.close()
    db.sql("UPDATE events SET payload = '{\"n\": 7}' WHERE seq = 2" if db.name == "duckdb" else
           "ALTER TABLE events DROP CONSTRAINT events_row_has_no_hash_upgrade_agentic_os")
    if db.name == "postgres":
        db.sql("UPDATE events SET payload = '{\"n\": 7}' WHERE seq = 2")
    assert reopened(db).status == "mismatch"                      # from now on an edit of an adopted row is found


def test_an_older_version_cannot_add_rows_to_a_chained_log(db):
    filled(db)
    with pytest.raises(Exception, match="older agentic-os cannot write|upgrade_agentic_os"):
        db.old_write(1)
    rep = reopened(db)
    assert rep.ok and rep.count == 6


def test_rows_added_by_something_that_does_not_chain_are_found(db):
    """Someone removed what stops an older version from writing."""
    filled(db)
    db.sql("ALTER TABLE events ALTER COLUMN chained DROP DEFAULT" if db.name == "duckdb" else
           "ALTER TABLE events DROP CONSTRAINT events_row_has_no_hash_upgrade_agentic_os")
    db.old_write(1)
    assert reopened(db).status in ("chain", "mismatch")


def test_adoption_refuses_a_log_that_is_in_use_or_damaged(db, capsys):
    filled(db)
    db.drop_anchor()
    script = ("import sys, agentic_os.mission.event_backends as b; s = b.{}(sys.argv[1]); print('open', flush=True); sys.stdin.read()"
              .format("DuckDBEventStore" if db.name == "duckdb" else "PostgresEventStore"))
    service = subprocess.Popen([sys.executable, "-c", script, db.path if db.name == "duckdb" else db.dsn], cwd=ROOT, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
    assert service.stdout.readline().strip() == "open"
    assert cli(["ledger", "adopt-checkpoint", *db.args]) == 1 and "stop" in capsys.readouterr().out
    service.communicate()
    db.sql("UPDATE events SET mission_id = 'other' WHERE seq = 6")
    assert cli(["ledger", "adopt-checkpoint", *db.args]) == 1 and "seq 6" in capsys.readouterr().out


def test_adoption_takes_only_the_log_that_was_verified(db):
    db.old_write(2)
    store = db.open()
    _, _, digest = store.inspect_adoption()
    db.old_write(1) if db.name == "postgres" else store._con.execute("INSERT INTO events (seq, ts, type, mission_id, payload) VALUES (9, 1, 'Old', 'm', '{}')")
    with pytest.raises(LogIntegrityError, match="it changed"):
        store.adopt_anchor(digest, "CheckpointAdopted", {})
    assert len(store.all()) == 3 and db.anchor() is None
    _, _, digest = store.inspect_adoption()
    edit = "UPDATE events SET payload = '{\"n\": 7}' WHERE seq = 1"                  # the same number of records: only their content changed
    db.sql(edit) if db.name == "postgres" else store._con.execute(edit)
    with pytest.raises(LogIntegrityError, match="it changed"):
        store.adopt_anchor(digest, "CheckpointAdopted", {})
    store.close()
    db.old_write(1)                                               # the refused adoption did not lock the older version out either
    assert not reopened(db).ok


# ── concurrent writers ──────────────────────────────────────────────────────────────────────────────────────────────
def test_two_stores_in_one_process_append_to_one_valid_chain(db):
    stores, errors = [db.open(), db.open()], []

    def write(s, who):
        try:
            for i in range(40):
                s.append("A", "shared" if i % 2 else who, {"who": who, "i": i})
                assert s.check_integrity().ok
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=write, args=(s, f"w{i}")) for i, s in enumerate(stores)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    assert [e.seq for e in stores[0].all()] == [e.seq for e in stores[1].all()] and len(stores[0].all()) == 80
    [s.close() for s in stores]
    rep = reopened(db)
    assert (rep.status, rep.count) == ("ok", 80)


@pytest.mark.skipif(not DSN, reason="AGENTIC_OS_TEST_POSTGRES_DSN is not set")
def test_a_postgres_anchor_put_back_to_an_earlier_state_is_found(tmp_path):
    """The record and the anchor are one transaction, so records beyond the anchor are never an ordinary crash."""
    db = Pg(tmp_path)
    filled(db)
    old = db.anchor()
    store = db.open()
    store.append("A", "m1", {})
    store.close()
    db.sql(f"UPDATE events_anchor SET record = '{old}'")
    assert reopened(db).status == "mismatch"
    db.close()


@pytest.mark.skipif(not DSN, reason="AGENTIC_OS_TEST_POSTGRES_DSN is not set")
def test_postgres_processes_started_together_on_a_new_database_share_one_valid_chain(tmp_path):
    db = Pg(tmp_path)
    script = ("import sys\nfrom agentic_os.mission.event_backends import PostgresEventStore as S\ns = S(sys.argv[1])\n"
              "for i in range(50):\n    s.append('A', 'shared', {'who': sys.argv[2], 'i': i})\n    assert s.check_integrity().ok\n")
    ps = [subprocess.Popen([sys.executable, "-c", script, db.dsn, str(w)], cwd=ROOT, stderr=subprocess.PIPE, text=True) for w in range(4)]
    assert [(p.communicate()[1], p.returncode) for p in ps] == [("", 0)] * 4
    store = db.open()
    evs = store.for_mission("shared")
    assert prove_integrity(store).status == "ok" and len(evs) == 200
    for w in range(4):                                            # nobody's write was lost or reordered
        assert [e.payload["i"] for e in evs if e.payload["who"] == str(w)] == list(range(50))
    store.close()
    db.close()


# ── a process that is killed ────────────────────────────────────────────────────────────────────────────────────────
KILL = "import os, signal; os.kill(os.getpid(), getattr(signal, 'SIGKILL', signal.SIGTERM))"


def killed(db, code):
    """Run ``code`` with ``open_()`` in a process that ends by killing itself: nothing is closed or flushed."""
    cls, target = ("DuckDBEventStore", db.path) if db.name == "duckdb" else ("PostgresEventStore", db.dsn)
    script = f"import sys\nimport agentic_os.mission.event_backends as b\nopen_ = lambda: b.{cls}(sys.argv[1])\n{code}\n{KILL}\n"
    p = subprocess.run([sys.executable, "-c", script, target], cwd=ROOT, capture_output=True, text=True)
    assert p.stderr == "" and p.returncode == (-signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM), p.stderr


def usable(db, count):
    store = db.open()
    assert (prove_integrity(store).ok, len(store.all())) == (True, count)
    store.append("B", "m1", {})
    assert prove_integrity(store).status == "ok"
    store.close()
    with pytest.raises(Exception, match="older agentic-os cannot write|upgrade_agentic_os"):
        db.old_write(1)                                           # what refuses an older version survived the kill too
    assert (reopened(db).status, reopened(db).count) == ("ok", count + 1)


@pytest.mark.parametrize("records", [1, 2, 600])
def test_a_log_opens_after_its_writer_was_killed(records, db):
    killed(db, f"s = open_()\nfor i in range({records}): s.append('A', 'm1', {{'i': i}})")
    usable(db, records)


def test_a_log_opens_after_a_kill_before_the_first_record(db):
    killed(db, "s = open_()")
    store = db.open()
    store.append("A", "m1", {})
    store.close()
    assert reopened(db).status == "ok"


def test_a_log_opens_after_a_kill_between_the_record_and_the_anchor(db):
    killed(db, f"s = open_()\ns.append('A', 'm1', {{}})\ndef stop(*a):\n    {KILL}\ntype(s)._committed = stop\ns.append('A', 'm1', {{}})")
    usable(db, 2)


@pytest.mark.parametrize("when", ["the record is committed", "the anchor is written"])
def test_a_log_opens_after_its_adoption_was_killed(when, db, capsys):
    db.old_write(3)
    stop = f"def stop(*a):\n    {KILL}\ntype(s)._committed = stop\n" if when == "the record is committed" else ""
    killed(db, f"s = open_()\n{stop}_, events, d = s.inspect_adoption()\ns.adopt_anchor(d, 'CheckpointAdopted', {{'ledger_sha256': d, 'by': 'Ann'}})")
    if db.name == "duckdb" and stop:                              # the record is in the log, its anchor is not: the next run writes only that
        assert reopened(db).status == "unanchored"
        assert cli(["ledger", "adopt-checkpoint", *db.args]) == 2
        digest = capsys.readouterr().out.split("SHA-256:")[1].split()[0]
        assert cli(["ledger", "adopt-checkpoint", *db.args, "--confirm", digest, "--by", "Ann"]) == 0
    usable(db, 4)


def test_adoption_creates_nothing_in_a_database_that_is_not_an_event_log(db, capsys):
    db.sql("CREATE TABLE other (x INT)")
    assert cli(["ledger", "adopt-checkpoint", *db.args]) == 1 and "holds no event log" in capsys.readouterr().out
    assert db.sql("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()") == [("other",)]


def test_a_duckdb_anchor_that_vouches_for_too_little_is_refused(tmp_path):
    db = Duck(tmp_path)
    store = db.open()
    store.append("A", "m1", {})
    early = db.anchor()
    for _ in range(4):
        store.append("A", "m1", {})
    store.close()
    Path(db.path + ".anchor").write_text(early)
    assert reopened(db).status == "mismatch"


# ── a write that does not complete ──────────────────────────────────────────────────────────────────────────────────
def test_a_write_that_fails_half_way_leaves_the_log_as_it_was(db, monkeypatch):
    store = db.open()
    store.append("A", "m1", {"n": 0})
    real = type(store)._insert

    def half(self, *a):
        real(self, *a)
        raise RuntimeError("stopped before the commit")

    monkeypatch.setattr(type(store), "_insert", half)
    with pytest.raises(RuntimeError):
        store.append("A", "m1", {"n": 1})
    monkeypatch.undo()
    if db.name == "postgres":
        monkeypatch.setenv("MISSION_EVENT_DSN", db.dsn)
    assert len(store.all()) == 1 and store.check_integrity().status == "ok"
    store.append("A", "m1", {"n": 2})
    store.close()
    assert (reopened(db).status, reopened(db).count) == ("ok", 2)


def test_a_duckdb_anchor_that_cannot_be_moved_is_caught_up_by_the_next_write(tmp_path, monkeypatch):
    db = Duck(tmp_path)
    store = db.open()
    store.append("A", "m1", {"n": 0})
    with monkeypatch.context() as m:
        m.setattr("agentic_os.mission.integrity._files.replace_file", lambda *a: (_ for _ in ()).throw(OSError("full")))
        store.append("A", "m1", {"n": 1})                         # durable, one record ahead of its anchor
        assert prove_integrity(store).status == "lagging"
        with pytest.raises(LogIntegrityError, match="anchor cannot be written"):
            store.append("A", "m1", {"n": 2})                     # never two
    assert prove_integrity(store).status == "lagging"
    store.append("A", "m1", {"n": 3})
    assert prove_integrity(store).status == "ok" and len(store.all()) == 3
    store.close()
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".tmp")]


def test_a_duckdb_adoption_that_could_not_write_its_anchor_is_finished_by_the_next_run(tmp_path, monkeypatch, capsys):
    db = Duck(tmp_path)
    db.old_write(2)
    run = ["ledger", "adopt-checkpoint", *db.args]

    def digest():
        capsys.readouterr()
        assert cli(run) == 2
        return capsys.readouterr().out.split("SHA-256:")[1].split()[0]

    d = digest()
    with monkeypatch.context() as m:
        m.setattr("agentic_os.mission.integrity._files.replace_file", lambda *a: (_ for _ in ()).throw(OSError("full")))
        assert cli([*run, "--confirm", d, "--by", "Ann"]) == 1
    assert "something WAS changed" in capsys.readouterr().out and db.anchor() is None
    assert cli([*run, "--confirm", digest(), "--by", "Ann"]) == 0
    assert len(db.sql("SELECT seq FROM events")) == 3 and reopened(db).ok
