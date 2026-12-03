"""Log integrity is mandatory: replay, resume and dispatch happen only from a store that PROVES its log.

A store with no ``check_integrity``, a wrapper that hides it, a file log without its anchor, a failed or broken check: each is refused
with a reason, before anything is written or sent. Reading is not refused. And the log epoch marker: once a log is sealed, kernels that
predate markers cannot load it, and this one uses it only for an opener that names the epoch."""
from __future__ import annotations

import json
import os
import sys
import types

import pytest

from agentic_os.mission.demo import DEMO_POLICY, build_fleet
from agentic_os.mission.event_backends import DuckDBEventStore, PostgresEventStore
from agentic_os.mission.executor import Executor
from agentic_os.mission.integrity import IntegrityError, IntegrityReport, LogIntegrityError, LogUnverifiedError, prove_integrity
from agentic_os.mission.ownership import FencedEventStore, MissionLeases
from agentic_os.mission.runtime import MissionRuntime, ReplayError, ReplayRefusedUnverified
from agentic_os.mission.store import LOG_FORMAT, MARKER_KEY, MARKER_TYPE, EventStore, MemoryEventStore, entry_hash
from agentic_os.mission.types import MissionState

GRANTS = ["billing:write", "support:write", "books:write", "compliance:write"]


class Counting:
    """The operator client, counting every call that would leave the process."""

    def __init__(self, inner):
        self.inner, self.calls = inner, []

    def invoke(self, operator, capability, *a, **kw):
        self.calls.append(capability)
        return self.inner.invoke(operator, capability, *a, **kw)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def runtime(store, **kw):
    reg, client = build_fleet()
    counting = Counting(client)
    return MissionRuntime(reg, Executor(counting), store=store, test_policy=DEMO_POLICY, **kw), counting


def new_mission(rt):
    return rt.create_mission("Onboard a new customer", policy_refs=GRANTS, template="onboarding")


def lines(path):
    with open(path) as fh:
        return fh.read().splitlines()


def write_lines(path, ls):
    with open(path, "w") as fh:
        fh.write("\n".join(ls) + ("\n" if ls else ""))


class NoCheck:
    """The five methods of ``EventStoreProtocol`` and nothing else: also what a wrapper that forgot to forward looks like."""

    def __init__(self, inner=None):
        self._inner = inner or MemoryEventStore()

    def append(self, type, mission_id, payload):
        return self._inner.append(type, mission_id, payload)

    def subscribe(self, cb):
        self._inner.subscribe(cb)

    def for_mission(self, mission_id):
        return self._inner.for_mission(mission_id)

    def all(self):
        return self._inner.all()

    def mission_ids(self):
        return self._inner.mission_ids()


class _FakePg:
    """Just enough of a psycopg connection for PostgresEventStore, so the refusal is tested without a server."""

    def __init__(self):
        self.rows = []                                           # (seq, ts, type, mission_id, payload)

    def execute(self, sql, args=None):
        out = []
        if sql.startswith("INSERT"):
            type_, mid, body = args
            self.rows.append((len(self.rows) + 1, 1.0, type_, mid, body))
            out = [(len(self.rows), 1.0)]
        elif sql.startswith("SELECT mission_id"):
            out = [(m,) for m in dict.fromkeys(r[3] for r in self.rows) if m]
        elif sql.startswith("SELECT seq"):
            out = [r for r in self.rows if not args or r[3] == args[0]]
        return types.SimpleNamespace(fetchone=lambda: out[0], fetchall=lambda: out)

    def close(self):
        pass


def postgres_store(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=lambda dsn, **kw: _FakePg()))
    return PostgresEventStore("postgresql://unused")


# ── a store that cannot prove integrity ─────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("kind", ["nocheck", "wrapper_hiding_check", "duckdb", "postgres"])
def test_a_store_that_cannot_prove_integrity_records_and_reads_but_never_dispatches(kind, tmp_path, monkeypatch):
    store = {"nocheck": NoCheck,
             "wrapper_hiding_check": lambda: NoCheck(EventStore(str(tmp_path / "w.jsonl"))),
             "duckdb": lambda: DuckDBEventStore(str(tmp_path / "e.duckdb")),
             "postgres": lambda: postgres_store(monkeypatch)}[kind]()
    assert not hasattr(store, "check_integrity")                 # none of these claims a check it does not provide
    rt, client = runtime(store)
    m = new_mission(rt)
    before = len(store.all())
    with pytest.raises(ReplayRefusedUnverified, match=r"integrity check \(unavailable\).*cannot prove"):
        rt.run(m.id)
    assert client.calls == [] and len(store.all()) == before     # nothing sent, nothing written
    assert rt.repo.timeline(m.id) and rt.missions()[0]["id"] == m.id                     # reading still works

    rt2, client2 = runtime(store)
    with pytest.raises(ReplayError, match="cannot prove"):
        rt2.rehydrate(m.id)
    assert m.id not in rt2._missions and client2.calls == []


@pytest.mark.parametrize("backend", ["duckdb", "postgres"])
def test_the_database_backends_say_why_in_the_production_profile(backend, tmp_path, monkeypatch):
    store = DuckDBEventStore(str(tmp_path / "e.duckdb")) if backend == "duckdb" else postgres_store(monkeypatch)
    new_mission(runtime(store)[0])
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")
    reg, client = build_fleet()
    rt = MissionRuntime(reg, Executor(client), store=store, authority=types.SimpleNamespace(durable=True))
    with pytest.raises(LogUnverifiedError, match="keeps no hash chain or tail anchor"):
        rt.rehydrate(store.mission_ids()[0])


def test_a_forwarding_wrapper_is_accepted_and_still_reports_the_wrapped_log(tmp_path):
    path = str(tmp_path / "log.jsonl")
    store = FencedEventStore(EventStore(path), MissionLeases(str(tmp_path / "leases.db")))
    rt, client = runtime(store)
    m = new_mission(rt)
    rt.run(m.id)
    assert client.calls and prove_integrity(store).ok
    write_lines(path, lines(path)[:-2])
    assert prove_integrity(store).status == "truncated"


@pytest.mark.parametrize("answer", [True, None, "ok", types.SimpleNamespace(ok=True)])
def test_a_check_that_does_not_answer_with_a_report_is_not_a_proof(answer):
    class Odd(NoCheck):
        def check_integrity(self, mission_id=None):
            return answer

    rt, client = runtime(Odd())
    m = new_mission(rt)
    with pytest.raises(ReplayRefusedUnverified, match="IntegrityReport"):
        rt.run(m.id)
    assert client.calls == []


def test_a_check_that_raises_is_a_failed_check():
    class Broken(NoCheck):
        def check_integrity(self, mission_id=None):
            raise OSError("disk gone")

    rt, client = runtime(Broken())
    m = new_mission(rt)
    with pytest.raises(ReplayRefusedUnverified, match="could not run: OSError: disk gone"):
        rt.run(m.id)
    assert client.calls == []


def test_a_file_log_opened_without_its_anchor_cannot_prove_it_is_whole(tmp_path):
    rt, client = runtime(EventStore(str(tmp_path / "log.jsonl"), anchor=False))
    m = new_mission(rt)
    with pytest.raises(ReplayRefusedUnverified, match="without a tail anchor"):
        rt.run(m.id)
    assert client.calls == []


def test_an_empty_looking_store_is_not_replaced_by_a_blank_one():
    class Sized(NoCheck):
        def __len__(self):
            return 0

    store = Sized()
    assert runtime(store)[0].store is store


# ── truncated, deleted and tampered logs ────────────────────────────────────────────────────────────────────────────
def parked(tmp_path, **kw):
    path = str(tmp_path / "log.jsonl")
    rt, client = runtime(EventStore(path, **kw))
    m = new_mission(rt)
    rt.run(m.id)
    assert m.state is MissionState.WAITING_HUMAN
    return path, rt, client, m


def test_a_truncated_log_is_not_replayed(tmp_path):
    path, _, _, m = parked(tmp_path)
    write_lines(path, lines(path)[:-3])
    rt2, client = runtime(EventStore(path, strict=False))
    with pytest.raises(ReplayRefusedUnverified, match="truncated"):
        rt2.rehydrate(m.id)
    assert m.id not in rt2._missions and client.calls == []


def test_a_log_truncated_under_a_running_runtime_stops_approval_and_dispatch(tmp_path):
    path, rt, client, m = parked(tmp_path)
    node = rt.repo.pending_human(m.id)["node_id"]
    write_lines(path, lines(path)[:-1])
    sent = list(client.calls)
    for act in (lambda: rt.approve(m.id, node, "approve", actor="a"), lambda: rt.run(m.id)):
        with pytest.raises(ReplayRefusedUnverified, match="truncated"):
            act()
    assert client.calls == sent


def test_a_log_deleted_under_a_running_runtime_is_not_empty_it_is_refused(tmp_path):
    path, rt, client, m = parked(tmp_path)
    os.unlink(path)
    sent = list(client.calls)
    with pytest.raises(ReplayRefusedUnverified, match="gone"):
        rt.run(m.id)
    assert client.calls == sent


def test_an_anchor_removed_under_a_running_runtime_is_refused(tmp_path):
    path, rt, client, m = parked(tmp_path)
    os.unlink(path + ".anchor")
    with pytest.raises(ReplayRefusedUnverified, match="anchor has disappeared"):
        rt.run(m.id)


def test_a_tampered_chain_is_not_replayed(tmp_path):
    path, _, _, m = parked(tmp_path)
    ls = lines(path)
    d = json.loads(ls[0])
    d["payload"]["goal"] = "something else"                     # the stored hash is left as it was
    ls[0] = json.dumps(d)
    write_lines(path, ls)
    rt2, client = runtime(EventStore(path))
    with pytest.raises(ReplayRefusedUnverified, match=r"\(chain\).*modified"):
        rt2.rehydrate(m.id)
    assert client.calls == []


def test_restart_on_a_failed_check_quarantines_as_before_and_a_log_that_refuses_writes_does_not_stop_the_boot(tmp_path):
    from agentic_os.mission.service import rehydrate_in_flight

    class Failing(NoCheck):
        def check_integrity(self, mission_id=None):
            return IntegrityReport(False, "mismatch", "rewritten")

        refuse_writes = False

        def append(self, type, mission_id, payload):
            if self.refuse_writes:
                raise LogIntegrityError("nothing was written")
            return super().append(type, mission_id, payload)

    store = Failing()
    m = new_mission(runtime(store)[0])
    store.refuse_writes = True
    rt, client = runtime(store)
    assert rehydrate_in_flight(rt) == [] and client.calls == []
    assert m.id in rt.quarantined and "mismatch" in rt.quarantined[m.id] and m.id not in rt.unverified


def test_a_mission_the_log_does_not_hold_is_a_readable_refusal(tmp_path):
    rt, _ = runtime(EventStore(str(tmp_path / "log.jsonl")))
    with pytest.raises(ReplayError, match="no MissionCreated record"):
        rt.rehydrate("mission_unknown")


def test_a_failure_in_the_middle_of_a_run_stops_the_next_dispatch(tmp_path):
    """The check is made again before each dispatch, not only when the run starts."""
    class Turns(NoCheck):
        good = True

        def check_integrity(self, mission_id=None):
            return IntegrityReport(self.good, "ok" if self.good else "mismatch", "" if self.good else "rewritten")

    store = Turns()
    rt, client = runtime(store)
    m = new_mission(rt)
    store.subscribe(lambda e: setattr(store, "good", False) if e.type == "NodeSucceeded" else None)
    with pytest.raises(ReplayRefusedUnverified, match="mismatch"):
        rt.run(m.id)
    assert len(client.calls) == 1 and sum(e.type == "NodeDispatched" for e in store.all()) == 1


# ── restart, API and the other things that act on a log ─────────────────────────────────────────────────────────────
def test_restart_keeps_an_unverifiable_mission_listed_with_the_reason_and_writes_nothing(tmp_path):
    from agentic_os.mission.service import RehydrateFailed, rehydrate_in_flight

    store = DuckDBEventStore(str(tmp_path / "e.duckdb"))
    m = new_mission(runtime(store)[0])
    rt, client = runtime(store)
    before = len(store.all())
    assert rehydrate_in_flight(rt) == []
    assert len(store.all()) == before and client.calls == []
    row = next(r for r in rt.missions() if r["id"] == m.id)
    assert "keeps no hash chain" in row["unavailable"] and m.id in rt.unverified
    with pytest.raises(RehydrateFailed, match="cannot prove"):
        rehydrate_in_flight(rt, strict=True)


def test_the_mission_api_answers_a_refusal_with_409_and_the_reason(tmp_path):
    import fastapi
    from fastapi.testclient import TestClient

    from agentic_os.mission.service import install_integrity_handler

    app = fastapi.FastAPI()
    install_integrity_handler(app)
    rt, _ = runtime(NoCheck())
    m = new_mission(rt)

    @app.post("/run")
    def run():
        rt.run(m.id)

    res = TestClient(app).post("/run")
    assert res.status_code == 409 and "cannot prove" in res.json()["detail"]


def test_installs_and_uninstall_do_not_act_on_an_unverifiable_log():
    from agentic_os.mission.governed_install import execute_install
    from agentic_os.mission.pair_install import execute_pair_install
    from agentic_os.mission.uninstall import uninstall

    touched = []
    toucher = types.SimpleNamespace(teardown=touched.append, uninstall=lambda: touched.append("pair"))
    store = NoCheck()
    store.append("InstallCompleted", "i1", {"modules": ["crm"]})
    with pytest.raises(LogUnverifiedError, match="cannot prove"):
        execute_install(store, "i1", None, deployer=toucher)
    with pytest.raises(LogUnverifiedError, match="cannot prove"):
        execute_pair_install(store, "i1", None, runner=toucher)
    with pytest.raises(LogUnverifiedError, match="cannot prove"):
        uninstall(store, deployer=toucher, confirmed=True)
    assert touched == [] and len(store.all()) == 1
    # a list the caller supplies is the caller's decision, not a replay of the log
    assert uninstall(store, deployer=toucher, modules=["billing"], confirmed=True).torn_down == ("billing",)


def test_the_goal_loop_does_not_drive_from_an_unverifiable_loop_log():
    from agentic_os.mission.goal_loop import GoalLoop, LoopSpec

    started = []
    driver = types.SimpleNamespace(start=lambda ctx: started.append(ctx))
    loop = GoalLoop(runtime(MemoryEventStore())[0], driver, store=NoCheck())
    loop_id = loop.start(LoopSpec(goal="keep it running"))
    with pytest.raises(LogUnverifiedError, match="driving the loop refused"):
        loop.run(loop_id)
    assert loop.tick() == {loop_id: "refused_unverified_log"} and started == []


# ── the log epoch marker ────────────────────────────────────────────────────────────────────────────────────────────
EPOCH = "migrated/1"


def sealed(tmp_path):
    path, _, _, m = parked(tmp_path)
    EventStore(path).seal_epoch(EPOCH)
    return path, m


def test_the_marker_line_has_none_of_the_fields_an_older_reader_requires(tmp_path):
    path, _ = sealed(tmp_path)
    d = json.loads(lines(path)[-1])
    assert d[MARKER_KEY] == {"format": LOG_FORMAT, "epoch": EPOCH} and d["hash"]
    assert not {"type", "mission_id", "payload"} & set(d)      # an earlier kernel's loader indexes all three and fails


def test_a_sealed_log_is_used_only_by_an_opener_that_names_the_epoch(tmp_path):
    path, m = sealed(tmp_path)
    with pytest.raises(LogIntegrityError, match="did not name it"):
        EventStore(path)
    with pytest.raises(LogIntegrityError, match="expects log epoch 'other'"):
        EventStore(path, expected_epoch="other")

    reader = EventStore(path, strict=False)                      # reading is possible, nothing else
    assert reader.log_epoch == EPOCH and reader.for_mission(m.id)
    with pytest.raises(LogIntegrityError, match="nothing was written"):
        reader.append("Tick", m.id, {})
    with pytest.raises(ReplayRefusedUnverified, match="did not name it"):
        runtime(reader)[0].rehydrate(m.id)

    store = EventStore(path, expected_epoch=EPOCH)
    assert store.log_format == LOG_FORMAT and store.check_integrity().ok
    rt, _ = runtime(store)
    assert rt.rehydrate(m.id).id == m.id
    store.append("Tick", m.id, {})
    assert EventStore(path, expected_epoch=EPOCH).check_integrity().ok


def test_an_older_copy_without_the_marker_is_refused_by_an_opener_that_expects_it(tmp_path):
    path, _, _, _ = parked(tmp_path)
    with pytest.raises(LogIntegrityError, match="carries no epoch marker"):
        EventStore(path, expected_epoch=EPOCH)
    with pytest.raises(LogIntegrityError, match="carries no epoch marker"):
        EventStore(str(tmp_path / "absent.jsonl"), expected_epoch=EPOCH)


def test_a_writer_already_running_when_the_log_is_sealed_is_stopped(tmp_path):
    path, rt, client, m = parked(tmp_path)
    EventStore(path).seal_epoch(EPOCH)
    size = os.path.getsize(path)
    with pytest.raises(LogIntegrityError, match="after this store opened it"):
        rt.store.append("Tick", m.id, {})
    with pytest.raises(ReplayRefusedUnverified, match="after this store opened it"):
        rt.run(m.id)
    assert os.path.getsize(path) == size


@pytest.mark.parametrize("record", [
    {"seq": 2, "ts": 1.0, "type": "NodeDispatched", "mission_id": "m", "payload": {}},                       # no hash, stale number
    {"seq": 999, "ts": 1.0, "type": "NodeDispatched", "mission_id": "m", "payload": {}},                     # no hash
    {"seq": 2, "ts": 1.0, "type": "NodeDispatched", "mission_id": "m", "payload": {}, "prev": "", "hash": "x"},   # stale number
])
def test_a_record_from_a_writer_that_never_saw_the_marker_is_refused(tmp_path, record):
    """A kernel from before inter-process locking does not re-read the log, so a process of it that was already running can still
    append. Nothing can stop that write from here; it is detected, and the log is not used."""
    path, m = sealed(tmp_path)
    with open(path, "a") as fh:
        fh.write(json.dumps(record) + "\n")
    with pytest.raises(LogIntegrityError, match="never saw the marker"):
        EventStore(path, expected_epoch=EPOCH)
    s = EventStore(path, strict=False, expected_epoch=EPOCH)
    assert not s.check_integrity().ok


def test_a_sealed_log_needs_its_anchor(tmp_path):
    path, _ = sealed(tmp_path)
    with pytest.raises(LogIntegrityError, match="not usable without its anchor"):
        EventStore(path, expected_epoch=EPOCH, anchor=False)
    os.unlink(path + ".anchor")
    with pytest.raises(LogIntegrityError, match="not usable without its anchor"):
        EventStore(path, expected_epoch=EPOCH)


def test_cutting_the_marker_off_is_detected(tmp_path):
    path, _ = sealed(tmp_path)
    write_lines(path, lines(path)[:-1])
    with pytest.raises(LogIntegrityError, match="truncated"):
        EventStore(path)


def test_an_edited_marker_and_a_later_format_are_refused_and_reanchor_does_not_override(tmp_path):
    path, _ = sealed(tmp_path)
    ls = lines(path)
    d = json.loads(ls[-1])
    d[MARKER_KEY]["epoch"] = "edited"                           # hash left as it was
    write_lines(path, ls[:-1] + [json.dumps(d)])
    with pytest.raises(LogIntegrityError, match="was modified"):
        EventStore(path, expected_epoch="edited")

    d[MARKER_KEY] = {"format": LOG_FORMAT + 1, "epoch": EPOCH}
    d["hash"] = entry_hash(d["prev"], d["seq"], d["ts"], MARKER_TYPE, "", d[MARKER_KEY])
    write_lines(path, ls[:-1] + [json.dumps(d)])
    os.unlink(path + ".anchor")
    s = EventStore(path, strict=False, expected_epoch=EPOCH)
    assert "does not know" in s.integrity.reason
    s.reanchor()
    assert not s.integrity.ok and not s.check_integrity().ok
    with pytest.raises(LogIntegrityError, match="does not know"):
        s.append("Tick", "m", {})


def test_only_seal_epoch_writes_a_marker_and_only_on_a_verified_log(tmp_path):
    path = str(tmp_path / "log.jsonl")
    store = EventStore(path)
    with pytest.raises(ValueError):
        store.append(MARKER_TYPE, "", {"format": 2, "epoch": "x"})
    with pytest.raises(ValueError):
        store.seal_epoch(" ")
    with pytest.raises(IntegrityError, match="only a file log"):
        EventStore().seal_epoch(EPOCH)                          # in memory: nothing to seal
    EventStore(str(tmp_path / "old.jsonl"), anchor=False).append("Tick", "m", {})
    with pytest.raises(LogIntegrityError, match="reanchor"):     # records but no anchor: not accepted silently
        EventStore(str(tmp_path / "old.jsonl")).seal_epoch(EPOCH)
    store.seal_epoch(EPOCH)                                      # a new, empty log can be sealed straight away
    store.append("Tick", "m", {})
    assert EventStore(path, expected_epoch=EPOCH).mission_ids() == ["m"]
