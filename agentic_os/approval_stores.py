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
the list holds a request the ledger does not, lacks one the ledger shows as decided, shows as waiting one the ledger shows as decided, shows a
request as approved, rejected or carried out that the ledger has no decision for, or lacks a request the ledger records as already added to it
(``LISTED``). Older copies that pass all five start. Among them are the list, the ledger and their checkpoint put back together (they agree),
and a list that lacks only a request the ledger has no such record for: one made before ``LISTED`` existed and not yet adopted
(``GovernedWrites.adopt_waiting``), or one whose record a crash or a failed write kept from being made. A crash while a request is being made
leaves a parked request with no row and no such record, which is not a fault, so a waiting request can still be out of view in those cases.
A future feature that removes a row from the list must keep this rule true (it refuses a list that lacks a recorded row).
docs/APPROVAL_STORE_RECOVERY.md has the tested cases.

``apps.sqlite`` is not an approval record: approved installations are written to it. It is checked here, and only here, for two things: that it
is a usable database, and that it holds an application when the list shows an installation as approved and carried out. A person who is shown
"done and verified" for an application that the file has lost is told the truth, in place of a start over an empty file.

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
#: Not approval records: what approved changes are written to. ``apps.sqlite`` is checked here only because an approved installation that the
#: app then shows as done and verified must still be there; ``corrections.sqlite`` only before a decision (:func:`journal_problem`).
APPS, CORRECTIONS = "apps.sqlite", "corrections.sqlite"
INSTALL = "apps.request_install"                    # the action of a request to install an application (governed_writes/actions.py)
ENV_APPS = "AGENTIC_OS_APPS"
#: The dashboards' own file (saved views, metric history, reported test results). Not an approval or pending-write record: it is checked here
#: only so that a damaged one is explained, and kept as it is, in place of a traceback. See :data:`PARTIAL`.
DASHBOARDS = "dashboards.sqlite"
ENV_DASHBOARDS_DIR = "AGENTIC_OS_DASHBOARDS_DIR"
#: The notes and reminders a person tracks in Today (agentic_os/capture.py). Same standing as the dashboards' file.
CAPTURE = "capture.db"
ENV_CAPTURE_DB = "AGENTIC_OS_CAPTURE_DB"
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
    APPS: "the installed applications and their records: approved installations are written to it, not to an approval record",
    CORRECTIONS: "the journal of payment corrections: not an approval record",
    DASHBOARDS: "the dashboards' saved views, metric history and reported test results: not an approval record",
    CAPTURE: "the notes and reminders you track in Today: not an approval record",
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
    # a crash can leave a file that has one table and not yet the other (app_definitions.AppStore makes them one after the other)
    APPS: {"apps": {"tenant", "id", "version", "definition", "digest", "contracts", "installed_by", "installed"}},
    DASHBOARDS: {"metric_points": {"dashboard", "metric", "project", "day", "num", "den", "at"},
                 "saved_views": {"id", "owner", "name", "dashboard", "filters", "layout", "is_default", "created_at", "updated_at"},
                 "qa_runs": {"run_id", "project", "suite", "environment", "platform", "product", "at", "origin", "ref", "url",
                             "evidence_verified", "ingested_at", "ingested_by"},
                 "qa_results": {"run_id", "project", "suite", "platform", "test_id", "status", "severity", "detail", "requirements",
                                "duration_ms"}},
}
TABLES[CAPTURE] = {"captures": {"tenant", "project", "id", "actor", "updated", "doc"}}
#: databases whose tables are made one after the other, so that a crash can leave some of them: each one that is there must be as expected,
#: and a file that has tables but none of these is not this store
PARTIAL = (DASHBOARDS,)

# kinds: the first four are about the surroundings (nothing is lost once they are fixed); the rest about the content
UNREADABLE, UNWRITABLE, LOCKED, DISK_FULL = "unreadable", "unwritable", "locked", "disk_full"
UNCHECKED = "unchecked"
NOT_A_FILE, NOT_A_FOLDER, MISSING, EMPTY = "not_a_file", "not_a_folder", "missing", "empty"
NOT_A_DATABASE, DAMAGED, WRONG_FORMAT, DISAGREES = "not_a_database", "damaged", "wrong_format", "disagrees"
SURROUNDINGS = (UNREADABLE, UNWRITABLE, LOCKED, DISK_FULL, UNCHECKED)

#: the states a request is in only once a person's approval or rejection is in the ledger (governed_writes/service.py sets them after
#: ``runtime.approve``, which appends that record first). Not in it: ``failed``, ``expired`` and ``outcome_unknown``, which can end without one.
DECIDED_STATES = ("executed_verified", "executed_unverified", "no_change", "previewed", "rejected")

#: The ledger event the service appends AFTER a request's row is committed to the list (governed_writes/service.py). The ledger's parking record
#: comes BEFORE the row, so a crash between the two leaves a parked request with no row; this event never exists without its row, and rows are
#: never deleted. It says only that the row existed: it is no decision, and nothing reads it as one.
LISTED = "RequestListed"
LACKS = "lacks_listed"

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
    LACKS: "it lacks requests that the approval ledger records as already in it: it is an older copy, or it lost its newest rows",
}


@dataclass(frozen=True)
class Problem:
    store: str                  # one of the names above
    path: str
    kind: str
    detail: str = ""            # fixed text of ours, or an exception's type name: never file content

    def says(self) -> str:
        if self.upgrade():
            return UPGRADE_SAYS
        return SAYS.get(self.kind, self.kind) + (f" ({self.detail})" if self.detail else "")

    def upgrade(self) -> bool:
        """A missing checkpoint of a ledger that looks like one v0.4.34 or older left: it holds none of the records only 0.7 builds write
        (``_Ledger.newer``), and there is no authority log or authority checkpoint, which 0.6 and later keep. Still missing, with the same
        advice; only the words differ."""
        return self.store == ANCHOR and self.kind == MISSING and self.detail == FROM_0_4


#: the ``detail`` of a missing checkpoint when nothing shows a build later than v0.4.34 (see ``Problem.upgrade``)
FROM_0_4 = "from_0_4"
UPGRADE_SAYS = ("none was made yet: the ledger's records look like those of v0.4.34 and older, which kept no checkpoint. After an upgrade from "
                "them this is expected, once")
TITLE_UPGRADE = "Agentic Apps did not start: its approval records come from v0.4.34 or older and must be accepted once after the upgrade."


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
    if (env.get(ENV_APPS) or "").strip() == "1":
        out[APPS] = os.path.join(writes, APPS)
    dashboards = (env.get(ENV_DASHBOARDS_DIR) or "").strip()
    if dashboards:
        out[DASHBOARDS] = os.path.join(dashboards, DASHBOARDS)
    capture = (env.get(ENV_CAPTURE_DB) or "").strip()
    if capture:
        out[CAPTURE] = capture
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
        if name in PARTIAL and not present & set(wanted):
            return WRONG_FORMAT, "it holds none of the tables this version uses"
        for table, columns in wanted.items():
            if table not in present:
                if name in PARTIAL:
                    continue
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


def _installs_carried_out(copy: str) -> int:
    """How many requests to install an application the list shows as carried out."""
    marks = ",".join("?" for _ in ("executed_verified", "executed_unverified"))
    db = sqlite3.connect(copy)
    try:
        return int(db.execute(f"SELECT COUNT(*) FROM requests WHERE action=? AND state IN ({marks})",
                              (INSTALL, "executed_verified", "executed_unverified")).fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        db.close()


def _against_decisions(rows: "Sequence[Tuple[str, str]]", decided: "Set[str]") -> "Tuple[Set[str], List[str]]":
    """(requests the ledger shows as decided that the list does not hold, rows still waiting that the ledger shows as decided)."""
    return decided - {r for r, _ in rows}, [r for r, state in rows if state == "pending" and r in decided]


def _unrecorded(rows: "Sequence[Tuple[str, str]]", decided: "Set[str]") -> List[str]:
    """Rows in a state that only a decision leads to, for which the ledger has no decision. ``rows`` must have been read BEFORE the ledger:
    the ledger gets the decision first, so a row seen as decided is already in a ledger read after it."""
    return [r for r, state in rows if state in DECIDED_STATES and r not in decided]


def _lacking(rows: "Sequence[Tuple[str, str]]", listed: "Set[str]") -> "Set[str]":
    """Requests the ledger records as added to the list, in any state, that the list does not hold. A row is never deleted."""
    return listed - {r for r, _ in rows}


def list_problem(rows: "Mapping[str, str]", events: "Sequence[Any]") -> str:
    """"" when the list (``rows``: request id -> state) and the ledger's ``events`` tell the same story, judged by every comparison the start
    check makes between them (step 5), else one short line. For the service's own use when it holds both open: it never opens a file."""
    missions = {e.mission_id for e in events}
    decided = {e.mission_id for e in events if e.type in ("ApprovalGranted", "ApprovalRejected")}
    listed = {e.mission_id for e in events if e.type == LISTED}
    pairs = [(str(r), str(s)) for r, s in rows.items()]
    if any(r not in missions for r, _ in pairs):
        return f"{REQUESTS} holds a request that {LEDGER} has no record of"
    forgotten, reopened = _against_decisions(pairs, decided)
    if forgotten or reopened:
        return f"{REQUESTS} and {LEDGER} disagree about what was decided"
    if _lacking(pairs, listed):
        return f"{REQUESTS} does not hold a request that {LEDGER} records as added to it"
    if _unrecorded(pairs, decided):
        return f"{LEDGER} holds no decision for a request that {REQUESTS} shows as decided"
    return ""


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
    listed: Set[str] = field(default_factory=set)            # requests the ledger records as already added to the list (``LISTED``)
    newer: bool = False                                      # it holds a record only builds that keep a checkpoint write (``LISTED``, ``ADOPTED``)


def _read_ledger(path: str) -> _Ledger:
    from .mission.store import EventStore  # noqa: PLC0415
    if not os.path.isfile(path):
        return _Ledger()                                    # absent: whether that is a loss is for the other records to say
    anchor_path = path + ".anchor"
    try:
        store = EventStore(path, strict=False, require_anchor=False)     # a reader: a ledger that fails its checks is reported, not raised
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
                  decided={e.mission_id for e in events if e.type in ("ApprovalGranted", "ApprovalRejected")},
                  listed={e.mission_id for e in events if e.type == LISTED}, newer=any(e.type in (LISTED, ADOPTED) for e in events))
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
    capture_rows = 0                                            # notes capture.db holds
    installs = apps_held = 0                                    # installations the list shows as carried out; applications apps.sqlite holds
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
                        installs = _installs_carried_out(copy)
                    if not kind and name == APPS:
                        apps_held = _count(copy, "SELECT COUNT(*) FROM apps")
                    if not kind and name == CAPTURE:
                        capture_rows = _count(copy, "SELECT COUNT(*) FROM captures")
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
    # a ledger without a checkpoint looks like one v0.4.34 left only when nothing shows a later build: no record only 0.7 builds write, and no
    # authority log or its checkpoint, which 0.6 builds keep and v0.4.34 did not have (a 0.6 ledger, or a cut 0.7 one, is damage)
    from_0_4 = not ledger.newer and authority_records == 0 and not (CHAIN in paths and state.get(CHAIN, ("absent",))[0] != "absent")
    if in_use:
        needed = [REQUESTS, PROPOSALS, LEDGER] + ([ANCHOR] if ledger.events >= 1 else []) + [n for n in (REPLAY, AUTHORITY, USAGE) if n in paths]
        if CHAIN in paths and authority_records:
            needed.append(CHAIN)
        for name in needed:
            if name in bad:
                continue
            if state[name][0] == "absent":
                report(name, MISSING, FROM_0_4 if name == ANCHOR and from_0_4 else "")
            elif name in empty or state[name][1] == 0 and not os.path.exists(paths[name] + "-wal"):
                report(name, EMPTY)

    # 4b. an installation that was approved and carried out is in apps.sqlite. The application is written there BEFORE its request is marked
    # as carried out, and nothing removes an application, so a list that shows one and a file that holds none means the file was lost, emptied
    # or replaced: the app would start with its applications gone, and the approvals would still say "done and verified".
    if APPS in paths and installs and APPS not in bad:
        lost = f"{installs} installation(s) were approved and carried out, and the file holds no application"
        if state[APPS][0] == "absent":
            report(APPS, MISSING, lost)
        elif APPS in empty or apps_held == 0:
            report(APPS, EMPTY, lost)

    # 4c. A note is never deleted, and ``capture.db.used`` is written when the first one is saved. A file that holds none although that marker is
    # there has lost them: that is not a first start. (Without the marker, an empty or missing file is taken for a first start: a profile made before
    # the marker existed, or one whose marker was lost too, cannot be told apart.)
    if CAPTURE in paths and CAPTURE not in bad and os.path.exists(paths[CAPTURE] + ".used"):
        gone = "notes were saved here before, and the file holds none now"
        if state[CAPTURE][0] == "absent":
            report(CAPTURE, MISSING, gone)
        elif CAPTURE in empty or capture_rows == 0:
            report(CAPTURE, EMPTY, gone)

    # 5. the list and the ledger tell the same story. The order they are written in (governed_writes/service.py) says what a crash can leave.
    # A request is written to the ledger, then added to the list; so the ledger may hold one that the list lacks, WHILE IT IS UNDECIDED. A
    # decision claims the row in the list first and only then writes to the ledger, and a row is never deleted: so every request the ledger
    # shows as approved or rejected has its row, and no row shown as decided there is still waiting here. By the same order, a row that shows a
    # request as approved, rejected or carried out has its decision in the ledger. The ledger's ``LISTED`` record is written only after the row is
    # committed, so a request it records has its row whatever happened in between: a crash between the two writes leaves no ``LISTED`` record.
    if not bad and (rows or ledger.decided or ledger.listed):
        orphans = [r for r, _ in rows if r not in ledger.missions]
        if orphans:
            report(LEDGER, DISAGREES, f"it has no record of {len(orphans)} request(s) that {REQUESTS} holds")
        else:
            forgotten, reopened = _against_decisions(rows, ledger.decided)
            lacking = _lacking(rows, ledger.listed)
            if forgotten or reopened or lacking:
                # Another instance may have taken a decision, or made a request, between the copy of the list above and the reading of the
                # ledger. The list is copied again, now that the ledger has been read, before anything is called a disagreement.
                with _Copy(paths[REQUESTS]) as copy:
                    fresh = _request_rows(copy)
                forgotten, reopened = _against_decisions(fresh, ledger.decided)
                lacking = _lacking(fresh, ledger.listed)
            unrecorded = _unrecorded(rows, ledger.decided)                  # the list as first read: before the ledger
            if forgotten:
                report(REQUESTS, DISAGREES, f"the ledger shows {len(forgotten)} request(s) as approved or rejected that this list does not hold")
            elif reopened:
                report(REQUESTS, DISAGREES, f"it shows {len(reopened)} request(s) as waiting that the ledger shows as already decided")
            elif lacking:
                report(REQUESTS, LACKS, f"the ledger records {len(lacking)} request(s) as added to this list that it does not hold")
            elif unrecorded:
                report(LEDGER, DISAGREES, f"it holds no approval or rejection for {len(unrecorded)} request(s) that {REQUESTS} shows as "
                                          "approved, rejected or carried out")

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
                 opened: "Optional[Mapping[str, Tuple[int, int]]]" = None, listed: "Optional[Callable[[], Mapping[str, str]]]" = None) -> str:
    """"" while the records the running service holds are still usable, else one short line naming the file. Cheap, and it never opens a
    database. ``ledger_bytes``: how much of the ledger the service has written or read (0: none yet). ``verify_ledger`` reads the whole ledger
    from disk and checks it against its checkpoint: done before a decision is taken, because a decision cannot be recorded on a bad ledger.
    ``opened`` (:func:`identities`, taken when the service opened them): a database deleted since and made again, empty, by whatever opens it
    next is a different file, and is not the record the service started with. ``listed`` (with ``verify_ledger``) gives each request the list
    holds and its state, through the service's own connection. As at the start, every request the ledger shows as approved or rejected, and every
    one it records as added to the list (``LISTED``), must be among them, and every request in a state that only a decision leads to
    (``DECIDED_STATES``) must have its decision in the ledger. It is asked twice, once before the ledger is read and once after, so that a
    decision or a request taken meanwhile is not mistaken for either fault."""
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
        before: "Mapping[str, str]" = {}
        if listed is not None:
            try:
                before = listed()                           # first: a decision reaches the ledger before its row, so this is never ahead of it
            except Exception:  # noqa: BLE001  (a list that cannot be read is not one to decide from)
                return f"{REQUESTS} cannot be read"
        seen = _read_ledger(ledger)
        if seen.problem is not None:
            return f"{seen.problem.store} is damaged"
        if listed is not None:
            try:
                held = set(listed())                        # and again, after: a decision or a request taken meanwhile cannot be mistaken for a lost row
            except Exception:  # noqa: BLE001
                return f"{REQUESTS} cannot be read"
            forgotten = seen.decided - held
            if forgotten:
                return f"{REQUESTS} does not hold {len(forgotten)} request(s) that {LEDGER} shows as approved or rejected"
            lacking = seen.listed - held                    # the same rule as at the start: a row is committed before its record is written
            if lacking:
                return f"{REQUESTS} does not hold {len(lacking)} request(s) that {LEDGER} records as added to it"
            unrecorded = _unrecorded(list(before.items()), seen.decided)
            if unrecorded:
                return f"{LEDGER} holds no approval or rejection for {len(unrecorded)} request(s) that {REQUESTS} shows as decided"
    return ""


def target_problem(name: str, path: str, opened: "Optional[Mapping[str, Tuple[int, int]]]" = None, *, write: bool = True,
                   nonempty: bool = False) -> str:
    """"" while a file that an approved change is written to is still the one the service holds, else one short line. It never opens the
    file. Not there at all is fine for one the service never opened (it is made when first needed)."""
    what, size = _stat(path)
    if what == "absent":
        return f"{name} is missing" if opened and path in opened else ""
    if what != "file":
        return f"{name} cannot be used"
    if not os.access(path, os.R_OK | (os.W_OK if write else 0)):
        return f"{name} cannot be read and written" if write else f"{name} cannot be read"
    if opened and path in opened and identities([path]).get(path) != opened[path]:
        return f"{name} was replaced after the service started"
    if nonempty and size == 0:
        return f"{name} is empty"
    return ""


def journal_problem(path: str, opened: "Optional[Mapping[str, Tuple[int, int]]]" = None, *, held: bool = False) -> str:
    """The same for the payment-correction journal, before a decision that needs it. ``held``: this process has it open already. Only then is
    the file not looked into: closing any descriptor of a file drops the locks this process holds on it. Otherwise its first bytes must say it
    is a database, because opening one that is not ends the decision after the request was claimed."""
    wrong = target_problem(CORRECTIONS, path, opened, write=False)
    if wrong or held:
        return wrong
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except FileNotFoundError:
        return ""
    except OSError:
        return f"{CORRECTIONS} cannot be read"
    return f"{CORRECTIONS} is not a database" if head and head != b"SQLite format 3\x00" else ""


# ── adopting a log that never had a checkpoint: an explicit operator action, never automatic ──────────────────
#: the ledger record of an adoption. It is not about any request: its mission id is empty.
ADOPTED = "CheckpointAdopted"

CANNOT_TELL = ("This command cannot tell a log that never had a checkpoint from one whose checkpoint was deleted, and it cannot tell "
               "whether records were removed from the end of either. Running it with --confirm is you vouching for this log.")


@dataclass
class Adoption:
    ledger: str
    kind: str = "ledger"                                    # "ledger": the approval records (list and ledger compared); "log": any event log
    flag: str = ""                                          # how the command names this log again
    gaps: int = -1                                          # a database log: numbers no record has (-1: numbering was checked to be complete)
    refused: List[str] = field(default_factory=list)       # why nothing can be adopted; empty when it can
    records: int = 0
    unchained: int = 0                                      # records no hash covers: nothing shows they are unaltered
    sha256: str = ""                                        # of the log as verified: what --confirm names
    first: float = 0.0
    last: float = 0.0
    requests: List[Dict[str, Any]] = field(default_factory=list)
    adopted: bool = False                                   # the log has its checkpoint now
    appended: bool = False                                  # this run wrote the adoption record into the log
    finishing: bool = False                                 # an earlier run wrote its record and not the checkpoint: this run writes only the checkpoint
    earlier_by: str = ""
    unfinished: int = 0                                     # bytes of an unfinished last line (a crash during an append): set aside by the adoption
    set_aside: str = ""                                     # the copy of the whole file kept before it was set aside


#: said after every reason that names a damaged line: this command verifies, it never edits what it was asked to vouch for
DAMAGED_LOG = ("This command repairs nothing. Restore the log from a backup taken before the damage; if there is none, keep a copy of the file, "
               "correct the named line by hand in the original, and run this command again.")


def _verify_ledger_for_adoption(path: str, found: Adoption) -> "List[Any]":
    from .mission.store import MARKER_KEY, Event, verify_chain  # noqa: PLC0415
    with open(path, "rb") as fh:
        data = fh.read()
    # A last line without its newline is what a crash during an append leaves. Complete (it parses): it is a record, as the log's own reader
    # takes it. Not complete: it was never acknowledged, the next append removes it, and adoption sets it aside the same way, with a copy
    # of the whole file kept first. What is verified, confirmed and recorded is the log without that line; no complete record is dropped.
    end = data.rfind(b"\n") + 1
    tail = data[end:]
    verified = data
    if tail:
        complete = False
        if tail.strip():
            try:
                json.loads(tail.decode("utf-8"))
                complete = True
            except ValueError:
                pass
        if not complete:
            verified, found.unfinished = data[:end], len(tail)
    found.sha256 = hashlib.sha256(verified).hexdigest()
    name = os.path.basename(path)
    events, hashed_seen = [], False
    for number, line in enumerate(verified.splitlines(), 1):
        try:
            d = json.loads(line.decode("utf-8"))
            if MARKER_KEY in d:
                found.refused.append(f"{name} carries a format marker (line {number}): a sealed log is not adopted. Open it with the "
                                     "build that sealed it")
                return []
            e = Event(type=str(d["type"]), mission_id=str(d["mission_id"]), payload=d["payload"], seq=int(d["seq"]), ts=float(d["ts"]),
                      prev=str(d.get("prev", "")), hash=str(d.get("hash", "")))
        except (ValueError, KeyError, TypeError, AttributeError):
            what = "is blank" if not line.strip() else "is not a complete record"
            found.refused.append(f"{name} line {number} {what}. {DAMAGED_LOG}")
            return []
        if e.seq != number:
            found.refused.append(f"{name} line {number} is numbered {e.seq}: a record is missing, repeated or out of order. {DAMAGED_LOG}")
            return []
        if hashed_seen and not e.hash:
            found.refused.append(f"{name} line {number} has no hash although earlier records have one: it was added by something that does "
                                 f"not chain its records. {DAMAGED_LOG}")
            return []
        hashed_seen = hashed_seen or bool(e.hash)
        events.append(e)
    chain = verify_chain(events)
    if not chain.ok:
        found.refused.append(f"{name}: {chain.reason} (record {chain.first_bad_seq}). {DAMAGED_LOG}")
        return []
    found.records, found.unchained = len(events), chain.unchained
    found.first, found.last = (events[0].ts, events[-1].ts) if events else (0.0, 0.0)
    if events and events[-1].type == ADOPTED and isinstance(events[-1].payload, dict):
        body = verified.rstrip(b"\n")
        prefix = verified[:body.rfind(b"\n") + 1]
        # the record was written after the verified bytes; a last line that lacked its newline had one added in front of it
        if events[-1].payload.get("ledger_sha256") in (hashlib.sha256(prefix).hexdigest(), hashlib.sha256(prefix[:-1]).hexdigest()):
            found.finishing, found.earlier_by = True, str(events[-1].payload.get("by", ""))
    return events


def _log_problems(path: str, found: Adoption) -> "List[Any]":
    """What every adoption needs, whatever the log is: no checkpoint file of any kind, a verified log, and no service using it."""
    from .mission.integrity import running_services  # noqa: PLC0415
    anchor = path + ".anchor"
    if os.path.lexists(anchor):
        found.refused.append(f"{os.path.basename(anchor)} exists. This command never replaces a checkpoint, whatever state it is in")
        return []
    if _stat(path)[0] != "file" or not _stat(path)[1]:
        found.refused.append(f"{os.path.basename(path)} is missing, empty or not a file: there is nothing to adopt")
        return []
    try:
        events = _verify_ledger_for_adoption(path, found)
    except OSError as e:
        found.refused.append(f"{os.path.basename(path)} cannot be read ({type(e).__name__})")
        return []
    if not found.refused:
        live = running_services(path)
        if live:
            found.refused.append(f"{live} running service(s) announced that they use this log: stop the service first (this command does not stop it)")
    return events


def approval_ledger_folder(path: str) -> str:
    """The approval records folder when ``path`` is the approval ledger (``events.jsonl`` beside ``requests.sqlite``), else "". That ledger
    is adopted with ``--writes-dir``, which compares it with the list of requests; the list is what shows a ledger that was swapped."""
    folder = os.path.dirname(os.path.abspath(path))
    if os.path.basename(path) == LEDGER and os.path.lexists(os.path.join(folder, REQUESTS)):
        return folder
    return ""


def adopt_database(label: str, flag: str, open_store: "Callable[[], Any]", *, confirm: str = "", by: str = "") -> Adoption:
    """The same for an event log in a database (Postgres, DuckDB). Without ``confirm`` it only says what would be trusted. No record that is
    there is changed either way."""
    from .mission.integrity import AdoptionIncomplete  # noqa: PLC0415
    found, store = Adoption(label, kind="log", flag=flag, gaps=0), None
    try:
        store = open_store()
        why, events, found.sha256 = store.inspect_adoption()
        if why:
            found.refused.append(f"{label}: {why}")
            return found
        found.records, found.unchained = len(events), sum(not e.hash for e in events)
        found.gaps = events[-1].seq - events[0].seq + 1 - len(events)
        found.first, found.last = events[0].ts, events[-1].ts
        if not confirm:
            return found
        if not by.strip():
            found.refused.append("name the person who vouches for this log (--by)")
        elif confirm != found.sha256:
            found.refused.append("--confirm does not name the log as it is now: look at it again and confirm what is shown")
        else:
            found.appended = store.adopt_anchor(confirm, ADOPTED, {
                "by": by.strip()[:200], "at": time.time(), "records": found.records, "unchained_records": found.unchained,
                "ledger_sha256": found.sha256, "statement": "an operator vouched for a log that had no checkpoint"}) is not None
            found.finishing, found.adopted = not found.appended, True
    except AdoptionIncomplete as e:
        found.appended = True
        found.refused.append(str(e))
    except Exception as e:  # noqa: BLE001 - the driver's own errors: they can name the server, so only a refusal of ours is quoted
        found.refused.append(str(e) if isinstance(e, (IntegrityError, ImportError)) else
                             f"{label} could not be read or written ({type(e).__name__}): is it reachable, and is every service that uses it stopped?")
    finally:
        if store is not None:
            store.close()
    return found


def inspect_log_adoption(path: str) -> Adoption:
    """Whether any file event log can be given its first checkpoint, and what would be trusted. Changes nothing."""
    found = Adoption(path, kind="log", flag=f"--log {path}")
    folder = approval_ledger_folder(path)
    if folder:
        found.refused.append(f"{os.path.basename(path)} is the approval ledger: {REQUESTS} is beside it. --log would adopt it without comparing it "
                             "with the list of requests, and the checkpoint it leaves cannot be replaced afterwards. Use "
                             f"`agentic-os ledger adopt-checkpoint --writes-dir {folder}` (the desktop app: `redevops-sidecar records "
                             "adopt-checkpoint`)")
        return found
    _log_problems(path, found)
    return found


def inspect_adoption(env: Mapping[str, str]) -> Adoption:
    """Whether the approval ledger of these settings can be given its first checkpoint, and what would be trusted. Changes nothing."""
    paths = paths_from_env(env)
    if not paths:
        return Adoption("", refused=[f"no approval records are configured: set {ENV_WRITES_DIR} or pass --writes-dir "
                                                    "(the approval records), or pass --log FILE (any other event log)"])
    ledger = paths[LEDGER]
    found = Adoption(ledger, flag=f"--writes-dir {os.path.dirname(ledger)}")
    events = _log_problems(ledger, found)
    if found.refused:
        return found
    # everything the start check says, except the one thing this command is for
    for p in inspect_startup(env).problems:
        if not (p.store == ANCHOR and p.kind == MISSING):
            found.refused.append(f"{p.store}: {p.says()}")
    if found.refused:
        return found
    try:
        with _Copy(paths[REQUESTS]) as copy:
            db = sqlite3.connect(copy)
            try:
                db.row_factory = sqlite3.Row
                found.requests = [dict(r) for r in db.execute("SELECT id, state, action, requester, created FROM requests ORDER BY created")]
            finally:
                db.close()
    except (OSError, sqlite3.Error) as e:
        found.refused.append(f"{REQUESTS} cannot be read ({type(e).__name__})")
        return found
    wrong = list_problem({r["id"]: r["state"] for r in found.requests}, events)
    if wrong:
        found.refused.append(wrong)
    return found


def _adopt(found: Adoption, confirm: str, by: str) -> Adoption:
    """Write what ``found`` verified. The checkpoint is made ready before the record is written, so a failure to write it changes nothing;
    a record written without its checkpoint is said so, and a second run writes only the checkpoint."""
    from .mission.integrity import AdoptionIncomplete  # noqa: PLC0415
    from .mission.store import EventStore  # noqa: PLC0415
    if found.refused:
        return found
    if not by.strip():
        found.refused.append("name the person who vouches for this log (--by)")
        return found
    if confirm != found.sha256:
        found.refused.append("--confirm does not name the log as it is now: look at it again and confirm what is shown")
        return found
    if found.unfinished and not found.finishing:
        try:
            found.set_aside = _keep_unfinished(found.ledger)       # the whole file, as it is, before anything changes
        except OSError as e:
            found.refused.append(f"nothing was adopted: the unfinished last line could not be set aside, because no copy of the file could be "
                                 f"kept ({type(e).__name__}). Free space or fix permissions in {os.path.dirname(found.ledger) or '.'} and run "
                                 "the command again; nothing was changed")
            return found
    store = None
    try:
        store = EventStore(found.ledger, require_anchor=True)
        if found.finishing:
            store.finish_adoption(confirm)
        else:
            store.adopt_anchor(confirm, ADOPTED, {
                "by": by.strip()[:200], "at": time.time(), "records": found.records, "unchained_records": found.unchained,
                "ledger_sha256": found.sha256, "unfinished_bytes_set_aside": found.unfinished,
                "waiting_requests": [r["id"] for r in found.requests if r["state"] == "pending"],
                "statement": "an operator vouched for a log that had no checkpoint"})
            found.appended = True
        found.adopted = True
    except AdoptionIncomplete as e:
        found.appended = not found.finishing               # the record is in the log (a finishing run appends nothing)
        found.refused.append(str(e))
    except (OSError, IntegrityError) as e:
        found.appended = False                             # nothing was written: the record is only appended after the checkpoint is ready
        found.refused.append(f"nothing was adopted: {e}")
    finally:
        if store is not None:
            store.close()
    return found


def adopt_checkpoint(env: Mapping[str, str], *, confirm: str, by: str) -> Adoption:
    """Give the approval ledger that has no checkpoint its first one. ``confirm`` is the SHA-256 that :func:`inspect_adoption` showed, ``by``
    the person vouching. Verifies again, records the adoption in the ledger, writes the checkpoint. It reads the list and writes nothing to
    it: nothing is approved, rejected, decided or run. Never called by the service."""
    return _adopt(inspect_adoption(env), confirm, by)


def adopt_log(path: str, *, confirm: str, by: str) -> Adoption:
    """The same for any file event log (no list to compare with)."""
    return _adopt(inspect_log_adoption(path), confirm, by)


def add_adoption_arguments(parser: Any) -> None:
    parser.add_argument("--writes-dir", default=None, help=f"the approval records: the folder that holds them (default: ${ENV_WRITES_DIR})")
    parser.add_argument("--log", default=None, help="any other event log: its file; not the approval ledger (events.jsonl beside requests.sqlite): use "
                        "--writes-dir for that (a log with its checkpoint in another place is not supported)")
    parser.add_argument("--postgres", action="store_true", help="the Postgres event log that $MISSION_EVENT_DSN names")
    parser.add_argument("--confirm", default="", metavar="SHA256", help="adopt: the log digest this command showed you")
    parser.add_argument("--by", default="", metavar="NAME", help="adopt: who vouches for the log (recorded in it)")


def run_adoption(args: Any, env: "Optional[Mapping[str, str]]" = None) -> int:
    """The ``adopt-checkpoint`` command. 0 adopted; 2 shown, nothing changed (no --confirm); 1 refused (and what, if anything, changed)."""
    env = dict(os.environ if env is None else env)
    if args.writes_dir:
        env[ENV_WRITES_DIR] = os.path.abspath(args.writes_dir)
    log = getattr(args, "log", None)
    postgres = getattr(args, "postgres", False)
    if bool(log) + bool(args.writes_dir) + bool(postgres) > 1:
        sys.stdout.write("Give one of --log, --writes-dir and --postgres. Nothing was changed.\n")
        return 1
    from .mission.event_backends import DuckDBEventStore, PostgresEventStore, is_duckdb_file  # noqa: PLC0415
    if postgres:
        dsn = env.get("MISSION_EVENT_DSN", "")
        if not dsn:
            sys.stdout.write("Set MISSION_EVENT_DSN to the connection string of the Postgres event log. Nothing was changed.\n")
            return 1
        found = adopt_database("the Postgres event log", "--postgres", lambda: PostgresEventStore(dsn, create=False), confirm=args.confirm, by=args.by)
    elif log and is_duckdb_file(log):
        path = os.path.abspath(log)
        found = adopt_database(path, f"--log {path}", lambda: DuckDBEventStore(path, create=False), confirm=args.confirm, by=args.by)
    elif log:
        found = adopt_log(os.path.abspath(log), confirm=args.confirm, by=args.by) if args.confirm else inspect_log_adoption(os.path.abspath(log))
    else:
        found = adopt_checkpoint(env, confirm=args.confirm, by=args.by) if args.confirm else inspect_adoption(env)
    out = sys.stdout.write
    if found.refused:
        if found.appended:
            out("Refused, and something WAS changed: the adoption record was written to the log, and its checkpoint was not.\n")
        else:
            out("Refused. Nothing was changed.\n" if found.gaps < 0 else "Refused. No record was changed.\n")
        for why in found.refused:
            out(f"  - {why}\n")
        out(f"See {DOC}.\n")
        return 1
    day = lambda t: time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(t))      # noqa: E731
    out(f"Log:      {found.ledger}\n")
    out(f"Records:  {found.records}, {day(found.first)} to {day(found.last)}\n")
    out(f"Not covered by any hash: {found.unchained} record(s): nothing shows that these are unaltered.\n")
    if found.unfinished and not found.adopted:
        out(f"The log ends with an unfinished record ({found.unfinished} bytes), as a crash during a write leaves it. It was never acknowledged "
            "and is not counted. Adopting sets it aside: a copy of the whole file is kept next to the log first, and no complete record is "
            "dropped.\n")
    elif found.set_aside:
        out(f"The log ended with an unfinished record ({found.unfinished} bytes), as a crash during a write leaves it. It was set aside (the "
            f"adoption removed it from the log): the whole file as it was is kept at {found.set_aside}. No complete record was dropped.\n")
    if found.gaps > 0:
        out(f"Missing numbers: {found.gaps}. A write that failed leaves one, and so does a record that was removed: this cannot tell which.\n")
    out(f"SHA-256:  {found.sha256}\n")
    if found.kind == "ledger":
        out(f"Requests in the list: {len(found.requests)}\n")
        for r in found.requests:
            out(f"  {r['id']}  {r['state']:<18} {r['action']}  asked by {r['requester']}\n")
        out("The ledger's chain and its agreement with the list were checked. " + CANNOT_TELL + "\n")
    else:
        out(f"The log's chain {'and numbering were' if found.gaps < 0 else 'was'} checked. " + CANNOT_TELL + "\n")
    if found.finishing:
        out(f"An earlier run (by {found.earlier_by or 'unknown'}) wrote the adoption record and could not write the checkpoint: this run "
            "writes the checkpoint and appends nothing.\n")
    if not found.adopted:
        out(f"{'Nothing' if found.gaps < 0 else 'No record'} was changed. To adopt, with the service stopped and a copy of the "
            f"{'folder' if found.gaps < 0 else 'database'} kept:\n"
            f"  ... adopt-checkpoint {found.flag} --confirm {found.sha256} --by YOUR-NAME\n")
        return 2
    out(("Adopted: the checkpoint is written (no new record: the earlier one stands)." if not found.appended else
         "Adopted: the adoption is recorded in the log and its checkpoint is written.")
        + (" Nothing was approved, rejected or run.\n" if found.kind == "ledger" else "\n"))
    return 0


def adopt_cli(argv: "Sequence[str]") -> int:
    """``redevops-sidecar records adopt-checkpoint``: the same command as ``agentic-os ledger adopt-checkpoint``."""
    import argparse  # noqa: PLC0415
    parser = argparse.ArgumentParser(prog="redevops-sidecar records adopt-checkpoint", description=CANNOT_TELL)
    add_adoption_arguments(parser)
    return run_adoption(parser.parse_args(list(argv)))


# ── saying it ────────────────────────────────────────────────────────────────────────────────────────────────
TITLE = "Agentic Apps did not start: the saved approval records are damaged or cannot be used."
TITLE_DATA = "Agentic Apps did not start: a saved data file is damaged or cannot be used."
NOT_DONE = ("Nothing was started. No change was approved, rejected or run. No approval record was repaired, replaced or deleted, and no new "
            "empty one was created. Whether anything is waiting for your approval is unknown: do not assume that nothing is.")


def _is_server(env: Mapping[str, str]) -> bool:
    """A server (container, ``agentic-os-projects``), not the desktop app: the app's program is frozen and its launcher reads a hand-off."""
    from .local_serve import ENV_HANDOFF  # noqa: PLC0415
    return not getattr(sys, "frozen", False) and not (env.get(ENV_HANDOFF) or "").strip()


def _server_advice(problems: Sequence[Problem], paths: Mapping[str, str]) -> List[str]:
    """What an operator can do, in commands that exist where this server runs."""
    kinds = {p.kind for p in problems}
    if kinds <= {UNREADABLE, UNWRITABLE} and hasattr(os, "getuid"):
        folders = sorted({os.path.dirname(paths[n]) for n in paths})
        top = os.path.commonpath(folders) if folders else os.path.dirname(problems[0].path)
        return [f"This server runs as user {os.getuid()}, and a volume written by an older image belongs to root. With the server stopped, re-own it "
                "once (in a container: the same image and volume, as user 0):",
                f"  chown -R {os.getuid()}:{os.getgid()} {top}",
                "Then start the server again. Nothing is lost."]
    if all(p.store == ANCHOR and p.kind == MISSING for p in problems):
        records = os.path.dirname(paths[LEDGER])
        return ["v0.4.34 and older kept no checkpoint, so after an upgrade from them this is expected, once, also when nothing is waiting. With the "
                f"server stopped and a copy of {records} kept, look at the ledger, then accept it:",
                f"  agentic-os ledger adopt-checkpoint --writes-dir {records}",
                "The command is in this server's image: run it there, with the same volume and settings. It changes nothing until you repeat it with "
                "--confirm and --by, and it approves, rejects and runs nothing.",
                "If this ledger did have a checkpoint, it was deleted: restore a backup of the whole folder instead."]
    return [line.replace("Quit the app", "Stop the server").replace("press Start", "start it").replace(
        "`redevops-sidecar records adopt-checkpoint`", f"`agentic-os ledger adopt-checkpoint --writes-dir {os.path.dirname(paths[LEDGER])}`")
        for line in _advice(problems, paths)]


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
    if any(p.store == ANCHOR and p.kind == MISSING for p in problems):
        out.append("- The ledger's checkpoint (events.jsonl.anchor) is missing. If you have a backup of the whole folder, restore it. If this "
                   "ledger was made by a build that wrote no checkpoint, an operator who has checked it can adopt it, once, on purpose: "
                   "`redevops-sidecar records adopt-checkpoint` (it shows what it would trust and changes nothing until you confirm, and it "
                   "cannot tell this case from a deleted checkpoint). See docs/APPROVAL_STORE_RECOVERY.md.")
    if LACKS in kinds:
        out.append("- If you put an older copy of requests.sqlite back, or restored only that file, quit the app and put back the file you replaced, "
                   "with its -wal and -shm files (this app did not delete it). Otherwise use a backup of the whole folder, or start new approval "
                   "records (below).")
    if DASHBOARDS in {p.store for p in content}:
        folder = os.path.dirname(paths.get(DASHBOARDS, "")) or "the dashboards folder"
        out.append(f"- dashboards.sqlite holds the dashboards' saved views, metric history and reported test results. It is not an approval "
                   f"record, and nothing was changed. Quit the app and copy the folder {folder} somewhere safe. If you have a copy of the file "
                   "from before this happened, put it back as it was (with its -wal and -shm files). Or MOVE dashboards.sqlite and those files "
                   "out of that folder (never delete them) and start the app: it makes a new, empty one, and you lose the saved views, the "
                   "history, and the test results that were reported to it, which their reporter must send again.")
        content = [p for p in content if p.store != DASHBOARDS]
    if CAPTURE in {p.store for p in content}:
        where = paths.get(CAPTURE, "capture.db")
        out.append(f"- capture.db holds the notes and reminders you tracked in Today. It is not an approval record, and nothing was changed. "
                   f"Quit the app and copy {where} somewhere safe. If you have a copy of the file from before this happened, put it back as it "
                   "was (with its -wal and -shm files). Or MOVE capture.db, capture.db.used and those files out of that folder (never delete them) and "
                   "start the app: it makes a new, empty one, and the notes and reminders in it are then gone from the app.")
        content = [p for p in content if p.store != CAPTURE]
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
    if names == {APPS}:
        out.append("2. If you have a copy of apps.sqlite from before this happened (a backup of this whole folder has one), put that file back "
                   "as it was. Applications installed after that copy are not in it, although the approvals show them as done: install them "
                   "again.")
        out.append("3. Or start new approval records. The app then starts without the applications and the records that apps.sqlite held: "
                   "install them again. You also lose, in the app, every change waiting for your approval (none of them will run) and the "
                   "history of what was approved and rejected. A proposal you rejected can then come back as a new one, with nothing to show "
                   "you rejected it; it runs only if you approve it. Check each application before approving anything.")
    else:
        out.append("2. If you have a backup of that whole folder, restore all of it together, never a single file. An older backup can show "
                   "changes you already decided as waiting again, and can undo a revocation: check each application, and your agents, before "
                   "approving anything.")
        out.append("3. Or start new approval records. You lose, in the app, every change waiting for your approval (none of them will run) and "
                   "the history of what was approved and rejected. A proposal you rejected can then come back as a new one, with nothing to "
                   "show you rejected it; it runs only if you approve it. For anything else an agent proposes again, what happens depends on "
                   "the operation (only application installs were tested), so check the application before approving. The records in your "
                   "connected applications are not touched" + (", except that apps.sqlite is moved as said below, and what it held is then "
                                                                 "gone from the app" if APPS in names else "") + ".")
    step = (f"   To do it: in {records}, make a new folder and MOVE into it (never delete) those of these that exist: {', '.join(RECORD_SET)}, "
            "and any file with one of these names followed by -wal, -shm or -journal.")
    if APPS in names and not all(p.kind in (MISSING, EMPTY) for p in content if p.store == APPS):
        step += (f" Move {os.path.basename(paths[APPS])} (and its -journal file) there too: the applications and records in it are then gone "
                 "from the app, and you install them again.")
    elif APPS in names:
        step += (f" Leave {os.path.basename(paths[APPS])} where it is: once the list no longer shows an installation as carried out, an "
                 "empty one is no loss.")
    if REPLAY in names:
        step += (f" Move {os.path.basename(paths[REPLAY])} (and its -wal, -shm files) there too. If you ever set APPROVAL_SECRET or "
                 "AGENTIC_OS_APPROVAL_SECRET yourself, change it first, or a used single-use authorization could be accepted again.")
    if names & set(AUTHORITY_SET):
        step += (f" Move {', '.join(os.path.basename(paths[n]) for n in AUTHORITY_SET if n in paths)} (and their -wal, -shm files) there too. "
                 "Then disconnect every agent and connect it again.")
    out.append(step + " Then press Start.")
    return out


def render(problems: Sequence[Problem], paths: Mapping[str, str], *, server: bool = False, also: str = "") -> str:
    """The diagnostic a person reads: what is damaged, where, what was not done, what they can do. ``server``: for an operator, not for the
    user of the desktop app. ``also``: another reason this server would not start, so that one run names everything."""
    title = (TITLE_DATA if all(p.store in (APPS, DASHBOARDS, CAPTURE) for p in problems) else
             TITLE_UPGRADE if all(p.upgrade() for p in problems) else TITLE)
    lines = [title.replace("Agentic Apps", "the server") if server else title, "", "What is wrong:"]
    for p in problems:
        lines.append(f"- {os.path.basename(p.path) or p.path} ({HOLDS.get(p.store, p.store)}): {p.says()}.")
        lines.append(f"  Where: {p.path}")
    if also:
        lines.append(f"- {also}")
    lines += ["", "What was not done:", NOT_DONE, "", "What you can do:"]
    lines += (_server_advice if server else _advice)(problems, paths)
    lines += ["", f"More: {'docs/UPGRADING.md and ' if server else ''}{DOC}"]
    return "\n".join(lines)


def summary(problems: Sequence[Problem]) -> str:
    """At most 200 characters, for a reader that shows only one line."""
    first = problems[0]
    more = f" (+{len(problems) - 1} more)" if len(problems) > 1 else ""
    says = "no checkpoint yet (expected once after an upgrade from v0.4.34)" if first.upgrade() else SAYS.get(first.kind, first.kind)
    return f"{os.path.basename(first.path)}: {says}{more}. Nothing was approved or run; keep the files."[:200]


def handoff_record(problems: Sequence[Problem], text: str) -> str:
    """The launcher's one-line error record. ``report`` is cut, at a line, if the line would be longer than the launcher accepts."""
    lines = text.split("\n")
    while True:
        body = "\n".join(lines) + ("" if len(lines) == len(text.split("\n")) else "\n[cut: the full text is on the service's error output]")
        record = json.dumps({"v": 1, "event": "error", "code": CODE, "detail": summary(problems), "report": body}, separators=(",", ":"))
        if len(record) <= MAX_RECORD or len(lines) <= 1:
            return record
        lines = lines[:-1]


def refuse(problems: Sequence[Problem], env: Mapping[str, str], also: str = "") -> int:
    """Say why the service does not start: on stderr, and to the launcher through its hand-off channel. Returns the exit code. No secret is
    in either: the service made none yet."""
    from .local_serve import ENV_HANDOFF, _handoff_writer  # noqa: PLC0415
    text = render(problems, paths_from_env(env), server=_is_server(env), also=also)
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


__all__ = ["Problem", "Findings", "inspect_startup", "live_problem", "target_problem", "journal_problem", "identities", "list_problem", "render", "summary", "handoff_record", "refuse", "paths_from_env",
           "CODE", "DOC", "LISTED"]
