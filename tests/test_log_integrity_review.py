"""Regression tests taken from the independent review of the mandatory-integrity change (one test per repro; each fails without its fix).

F-1  a file log that holds records and has no anchor is never proven, by any opener, across restarts, and no anchor is made over it
F-2  the proof covers the whole log: relabelling the mission id of trailing records is caught
F-3  AOS-DD changes nothing of its own before the check
F-4  the adoption command is atomic or says what changed, a retry appends nothing twice, it refuses while a service runs
F-5  lost first anchors cannot wedge a log
F-6  a refused decision does not consume the approval
F-7  a ledger cut back and de-anchored is not healed by a proposal
F-8  the first-write thread race
F-9  the epoch boundary comes before an anchor
F-10 a decision is not recorded on a store that cannot prove its log"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from agentic_os import approval_stores
from agentic_os.governed_writes.service import WriteError
from agentic_os.mission.event_backends import build_event_store, open_event_store
from agentic_os.mission.integrity import AdoptionIncomplete, AnchorFile, LogIntegrityError, Presence, prove_integrity, running_services
from agentic_os.mission.ownership import FencedEventStore, MissionLeases
from agentic_os.mission.runtime import ReplayRefusedUnverified
from agentic_os.mission.store import EventStore, MemoryEventStore, entry_hash
from tests.test_governed_writes import World
from tests.test_ledger_checkpoint import command, governed, legacy, stop, stopped_legacy, world  # noqa: F401 - fixtures
from tests.test_log_integrity_mandatory import NoCheck, lines, new_mission, parked, runtime, write_lines

SIDE_EFFECTS = 3                                   # the onboarding mission sends three before it waits for a person


def sent(client) -> list:
    return list(client.calls)


# ── F-1: no anchor, no proof, for every opener, across a restart ──────────────────────────────────────────────────────
def _redacting(path):
    from agentic_os.integrations.aosdd.redact import Redactor
    from agentic_os.integrations.aosdd.services import RedactingEventStore
    return RedactingEventStore(path, Redactor())


OPENERS = {
    "EventStore": lambda p: EventStore(p),
    "build_event_store (control plane, pilot)": lambda p: build_event_store(p),
    "open_event_store(jsonl)": lambda p: open_event_store("jsonl", path=p),
    "AOS-DD RedactingEventStore": _redacting,
    "wrapped by FencedEventStore": lambda p: FencedEventStore(EventStore(p), MissionLeases(p + ".leases")),
}


@pytest.fixture
def cut_and_deanchored(tmp_path):
    """The reviewer's sequence: three side effects sent, the log cut back before the first of them, the anchor deleted."""
    path, rt, client, m = parked(tmp_path)
    assert len(sent(client)) == SIDE_EFFECTS
    ls = lines(path)
    first = next(i for i, x in enumerate(ls) if json.loads(x)["type"] == "NodeDispatched")
    write_lines(path, ls[:first])
    os.unlink(path + ".anchor")
    return path, m.id, (Path(path).read_bytes())


@pytest.mark.parametrize("opener", list(OPENERS))
def test_a_cut_log_without_its_anchor_is_not_replayed_dispatched_or_anchored_by_any_opener(cut_and_deanchored, opener):
    path, mid, before = cut_and_deanchored
    store = OPENERS[opener](path)                                         # a restart: a new process, a new store
    proof = prove_integrity(store, mid)
    assert not proof.ok and proof.status == "unanchored" and "adopt-checkpoint" in proof.reason, proof
    rt, client = runtime(store)
    with pytest.raises(ReplayRefusedUnverified, match="no anchor"):
        rt.rehydrate(mid)
    with pytest.raises(LogIntegrityError, match="no anchor"):
        store.append("Tick", mid, {})
    assert sent(client) == [] and Path(path).read_bytes() == before and not os.path.exists(path + ".anchor")
    assert EventStore(path).check_integrity().status == "unanchored"      # and still after yet another restart


def test_the_jsonl_backend_of_the_production_assembler_refuses_the_same_log(cut_and_deanchored, monkeypatch):
    from agentic_os.mission.production import build_production_runtime
    path, _, before = cut_and_deanchored
    monkeypatch.setenv("MISSION_EVENT_BACKEND", "jsonl")
    monkeypatch.setenv("MISSION_EVENT_PATH", path)
    with pytest.raises(RuntimeError, match="no anchor.*adopt-checkpoint"):
        build_production_runtime({})
    assert Path(path).read_bytes() == before and not os.path.exists(path + ".anchor")


def test_the_service_boot_lists_a_mission_it_cannot_prove_with_the_reason_and_writes_nothing(cut_and_deanchored):
    from agentic_os.mission.service import rehydrate_in_flight
    path, mid, before = cut_and_deanchored
    rt, client = runtime(EventStore(path))
    assert rehydrate_in_flight(rt) == []
    row = next(r for r in rt.missions() if r["id"] == mid)
    assert "no anchor" in row["unavailable"] and mid in rt.unverified
    assert Path(path).read_bytes() == before and client.calls == []


@pytest.mark.parametrize("pre_anchor", ["hashed", "unhashed"])
def test_a_log_from_a_build_that_kept_no_anchor_is_adopted_only_by_the_explicit_command(tmp_path, pre_anchor, capsys):
    """v0.4.34 wrote a chain and no anchor; older builds not even a chain."""
    path = tmp_path / "events.jsonl"
    records, heads = [], {}
    for i in range(1, 4):
        r = {"seq": i, "ts": float(i), "type": "Tick", "mission_id": "m", "payload": {"i": i}}
        if pre_anchor == "hashed":
            r["prev"] = heads.get("m", "")
            r["hash"] = entry_hash(r["prev"], i, r["ts"], "Tick", "m", r["payload"])
            heads["m"] = r["hash"]
        records.append(r)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    store = EventStore(str(path))
    assert not store.check_integrity().ok
    with pytest.raises(LogIntegrityError):
        store.append("Tick", "m", {})
    store.close()                                                          # stuck, it announces itself: the service has to stop first
    assert approval_stores.run_adoption(types.SimpleNamespace(writes_dir=None, log=str(path), confirm="", by="")) == 2
    shown = capsys.readouterr().out
    digest = approval_stores.inspect_log_adoption(str(path)).sha256
    assert digest in shown and ("Not covered by any hash: 3" in shown) is (pre_anchor == "unhashed")
    assert not os.path.exists(str(path) + ".anchor")
    done = approval_stores.adopt_log(str(path), confirm=digest, by="Alex")
    assert done.adopted and done.appended and not done.refused
    again = EventStore(str(path))
    assert again.check_integrity().ok
    again.append("Tick", "m", {})
    assert [json.loads(x)["type"] for x in lines(str(path))][-2:] == [approval_stores.ADOPTED, "Tick"]


# a crash or a full disk at any step leaves a log that opens, or a log that says exactly why not ────────────────────
class Crash(BaseException):
    """A process death: nothing after it runs."""


@pytest.mark.parametrize("at", [1, 2, 3, 5])
@pytest.mark.parametrize("step", ["before_anchor", "during_anchor_temp", "after_anchor_replace"])
def test_a_single_crash_at_any_step_of_any_write_is_recovered_without_help(tmp_path, monkeypatch, at, step):
    path = str(tmp_path / "log.jsonl")
    s = EventStore(path)
    for i in range(at - 1):
        s.append("Tick", "m", {"i": i})
    real_write, real_commit = AnchorFile.write, AnchorFile.commit
    if step == "before_anchor":
        monkeypatch.setattr(EventStore, "_write_anchor", lambda self: (_ for _ in ()).throw(Crash()))
    elif step == "during_anchor_temp":
        monkeypatch.setattr(AnchorFile, "commit", lambda self, tmp, fsync: (_ for _ in ()).throw(Crash()))
    else:
        def after(self, tmp, fsync):
            real_commit(self, tmp, fsync=fsync)
            raise Crash()
        monkeypatch.setattr(AnchorFile, "commit", after)
    with pytest.raises(Crash):
        s.append("Tick", "m", {"i": at})
    monkeypatch.undo()
    again = EventStore(path)                                          # restart
    assert again.check_integrity().ok, again.check_integrity()
    again.append("Tick", "m", {"i": "after"})
    assert EventStore(path).check_integrity().ok and len(EventStore(path).all()) >= at


def test_a_torn_last_record_is_recovered(tmp_path):
    path = str(tmp_path / "log.jsonl")
    s = EventStore(path)
    s.append("Tick", "m", {})
    with open(path, "ab") as fh:
        fh.write(b'{"seq": 2, "ts"')
    again = EventStore(path)
    assert again.check_integrity().ok
    again.append("Tick", "m", {})
    assert len(EventStore(path).all()) == 2


def test_a_disk_that_cannot_take_the_anchor_never_leaves_a_log_more_than_one_record_ahead(tmp_path, monkeypatch):
    """Two failed anchor writes at the start of a new log used to leave two records and no anchor for good."""
    def full(self, *a, **k):
        raise OSError(28, "No space left on device")
    path = str(tmp_path / "log.jsonl")
    s = EventStore(path)
    real = AnchorFile.write
    monkeypatch.setattr(AnchorFile, "prepare", full)
    monkeypatch.setattr(AnchorFile, "write", full)
    for _ in range(2):                                                # the empty anchor cannot be made: no record is written
        with pytest.raises(LogIntegrityError, match="checkpoint cannot be written"):
            s.append("Tick", "m", {})
    assert not os.path.exists(path) or Path(path).read_bytes() == b""
    monkeypatch.undo()
    s.append("Tick", "m", {})                                         # space is back
    monkeypatch.setattr(AnchorFile, "prepare", full)
    monkeypatch.setattr(AnchorFile, "write", full)
    s.append("Tick", "m", {})                                         # one record may be ahead of an anchor that cannot be written ...
    with pytest.raises(LogIntegrityError, match="checkpoint cannot be written"):
        s.append("Tick", "m", {})                                     # ... and the next is refused, not written
    monkeypatch.undo()
    assert len(EventStore(path).all()) == 2 and EventStore(path).check_integrity().status == "lagging"
    s.append("Tick", "m", {})
    assert EventStore(path).check_integrity().status == "ok" and len(EventStore(path).all()) == 3


# ── F-2: the whole log is proven ─────────────────────────────────────────────────────────────────────────────────────
def relabelled(path, mid, from_type="NodeDispatched"):
    recs = [json.loads(x) for x in lines(path)]
    first = next(i for i, r in enumerate(recs) if r["type"] == from_type)
    for r in recs[first:]:
        if r["mission_id"] == mid:
            r["mission_id"] = "mission_elsewhere"                     # nothing else: seq, payload, prev, hash and the anchor stay
    write_lines(path, [json.dumps(r) for r in recs])


def test_relabelling_the_mission_id_of_trailing_records_is_caught_and_nothing_is_sent_again(tmp_path):
    path, rt, client, m = parked(tmp_path)
    assert len(sent(client)) == SIDE_EFFECTS
    relabelled(path, m.id)
    anchored = EventStore(path)
    rep = anchored.check_integrity(m.id)                              # asked about the mission: the answer is about the log
    assert not rep.ok and rep.status == "chain" and anchored.check_anchor().ok, "the anchor alone cannot see it"
    assert anchored.check_integrity().status == "chain"
    rt2, client2 = runtime(anchored)
    with pytest.raises(ReplayRefusedUnverified, match="chain"):
        rt2.rehydrate(m.id)
    assert client2.calls == []


def test_a_relabelled_install_is_not_executed(tmp_path):
    from agentic_os.mission.governed_install import execute_install, request_install
    from tests.test_governed_install import _plan, _stub, _ok_fetch
    path = str(tmp_path / "ledger.jsonl")
    s = EventStore(path)
    plan = _plan("do alpha")
    req = request_install(s, plan)
    s.append("Tick", "other", {})
    recs = [json.loads(x) for x in lines(path)]
    recs[-2]["mission_id"] = "install_elsewhere"                      # the install's last record, relabelled
    write_lines(path, [json.dumps(r) for r in recs])
    with pytest.raises(LogIntegrityError, match="chain"):
        execute_install(EventStore(path), req.install_id, plan, deployer=_stub(), fetch=_ok_fetch, has_credential=lambda n: True)


def test_the_incremental_proof_equals_a_full_recomputation(tmp_path):
    path = str(tmp_path / "log.jsonl")
    s = EventStore(path)
    for i in range(300):
        s.append("Tick", f"m{i % 7}", {"i": i})
        if i % 50 == 0:
            assert s.check_integrity().ok and s.verify().ok
    recs = [json.loads(x) for x in lines(path)]
    recs[120]["payload"] = {"i": "edited"}
    write_lines(path, [json.dumps(r) for r in recs])
    reopened = EventStore(path)
    assert reopened.verify().ok is False and reopened.check_integrity().status == "chain"
    mem = MemoryEventStore()
    mem.append("A", "m1", {})
    mem._events[0].payload["x"] = 1                                   # edited in memory before it was ever looked at
    assert mem.check_integrity().status == "chain"


# ── F-3: AOS-DD proves the log before it changes anything ────────────────────────────────────────────────────────────
def test_aosdd_changes_no_operation_and_writes_nothing_when_the_log_cannot_be_proven(tmp_path):
    sys.path.insert(0, os.path.join(os.path.dirname(__file__)))
    from test_aosdd_redispatch_guard import APP, WHY, Env, observed, parked as parked_step, posts   # noqa: PLC0415
    from test_aosdd_runtime import ADM   # noqa: PLC0415
    env = Env(tmp_path)
    r, mid = parked_step(env, "P1")
    op = r.plan(mid)["steps"][0]["op_id"]
    observed(env, r, mid)
    before_state, n, events = r.svc.oplog.get(op)["state"], posts(env, "erpnext"), len(r.svc.store.all())
    os.remove(r.svc.store._path + ".anchor")                          # under the running Runner
    for act in (lambda: r.redispatch(mid, "S1", WHY, principal=APP),
                lambda: r.reconcile(mid, "S1", principal=ADM, reason=WHY),
                lambda: r.accept_uncertain(mid, "S1", WHY, principal=APP),
                lambda: r.resume(mid, principal=ADM, reason=WHY),
                lambda: r.compensate(mid, WHY, principal=ADM)):
        with pytest.raises(Exception, match="anchor|integrity|cannot be proven"):
            act()
        assert r.svc.oplog.get(op)["state"] == before_state, "the operation ledger was changed before the refusal"
        assert posts(env, "erpnext") == n and len(r.svc.store.all()) == events, "something was written or sent"


# ── F-4: adoption is atomic, truthful, repeatable and refuses while a service runs ─────────────────────────────────────
def test_adoption_that_cannot_prepare_its_checkpoint_changes_nothing_and_says_so(stopped_legacy, capsys, monkeypatch):
    world, _ = stopped_legacy
    folder = world.tmp / "writes"
    digest = approval_stores.inspect_adoption(os.environ).sha256
    before = (folder / "events.jsonl").read_bytes()
    monkeypatch.setattr(AnchorFile, "prepare", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    assert command("--confirm", digest, "--by", "Alex") == 1
    out = capsys.readouterr().out
    assert "Nothing was changed" in out and "checkpoint cannot be written" in out
    assert (folder / "events.jsonl").read_bytes() == before and not (folder / "events.jsonl.anchor").exists()


def test_adoption_whose_checkpoint_fails_after_the_record_says_what_changed_and_a_retry_appends_nothing(stopped_legacy, capsys, monkeypatch):
    world, waiting = stopped_legacy
    folder = world.tmp / "writes"
    digest = approval_stores.inspect_adoption(os.environ).sha256
    before = (folder / "events.jsonl").read_bytes()
    real = AnchorFile.commit

    def cannot_replace(self, tmp, fsync):                         # what a failing replace does: the prepared file is discarded, the error rises
        self.discard(tmp)
        raise OSError(5, "I/O error")
    monkeypatch.setattr(AnchorFile, "commit", cannot_replace)
    assert command("--confirm", digest, "--by", "Alex") == 1
    out = capsys.readouterr().out
    assert "something WAS changed" in out and "Nothing was changed" not in out and "run the command again" in out
    assert not list(folder.glob("events.jsonl.anchor.*.tmp")), "the prepared file is not left behind"
    recorded = (folder / "events.jsonl").read_bytes()
    assert recorded.startswith(before) and recorded.count(b'"CheckpointAdopted"') == 1 and not (folder / "events.jsonl.anchor").exists()

    monkeypatch.setattr(AnchorFile, "commit", real)
    shown = approval_stores.inspect_adoption(os.environ)
    assert shown.finishing and shown.earlier_by == "Alex" and not shown.refused
    assert command() == 2 and "writes the checkpoint and appends nothing" in capsys.readouterr().out
    assert command("--confirm", shown.sha256, "--by", "Alex") == 0
    assert "no new record" in capsys.readouterr().out
    final = (folder / "events.jsonl").read_bytes()
    assert final == recorded and final.count(b'"CheckpointAdopted"') == 1, "the retry appended nothing"
    assert EventStore(str(folder / "events.jsonl")).check_integrity().ok


def test_adoption_refuses_while_a_service_announces_the_log_and_not_after(tmp_path, capsys):
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps({"seq": 1, "ts": 1.0, "type": "Tick", "mission_id": "m", "payload": {}}) + "\n")
    assert running_services(str(path)) == 0
    presence = Presence(str(path))
    assert running_services(str(path)) == 1
    assert approval_stores.run_adoption(types.SimpleNamespace(writes_dir=None, log=str(path), confirm="", by="")) == 1
    assert "stop the service first" in capsys.readouterr().out
    presence.release()
    assert running_services(str(path)) == 0
    assert approval_stores.run_adoption(types.SimpleNamespace(writes_dir=None, log=str(path), confirm="", by="")) == 2


def test_a_store_stuck_on_a_missing_anchor_announces_itself(tmp_path):
    path = str(tmp_path / "events.jsonl")
    s = EventStore(path)
    s.append("Tick", "m", {})
    s.append("Tick", "m", {})
    os.unlink(path + ".anchor")
    stuck = EventStore(path)
    assert running_services(path) == 1
    stuck.close()
    assert running_services(path) == 0


def test_an_ended_process_leaves_no_phantom_service(tmp_path):
    import subprocess
    path = str(tmp_path / "events.jsonl")
    code = ("import sys; from agentic_os.mission.integrity import Presence; Presence(sys.argv[1]); print('held', flush=True)")
    subprocess.run([sys.executable, "-c", code, path], check=True, capture_output=True, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)})
    assert running_services(path) == 0


# ── F-6 / F-7: the governed-writes ledger ────────────────────────────────────────────────────────────────────────────
def test_a_decision_refused_by_the_running_service_leaves_the_request_waiting(tmp_path, governed):
    w = World(tmp_path)
    rid = w.ask()["request_id"]
    led, aside = w.dir / "events.jsonl", w.dir / "events.aside"
    os.rename(led, aside)
    with pytest.raises(WriteError):
        w.ask(key="key-00000002")
    os.rename(aside, led)                                             # put back: the file now passes the disk check ...
    assert w.writes.records_problem(verify_ledger=True) == ""
    with pytest.raises(WriteError) as refused:                        # ... but this running service refuses its own ledger
        w.approve(rid)
    assert refused.value.code == "unavailable" and "start it again" in refused.value.detail
    row = w.writes._row(rid)
    assert (row["state"], row["approver"]) == ("pending", None) and w.apps.posts == []
    assert w.start().get(rid, tenant="acme")["state"] == "pending"    # a restart decides it


def test_a_ledger_cut_to_one_record_and_deanchored_is_not_healed_by_a_proposal(tmp_path, governed):
    w = World(tmp_path)
    rid = w.ask()["request_id"]
    led = w.dir / "events.jsonl"
    led.write_text(led.read_text().splitlines()[0] + "\n")
    (w.dir / "events.jsonl.anchor").unlink()
    cut = led.read_bytes()
    w.writes = w.start()                                              # a restart
    with pytest.raises(WriteError) as refused:
        w.ask(key="key-00000002")
    assert refused.value.code == "unavailable" and led.read_bytes() == cut and not (w.dir / "events.jsonl.anchor").exists()
    with pytest.raises(WriteError):
        w.approve(rid)
    assert w.apps.posts == []


# ── F-8: the first write, two threads ──────────────────────────────────────────────────────────────────────────────────
def test_a_check_racing_the_first_record_and_its_anchor_is_not_a_disappeared_anchor(tmp_path, monkeypatch):
    s = EventStore(str(tmp_path / "log.jsonl"))
    real = AnchorFile.read

    def slow(self):
        out = real(self)
        if threading.current_thread().name == "checker":
            time.sleep(0.3)
        return out
    monkeypatch.setattr(AnchorFile, "read", slow)
    out = []
    t = threading.Thread(target=lambda: out.append(prove_integrity(s)), name="checker")
    t.start()
    time.sleep(0.05)
    s.append("T", "m", {})
    t.join()
    assert out[0].ok or "disappeared" not in out[0].reason, out[0]
    monkeypatch.undo()
    assert prove_integrity(s).ok


# ── F-9: the epoch rules come before an anchor ───────────────────────────────────────────────────────────────────────
def test_an_opener_that_does_not_name_the_epoch_cannot_anchor_a_truncated_sealed_log(tmp_path):
    path = str(tmp_path / "log.jsonl")
    s = EventStore(path)
    s.append("Tick", "m", {})
    s.append("Tick", "m", {})
    s.seal_epoch("E1")
    s.append("Tick", "m", {})
    write_lines(path, lines(path)[:2])                                # cut: the marker and the last record are gone
    os.unlink(path + ".anchor")
    naming = EventStore(path, strict=False, expected_epoch="E1")
    assert not naming.check_integrity().ok
    plain = EventStore(path, strict=False)                            # an unsealed log to a non-naming opener: it cannot tell
    assert not plain.check_integrity().ok                             # (two records, no anchor)
    sealed_ok = tmp_path / "ok.jsonl"
    t = EventStore(str(sealed_ok))
    t.append("Tick", "m", {})
    t.seal_epoch("E1")
    os.unlink(str(sealed_ok) + ".anchor")
    with pytest.raises(LogIntegrityError, match="no anchor was written"):
        EventStore(str(sealed_ok), strict=False).reanchor()           # sealed, not named: refused BEFORE an anchor is written
    assert not os.path.exists(str(sealed_ok) + ".anchor")


# ── F-10: a decision is not recorded on a store that cannot prove its log ──────────────────────────────────────────────
def test_decisions_are_not_recorded_on_a_store_that_cannot_prove_its_log(tmp_path):
    from agentic_os.mission.governed_install import approve_install
    from agentic_os.mission.pair_install import approve_pair_install
    from agentic_os.mission.integrity import LogUnverifiedError
    store = NoCheck()
    for call in (lambda: approve_install(store, "i1", actor="a"), lambda: approve_pair_install(store, "i1", actor="a")):
        with pytest.raises(LogUnverifiedError):
            call()
    rt, _ = runtime(store)
    m = new_mission(rt)
    with pytest.raises(ReplayRefusedUnverified):
        rt.change_policy(m.id, actor="ops", reason="widen", grant=["x:write"])
    assert rt.change_policy(m.id, actor="ops", reason="tighten", revoke=["billing:write"]).id == m.id      # tightening is never refused
    assert [e.type for e in store.all()].count("PolicyChanged") == 1


# ── #1022 (dispatch safety): the proof comes BEFORE the reservation ───────────────────────────────────────────────────
@pytest.mark.parametrize("concurrency", [1, 4])
def test_the_proof_is_checked_before_any_reservation_is_taken(concurrency):
    from agentic_os.mission.integrity import IntegrityReport

    class FailsAtDispatch(NoCheck):
        proofs = 0

        def check_integrity(self, mission_id=None):
            FailsAtDispatch.proofs += 1                      # 1: run(), 2: the first dispatch (or the wave)
            ok = FailsAtDispatch.proofs < 2
            return IntegrityReport(ok, "ok" if ok else "mismatch", "" if ok else "rewritten", 0, 0, True)

    FailsAtDispatch.proofs = 0
    rt, client = runtime(FailsAtDispatch(), max_concurrency=concurrency)
    reserved = []
    real = rt._dispatch_reservation
    rt._dispatch_reservation = lambda *a, **k: (reserved.append(a[1].id), real(*a, **k))[1]
    m = new_mission(rt)
    with pytest.raises(ReplayRefusedUnverified, match="mismatch"):
        rt.run(m.id)
    assert reserved == [] and client.calls == [] and "NodeDispatched" not in [e.type for e in rt.store.all()]
