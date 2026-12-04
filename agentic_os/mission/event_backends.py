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

**Both keep the hash chain and the tail anchor of the JSONL log** (``mission.integrity``), so missions run on them. Every record is
verified once as it enters memory and reads are served from those verified records; what another writer added is picked up at each
call. The Postgres anchor is a row (``events_anchor``) written in the same transaction as the record; the DuckDB anchor is a file,
``<database>.anchor``, replaced after each commit. A table that holds records and has no anchor (written by an older version) can be
read but is not written or run from until an operator accepts it (``agentic-os ledger adopt-checkpoint``). Once a log is chained the
database itself refuses a row without a hash, so an older version's write fails with an error.

Use :func:`open_event_store` (honours ``MISSION_EVENT_BACKEND``) to select one; the default
stays the zero-dependency in-memory/JSONL store, so existing deployments are unchanged.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import weakref
from typing import Any, Callable, List

from .._platform import files as _files
from .integrity import (AdoptionIncomplete, AnchorFile, GENESIS, IntegrityError, IntegrityReport, LogIntegrityError, anchor_key_from_env,
                        chain_step, parse_anchor, seal_anchor)
from .store import ChainReport, Event, EventStore, _canonical_entry, _ChainState, _fsync_enabled, _mission_index, entry_hash, verify_chain
from .types import now, to_jsonable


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


_BEFORE_ALL = -(2 ** 63)               # below every sequence number


class _SqlEventStore(_SubscriberMixin, _ChainState):
    """What the database-backed logs share: the verified in-memory copy, the anchor rules, append and adoption.

    A backend supplies ``_tx`` (a transaction only one writer is in), ``_fetch``, ``_reserve``, ``_seal``, ``_insert`` and, if its
    anchor is not part of the transaction, ``_committed``. The methods that start with an underscore expect ``_lock`` to be held."""

    _where = "the event log"
    _path: "str | None" = None
    #: how many records an interrupted write can leave beyond the anchor (none: the two are one transaction)
    _max_lag = 0

    def _init_log(self) -> None:
        self._init_subs()
        self._require_anchor = True
        self._anchor_seen = False
        self._reset()

    def _reset(self) -> None:
        self._init_chain()
        self._events: "list[Event]" = []
        self._log_heads: "list[str]" = []
        self._heads: "dict[str, str]" = {}
        self._shrunk = False
        self.integrity = IntegrityReport(True, "unanchored")
        for k in ("_idx", "_idx_n"):                 # the per-mission view of the records that were just dropped
            self.__dict__.pop(k, None)

    def _take(self, ev: Event) -> None:
        if ev.hash:
            self._heads[ev.mission_id] = ev.hash
        elif self._heads and self._chain_bad is None:
            self._chain_bad = (ev.seq, "an event without a hash follows hashed ones: it was added by something that does not chain its records")
        self._events.append(ev)
        self._extend_head(ev)

    def _sync(self, full: bool = False) -> bool:
        """Fold in what is new in the database, verify it and judge the log against its anchor (``self.integrity``). The last known record
        is read again each time, so a cut-off end is noticed at once; ``full`` also counts the rows. Returns whether the database refuses
        unchained rows.

        Damage found under a running store stays found: nothing more is read in or written until the log is opened again. Records that
        fail their check are not folded in; only a log that is damaged when it is first read can be read as it is."""
        total, rec, bad, sealed, rows = self._fetch(self._events[-1].seq if self._events else _BEFORE_ALL, full or not self._anchor_seen)
        if self._shrunk:
            return sealed
        gone = False
        if self._events:
            last = self._events[-1]
            gone = not rows or (rows[0].seq, rows[0].hash) != (last.seq, last.hash)
            rows = rows[1:]
        n = len(self._events)
        gone = gone or (total is not None and total != n + len(rows))
        if gone and not self._anchor_seen:
            self._reset()                            # an unchained log has no order of arrival to rely on: read it again
            return self._sync(full)
        if gone:
            self._stop("truncated", "records this process had already read are no longer in the database: they were removed or replaced",
                       n if total is None else total)
            return sealed
        self._advance_chain()                        # our own appends since the last look
        trusted = bool(n) and self._anchor_seen and self._chain_bad is None
        heads = {ev.mission_id: (self._heads.get(ev.mission_id), self._vheads.get(ev.mission_id)) for ev in rows} if trusted else {}
        for ev in rows:
            self._take(ev)
        self._advance_chain()
        self.integrity = self._judge(rec, bad, sealed)
        if trusted and rows and (self._chain_bad is not None or not self.integrity.ok):
            status, why = (self.integrity.status, self.integrity.reason) if self._chain_bad is None else \
                ("chain", f"{self._chain_bad[1]} (seq {self._chain_bad[0]})")
            del self._events[n:], self._log_heads[n:]
            self._vcount = n
            for mission_id, was in heads.items():
                for known, h in zip((self._heads, self._vheads), was):
                    known.pop(mission_id, None)
                    if h is not None:
                        known[mission_id] = h
            self._stop(status, why, n + len(rows))
        return sealed

    def _stop(self, status: str, reason: str, count: int) -> None:
        self._shrunk = True
        self.integrity = IntegrityReport(False, status, f"{reason}. Restore the log if it was damaged, and restart this process", count,
                                         len(self._events))

    def _judge(self, rec: "dict | None", bad: "IntegrityError | None", sealed: bool) -> IntegrityReport:
        n = len(self._events)
        if sealed and not n and rec is None and bad is None:
            return IntegrityReport(False, "invalid", "this log was in use and is now empty, and its anchor is gone: restore the database from a "
                                                     "backup, or start a new log in a new database", 0, 0, False)
        rep = self._check_anchor(rec, bad)
        if rep.status == "lagging" and n - rep.anchored > self._max_lag:
            return IntegrityReport(False, "mismatch", f"the anchor vouches for {rep.anchored} of {n} records: records were added without it, or an "
                                                      "older anchor was put back", n, rep.anchored)
        return rep

    def _write(self, type: str, mission_id: str, payload: dict[str, Any], adopt: "str | None" = None) -> "Event | None":
        """Append one record and move the anchor. ``adopt``: the digest of an unanchored log an operator accepts with this record."""
        body = json.dumps(to_jsonable(payload))
        if not self._events:
            self._sync()                             # the first read of a long log is not done while other writers wait
        with self._tx():
            seq, ts, text = self._reserve(body)      # waits for any other writer
            sealed = self._sync(full=adopt is not None)
            if adopt is None:
                self._refuse()
            if adopt is not None or not sealed:
                self._seal(new=not self._events)     # from here no unchained row can be added ...
                if adopt is not None:
                    self._reset()                    # ... what is accepted is what is in the database now, not what was read before ...
                self._sync(full=True)                # ... and one that was added just before is seen
                if adopt is None and self._events:
                    self._refuse()
            if adopt is not None and self._accept(adopt, type):
                return None                          # an earlier adoption that had only its anchor left to write
            last = self._events[-1].seq if self._events else 0
            ev = Event(type=type, mission_id=mission_id, payload=json.loads(text), seq=max(seq, last + 1), ts=ts)
            ev.prev = self._heads.get(mission_id, "")
            ev.hash = entry_hash(ev.prev, ev.seq, ev.ts, ev.type, ev.mission_id, ev.payload)
            self._insert(ev, text, self._extent(ev))
        self._take(ev)
        self._anchor_seen = True
        self._committed(adopt is not None)
        return ev

    def _refuse(self) -> None:
        why = self.integrity.reason if not self.integrity.ok else f"{self._chain_bad[1]} (seq {self._chain_bad[0]})" if self._chain_bad else ""
        if why:
            raise LogIntegrityError(f"{self._where}: {why}; nothing was written")

    def _extent(self, ev: "Event | None" = None) -> dict:
        """The anchor record for the log as it is, or as it will be once ``ev`` is in it."""
        head = self._log_heads[-1] if self._log_heads else GENESIS
        if ev is not None:
            return {"count": len(self._events) + 1, "last_seq": ev.seq, "head": chain_step(head, ev.hash)}
        return {"count": len(self._events), "last_seq": self._events[-1].seq if self._events else 0, "head": head}

    def _committed(self, adopting: bool) -> None:
        """Called once the record is durable."""

    # ── the event-store surface ──
    def append(self, type: str, mission_id: str, payload: dict[str, Any]) -> Event:
        with self._lock:
            ev = self._write(type, mission_id, payload)
        self._fanout(ev)
        return ev

    def refresh(self) -> int:
        """Pick up what another writer appended. Returns the number of records added."""
        with self._lock:
            n = len(self._events)
            self._sync()
            return len(self._events) - n

    def for_mission(self, mission_id: str) -> "list[Event]":
        with self._lock:
            self._sync()
            return list(_mission_index(self).get(mission_id, ()))

    def all(self) -> "list[Event]":
        with self._lock:
            self._sync()
            return list(self._events)

    def mission_ids(self) -> "list[str]":            # first-seen order, matching EventStore.mission_ids()
        with self._lock:
            self._sync()
            return [m for m in _mission_index(self) if m]

    def head(self, mission_id: str) -> str:
        with self._lock:
            self._sync()
            return self._heads.get(mission_id, "")

    def verify(self) -> ChainReport:
        return verify_chain(self.all())

    def check_anchor(self) -> IntegrityReport:
        """The tail-anchor check alone, against the log as it is now."""
        with self._lock:
            self._sync(full=True)
            return self.integrity

    def check_integrity(self, mission_id: "str | None" = None) -> IntegrityReport:
        """The anchor check plus the hash chain of EVERY record (``mission_id`` is ignored: see ``EventStore.check_integrity``). Records
        are verified once, as this process first reads them: a row edited in place afterwards does not reach it, and is found when the log is
        next opened."""
        with self._lock:
            self._sync(full=True)
            rep, bad = self.integrity, self._chain_bad
        return rep if bad is None or not rep.ok else IntegrityReport(False, "chain", f"{bad[1]} (seq {bad[0]})", rep.count, rep.anchored)

    # ── adoption: an explicit operator action (agentic-os ledger adopt-checkpoint) ──
    def inspect_adoption(self) -> "tuple[str, list[Event], str]":
        """(why this log cannot be given its first anchor, or "", its records, the digest that names them)."""
        with self._lock:
            self._sync(full=True)
            return self._adoption_problem(), list(self._events), self._digest(self._events)

    def adopt_anchor(self, expected: str, type: str, payload: dict[str, Any]) -> "Event | None":
        """Accept a log that has no anchor exactly as ``expected`` (its digest) names it: append a record saying so and write the anchor.
        Never replaces an anchor and rewrites no record. None: an earlier run wrote the record, and this one only the anchor."""
        with self._lock:
            return self._write(type, "", payload, adopt=expected)

    @staticmethod
    def _digest(events: "list[Event]") -> str:
        h = hashlib.sha256()
        for e in events:
            h.update(_canonical_entry(e.seq, e.ts, e.type, e.mission_id, [e.payload, e.prev, e.hash]) + b"\n")
        return h.hexdigest()

    def _adoption_problem(self) -> str:
        if self.integrity.status != "unanchored" or self._anchor_seen:
            return ("it has an anchor, and adoption never replaces one" if self.integrity.ok else self.integrity.reason)
        if not self._events:
            return "it holds no records: there is nothing to adopt"
        if self._chain_bad is not None:
            return f"{self._chain_bad[1]} (seq {self._chain_bad[0]}). Restore the log from a backup taken before the damage"
        return ""

    def _accept(self, expected: str, type: str) -> bool:
        why = self._adoption_problem()
        if why:
            raise LogIntegrityError(f"{self._where}: {why}; nothing was written")
        if self._digest(self._events) != expected:
            raise LogIntegrityError(f"{self._where}: the log is not the one that was verified (it changed); nothing was written")
        return False


_DUCK_LOCKS: "weakref.WeakValueDictionary[str, Any]" = weakref.WeakValueDictionary()
_DUCK_LOCKS_GUARD = threading.Lock()


class DuckDBEventStore(_SqlEventStore):
    """Append-only ledger in an embedded DuckDB database (a file, or ``:memory:``). One process at a time can open the file (DuckDB's own
    lock). The anchor is ``<path>.anchor``: keep, move and back up the two together."""

    _max_lag = 1
    _SEALED = "this event log is hash-chained: an older agentic-os cannot write to it"

    def __init__(self, path: str = ":memory:", *, create: bool = True):
        try:
            import duckdb
        except ImportError as e:  # pragma: no cover - exercised only without the extra
            raise ImportError(
                "DuckDBEventStore needs the 'duckdb' extra: pip install agentic-os[duckdb]") from e
        self._init_log()
        self._path = self._where = path
        self._warned = self._sealed = False
        self._pending: "str | None" = None
        self._anchor: "AnchorFile | None" = None
        if path and not path.startswith(":memory:"):
            self._anchor = AnchorFile(path + ".anchor", anchor_key_from_env())
            with _DUCK_LOCKS_GUARD:                  # two stores on one file in this process are two writers: they share the lock
                self._lock = _DUCK_LOCKS.setdefault(os.path.realpath(path), self._lock)
        self._require_anchor = self._anchor is not None
        self._con = duckdb.connect(path)
        with self._lock:
            have = {r[0] for r in self._con.execute("SELECT column_name FROM duckdb_columns() WHERE table_name = 'events'").fetchall()}
            if not create and not {"seq", "ts", "type", "mission_id", "payload"} <= have:
                self._con.close()
                raise LogIntegrityError(f"{path} holds no event log")
            self._con.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "seq BIGINT PRIMARY KEY, ts DOUBLE, type VARCHAR, mission_id VARCHAR, payload JSON, prev VARCHAR, hash VARCHAR, chained BOOLEAN)")
            for col, kind in (("prev", "VARCHAR"), ("hash", "VARCHAR"), ("chained", "BOOLEAN")):
                if have and col not in have:         # a file from before the chain: its rows keep NULL here, and are never rewritten
                    self._con.execute(f"ALTER TABLE events ADD COLUMN IF NOT EXISTS {col} {kind}")
            self._con.execute("CREATE SEQUENCE IF NOT EXISTS event_seq START 1")

    @contextlib.contextmanager
    def _tx(self):
        self._con.execute("BEGIN")
        try:
            yield
            self._con.execute("COMMIT")
        except BaseException:
            pending, self._pending, self._sealed = self._pending, None, False
            if pending is not None:
                self._anchor.discard(pending)
            with contextlib.suppress(Exception):     # already rolled back by a failed commit
                self._con.execute("ROLLBACK")
            raise

    def _fetch(self, after: int, count: bool):
        rec, bad = None, None
        if self._anchor is not None:
            try:
                rec = self._anchor.read()            # before the rows: a writer commits the row first and moves the anchor second
            except IntegrityError as e:
                bad = e
        if not self._sealed:
            self._sealed = bool(self._con.execute("SELECT 1 FROM duckdb_columns() WHERE table_name = 'events' AND column_name = 'chained' "
                                                  "AND column_default LIKE '%hash-chained%'").fetchone())
        total = self._con.execute("SELECT count(*) FROM events").fetchone()[0] if count else None
        rows = self._con.execute("SELECT seq, ts, type, mission_id, payload, prev, hash FROM events WHERE seq >= ? ORDER BY seq",
                                 [after]).fetchall()
        return total, rec, bad, self._sealed, [_event(*r) for r in rows]

    def _judge(self, rec, bad, sealed):
        if self._anchor is None:                     # nothing durable to cut or to anchor
            return IntegrityReport(True, "unanchored", "in-memory database: no anchor", len(self._events), 0)
        return super()._judge(rec, bad, sealed)

    def _reserve(self, body: str):
        return int(self._con.execute("SELECT nextval('event_seq')").fetchone()[0]), now(), body

    def _seal(self, new: bool) -> None:
        if self._anchor is not None and new and not self._anchor_seen:
            try:                                     # the anchor exists, and is proven writable, before the first record
                self._anchor.write(self._extent(), fsync=_fsync_enabled())
            except OSError as e:
                raise self._unwritable(e) from None
        # DuckDB cannot add a constraint to a table. A text default on a BOOLEAN column has the same effect on an INSERT that does not name the
        # column: it cannot be converted. Not a function call: DuckDB cannot replay one from its write-ahead log, so a killed process would
        # leave a file that does not open.
        self._con.execute(f"ALTER TABLE events ALTER COLUMN chained SET DEFAULT '{self._SEALED}'")

    def _unwritable(self, e: OSError) -> LogIntegrityError:
        return LogIntegrityError(f"{self._where}: the anchor cannot be written ({type(e).__name__}); nothing was written")

    def _insert(self, ev: Event, text: str, anchor: dict) -> None:
        if self._anchor is not None:
            try:
                if self.integrity.status == "lagging":       # never more than one record ahead of an anchor that cannot be written
                    self._anchor.write(self._extent(), fsync=_fsync_enabled())
                self._pending = self._anchor.prepare(anchor, fsync=_fsync_enabled())
            except OSError as e:
                raise self._unwritable(e) from None
        self._con.execute("INSERT INTO events (seq, ts, type, mission_id, payload, prev, hash, chained) VALUES (?, ?, ?, ?, ?, ?, ?, true)",
                          [ev.seq, ev.ts, ev.type, ev.mission_id, text, ev.prev, ev.hash])

    def _committed(self, adopting: bool) -> None:
        pending, self._pending = self._pending, None
        if pending is None:
            return
        try:
            self._anchor.commit(pending, fsync=_fsync_enabled())
        except OSError as e:                         # the record is durable and kept; the next append writes the anchor first
            if adopting:
                self._anchor_seen = False
                raise AdoptionIncomplete(f"{self._where}: the adoption was recorded in the log but the anchor could not be written "
                                         f"({type(e).__name__}); run the command again to write it (nothing more is appended)") from None
            if not self._warned:
                self._warned = True
                import logging  # noqa: PLC0415
                logging.getLogger(__name__).warning("event log anchor %s could not be written (%s)", self._anchor.path, e)

    def _accept(self, expected: str, type: str) -> bool:
        super()._accept(expected, type)
        last = self._events[-1]
        if last.type != type or not isinstance(last.payload, dict) or last.payload.get("ledger_sha256") != self._digest(self._events[:-1]):
            return False
        try:
            self._anchor.write(self._extent(), fsync=_fsync_enabled())
        except OSError as e:
            raise self._unwritable(e) from None
        return True

    def close(self) -> None:
        with self._lock:
            self._con.close()


class PostgresEventStore(_SqlEventStore):
    """Append-only ledger in Postgres. Several instances can append to and fold the same log: each append holds a lock on the log for one
    short transaction, in which the record, its link in the chain and the anchor row are written together.

    This orders the records. It does not decide which instance may run a mission: run a mission from one instance at a time."""

    APPLICATION = "agentic-os-events"
    _SEALED = "events_row_has_no_hash_upgrade_agentic_os"      # the name is what an older version's failed INSERT shows
    _where = "the Postgres event log"

    def __init__(self, dsn: str, *, create: bool = True):
        try:
            import psycopg
        except ImportError as e:  # pragma: no cover
            raise ImportError(
                "PostgresEventStore needs the 'postgres' extra: pip install agentic-os[postgres]") from e
        self._init_log()
        self._dsn = dsn
        self._key = anchor_key_from_env()
        self._con = psycopg.connect(dsn, autocommit=True, fallback_application_name=self.APPLICATION)
        if not create and not self._con.execute("SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('events') AND attname = 'mission_id'").fetchone():
            self._con.close()
            raise LogIntegrityError("the database that MISSION_EVENT_DSN names holds no event log")
        self._con.isolation_level = psycopg.IsolationLevel.READ_COMMITTED      # a writer must see what was committed while it waited its turn
        with self._con.transaction():
            self._con.execute("SELECT pg_advisory_xact_lock(hashtext('agentic-os events schema'))")      # two first starts at once
            self._con.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "seq BIGSERIAL PRIMARY KEY, ts DOUBLE PRECISION, type TEXT, "
                "mission_id TEXT, payload JSONB, prev TEXT, hash TEXT)")
            if not self._con.execute("SELECT 1 FROM pg_attribute WHERE attrelid = 'events'::regclass AND attname = 'hash' "
                                     "AND NOT attisdropped").fetchone():
                # a table from before the chain: its rows keep NULL here, and are never rewritten
                self._con.execute("ALTER TABLE events ADD COLUMN IF NOT EXISTS prev TEXT, ADD COLUMN IF NOT EXISTS hash TEXT")
            self._con.execute("CREATE INDEX IF NOT EXISTS events_mission_idx ON events (mission_id, seq)")
            self._con.execute("CREATE TABLE IF NOT EXISTS events_anchor (id INT PRIMARY KEY CHECK (id = 1), record TEXT NOT NULL)")

    def _tx(self):
        return self._con.transaction()

    def _fetch(self, after: int, count: bool):
        # one statement, so the anchor and the records are of the same moment
        head, *rows = self._con.execute(
            "SELECT 0 AS part, CASE WHEN %s THEN (SELECT count(*) FROM events) END AS seq, NULL::float8, NULL, NULL, "
            "(SELECT record FROM events_anchor WHERE id = 1), NULL, "
            "(SELECT conname::text FROM pg_constraint WHERE conrelid = 'events'::regclass AND conname = %s) "
            "UNION ALL SELECT 1, seq, ts, type, mission_id, payload::text, prev, hash FROM events WHERE seq >= %s ORDER BY part, seq",
            [count, self._SEALED, after]).fetchall()
        rec, bad = None, None
        if head[5] is not None:
            try:
                rec = parse_anchor(head[5], self._key, "events_anchor")
            except IntegrityError as e:
                bad = e
        return head[1], rec, bad, head[7] is not None, [_event(*r[1:]) for r in rows]

    def _reserve(self, body: str):
        # A writer that stalls between two statements (a paused host) must not hold the others up for ever.
        self._con.execute("SELECT set_config('idle_in_transaction_session_timeout', '30s', true)")
        self._con.execute("SELECT pg_advisory_xact_lock('events'::regclass::oid::int, 1)")
        # The payload is hashed as the database gives it back: JSONB rewrites numbers (1e16 is returned as an integer).
        seq, ts, text = self._con.execute(
            "SELECT nextval(pg_get_serial_sequence('events', 'seq')), EXTRACT(EPOCH FROM clock_timestamp())::float8, (%s::jsonb)::text",
            [body]).fetchone()
        return int(seq or 0), float(ts), text

    def _seal(self, new: bool) -> None:
        self._con.execute("SELECT set_config('idle_in_transaction_session_timeout', '10min', true)")      # adoption verifies the whole log here
        # NOT VALID: applies to every row written from now on, and leaves the rows that are there alone
        self._con.execute(f"ALTER TABLE events DROP CONSTRAINT IF EXISTS {self._SEALED}")
        self._con.execute(f"ALTER TABLE events ADD CONSTRAINT {self._SEALED} CHECK (hash IS NOT NULL AND hash <> '') NOT VALID")

    def _insert(self, ev: Event, text: str, anchor: dict) -> None:
        self._con.execute("INSERT INTO events (seq, ts, type, mission_id, payload, prev, hash) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                          [ev.seq, ev.ts, ev.type, ev.mission_id, text, ev.prev, ev.hash])
        self._con.execute("INSERT INTO events_anchor (id, record) VALUES (1, %s) ON CONFLICT (id) DO UPDATE SET record = EXCLUDED.record",
                          [seal_anchor(anchor, self._key)])

    def _adoption_command(self) -> str:
        return "agentic-os ledger adopt-checkpoint --postgres (with MISSION_EVENT_DSN set)"

    def _adoption_problem(self) -> str:
        live = self._con.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
                                 "AND application_name = %s", [self.APPLICATION]).fetchone()[0]
        if live:
            return f"{live} other connection(s) to this database use an event log: stop every service that uses it first"
        return super()._adoption_problem()

    def close(self) -> None:
        with self._lock:
            self._con.close()


def _event(seq, ts, type, mission_id, payload, prev, hash) -> Event:
    return Event(type=type or "", mission_id=mission_id or "", payload=json.loads(payload) if payload else {}, seq=int(seq),
                 ts=float(ts or 0.0), prev=prev or "", hash=hash or "")


def is_duckdb_file(path: str) -> bool:
    with contextlib.suppress(OSError), open(path, "rb") as fh:
        return fh.read(12)[8:] == b"DUCK"
    return False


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
    if not rep.ok:                    # includes a log with records and no anchor: it is adopted only by the explicit command
        raise RuntimeError(f"the event log {path!r} failed its anchor check ({rep.status}): {rep.reason}")
    if rep.status == "unanchored":
        store.reanchor()              # a new log: its anchor exists, and is proven writable, before the first record
    return store


def build_durable_event_store(store_path: str | None = None, dsn: str | None = None):
    """Select a DURABLE event-store backend for a production assembler — **fail closed** if none is configured.

    Production reproducibility demands an EXPLICIT choice: ``MISSION_EVENT_BACKEND`` must be ``jsonl``, ``duckdb`` or
    ``postgres``. ``jsonl`` needs ``MISSION_EVENT_PATH`` (or ``store_path``) in an existing writable directory. All three keep a hash chain
    and an anchor, and all three can run missions. We deliberately never pick a backend from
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
            f"MISSION_EVENT_PATH=<file in an existing writable directory>, duckdb (MISSION_EVENT_PATH) or postgres (MISSION_EVENT_DSN) "
            f"[got {got}]. memory is development-only; pass store= to inject one.")
    if backend == "jsonl":
        return _production_log(store_path)
    return open_event_store(backend, path=store_path, dsn=dsn)
