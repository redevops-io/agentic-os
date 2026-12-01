"""Whether the saved approval records of this installation can be used, checked before any of them is opened.

The records are: the list of requests and decisions (``requests.sqlite``), the approval ledger and its checkpoint (``events.jsonl``,
``events.jsonl.anchor``), who proposed each product action (``proposals.sqlite``), used single-use authorizations (``replay.db``) and the
agents' authority with its checkpoint and usage (``authority.db``, ``.chain``, ``.usage``). As the desktop app ships, deciding a change uses
nothing recorded in ``replay.db``; the file is checked like the others.

Opening a damaged one used to end the packaged service with a traceback. Worse, several are opened with "create it if it is not there", so an
empty or missing ``requests.sqlite`` started a service that said nothing was waiting, and an empty or missing ``replay.db`` was silently made
again.

The rule here: **the packaged service does not start unless every record it needs is usable.** It says what is wrong, where, what was not done
and what the person can do (:func:`render`). Nothing is repaired, replaced or deleted, and no empty store is made in place of one that should
exist. A damaged database is never opened where it lies, because opening one can rewrite it (journal rollback, WAL checkpoint): its content is
checked on a private temporary copy. There is no automatic salvage. docs/APPROVAL_STORE_RECOVERY.md has the manual path.

"Should exist" is decided from the other records. The service creates all of them before it can append the first ledger record, so once the
ledger (or its checkpoint, or a stored request) shows that something was asked, a missing or empty companion is a loss, not a first start. When
nothing was ever asked, absent and empty files are a first start (or one that was interrupted) and are created as before.

One thing is not a refusal: an unfinished last record in the ledger that its checkpoint does not cover. That is what a crash or a full disk
during an append leaves; the record was never acknowledged and the next append removes it. A copy of the whole file is kept first.

Limits. If every approval record is removed together, nothing remains to show there ever were any. Older files put back are noticed only when
the list holds a request the ledger does not, lacks one the ledger shows as decided, or shows as waiting one the ledger shows as decided.
Older copies that pass all three start. Among them is a list that lacks only requests still waiting: a crash while a request is being made
leaves the same thing, so it is not a fault, and a waiting request can be out of view. docs/APPROVAL_STORE_RECOVERY.md has the tested cases.

The same module gives the running service its cheap check (:func:`live_problem`), so a record that goes bad after the start is reported as
unavailable and no decision is taken on it. That check never opens a SQLite file: closing any descriptor of a file drops the POSIX locks this
process holds on it.

Standard library and the mission stores only.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .mission.integrity import AnchorFile, IntegrityError, anchor_key_from_env

ENV_WRITES_DIR = "AGENTIC_OS_WRITES_DIR"
ENV_AUTHORITY_DB = "AGENTIC_OS_AUTHORITY_DB"
ENV_REPLAY_DB = "AGENTIC_OS_REPLAY_DB"

CODE = "approval_store_unusable"                     # the code of the launcher's hand-off error record
EXIT = 1
DOC = "docs/APPROVAL_STORE_RECOVERY.md"
MAX_RECORD = 16000                                   # one hand-off line; the launcher accepts up to 16 KiB
LOCK_WAIT_S = 5.0

REQUESTS, LEDGER, ANCHOR, PROPOSALS = "requests.sqlite", "events.jsonl", "events.jsonl.anchor", "proposals.sqlite"
REPLAY, AUTHORITY, CHAIN, USAGE, FOLDER = "replay.db", "authority.db", "authority.db.chain", "authority.db.usage", "folder"
#: the four files that hold the approval records proper: new ones are started by moving all of them aside together
RECORD_SET = (REQUESTS, LEDGER, ANCHOR, PROPOSALS)
AUTHORITY_SET = (AUTHORITY, CHAIN, USAGE)

HOLDS = {
    REQUESTS: "the list of changes agents have asked for, and each decision",
    LEDGER: "the approval ledger: what was asked, decided and run",
    ANCHOR: "the ledger's checkpoint, which shows if the ledger was cut short",
    PROPOSALS: "which agent proposed each product action",
    REPLAY: "used single-use authorizations",
    AUTHORITY: "what each agent may do, and what was revoked",
    CHAIN: "the authority record's checkpoint",
    USAGE: "how much of each agent's authority has been used",
    FOLDER: "the folder that holds the approval records",
}

#: the tables and columns each database must have when it has any content. Columns added by later releases are not required.
TABLES: Dict[str, Dict[str, Set[str]]] = {
    REQUESTS: {"requests": {"id", "tenant", "requester", "action", "app", "idem", "digest", "intent", "inputs", "preview", "created", "expires",
                            "state", "approver", "decided", "record", "read_back", "note", "executed", "verified", "finished"}},
    PROPOSALS: {"proposals": {"product", "record", "agent", "tenant", "at"}},
    REPLAY: {"used_nonces": {"nonce", "exp"}},
    AUTHORITY: {"envelopes": {"mission_id", "version", "digest", "body", "created"}, "epochs": {"tenant", "epoch"},
                "revoked": {"mission_id", "at"}},
    USAGE: {"usage": {"k", "name", "v"}, "hits": {"k", "name", "ts"}, "leases": {"lease_id", "k", "deltas", "state", "updated"}},
}

# kinds: the first four are about the surroundings (nothing is lost once they are fixed); the rest about the content
UNREADABLE, UNWRITABLE, LOCKED, DISK_FULL = "unreadable", "unwritable", "locked", "disk_full"
UNCHECKED = "unchecked"
NOT_A_FILE, NOT_A_FOLDER, MISSING, EMPTY = "not_a_file", "not_a_folder", "missing", "empty"
NOT_A_DATABASE, DAMAGED, WRONG_FORMAT, DISAGREES = "not_a_database", "damaged", "wrong_format", "disagrees"
SURROUNDINGS = (UNREADABLE, UNWRITABLE, LOCKED, DISK_FULL, UNCHECKED)

SAYS = {
    UNREADABLE: "it cannot be read (permission denied, or another program holds it)",
    UNWRITABLE: "it cannot be written (read-only, or permission denied)",
    LOCKED: "another program is holding it locked",
    DISK_FULL: "there is no free disk space",
    UNCHECKED: "it could not be checked",
    NOT_A_FILE: "there is a folder, or something else that is not a file, where the file should be",
    NOT_A_FOLDER: "there is a file where the folder should be",
    MISSING: "the file is missing, although other records show it was in use",
    EMPTY: "the file is empty, although other records show it was in use",
    NOT_A_DATABASE: "it is not a readable database",
    DAMAGED: "its content is damaged or cut short",
    WRONG_FORMAT: "it is not in a format this version reads",
    DISAGREES: "it disagrees with another approval record: one of the two is older or was cut short",
}


@dataclass(frozen=True)
class Problem:
    store: str                  # one of the names above
    path: str
    kind: str
    detail: str = ""            # fixed text of ours, or an exception's type name: never file content

    def says(self) -> str:
        return SAYS.get(self.kind, self.kind) + (f" ({self.detail})" if self.detail else "")


@dataclass
class Findings:
    problems: List[Problem] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)          # said on stderr; the service starts


def paths_from_env(env: Mapping[str, str]) -> Dict[str, str]:
    """Where each record is, for the settings in ``env``. Empty when this installation keeps no approval records."""
    writes = (env.get(ENV_WRITES_DIR) or "").strip()
    if not writes:
        return {}
    out = {name: os.path.join(writes, name) for name in RECORD_SET}
    replay, authority = (env.get(ENV_REPLAY_DB) or "").strip(), (env.get(ENV_AUTHORITY_DB) or "").strip()
    if replay:
        out[REPLAY] = replay
    if authority:
        out[AUTHORITY], out[CHAIN], out[USAGE] = authority, authority + ".chain", authority + ".usage"
    return out


# ── looking at one file without opening it for SQLite ───────────────────────────────────────────────────────
def _os_kind(e: BaseException, otherwise: str = UNREADABLE) -> str:
    if isinstance(e, OSError):
        if e.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)) or getattr(e, "winerror", None) in (39, 112):
            return DISK_FULL
        return otherwise
    return otherwise


def _stat(path: str) -> "Tuple[str, int]":
    """("absent" | "file" | "other" | "denied", size)."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "absent", 0
    except OSError:
        return "denied", 0
    return ("file", st.st_size) if stat.S_ISREG(st.st_mode) else ("other", 0)


def _access_problem(path: str) -> str:
    """"" when the file can be read and written. Opens it (so: never while this process has a SQLite connection to it); writes nothing."""
    try:
        with open(path, "rb") as fh:
            fh.read(1)
    except OSError as e:
        return _os_kind(e, UNREADABLE)
    try:
        with open(path, "r+b"):                             # for writing, without truncating: nothing is written
            pass
    except OSError as e:
        return _os_kind(e, UNWRITABLE)
    return ""


def _folder_problems(paths: Mapping[str, str]) -> List[Problem]:
    out: List[Problem] = []
    for folder in dict.fromkeys(os.path.dirname(p) for p in paths.values()):
        probe = folder
        while probe and not os.path.lexists(probe) and os.path.dirname(probe) != probe:
            probe = os.path.dirname(probe)                     # the nearest part of the path that exists
        if os.path.lexists(probe) and not os.path.isdir(probe):
            out.append(Problem(FOLDER, probe, NOT_A_FOLDER))
        elif probe == folder and os.name == "posix":
            if not os.access(folder, os.R_OK | os.X_OK):
                out.append(Problem(FOLDER, folder, UNREADABLE))
            elif not os.access(folder, os.W_OK):
                out.append(Problem(FOLDER, folder, UNWRITABLE))
    return out


# ── the content of one database, on a private copy ───────────────────────────────────────────────────────────
class _Copy:
    """A private temporary copy of a database with its journal and write-ahead log. The original is only read."""

    def __init__(self, path: str) -> None:
        self.path = path

    def __enter__(self) -> str:
        self.dir = tempfile.mkdtemp(prefix="aos-approval-check-")
        try:
            target = os.path.join(self.dir, "copy.db")
            shutil.copyfile(self.path, target)
            for suffix in ("-wal", "-journal"):
                if os.path.exists(self.path + suffix):
                    shutil.copyfile(self.path + suffix, target + suffix)
        except BaseException:
            shutil.rmtree(self.dir, ignore_errors=True)
            raise
        return target

    def __exit__(self, *exc: Any) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


def _sqlite_content(name: str, copy: str) -> "Tuple[str, str]":
    """(kind, detail) of what is wrong with this copy; ("", "") when it is a usable database of this store."""
    with open(copy, "rb") as fh:
        if fh.read(16) != b"SQLite format 3\x00":
            return NOT_A_DATABASE, ""
    db = sqlite3.connect(copy)
    try:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            return DAMAGED, "the database's own check failed"
        present = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        wanted = TABLES[name]
        if not present:
            return EMPTY, "it holds no tables"
        for table, columns in wanted.items():
            if table not in present:
                return WRONG_FORMAT, f"it has no table '{table}'"
            if not columns <= {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
                return WRONG_FORMAT, f"table '{table}' lacks expected columns"
            for _ in db.execute(f"SELECT * FROM {table}"):         # every row can actually be read and decoded
                pass
    except sqlite3.OperationalError as e:
        return (DISK_FULL if "full" in str(e) else DAMAGED), type(e).__name__
    except (sqlite3.Error, ValueError) as e:
        return DAMAGED, type(e).__name__
    finally:
        db.close()
    return "", ""


def _authority_chain(copy: str, chain_path: str) -> str:
    """"" when the authority log, its state tables and its checkpoint agree (verified on the copy)."""
    from .mission.authority import SqliteEnvelopeStore  # noqa: PLC0415
    if os.path.isfile(chain_path):
        shutil.copyfile(chain_path, copy + ".chain")
    try:
        SqliteEnvelopeStore(copy)
    except IntegrityError:
        return "it fails its integrity check against its own log and checkpoint"
    except (sqlite3.Error, ValueError, KeyError, TypeError) as e:
        return type(e).__name__
    return ""


def _count(copy: str, sql: str) -> int:
    db = sqlite3.connect(copy)
    try:
        return int(db.execute(sql).fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        db.close()


def _against_decisions(rows: "Sequence[Tuple[str, str]]", decided: "Set[str]") -> "Tuple[Set[str], List[str]]":
    """(requests the ledger shows as decided that the list does not hold, rows still waiting that the ledger shows as decided)."""
    return decided - {r for r, _ in rows}, [r for r, state in rows if state == "pending" and r in decided]


def _request_rows(copy: str) -> "List[Tuple[str, str]]":
    db = sqlite3.connect(copy)
    try:
        return [(str(r[0]), str(r[1])) for r in db.execute("SELECT id, state FROM requests")]
    finally:
        db.close()


# ── the ledger and its checkpoint (opened for reading only: opening an event store writes nothing) ─────────────
@dataclass
class _Ledger:
    problem: Optional[Problem] = None
    events: int = 0
    missions: Set[str] = field(default_factory=set)
    decided: Set[str] = field(default_factory=set)           # missions the ledger shows a person's approval or rejection for


def _read_ledger(path: str) -> _Ledger:
    from .mission.store import EventStore  # noqa: PLC0415
    if not os.path.isfile(path):
        return _Ledger()                                    # absent: whether that is a loss is for the other records to say
    anchor_path = path + ".anchor"
    try:
        store = EventStore(path, strict=False)              # strict=False: a ledger that fails its checks is reported, not raised
        report = store.check_integrity()
    except OSError as e:
        return _Ledger(Problem(LEDGER, path, _os_kind(e)))
    except UnicodeDecodeError:
        return _Ledger(Problem(LEDGER, path, DAMAGED, "it holds bytes that are not text"))
    except json.JSONDecodeError:
        return _Ledger(Problem(LEDGER, path, DAMAGED, "a record in it is not complete"))
    except (KeyError, TypeError, AttributeError):
        return _Ledger(Problem(LEDGER, path, WRONG_FORMAT, "a record lacks expected fields"))
    except Exception as e:  # noqa: BLE001  (whatever it is, the ledger cannot be used)
        return _Ledger(Problem(LEDGER, path, DAMAGED, type(e).__name__))
    events = store.all()
    out = _Ledger(events=len(events), missions={e.mission_id for e in events},
                  decided={e.mission_id for e in events if e.type in ("ApprovalGranted", "ApprovalRejected")})
    if not report.ok:
        if report.status == "invalid":
            out.problem = Problem(ANCHOR, anchor_path, DAMAGED, "the checkpoint is not valid")
        elif report.status == "truncated":
            out.problem = Problem(LEDGER, path, DAMAGED, f"it holds {report.count} record(s) and its checkpoint vouches for {report.anchored}")
        else:
            out.problem = Problem(LEDGER, path, DAMAGED, "its records do not match their checks: changed, reordered or removed")
    return out


def _anchor_record(path: str) -> "Tuple[Optional[dict], str]":
    try:
        return AnchorFile(path, anchor_key_from_env()).read(), ""
    except IntegrityError:
        return None, "the checkpoint is not valid"


# ── the check before the service starts ──────────────────────────────────────────────────────────────────────
def folder_problem(e: OSError) -> Problem:
    """What to say when the per-user state folder itself could not be made or used."""
    path = str(e.filename or "")
    blocking = isinstance(e, (FileExistsError, NotADirectoryError))
    return Problem(FOLDER, path, NOT_A_FOLDER if blocking else _os_kind(e, UNWRITABLE))


def inspect_startup(env: Mapping[str, str], *, lock_wait_s: float = LOCK_WAIT_S) -> Findings:
    """What stops the approval records from being used. Never raises: what cannot be checked is itself a problem."""
    paths = paths_from_env(env)
    if not paths:
        return Findings()
    try:
        return _inspect(paths, lock_wait_s)
    except Exception as e:  # noqa: BLE001  (fail closed, and say so in words)
        kind = _os_kind(e, UNCHECKED)
        return Findings([Problem(FOLDER, os.path.dirname(paths[REQUESTS]), kind, type(e).__name__)])


def _inspect(paths: Dict[str, str], lock_wait_s: float) -> Findings:
    found = Findings(_folder_problems(paths))
    if found.problems:
        return found
    bad: Dict[str, Problem] = {}

    def report(name: str, kind: str, detail: str = "", path: str = "") -> None:
        bad.setdefault(name, Problem(name, path or paths[name], kind, detail))

    # 1. every record that is there is a file this user can read and write (its journal files too)
    state: Dict[str, Tuple[str, int]] = {}
    for name, path in paths.items():
        state[name] = _stat(path)
        what = state[name][0]
        if what == "other":
            report(name, NOT_A_FILE)
        elif what == "denied":
            report(name, UNREADABLE)
        elif what == "file":
            kind = _access_problem(path)
            if kind:
                report(name, kind)
            for suffix in ("-wal", "-journal"):
                if name in TABLES and os.path.exists(path + suffix) and (_stat(path + suffix)[0] != "file" or _access_problem(path + suffix)):
                    report(name, UNREADABLE, f"its {suffix} file cannot be used", path + suffix)

    def readable(name: str) -> bool:
        return name in paths and name not in bad and state[name][0] == "file"

    # 2. the content of each database
    rows: List[Tuple[str, str]] = []
    empty: Set[str] = set()                                     # present but holding nothing: a loss only if something shows it was in use
    authority_records = 0
    for name in TABLES:
        if not readable(name):
            continue
        if state[name][1] == 0 and not os.path.exists(paths[name] + "-wal"):
            empty.add(name)
            continue
        kind = detail = ""
        for attempt in (0, 1):                                  # a second look: a copy taken while another process wrote can be torn
            try:
                with _Copy(paths[name]) as copy:
                    kind, detail = _sqlite_content(name, copy)
                    if not kind and name == REQUESTS:
                        rows = _request_rows(copy)
                    if not kind and name == AUTHORITY:
                        authority_records = _count(copy, "SELECT COUNT(*) FROM authority_log")
                        # a checkpoint that cannot be used is already reported as itself: the database is not blamed for it
                        chain_bad = "" if CHAIN in bad else _authority_chain(copy, paths[CHAIN])
                        if chain_bad:
                            _, own = _anchor_record(paths[CHAIN])
                            if own:
                                report(CHAIN, DAMAGED, own)
                            else:
                                kind, detail = DAMAGED, chain_bad
            except OSError as e:
                kind, detail = _os_kind(e), type(e).__name__
            if not kind or attempt:
                break
            time.sleep(0.25)
        if kind == EMPTY:
            empty.add(name)
        elif kind:
            report(name, kind, detail)

    # 3. the checkpoints, and the ledger with its own
    anchor_rec: Optional[dict] = None
    if readable(ANCHOR):
        anchor_rec, why = _anchor_record(paths[ANCHOR])
        if why:
            report(ANCHOR, DAMAGED, why)
    if readable(CHAIN):
        _, why = _anchor_record(paths[CHAIN])
        if why:
            report(CHAIN, DAMAGED, why)
    ledger = _Ledger()
    if LEDGER not in bad and ANCHOR not in bad:
        ledger = _read_ledger(paths[LEDGER])
        if ledger.problem is not None:
            bad.setdefault(ledger.problem.store, ledger.problem)
        elif state[LEDGER][0] == "absent" and anchor_rec and anchor_rec["count"] > 0:
            report(LEDGER, MISSING)

    # 4. what must exist, because something shows that approvals were in use
    in_use = bool(ledger.events or (anchor_rec and anchor_rec["count"]) or rows or LEDGER in bad and state[LEDGER][1])
    if in_use:
        needed = [REQUESTS, PROPOSALS, LEDGER] + ([ANCHOR] if ledger.events > 1 else []) + [n for n in (REPLAY, AUTHORITY, USAGE) if n in paths]
        if CHAIN in paths and authority_records:
            needed.append(CHAIN)
        for name in needed:
            if name in bad:
                continue
            if state[name][0] == "absent":
                report(name, MISSING)
            elif name in empty or state[name][1] == 0 and not os.path.exists(paths[name] + "-wal"):
                report(name, EMPTY)

    # 5. the list and the ledger tell the same story. The order they are written in (governed_writes/service.py) says what a crash can leave.
    # A request is written to the ledger, then added to the list; so the ledger may hold one that the list lacks, WHILE IT IS UNDECIDED. A
    # decision claims the row in the list first and only then writes to the ledger, and a row is never deleted: so every request the ledger
    # shows as approved or rejected has its row, and no row shown as decided there is still waiting here.
    if not bad and (rows or ledger.decided):
        orphans = [r for r, _ in rows if r not in ledger.missions]
        if orphans:
            report(LEDGER, DISAGREES, f"it has no record of {len(orphans)} request(s) that {REQUESTS} holds")
        else:
            forgotten, reopened = _against_decisions(rows, ledger.decided)
            if forgotten or reopened:
                # Another instance may have taken a decision between the copy of the list above and the reading of the ledger. The list is
                # copied again, now that the ledger has been read, before anything is called a disagreement.
                with _Copy(paths[REQUESTS]) as copy:
                    forgotten, reopened = _against_decisions(_request_rows(copy), ledger.decided)
            if forgotten:
                report(REQUESTS, DISAGREES, f"the ledger shows {len(forgotten)} request(s) as approved or rejected that this list does not hold")
            elif reopened:
                report(REQUESTS, DISAGREES, f"it shows {len(reopened)} request(s) as waiting that the ledger shows as already decided")

    found.problems = list(bad.values())
    if found.problems:
        return found                                        # nothing is opened where it lies while anything is wrong

    # 6. nobody else holds a database (a healthy one: this opens it, as the start would)
    for name in TABLES:
        if name in paths and state[name][0] == "file" and state[name][1]:
            kind = _lock_problem(paths[name], lock_wait_s)
            if kind:
                report(name, kind)
    found.problems = list(bad.values())
    if found.problems:
        return found

    # 7. an unfinished last ledger record: keep the bytes before the next append removes it
    if state[LEDGER][0] == "file":
        try:
            kept = _keep_unfinished(paths[LEDGER])
        except OSError as e:
            found.problems = [Problem(LEDGER, paths[LEDGER], _os_kind(e, UNWRITABLE),
                                      "it ends with an unfinished record, and no copy of it could be kept")]
            return found
        if kept:
            found.notes.append("the approval ledger ends with an unfinished record, as a crash or a full disk during a write leaves it; "
                               f"a copy of the whole file was kept at {kept}")
    return found


def _lock_problem(path: str, wait_s: float) -> str:
    try:
        had_log = os.path.exists(path + "-wal")
        db = sqlite3.connect(path, timeout=wait_s, isolation_level=None)
        try:
            no_checkpoint = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)      # Python 3.12 and later
            if no_checkpoint is not None and had_log:
                db.setconfig(no_checkpoint, True)              # closing the probe leaves the database and its log as they were
            db.execute("BEGIN IMMEDIATE")
            db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            db.execute("ROLLBACK")
        finally:
            db.close()
    except sqlite3.Error as e:
        text = str(e).lower()
        if "locked" in text or "busy" in text:
            return LOCKED
        if "full" in text:
            return DISK_FULL
        return UNWRITABLE if "readonly" in text or "read-only" in text else UNREADABLE
    return ""


def _keep_unfinished(path: str) -> str:
    """The path of the copy kept, or "" when the ledger ends with a complete record. Never overwrites anything."""
    with open(path, "rb") as fh:
        data = fh.read()
    tail = data[data.rfind(b"\n") + 1:]
    if not tail.strip():
        return ""
    try:
        json.loads(tail.decode("utf-8"))
        return ""
    except ValueError:
        pass
    kept = f"{path}.unfinished-{hashlib.sha256(data).hexdigest()[:16]}"
    try:
        with open(kept, "rb") as fh:
            if fh.read() == data:
                return kept
        raise FileExistsError(errno.EEXIST, "a different file already has the name of the copy", kept)
    except FileNotFoundError:
        pass
    partial = f"{kept}.{os.getpid()}.part"
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(partial, kept)
    except BaseException:
        try:
            os.unlink(partial)                              # our own half-made copy, never an original
        except OSError:
            pass
        raise
    return kept


# ── the check while the service runs ─────────────────────────────────────────────────────────────────────────
def identities(paths: Sequence[str]) -> "Dict[str, Tuple[int, int]]":
    """Which file each path is now (device and file number), for the files that exist. Only for files that are written in place."""
    out: Dict[str, Tuple[int, int]] = {}
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        out[path] = (st.st_dev, st.st_ino)
    return out


def live_problem(*, requests: str, ledger: str = "", ledger_bytes: int = 0, replay: str = "", authority: str = "", verify_ledger: bool = False,
                 opened: "Optional[Mapping[str, Tuple[int, int]]]" = None, listed: "Optional[Callable[[], Set[str]]]" = None) -> str:
    """"" while the records the running service holds are still usable, else one short line naming the file. Cheap, and it never opens a
    database. ``ledger_bytes``: how much of the ledger the service has written or read (0: none yet). ``verify_ledger`` reads the whole ledger
    from disk and checks it against its checkpoint: done before a decision is taken, because a decision cannot be recorded on a bad ledger.
    ``opened`` (:func:`identities`, taken when the service opened them): a database deleted since and made again, empty, by whatever opens it
    next is a different file, and is not the record the service started with. ``listed`` (with ``verify_ledger``) gives the requests the list
    holds, through the service's own connection: every request the ledger shows as approved or rejected must be among them, as at the start.
    It is asked AFTER the ledger is read, so a decision taken meanwhile cannot be mistaken for a lost row."""
    wanted = [(REQUESTS, requests)]
    if ledger and ledger_bytes:
        wanted += [(LEDGER, ledger), (ANCHOR, ledger + ".anchor")]
    if replay:
        wanted.append((REPLAY, replay))
    if authority:
        wanted += [(AUTHORITY, authority), (CHAIN, authority + ".chain")]
    for name, path in wanted:
        what, size = _stat(path)
        if what == "absent":
            if name == CHAIN:
                continue                                    # none until the first grant
            return f"{name} is missing"
        if what != "file":
            return f"{name} cannot be used"
        if not os.access(path, os.R_OK | os.W_OK):
            return f"{name} cannot be read and written"
        if opened and path in opened and identities([path]).get(path) != opened[path]:
            return f"{name} was replaced after the service started"
        if size == 0 and name not in (CHAIN,):
            return f"{name} is empty"
        if name == LEDGER and size < ledger_bytes:
            return f"{name} is shorter than what was written to it"
        if name in (ANCHOR, CHAIN) and _anchor_record(path)[1]:
            return f"{name} is damaged"
    if verify_ledger and ledger and ledger_bytes:
        seen = _read_ledger(ledger)
        if seen.problem is not None:
            return f"{seen.problem.store} is damaged"
        if listed is not None:
            try:
                forgotten = seen.decided - listed()
            except Exception:  # noqa: BLE001  (a list that cannot be read is not one to decide from)
                return f"{REQUESTS} cannot be read"
            if forgotten:
                return f"{REQUESTS} does not hold {len(forgotten)} request(s) that {LEDGER} shows as approved or rejected"
    return ""


# ── saying it ────────────────────────────────────────────────────────────────────────────────────────────────
TITLE = "Agentic Apps did not start: the saved approval records are damaged or cannot be used."
NOT_DONE = ("Nothing was started. No change was approved, rejected or run. No approval record was repaired, replaced or deleted, and no new "
            "empty one was created. Whether anything is waiting for your approval is unknown: do not assume that nothing is.")


def _advice(problems: Sequence[Problem], paths: Mapping[str, str]) -> List[str]:
    kinds = {p.kind for p in problems}
    out: List[str] = []
    if kinds & {UNREADABLE, UNWRITABLE}:
        out.append("- Permissions: give your user account read and write access to the file or folder named above, and close any program "
                   "(backup, sync, antivirus) that holds it. Then press Start again. Nothing is lost.")
    if LOCKED in kinds:
        out.append("- Locked: close other copies of this app and any program that has the file open. Then press Start again. Nothing is lost.")
    if DISK_FULL in kinds:
        out.append("- Disk space: free some space, then press Start again. Nothing is lost.")
    if UNCHECKED in kinds:
        out.append("- Press Start again. If this repeats, keep the files and report the message above.")
    content = [p for p in problems if p.kind not in SURROUNDINGS]
    if not content:
        out.append("Do not delete or replace any of these files to get past this message.")
        return out
    records = os.path.dirname(paths[REQUESTS]) if REQUESTS in paths else os.path.dirname(content[0].path)
    keep_all = os.path.dirname(paths.get(AUTHORITY) or paths.get(REPLAY) or records)
    names = {p.store for p in content}
    if FOLDER in names:
        out.append("- Move the file that is in the folder's place somewhere else (do not delete it), restore the folder from your backup if you "
                   "have one, then press Start again.")
        return out
    out.append(f"1. Quit the app. Before changing anything, copy this whole folder somewhere safe: {keep_all}")
    out.append("2. If you have a backup of that whole folder, restore all of it together, never a single file. An older backup can show changes "
               "you already decided as waiting again, and can undo a revocation: check each application, and your agents, before approving "
               "anything.")
    out.append("3. Or start new approval records. You lose, in the app, every change waiting for your approval (none of them will run) and the "
               "history of what was approved and rejected. A proposal you rejected can then come back as a new one, with nothing to show you "
               "rejected it; it runs only if you approve it. For anything else an agent proposes again, what happens depends on the operation "
               "(only application installs were tested), so check the application before approving. The records in your connected applications "
               "are not touched.")
    step = (f"   To do it: in {records}, make a new folder and MOVE into it (never delete) those of these that exist: {', '.join(RECORD_SET)}, "
            "and any file with one of these names followed by -wal, -shm or -journal.")
    if REPLAY in names:
        step += (f" Move {os.path.basename(paths[REPLAY])} (and its -wal, -shm files) there too. If you ever set APPROVAL_SECRET or "
                 "AGENTIC_OS_APPROVAL_SECRET yourself, change it first, or a used single-use authorization could be accepted again.")
    if names & set(AUTHORITY_SET):
        step += (f" Move {', '.join(os.path.basename(paths[n]) for n in AUTHORITY_SET if n in paths)} (and their -wal, -shm files) there too. "
                 "Then disconnect every agent and connect it again.")
    out.append(step + " Then press Start.")
    return out


def render(problems: Sequence[Problem], paths: Mapping[str, str]) -> str:
    """The diagnostic a person reads: what is damaged, where, what was not done, what they can do."""
    lines = [TITLE, "", "What is wrong:"]
    for p in problems:
        lines.append(f"- {os.path.basename(p.path) or p.path} ({HOLDS.get(p.store, p.store)}): {p.says()}.")
        lines.append(f"  Where: {p.path}")
    lines += ["", "What was not done:", NOT_DONE, "", "What you can do:"]
    lines += _advice(problems, paths)
    lines += ["", f"More: {DOC}"]
    return "\n".join(lines)


def summary(problems: Sequence[Problem]) -> str:
    """At most 200 characters, for a reader that shows only one line."""
    first = problems[0]
    more = f" (+{len(problems) - 1} more)" if len(problems) > 1 else ""
    return f"{os.path.basename(first.path)}: {SAYS.get(first.kind, first.kind)}{more}. Nothing was approved or run; keep the files."[:200]


def handoff_record(problems: Sequence[Problem], text: str) -> str:
    """The launcher's one-line error record. ``report`` is cut, at a line, if the line would be longer than the launcher accepts."""
    lines = text.split("\n")
    while True:
        body = "\n".join(lines) + ("" if len(lines) == len(text.split("\n")) else "\n[cut: the full text is on the service's error output]")
        record = json.dumps({"v": 1, "event": "error", "code": CODE, "detail": summary(problems), "report": body}, separators=(",", ":"))
        if len(record) <= MAX_RECORD or len(lines) <= 1:
            return record
        lines = lines[:-1]


def refuse(problems: Sequence[Problem], env: Mapping[str, str]) -> int:
    """Say why the service does not start: on stderr, and to the launcher through its hand-off channel. Returns the exit code. No secret is
    in either: the service made none yet."""
    from .local_serve import ENV_HANDOFF, _handoff_writer  # noqa: PLC0415
    text = render(problems, paths_from_env(env))
    spec = (env.get(ENV_HANDOFF) or "").strip().lower()
    if spec:
        try:
            write, close = _handoff_writer(spec)
            write(handoff_record(problems, text))
            close()
        except (ValueError, OSError):
            pass                                            # stderr below still says it
    try:
        sys.stderr.write("refusing to start: " + text + "\n")
        sys.stderr.flush()
    except OSError:
        pass
    return EXIT


__all__ = ["Problem", "Findings", "inspect_startup", "live_problem", "render", "summary", "handoff_record", "refuse", "paths_from_env",
           "CODE", "DOC"]
