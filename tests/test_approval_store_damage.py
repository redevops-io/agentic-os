"""A damaged or unusable approval record: the packaged service says so, starts nothing, and changes nothing (agentic_os/approval_stores.py).

Found by an independent retest of the desktop 0.1.9 prerelease: with a damaged or unreadable approval store the service did not start and printed
a crash trace. Reproducing it showed more: with ``requests.sqlite`` empty or missing the service started and said "Nothing needs you right now"
while a request was waiting, and an empty or missing ``replay.db`` (used single-use authorizations) was silently made again.

Each case here runs the real packaged entry (``packaging/sidecar_main.py serve``) the way the launcher does, on a throwaway profile that has one
request waiting and one rejected, all made through the app's own routes. For each damaged record: the service refuses, twice in a row, with a
diagnostic on the launcher's channel and on stderr; every file under the profile's state folder is byte for byte what it was (nothing repaired,
re-created or removed); and where the cause can be undone, the same request is waiting afterwards.

The second half damages the records while the service runs: nothing is decided, and the pending reader does not answer from a bad record.
Waits are on a condition (a line, an exit, a lock held), each with a timeout; nothing here sleeps.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import queue
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from agentic_os.desktop_profile import state_dir

REPO = Path(__file__).resolve().parent.parent
ENTRY = REPO / "packaging" / "sidecar_main.py"
START_S, EXIT_S, HTTP_S = 120.0, 60.0, 60.0
WINDOWS = os.name == "nt"
# what the packaged service promises, written out here: the module that keeps the promise is imported only by the tests that call it
RECORD_SET = ("requests.sqlite", "events.jsonl", "events.jsonl.anchor", "proposals.sqlite")
DOC = "docs/APPROVAL_STORE_RECOVERY.md"
ROOT_USER = hasattr(os, "geteuid") and os.geteuid() == 0


# ── the packaged service, driven as the launcher drives it ───────────────────────────────────────────────────
def child_env(home: Path) -> dict:
    """An allowlist: what the interpreter needs on this system, and a home that is the throwaway profile. No credential is inherited."""
    keep = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR", "LANG")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update({"HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home / "AppData" / "Local"), "PYTHONPATH": str(REPO),
                "PYTHONDONTWRITEBYTECODE": "1", "AGENTIC_OS_SKIP_UI_FETCH": "1", "PROJECTS_PORT": "0", "PROJECTS_HOST": "127.0.0.1",
                "AGENTIC_OS_HANDOFF": "stdout", "AGENTIC_OS_HANDOFF_LAUNCH_CODE": "1"})
    return env


def records_root(home: Path) -> Path:
    return Path(state_dir(child_env(home), str(home), sys.platform))


class Sidecar:
    """One start. ``record`` is the one line the service sends the launcher: ``ready``, or ``error``; None when it ended without one."""

    def __init__(self, home: Path, entry: Path = ENTRY, extra: "dict | None" = None) -> None:
        self.proc = subprocess.Popen([sys.executable, str(entry), "serve", "--exit-on-stdin-eof"], env={**child_env(home), **(extra or {})},
                                     cwd=str(REPO), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._first: "queue.Queue[bytes]" = queue.Queue()
        self._err: list = []
        self._threads = [threading.Thread(target=self._stdout, daemon=True), threading.Thread(target=self._stderr, daemon=True)]
        for t in self._threads:
            t.start()
        try:
            line = self._first.get(timeout=START_S)
        except queue.Empty:
            self.proc.kill()
            pytest.fail(f"the service sent no hand-off line within {START_S:.0f} s:\n{self.stderr()}")
        self.record = json.loads(line) if line.strip() else None

    def _stdout(self) -> None:
        self._first.put(self.proc.stdout.readline())             # the hand-off line, or b"" when the process ended without one
        for _ in iter(self.proc.stdout.readline, b""):
            pass

    def _stderr(self) -> None:
        for line in iter(self.proc.stderr.readline, b""):
            self._err.append(line.decode("utf-8", "replace"))

    def stderr(self) -> str:
        return "".join(self._err).replace("\r\n", "\n")

    @property
    def ready(self) -> bool:
        return bool(self.record) and self.record.get("event") == "ready"

    def ended(self) -> int:
        code = self.proc.wait(timeout=EXIT_S)
        for t in self._threads:
            t.join(timeout=EXIT_S)
        return code

    def stop(self) -> None:
        with contextlib.suppress(OSError):
            self.proc.stdin.close()                              # the launcher's way of stopping it
        try:
            self.ended()
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=EXIT_S)

    # ── the person at the app, and an agent ──
    def call(self, path: str, body=None, headers=None):
        base = f"http://127.0.0.1:{self.record['port']}"
        headers = dict(headers or {})
        if "Authorization" not in headers:
            headers["Origin"] = base                             # the app's own page sends it; an agent's bridge does not
        req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                     method="GET" if body is None else "POST", headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_S) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()[:600]

    def sign_in(self) -> dict:
        status, j = self.call("/api/local/session", {"code": self.record["launch_code"]})
        assert status == 200, j
        return {"X-Agentic-Session": j["session_token"], "X-Agentic-CSRF": j["csrf_token"]}


@contextlib.contextmanager
def running(home: Path):
    s = Sidecar(home)
    try:
        assert s.ready, f"the service did not start: {s.record}\n{s.stderr()}"
        yield s
    finally:
        s.stop()


def waiting(home: Path) -> "tuple[list, str]":
    """Start, ask what waits, stop."""
    with running(home) as s:
        status, a = s.call("/api/approvals", headers=s.sign_in())
        assert status == 200, a
        return [c["id"] for c in a["waiting"]], a["status"]["state"]


def definition(app_id: str) -> dict:
    return {"schema": "aos.app-definition/v1", "id": app_id, "name": app_id, "version": 1, "summary": "Example data.", "capabilities": [],
            "state": {"collections": [{"name": "notes", "max_records": 5, "fields": [{"name": "text", "type": "text", "required": True}]}]},
            "views": [{"id": "main", "title": "Notes", "blocks": [{"type": "records", "collection": "notes", "columns": ["text"]}]}]}


class Seed:
    def __init__(self, home: Path, pending: str, requests_before_rejection: bytes, agent_token: str, rejected_app: str) -> None:
        self.home, self.pending, self.requests_before_rejection = home, pending, requests_before_rejection
        self.agent_token, self.rejected_app = agent_token, rejected_app                  # the token file's name, and what was rejected


@pytest.fixture(scope="module")
def seed(tmp_path_factory) -> Seed:
    """A profile made by the packaged entry itself: an agent connected, one request rejected, one waiting."""
    home = tmp_path_factory.mktemp("seed") / "home"
    home.mkdir()
    with running(home) as s:
        person = s.sign_in()
        status, made = s.call("/api/local-agents", {"name": "test agent", "grants": ["apps.use", "apps.install"], "days": 30}, person)
        assert status == 200, made
        token = Path(made["token_file"]).read_text().strip()
        for app_id in ("first-notes", "second-notes"):
            status, out = s.call("/api/agent-gateway/capabilities/apps.request_install/invoke",
                                 {"definition": definition(app_id), "idempotency_key": "seed-" + app_id},
                                 {"Authorization": "Bearer " + token})
            assert status == 200 and out["status"] == "ok", out
        before = (records_root(home) / "writes" / "requests.sqlite").read_bytes()
        _, a = s.call("/api/approvals", headers=person)
        assert len(a["waiting"]) == 2, a
        card = a["waiting"][0]
        rejected_app = next(i for i in ("first-notes", "second-notes") if i in card["title"])
        status, out = s.call(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": "reject", "digest": card["digest"]}, person)
        assert status == 200, out
        _, a = s.call("/api/approvals", headers=person)
        assert len(a["waiting"]) == 1
        pending = a["waiting"][0]["id"]
    assert waiting(home) == ([pending], "ok")
    return Seed(home, pending, before, Path(made["token_file"]).name, rejected_app)


@pytest.fixture
def profile(seed, tmp_path) -> Path:
    home = tmp_path / "home"
    shutil.copytree(seed.home, home)
    return home


def snapshot(home: Path) -> dict:
    """Every file and folder under the state folder, by content. ``-shm`` is SQLite's rebuildable index of a ``-wal``, not data."""
    root, out = records_root(home), {}
    for p in sorted(root.rglob("*")):
        if p.name.endswith("-shm"):
            continue
        out[p.relative_to(root).as_posix()] = "folder" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
    assert out
    return out


# ── the damage ───────────────────────────────────────────────────────────────────────────────────────────────
def _drop_logs(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def garbage(path: Path) -> None:
    _drop_logs(path)
    path.write_bytes(hashlib.sha256(b"garbage").digest() * 256)


def truncated(path: Path) -> None:
    if path.name.endswith((".db", ".sqlite", ".usage")):
        db = sqlite3.connect(path)                              # fold the log in first, so that real content is cut
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])


def empty(path: Path) -> None:
    _drop_logs(path)
    path.write_bytes(b"")


def missing(path: Path) -> None:
    _drop_logs(path)
    path.unlink()


def directory(path: Path) -> None:
    _drop_logs(path)
    path.unlink()
    path.mkdir()


def other_format(path: Path) -> None:
    _drop_logs(path)
    if path.name.endswith((".db", ".sqlite", ".usage")):
        path.unlink()
        db = sqlite3.connect(path)
        for table in ("requests", "proposals", "used_nonces", "envelopes", "epochs", "revoked", "usage", "hits", "leases"):
            db.execute(f"CREATE TABLE {table} (something_else TEXT)")
        db.commit()
        db.close()
    elif path.name == "events.jsonl":
        path.write_text('{"kind": "another-format", "version": 9}\n')
    else:                                                       # a checkpoint of another version
        path.write_text('{"version": 99, "count": 1, "head": "x"}\n')


def partial_last_record(path: Path) -> None:
    """The last record, which the checkpoint vouches for, cut in half."""
    data = path.read_bytes()
    last = data.rstrip(b"\n").rfind(b"\n") + 1
    path.write_bytes(data[: last + (len(data) - last) // 2])


@contextlib.contextmanager
def unreadable(path: Path):
    """POSIX: no permission. Windows: held open by another handle that shares nothing, as a backup or antivirus program can."""
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create.restype = wintypes.HANDLE
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        handle = create(str(path), 0x80000000, 0, None, 3, 0x80, None)         # GENERIC_READ, share nothing, OPEN_EXISTING
        assert handle != wintypes.HANDLE(-1).value, ctypes.get_last_error()
        try:
            yield
        finally:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))
    else:
        if ROOT_USER:
            pytest.skip("permissions do not stop root")
        mode = stat.S_IMODE(path.stat().st_mode)
        path.chmod(0)
        try:
            yield
        finally:
            path.chmod(mode)


@contextlib.contextmanager
def read_only(path: Path):
    if ROOT_USER:
        pytest.skip("permissions do not stop root")
    mode = stat.S_IMODE(path.stat().st_mode)
    path.chmod(stat.S_IREAD)
    try:
        yield
    finally:
        path.chmod(mode | stat.S_IWRITE)


_HOLD = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA locking_mode=EXCLUSIVE")
db.execute("BEGIN EXCLUSIVE")
db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
print("held", flush=True)
sys.stdin.read()
"""


@contextlib.contextmanager
def locked(path: Path):
    """Another program holds the database exclusively. It is another PROCESS, and it is killed, not closed, so that releasing writes nothing."""
    holder = subprocess.Popen([sys.executable, "-c", _HOLD, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        line: "queue.Queue[bytes]" = queue.Queue()
        threading.Thread(target=lambda: line.put(holder.stdout.readline()), daemon=True).start()
        assert line.get(timeout=EXIT_S).strip() == b"held"
        yield
    finally:
        holder.kill()
        holder.wait(timeout=EXIT_S)


SQLITE = ["writes/requests.sqlite", "writes/proposals.sqlite", "replay.db", "authority.db", "authority.db.usage"]
CHECKPOINTS = ["writes/events.jsonl.anchor", "authority.db.chain"]
LEDGER = "writes/events.jsonl"

#: (damage, what the diagnostic says about that file)
CONTENT = {
    **{(s, d): says for s in SQLITE for d, says in (
        (garbage, "not a readable database"), (truncated, "damaged or cut short"), (empty, "the file is empty, although"),
        (missing, "the file is missing, although"), (directory, "not a file"), (other_format, "not in a format"))},
    **{(c, d): says for c in CHECKPOINTS for d, says in (
        (garbage, "damaged or cut short"), (truncated, "damaged or cut short"), (empty, "damaged or cut short"),
        (missing, "the file is missing, although"), (directory, "not a file"), (other_format, "damaged or cut short"))},
    (LEDGER, garbage): "damaged or cut short", (LEDGER, truncated): "damaged or cut short", (LEDGER, empty): "damaged or cut short",
    (LEDGER, missing): "the file is missing, although", (LEDGER, directory): "not a file", (LEDGER, other_format): "not in a format",
    (LEDGER, partial_last_record): "damaged or cut short",
}
ALL = SQLITE + CHECKPOINTS + [LEDGER]
CAUSES = {**{(s, unreadable): "cannot be read" for s in ALL}, **{(s, read_only): "cannot be written" for s in ALL},
          **{(s, locked): "holding it locked" for s in SQLITE}}


def ids(cases) -> list:
    return [f"{store.split('/')[-1]}-{damage.__name__}" for store, damage in cases]


def refused(home: Path) -> "tuple[str, str]":
    """Start once and require a refusal. Returns (the report on the launcher's channel, stderr)."""
    s = Sidecar(home)
    if s.ready:
        status, a = s.call("/api/approvals", headers=s.sign_in())
        s.stop()
        pytest.fail(f"the service started over a damaged record; it said: {a['status'] if status == 200 else a}")
    code = s.ended()
    err = s.stderr()
    assert s.record is not None, f"no diagnostic reached the launcher (exit {code}):\n{err[-1500:]}"
    assert code == 1
    assert s.record["v"] == 1 and s.record["event"] == "error" and s.record["code"] == "approval_store_unusable"
    assert set(s.record) == {"v", "event", "code", "detail", "report"}           # no port, no secret, no launch code
    assert 0 < len(s.record["detail"]) <= 200
    assert "Traceback" not in err and "unhandled exception" not in err, err
    assert s.record["report"] in err, "stderr says what the launcher is told"
    assert "#lc=" not in err
    return s.record["report"], err


def assert_diagnostic(report: str, target: Path, says: str) -> None:
    assert report.startswith(("Agentic Apps did not start: the saved approval records are damaged or cannot be used.",
                              "Agentic Apps did not start: a saved data file is damaged or cannot be used."))
    wrong = report.split("What is wrong:")[1].split("What was not done:")[0]
    named = [ln for ln in wrong.splitlines() if ln.startswith(f"- {target.name} (")]
    assert named, f"{target.name} is not named in:\n{wrong}"                      # what
    assert says in named[0], named[0]
    assert [ln for ln in wrong.splitlines() if ln.startswith("- ")] == named, f"a healthy record is blamed too:\n{wrong}"
    assert f"Where: {target}" in wrong, wrong                                    # where
    not_done = report.split("What was not done:")[1].split("What you can do:")[0]  # what was not done
    for words in ("Nothing was started", "No change was approved, rejected or run", "repaired, replaced or deleted", "no new empty one",
                  "do not assume that nothing is"):
        assert words in not_done, words
    assert "nothing needs you" not in report.lower()
    assert report.split("What you can do:")[1].strip(), "what the person can do"
    assert DOC in report


@pytest.mark.parametrize("store,damage", list(CONTENT), ids=ids(CONTENT))
def test_a_damaged_record_is_reported_and_nothing_is_changed_across_a_restart(profile, seed, store, damage):
    target = records_root(profile) / store
    with_logs = [Path(str(target) + s) for s in ("", "-wal", "-journal")]       # a database is its file AND its log
    originals = {p: p.read_bytes() for p in with_logs if p.is_file()}
    damage(target)
    before = snapshot(profile)
    for _start in (1, 2):                                       # fail closed, and the same after a restart
        report, _ = refused(profile)
        assert_diagnostic(report, target, CONTENT[(store, damage)])
        advice = report.split("What you can do:")[1]
        for words in ("copy this whole folder", "restore all of it together", "never a single file", "You lose", "every change waiting",
                      "A proposal you rejected can then come back as a new one", "it runs only if you approve it", "depends on the operation",
                      "only application installs were tested", "MOVE into it (never delete)"):
            assert words in advice, words
        assert snapshot(profile) == before, "a file changed, appeared or disappeared"
    if damage is garbage:                                       # nothing else was touched: with that record put back, the request waits
        _drop_logs(target)
        for path, data in originals.items():
            path.write_bytes(data)
        assert waiting(profile) == ([seed.pending], "ok")


@pytest.mark.parametrize("store,cause", list(CAUSES), ids=ids(CAUSES))
def test_a_cause_outside_the_file_is_reported_changes_nothing_and_once_gone_the_request_still_waits(profile, seed, store, cause):
    target = records_root(profile) / store
    before = snapshot(profile)
    during = None
    if cause is locked:                                         # the holder is another process, so the files can be read while it holds
        with cause(target):
            during = snapshot(profile)
            for _start in (1, 2):
                report, _ = refused(profile)
                assert_diagnostic(report, target, CAUSES[(store, cause)])
                assert "Nothing is lost" in report and "start new approval records" not in report
            assert snapshot(profile)[store] == during[store]
            assert snapshot(profile) == during
    else:
        with cause(target):
            for _start in (1, 2):
                report, _ = refused(profile)
                assert_diagnostic(report, target, CAUSES[(store, cause)])
                assert "Nothing is lost" in report and "start new approval records" not in report
        assert snapshot(profile) == before
    assert waiting(profile) == ([seed.pending], "ok"), "with the cause gone, the same request is waiting"


def test_a_file_where_the_records_folder_should_be(profile):
    folder = records_root(profile) / "writes"
    aside = folder.with_name("writes-aside")
    folder.rename(aside)
    folder.write_text("not a folder")
    before = snapshot(profile)
    for _start in (1, 2):
        report, _ = refused(profile)
        assert "there is a file where the folder should be" in report and f"Where: {folder}" in report
        assert snapshot(profile) == before


def test_a_list_older_than_the_ledger_would_offer_a_decided_request_again_and_is_refused(profile, seed):
    """The list from before the rejection, put back alone: it shows the rejected request as waiting. A used decision must not become usable."""
    target = records_root(profile) / "writes" / "requests.sqlite"
    _drop_logs(target)
    target.write_bytes(seed.requests_before_rejection)
    before = snapshot(profile)
    report, _ = refused(profile)
    assert_diagnostic(report, target, "disagrees with another approval record")
    assert "already decided" in report and snapshot(profile) == before


def test_a_cut_ledger_without_its_checkpoint_is_still_noticed(profile):
    ledger = records_root(profile) / "writes" / "events.jsonl"
    first_mission = json.loads(ledger.read_bytes().split(b"\n")[0])["mission_id"]
    kept = [ln for ln in ledger.read_bytes().split(b"\n") if ln and json.loads(ln)["mission_id"] == first_mission]
    ledger.write_bytes(b"\n".join(kept) + b"\n")
    Path(str(ledger) + ".anchor").unlink()
    before = snapshot(profile)
    report, _ = refused(profile)
    assert "events.jsonl.anchor" in report and snapshot(profile) == before


@pytest.mark.parametrize("with_checkpoint", [False, True], ids=["ledger-deleted", "ledger-and-checkpoint-deleted"])
def test_a_deleted_ledger_while_requests_exist_is_refused_nothing_is_made_again_and_putting_it_back_starts(profile, seed, with_checkpoint):
    """Regression coverage for removal, not only for cutting: the ledger (and, in the second case, its checkpoint) is deleted while the list still
    holds requests. The service does not start and does not make a ledger of its own, which would look like a first start; the files put back
    as they were, the same request waits."""
    writes = records_root(profile) / "writes"
    kept = {name: (writes / name).read_bytes() for name in ("events.jsonl", "events.jsonl.anchor")}
    (writes / "events.jsonl").unlink()
    if with_checkpoint:
        (writes / "events.jsonl.anchor").unlink()
    before = snapshot(profile)
    for _start in (1, 2):
        report, _ = refused(profile)
        assert_diagnostic(report, writes / "events.jsonl", "the file is missing, although other records show it was in use")
        assert not (writes / "events.jsonl").exists() and snapshot(profile) == before
    for name, data in kept.items():
        (writes / name).write_bytes(data)
    assert waiting(profile) == ([seed.pending], "ok")


def test_an_unfinished_last_record_is_kept_byte_for_byte_and_the_request_still_waits(profile, seed):
    """What a crash during an append leaves. The record was never acknowledged, so the service starts, as before; the bytes are kept first,
    because the next append removes them."""
    ledger = records_root(profile) / "writes" / "events.jsonl"
    with open(ledger, "ab") as fh:
        fh.write(b'{"seq": 999, "ts": 1.0, "type": "Torn", "mission_id": "m", "pay')
    torn = ledger.read_bytes()
    for _start in (1, 2):
        assert waiting(profile) == ([seed.pending], "ok")
        copies = list(ledger.parent.glob("events.jsonl.unfinished-*"))
        assert [c.read_bytes() for c in copies] == [torn]


def test_a_healthy_profile_and_a_second_instance_of_it_are_not_called_damaged(profile, seed):
    with running(profile) as first:
        assert first.ready
        assert waiting(profile) == ([seed.pending], "ok")
    assert waiting(profile) == ([seed.pending], "ok")


def test_a_first_start_and_empty_files_before_anything_was_ever_asked_start(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    assert waiting(home) == ([], "ok")
    assert waiting(home) == ([], "ok")
    root = records_root(home)
    for name in ("writes/requests.sqlite", "writes/proposals.sqlite", "replay.db"):      # as an interrupted first start can leave them
        empty(root / name)
    assert waiting(home) == ([], "ok")


# ── the manual path of docs/APPROVAL_STORE_RECOVERY.md ───────────────────────────────────────────────────────
def test_new_approval_records_take_an_explicit_move_of_the_whole_set_and_keep_the_damaged_original(profile, seed):
    writes = records_root(profile) / "writes"
    garbage(writes / "requests.sqlite")
    refused(profile)
    aside = writes / "damaged-kept"
    aside.mkdir()
    damaged = (writes / "requests.sqlite").read_bytes()
    (writes / "requests.sqlite").rename(aside / "requests.sqlite")
    report, _ = refused(profile)                                # moving only the damaged file does not make an empty one appear
    assert "requests.sqlite" in report and "the file is missing, although" in report
    assert not (writes / "requests.sqlite").exists()
    originals = {"requests.sqlite": damaged}
    for name in RECORD_SET[1:]:
        originals[name] = (writes / name).read_bytes()
        (writes / name).rename(aside / name)
    guards = {n: (records_root(profile) / n).read_bytes() for n in ("authority.db", "authority.db.chain")}
    assert waiting(profile) == ([], "ok")                       # the person's own action: new records, and the old request is gone from the app
    assert {n: (aside / n).read_bytes() for n in originals} == originals, "the originals are kept as they were"
    assert {n: (records_root(profile) / n).read_bytes() for n in guards} == guards, "what each agent may do is unchanged"
    assert (records_root(profile) / "replay.db").stat().st_size > 0

    # what the recovery document warns of: the rejected proposal, sent again with the same key, is NEW to these records, and only an approval runs it
    token = (records_root(profile) / "agents" / "tokens" / seed.agent_token).read_text().strip()
    with running(profile) as s:
        person = s.sign_in()

        def installed() -> list:
            status, out = s.call("/api/applications", headers=person)
            assert status == 200, out
            return [x["app_id"] for x in out["applications"]]
        status, out = s.call("/api/agent-gateway/capabilities/apps.request_install/invoke",
                             {"definition": definition(seed.rejected_app), "idempotency_key": "seed-" + seed.rejected_app},
                             {"Authorization": "Bearer " + token})
        assert status == 200 and out["status"] == "ok", out
        assert (out["output"]["replayed"], out["output"]["state"]) == (False, "pending"), out["output"]
        _, a = s.call("/api/approvals", headers=person)
        assert [c["id"] for c in a["waiting"]] == [out["output"]["request_id"]] and a["recent"] == []
        assert installed() == [], "nothing runs without an approval"
        card = a["waiting"][0]
        status, done = s.call(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": "approve", "digest": card["digest"]}, person)
        assert status == 200 and done["state"] == "executed_verified", done
        assert installed() == [seed.rejected_app]
    assert waiting(profile) == ([], "ok"), "the new records, used and then restarted, are not refused"


# ── a list that lacks what the ledger shows as decided ───────────────────────────────────────────────────────
class Later:
    """A profile with three requests, and the list as it was at two earlier moments."""

    def __init__(self, home: Path, waiting_id: str, after_first: bytes, after_second: bytes) -> None:
        self.home, self.waiting, self.after_first, self.after_second = home, waiting_id, after_first, after_second


@pytest.fixture(scope="module")
def later(tmp_path_factory) -> Later:
    """First request approved; the list copied. Second proposed and rejected; the list copied again. Third proposed and left waiting."""
    home = tmp_path_factory.mktemp("later") / "home"
    home.mkdir()
    listing = records_root(home) / "writes" / "requests.sqlite"
    with running(home) as s:
        person = s.sign_in()
        status, made = s.call("/api/local-agents", {"name": "test agent", "grants": ["apps.use", "apps.install"], "days": 30}, person)
        assert status == 200, made
        token = Path(made["token_file"]).read_text().strip()

        def propose_install(app_id: str) -> dict:
            status, out = s.call("/api/agent-gateway/capabilities/apps.request_install/invoke",
                                 {"definition": definition(app_id), "idempotency_key": "later-" + app_id}, {"Authorization": "Bearer " + token})
            assert status == 200 and out["status"] == "ok", out
            _, a = s.call("/api/approvals", headers=person)
            return next(c for c in a["waiting"] if c["id"] == out["output"]["request_id"])

        def decide(card: dict, decision: str) -> None:
            status, out = s.call(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": decision, "digest": card["digest"]}, person)
            assert status == 200, out
        decide(propose_install("first-notes"), "approve")
        after_first = listing.read_bytes()
        decide(propose_install("second-notes"), "reject")
        after_second = listing.read_bytes()
        third = propose_install("third-notes")["id"]
    return Later(home, third, after_first, after_second)


@pytest.fixture
def later_profile(later, tmp_path) -> Path:
    home = tmp_path / "home"
    shutil.copytree(later.home, home)
    return home


def put_back(target: Path, data: bytes) -> None:
    _drop_logs(target)
    target.write_bytes(data)


def test_a_list_that_lacks_a_decided_request_is_refused(later_profile, later):
    """The list from before the second and third requests. Without this check the service started, said nothing was waiting while the third
    request was, and let the rejected second one be proposed again as new."""
    target = records_root(later_profile) / "writes" / "requests.sqlite"
    current = target.read_bytes()
    put_back(target, later.after_first)
    before = snapshot(later_profile)
    for _start in (1, 2):
        report, _ = refused(later_profile)
        assert_diagnostic(report, target, "disagrees with another approval record")
        assert "the ledger shows 1 request(s) as approved or rejected that this list does not hold" in report
        assert "A proposal you rejected can then come back as a new one" in report and snapshot(later_profile) == before
    put_back(target, current)
    assert waiting(later_profile) == ([later.waiting], "ok")


def test_a_list_that_lacks_a_waiting_request_the_ledger_records_as_listed_is_refused(later_profile, later):
    """Black-box finding B06: the list from before the third request, which is still waiting, put back alone. The ledger records that its row was
    added to the list, so the older list is refused at the start: before, it started and said nothing was waiting."""
    target = records_root(later_profile) / "writes" / "requests.sqlite"
    current = target.read_bytes()
    put_back(target, later.after_second)
    before = snapshot(later_profile)
    for _start in (1, 2):
        report, _ = refused(later_profile)
        assert_diagnostic(report, target, "it lacks requests that the approval ledger records as already in it")
        assert "the ledger records 1 request(s) as added to this list that it does not hold" in report
        assert "put back the file you replaced" in report and snapshot(later_profile) == before
    put_back(target, current)
    assert waiting(later_profile) == ([later.waiting], "ok")


def without_listed_records(ledger: Path) -> None:
    """The ledger as a build from before ``RequestListed`` wrote it: every other record, in order, with the checkpoint made again."""
    from agentic_os.approval_stores import LISTED
    from agentic_os.mission.store import EventStore
    events = EventStore(str(ledger), strict=False).all()
    anchor = Path(str(ledger) + ".anchor")
    ledger.unlink()
    anchor.unlink(missing_ok=True)
    fresh = EventStore(str(ledger))
    for e in events:
        if e.type != LISTED:
            fresh.append(e.type, e.mission_id, e.payload)


def listed_in(home: Path) -> "list[dict]":
    from agentic_os.approval_stores import LISTED
    from agentic_os.mission.store import EventStore
    return [{"mission": e.mission_id, **e.payload} for e in EventStore(str(records_root(home) / "writes" / "events.jsonl"), strict=False).all()
            if e.type == LISTED]


def test_a_request_waiting_since_before_the_record_existed_is_adopted_at_the_next_start_and_then_the_older_list_is_refused(later_profile, later):
    """The upgrade case, end to end on the packaged service. The profile is made to look as a build without ``RequestListed`` left it. The
    older list lacking the waiting request starts (the documented limit); one ordinary start adopts the request that is waiting, and only that
    one; after that the same older list is refused."""
    target = records_root(later_profile) / "writes" / "requests.sqlite"
    ledger = records_root(later_profile) / "writes" / "events.jsonl"
    without_listed_records(ledger)
    assert listed_in(later_profile) == []
    current = target.read_bytes()
    put_back(target, later.after_second)
    assert waiting(later_profile) == ([], "ok"), "the limit: nothing was recorded for the waiting request, so its absence is not noticed"
    put_back(target, current)
    assert waiting(later_profile) == ([later.waiting], "ok")
    assert [r["mission"] for r in listed_in(later_profile)] == [later.waiting] and listed_in(later_profile)[0]["adopted"] is True
    settled = snapshot(later_profile)
    assert waiting(later_profile) == ([later.waiting], "ok")
    assert snapshot(later_profile) == settled, "a second start writes nothing: adoption is done"
    put_back(target, later.after_second)
    report, _ = refused(later_profile)
    assert_diagnostic(report, target, "it lacks requests that the approval ledger records as already in it")
    put_back(target, current)
    assert waiting(later_profile) == ([later.waiting], "ok")


def test_a_decision_taken_while_the_start_check_runs_is_not_called_a_disagreement(later_profile, later, monkeypatch):
    """Another instance decides between the copy of the list and the reading of the ledger: the list is read again before it is judged."""
    from agentic_os import approval_stores
    target = records_root(later_profile) / "writes" / "requests.sqlite"
    current = target.read_bytes()
    put_back(target, later.after_first)                       # what the first copy sees
    read_ledger = approval_stores._read_ledger

    def and_meanwhile(path):
        out = read_ledger(path)
        put_back(target, current)                             # by now the list holds everything the ledger just showed
        return out
    monkeypatch.setattr(approval_stores, "_read_ledger", and_meanwhile)
    assert approval_stores.inspect_startup(in_process_env(later_profile), lock_wait_s=0.5).problems == []


# ── the service killed at every step of making, approving and rejecting a request ─────────────────────────────
CRASH_ENTRY = REPO / "tests" / "_crash_entry.py"


@pytest.fixture(scope="module")
def crash_base(seed, tmp_path_factory) -> "tuple[Path, str]":
    """The seeded profile with one more waiting request: the one a decision is made on. The seed's own waiting request stays a bystander."""
    home = tmp_path_factory.mktemp("crash-base") / "home"
    shutil.copytree(seed.home, home)
    with running(home) as s:
        token = (records_root(home) / "agents" / "tokens" / seed.agent_token).read_text().strip()
        status, out = s.call("/api/agent-gateway/capabilities/apps.request_install/invoke",
                             {"definition": definition("target-notes"), "idempotency_key": "crash-target"}, {"Authorization": "Bearer " + token})
        assert status == 200 and out["status"] == "ok", out
    return home, out["output"]["request_id"]


def run_until_it_dies(home: Path, seed: Seed, operation: str, target: str, at: str) -> "list[str]":
    """One operation with the crash plan armed. ``at`` empty: it completes, and the steps it took are returned."""
    arm, log, plan = home.parent / "arm", home.parent / "steps.log", home.parent / "crash-plan.json"
    for p in (arm, log):
        p.unlink(missing_ok=True)
    plan.write_text(json.dumps({"arm": str(arm), "log": str(log), "at": at}))
    s = Sidecar(home, entry=CRASH_ENTRY, extra={"TEST_CRASH_PLAN": str(plan)})
    try:
        assert s.ready, f"{s.record}\n{s.stderr()}"
        person = s.sign_in()
        if operation == "create":
            token = (records_root(home) / "agents" / "tokens" / seed.agent_token).read_text().strip()
            path, body, headers = ("/api/agent-gateway/capabilities/apps.request_install/invoke",
                                   {"definition": definition("new-notes"), "idempotency_key": "crash-create"}, {"Authorization": "Bearer " + token})
        else:
            _, a = s.call("/api/approvals", headers=person)
            card = next(c for c in a["waiting"] if c["id"] == target)
            path, body, headers = f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": operation, "digest": card["digest"]}, person
        arm.write_text("armed")
        if at:
            with contextlib.suppress(Exception):             # the process dies while it answers
                s.call(path, body, headers)
            code = s.ended()
            assert code == 77, f"the crash at {at} did not happen (exit {code}):\n{s.stderr()[-1500:]}"
            return []
        status, out = s.call(path, body, headers)
        assert status == 200, out
        return log.read_text().splitlines()
    finally:
        s.stop()


def what_the_crash_left(home: Path) -> "tuple[dict, set, set, set]":
    """(rows of the list as {id: state}, requests in the ledger, requests the ledger shows as decided, requests the ledger records as added to
    the list), read independently of the check."""
    writes = records_root(home) / "writes"
    events = []
    for line in (writes / "events.jsonl").read_bytes().split(b"\n"):
        with contextlib.suppress(ValueError):                # an unfinished last record
            events.append(json.loads(line))
    copy = home.parent / "list-copy.sqlite"
    shutil.copyfile(writes / "requests.sqlite", copy)
    db = sqlite3.connect(copy)
    rows = dict(db.execute("SELECT id, state FROM requests").fetchall())
    db.close()
    copy.unlink()
    return (rows, {e["mission_id"] for e in events}, {e["mission_id"] for e in events if e["type"] in ("ApprovalGranted", "ApprovalRejected")},
            {e["mission_id"] for e in events if e["type"] == "RequestListed"})


@pytest.mark.parametrize("operation", ["create", "approve", "reject"])
def test_a_service_killed_at_any_step_starts_again_and_still_decides(seed, crash_base, tmp_path, operation):
    """Every durable step of the operation, and for each ledger append also half-written and written-but-not-checkpointed. After each death the
    packaged service must start, the bystander request must be decidable (the check before a decision), and a further start check must pass."""
    from agentic_os import approval_stores
    base, target = crash_base
    counting = tmp_path / "count" / "home"
    shutil.copytree(base, counting)
    steps = run_until_it_dies(counting, seed, operation, target, "")
    assert steps and any(s.startswith("ledger") for s in steps) and any(s.startswith("list") for s in steps), steps
    points = [("1:before", "before " + steps[0])]
    for n, name in enumerate(steps, 1):
        modes = ("torn", "unanchored", "after") if name.startswith("ledger") else ("after",)
        points += [(f"{n}:{mode}", f"{mode} {name}") for mode in modes]
    refusals, seen = [], set()
    for index, (at, label) in enumerate(points):
        home = tmp_path / f"p{index}" / "home"
        shutil.copytree(base, home)
        run_until_it_dies(home, seed, operation, target, at)
        rows, in_ledger, decided, marked = what_the_crash_left(home)
        assert decided <= set(rows), f"{label}: a crash left a DECIDED request that the list lacks: the check would lock the person out"
        assert marked <= set(rows), f"{label}: a crash left a request recorded as listed that the list lacks: the check would lock the person out"
        assert {r for r, state in rows.items() if state in approval_stores.DECIDED_STATES} <= decided, \
            f"{label}: a crash left a request in a decided state that the ledger has no decision for: the check would lock the person out"
        if rows.get(target) in approval_stores.DECIDED_STATES:
            seen.add("finished")
        if in_ledger - set(rows):
            seen.add("in the ledger, not in the list")
        if set(rows) - marked:
            seen.add("row committed, record of it not written")
        if target in decided and rows.get(target) == "deciding":
            seen.add("decision in the ledger, list not finished")
        if rows.get(target) == "deciding" and target not in decided:
            seen.add("claimed in the list, decision not in the ledger")
        s = Sidecar(home)
        try:
            if not s.ready:
                refusals.append((label, "did not start", (s.record or {}).get("report", s.stderr()[-600:])))
                continue
            person = s.sign_in()
            _, a = s.call("/api/approvals", headers=person)
            card = next(c for c in a["waiting"] if c["id"] == seed.pending)
            status, out = s.call(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": "reject", "digest": card["digest"]},
                                 person)
            if status != 200:
                refusals.append((label, f"decision refused with {status}", out))
        finally:
            s.stop()
        again = approval_stores.inspect_startup(in_process_env(home), lock_wait_s=0.5).problems
        if again:
            refusals.append((label, "refused at the next start", [p.says() for p in again]))
        after, _, _, now_marked = what_the_crash_left(home)
        waiting_now = {r for r, state in after.items() if state == "pending"}
        if not waiting_now <= now_marked:
            refusals.append((label, "a request still waiting has no record that its row exists, after a start", sorted(waiting_now - now_marked)))
    assert not refusals, f"{len(refusals)} of {len(points)} crash points over-refused: {refusals[:4]}"
    expected = {"create": {"in the ledger, not in the list", "row committed, record of it not written"},
                "approve": {"decision in the ledger, list not finished", "claimed in the list, decision not in the ledger", "finished"},
                "reject": {"decision in the ledger, list not finished", "claimed in the list, decision not in the ledger", "finished"}}[operation]
    assert expected <= seen, f"the sweep did not reach {expected - seen}: {steps}"
    if operation == "approve":
        assert "execute install" in steps


# ── a full disk ──────────────────────────────────────────────────────────────────────────────────────────────
def in_process_env(home: Path) -> dict:
    root = records_root(home)
    return {"AGENTIC_OS_WRITES_DIR": str(root / "writes"), "AGENTIC_OS_REPLAY_DB": str(root / "replay.db"),
            "AGENTIC_OS_AUTHORITY_DB": str(root / "authority.db"), "AGENTIC_OS_APPS": "1",
            "AGENTIC_OS_DASHBOARDS_DIR": str(root / "dashboards")}


def no_space(*_a, **_k):
    raise OSError(errno.ENOSPC, "No space left on device")


def test_no_space_to_check_the_records_is_said_so_and_never_called_damage(profile, monkeypatch):
    from agentic_os import approval_stores
    before = snapshot(profile)
    monkeypatch.setattr(approval_stores.shutil, "copyfile", no_space)
    found = approval_stores.inspect_startup(in_process_env(profile))
    assert found.problems and {p.kind for p in found.problems} == {approval_stores.DISK_FULL}
    report = approval_stores.render(found.problems, approval_stores.paths_from_env(in_process_env(profile)))
    assert "no free disk space" in report and "free some space" in report and "start new approval records" not in report
    assert snapshot(profile) == before


def test_no_space_to_keep_an_unfinished_record_refuses_and_leaves_the_ledger_alone(profile, monkeypatch):
    ledger = records_root(profile) / "writes" / "events.jsonl"
    with open(ledger, "ab") as fh:
        fh.write(b'{"seq": 999, "ts"')
    before = snapshot(profile)
    from agentic_os import approval_stores
    monkeypatch.setattr(approval_stores.os, "fsync", no_space)
    found = approval_stores.inspect_startup(in_process_env(profile))
    assert [(p.store, p.kind) for p in found.problems] == [("events.jsonl", approval_stores.DISK_FULL)]
    assert "no copy of it could be kept" in found.problems[0].detail
    assert snapshot(profile) == before, "no half-made copy is left, and the ledger is as it was"


def test_the_launchers_record_is_one_short_ascii_line_however_long_the_paths_are():
    from agentic_os import approval_stores
    assert approval_stores.DOC == DOC and approval_stores.RECORD_SET == RECORD_SET and approval_stores.EXIT == 1
    problems = [approval_stores.Problem("requests.sqlite", "/données/" + "é" * 900 + f"/{i}/requests.sqlite", approval_stores.DAMAGED)
                for i in range(8)]
    record = approval_stores.handoff_record(problems, approval_stores.render(problems, {"requests.sqlite": problems[0].path}))
    assert len(record) <= approval_stores.MAX_RECORD < 16 * 1024 and "\n" not in record and record.isascii()
    assert "What is wrong:" in json.loads(record)["report"] and "[cut:" in json.loads(record)["report"]
    assert (REPO / DOC).is_file()


# ── records that go bad while the service runs ───────────────────────────────────────────────────────────────
@pytest.fixture
def world(tmp_path, monkeypatch):
    from tests._desktop_world import DesktopWorld
    return DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
                                                              "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db")})


def overwritten_in_place(path: Path) -> None:
    with open(path, "r+b") as fh:
        fh.write(b"\xed\x00garbage" * 40)


def deleted(path: Path) -> None:
    path.unlink()


def cut(path: Path) -> None:
    os.truncate(path, path.stat().st_size // 2)


def made_again_empty(path: Path) -> None:
    """Deleted, and re-created by the next thing that opens it (the app does this to ``replay.db`` whenever it builds an operator)."""
    from agentic_os.mission.approval import SqliteReplayGuard
    for p in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        p.unlink(missing_ok=True)
    SqliteReplayGuard(str(path)).close()


def made_read_only(path: Path) -> None:
    if ROOT_USER:
        pytest.skip("permissions do not stop root")
    path.chmod(stat.S_IREAD)


def made_unreadable(path: Path) -> None:
    if ROOT_USER:
        pytest.skip("permissions do not stop root")
    path.chmod(0)


def bad_checkpoint(path: Path) -> None:
    path.write_bytes(b"\xedgarbage")


#: (file, damage, the reader can see it without reading the whole file, Windows can do this to a file the service holds open)
LIVE = [("writes/events.jsonl", overwritten_in_place, False, True), ("writes/events.jsonl", deleted, True, True),
        ("writes/events.jsonl", cut, True, True), ("writes/events.jsonl", made_read_only, True, True),
        ("writes/requests.sqlite", deleted, True, False), ("replay.db", made_again_empty, True, False),
        ("authority.db", made_unreadable, True, False), ("authority.db.chain", bad_checkpoint, True, True)]


@pytest.mark.parametrize("name,damage,visible,on_windows", LIVE, ids=[f"{n.split('/')[-1]}-{d.__name__}" for n, d, _, _ in LIVE])
def test_a_record_that_goes_bad_while_running_decides_nothing_and_the_request_stays_waiting(world, name, damage, visible, on_windows):
    from tests.test_pending_decisions_matrix import NOTHING, PROJECT, ask, propose
    if WINDOWS and not on_windows:
        pytest.skip("Windows does not allow this on a file that is open")
    if WINDOWS and damage is made_unreadable:
        pytest.skip("chmod does not make a file unreadable on Windows")
    out = propose(world)
    card = world.get("/api/approvals").json()["waiting"][0]
    writes = world.app.state.governed_writes
    path = world.tmp / name                                     # DesktopWorld keeps writes/, authority.db and replay.db here
    mode = stat.S_IMODE(path.stat().st_mode)
    damage(path)
    try:
        before = path.read_bytes() if path.is_file() and os.access(path, os.R_OK) else None
        listing = world.get("/api/approvals").json()
        if visible:
            assert listing["status"]["authoritative"] is False, listing["status"]
            assert listing["status"]["state"] in ("unavailable", "stale")
            assert path.name in listing["status"]["reason"]
        for decision in ("approve", "reject"):
            r = world.post(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": decision, "digest": card["digest"]})
            assert r.status_code in (403, 409, 503), f"{decision}: {r.status_code} {r.text[:300]}"
        row = writes._row(out["request_id"])
        assert (row["state"], row["approver"], row["decided"]) == ("pending", None, None), dict(row)
        assert world.app_store.installed("local") == [], "nothing was run"
        if before is not None:
            assert path.read_bytes() == before, "the refused decisions wrote nothing to the damaged file"
        assert NOTHING not in ask(world)["text"]
        today = world.get(f"/api/projects/{PROJECT}/today")
        if today.status_code == 200:
            assert NOTHING not in today.json()["headline"]
    finally:
        if path.is_file():
            path.chmod(mode | stat.S_IWRITE)


def test_a_list_that_loses_a_decided_or_a_recorded_request_while_running_takes_no_decision(world):
    """The same file, rewritten in place (what writing older content into it does), so only the comparison with the ledger can tell. A row the
    ledger shows as decided, and one it records as added to the list, are noticed before a decision; the request stays waiting."""
    from tests.test_pending_decisions_matrix import connect, propose
    _, agent = connect(world)
    rejected, kept, only_waiting = (propose(world, agent)["request_id"] for _ in range(3))
    cards = {c["id"]: c for c in world.get("/api/approvals").json()["waiting"]}

    def decide(request_id: str, decision: str):
        c = cards[request_id]
        return world.post(f"/api/approvals/{c['source']}/{c['id']}/decision", {"decision": decision, "digest": c["digest"]})

    def drop_row(request_id: str):
        """Removes the row; returns the function that puts it back as it was."""
        db = sqlite3.connect(world.tmp / "writes" / "requests.sqlite")
        cursor = db.execute("SELECT * FROM requests WHERE id=?", (request_id,))
        names, row = [d[0] for d in cursor.description], cursor.fetchone()
        db.execute("DELETE FROM requests WHERE id=?", (request_id,))
        db.commit()
        db.close()

        def put_back() -> None:
            again = sqlite3.connect(world.tmp / "writes" / "requests.sqlite")
            again.execute(f"INSERT INTO requests({','.join(names)}) VALUES({','.join('?' for _ in names)})", row)
            again.commit()
            again.close()
        return put_back
    assert decide(rejected, "reject").status_code == 200
    restore = drop_row(only_waiting)                         # a request the ledger records as listed, and still waiting
    r = decide(kept, "approve")
    assert r.status_code == 503, r.text
    assert "requests.sqlite does not hold 1 request(s) that events.jsonl records as added to it" in r.json()["detail"]["detail"]
    row = world.app.state.governed_writes._row(kept)
    assert (row["state"], row["approver"]) == ("pending", None) and world.app_store.installed("local") == []
    restore()
    assert decide(kept, "approve").status_code == 200, "put back, the same decision is taken"
    drop_row(rejected)
    fourth = propose(world, agent)["request_id"]
    cards.update({c["id"]: c for c in world.get("/api/approvals").json()["waiting"]})
    r = decide(fourth, "approve")
    assert r.status_code == 503, r.text
    assert "requests.sqlite does not hold 1 request(s) that events.jsonl shows as approved or rejected" in r.json()["detail"]["detail"]
    row = world.app.state.governed_writes._row(fourth)
    assert (row["state"], row["approver"]) == ("pending", None)


def test_a_full_disk_at_the_moment_of_a_decision_leaves_the_request_waiting(world, monkeypatch):
    from tests.test_pending_decisions_matrix import propose
    out = propose(world)
    card = world.get("/api/approvals").json()["waiting"][0]
    writes = world.app.state.governed_writes
    real = writes._db.execute

    def full(sql, parameters=()):
        if sql.startswith("UPDATE requests SET state=?, approver=?"):
            raise sqlite3.OperationalError("database or disk is full")
        return real(sql, parameters)
    monkeypatch.setattr(writes._db, "execute", full)
    r = world.post(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": "approve", "digest": card["digest"]})
    assert r.status_code >= 500, r.text
    assert writes._row(out["request_id"])["state"] == "pending" and world.app_store.installed("local") == []


def test_the_pending_reader_never_answers_over_a_failed_health_check():
    from agentic_os.projects.pending import UNAVAILABLE, PendingDecisions
    from agentic_os.projects.approval_center import ApprovalCenter, Person

    def broken() -> str:
        raise RuntimeError("the check itself failed")
    for health in (lambda: "requests.sqlite is missing", broken):
        answer = PendingDecisions(ApprovalCenter(), health=health).read(Person("local-owner"))
        assert answer.state == UNAVAILABLE and answer.nothing is False and answer.cannot_tell()
    assert PendingDecisions(ApprovalCenter()).read(Person("local-owner")).nothing is True


# ── a list that shows a request as decided that the ledger has no decision for ───────────────────────────────
class Pair:
    """A profile in which two requests were made, then (later) one approved and one rejected; and the four records as they were between."""

    def __init__(self, home: Path, between: "dict[str, bytes]", ids: "tuple[str, str]") -> None:
        self.home, self.between, self.ids = home, between, ids


def read_set(writes: Path) -> "dict[str, bytes]":
    return {p.name: p.read_bytes() for p in writes.iterdir() if p.is_file() and p.name.split("-")[0] in RECORD_SET and not p.name.endswith("-shm")}


def put_set(writes: Path, files: "dict[str, bytes]") -> None:
    for name in RECORD_SET:
        for suffix in ("", "-wal", "-shm", "-journal"):
            (writes / (name + suffix)).unlink(missing_ok=True)
    for name, data in files.items():
        (writes / name).write_bytes(data)


def install_card(s: "Sidecar", person: dict, request_id: str) -> dict:
    _, a = s.call("/api/approvals", headers=person)
    return next(c for c in a["waiting"] if c["id"] == request_id)


def decide_card(s: "Sidecar", person: dict, request_id: str, decision: str):
    card = install_card(s, person, request_id)
    return s.call(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": decision, "digest": card["digest"]}, person)


def propose_install(s: "Sidecar", token: str, app_id: str) -> str:
    status, out = s.call("/api/agent-gateway/capabilities/apps.request_install/invoke",
                         {"definition": definition(app_id), "idempotency_key": "pair-" + app_id}, {"Authorization": "Bearer " + token})
    assert status == 200 and out["status"] == "ok", out
    return out["output"]["request_id"]


@pytest.fixture(scope="module")
def pair(tmp_path_factory) -> Pair:
    home = tmp_path_factory.mktemp("pair") / "home"
    home.mkdir()
    with running(home) as s:
        person = s.sign_in()
        status, made = s.call("/api/local-agents", {"name": "test agent", "grants": ["apps.use", "apps.install"], "days": 30}, person)
        assert status == 200, made
        token = Path(made["token_file"]).read_text().strip()
        ids = (propose_install(s, token, "pair-a"), propose_install(s, token, "pair-b"))
    between = read_set(records_root(home) / "writes")
    with running(home) as s:
        person = s.sign_in()
        assert decide_card(s, person, ids[0], "approve")[1]["state"] == "executed_verified"
        assert decide_card(s, person, ids[1], "reject")[1]["state"] == "rejected"
    return Pair(home, between, ids)


@pytest.fixture
def pair_profile(pair, tmp_path) -> Path:
    home = tmp_path / "home"
    shutil.copytree(pair.home, home)
    return home


def test_an_older_ledger_beside_the_current_list_is_refused(pair_profile, pair):
    """The ledger and its checkpoint from before the two decisions, put back alone. The list says approved and rejected; the ledger has no
    decision for either. Before this check the service started, and the ledger no longer showed what had been decided."""
    writes = records_root(pair_profile) / "writes"
    current = {n: (writes / n).read_bytes() for n in ("events.jsonl", "events.jsonl.anchor")}
    for name in current:
        (writes / name).write_bytes(pair.between[name])
    before = snapshot(pair_profile)
    for _start in (1, 2):
        report, _ = refused(pair_profile)
        assert_diagnostic(report, writes / "events.jsonl", "disagrees with another approval record")
        assert "it holds no approval or rejection for 2 request(s) that requests.sqlite shows as approved, rejected or carried out" in report
        assert "restore all of it together" in report and snapshot(pair_profile) == before
    for name, data in current.items():
        (writes / name).write_bytes(data)
    assert waiting(pair_profile) == ([], "ok")


def test_the_four_records_together_from_an_earlier_moment_start_because_they_agree_with_each_other(pair_profile, pair):
    """A LIMIT, pinned so that the recovery document stays true: nothing in the records says that they are old. Both requests wait again."""
    put_set(records_root(pair_profile) / "writes", pair.between)
    assert sorted(waiting(pair_profile)[0]) == sorted(pair.ids)


@pytest.mark.parametrize("state", ["failed", "expired", "outcome_unknown"])
def test_a_request_that_ended_without_a_decision_is_not_called_unrecorded(later_profile, later, state):
    """These end a request that was never approved or rejected (or whose decision could not be recorded), so they are not a fault."""
    target = records_root(later_profile) / "writes" / "requests.sqlite"
    db = sqlite3.connect(target)
    db.execute("UPDATE requests SET state=? WHERE id=?", (state, later.waiting))
    db.commit()
    db.close()
    assert waiting(later_profile) == ([], "ok")


def test_every_state_is_one_a_decision_leads_to_or_one_that_can_end_without_it():
    """A new state must be put on one side or the other: the check at start and before each decision reads this list."""
    from agentic_os import approval_stores
    from agentic_os.governed_writes.service import FINAL
    # "withdrawn": a waiting request its workflow run took back when it was cancelled (nobody decided it, as with an expiry)
    assert set(approval_stores.DECIDED_STATES) | {"failed", "expired", "outcome_unknown", "withdrawn"} == set(FINAL)
    assert not set(approval_stores.DECIDED_STATES) & {"pending", "deciding", "failed", "expired", "outcome_unknown", "withdrawn"}


def test_a_list_that_shows_a_decision_the_ledger_lacks_takes_no_further_decision(world):
    """The older ledger, in miniature: a row says executed, the ledger has no decision for it. Nothing more is decided on this list."""
    from tests.test_pending_decisions_matrix import connect, propose
    _, agent = connect(world)
    first, second, third = (propose(world, agent)["request_id"] for _ in range(3))
    cards = {c["id"]: c for c in world.get("/api/approvals").json()["waiting"]}

    def decide(request_id: str, decision: str):
        c = cards[request_id]
        return world.post(f"/api/approvals/{c['source']}/{c['id']}/decision", {"decision": decision, "digest": c["digest"]})

    def set_state(request_id: str, state: str) -> None:
        db = sqlite3.connect(world.tmp / "writes" / "requests.sqlite")
        db.execute("UPDATE requests SET state=? WHERE id=?", (state, request_id))
        db.commit()
        db.close()
    assert decide(first, "reject").status_code == 200
    set_state(second, "executed_verified")
    r = decide(third, "approve")
    assert r.status_code == 503, r.text
    assert "events.jsonl holds no approval or rejection for 1 request(s) that requests.sqlite shows as decided" in r.json()["detail"]["detail"]
    row = world.app.state.governed_writes._row(third)
    assert (row["state"], row["approver"]) == ("pending", None) and world.app_store.installed("local") == []
    set_state(second, "failed")                                  # a request that ended without a decision is not a reason to refuse
    assert decide(third, "reject").status_code == 200


# ── apps.sqlite: what approved installations are written to ───────────────────────────────────────────────────
APPS_FILE = "writes/apps.sqlite"


def rows_removed(path: Path) -> None:
    _drop_logs(path)
    db = sqlite3.connect(path)
    db.execute("DELETE FROM apps")
    db.commit()
    db.close()


LOST = "installation(s) were approved and carried out, and the file holds no application"
#: (damage, what the diagnostic says about the file)
APPS_DAMAGE = [(garbage, "not a readable database"), (truncated, "damaged or cut short"), (directory, "not a file"),
               (other_format, "not in a format"), (empty, LOST), (missing, LOST), (rows_removed, LOST)]


@pytest.mark.parametrize("damage,says", APPS_DAMAGE, ids=[d.__name__ for d, _ in APPS_DAMAGE])
def test_an_apps_file_that_lost_an_approved_installation_is_refused_and_says_what_is_lost(later_profile, later, damage, says):
    """Before this, an empty or missing apps.sqlite started silently with the installed application gone, while the approvals still said
    "done and verified"; a damaged one ended the start with a trace. The files are untouched, and putting the file back starts the app."""
    target = records_root(later_profile) / APPS_FILE
    original = target.read_bytes()
    damage(target)
    before = snapshot(later_profile)
    for _start in (1, 2):
        report, _ = refused(later_profile)
        assert_diagnostic(report, target, says)
        advice = report.split("What you can do:")[1]
        assert "the installed applications and their records" in report
        for words in ("put that file back as it was", "start new approval records", "install them again", "MOVE into it (never delete)"):
            assert words in advice, words
        assert snapshot(later_profile) == before, "a file changed, appeared or disappeared"
    if target.is_dir():
        target.rmdir()
    _drop_logs(target)
    target.write_bytes(original)
    assert waiting(later_profile) == ([later.waiting], "ok")
    with running(later_profile) as s:
        status, out = s.call("/api/applications", headers=s.sign_in())
        assert [x["app_id"] for x in out["applications"]] == ["first-notes"]


@pytest.mark.parametrize("damage", [empty, missing, rows_removed], ids=lambda d: d.__name__)
def test_an_apps_file_with_nothing_lost_in_it_is_not_called_damaged(profile, seed, damage):
    """The seed profile has one installation rejected and none carried out, so there is nothing for an empty apps.sqlite to have lost."""
    if damage is not rows_removed:                              # (no row to remove in this profile)
        damage(records_root(profile) / APPS_FILE)
    assert waiting(profile) == ([seed.pending], "ok")


@pytest.mark.parametrize("cause,says", [(unreadable, "cannot be read"), (read_only, "cannot be written"), (locked, "holding it locked")],
                         ids=["unreadable", "read_only", "locked"])
def test_an_apps_file_that_cannot_be_used_is_reported_and_once_usable_the_request_waits(profile, seed, cause, says):
    target = records_root(profile) / APPS_FILE
    before = snapshot(profile)
    with cause(target):
        report, _ = refused(profile)
        assert_diagnostic(report, target, says)
        assert "Nothing is lost" in report
    assert snapshot(profile) == before
    assert waiting(profile) == ([seed.pending], "ok")


def test_apps_lost_with_the_documented_new_records_start_and_keep_everything_moved(later_profile, later):
    """The recovery of docs/APPROVAL_STORE_RECOVERY.md for an apps.sqlite that is gone: the four approval records are moved aside, so that the
    list no longer shows an installation as carried out. The app starts without the application, and the installation can be proposed again."""
    writes = records_root(later_profile) / "writes"
    (writes / "apps.sqlite").unlink()
    refused(later_profile)
    aside = writes / "damaged-kept"
    aside.mkdir()
    originals = {n: (writes / n).read_bytes() for n in RECORD_SET}
    for name in RECORD_SET:
        (writes / name).rename(aside / name)
    token = next((records_root(later_profile) / "agents" / "tokens").iterdir()).read_text().strip()
    with running(later_profile) as s:
        person = s.sign_in()
        _, a = s.call("/api/approvals", headers=person)
        assert a["waiting"] == [] and a["recent"] == []
        status, out = s.call("/api/applications", headers=person)
        assert out["applications"] == [], "the application is gone from the app, as the document says"
        again = propose_install(s, token, "first-notes")
        assert decide_card(s, person, again, "approve")[1]["state"] == "executed_verified"
        _, out = s.call("/api/applications", headers=person)
        assert [x["app_id"] for x in out["applications"]] == ["first-notes"]
    assert {n: (aside / n).read_bytes() for n in RECORD_SET} == originals
    assert waiting(later_profile) == ([], "ok")


def test_a_garbage_apps_file_is_moved_aside_with_the_four_records_and_kept(later_profile, later):
    writes = records_root(later_profile) / "writes"
    garbage(writes / "apps.sqlite")
    damaged = (writes / "apps.sqlite").read_bytes()
    report, _ = refused(later_profile)
    assert "Move apps.sqlite (and its -journal file) there too" in report
    aside = writes / "damaged-kept"
    aside.mkdir()
    for name in (*RECORD_SET, "apps.sqlite"):
        (writes / name).rename(aside / name)
    assert waiting(later_profile) == ([], "ok")
    assert (aside / "apps.sqlite").read_bytes() == damaged


# ── what approving writes to, checked before the request is claimed ──────────────────────────────────────────
def test_an_apps_file_that_cannot_take_an_approved_install_leaves_the_request_waiting(world):
    """Before this, the approval was used up: the request ended outcome_unknown with nothing installed."""
    from tests.test_pending_decisions_matrix import connect, propose
    if WINDOWS or ROOT_USER:
        pytest.skip("needs a file that is open to be made read-only, as a person or another program can on this system")
    _, agent = connect(world)
    request_id = propose(world, agent)["request_id"]
    card = world.get("/api/approvals").json()["waiting"][0]
    target = world.tmp / "writes" / "apps.sqlite"
    mode = stat.S_IMODE(target.stat().st_mode)

    def approve():
        return world.post(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": "approve", "digest": card["digest"]})
    target.chmod(stat.S_IREAD)
    try:
        r = approve()
        assert r.status_code == 503 and "apps.sqlite cannot be read and written" in r.json()["detail"]["detail"], r.text
        row = world.app.state.governed_writes._row(request_id)
        assert (row["state"], row["approver"], row["decided"]) == ("pending", None, None) and world.app_store.installed("local") == []
    finally:
        target.chmod(mode)
    assert approve().status_code == 200, "once the file can be written, the same request is approved"
    assert world.app.state.governed_writes._row(request_id)["state"] == "executed_verified" and len(world.app_store.installed("local")) == 1


def test_an_apps_file_removed_or_replaced_while_running_takes_no_approval(world):
    from tests.test_pending_decisions_matrix import connect, propose
    if WINDOWS:
        pytest.skip("Windows does not allow this on a file that is open")
    _, agent = connect(world)
    request_id = propose(world, agent)["request_id"]
    card = world.get("/api/approvals").json()["waiting"][0]
    target = world.tmp / "writes" / "apps.sqlite"
    for how in ("removed", "replaced"):
        target.unlink(missing_ok=True)
        if how == "replaced":
            target.write_bytes(b"")
        r = world.post(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": "approve", "digest": card["digest"]})
        assert r.status_code == 503, r.text
        assert ("is missing" if how == "removed" else "was replaced after the service started") in r.json()["detail"]["detail"]
        assert world.app.state.governed_writes._row(request_id)["state"] == "pending"


@pytest.mark.parametrize("damage,says", [(garbage, "corrections.sqlite is not a database"), (unreadable, "corrections.sqlite cannot be read")],
                         ids=["garbage", "unreadable"])
def test_a_damaged_corrections_journal_leaves_an_install_waiting_instead_of_using_up_the_approval(later_profile, later, damage, says):
    """The journal of payment corrections is built when an install is approved. Before this, a damaged one ended the approval as
    outcome_unknown with nothing installed."""
    target = records_root(later_profile) / "writes" / "corrections.sqlite"
    assert target.exists()
    original = target.read_bytes()
    if damage is unreadable:
        if ROOT_USER or WINDOWS:
            pytest.skip("permissions do not stop root, and chmod does not make a file unreadable on Windows")
        target.chmod(0)
    else:
        damage(target)
    damaged = None if damage is unreadable else target.read_bytes()
    try:
        with running(later_profile) as s:
            person = s.sign_in()
            status, out = decide_card(s, person, later.waiting, "approve")
            said = json.loads(out)["detail"]["detail"]
            assert status == 503 and says in said and "Nothing was decided or changed" in said, out
            _, a = s.call("/api/approvals", headers=person)
            assert [c["id"] for c in a["waiting"]] == [later.waiting], "the request still waits"
        assert damaged is None or target.read_bytes() == damaged, "the damaged file was not touched"
    finally:
        if damage is unreadable:
            target.chmod(stat.S_IRUSR | stat.S_IWUSR)
    if damage is not unreadable:
        _drop_logs(target)
        target.write_bytes(original)
    with running(later_profile) as s:
        person = s.sign_in()
        assert decide_card(s, person, later.waiting, "approve")[1]["state"] == "executed_verified", "with the file as it was, it is approved"


@pytest.mark.parametrize("damage", [empty, missing], ids=lambda d: d.__name__)
def test_a_corrections_journal_that_is_empty_or_missing_is_made_again_and_the_install_is_approved(later_profile, later, damage):
    """Pinned: only a file that is not a database, or cannot be read, is refused. The journal is empty on the desktop, where no payment
    correction can be granted."""
    damage(records_root(later_profile) / "writes" / "corrections.sqlite")
    with running(later_profile) as s:
        person = s.sign_in()
        assert decide_card(s, person, later.waiting, "approve")[1]["state"] == "executed_verified"


# ── dashboards.sqlite: not an approval record, but a damaged one is explained and kept in place of a traceback ──────
DASH_FILE = "dashboards/dashboards.sqlite"


def same_names_other_columns(path: Path) -> None:
    _drop_logs(path)
    path.unlink()
    db = sqlite3.connect(path)
    for table in ("metric_points", "saved_views", "qa_runs", "qa_results"):
        db.execute(f"CREATE TABLE {table} (something TEXT)")
    db.commit()
    db.close()


def not_ours(path: Path) -> None:
    _drop_logs(path)
    path.unlink()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE someone_elses (x TEXT)")
    db.commit()
    db.close()


def folded_in(path: Path) -> None:
    """The file with its log folded in, so that the content to cut is in the file itself."""
    db = sqlite3.connect(path)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()


DASH_DAMAGE = [(garbage, "not a readable database"), (truncated, "damaged or cut short"), (directory, "not a file"),
               (not_ours, "not in a format"), (same_names_other_columns, "not in a format")]


@pytest.mark.parametrize("damage,says", DASH_DAMAGE, ids=[d.__name__ for d, _ in DASH_DAMAGE])
def test_a_damaged_dashboards_file_is_explained_and_kept_as_it_is(profile, seed, damage, says):
    """Before this the service ended with a traceback, and for a file whose tables were other than expected it first changed the file (the log
    mode is set before the tables are looked at)."""
    target = records_root(profile) / DASH_FILE
    assert target.exists()
    folded_in(target)
    original = target.read_bytes()
    damage(target)
    before = snapshot(profile)
    for _start in (1, 2):
        report, _ = refused(profile)
        assert report.startswith("Agentic Apps did not start: a saved data file is damaged or cannot be used.")
        wrong = report.split("What is wrong:")[1].split("What was not done:")[0]
        named = [ln for ln in wrong.splitlines() if ln.startswith("- dashboards.sqlite (")]
        assert named and says in named[0] and "not an approval record" in named[0], wrong
        assert [ln for ln in wrong.splitlines() if ln.startswith("- ")] == named
        advice = report.split("What you can do:")[1]
        for words in ("MOVE dashboards.sqlite", "never delete them", "saved views", "must send again"):
            assert words in advice, words
        assert "start new approval records" not in advice, "the approval records are not involved"
        assert snapshot(profile) == before, "a file changed, appeared or disappeared"
    if target.is_dir():
        target.rmdir()
    _drop_logs(target)
    target.write_bytes(original)
    assert waiting(profile) == ([seed.pending], "ok")


@pytest.mark.parametrize("cause,says", [(unreadable, "cannot be read"), (read_only, "cannot be written"), (locked, "holding it locked")],
                         ids=["unreadable", "read_only", "locked"])
def test_a_dashboards_file_that_cannot_be_used_is_reported_and_once_usable_the_request_waits(profile, seed, cause, says):
    target = records_root(profile) / DASH_FILE
    before = snapshot(profile)
    with cause(target):
        report, _ = refused(profile)
        assert "dashboards.sqlite (" in report and says in report and "Nothing is lost" in report
    assert snapshot(profile) == before
    assert waiting(profile) == ([seed.pending], "ok")


@pytest.mark.parametrize("damage", [empty, missing], ids=lambda d: d.__name__)
def test_an_empty_or_missing_dashboards_file_starts_empty_and_says_no_results_were_reported(profile, seed, damage):
    """A LIMIT, pinned so that the recovery document stays true: nothing else shows that the dashboards had data, so a new file is made. The QA
    dashboard is then not offered (it is not shown with zeros): the desktop app does not list it while no test results were reported (a server
    says that none were), and the views list is empty."""
    damage(records_root(profile) / DASH_FILE)
    with running(profile) as s:
        person = s.sign_in()
        status, listing = s.call("/api/dashboards", headers=person)
        assert status == 200 and "qa" not in [d["id"] for d in listing["dashboards"]]
        assert "qa" not in [d["id"] for d in listing["not_connected"]], listing["not_connected"]
        assert s.call("/api/dashboards/qa", headers=person)[0] == 404
        assert s.call("/api/dashboards/views", headers=person)[1] == {"views": [], "durable": True}


def test_a_dashboards_file_with_only_some_of_its_tables_starts_because_a_crash_can_leave_that(profile, seed):
    """The tables are made one after the other, at the start."""
    target = records_root(profile) / DASH_FILE
    _drop_logs(target)
    target.unlink()
    db = sqlite3.connect(target)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE metric_points (dashboard TEXT NOT NULL, metric TEXT NOT NULL, project TEXT NOT NULL, day TEXT NOT NULL, "
               "num REAL, den REAL, at REAL NOT NULL, PRIMARY KEY (dashboard, metric, project, day))")
    db.commit()
    db.close()
    assert waiting(profile) == ([seed.pending], "ok")


def test_a_dashboards_file_moved_aside_is_kept_and_a_new_one_is_made(profile, seed):
    target = records_root(profile) / DASH_FILE
    folded_in(target)
    original = target.read_bytes()
    garbage(target)
    refused(profile)
    aside = target.parent / "damaged-kept"
    aside.mkdir()
    damaged = target.read_bytes()
    for suffix in ("", "-wal", "-shm"):
        Path(str(target) + suffix).rename(aside / (target.name + suffix)) if Path(str(target) + suffix).exists() else None
    assert waiting(profile) == ([seed.pending], "ok")
    assert (aside / target.name).read_bytes() == damaged and damaged != original
    assert target.exists() and target.stat().st_size > 0, "a new, empty file"


# ── capture.db: the notes and reminders tracked in Today (not an approval record) ─────────────────────────────
CAPTURE_FILE = "capture.db"


def captures_other_columns(path: Path) -> None:
    _drop_logs(path)
    path.unlink()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE captures (something TEXT)")
    db.commit()
    db.close()


def make_reminder_due(path: Path) -> None:
    """Every saved reminder, due an hour ago (the service is stopped)."""
    import time as _time
    db = sqlite3.connect(path)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    past = _time.time() - 3600
    for rowid, doc in db.execute("SELECT rowid, doc FROM captures").fetchall():
        d = json.loads(doc)
        if (d.get("routing") or {}).get("kind") == "reminder":
            d["routing"]["due"] = past
            d["classification"]["due"] = past
            d["suggested_action"]["due"] = past
            db.execute("UPDATE captures SET doc=? WHERE rowid=?", (json.dumps(d, sort_keys=True), rowid))
    db.commit()
    db.close()


@pytest.fixture(scope="module")
def captured(seed, tmp_path_factory) -> Path:
    """The seed profile with one saved note and one saved reminder that is already due."""
    home = tmp_path_factory.mktemp("captured") / "home"
    shutil.copytree(seed.home, home)
    with running(home) as s:
        person = s.sign_in()
        for text in ("Call the bank about the card", "Remind me to call John in 1 minute"):
            status, out = s.call("/api/projects/main/capture", {"content": text, "source": "manual"}, person)
            assert status == 200, out
    make_reminder_due(records_root(home) / CAPTURE_FILE)
    return home


@pytest.fixture
def captured_profile(captured, tmp_path) -> Path:
    home = tmp_path / "home"
    shutil.copytree(captured, home)
    return home


def today_of(s: Sidecar, person: dict) -> dict:
    status, feed = s.call("/api/projects/main/today", headers=person)
    assert status == 200, feed
    return feed


CAPTURE_DAMAGE = [(garbage, "not a readable database"), (truncated, "damaged or cut short"), (directory, "not a file"),
                  (not_ours, "not in a format"), (captures_other_columns, "not in a format")]


@pytest.mark.parametrize("damage,says", CAPTURE_DAMAGE, ids=[d.__name__ for d, _ in CAPTURE_DAMAGE])
def test_a_damaged_capture_file_is_explained_and_kept_as_it_is(captured_profile, seed, damage, says):
    """Before this the service started, and Today (the whole screen) answered with an error; a file with a table of this name and other columns
    was first changed (the log mode was set before its table was looked at)."""
    target = records_root(captured_profile) / CAPTURE_FILE
    folded_in(target)
    original = target.read_bytes()
    damage(target)
    before = snapshot(captured_profile)
    for _start in (1, 2):
        report, _ = refused(captured_profile)
        assert report.startswith("Agentic Apps did not start: a saved data file is damaged or cannot be used.")
        wrong = report.split("What is wrong:")[1].split("What was not done:")[0]
        named = [ln for ln in wrong.splitlines() if ln.startswith("- capture.db (")]
        assert named and says in named[0] and "not an approval record" in named[0], wrong
        assert [ln for ln in wrong.splitlines() if ln.startswith("- ")] == named
        advice = report.split("What you can do:")[1]
        for words in ("MOVE capture.db", "never delete them", "notes and reminders", "gone from the app"):
            assert words in advice, words
        assert "start new approval records" not in advice
        assert snapshot(captured_profile) == before, "a file changed, appeared or disappeared"
    if target.is_dir():
        target.rmdir()
    _drop_logs(target)
    target.write_bytes(original)
    assert waiting(captured_profile) == ([seed.pending], "ok")


@pytest.mark.parametrize("cause,says", [(unreadable, "cannot be read"), (read_only, "cannot be written"), (locked, "holding it locked")],
                         ids=["unreadable", "read_only", "locked"])
def test_a_capture_file_that_cannot_be_used_is_reported_and_once_usable_the_request_waits(captured_profile, seed, cause, says):
    target = records_root(captured_profile) / CAPTURE_FILE
    before = None if cause is unreadable else snapshot(captured_profile)
    with cause(target):
        during = snapshot(captured_profile) if cause is locked else None      # the holder makes its own, empty, log file
        report, _ = refused(captured_profile)
        assert "capture.db (" in report and says in report and "Nothing is lost" in report
        if during is not None:
            assert snapshot(captured_profile) == during
    if before is not None and cause is not locked:
        assert snapshot(captured_profile) == before
    assert waiting(captured_profile) == ([seed.pending], "ok")


LOST = "notes were saved here before, and the file holds none now"


def delete_rows(path: Path) -> None:
    _drop_logs(path)
    db = sqlite3.connect(path)
    db.execute("DELETE FROM captures")
    db.commit()
    db.close()


@pytest.mark.parametrize("damage", [empty, missing, delete_rows], ids=lambda d: d.__name__)
def test_an_empty_or_missing_capture_file_after_notes_were_saved_is_a_loss_and_is_refused(captured_profile, seed, damage):
    """Notes are never deleted, and a marker (capture.db.used) is written when the first one is saved. A file that holds none although the
    marker is there has lost them: it is not shown as an empty list. Recovery is to put the file back, or to move it and the marker aside."""
    root = records_root(captured_profile)
    original = (root / CAPTURE_FILE).read_bytes() if (root / CAPTURE_FILE).exists() else b""
    assert (root / "capture.db.used").exists()
    damage(root / CAPTURE_FILE)
    before = snapshot(captured_profile)
    for _start in (1, 2):
        report, _ = refused(captured_profile)
        assert "capture.db (" in report and LOST in report and "Reminder" not in report
        assert "capture.db.used" in report.split("What you can do:")[1]
        assert snapshot(captured_profile) == before
    aside = root / "capture-kept"
    aside.mkdir()
    for name in ("capture.db", "capture.db.used", "capture.db-wal", "capture.db-shm"):
        if (root / name).exists():
            (root / name).rename(aside / name)
    assert waiting(captured_profile) == ([seed.pending], "ok"), "moved aside, as the report says, the app starts with a new store"
    assert (aside / "capture.db.used").exists()


@pytest.mark.parametrize("damage", [empty, missing], ids=lambda d: d.__name__)
def test_a_store_that_never_held_a_note_is_a_verified_fresh_profile(profile, seed, damage):
    """No note was ever saved here, so there is no marker, and an empty or missing file is a first start, not a loss."""
    target = records_root(profile) / CAPTURE_FILE
    assert not (records_root(profile) / "capture.db.used").exists()
    if target.exists():
        damage(target)
    assert waiting(profile) == ([seed.pending], "ok")
    with running(profile) as s:
        assert today_of(s, s.sign_in())["captures"]["state"] == "ok"


@pytest.mark.parametrize("damage", [empty, missing], ids=lambda d: d.__name__)
def test_a_profile_without_the_marker_starts_empty_a_documented_limit(captured_profile, damage):
    """A profile made before the marker existed (or whose marker is gone too) cannot be told from a first start: it starts empty, and Today does
    not say that notes were lost, because nothing shows that any were."""
    root = records_root(captured_profile)
    (root / "capture.db.used").unlink()
    damage(root / CAPTURE_FILE)
    with running(captured_profile) as s:
        person = s.sign_in()
        feed = today_of(s, person)
        assert feed["captures"]["state"] == "ok" and not [i for i in feed["items"] if "Reminder" in i["user_title"]]
        assert s.call("/api/projects/main/capture", headers=person)[1] == []


def test_a_saved_reminder_that_is_due_is_in_todays_first_answer_after_a_restart(captured_profile):
    """The undamaged profile. Before this, the first Today after a restart had no saved reminder (and said "Nothing needs you right now") until
    the list of captures had been asked for: the intake, which holds them, was made on first use. Seen in the real UI on the published 0.1.9."""
    with running(captured_profile) as s:
        person = s.sign_in()
        feed = today_of(s, person)                      # nothing else was asked for first
        due = [i for i in feed["items"] if i["user_title"] == "Reminder: call John in 1 minute"]
        assert due and due[0]["state"] == "needs_action", feed["items"]
        assert feed["headline"] == "2 things need your decision.", feed["headline"]       # the waiting approval and the reminder
        assert feed["captures"]["state"] == "ok"


# in-process: the typed state of the intake, and the answers around it
@pytest.fixture(autouse=True)
def probe_every_time(monkeypatch):
    """The answer of the store's readability probe is kept for a couple of seconds in the app; the tests ask every time."""
    from agentic_os import capture
    monkeypatch.setattr(capture, "PROBE_S", 0.0, raising=False)


@pytest.fixture
def capture_world(tmp_path, monkeypatch):
    from tests._desktop_world import DesktopWorld
    return DesktopWorld(tmp_path, monkeypatch, env={"AGENTIC_OS_CAPTURE_DB": str(tmp_path / "capture.db")})


def _fresh_world(tmp_path, monkeypatch, damage):
    from tests._desktop_world import DesktopWorld
    target = tmp_path / "capture.db"
    db = sqlite3.connect(target)                         # a store as the app makes it, with one note
    db.execute("CREATE TABLE captures (tenant TEXT NOT NULL, project TEXT NOT NULL, id TEXT NOT NULL, actor TEXT NOT NULL, updated REAL NOT NULL, "
               "doc TEXT NOT NULL, PRIMARY KEY (tenant, project, id))")
    db.commit()
    db.close()
    damage(target)
    return DesktopWorld(tmp_path, monkeypatch, env={"AGENTIC_OS_CAPTURE_DB": str(target)}), target


@pytest.mark.parametrize("damage", [garbage, captures_other_columns], ids=lambda d: d.__name__)
def test_an_unreadable_capture_store_is_a_typed_unavailable_state_not_a_500_and_the_file_is_untouched(tmp_path, monkeypatch, damage):
    """Today still answers, and says in ``captures`` (the fields of the pending reader's state) that the saved notes cannot be read. The
    capture routes answer 503 ``capture_unavailable``. The Quick Capture box is not offered. The headline is not touched by this (the PR proposes wording)."""
    world, target = _fresh_world(tmp_path, monkeypatch, damage)
    before = target.read_bytes()
    feed = world.get("/api/projects/main/today")
    assert feed.status_code == 200, feed.text
    c = feed.json()["captures"]
    assert c["state"] == "unavailable" and c["authoritative"] is False and c["reason"]
    assert c["cannot_tell"] == "Reminder status unavailable \u2014 saved notes could not be read."
    assert "Nothing needs you" not in feed.json()["headline"] and c["cannot_tell"] in feed.json()["headline"], "no all-clear over notes that cannot be read"
    assert feed.json()["supports"]["capture"] is False
    for r in (world.get("/api/projects/main/capture"), world.post("/api/projects/main/capture", {"content": "a note", "source": "manual"})):
        assert r.status_code == 503 and r.json()["detail"]["error"] == "capture_unavailable", r.text
    assert target.read_bytes() == before, "the file was not changed, not even its log mode"


def test_a_capture_store_that_goes_read_only_answers_503_when_a_note_is_saved(capture_world, tmp_path):
    if WINDOWS or ROOT_USER:
        pytest.skip("needs a file that is open to be made read-only, as a person or another program can on this system")
    first = capture_world.post("/api/projects/main/capture", {"content": "Call the bank about the card", "source": "manual"})
    assert first.status_code == 200, first.text
    restarted(capture_world)                              # the file is made read-only before the new process opens it
    target = tmp_path / "capture.db"
    mode = stat.S_IMODE(target.stat().st_mode)
    for suffix in ("-wal", "-shm"):
        if Path(str(target) + suffix).exists():
            os.chmod(str(target) + suffix, stat.S_IREAD)
    target.chmod(stat.S_IREAD)
    try:
        r = capture_world.post("/api/projects/main/capture", {"content": "Write to the bank", "source": "manual"})
        assert r.status_code == 503 and r.json()["detail"]["error"] == "capture_unavailable", r.text
    finally:
        target.chmod(mode)
        for suffix in ("-wal", "-shm"):
            if Path(str(target) + suffix).exists():
                os.chmod(str(target) + suffix, mode)


def test_a_due_reminder_is_in_the_first_feed_after_a_restart_without_asking_for_the_captures(capture_world, tmp_path):
    out = capture_world.post("/api/projects/main/capture", {"content": "Remind me to call John in 1 minute", "source": "manual"})
    assert out.status_code == 200, out.text
    make_reminder_due(tmp_path / "capture.db")
    restarted(capture_world)
    feed = capture_world.get("/api/projects/main/today").json()          # the first request of the new process
    assert [i["state"] for i in feed["items"] if i["user_title"] == "Reminder: call John in 1 minute"] == ["needs_action"]
    assert feed["headline"] == "1 thing needs your decision." and feed["captures"]["state"] == "ok"


# ── saves that fail, reminders loaded before Today answers, and a store that comes back ────────────────────────────
def restarted(world) -> None:
    """The app process starting again: the old one's connection to the file is closed first (a process that ends does that), then a new app."""
    store = getattr(world.provider, "_cstore", None)
    if store is not None:
        store._db.close()
    world.restart()


def notes_in_file(path: Path) -> int:
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT COUNT(*) FROM captures").fetchone()[0]
    finally:
        db.close()


REMINDER = {"content": "Remind me to call John in 1 minute", "source": "manual"}


def reminder_items(world) -> list:
    return [i for i in world.get("/api/projects/main/today").json()["items"] if i["user_title"].startswith("Reminder:")]


@pytest.mark.parametrize("when", ["during the write", "after the write"])
def test_a_save_that_fails_leaves_no_note_and_no_reminder_returns_the_input_and_the_retry_works(capture_world, tmp_path, monkeypatch, when):
    """A note that is not saved is not in the list, not in Today's reminders and not in the file; the error carries what was typed; sending it again
    saves it once. For the failure after the write, the row that did land is taken back."""
    from agentic_os.capture import CaptureStore, CaptureStoreError
    real = CaptureStore.save
    failures = []

    def failing(self, tenant, project, doc, at):
        if not failures:
            failures.append(doc["id"])
            if when == "after the write":
                real(self, tenant, project, doc, at)
            raise CaptureStoreError("the disk is full")
        return real(self, tenant, project, doc, at)
    capture_world.get("/api/projects/main/today")                       # the store is open: its file exists
    monkeypatch.setattr(CaptureStore, "save", failing)
    r = capture_world.post("/api/projects/main/capture", REMINDER)
    assert r.status_code == 503 and r.json()["detail"]["error"] == "capture_unavailable", r.text
    assert r.json()["detail"]["draft"] == REMINDER, "what the person typed comes back, to be shown again"
    assert capture_world.get("/api/projects/main/capture").json() == [], "no phantom note"
    assert reminder_items(capture_world) == [], "no phantom reminder"
    assert notes_in_file(tmp_path / "capture.db") == 0, "and nothing in the file"
    again = capture_world.post("/api/projects/main/capture", REMINDER)
    assert again.status_code == 200, again.text
    assert [c["content"] for c in capture_world.get("/api/projects/main/capture").json()] == [REMINDER["content"]]
    assert len(reminder_items(capture_world)) == 1 and notes_in_file(tmp_path / "capture.db") == 1, "saved once"


def test_an_archive_that_fails_to_save_leaves_the_note_as_it_was(capture_world, tmp_path, monkeypatch):
    from agentic_os.capture import CaptureStore, CaptureStoreError
    note = capture_world.post("/api/projects/main/capture", {"content": "Call the bank about the card", "source": "manual"}).json()
    real = CaptureStore.save
    monkeypatch.setattr(CaptureStore, "save", lambda self, *a, **k: (_ for _ in ()).throw(CaptureStoreError("the disk is full")))
    r = capture_world.post(f"/api/projects/main/capture/{note['id']}/archive", {})
    assert r.status_code == 503, r.text
    monkeypatch.setattr(CaptureStore, "save", real)
    listed = capture_world.get("/api/projects/main/capture").json()
    assert [(c["id"], c["status"]) for c in listed] == [(note["id"], note["status"])] and note["status"] != "archived"
    assert capture_world.post(f"/api/projects/main/capture/{note['id']}/archive", {}).status_code == 200


def _due_reminder_then_restart(world, tmp_path) -> None:
    assert world.post("/api/projects/main/capture", REMINDER).status_code == 200
    make_reminder_due(tmp_path / "capture.db")
    restarted(world)


def _read_feeds(world, readers: int, *, started=None) -> list:
    """The first Today of a new run, asked for by ``readers`` requests at the same moment (each its own sign-in), as a page does when Today and its
    notifications are asked together. Returns what each was answered."""
    import threading
    clients = [world.session()[0] for _ in range(readers)]
    gate, answers = threading.Barrier(readers), [None] * readers

    def ask(i: int) -> None:
        gate.wait(30)
        answers[i] = world.get("/api/projects/main/today", client=clients[i]).json()
    threads = [threading.Thread(target=ask, args=(i,)) for i in range(readers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    return answers


def _reminder_states(feed: dict) -> list:
    return [i["state"] for i in feed["items"] if i["user_title"] == "Reminder: call John in 1 minute"]


def test_two_first_requests_at_once_both_carry_the_saved_reminder_and_it_is_built_once(capture_world, tmp_path, monkeypatch):
    import threading
    from agentic_os.capture import CaptureStore
    _due_reminder_then_restart(capture_world, tmp_path)
    loads, real = [], CaptureStore.load

    def slow(self, tenant, project):
        loads.append(1)
        threading.Event().wait(0.3)                               # a build that is not instant
        return real(self, tenant, project)
    monkeypatch.setattr(CaptureStore, "load", slow)
    first, second = _read_feeds(capture_world, 2)
    for feed in (first, second):
        assert feed["captures"]["state"] == "ok" and _reminder_states(feed) == ["needs_action"], feed["captures"]
        assert "Nothing needs you" not in feed["headline"]
    assert len(loads) == 1, "one build, shared"


def test_a_slow_build_makes_the_second_request_wait_for_it_and_then_carry_the_reminder(capture_world, tmp_path, monkeypatch):
    import threading
    from agentic_os.capture import CaptureStore
    _due_reminder_then_restart(capture_world, tmp_path)
    entered, release, loads, real = threading.Event(), threading.Event(), [], CaptureStore.load

    def slow(self, tenant, project):
        loads.append(1)
        entered.set()
        assert release.wait(60)
        return real(self, tenant, project)
    monkeypatch.setattr(CaptureStore, "load", slow)
    answers = {}
    first_client = capture_world.session()[0]
    reader = threading.Thread(target=lambda: answers.setdefault("first", capture_world.get("/api/projects/main/today", client=first_client).json()))
    reader.start()
    assert entered.wait(60), "the first reader never started loading"
    threading.Timer(0.3, release.set).start()                     # the build ends while the second request is waiting for it
    second = capture_world.get("/api/projects/main/today", client=capture_world.session()[0]).json()
    reader.join(60)
    assert second["captures"]["state"] == "ok" and _reminder_states(second) == ["needs_action"], second["captures"]
    assert answers["first"]["captures"]["state"] == "ok" and _reminder_states(answers["first"]) == ["needs_action"]
    assert len(loads) == 1


def test_a_build_slower_than_the_bound_is_loading_with_no_items_and_no_all_clear_and_the_next_read_carries_the_reminder(capture_world, tmp_path,
                                                                                                                        monkeypatch):
    import threading
    from agentic_os import capture
    from agentic_os.capture import LOADING_TEXT, CaptureStore
    _due_reminder_then_restart(capture_world, tmp_path)
    monkeypatch.setattr(capture, "INTAKE_WAIT_S", 0.2)
    entered, release, loads, real = threading.Event(), threading.Event(), [], CaptureStore.load

    def stuck(self, tenant, project):
        loads.append(1)
        entered.set()
        assert release.wait(60)
        return real(self, tenant, project)
    monkeypatch.setattr(CaptureStore, "load", stuck)
    answers = {}
    first_client = capture_world.session()[0]
    reader = threading.Thread(target=lambda: answers.setdefault("first", capture_world.get("/api/projects/main/today", client=first_client).json()))
    reader.start()
    try:
        assert entered.wait(60)
        meanwhile = capture_world.get("/api/projects/main/today", client=capture_world.session()[0]).json()
        assert meanwhile["captures"]["state"] == "loading" and meanwhile["captures"]["cannot_tell"] == LOADING_TEXT
        assert meanwhile["items"] == [] and "Nothing needs you" not in meanwhile["headline"] and LOADING_TEXT in meanwhile["headline"]
    finally:
        release.set()
        reader.join(60)
    after = capture_world.get("/api/projects/main/today", client=capture_world.session()[0]).json()
    assert after["captures"]["state"] == "ok" and _reminder_states(after) == ["needs_action"]
    assert len(loads) == 1, "never built twice"


def test_a_build_that_fails_is_unavailable_to_every_request_that_waited_for_it_and_is_tried_again_after(capture_world, tmp_path, monkeypatch):
    import threading
    from agentic_os.capture import UNAVAILABLE_TEXT, CaptureStore, CaptureStoreError
    _due_reminder_then_restart(capture_world, tmp_path)
    loads, real = [], CaptureStore.load

    def failing(self, tenant, project):
        loads.append(1)
        threading.Event().wait(0.3)
        raise CaptureStoreError("a saved note cannot be read")
    monkeypatch.setattr(CaptureStore, "load", failing)
    first, second = _read_feeds(capture_world, 2)
    for feed in (first, second):
        assert feed["captures"]["state"] == "unavailable" and feed["captures"]["cannot_tell"] == UNAVAILABLE_TEXT, feed["captures"]
        assert feed["items"] == [] and "Nothing needs you" not in feed["headline"]
    assert len(loads) == 1, "the second request shared the failure, it did not build again"
    monkeypatch.setattr(CaptureStore, "load", real)
    after = capture_world.get("/api/projects/main/today", client=capture_world.session()[0]).json()
    assert after["captures"]["state"] == "ok" and _reminder_states(after) == ["needs_action"], "the next request builds again, with nothing lost"


def test_a_request_after_a_failed_build_builds_again_even_when_the_clock_cannot_tell_them_apart(capture_world, tmp_path, monkeypatch):
    """Windows' monotonic clock ticks about every 16 ms: a request asked just after a failed build can carry the same reading as the failure.
    Whether a request waited for a build or came after it is decided by counting builds, not by comparing times (seen failing on windows-2022)."""
    import threading
    import agentic_os.today as today_module
    from agentic_os.capture import UNAVAILABLE_TEXT, CaptureStore, CaptureStoreError
    _due_reminder_then_restart(capture_world, tmp_path)
    real = CaptureStore.load
    monkeypatch.setattr(today_module.time, "monotonic", lambda: 1000.0)   # a clock that never moves

    def failing(self, tenant, project):
        raise CaptureStoreError("a saved note cannot be read")
    monkeypatch.setattr(CaptureStore, "load", failing)
    first = capture_world.get("/api/projects/main/today", client=capture_world.session()[0]).json()
    assert first["captures"]["state"] == "unavailable" and first["captures"]["cannot_tell"] == UNAVAILABLE_TEXT
    monkeypatch.setattr(CaptureStore, "load", real)
    after = capture_world.get("/api/projects/main/today", client=capture_world.session()[0]).json()
    assert after["captures"]["state"] == "ok" and _reminder_states(after) == ["needs_action"], "the next request builds again, with nothing lost"
    assert threading.active_count() >= 1


def test_an_unreadable_store_that_becomes_readable_again_is_used_by_the_next_request_with_nothing_lost_or_doubled(tmp_path, monkeypatch):
    from tests._desktop_world import DesktopWorld
    if WINDOWS or ROOT_USER:
        pytest.skip("permissions do not stop root, and chmod does not make a file unreadable on Windows")
    target = tmp_path / "capture.db"
    world = DesktopWorld(tmp_path, monkeypatch, env={"AGENTIC_OS_CAPTURE_DB": str(target)})
    assert world.post("/api/projects/main/capture", REMINDER).status_code == 200
    make_reminder_due(target)
    restarted(world)
    mode = stat.S_IMODE(target.stat().st_mode)
    target.chmod(0)
    try:
        feed = world.get("/api/projects/main/today").json()
        assert feed["captures"]["state"] == "unavailable" and feed["captures"]["cannot_tell"] in feed["headline"] and "Nothing needs you" not in feed["headline"] and feed["items"] == []
        assert world.get("/api/projects/main/capture").status_code == 503
    finally:
        target.chmod(mode)
    feed = world.get("/api/projects/main/today").json()                     # no restart
    assert feed["captures"]["state"] == "ok" and [i["state"] for i in feed["items"]] == ["needs_action"]
    assert [c["content"] for c in world.get("/api/projects/main/capture").json()] == [REMINDER["content"]]
    assert notes_in_file(target) == 1


def test_a_locked_store_that_is_released_is_used_by_the_next_request_with_nothing_lost_or_doubled(tmp_path, monkeypatch):
    from agentic_os import capture
    from tests._desktop_world import DesktopWorld
    target = tmp_path / "capture.db"
    world = DesktopWorld(tmp_path, monkeypatch, env={"AGENTIC_OS_CAPTURE_DB": str(target)})
    assert world.post("/api/projects/main/capture", REMINDER).status_code == 200
    make_reminder_due(target)
    restarted(world)
    monkeypatch.setattr(capture, "BUSY_S", 0.5)                              # a locked file is waited for this long, not 30 s
    with locked(target):
        feed = world.get("/api/projects/main/today").json()
        assert feed["captures"]["state"] == "unavailable" and feed["captures"]["cannot_tell"] in feed["headline"]
        assert "locked" in feed["captures"]["reason"]
        assert world.post("/api/projects/main/capture", {"content": "Call the bank", "source": "manual"}).status_code == 503
    feed = world.get("/api/projects/main/today").json()
    assert feed["captures"]["state"] == "ok" and [i["state"] for i in feed["items"]] == ["needs_action"]
    assert world.post("/api/projects/main/capture", {"content": "Call the bank", "source": "manual"}).status_code == 200
    assert notes_in_file(target) == 2, "the first note once, and the retried one once"


@pytest.mark.parametrize("damage", [missing, empty, delete_rows], ids=lambda d: d.__name__)
def test_a_store_that_lost_its_notes_is_unavailable_in_todays_feed_and_not_an_empty_list(capture_world, tmp_path, damage):
    """Evidence the product has: capture.db.used, written when the first note was saved. With it, a file that holds none is a loss."""
    from agentic_os.capture import UNAVAILABLE_TEXT
    assert capture_world.post("/api/projects/main/capture", REMINDER).status_code == 200
    target = tmp_path / "capture.db"
    assert (tmp_path / "capture.db.used").exists()
    restarted(capture_world)
    damage(target)
    feed = capture_world.get("/api/projects/main/today").json()
    assert feed["captures"]["state"] == "unavailable" and feed["captures"]["cannot_tell"] == UNAVAILABLE_TEXT, feed["captures"]
    assert "none now" in feed["captures"]["reason"] and UNAVAILABLE_TEXT in feed["headline"] and feed["supports"]["capture"] is False
    r = capture_world.post("/api/projects/main/capture", {"content": "A note", "source": "manual"})
    assert r.status_code == 503, "nothing is saved over a store that lost its notes"


def test_a_verified_fresh_profile_is_not_called_a_loss(capture_world, tmp_path):
    feed = capture_world.get("/api/projects/main/today").json()
    assert feed["captures"]["state"] == "ok" and not (tmp_path / "capture.db.used").exists()
    assert capture_world.post("/api/projects/main/capture", {"content": "Call the bank", "source": "manual"}).status_code == 200
    assert (tmp_path / "capture.db.used").exists(), "the first saved note is what makes an empty file a loss from then on"


def test_a_store_that_breaks_while_the_app_runs_is_unavailable_in_the_next_feed_and_ok_again_when_put_back(capture_world, tmp_path):
    """The reads that decide the state look at the file, not at what the process remembers: after the file is cut to nothing (its log folded in
    first, so that it is the main file that is damaged), the feed says ``unavailable`` and the list of captures answers 503; put back byte for byte, both
    recover with no restart, and nothing is lost or doubled."""
    target = tmp_path / "capture.db"
    assert capture_world.post("/api/projects/main/capture", REMINDER).status_code == 200
    db = sqlite3.connect(target)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    good = target.read_bytes()
    assert capture_world.get("/api/projects/main/today").json()["captures"]["state"] == "ok"
    os.truncate(target, 0)
    feed = capture_world.get("/api/projects/main/today").json()
    assert feed["captures"]["state"] == "unavailable" and "Nothing needs you" not in feed["headline"] and feed["supports"]["capture"] is False
    assert capture_world.get("/api/projects/main/capture").status_code == 503, "not served from memory"
    target.write_bytes(good)
    assert capture_world.get("/api/projects/main/today").json()["captures"]["state"] == "ok"
    assert [c["content"] for c in capture_world.get("/api/projects/main/capture").json()] == [REMINDER["content"]]
    assert notes_in_file(target) == 1


def test_a_store_file_that_is_removed_and_put_back_while_the_app_runs_is_unavailable_and_then_used_again(capture_world, tmp_path):
    if WINDOWS:
        pytest.skip("Windows does not allow this on a file that is open")
    target = tmp_path / "capture.db"
    assert capture_world.post("/api/projects/main/capture", REMINDER).status_code == 200
    db = sqlite3.connect(target)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    good = target.read_bytes()
    target.unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(target) + suffix).unlink(missing_ok=True)
    assert capture_world.get("/api/projects/main/today").json()["captures"]["state"] == "unavailable"
    target.write_bytes(good)                                    # a new file: the connection is made again
    assert capture_world.get("/api/projects/main/today").json()["captures"]["state"] == "ok"
    saved = capture_world.post("/api/projects/main/capture", {"content": "Call the bank", "source": "manual"})
    assert saved.status_code == 200 and notes_in_file(target) == 2, "a save after it is back goes to the file that is there"
