"""Regression tests from round 2 of the independent review of the mandatory-integrity change.

N-1  a log whose last line was torn by a crash is adopted: the unfinished line is set aside (a copy of the file is kept first), no complete
     record is dropped, and every refusal that names a damaged line says what to do
N-2  `--log` on the approval ledger (beside requests.sqlite) is refused and points to --writes-dir; each refusal names the right command
N-3  a mission held back because its log cannot be proven is visible as unavailable, with the reason, in GET /missions/<id>, approve and /inbox
"""
from __future__ import annotations

import json
import os
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentic_os import approval_stores
from agentic_os.mission.api import build_cockpit_router, build_router
from agentic_os.mission.integrity import AnchorFile
from agentic_os.mission.service import install_integrity_handler, rehydrate_in_flight
from agentic_os.mission.store import EventStore, entry_hash
from tests.test_ledger_checkpoint import command, legacy, stopped_legacy, world  # noqa: F401 - fixtures
from tests.test_log_integrity_mandatory import lines, new_mission, parked, runtime

TORN = b'{"seq": 4, "ts": 4.0, "type": "Tick", "mission_id": "m", "pay'


def hashed_log(path: Path, n: int = 3) -> list:
    records, head = [], ""
    for i in range(1, n + 1):
        r = {"seq": i, "ts": float(i), "type": "Tick", "mission_id": "m", "payload": {"i": i}, "prev": head}
        r["hash"] = head = entry_hash(r["prev"], i, r["ts"], "Tick", "m", r["payload"])
        records.append(r)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return records


def adopt_args(log: Path, confirm: str = "", by: str = "") -> types.SimpleNamespace:
    return types.SimpleNamespace(writes_dir=None, log=str(log), confirm=confirm, by=by)


# ── N-1 ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_log_torn_by_a_crash_is_adopted_with_the_unfinished_line_set_aside_and_a_copy_kept(tmp_path, capsys):
    path = tmp_path / "events.jsonl"
    hashed_log(path)
    with open(path, "ab") as fh:
        fh.write(TORN)                                                   # what a kill during an append leaves
    original = path.read_bytes()

    assert approval_stores.run_adoption(adopt_args(path)) == 2
    shown = capsys.readouterr().out
    assert "unfinished record" in shown and "copy of the whole file is kept" in shown and "no complete record is dropped" in shown
    assert "Records:  3," in shown and path.read_bytes() == original and not list(tmp_path.glob("*.unfinished-*")), "looking changes nothing"

    digest = approval_stores.inspect_log_adoption(str(path)).sha256
    assert approval_stores.run_adoption(adopt_args(path, digest, "Alex")) == 0
    done = capsys.readouterr().out
    copies = list(tmp_path.glob("events.jsonl.unfinished-*"))
    assert len(copies) == 1 and copies[0].read_bytes() == original, "a copy of the whole file, as it was"
    assert str(copies[0]) in done and "No complete record was dropped" in done

    kept = [json.loads(x) for x in lines(str(path))]
    assert [r["type"] for r in kept] == ["Tick", "Tick", "Tick", approval_stores.ADOPTED] and [r["seq"] for r in kept] == [1, 2, 3, 4]
    assert TORN not in path.read_bytes() and kept[-1]["payload"]["unfinished_bytes_set_aside"] == len(TORN)
    store = EventStore(str(path))
    assert store.check_integrity().ok and len(store.all()) == 4
    store.append("Tick", "m", {})
    assert EventStore(str(path)).check_integrity().ok


def test_a_complete_last_record_that_lacks_its_newline_is_a_record_not_a_torn_line(tmp_path, capsys):
    path = tmp_path / "events.jsonl"
    records = hashed_log(path)
    path.write_text("".join(json.dumps(r) + "\n" for r in records[:-1]) + json.dumps(records[-1]))        # the newline was never written
    shown = approval_stores.inspect_log_adoption(str(path))
    assert not shown.refused and shown.records == 3 and shown.unfinished == 0
    done = approval_stores.adopt_log(str(path), confirm=shown.sha256, by="Alex")
    assert done.adopted and not list(tmp_path.glob("*.unfinished-*"))
    kept = [json.loads(x) for x in lines(str(path))]
    assert [r["seq"] for r in kept] == [1, 2, 3, 4] and kept[2]["payload"] == {"i": 3}, "the complete record is kept"
    assert EventStore(str(path)).check_integrity().ok


def test_the_copy_is_kept_before_anything_changes_and_adoption_refuses_when_it_cannot_be(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    hashed_log(path)
    with open(path, "ab") as fh:
        fh.write(TORN)
    before = path.read_bytes()
    shown = approval_stores.inspect_log_adoption(str(path))

    def no_space(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(approval_stores, "_keep_unfinished", no_space)
    done = approval_stores.adopt_log(str(path), confirm=shown.sha256, by="Alex")
    assert not done.adopted and "no copy of the file could be kept" in done.refused[0] and "nothing was changed" in done.refused[0]
    assert path.read_bytes() == before and not os.path.exists(str(path) + ".anchor")


def test_a_torn_log_whose_checkpoint_failed_after_the_record_is_finished_by_a_retry(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    hashed_log(path)
    with open(path, "ab") as fh:
        fh.write(TORN)
    shown = approval_stores.inspect_log_adoption(str(path))
    real = AnchorFile.commit

    def cannot_replace(self, tmp, fsync):
        self.discard(tmp)
        raise OSError(5, "I/O error")
    monkeypatch.setattr(AnchorFile, "commit", cannot_replace)
    first = approval_stores.adopt_log(str(path), confirm=shown.sha256, by="Alex")
    assert first.appended and not first.adopted
    monkeypatch.setattr(AnchorFile, "commit", real)
    again = approval_stores.inspect_log_adoption(str(path))
    assert again.finishing and not again.refused, again.refused
    done = approval_stores.adopt_log(str(path), confirm=again.sha256, by="Alex")
    assert done.adopted and not done.appended
    assert [json.loads(x)["type"] for x in lines(str(path))].count(approval_stores.ADOPTED) == 1
    assert EventStore(str(path)).check_integrity().ok


def test_the_approval_ledger_torn_by_a_crash_is_adopted_the_same_way(stopped_legacy, capsys):
    world, _ = stopped_legacy
    ledger = world.tmp / "writes" / "events.jsonl"
    with open(ledger, "ab") as fh:
        fh.write(TORN)
    original = ledger.read_bytes()
    shown = approval_stores.inspect_adoption(os.environ)
    assert not shown.refused and shown.unfinished == len(TORN), shown.refused
    assert command("--confirm", shown.sha256, "--by", "Alex") == 0
    out = capsys.readouterr().out
    copies = list(ledger.parent.glob("events.jsonl.unfinished-*"))
    assert len(copies) == 1 and copies[0].read_bytes() == original and "No complete record was dropped" in out
    assert TORN not in ledger.read_bytes() and EventStore(str(ledger)).check_integrity().ok


@pytest.mark.parametrize("damage, says", [
    ("middle", "line 2 is not a complete record"),
    ("blank", "line 2 is blank"),
    ("number", "line 2 is numbered 5"),
])
def test_every_refusal_that_names_a_damaged_line_says_what_to_do(tmp_path, damage, says):
    path = tmp_path / "events.jsonl"
    ls = [json.dumps(r) for r in hashed_log(path)]
    if damage == "middle":
        ls[1] = ls[1][:30]
    elif damage == "blank":
        ls[1] = ""
    else:
        ls[1] = json.dumps({**json.loads(ls[1]), "seq": 5})
    path.write_text("\n".join(ls) + "\n")
    before = path.read_bytes()
    found = approval_stores.inspect_log_adoption(str(path))
    assert found.refused and says in found.refused[0], found.refused
    assert "repairs nothing" in found.refused[0] and "backup" in found.refused[0] and "correct the named line by hand" in found.refused[0]
    assert path.read_bytes() == before


# ── N-2 ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_log_on_the_approval_ledger_is_refused_and_points_to_writes_dir(stopped_legacy, capsys):
    world, _ = stopped_legacy
    folder = world.tmp / "writes"
    ledger = folder / "events.jsonl"
    before = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file() and not p.name.endswith("-shm")}
    for confirm in ("", approval_stores.inspect_adoption(os.environ).sha256):
        assert approval_stores.run_adoption(adopt_args(ledger, confirm, "Alex" if confirm else "")) == 1
        out = capsys.readouterr().out
        assert "approval ledger" in out and f"--writes-dir {folder}" in out and "without comparing it with the list of requests" in out
    assert not approval_stores.adopt_log(str(ledger), confirm="x", by="Alex").adopted
    assert not (folder / "events.jsonl.anchor").exists()
    assert {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file() and not p.name.endswith("-shm")} == before
    assert approval_stores.inspect_adoption(os.environ).sha256, "--writes-dir still works afterwards"
    assert command() == 2


def test_a_log_that_is_not_the_approval_ledger_still_takes_log(tmp_path):
    other = tmp_path / "missions.jsonl"
    hashed_log(other)
    (tmp_path / "requests.sqlite").write_bytes(b"")                  # another name beside a request list is a different log
    assert not approval_stores.inspect_log_adoption(str(other)).refused


def test_the_refusal_names_the_command_for_the_log_it_is_about(tmp_path, stopped_legacy):
    plain = tmp_path / "control" / "missions.jsonl"
    plain.parent.mkdir()
    hashed_log(plain)
    why = EventStore(str(plain)).check_integrity().reason
    assert f"adopt-checkpoint --log {plain}" in why and "--writes-dir" not in why and "stop every service" in why

    world, _ = stopped_legacy
    folder = world.tmp / "writes"
    why = EventStore(str(folder / "events.jsonl")).check_integrity().reason
    assert f"adopt-checkpoint --writes-dir {folder}" in why and "Do not use --log for this file" in why and "redevops-sidecar" in why


# ── N-3 ──────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def unverified_service(tmp_path, monkeypatch):
    """A control plane restarted on a log with a mission waiting for a person whose anchor is gone (a log from a build that kept none)."""
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", "admin")
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", "acme=tok-acme")
    monkeypatch.delenv("AGENTIC_OS_APPROVER_TOKENS", raising=False)
    monkeypatch.delenv("AGENTIC_OS_GATE_READS", raising=False)
    path, first, _, m = parked(tmp_path)
    node = first.repo.pending_human(m.id)["node_id"]
    os.unlink(path + ".anchor")
    before = Path(path).read_bytes()
    rt, client = runtime(EventStore(path))
    assert rehydrate_in_flight(rt) == [] and m.id in rt.unverified
    app = FastAPI()
    install_integrity_handler(app)
    app.include_router(build_router(rt))
    app.include_router(build_cockpit_router(rt))
    return types.SimpleNamespace(c=TestClient(app, headers={"Authorization": "Bearer admin"}), mid=m.id, node=node, path=path, before=before,
                                 client=client, app=app)


def test_an_unverified_mission_is_unavailable_with_its_reason_not_missing(unverified_service):
    u = unverified_service
    listed = [r for r in u.c.get("/missions").json()["missions"] if r["id"] == u.mid]
    assert listed and "no anchor" in listed[0]["unavailable"]
    for res in (u.c.get(f"/missions/{u.mid}"), u.c.get(f"/missions/{u.mid}/events"), u.c.get(f"/missions/{u.mid}/explain")):
        assert res.status_code == 409 and u.mid in res.json()["detail"]
        assert "no anchor" in res.json()["detail"] and "adopt-checkpoint --log" in res.json()["detail"] and "restore the log from a backup" in res.json()["detail"]
    res = u.c.post(f"/missions/{u.mid}/approve", json={"node_id": u.node, "decision": "approve"})
    assert res.status_code == 409 and "no anchor" in res.json()["detail"]
    assert u.c.get("/missions/mis_does_not_exist").status_code == 404, "a mission that does not exist is still not found"
    assert Path(u.path).read_bytes() == u.before and u.client.calls == [], "nothing was written or sent"


def test_an_unverified_mission_is_in_the_inbox_as_unavailable_with_the_reason(unverified_service):
    u = unverified_service
    items = u.c.get("/inbox").json()["inbox"]
    held = [i for i in items if i["mission_id"] == u.mid]
    assert len(held) == 1 and held[0]["kind"] == "unavailable" and "no anchor" in held[0]["reason"] and held[0]["goal"]
    assert "backup" in held[0]["remedy"]


def test_the_unavailable_mission_follows_the_tenant_of_its_record(unverified_service):
    """A tenant caller sees only its own tenant's missions: the held-back mission (no tenant) is not shown to it, as before."""
    u = unverified_service
    acme = TestClient(u.app, headers={"Authorization": "Bearer tok-acme"})
    assert acme.get(f"/missions/{u.mid}").status_code == 404
    assert [i for i in acme.get("/inbox").json()["inbox"] if i["mission_id"] == u.mid] == []
    assert [r for r in acme.get("/missions").json()["missions"] if r["id"] == u.mid] == []


def test_a_log_that_proves_itself_is_not_listed_as_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", "admin")
    path, first, _, m = parked(tmp_path)
    app = FastAPI()
    install_integrity_handler(app)
    rt, _ = runtime(EventStore(path))
    rehydrate_in_flight(rt)
    app.include_router(build_router(rt))
    app.include_router(build_cockpit_router(rt))
    c = TestClient(app, headers={"Authorization": "Bearer admin"})
    assert c.get(f"/missions/{m.id}").status_code == 200
    assert [i["kind"] for i in c.get("/inbox").json()["inbox"] if i["mission_id"] == m.id] == ["approval"]
