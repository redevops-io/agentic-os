"""Durable event-store backends — the same append-only ledger, on DuckDB or Postgres.

The base :class:`~.store.EventStore` is in-memory + JSONL: perfect for a single standalone
install, but it is not a shared substrate and not queryable. This module adds two drop-in
backends behind the *same* five-method surface the repositories rely on
(``append`` / ``for_mission`` / ``all`` / ``mission_ids`` / ``subscribe``), so nothing
downstream changes:

* :class:`DuckDBEventStore` — an **embedded single file** (or ``:memory:``). Zero infra, durable
  across restarts, and analytically queryable — the audit log *is* a table. The right default
  for a durable standalone device.
* :class:`PostgresEventStore` — a **shared** log with DB-assigned sequence numbers, so several
  instances can append to and fold the same ledger safely. This is the Member/Hub substrate:
  instance A creates a mission, instance B rehydrates it by fold from the same rows.

Because the runtime is event-sourced, this is also the durable **log/audit storage** — no
separate logging system. Both drivers are optional extras (``agentic-os[duckdb]`` /
``agentic-os[postgres]``); importing a backend without its driver raises a clear message.

**Neither backend keeps a hash chain or a tail anchor**, so neither can prove its log is complete and unmodified, and neither offers
``check_integrity``. The mission runtime records into them and reads from them, but REFUSES to replay, resume or dispatch a side
effect from them (``mission.integrity.require_integrity``). To run missions, use the JSONL ``EventStore`` (chain and anchor):
``MISSION_EVENT_BACKEND=jsonl`` with ``MISSION_EVENT_PATH``. Nothing in a DuckDB file or Postgres table is deleted or converted,
and its missions do not move to a JSONL log (docs/UPGRADING.md).

Use :func:`open_event_store` (honours ``MISSION_EVENT_BACKEND``) to select one; the default
stays the zero-dependency in-memory/JSONL store, so existing deployments are unchanged.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any, Callable, List

from .._platform import files as _files
from .store import Event, EventStore
from .types import to_jsonable

_CREATE_MARKER = "events"

#: what a refusal on a backend without a chain tells the operator to do instead
_USE_JSONL = ("To run missions use the JSONL event log: MISSION_EVENT_BACKEND=jsonl with MISSION_EVENT_PATH set to a NEW file in an "
              "existing writable directory (or pass store=EventStore(path)). Nothing here is deleted or converted, and the missions "
              "recorded here do not move to that log (see docs/UPGRADING.md)")


class _SubscriberMixin:
    """Shared in-process fan-out. Cross-instance notification (LISTEN/NOTIFY) is a later add;
    a subscriber never breaks the log."""

    def _init_subs(self) -> None:
        self._subscribers: list[Callable[[Event], None]] = []
        self._lock = threading.Lock()

    def subscribe(self, cb: Callable[[Event], None]) -> None:
        self._subscribers.append(cb)

    def _fanout(self, ev: Event) -> None:
        for cb in list(self._subscribers):
            try:
                cb(ev)
            except Exception:      # a subscriber must never break the log
                pass


class DuckDBEventStore(_SubscriberMixin):
    """Append-only ledger in an embedded DuckDB database (a file, or ``:memory:``)."""

    INTEGRITY_UNAVAILABLE = ("the DuckDB backend keeps no hash chain and no tail anchor, so a truncated or edited log cannot be "
                             "detected: missions can be recorded and read here, but not replayed, resumed or dispatched. " + _USE_JSONL)

    def __init__(self, path: str = ":memory:"):
        try:
            import duckdb
        except ImportError as e:  # pragma: no cover - exercised only without the extra
            raise ImportError(
                "DuckDBEventStore needs the 'duckdb' extra: pip install agentic-os[duckdb]") from e
        self._init_subs()
        self._path = path
        self._con = duckdb.connect(path)
        self._con.execute(
            "CREATE TABLE IF NOT EXISTS events ("
            "seq BIGINT PRIMARY KEY, ts DOUBLE, type VARCHAR, mission_id VARCHAR, payload JSON)")
        self._con.execute("CREATE SEQUENCE IF NOT EXISTS event_seq START 1")

    def append(self, type: str, mission_id: str, payload: dict[str, Any]) -> Event:
        body = json.dumps(to_jsonable(payload))
        with self._lock:
            (seq,) = self._con.execute("SELECT nextval('event_seq')").fetchone()
            ev = Event(type=type, mission_id=mission_id, payload=json.loads(body), seq=int(seq))
            self._con.execute(
                "INSERT INTO events (seq, ts, type, mission_id, payload) VALUES (?, ?, ?, ?, ?)",
                [ev.seq, ev.ts, ev.type, ev.mission_id, body])
        self._fanout(ev)
        return ev

    def _rows(self, sql: str, args: list | None = None) -> List[Event]:
        with self._lock:
            rows = self._con.execute(sql, args or []).fetchall()
        return [Event(type=t, mission_id=m, payload=json.loads(p), seq=int(s), ts=float(ts))
                for (s, ts, t, m, p) in rows]

    def for_mission(self, mission_id: str) -> list[Event]:
        return self._rows(
            "SELECT seq, ts, type, mission_id, payload FROM events "
            "WHERE mission_id = ? ORDER BY seq", [mission_id])

    def all(self) -> list[Event]:
        return self._rows("SELECT seq, ts, type, mission_id, payload FROM events ORDER BY seq")

    def mission_ids(self) -> list[str]:
        # first-seen order, matching EventStore.mission_ids()
        with self._lock:
            rows = self._con.execute(
                "SELECT mission_id FROM events WHERE mission_id <> '' "
                "GROUP BY mission_id ORDER BY min(seq)").fetchall()
        return [r[0] for r in rows]

    def close(self) -> None:
        with self._lock:
            self._con.close()


class PostgresEventStore(_SubscriberMixin):
    """Append-only ledger in Postgres, with a DB-assigned sequence so many instances can share it."""

    INTEGRITY_UNAVAILABLE = ("the Postgres backend keeps no hash chain and no tail anchor, so a truncated or edited log cannot be "
                             "detected: missions can be recorded and read here, but not replayed, resumed or dispatched until this "
                             "backend has a hash chain (planned, not available). " + _USE_JSONL)

    def __init__(self, dsn: str):
        try:
            import psycopg
        except ImportError as e:  # pragma: no cover
            raise ImportError(
                "PostgresEventStore needs the 'postgres' extra: pip install agentic-os[postgres]") from e
        self._init_subs()
        self._dsn = dsn
        self._con = psycopg.connect(dsn, autocommit=True)
        self._con.execute(
            "CREATE TABLE IF NOT EXISTS events ("
            "seq BIGSERIAL PRIMARY KEY, ts DOUBLE PRECISION, type TEXT, "
            "mission_id TEXT, payload JSONB)")
        self._con.execute("CREATE INDEX IF NOT EXISTS events_mission_idx ON events (mission_id, seq)")

    def append(self, type: str, mission_id: str, payload: dict[str, Any]) -> Event:
        body = json.dumps(to_jsonable(payload))
        with self._lock:
            row = self._con.execute(
                "INSERT INTO events (ts, type, mission_id, payload) "
                "VALUES (EXTRACT(EPOCH FROM now()), %s, %s, %s) RETURNING seq, ts",
                [type, mission_id, body]).fetchone()
        ev = Event(type=type, mission_id=mission_id, payload=json.loads(body),
                   seq=int(row[0]), ts=float(row[1]))
        self._fanout(ev)
        return ev

    def _rows(self, sql: str, args: list | None = None) -> List[Event]:
        with self._lock:
            rows = self._con.execute(sql, args or []).fetchall()
        return [Event(type=t, mission_id=m,
                      payload=p if isinstance(p, dict) else json.loads(p),
                      seq=int(s), ts=float(ts))
                for (s, ts, t, m, p) in rows]

    def for_mission(self, mission_id: str) -> list[Event]:
        return self._rows(
            "SELECT seq, ts, type, mission_id, payload FROM events "
            "WHERE mission_id = %s ORDER BY seq", [mission_id])

    def all(self) -> list[Event]:
        return self._rows("SELECT seq, ts, type, mission_id, payload FROM events ORDER BY seq")

    def mission_ids(self) -> list[str]:
        with self._lock:
            rows = self._con.execute(
                "SELECT mission_id FROM events WHERE mission_id <> '' "
                "GROUP BY mission_id ORDER BY min(seq)").fetchall()
        return [r[0] for r in rows]

    def close(self) -> None:
        with self._lock:
            self._con.close()


def _refuse_foreign_file(path: "str | None") -> None:
    """Switching ``MISSION_EVENT_BACKEND`` to jsonl while the path still names the DuckDB file (or any other file) must not read it
    as a log: an unterminated tail would be treated as a torn write and cut off by the next append."""
    if not path or not os.path.isfile(path) or not os.path.getsize(path):
        return
    with open(path, "rb") as fh:
        head = fh.read(4096).lstrip()
    if not head.startswith(b"{"):
        raise RuntimeError(f"{path!r} is not a JSONL event log (is the path still naming a DuckDB or other file?). It was not "
                           "opened or changed: name a new file for the JSONL log.")


def open_event_store(backend: str | None = None, *, path: str | None = None,
                     dsn: str | None = None):
    """Select an event-store backend. Default = the zero-dependency in-memory/JSONL store.

    ``backend`` (or ``MISSION_EVENT_BACKEND``): ``memory`` | ``jsonl`` | ``duckdb`` | ``postgres``.
    Paths/DSNs fall back to ``MISSION_EVENT_PATH`` / ``MISSION_EVENT_DSN`` (and the legacy
    ``MISSION_EVENT_LOG`` for JSONL), so nothing existing changes unless a backend is chosen.
    """
    backend = (backend or os.environ.get("MISSION_EVENT_BACKEND") or "memory").lower()
    if backend == "memory":
        return EventStore()
    if backend == "jsonl":
        target = path or os.environ.get("MISSION_EVENT_PATH") or os.environ.get("MISSION_EVENT_LOG")
        _refuse_foreign_file(target)
        return EventStore(path=target)
    if backend == "duckdb":
        return DuckDBEventStore(path or os.environ.get("MISSION_EVENT_PATH") or ":memory:")
    if backend == "postgres":
        target = dsn or os.environ.get("MISSION_EVENT_DSN")
        if not target:
            raise ValueError("postgres backend needs a DSN (MISSION_EVENT_DSN)")
        return PostgresEventStore(target)
    raise ValueError(f"unknown event backend: {backend!r}")


def build_event_store(store_path: str | None = None):
    """The dev/general store-selection (factory, pilot service).

    Honours ``MISSION_EVENT_BACKEND`` (``duckdb`` | ``postgres`` | ``jsonl`` | ``memory``) so a durable,
    queryable ledger is one env var away on any entrypoint; with the variable unset it stays the
    zero-dependency **in-memory/JSONL** development default, so existing deployments are unchanged. This is
    the permissive selector; the production assembler uses :func:`build_durable_event_store`, which fails
    closed instead of defaulting.
    """
    if os.environ.get("MISSION_EVENT_BACKEND"):
        return open_event_store(path=store_path)
    return EventStore(path=store_path or os.environ.get("MISSION_EVENT_LOG"))


_DURABLE_BACKENDS = ("jsonl", "duckdb", "postgres")


def _production_log(store_path: "str | None") -> EventStore:
    """The JSONL log for a production assembler: an explicit file, in a directory that exists and can be written (the anchor is
    replaced there after every append), WITH its anchor. Anything else stops startup with what to do."""
    path = store_path or os.environ.get("MISSION_EVENT_PATH") or os.environ.get("MISSION_EVENT_LOG")
    if not path:
        raise RuntimeError("MISSION_EVENT_BACKEND=jsonl needs the log file: set MISSION_EVENT_PATH (or pass store_path=). Without "
                           "one the log would be held in memory and lost on restart.")
    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        raise RuntimeError(f"the event log directory {directory!r} does not exist: create it on durable storage (it is not "
                           "created for you)")
    try:
        fd, probe = _files.create_private_temp(directory, ".log-probe.", ".tmp")
        os.close(fd)
        os.unlink(probe)
    except OSError as e:
        raise RuntimeError(f"the event log directory {directory!r} is not writable ({type(e).__name__}): the log's anchor is "
                           "replaced there after every append") from None
    if os.path.exists(path) and (not os.path.isfile(path) or not os.access(path, os.R_OK | os.W_OK)):
        raise RuntimeError(f"the event log {path!r} is not a readable and writable file")
    store = open_event_store("jsonl", path=path)      # strict: a log that disagrees with its anchor raises LogIntegrityError
    rep = store.check_anchor()
    if not rep.ok:
        raise RuntimeError(f"the event log {path!r} failed its anchor check ({rep.status}): {rep.reason}")
    if rep.status == "unanchored":
        if rep.count:
            raise RuntimeError(f"the event log {path!r} holds {rep.count} record(s) and has no anchor ({path}.anchor), so records "
                               "cut off its end could not be detected. If you have checked the log, accept it once: "
                               f"EventStore({path!r}, strict=False).reanchor()")
        store.reanchor()              # a new log: its anchor exists, and is proven writable, before the first record
    return store


def build_durable_event_store(store_path: str | None = None, dsn: str | None = None):
    """Select a DURABLE event-store backend for a production assembler — **fail closed** if none is configured.

    Production reproducibility demands an EXPLICIT choice: ``MISSION_EVENT_BACKEND`` must be ``jsonl``, ``duckdb`` or
    ``postgres``. **Only ``jsonl`` can run missions**: it needs ``MISSION_EVENT_PATH`` (or ``store_path``) in an existing writable
    directory and keeps its anchor. ``duckdb`` and ``postgres`` are accepted to record and read, and refuse replay, resume and
    dispatch (module docstring). We deliberately never pick a backend from
    whichever driver happens to be importable — *same code + different installed extras must not mean
    different persistence semantics*, which would defeat deterministic replay. ``memory`` is
    development-only and is rejected here; inject an explicit ``store=`` for a test/embedded runtime.
    """
    raw = os.environ.get("MISSION_EVENT_BACKEND")
    backend = (raw or "").lower()
    if backend not in _DURABLE_BACKENDS:
        got = repr(raw) if raw else "unset"
        raise RuntimeError(
            "a production runtime needs an explicit durable event-store backend: set MISSION_EVENT_BACKEND=jsonl and "
            f"MISSION_EVENT_PATH=<file in an existing writable directory> [got {got}]. memory is development-only; pass store= "
            "to inject one. duckdb and postgres are accepted to record and read, but cannot run missions.")
    if backend == "jsonl":
        return _production_log(store_path)
    return open_event_store(backend, path=store_path, dsn=dsn)
