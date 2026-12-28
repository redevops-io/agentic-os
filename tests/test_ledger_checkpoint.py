"""A ledger checkpoint that is missing is never made again by a write, and a ledger that never had one is adopted only on purpose.

The first half is the sequence on governed writes: the checkpoint file is removed under a running service, a decision is refused, another
change is proposed, and the decision must still be refused, before and after a restart, on every path that appends to the ledger.

The second half is the explicit recovery command for a ledger made by a build that kept no checkpoint: what it shows, what it changes
(nothing without confirmation; never a decision), and every disagreement that makes it refuse."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from agentic_os import approval_stores
from agentic_os.governed_writes.service import WriteError
from agentic_os.mission.integrity import LogIntegrityError
from agentic_os.mission.store import EventStore, entry_hash
from tests._desktop_world import DesktopWorld
from tests.test_governed_writes import AMBIENT, World

REPO = Path(__file__).resolve().parent.parent


def files(folder: Path) -> dict:
    """Every file under ``folder`` by content, without SQLite's rebuildable index."""
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file() and not p.name.endswith("-shm")}


def ledger_state(writes: Path) -> tuple:
    return (writes / "events.jsonl").read_bytes(), os.path.exists(writes / "events.jsonl.anchor")


# ── the desktop sequence, over HTTP ─────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def world(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
                                                              "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db"),
                                                              "AGENTIC_OS_PROFILE": "development"})


def propose(world, app_id: str) -> dict:
    from tests.test_pending_decisions_matrix import connect, definition
    _, agent = connect(world)
    return agent.invoke("apps.request_install", definition=definition(app_id=app_id, name=app_id), idempotency_key=f"cp-{app_id}-0001")


def card(world) -> dict:
    return world.get("/api/approvals").json()["waiting"][0]


def decide(world, c: dict, decision: str):
    return world.post(f"/api/approvals/{c['source']}/{c['id']}/decision", {"decision": decision, "digest": c["digest"]})


def test_another_proposal_does_not_bring_back_a_removed_checkpoint_and_the_decision_stays_refused(world):
    assert propose(world, "first")["status"] == "ok"
    waiting = card(world)
    writes = world.app.state.governed_writes
    folder = world.tmp / "writes"
    anchor = folder / "events.jsonl.anchor"
    saved = anchor.read_bytes()
    anchor.unlink()
    before = ledger_state(folder)

    def refused(name):
        for decision in ("approve", "reject"):
            assert decide(world, waiting, decision).status_code == 503
        out = propose(world, name)
        assert out["status"] != "ok" and "Nothing was requested" in json.dumps(out), out
        assert ledger_state(folder) == before, "nothing was appended and no checkpoint was made"
        for decision in ("approve", "reject"):
            assert decide(world, waiting, decision).status_code == 503, "the proposal did not open the way"
        assert ledger_state(folder) == before

    refused("second")                                            # while the service runs
    row = world.app.state.governed_writes._row(waiting["id"])
    assert (row["state"], row["approver"]) == ("pending", None) and world.app_store.installed("local") == []
    assert writes.adopt_waiting() == 0 and ledger_state(folder) == before

    world.restart()                                              # and after a restart
    assert ledger_state(folder) == before
    refused("third")
    assert world.app.state.governed_writes._row(waiting["id"])["state"] == "pending"
    assert world.app.state.governed_writes._db.execute("SELECT count(*) FROM requests").fetchone()[0] == 1
    assert world.app_store.installed("local") == []

    anchor.write_bytes(saved)                                    # the checkpoint put back: the same decision goes through
    world.restart()
    assert decide(world, card(world), "approve").status_code == 200
    assert world.app.state.governed_writes._row(waiting["id"])["state"] == "executed_verified"


# ── every path that appends ─────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def governed(tmp_path, monkeypatch):
    """The settings ``tests/test_governed_writes.py`` runs the service under."""
    for name in AMBIENT:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTIC_OS_APPROVER_TOKENS", "acme=" + "A" * 40)
    monkeypatch.setenv("AGENTIC_OS_TENANT_LIMITS", json.dumps({"acme": {"policy_refs": ["app:*", "writes:decide"]}}))
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", str(tmp_path / "authority.db"))
    monkeypatch.setenv("AGENTIC_OS_REPLAY_DB", str(tmp_path / "replay.db"))
    monkeypatch.setenv("AGENTIC_OS_APPROVAL_SECRET", "s" * 48)


def waiting_request(tmp_path):
    w = World(tmp_path)
    made = w.ask()
    return w, made["request_id"]


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "after-restart"])
@pytest.mark.parametrize("damage", ["removed", "garbage", "older"])
def test_no_append_path_writes_over_a_missing_or_wrong_checkpoint(tmp_path, governed, restarted, damage):
    if restarted and damage != "removed":
        pytest.skip("a damaged or disagreeing checkpoint is refused when the ledger is opened (tests/test_event_log_anchor.py)")
    w, rid = waiting_request(tmp_path)
    anchor = w.dir / "events.jsonl.anchor"
    if damage == "removed":
        anchor.unlink()
    elif damage == "garbage":
        anchor.write_bytes(b"\xedgarbage")
    else:                                                        # a checkpoint that vouches for more than the ledger holds
        record = json.loads(anchor.read_text())
        anchor.write_text(json.dumps({**record, "count": record["count"] + 5}))
    saved = anchor.read_bytes() if anchor.exists() else None
    if restarted:
        w.writes = w.start()
    before = (w.dir / "events.jsonl").read_bytes()
    writes, store = w.writes, w.writes.runtime.store
    mission = rid

    def appends():
        yield "propose", lambda: w.ask(key="key-00000002")
        yield "approve", lambda: w.approve(rid)
        yield "reject", lambda: w.approve(rid, approve=False)
        yield "record listed", lambda: writes._record_listed(mission, "node")
        yield "adopt waiting", writes.adopt_waiting
        yield "append", lambda: store.append("Tick", mission, {})
        yield "cancel", lambda: writes.runtime.cancel_mission(mission, "no") if mission in writes.runtime._missions else store.append("Tick", mission, {})

    for name, act in appends():
        try:
            act()
        except (WriteError, LogIntegrityError):
            pass
        assert (w.dir / "events.jsonl").read_bytes() == before, name
        assert (anchor.read_bytes() if anchor.exists() else None) == saved, name
    row = writes._row(rid)
    assert (row["state"], row["approver"]) == ("pending", None) and w.apps.posts == []
    assert writes._db.execute("SELECT count(*) FROM requests").fetchone()[0] == 1


def test_a_proposal_on_an_unusable_ledger_is_answered_as_unavailable(tmp_path, governed):
    w, _ = waiting_request(tmp_path)
    (w.dir / "events.jsonl.anchor").unlink()
    with pytest.raises(WriteError) as refused:
        w.ask(key="key-00000002")
    assert refused.value.code == "unavailable" and "events.jsonl.anchor is missing" in refused.value.detail
    assert "Nothing was requested" in refused.value.detail


@pytest.mark.parametrize("damage", ["removed", "garbage"])
def test_any_event_store_refuses_to_replace_an_anchor_it_has_used(tmp_path, damage):
    path = str(tmp_path / "log.jsonl")
    store = EventStore(path)
    for i in range(3):
        store.append("Tick", "m", {"i": i})
    anchor = Path(path + ".anchor")
    anchor.unlink() if damage == "removed" else anchor.write_bytes(b"garbage")
    with pytest.raises(LogIntegrityError, match="nothing was written"):
        store.append("Tick", "m", {})
    assert len(Path(path).read_text().splitlines()) == 3
    assert (not anchor.exists()) if damage == "removed" else anchor.read_bytes() == b"garbage"


def test_a_deleted_ledger_is_not_replaced_by_an_empty_one(tmp_path):
    path = tmp_path / "log.jsonl"
    store = EventStore(str(path))
    store.append("Tick", "m", {})
    path.unlink()
    with pytest.raises(LogIntegrityError, match="gone"):
        store.append("Tick", "m", {})
    assert not path.exists()


def test_a_log_with_records_and_no_anchor_takes_no_write_whatever_its_length(tmp_path):
    path = str(tmp_path / "log.jsonl")
    for count in (1, 2):
        EventStore(path).append("Tick", "m", {})
        os.unlink(path + ".anchor")
        again = EventStore(path)                                 # opens for reading, nothing else
        assert not again.check_integrity().ok and "no anchor" in again.check_integrity().reason and len(again.all()) == count
        with pytest.raises(LogIntegrityError, match="no anchor"):
            again.append("Tick", "m", {})
        assert not os.path.exists(path + ".anchor")
        again.reanchor()                                         # on purpose
    with pytest.raises(ValueError):
        EventStore(path, anchor=False, require_anchor=True)


# ── the explicit recovery command ───────────────────────────────────────────────────────────────────────────────
def rewrite(ledger: Path, records: list) -> None:
    ledger.write_bytes("".join(json.dumps(r) + "\n" for r in records).encode("utf-8"))        # the same bytes on every system


def as_an_older_build_left_it(folder: Path) -> None:
    """No hashes, no ``RequestListed`` records and no checkpoint: numbered 1..n like any ledger."""
    ledger = folder / "events.jsonl"
    records = [json.loads(x) for x in ledger.read_text().splitlines()]
    records = [r for r in records if r["type"] != approval_stores.LISTED]
    for number, r in enumerate(records, 1):
        r["seq"] = number
        r.pop("hash", None)
        r.pop("prev", None)
    rewrite(ledger, records)
    (folder / "events.jsonl.anchor").unlink()


def stop(world) -> None:
    """The service of this world ends (the app object stays; nothing else uses the ledger)."""
    world.app.state.governed_writes.close()


@pytest.fixture
def legacy(world):
    assert propose(world, "legacy-app")["status"] == "ok"
    waiting = card(world)
    stop(world)
    as_an_older_build_left_it(world.tmp / "writes")
    world.restart()                                              # a service is running on the legacy ledger
    return world, waiting


@pytest.fixture
def stopped_legacy(legacy):
    stop(legacy[0])
    return legacy


def command(*args: str) -> int:
    return approval_stores.adopt_cli(list(args))


def test_a_ledger_without_a_checkpoint_is_refused_until_adopted_and_adoption_decides_nothing(legacy, capsys):
    world, waiting = legacy
    folder = world.tmp / "writes"
    assert decide(world, waiting, "approve").status_code == 503
    assert propose(world, "another")["status"] != "ok"
    assert not (folder / "events.jsonl.anchor").exists(), "neither a start nor a proposal adopts it"
    assert approval_stores.inspect_startup(os.environ).problems and not (folder / "events.jsonl.anchor").exists()

    before = files(folder)
    assert command() == 1 and "announced that they use this log" in capsys.readouterr().out, "refused while the service runs"
    assert command("--confirm", approval_stores.inspect_adoption(os.environ).sha256, "--by", "Alex") == 1
    assert capsys.readouterr().out.count("Nothing was changed") == 1 and files(folder) == before
    stop(world)
    assert command() == 2
    shown = capsys.readouterr().out
    digest = approval_stores.inspect_adoption(os.environ).sha256
    assert files(folder) == before, "looking changes nothing"
    assert digest in shown and waiting["id"] in shown and "pending" in shown and "apps.request_install" in shown
    assert "Not covered by any hash" in shown and "cannot tell a log that never had a checkpoint from one whose checkpoint was deleted" in shown

    assert command("--confirm", "0" * 64, "--by", "Alex") == 1 and files(folder) == before
    assert command("--confirm", digest) == 1 and files(folder) == before
    assert "--by" in capsys.readouterr().out

    assert command("--confirm", digest, "--by", "Alex Operator") == 0
    shown = capsys.readouterr().out
    assert "Nothing was approved, rejected or run" in shown and "recorded in the log" in shown
    after = files(folder)
    assert after["requests.sqlite"] == before["requests.sqlite"], "the list is not written: nothing was decided"
    assert after["events.jsonl"].startswith(before["events.jsonl"]), "the verified records are untouched"
    added = [json.loads(x) for x in after["events.jsonl"][len(before["events.jsonl"]):].splitlines()]
    assert [r["type"] for r in added] == [approval_stores.ADOPTED] and added[0]["mission_id"] == ""
    record = added[0]["payload"]
    assert record["by"] == "Alex Operator" and record["ledger_sha256"] == digest and record["waiting_requests"] == [waiting["id"]]
    assert record["unchained_records"] == record["records"] > 1
    assert world.app_store.installed("local") == []
    assert EventStore(str(folder / "events.jsonl"), require_anchor=True).check_integrity().ok
    assert approval_stores.inspect_startup(os.environ).problems == []

    assert command("--confirm", digest, "--by", "again") == 1, "it never replaces a checkpoint"
    assert "never replaces" in capsys.readouterr().out and files(folder)["events.jsonl.anchor"] == after["events.jsonl.anchor"]

    world.restart()                                              # now, and only through a person's decision, the request runs
    assert world.app.state.governed_writes._row(waiting["id"])["state"] == "pending"
    assert decide(world, card(world), "approve").status_code == 200
    assert world.app.state.governed_writes._row(waiting["id"])["state"] == "executed_verified"


def start_refusal(server: bool) -> tuple:
    problems = approval_stores.inspect_startup(os.environ).problems
    return problems, approval_stores.render(problems, approval_stores.paths_from_env(os.environ), server=server)


def as_0_4_kept_authority(world) -> None:
    """v0.4.34 kept envelopes in the authority database, and no authority log and no checkpoint of it (0.6 builds added both)."""
    import sqlite3
    authority = Path(os.environ["AGENTIC_OS_AUTHORITY_DB"])
    db = sqlite3.connect(authority)
    db.execute("DROP TABLE IF EXISTS authority_log")
    db.commit()
    db.close()
    Path(str(authority) + ".chain").unlink(missing_ok=True)


@pytest.mark.parametrize("server", [True, False], ids=["server", "desktop"])
def test_the_first_start_on_a_ledger_from_0_4_reads_as_the_expected_acceptance_not_as_damage(stopped_legacy, server):
    as_0_4_kept_authority(stopped_legacy[0])
    problems, text = start_refusal(server)
    assert [(p.store, p.kind) for p in problems] == [(approval_stores.ANCHOR, approval_stores.MISSING)] and problems[0].upgrade()
    wrong = text.split("What was not done:")[0]
    assert "damaged" not in wrong and "although other records show" not in wrong
    assert "v0.4.34 or older and must be accepted once after the upgrade" in wrong and "expected, once" in wrong
    command = "agentic-os ledger adopt-checkpoint --writes-dir" if server else "redevops-sidecar records adopt-checkpoint"
    assert command in text, "the same working command"
    assert "v0.4.34" in approval_stores.summary(problems) and "damaged" not in approval_stores.summary(problems)


@pytest.mark.parametrize("made_by", ["0.7", "0.7, cut before its first RequestListed", "0.6", "0.4, then adopted"])
def test_a_deleted_checkpoint_of_a_ledger_a_later_build_wrote_to_still_reads_as_damage(request, made_by, capsys):
    if made_by.startswith("0.7"):
        world = request.getfixturevalue("world")
        assert propose(world, "new-app")["status"] == "ok"
        stop(world)
        if made_by != "0.7":                                     # no record that only 0.7 builds write is left
            ledger = world.tmp / "writes" / "events.jsonl"
            lines = ledger.read_text().splitlines()
            first = next(i for i, line in enumerate(lines) if json.loads(line)["type"] == approval_stores.LISTED)
            ledger.write_text("\n".join(lines[:first]) + "\n")
    elif made_by == "0.6":                                       # no 0.7 record, and the authority log a 0.6 build keeps
        world, _ = request.getfixturevalue("stopped_legacy")
    else:
        world, _ = request.getfixturevalue("stopped_legacy")
        assert command("--confirm", approval_stores.inspect_adoption(os.environ).sha256, "--by", "Alex") == 0
    (world.tmp / "writes" / "events.jsonl.anchor").unlink(missing_ok=made_by == "0.6")
    for server in (True, False):
        problems, text = start_refusal(server)
        assert [(p.store, p.kind) for p in problems] == [(approval_stores.ANCHOR, approval_stores.MISSING)] and not problems[0].upgrade()
        assert "approval records are damaged or cannot be used" in text and "although other records show it was in use" in text
        assert "v0.4.34 or older and must be accepted" not in text


def _edit(folder: Path, change) -> None:
    ledger = folder / "events.jsonl"
    records = [json.loads(x) for x in ledger.read_text().splitlines()]
    rewrite(ledger, change(records))


def _chained(records: list) -> list:
    heads = {}
    for r in records:
        r["prev"] = heads.get(r["mission_id"], "")
        r["hash"] = entry_hash(r["prev"], r["seq"], r["ts"], r["type"], r["mission_id"], r["payload"])
        heads[r["mission_id"]] = r["hash"]
    return records


def edited_record(folder):
    def change(records):
        records = _chained(records)
        records[1]["payload"] = {"changed": True}
        return records
    _edit(folder, change)


def hashes_stop_partway(folder):
    def change(records):
        records = _chained(records)
        records[-1].pop("hash")
        return records
    _edit(folder, change)


def record_missing(folder):
    _edit(folder, lambda records: records[:2] + records[3:])


def not_a_record(folder):
    with open(folder / "events.jsonl", "ab") as fh:
        fh.write(b"[1, 2]\n")


def _decided(folder, state: str):
    import sqlite3
    db = sqlite3.connect(folder / "requests.sqlite")
    db.execute("UPDATE requests SET state=?", (state,))
    db.commit()
    db.close()


def list_shows_a_decision_the_ledger_lacks(folder):
    _decided(folder, "rejected")


def ledger_shows_a_decision_the_list_does_not(folder):
    def change(records):
        mid = next(r["mission_id"] for r in records if r["type"] == "MissionCreated")
        return records + [{"seq": len(records) + 1, "ts": records[-1]["ts"], "type": "ApprovalRejected", "mission_id": mid, "payload": {}}]
    _edit(folder, change)


def ledger_lost_the_request(folder):
    rewrite(folder / "events.jsonl", [{"seq": 1, "ts": 1.0, "type": "Tick", "mission_id": "other", "payload": {}}])


def list_gone(folder):
    (folder / "requests.sqlite").unlink()


def list_damaged(folder):
    (folder / "requests.sqlite").write_bytes(b"not a database")


def checkpoint_there_but_garbage(folder):
    (folder / "events.jsonl.anchor").write_bytes(b"\xedgarbage")


def sealed_marker(folder):
    with open(folder / "events.jsonl", "ab") as fh:
        n = len((folder / "events.jsonl").read_text().splitlines()) + 1
        fh.write((json.dumps({"seq": n, "ts": 1.0, "log_marker": {"format": 2, "epoch": "x"}, "prev": "", "hash": "x"}) + "\n").encode())


def ledger_empty(folder):
    (folder / "events.jsonl").write_bytes(b"")


@pytest.mark.parametrize("disagreement", [
    edited_record, hashes_stop_partway, record_missing, not_a_record, list_shows_a_decision_the_ledger_lacks,
    ledger_shows_a_decision_the_list_does_not, ledger_lost_the_request, list_gone, list_damaged, checkpoint_there_but_garbage,
    sealed_marker, ledger_empty], ids=lambda f: f.__name__)
def test_adoption_refuses_when_anything_disagrees_and_changes_nothing(stopped_legacy, capsys, disagreement):
    world, _ = stopped_legacy
    folder = world.tmp / "writes"
    if os.name == "nt" and disagreement in (list_gone, list_damaged):
        pytest.skip("Windows does not allow this on a database the test's own service still holds open")
    disagreement(folder)
    before = files(folder)
    ledger = folder / "events.jsonl"
    import hashlib
    digest = hashlib.sha256(ledger.read_bytes()).hexdigest()
    assert command() == 1
    assert command("--confirm", digest, "--by", "Alex") == 1
    assert "Refused. Nothing was changed." in capsys.readouterr().out
    assert files(folder) == before


def test_a_ledger_that_changes_between_the_check_and_the_write_is_not_adopted(stopped_legacy, monkeypatch):
    world, _ = stopped_legacy
    folder = world.tmp / "writes"
    digest = approval_stores.inspect_adoption(os.environ).sha256
    real = EventStore.adopt_anchor

    def changed_underneath(self, *a, **kw):
        with open(folder / "events.jsonl", "ab") as fh:
            fh.write(b'{"seq": 999, "ts": 1.0, "type": "Tick", "mission_id": "m", "payload": {}}\n')
        return real(self, *a, **kw)

    monkeypatch.setattr(EventStore, "adopt_anchor", changed_underneath)
    found = approval_stores.adopt_checkpoint(os.environ, confirm=digest, by="Alex")
    assert not found.adopted and "changed" in found.refused[0] and not (folder / "events.jsonl.anchor").exists()
    assert approval_stores.ADOPTED not in (folder / "events.jsonl").read_text()


def test_the_command_is_reachable_from_both_entry_points_and_nowhere_else(stopped_legacy, capsys):
    from agentic_os import cli
    sys.path.insert(0, str(REPO / "packaging"))
    try:
        import sidecar_main
    finally:
        sys.path.pop(0)
    world, _ = stopped_legacy
    assert cli.main(["ledger", "adopt-checkpoint", "--writes-dir", str(world.tmp / "writes")]) == 2
    assert "cannot tell" in capsys.readouterr().out
    assert sidecar_main.parse_args(["records", "adopt-checkpoint", "--by", "x"]) == ("records", ("--by", "x"))
    assert sidecar_main.parse_args(["records"])[0] == "error" and sidecar_main.parse_args(["records", "--help"])[0] == "help"
    # nothing in the product calls it: only the two command entry points do
    callers = [p.relative_to(REPO).as_posix() for p in [*(REPO / "agentic_os").rglob("*.py"), *(REPO / "packaging").rglob("*.py")]
               if any(n in p.read_text(encoding="utf-8") for n in ("adopt_checkpoint(", "adopt_cli(", "run_adoption(", ".adopt_anchor("))]
    assert sorted(callers) == ["agentic_os/approval_stores.py", "agentic_os/cli.py", "packaging/sidecar_main.py"]
