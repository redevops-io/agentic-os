"""The ledger records that a request's row is in the list (``RequestListed``), and a list that lacks such a row is refused (black-box finding B06).

Found by the independent black-box run of desktop 0.1.10: an older ``requests.sqlite`` that lacked a request still waiting was accepted, and the
app said nothing needed the person. Before this change a request the ledger showed as parked but the list did not hold could not be told apart
from what a crash between the two writes leaves, so it was tolerated. The service now appends ``RequestListed`` to the ledger AFTER the row is
committed, so the record cannot exist without its row, and the start check (approval_stores.py, step 5) and the check before a decision
refuse a list that lacks a recorded one.

These tests drive the real ``GovernedWrites`` and the real start check on throwaway state folders, in process. The packaged service, killed at
every step, is in tests/test_approval_store_damage.py. What is proved here, and nothing more:

* the order of the two writes, and what each failure between them leaves (no record without a row, never a refused start);
* B06: an older list that lacks a recorded request is refused at the start and before a decision; the same list lacking only an unrecorded
  (earlier) request starts, which is the documented limit;
* adoption (``GovernedWrites.adopt_waiting``): a request already waiting when the build changed gets its record at the next start, and adoption
  confers nothing: it only ever appends records of that one kind, never touches a row, a decision or a request that is not waiting, writes
  nothing on a store that is damaged, and running it again, or after a stop in the middle, is safe;
* a ledger that was deleted while requests exist is refused, in each way it can be.
No claim of exactly-once or of detecting every older copy is made: a consistent older copy of the whole set is not noticed.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from agentic_os import approval_stores
from agentic_os.governed_writes.service import GovernedWrites, WriteError
from agentic_os.mission.store import EventStore
from tests.test_governed_writes import World, connect, signed_in  # noqa: F401

LISTED = approval_stores.LISTED
LACKS = approval_stores.SAYS[approval_stores.LACKS]


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    """The environment of tests/test_governed_writes.py: one approver, no credential from the shell, secrets and databases in the temp folder."""
    for k in ("OPERATOR_BASIC_AUTH", "OUTREACH_BASIC_AUTH", "OPERATOR_BASIC_AUTH_USER", "OPERATOR_BASIC_AUTH_PASS", "AGENTIC_OS_CONTROL_TOKEN",
              "AGENTIC_OS_APPROVER_TOKENS", "AGENTIC_OS_TENANT_LIMITS", "AGENTIC_OS_PERMISSIONS", "CR_PERMISSIONS", "PERMISSIONS_KEY",
              "PERMISSIONS_DIR", "APPROVAL_SECRET", "AGENTIC_OS_ANCHOR_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENTIC_OS_APPROVER_TOKENS", "acme=" + "A" * 40)
    monkeypatch.setenv("AGENTIC_OS_TENANT_LIMITS", json.dumps({"acme": {"policy_refs": ["app:*", "writes:decide"]},
                                                              "globex": {"policy_refs": ["app:*"]}}))
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", str(tmp_path / "authority.db"))
    monkeypatch.setenv("AGENTIC_OS_REPLAY_DB", str(tmp_path / "replay.db"))
    monkeypatch.setenv("AGENTIC_OS_APPROVAL_SECRET", "s" * 48)


# ── helpers ──────────────────────────────────────────────────────────────────────────────────────────────────
def make(folder: Path) -> World:
    """The service on a throwaway folder, with the file of who proposed what that the packaged service makes beside the others (the start
    check requires it once anything was asked)."""
    w = World(folder)
    db = sqlite3.connect(w.dir / "proposals.sqlite")
    db.execute("CREATE TABLE IF NOT EXISTS proposals(product TEXT, record TEXT, agent TEXT, tenant TEXT, at REAL)")
    db.commit()
    db.close()
    return w


def start_env(w: World) -> dict:
    return {approval_stores.ENV_WRITES_DIR: str(w.dir), approval_stores.ENV_REPLAY_DB: os.environ["AGENTIC_OS_REPLAY_DB"],
            approval_stores.ENV_AUTHORITY_DB: os.environ["AGENTIC_OS_AUTHORITY_DB"]}


def refusals(w: World) -> "list[str]":
    """What the start check says about this state folder: [] when the service would start."""
    return [p.says() for p in approval_stores.inspect_startup(start_env(w), lock_wait_s=0.5).problems]


def ledger(w: World) -> list:
    """Every record of the ledger file as written, read independently of the service."""
    return EventStore(str(w.dir / "events.jsonl"), strict=False).all()


def listed_ids(w: World) -> "list[str]":
    return [e.mission_id for e in ledger(w) if e.type == LISTED]


def types_of(w: World, mission_id: str) -> "list[str]":
    return [e.type for e in ledger(w) if e.mission_id == mission_id]


def table(w: World) -> "list[tuple]":
    """The whole list, every column, as stored."""
    db = sqlite3.connect(w.dir / "requests.sqlite")
    try:
        return db.execute("SELECT * FROM requests ORDER BY id").fetchall()
    finally:
        db.close()


def states(w: World) -> dict:
    return {r[0]: r[12] for r in table(w)}


def digest_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def put_list(w: World, data: bytes) -> None:
    target = w.dir / "requests.sqlite"
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(target) + suffix).unlink(missing_ok=True)
    target.write_bytes(data)


def keys():
    n = 0
    while True:
        n += 1
        yield f"key-{n:08d}"


_FRESH = keys()


def fresh_key() -> str:
    """An idempotency key no earlier call in this run used."""
    return next(_FRESH)


@contextlib.contextmanager
def an_older_build(monkeypatch):
    """What a build from before this change did: it wrote no ``RequestListed`` record, and it adopted nothing."""
    with monkeypatch.context() as m:
        m.setattr(GovernedWrites, "_record_listed", lambda self, *a, **k: False)
        m.setattr(GovernedWrites, "adopt_waiting", lambda self: 0)
        yield


class Died(BaseException):
    """The process is killed here: not an Exception, so nothing in the service may swallow it."""


# ── the order of the two writes ──────────────────────────────────────────────────────────────────────────────
def test_the_record_is_the_last_thing_written_for_a_request_and_its_row_is_there_first(tmp_path, monkeypatch):
    w = make(tmp_path)
    seen = []
    real = w.writes.runtime.store.append

    def spy(type, mission_id, payload):
        if type == LISTED:
            seen.append((mission_id, mission_id in states(w), dict(payload)))      # is the row already committed, when the record is written?
        return real(type, mission_id, payload)
    monkeypatch.setattr(w.writes.runtime.store, "append", spy)
    rid = w.ask(key=fresh_key())["request_id"]
    assert seen == [(rid, True, {"node_id": seen[0][2]["node_id"]})] and seen[0][2]["node_id"]
    assert types_of(w, rid)[-1] == LISTED and types_of(w, rid).count(LISTED) == 1
    order = types_of(w, rid)
    assert order[0] == "MissionCreated" and order.index("NodeParked") < order.index(LISTED), order
    record = next(e for e in ledger(w) if e.type == LISTED)
    assert set(record.payload) == {"node_id"}, "no request text, no id beyond the mission's own"
    assert refusals(w) == []


def test_asking_again_with_the_same_key_adds_no_second_record(tmp_path):
    w = make(tmp_path)
    k = fresh_key()
    first = w.ask(key=k)
    again = w.ask(key=k)
    assert again["replayed"] is True and again["request_id"] == first["request_id"]
    assert listed_ids(w) == [first["request_id"]]


def test_a_request_that_is_decided_after_a_restart_still_runs_once_with_the_record_in_its_history(tmp_path):
    w = make(tmp_path)
    rid = w.ask(key=fresh_key())["request_id"]
    done = w.approve(rid, writes=w.start())
    assert done["state"] == "executed_verified" and len(w.apps.posts) >= 1
    assert types_of(w, rid).index(LISTED) < types_of(w, rid).index("ApprovalGranted")
    assert refusals(w) == [] and states(w) == {rid: "executed_verified"}
    with pytest.raises(WriteError) as again:
        w.start().decide(rid, approve=True, digest="0" * 64, approver="approver:acme", tenant="acme")
    assert again.value.code == "conflict"


def test_a_request_that_fails_before_its_row_leaves_no_record_and_the_next_start_passes(tmp_path, monkeypatch):
    """The ledger holds a parked request and the list has no row (the INSERT failed, or the process died between the two writes). No record was
    written, so the start check cannot tell this from a healthy profile, which is what it must be: nobody was ever shown the request."""
    w = make(tmp_path)
    kept = w.ask(key=fresh_key())["request_id"]
    real = w.writes._db.execute

    def full(sql, parameters=()):
        if sql.startswith("INSERT INTO requests("):
            raise sqlite3.OperationalError("database or disk is full")
        return real(sql, parameters)
    monkeypatch.setattr(w.writes._db, "execute", full)
    with pytest.raises(sqlite3.OperationalError):
        w.ask(key=fresh_key())
    lost = [m for m in {e.mission_id for e in ledger(w)} if m != kept]
    assert len(lost) == 1 and states(w) == {kept: "pending"} and listed_ids(w) == [kept]
    assert "NodeParked" in types_of(w, lost[0]) and LISTED not in types_of(w, lost[0])
    assert refusals(w) == []
    restarted = w.start()
    assert restarted.adopt_waiting() == 0, "nothing to adopt: the lost request has no row"
    assert refusals(w) == [] and states(w) == {kept: "pending"}


def test_a_record_that_cannot_be_written_loses_only_its_own_protection_and_the_next_start_gives_it_back(tmp_path, monkeypatch):
    """The row is committed and the ledger refuses the record (a full disk, a ledger made read-only): the request is created and usable, the
    start check passes, and the next start's adoption writes the record."""
    w = make(tmp_path)
    real = w.writes.runtime.store.append

    def refuse_record(type, mission_id, payload):
        if type == LISTED:
            raise OSError(28, "No space left on device")
        return real(type, mission_id, payload)
    with monkeypatch.context() as m:
        m.setattr(w.writes.runtime.store, "append", refuse_record)
        rid = w.ask(key=fresh_key())["request_id"]
    assert states(w) == {rid: "pending"} and listed_ids(w) == [] and refusals(w) == []
    w.start()                                                    # the next start
    assert listed_ids(w) == [rid], "adoption at the next start recorded it"
    assert states(w) == {rid: "pending"} and refusals(w) == []


# ── B06 and the rules around it ──────────────────────────────────────────────────────────────────────────────
def build_b06(w: World):
    """Approved, rejected, then the list is copied, then a third request is left waiting. Returns (the third's id, the older list's bytes)."""
    k = keys()
    a, b = w.ask(key=next(k))["request_id"], w.ask(key=next(k))["request_id"]
    w.approve(a)
    w.approve(b, approve=False)
    older = (w.dir / "requests.sqlite").read_bytes()
    third = w.ask(key=next(k))["request_id"]
    return third, older


def test_b06_an_older_list_that_lacks_only_the_waiting_request_is_refused_and_the_current_one_starts(tmp_path):
    w = make(tmp_path)
    third, older = build_b06(w)
    current = (w.dir / "requests.sqlite").read_bytes()
    assert refusals(w) == []
    put_list(w, older)
    problems = refusals(w)
    assert len(problems) == 1 and problems[0].startswith(LACKS) and "1 request(s)" in problems[0], problems
    assert refusals(w) == problems, "starting again gives the same answer until the cause is gone"
    put_list(w, current)
    assert refusals(w) == [] and states(w)[third] == "pending"


def test_b06_the_refusal_names_the_list_and_explains_what_to_do_in_the_words_a_person_reads(tmp_path):
    w = make(tmp_path)
    _, older = build_b06(w)
    put_list(w, older)
    found = approval_stores.inspect_startup(start_env(w), lock_wait_s=0.5).problems
    assert [(p.store, p.kind) for p in found] == [(approval_stores.REQUESTS, approval_stores.LACKS)]
    text = approval_stores.render(found, approval_stores.paths_from_env(start_env(w)))
    assert "requests.sqlite" in text and "an older copy" in text and "put back the file you replaced" in text
    assert "do not assume that nothing is" in text and "Nothing was started" in text
    assert found[0].detail == "the ledger records 1 request(s) as added to this list that it does not hold", "counts only, never an id or text"
    assert not any(r[0] in text for r in table(w)), "no request id is in the report"


def test_an_older_list_from_before_the_first_request_is_refused_when_the_ledger_records_one(tmp_path):
    w = make(tmp_path)
    empty = (w.dir / "requests.sqlite").read_bytes()
    w.ask(key=fresh_key())
    put_list(w, empty)
    problems = refusals(w)
    assert len(problems) == 1 and problems[0].startswith(LACKS), problems


def test_the_list_lacking_a_recorded_request_in_any_state_is_refused(tmp_path):
    w = make(tmp_path)
    k = keys()
    pending, expired, failed = (w.ask(key=next(k))["request_id"] for _ in range(3))
    assert refusals(w) == []
    for rid, state in ((expired, "expired"), (failed, "outcome_unknown")):
        db = sqlite3.connect(w.dir / "requests.sqlite")
        db.execute("UPDATE requests SET state=? WHERE id=?", (state, rid))
        db.commit()
        db.close()
    assert refusals(w) == [], "a row in a state that can end without a decision is present, so it is not a fault"
    for victim in (pending, expired, failed):
        before = (w.dir / "requests.sqlite").read_bytes()
        db = sqlite3.connect(w.dir / "requests.sqlite")
        db.execute("DELETE FROM requests WHERE id=?", (victim,))
        db.commit()
        db.close()
        problems = refusals(w)
        assert len(problems) == 1 and problems[0].startswith(LACKS), (victim, problems)
        put_list(w, before)
    assert refusals(w) == []


def test_a_decided_request_that_the_list_lacks_is_still_judged_by_the_older_rule_first(tmp_path):
    w = make(tmp_path)
    rid = w.ask(key=fresh_key())["request_id"]
    before = (w.dir / "requests.sqlite").read_bytes()
    w.approve(rid)
    put_list(w, before)
    problems = refusals(w)
    assert len(problems) == 1 and "disagrees with another approval record" in problems[0], problems


def test_a_profile_made_before_the_record_existed_starts_and_its_limit_is_the_old_one(tmp_path, monkeypatch):
    """No ledger of the old kind holds a record, so nothing new is checked: a list that lacks a waiting request starts (documented)."""
    with an_older_build(monkeypatch):
        w = make(tmp_path / "legacy")
        k = keys()
        w.ask(key=next(k))
        older = (w.dir / "requests.sqlite").read_bytes()
        w.ask(key=next(k))
        assert listed_ids(w) == []
        assert refusals(w) == []
        put_list(w, older)
        assert refusals(w) == [], "the limit: an older list lacking a request that was never recorded is not noticed"


def test_a_request_made_while_the_start_check_runs_is_not_called_a_lost_row(tmp_path, monkeypatch):
    """Another instance adds a request between the copy of the list and the reading of the ledger: the list is read again before it is judged."""
    w = make(tmp_path)
    k = keys()
    w.ask(key=next(k))
    older = (w.dir / "requests.sqlite").read_bytes()
    w.ask(key=next(k))
    current = (w.dir / "requests.sqlite").read_bytes()
    put_list(w, older)                                           # what the first copy of the list sees
    read_ledger = approval_stores._read_ledger

    def and_meanwhile(path):
        out = read_ledger(path)
        put_list(w, current)                                     # by now the list holds everything the ledger just showed
        return out
    monkeypatch.setattr(approval_stores, "_read_ledger", and_meanwhile)
    assert refusals(w) == []


# ── while the service runs ───────────────────────────────────────────────────────────────────────────────────
def test_a_list_that_loses_a_recorded_request_while_running_takes_no_decision_and_the_request_stays_waiting(tmp_path):
    w = make(tmp_path)
    k = keys()
    keep, lose = w.ask(key=next(k))["request_id"], w.ask(key=next(k))["request_id"]
    assert w.writes.records_problem(verify_ledger=True) == ""
    db = sqlite3.connect(w.dir / "requests.sqlite")
    db.execute("DELETE FROM requests WHERE id=?", (lose,))
    db.commit()
    db.close()
    why = w.writes.records_problem(verify_ledger=True)
    assert why == "requests.sqlite does not hold 1 request(s) that events.jsonl records as added to it", why
    assert w.writes.records_problem() == "", "the cheap check the screens use never reads the ledger: only a decision does"
    before = (digest_of(w.dir / "requests.sqlite"), digest_of(w.dir / "events.jsonl"))
    with pytest.raises(WriteError) as refused:
        w.approve(keep)
    assert refused.value.code == "unavailable" and "records as added to it" in refused.value.detail
    assert states(w) == {keep: "pending"} and w.apps.posts == []
    assert (digest_of(w.dir / "requests.sqlite"), digest_of(w.dir / "events.jsonl")) == before, "a refused decision wrote nothing"


def test_a_request_without_a_record_that_vanishes_while_running_is_not_noticed_as_at_the_start(tmp_path, monkeypatch):
    with an_older_build(monkeypatch):
        w = make(tmp_path)
        k = keys()
        keep, lose = w.ask(key=next(k))["request_id"], w.ask(key=next(k))["request_id"]
        db = sqlite3.connect(w.dir / "requests.sqlite")
        db.execute("DELETE FROM requests WHERE id=?", (lose,))
        db.commit()
        db.close()
        assert w.writes.records_problem(verify_ledger=True) == ""


def test_a_request_made_by_another_instance_between_the_two_reads_is_not_a_lost_row(tmp_path):
    from agentic_os.approval_stores import live_problem
    w = make(tmp_path)
    rid = w.ask(key=fresh_key())["request_id"]
    other = {"calls": 0}

    def listed():                                                # the first read, before the ledger, does not have the row yet; the second does
        other["calls"] += 1
        return {} if other["calls"] == 1 else {rid: "pending"}
    why = live_problem(requests=str(w.dir / "requests.sqlite"), ledger=str(w.dir / "events.jsonl"), ledger_bytes=1,
                       verify_ledger=True, listed=listed)
    assert why == "" and other["calls"] == 2


# ── adoption: requests that were waiting before this change ─────────────────────────────────────────────────────
def waiting_before_the_change(tmp_path, monkeypatch, how_many=2):
    """A profile made by the older build: ``how_many`` requests waiting, one approved, one rejected, none of them recorded as listed."""
    with an_older_build(monkeypatch):
        w = make(tmp_path)
        k = keys()
        approved, rejected = w.ask(key=next(k))["request_id"], w.ask(key=next(k))["request_id"]
        w.approve(approved)
        w.approve(rejected, approve=False)
        waiting = [w.ask(key=next(k))["request_id"] for _ in range(how_many)]
    assert listed_ids(w) == [] and refusals(w) == []
    return w, approved, rejected, waiting


def test_adoption_gives_each_waiting_request_its_record_and_an_older_list_is_then_refused(tmp_path, monkeypatch):
    w, approved, rejected, waiting = waiting_before_the_change(tmp_path, monkeypatch)
    rows_before = table(w)
    restarted = w.start()                                       # construction adopts
    assert sorted(listed_ids(w)) == sorted(waiting), "only the waiting ones: not the approved or the rejected one"
    assert table(w) == rows_before, "adoption changed no row, and made none"
    assert all(r["adopted"] is True for r in (e.payload for e in ledger(w) if e.type == LISTED))
    assert refusals(w) == []
    # the B06 scenario for a request that was waiting at the upgrade: the list from before it is now refused
    older = (w.dir / "requests.sqlite").read_bytes()
    db = sqlite3.connect(w.dir / "requests.sqlite")
    db.execute("DELETE FROM requests WHERE id=?", (waiting[1],))
    db.commit()
    db.close()
    problems = refusals(w)
    assert len(problems) == 1 and problems[0].startswith(LACKS), problems
    put_list(w, older)
    assert refusals(w) == [] and restarted.get(waiting[0])["state"] == "pending"


def test_adoption_confers_no_authorization_the_request_stays_waiting_and_only_a_person_can_decide_it(tmp_path, monkeypatch):
    w, approved, rejected, waiting = waiting_before_the_change(tmp_path, monkeypatch, how_many=1)
    before_types = {m: types_of(w, m) for m in (approved, rejected, waiting[0])}
    rows_before, posted = table(w), len(w.apps.posts)
    restarted = w.start()
    after_types = {m: types_of(w, m) for m in before_types}
    assert after_types[waiting[0]] == before_types[waiting[0]] + [LISTED], "the one thing written is the one record"
    assert after_types[approved] == before_types[approved] and after_types[rejected] == before_types[rejected]
    assert not any(t in ("ApprovalGranted", "ApprovalRejected", "NodeResumed", "NodeSkipped", "NodeDispatched") for t in after_types[waiting[0]])
    assert table(w) == rows_before and len(w.apps.posts) == posted, "nothing was run, and no row changed"
    row = restarted.get(waiting[0], for_approver=True)
    assert row["state"] == "pending" and restarted.runtime.repo.pending_human(waiting[0]) is not None
    # without a person's decision it does not run, however often the service starts
    for _ in range(3):
        w.start()
    assert len(w.apps.posts) == posted and states(w)[waiting[0]] == "pending"
    # an agent, the requester, or an unidentified name still cannot decide it
    for who in ("agent:a1", "", "approver:acme"):
        with pytest.raises(WriteError):
            restarted.decide(waiting[0], approve=True, digest=row["digest"], approver=who, tenant="acme", principal=None)
    assert states(w)[waiting[0]] == "pending" and len(w.apps.posts) == posted
    done = w.approve(waiting[0], writes=restarted)                # a verified person's decision still works, once
    assert done["state"] == "executed_verified" and len(w.apps.posts) == posted + 1


def test_adoption_of_a_request_that_is_already_decided_does_nothing(tmp_path, monkeypatch):
    w, approved, rejected, waiting = waiting_before_the_change(tmp_path, monkeypatch, how_many=0)
    ledger_before, rows_before = digest_of(w.dir / "events.jsonl"), table(w)
    assert states(w) == {approved: "executed_verified", rejected: "rejected"}
    restarted = w.start()
    assert restarted.adopt_waiting() == 0
    assert digest_of(w.dir / "events.jsonl") == ledger_before, "the ledger is byte for byte what it was"
    assert table(w) == rows_before and listed_ids(w) == []
    # a row whose state still says waiting although the ledger shows a decision is not a waiting request: it is a damaged list, and is not adopted
    db = sqlite3.connect(w.dir / "requests.sqlite")
    db.execute("UPDATE requests SET state='pending' WHERE id=?", (approved,))
    db.commit()
    db.close()
    other = w.start()
    assert other.adopt_waiting() == 0 and listed_ids(w) == []
    assert digest_of(w.dir / "events.jsonl") == ledger_before


def test_adoption_leaves_alone_a_request_that_is_no_longer_waiting_even_when_its_gate_is_still_open_in_the_ledger(tmp_path, monkeypatch):
    """An expired request (a list-only state: the ledger never hears of it) still looks parked in the ledger. It is not waiting, so it is not adopted."""
    w, approved, rejected, waiting = waiting_before_the_change(tmp_path, monkeypatch, how_many=3)
    for rid, state in zip(waiting[:2], ("expired", "outcome_unknown")):
        _sql(w, "UPDATE requests SET state=? WHERE id=?", state, rid)
    rows_before = table(w)
    w.start()
    assert listed_ids(w) == [waiting[2]], "only the one that is waiting"
    assert table(w) == rows_before and refusals(w) == []


def test_adoption_does_not_run_on_a_store_that_is_damaged_and_writes_nothing(tmp_path, monkeypatch):
    damage = {
        "a decided request the list lost": lambda w, ids: _sql(w, "DELETE FROM requests WHERE id=?", ids["approved"]),
        "a decided request the list shows as waiting again": lambda w, ids: _sql(w, "UPDATE requests SET state='pending' WHERE id=?", ids["rejected"]),
        "a decision the ledger lacks": lambda w, ids: _sql(w, "UPDATE requests SET state='rejected' WHERE id=?", ids["waiting"]),
        "a row the ledger has no record of": lambda w, ids: _sql(w, "INSERT INTO requests(id,tenant,requester,action,app,idem,digest,intent,preview,created,expires,state)"
                                                                    " VALUES('stranger','acme','agent:a1','erp.request_comment','erp','k','d','i','p',1,2,'pending')"),
    }
    for name, hurt in damage.items():
        w, approved, rejected, waiting = waiting_before_the_change(tmp_path / name.replace(" ", "-"), monkeypatch, how_many=2)
        hurt(w, {"approved": approved, "rejected": rejected, "waiting": waiting[0]})      # the other request is still waiting, and is not adopted
        ledger_before, rows_before = digest_of(w.dir / "events.jsonl"), table(w)
        w.start()
        assert listed_ids(w) == [], name
        assert digest_of(w.dir / "events.jsonl") == ledger_before and table(w) == rows_before, name


def _sql(w: World, sql: str, *args) -> None:
    db = sqlite3.connect(w.dir / "requests.sqlite")
    db.execute(sql, args)
    db.commit()
    db.close()


def test_adoption_does_not_run_when_a_record_the_service_decides_from_is_not_usable(tmp_path, monkeypatch):
    w, approved, rejected, waiting = waiting_before_the_change(tmp_path, monkeypatch, how_many=1)
    (w.dir / "events.jsonl.anchor").write_bytes(b"\xedgarbage")
    before = digest_of(w.dir / "events.jsonl")
    try:
        w.start()
    except Exception:  # noqa: BLE001  (a ledger whose checkpoint is bad may stop the store from opening at all: also a refusal to write)
        pass
    assert digest_of(w.dir / "events.jsonl") == before and listed_ids(w) == []


def test_adoption_is_idempotent_a_second_and_third_start_write_nothing(tmp_path, monkeypatch):
    w, approved, rejected, waiting = waiting_before_the_change(tmp_path, monkeypatch, how_many=3)
    first = w.start()
    assert sorted(listed_ids(w)) == sorted(waiting)
    ledger_after_first, anchor_after_first, rows = digest_of(w.dir / "events.jsonl"), digest_of(w.dir / "events.jsonl.anchor"), table(w)
    for _ in range(2):
        again = w.start()
        assert again.adopt_waiting() == 0 and first.adopt_waiting() == 0
    assert digest_of(w.dir / "events.jsonl") == ledger_after_first and digest_of(w.dir / "events.jsonl.anchor") == anchor_after_first
    assert table(w) == rows and len(listed_ids(w)) == 3, "one record per request, however often the service starts"


def test_a_start_that_stops_in_the_middle_of_adoption_is_finished_by_the_next_and_the_profile_is_never_refused(tmp_path, monkeypatch):
    w, approved, rejected, waiting = waiting_before_the_change(tmp_path, monkeypatch, how_many=3)
    rows_before = table(w)
    with monkeypatch.context() as m:
        m.setattr(GovernedWrites, "adopt_waiting", lambda self: 0)
        dying = w.start()
    real = dying.runtime.store.append
    appended = []

    def dies_at_the_second(type, mission_id, payload):
        if type == LISTED and len(appended) == 1:
            raise Died()
        out = real(type, mission_id, payload)
        if type == LISTED:
            appended.append(mission_id)
        return out
    monkeypatch.setattr(dying.runtime.store, "append", dies_at_the_second)
    with pytest.raises(Died):
        dying.adopt_waiting()
    assert len(listed_ids(w)) == 1 and refusals(w) == [], "half adopted is a healthy profile"
    assert table(w) == rows_before
    w.start()                                                       # the next start does the rest
    assert sorted(listed_ids(w)) == sorted(waiting) and refusals(w) == []
    w.start()
    assert len(listed_ids(w)) == 3


def test_a_torn_record_left_by_a_stop_in_the_middle_of_adoption_is_allowed_kept_and_adoption_goes_on(tmp_path, monkeypatch):
    w, approved, rejected, waiting = waiting_before_the_change(tmp_path, monkeypatch, how_many=2)
    with monkeypatch.context() as m:
        m.setattr(GovernedWrites, "adopt_waiting", lambda self: 0)
        w.start()
    with open(w.dir / "events.jsonl", "ab") as fh:                  # the first record of the adoption, cut in the middle of the write
        fh.write(b'{"seq": 999, "ts": 1.0, "type": "RequestListed", "mission_id": "' + waiting[0].encode() + b'", "payl')
    found = approval_stores.inspect_startup(start_env(w), lock_wait_s=0.5)
    assert found.problems == [] and any("unfinished record" in n for n in found.notes), "an unfinished last record is not a refusal"
    w.start()
    assert sorted(listed_ids(w)) == sorted(waiting) and refusals(w) == []


def test_a_ledger_that_cannot_be_written_stops_adoption_without_an_error_and_without_a_change(tmp_path, monkeypatch):
    w, approved, rejected, waiting = waiting_before_the_change(tmp_path, monkeypatch, how_many=2)
    with monkeypatch.context() as m:
        m.setattr(GovernedWrites, "adopt_waiting", lambda self: 0)
        again = w.start()
    monkeypatch.setattr(again.runtime.store, "append", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    before = digest_of(w.dir / "events.jsonl")
    assert again.adopt_waiting() == 0
    assert digest_of(w.dir / "events.jsonl") == before and refusals(w) == []


def test_a_first_start_and_an_empty_profile_adopt_nothing_and_make_no_ledger(tmp_path):
    w = make(tmp_path)
    assert not (w.dir / "events.jsonl").exists() and w.writes.adopt_waiting() == 0 and not (w.dir / "events.jsonl").exists()


# ── a ledger that was deleted while requests exist ──────────────────────────────────────────────────────────
def test_a_ledger_deleted_while_requests_exist_is_refused_whether_or_not_its_checkpoint_goes_too(tmp_path):
    for also_checkpoint in (False, True):
        w = make(tmp_path / f"c{int(also_checkpoint)}")
        third, _ = build_b06(w)
        assert refusals(w) == []
        (w.dir / "events.jsonl").unlink()
        if also_checkpoint:
            (w.dir / "events.jsonl.anchor").unlink()
        found = approval_stores.inspect_startup(start_env(w), lock_wait_s=0.5).problems
        assert [(p.store, p.kind) for p in found] == [(approval_stores.LEDGER, approval_stores.MISSING)], (also_checkpoint, [p.says() for p in found])
        assert "although other records show it was in use" in found[0].says()
        assert not (w.dir / "events.jsonl").exists(), "nothing was made again"
        assert [p.says() for p in approval_stores.inspect_startup(start_env(w), lock_wait_s=0.5).problems] == [found[0].says()], \
            "starting again gives the same answer"
        assert not (w.dir / "events.jsonl").exists(), "and still nothing was made again"


def test_a_ledger_deleted_while_the_service_runs_is_unavailable_not_empty_and_no_decision_is_taken(tmp_path):
    w = make(tmp_path)
    rid = w.ask(key=fresh_key())["request_id"]
    (w.dir / "events.jsonl").unlink()
    assert w.writes.records_problem() == "events.jsonl is missing"
    with pytest.raises(WriteError) as refused:
        w.approve(rid)
    assert refused.value.code == "unavailable" and "events.jsonl is missing" in refused.value.detail
    assert states(w) == {rid: "pending"} and w.apps.posts == []


def test_a_service_started_on_a_deleted_ledger_makes_no_new_one_and_adopts_nothing(tmp_path):
    """Without the packaged start check (which refuses first), constructing the service over a deleted ledger must not write a new one: a ledger
    made again, with only a record of adopted requests in it, would look like a first start to every later check."""
    w = make(tmp_path)
    build_b06(w)
    (w.dir / "events.jsonl").unlink()
    (w.dir / "events.jsonl.anchor").unlink()
    restarted = w.start()
    assert restarted.adopt_waiting() == 0 and not (w.dir / "events.jsonl").exists() and not (w.dir / "events.jsonl.anchor").exists()
