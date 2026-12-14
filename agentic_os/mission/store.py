"""Event-sourced stores — the source of truth the whole kernel agrees on.

Everything is an append-only event; state is a fold over events. That buys a free audit
trail, crash recovery (restart-resume), and replay for learning. One `EventStore` (in-memory
+ optional JSONL persistence) backs repositories that rebuild missions, plans and world state.
A Postgres backend is in ``event_backends.py``; the fold logic is the same for every backend. There is no Kafka binding.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable

from .._platform import files as _files, locks as _locks
from .integrity import (AdoptionIncomplete, AnchorFile, GENESIS, IntegrityError, IntegrityReport, LogIntegrityError, Presence,
                        adoption_command, anchor_key_from_env, chain_step)
from .types import (
    Mission, MissionState, ExecutionPlan, ExecutionGraph, Node, NodeState,
    Belief, HumanTask, now, new_id, to_jsonable,
)


def _fsync_enabled() -> bool:
    """fsync after each append (default on). ``AGENTIC_OS_EVENT_FSYNC=0`` trades durability for speed (tests)."""
    return os.environ.get("AGENTIC_OS_EVENT_FSYNC", "1").strip().lower() not in ("0", "false", "no", "off")


def _mission_index(store) -> "dict[str, list[Event]]":
    """Per-mission view of ``store._events``, built incrementally (each event is indexed once), so lookups and
    ``mission_ids`` stay linear overall instead of rescanning the whole log per call."""
    lock = store.__dict__.setdefault("_idx_lock", threading.Lock())
    with lock:
        idx = store.__dict__.setdefault("_idx", {})
        n = store.__dict__.get("_idx_n", 0)
        events = store._events
        if n > len(events):                       # the log was replaced/truncated: rebuild
            idx.clear()
            n = 0
        for e in events[n:]:
            idx.setdefault(e.mission_id, []).append(e)
        store._idx_n = len(events)
        return idx


# ── log format and epoch marker ──
# Format 1 is a log with no marker. Format 2 is a log that carries a marker record, written once by ``EventStore.seal_epoch`` (for
# example at the end of a data migration). The record names an EPOCH, and its line deliberately has none of the ``type`` /
# ``mission_id`` / ``payload`` keys that earlier readers require, so a kernel that predates markers fails to load the log instead
# of reading or appending to it. This kernel and later ones refuse a format they do not know, and a sealed log whose epoch the
# opener did not name.
LOG_FORMAT = 2
MARKER_KEY = "log_marker"
MARKER_TYPE = "LogFormatMarker"         # the in-memory event type of a marker record; ``append`` refuses it


@runtime_checkable
class EventStoreProtocol(Protocol):
    """The append-only event-log interface the kernel depends on. Implementations are interchangeable so long
    as append/fold semantics match: ``EventStore`` (a.k.a. ``JsonlEventStore``) for a durable log (in-memory +
    optional JSONL sink, Postgres in production), ``MemoryEventStore`` for fast, isolated in-memory replay in
    tests. Runtime actors type their dependency as this Protocol, never a concrete backend.

    **Integrity is not one of these five methods but is required to ACT on a log**: a store must also offer
    ``check_integrity(mission_id=None) -> IntegrityReport``, or the runtime refuses to replay, resume or dispatch from it
    (``mission.integrity.require_integrity``). A wrapper around a store must forward it. A store that keeps no hash chain or anchor
    must not offer it."""

    def append(self, type: str, mission_id: str, payload: dict[str, Any]) -> "Event": ...
    def subscribe(self, cb: Callable[["Event"], None]) -> None: ...
    def for_mission(self, mission_id: str) -> list["Event"]: ...
    def all(self) -> list["Event"]: ...
    def mission_ids(self) -> list[str]: ...


@dataclass
class Event:
    type: str
    mission_id: str
    payload: dict[str, Any]
    seq: int = 0
    ts: float = field(default_factory=now)
    prev: str = ""      # entry hash of the previous event of the SAME mission ("" for the first)
    hash: str = ""      # sha256(prev || canonical(seq, ts, type, mission_id, payload)): tamper evidence


def _canonical_entry(seq: int, ts: float, type: str, mission_id: str, payload: Any) -> bytes:
    return json.dumps({"seq": seq, "ts": ts, "type": type, "mission_id": mission_id, "payload": payload},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def entry_hash(prev: str, seq: int, ts: float, type: str, mission_id: str, payload: Any) -> str:
    import hashlib  # noqa: PLC0415
    return hashlib.sha256(prev.encode("ascii") + b"|" + _canonical_entry(seq, ts, type, mission_id, payload)).hexdigest()


@dataclass(frozen=True)
class ChainReport:
    ok: bool
    checked: int            # hashed events verified
    unchained: int          # legacy events with no hash (not covered)
    first_bad_seq: int = 0
    reason: str = ""


def verify_chain(events: "list[Event]") -> ChainReport:
    """Check each mission's hash chain: every hashed event must hash correctly and link to its predecessor, so an
    edited, deleted or reordered event is detected. Events written before chaining (hash == "") are counted as
    unchained and not covered. Truncating the END of a log is not detectable from the log alone: anchor the head
    (``mission_receipt['ledger_head']``) somewhere the log's writer cannot edit."""
    heads: dict[str, str] = {}
    checked = unchained = 0
    for ev in events:
        # an event from a store that predates chaining (the enterprise overlay carries a fork of this module whose
        # Event has no hash/prev attributes at all) is "unchained", never an AttributeError
        if not getattr(ev, "hash", ""):
            unchained += 1
            continue
        want_prev = heads.get(ev.mission_id, "")
        if getattr(ev, "prev", "") != want_prev:
            return ChainReport(False, checked, unchained, ev.seq, "an event is missing, reordered or replaced")
        if entry_hash(ev.prev, ev.seq, ev.ts, ev.type, ev.mission_id, ev.payload) != ev.hash:
            return ChainReport(False, checked, unchained, ev.seq, "an event was modified")
        heads[ev.mission_id] = ev.hash
        checked += 1
    return ChainReport(True, checked, unchained)


class _ChainState:
    """Verifies the hash chain of EVERY record once, as the record enters memory, and remembers the result: ``check_integrity`` is then
    a proof about the whole log (what a record's hash covers includes its mission id, so a per-mission check misses a relabelled tail)
    that costs only the records added since the last look. It recomputes each record's hash exactly as ``verify_chain`` does."""

    def _init_chain(self) -> None:
        self._vcount = 0                      # events verified so far (a prefix of ``_events``)
        self._vheads: dict[str, str] = {}     # mission_id -> hash of its last verified event
        self._chain_bad: "tuple[int, str] | None" = None      # (seq, why) of the first record that fails; sticky

    def _advance_chain(self) -> None:
        """Verify ``_events[_vcount:]``. Caller holds the store's lock."""
        if self._chain_bad is not None:
            return
        evs, heads, i = self._events, self._vheads, self._vcount
        for ev in evs[i:]:
            i += 1
            if not getattr(ev, "hash", ""):
                continue                      # written before chaining: not covered (counted by ``verify``)
            if getattr(ev, "prev", "") != heads.get(ev.mission_id, ""):
                self._chain_bad = (ev.seq, "an event is missing, reordered or replaced")
                break
            if entry_hash(ev.prev, ev.seq, ev.ts, ev.type, ev.mission_id, ev.payload) != ev.hash:
                self._chain_bad = (ev.seq, "an event was modified")
                break
            heads[ev.mission_id] = ev.hash
        self._vcount = i

    def _extend_head(self, ev: "Event") -> None:
        """Fold one event into the running head over the whole log (its chain hash, or a hash of its content if it predates chaining)."""
        h = ev.hash or entry_hash("", ev.seq, ev.ts, ev.type, ev.mission_id, ev.payload)
        self._log_heads.append(chain_step(self._log_heads[-1] if self._log_heads else GENESIS, h))

    def _check_anchor(self, rec: "dict | None", bad: "IntegrityError | None" = None) -> IntegrityReport:
        """Compare the in-memory log with an anchor record that was read BEFORE the log was (see ``EventStore.__init__``) or together with it."""
        n = len(self._events)
        if self._shrunk:
            return self.integrity
        if bad is not None:
            return IntegrityReport(False, "invalid", str(bad), n, 0)
        if rec is None:
            if self._anchor_seen:
                return IntegrityReport(False, "invalid", "the log's anchor has disappeared since this store used it", n, 0)
            if self._require_anchor and n >= 1:
                return IntegrityReport(False, "unanchored", f"the log holds {n} record(s) and has no anchor, so records cut off its end "
                                                            "could not be detected and nothing is written to it. If you have checked this "
                                                            "log, stop every service that uses it, keep a copy, and accept it once, on "
                                                            f"purpose: {self._adoption_command()} (docs/UPGRADING.md)", n, 0, False)
            return IntegrityReport(True, "unanchored", "no anchor yet: the first append creates one", n, 0, n == 0)
        self._anchor_seen = True
        k = rec["count"]
        if n < k:
            return IntegrityReport(False, "truncated", f"the log was truncated: it has {n} record(s) but its anchor vouches for {k} "
                                                      f"({k - n} cut off the end)", n, k)
        head = self._log_heads[k - 1] if k else GENESIS
        if head != rec["head"]:
            return IntegrityReport(False, "mismatch", f"the first {k} record(s) of the log do not hash to the anchored head: "
                                                     "the log was rewritten behind its anchor", n, k)
        if n > k:
            return IntegrityReport(True, "lagging", f"the log is {n - k} record(s) ahead of its anchor (refreshed by the next append)", n, k)
        return IntegrityReport(True, "ok", "", n, k)

    def _adoption_command(self) -> str:
        return adoption_command(self._path)


class EventStore(_ChainState):
    """Append-only log. In-memory list, optionally persisted to a JSONL file and reloaded on
    startup so a restart can rebuild every mission's state (the durability guarantee)."""

    def __init__(self, path: str | None = None, *, anchor: bool = True, anchor_path: str | None = None,
                 anchor_key: "bytes | None" = None, strict: bool = True, expected_epoch: "str | None" = None,
                 require_anchor: "bool | None" = None):
        """``anchor``: keep a tail anchor next to the log (``<path>.anchor``, or ``anchor_path``): after every append the record
        count, last sequence and running head hash are replaced atomically, so records cut off the END of the log are detected when
        it is opened (see mission/integrity.py for what that does and does not protect against). ``anchor_key`` (default
        ``$AGENTIC_OS_ANCHOR_KEY``, optional) adds an HMAC. ``strict``: opening a log that disagrees with its anchor raises
        ``LogIntegrityError``; non-strict opens it for inspection, refuses every append, and ``reanchor()`` is the explicit way to
        accept it as it is.

        ``expected_epoch``: the log epoch this opener was written for (see ``seal_epoch``). A sealed log opens for use only when its
        epoch is named here, and a log that does not carry the named epoch (an unsealed or restored older copy) is refused.

        An anchor this store has used and no longer finds, or one that no longer agrees with the log, stops every later append: it
        is never made again by writing. ``require_anchor`` (default: yes for a file log with an anchor): a log that already holds
        records and has no anchor is not trusted. It opens for reading; ``check_integrity`` fails and appends are refused until
        someone has accepted the log on purpose (``adopt_anchor``, ``reanchor``; ``agentic-os ledger adopt-checkpoint``). A NEW log gets
        an empty anchor before its first record, so a crash at any step leaves a log that opens. ``require_anchor=False`` is for a
        reader that must report such a log as it is."""
        if require_anchor is None:
            require_anchor = bool(path and anchor)
        if require_anchor and not (path and anchor):
            raise ValueError("require_anchor needs a file log with its anchor")
        self._init_chain()
        self._require_anchor = require_anchor
        self._anchor_missing = False          # opened with require_anchor and no anchor: judged again at each write
        self._anchor_stale = False            # the last anchor write failed: the next append retries it first
        self._presence: "Presence | None" = None
        self._events: list[Event] = []
        self._seq = 0
        self._lock = threading.Lock()
        self._subscribers: list[Callable[[Event], None]] = []
        self._path = path
        self._heads: dict[str, str] = {}     # mission_id -> hash of its last event (the chain head)
        self._offset = 0            # bytes of the JSONL already folded into memory
        self._log_heads: list[str] = []      # running head after each event (index i = after i+1 events)
        self._anchor = (AnchorFile(anchor_path or path + ".anchor", anchor_key if anchor_key is not None else anchor_key_from_env())
                        if (path and anchor) else None)
        self._anchor_warned = False
        self._shrunk = False                  # set when the file is found shorter than what was already read (see _read_tail)
        self._expected_epoch = expected_epoch
        self.log_format = 1                   # 2 once a format marker has been read or written
        self.log_epoch = ""                   # the epoch of the last format marker
        self._marker_problem = ""             # a marker record that is malformed or does not hash to itself
        self._opened_epoch: "str | None" = None      # the epoch found at open: another writer sealing afterwards stops this one
        self._sealed_here = False             # this very store sealed the log
        self._anchor_seen = False             # this store has read or written an anchor, so a missing one is not "first use"
        self.integrity = IntegrityReport(True, "unanchored", "no anchor configured" if self._anchor is None else "")
        rec, bad = None, None
        if self._anchor is not None:
            # The anchor is read BEFORE the log: another process appends the event first and moves the anchor second, so an anchor read
            # first can never be ahead of a log read afterwards (read in the other order, a concurrent append looks like truncation).
            try:
                rec = self._anchor.read()
            except IntegrityError as e:
                bad = e
        if path and os.path.exists(path):
            with self._lock:
                self._read_tail()
        self._opened_epoch = self.log_epoch
        if self._anchor is not None:
            self.integrity = self._check_anchor(rec, bad)
        self._anchor_missing = (require_anchor and rec is None and bad is None and not self._shrunk and not self.integrity.ok)
        boundary = self._boundary_report()
        if boundary is not None:
            self.integrity, self._anchor_missing = boundary, False
        if self._anchor_missing:
            self._announce()
        if not self.integrity.ok and strict and not self._anchor_missing:
            raise LogIntegrityError(f"{path}: {self.integrity.reason}")

    def _announce(self) -> None:
        """This store is stuck on a missing anchor: let an operator's adoption command see that a process uses the log."""
        if self._presence is None and self._path:
            try:
                self._presence = Presence(self._path)
            except Exception:  # noqa: BLE001 - no lock on this platform, no temporary folder: the command then cannot tell
                pass

    def close(self) -> None:
        """End what this store announced (nothing else is held open)."""
        p, self._presence = self._presence, None
        if p is not None:
            p.release()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass

    def _boundary_report(self) -> "IntegrityReport | None":
        """The format and epoch rules: a refusal report, or None when they allow this opener to use the log."""
        why, status = "", "invalid"
        if self._marker_problem:
            why = self._marker_problem
        elif self.log_format > LOG_FORMAT:
            why = (f"this log is in format {self.log_format}, which this kernel does not know (it reads up to {LOG_FORMAT}): "
                   "use a later kernel")
        elif self._opened_epoch is not None and self.log_epoch != self._opened_epoch:
            why, status = (f"the log was sealed under epoch {self.log_epoch!r} by another writer after this store opened it: "
                           "reopen it naming that epoch"), "mismatch"
        elif self._expected_epoch is not None and self.log_epoch != self._expected_epoch:
            why, status = (f"this opener expects log epoch {self._expected_epoch!r} but the log "
                           + (f"carries {self.log_epoch!r}" if self.log_epoch else "carries no epoch marker")), "mismatch"
        elif self.log_epoch:
            if self._expected_epoch is None and not self._sealed_here:
                why, status = (f"the log is sealed under epoch {self.log_epoch!r} and this opener did not name it "
                               "(expected_epoch=)"), "mismatch"
            elif self._anchor is None or not os.path.exists(self._anchor.path):
                why = "the log is sealed, and a sealed log is not usable without its anchor"
        if not why:
            return None
        return IntegrityReport(False, status, why, len(self._events), 0)

    def _read_tail(self) -> int:
        """Fold records written past ``_offset`` (by any process) into memory. A final line without a newline is
        accepted when it is a complete record, and left alone when it is a torn write. Caller holds ``_lock``."""
        if not self._path:
            return 0
        if not os.path.exists(self._path):
            if self._offset:                        # deleted behind this store: as much a truncation as a shorter file
                self._shrunk = True
                self.integrity = IntegrityReport(False, "truncated", "the log file is gone: it was deleted or moved",
                                                 len(self._events), len(self._events))
            return 0
        added = 0
        with open(self._path, "rb") as fh:
            if os.fstat(fh.fileno()).st_size < self._offset:
                # The file is SHORTER than what this store has already folded in: it was truncated or replaced behind us. What is in
                # memory is not the log any more, so say so (the integrity report) and write nothing at the old offset.
                self._shrunk = True
                self.integrity = IntegrityReport(False, "truncated", "the log file is now shorter than what this store had already read: "
                                                                     "it was truncated or replaced", len(self._events), len(self._events))
            fh.seek(self._offset)
            data = fh.read()
        end = data.rfind(b"\n") + 1
        tail = data[end:]
        chunks = list(data[:end].splitlines())
        consumed = end
        if tail.strip():
            try:
                json.loads(tail.decode("utf-8"))
                chunks.append(tail)
                consumed = len(data)
            except ValueError:
                pass                                    # torn write: ignored here, trimmed by the next append
        for line in chunks:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line.decode("utf-8"))
            if self.log_epoch and (not d.get("hash") or d.get("seq", 0) <= self._seq):
                # every writer of a sealed log hashes its records and continues its numbering: this one did not see the marker
                self._marker_problem = (f"a record written after the log was sealed does not follow it (seq {d.get('seq')}): a writer "
                                        "that never saw the marker appended to this log")
            if MARKER_KEY in d:
                ev = self._read_marker(d)
            else:
                ev = Event(type=d["type"], mission_id=d["mission_id"], payload=d["payload"],
                           seq=d["seq"], ts=d["ts"], prev=d.get("prev", ""), hash=d.get("hash", ""))
            self._events.append(ev)
            self._extend_head(ev)
            if ev.hash:
                self._heads[ev.mission_id] = ev.hash
            self._seq = max(self._seq, ev.seq)
            added += 1
        self._offset += consumed
        return added

    def _read_marker(self, d: dict) -> "Event":
        """A format marker record as an event, applying its format and epoch to this store."""
        body = d[MARKER_KEY]
        ev = Event(type=MARKER_TYPE, mission_id="", payload=body, seq=d["seq"], ts=d["ts"], prev=d.get("prev", ""),
                   hash=d.get("hash", ""))
        fmt = body.get("format") if isinstance(body, dict) else None
        epoch = body.get("epoch") if isinstance(body, dict) else None
        if not isinstance(fmt, int) or isinstance(fmt, bool) or fmt < 2 or not isinstance(epoch, str) or not epoch:
            self._marker_problem = f"the format marker at seq {ev.seq} is malformed"
        elif ev.hash != entry_hash(ev.prev, ev.seq, ev.ts, ev.type, ev.mission_id, ev.payload):
            self._marker_problem = f"the format marker at seq {ev.seq} was modified"
        else:
            self.log_format, self.log_epoch = max(self.log_format, fmt), epoch
        return ev

    def log_head(self) -> str:
        """Running head over every event in the log, in order (what the anchor records). Caller need not hold the lock."""
        with self._lock:
            return self._log_heads[-1] if self._log_heads else GENESIS

    def check_anchor(self) -> IntegrityReport:
        """The tail-anchor check ALONE (no hash chain), against the log as it is NOW: what ``check_integrity`` reports before it looks at
        the chain. Lets a reader say which of the two checks failed."""
        with self._lock:
            # read inside the lock, before the log: a thread that appends meanwhile (first record and its anchor) cannot make the anchor
            # look gone, and another process that appends meanwhile cannot make it look ahead (it writes the log first and the anchor second)
            rec, bad = self._read_anchor()
            self._read_tail()
            if self._shrunk:
                return self.integrity
            boundary = self._boundary_report()
            if boundary is not None:
                return boundary
            if self._anchor is None:
                return IntegrityReport(True, "unanchored", "no anchor configured", len(self._events), 0, not self._path)
            return self._check_anchor(rec, bad)

    def _read_anchor(self) -> "tuple[dict | None, IntegrityError | None]":
        if self._anchor is None:
            return None, None
        try:
            return self._anchor.read(), None
        except IntegrityError as e:
            return None, e

    def check_integrity(self, mission_id: str | None = None) -> IntegrityReport:
        """The anchor check against the log as it is NOW, plus the hash chain of EVERY record. ``mission_id`` is accepted for
        compatibility and ignored: the proof is always about the whole log (a record's mission id is covered by its hash, so a proof of
        one mission's records passes after the id of its trailing records was changed). Each record is verified once, when it is first
        looked at, so a check costs what was added since the last one. Used before a mission is rebuilt from the log or a step is
        sent; ``ok`` is False if either check fails."""
        with self._lock:
            rec, bad = self._read_anchor()                 # inside the lock, before the log is read: see ``check_anchor``
            self._read_tail()
            if self._shrunk:
                return self.integrity
            boundary = self._boundary_report()
            if boundary is not None:
                return boundary
            if self._anchor is not None:
                rep = self._check_anchor(rec, bad)
                if not rep.ok:
                    return rep
            else:        # a file log read without its anchor cannot notice a cut-off end; an in-memory log has no file to cut
                rep = IntegrityReport(True, "unanchored", "no anchor configured", len(self._events), 0, not self._path)
            self._advance_chain()
            bad_at = self._chain_bad
        if bad_at is not None:
            return IntegrityReport(False, "chain", f"{bad_at[1]} (seq {bad_at[0]})", rep.count, rep.anchored, rep.truncation_detectable)
        return rep

    def _write_anchor(self) -> None:
        """Replace the anchor with the log's current extent. Called after the event is durable, under the log's lock."""
        n = len(self._events)
        rec = {"count": n, "last_seq": self._events[-1].seq if n else 0, "head": self._log_heads[-1] if n else GENESIS}
        try:
            self._anchor.write(rec, fsync=_fsync_enabled())
        except OSError as e:                      # the log is already durable: this event is kept, and the NEXT append retries first
            self._anchor_stale = True
            if not self._anchor_warned:
                self._anchor_warned = True
                import logging  # noqa: PLC0415
                logging.getLogger(__name__).warning("event log anchor %s could not be written (%s): tail truncation of %s is not detectable",
                                                    self._anchor.path, e, self._path)
            return
        self._anchor_seen, self._anchor_stale = True, False
        self.integrity = IntegrityReport(True, "ok", "", n, n)

    def reanchor(self) -> None:
        """Accept the log as it is and write a fresh anchor for it. An explicit operator decision (for example after investigating
        a truncation); it is how a store opened with ``strict=False`` becomes writable again. Records nothing in the log."""
        if self._anchor is None:
            raise IntegrityError("this store has no anchor")
        with self._lock:
            self._read_tail()
            boundary = self._boundary_report()
            if boundary is not None:               # the format and epoch rules come BEFORE an anchor is written, never after
                raise LogIntegrityError(f"{self._path}: {boundary.reason}; no anchor was written")
            n = len(self._events)
            self._anchor.write({"count": n, "last_seq": self._events[-1].seq if n else 0,
                                "head": self._log_heads[-1] if n else GENESIS}, fsync=_fsync_enabled())
            self._anchor_seen, self._anchor_stale, self._anchor_missing = True, False, False
            self.integrity = IntegrityReport(True, "ok", "", n, n)

    def _load(self) -> None:
        with self._lock:
            self._read_tail()

    def refresh(self) -> int:
        """Pick up events another process appended to the shared JSONL since this store last looked
        (fork/join driver claims use it before deciding who may drive). Returns the number added."""
        with self._lock:
            return self._read_tail()

    def append(self, type: str, mission_id: str, payload: dict[str, Any]) -> Event:
        if type == MARKER_TYPE:
            raise ValueError(f"{MARKER_TYPE} is written only by seal_epoch()")
        return self._append(type, mission_id, payload)

    def seal_epoch(self, epoch: str) -> Event:
        """Write the format marker that opens a new EPOCH of this log: an explicit step (the end of a data migration). From then on
        a kernel that predates markers cannot load the log, and this one uses it only for an opener that names the epoch
        (``expected_epoch=``). The log must be a verified, anchored file log; a log that has records but no anchor is not sealed
        until someone has accepted it with ``reanchor()``. Stop every other writer first."""
        if not isinstance(epoch, str) or not epoch.strip() or len(epoch) > 128:
            raise ValueError("an epoch is a non-empty string of at most 128 characters")
        if not self._path or self._anchor is None:
            raise IntegrityError("only a file log with an anchor can be sealed")
        rep = self.check_integrity()
        if not rep.ok:
            raise LogIntegrityError(f"{self._path}: not sealed: {rep.reason}")
        if rep.status == "unanchored" and not rep.count:
            self.reanchor()
        return self._append(MARKER_TYPE, "", {"format": LOG_FORMAT, "epoch": epoch}, marker=True)

    def adopt_anchor(self, expected_sha256: str, type: str, payload: dict[str, Any]) -> Event:
        """Write the FIRST anchor of a log that has none, over exactly the bytes whose SHA-256 the caller verified, and record that
        in the log. It never replaces an anchor. This trusts the log as it is: only an explicit operator action may call it, because
        a log that never had an anchor cannot be told apart from one whose anchor was removed."""
        if not self._path or self._anchor is None:
            raise IntegrityError("only a file log with an anchor can adopt one")
        return self._append(type, "", payload, adopt=expected_sha256)

    def finish_adoption(self, expected_sha256: str) -> None:
        """An earlier ``adopt_anchor`` appended its record and then could not write the checkpoint: write the checkpoint for the log as it
        is, append nothing. ``expected_sha256`` names the log the caller verified."""
        if not self._path or self._anchor is None:
            raise IntegrityError("only a file log with an anchor can adopt one")
        with self._lock:
            self._read_tail()
            self._refuse_adoption(expected_sha256)
            n = len(self._events)
            try:
                self._anchor.write({"count": n, "last_seq": self._events[-1].seq if n else 0, "head": self._log_heads[-1] if n else GENESIS},
                                   fsync=_fsync_enabled())
            except OSError as e:
                raise AdoptionIncomplete(f"{self._path}: the checkpoint could not be written ({type(e).__name__}); the log is unchanged") from None
            self._anchor_seen, self._anchor_stale, self._anchor_missing = True, False, False
            self.integrity = IntegrityReport(True, "ok", "", n, n)

    def _refuse_write(self) -> None:
        """Raise when this log may not be written to. Caller holds ``_lock``."""
        sticky = not self.integrity.ok and (self._shrunk or not self._anchor_missing)
        rep = self.integrity if sticky else self._boundary_report()
        if rep is None:
            return
        hint = " (reanchor() accepts the log as it is)" if rep.status in ("truncated", "mismatch") and not self.log_epoch else ""
        raise LogIntegrityError(f"{self._path}: {rep.reason}; nothing was written{hint}")

    def _refuse_without_anchor(self) -> None:
        """Before a write: the anchor on disk must still be there (once used or required) and agree with the log. Writing would
        otherwise make a new one over the log as it stands. Caller holds ``_lock`` and the file lock, and has read the tail."""
        if self._anchor is None:
            return
        rec, bad = None, None
        try:
            rec = self._anchor.read()
        except IntegrityError as e:
            bad = e
        rep = self._check_anchor(rec, bad)
        if not rep.ok:
            if rep.status in ("unanchored", "invalid") and rec is None and bad is None:
                self._announce()                               # stuck on a missing anchor: show an operator that this process uses the log
            raise LogIntegrityError(f"{self._path}: {rep.reason}; nothing was written")

    def _anchor_ready(self) -> None:
        """Before a record is written: a NEW log gets its (empty) anchor first, and an anchor that could not be written last time is
        written now; if that fails too nothing is appended. So the log is never more than one record ahead of an anchor that cannot be
        written, and no crash leaves a log with records and no anchor. Caller holds ``_lock`` and the file lock."""
        if self._anchor is None:
            return
        if self._anchor_stale or (not self._events and not self._anchor_seen and not os.path.lexists(self._anchor.path)):
            n = len(self._events)
            try:
                self._anchor.write({"count": n, "last_seq": self._events[-1].seq if n else 0,
                                    "head": self._log_heads[-1] if n else GENESIS}, fsync=_fsync_enabled())
            except OSError as e:
                raise LogIntegrityError(f"{self._path}: the checkpoint cannot be written ({type(e).__name__}); nothing was written") from None
            self._anchor_seen, self._anchor_stale = True, False

    def _refuse_adoption(self, expected_sha256: str) -> None:
        import hashlib  # noqa: PLC0415
        if os.path.lexists(self._anchor.path):
            raise LogIntegrityError(f"{self._path}: it has an anchor; adoption never replaces one")
        boundary = self._boundary_report()
        if self._shrunk or boundary is not None:
            raise LogIntegrityError(f"{self._path}: {(boundary or self.integrity).reason}; nothing was written")
        with open(self._path, "rb") as fh:
            data = fh.read(self._offset)               # the records this store read: an unfinished last line (a crash) is not one of them
        if len(data) != self._offset or hashlib.sha256(data).hexdigest() != expected_sha256:
            raise LogIntegrityError(f"{self._path}: the log is not the one that was verified (it changed); nothing was written")

    def check_writable(self) -> None:
        """Raise what the next ``append`` would raise, and write no record: for a caller that must know BEFORE it acts that the action can be
        recorded. A log with records and no anchor, an anchor that disagrees, a folder the anchor cannot be replaced in."""
        with self._lock:
            self._refuse_write()
            if not self._path:
                return
            if self._offset and not os.path.exists(self._path):
                self._read_tail()                          # reports the deletion
                self._refuse_write()                       # and no empty log is made in its place
            _files.touch_private(self._path)
            with open(self._path, "ab") as fh, _locks.locked(fh):
                self._read_tail()
                self._refuse_write()
                self._refuse_without_anchor()
                self._anchor_ready()
                if self._anchor is not None:
                    self._anchor.discard(self._anchor.prepare({"count": len(self._events)}, fsync=False))      # never committed

    def _append(self, type: str, mission_id: str, payload: dict[str, Any], *, marker: bool = False,
                adopt: "str | None" = None) -> Event:
        with self._lock:
            if adopt is None:
                self._refuse_write()
                if self._path and self._offset and not os.path.exists(self._path):
                    self._read_tail()                  # reports the deletion
                    self._refuse_write()               # and no empty log is made in its place
            if self._path:
                # The exclusive inter-process lock is taken on the log file itself (no sidecar file), so
                # read-only parent directories and single-file bind mounts work.
                _files.touch_private(self._path)           # Windows: the log is created private, never under the parent's ACL
                with open(self._path, "ab") as fh, _locks.locked(fh):     # flock on POSIX, LockFileEx on Windows; no lock means no append
                    self._read_tail()                      # see other writers' events first, so seq is global
                    if adopt is None:
                        self._refuse_write()               # cut or sealed behind us just now: nothing is written
                        self._refuse_without_anchor()
                        self._anchor_ready()
                    else:
                        self._refuse_adoption(adopt)
                    size = os.fstat(fh.fileno()).st_size
                    prefix = b""
                    if size > self._offset:                # a torn partial record from a crashed writer
                        os.ftruncate(fh.fileno(), self._offset)
                    elif size and not self._ends_with_newline():
                        prefix = b"\n"                     # a complete record that lacks its terminator
                    ev = Event(type=type, mission_id=mission_id, payload=to_jsonable(payload), seq=self._seq + 1)
                    ev.prev = self._heads.get(mission_id, "")
                    ev.hash = entry_hash(ev.prev, ev.seq, ev.ts, ev.type, ev.mission_id, ev.payload)
                    body = ({"seq": ev.seq, "ts": ev.ts, MARKER_KEY: ev.payload} if marker else
                            {"seq": ev.seq, "ts": ev.ts, "type": ev.type, "mission_id": ev.mission_id, "payload": ev.payload})
                    line = prefix + (json.dumps({**body, "prev": ev.prev, "hash": ev.hash}) + "\n").encode("utf-8")
                    pending = None
                    if adopt is not None:
                        # the checkpoint is made ready BEFORE the record is written: if it cannot be, nothing has changed
                        h = ev.hash or entry_hash("", ev.seq, ev.ts, ev.type, ev.mission_id, ev.payload)
                        try:
                            pending = self._anchor.prepare({"count": len(self._events) + 1, "last_seq": ev.seq,
                                                            "head": chain_step(self._log_heads[-1] if self._log_heads else GENESIS, h)},
                                                           fsync=_fsync_enabled())
                        except OSError as e:
                            raise LogIntegrityError(f"{self._path}: the checkpoint cannot be written ({e.__class__.__name__}); nothing was changed") from None
                    try:
                        fh.write(line)                     # a failed write leaves memory untouched
                        fh.flush()
                        if _fsync_enabled():
                            os.fsync(fh.fileno())
                    except BaseException:
                        if pending is not None:
                            self._anchor.discard(pending)
                        raise
                    self._offset += len(line)
                    self._seq = ev.seq
                    self._heads[mission_id] = ev.hash
                    self._events.append(ev)
                    self._extend_head(ev)
                    if marker:                             # this store sealed it, so it knows the epoch it is writing
                        self.log_format, self.log_epoch = LOG_FORMAT, ev.payload["epoch"]
                        self._opened_epoch, self._expected_epoch, self._sealed_here = self.log_epoch, None, True
                    if pending is not None:
                        try:
                            self._anchor.commit(pending, fsync=_fsync_enabled())
                        except OSError as e:
                            raise AdoptionIncomplete(f"{self._path}: the adoption was recorded in the log but the checkpoint could not be "
                                                     f"written ({e.__class__.__name__}); run the command again to write it (nothing more is appended)") from None
                        self._anchor_seen, self._anchor_stale, self._anchor_missing = True, False, False
                        self.integrity = IntegrityReport(True, "ok", "", len(self._events), len(self._events))
                    elif self._anchor is not None:
                        self._write_anchor()               # after the event is durable, inside the cross-process lock
            else:
                self._seq += 1
                ev = Event(type=type, mission_id=mission_id, payload=to_jsonable(payload), seq=self._seq)
                ev.prev = self._heads.get(mission_id, "")
                ev.hash = entry_hash(ev.prev, ev.seq, ev.ts, ev.type, ev.mission_id, ev.payload)
                self._heads[mission_id] = ev.hash
                self._events.append(ev)
                self._extend_head(ev)
        for cb in list(self._subscribers):
            try:
                cb(ev)
            except Exception:  # a subscriber must never break the log
                pass
        return ev

    def _ends_with_newline(self) -> bool:
        with open(self._path, "rb") as fh:
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) == b"\n"

    def subscribe(self, cb: Callable[[Event], None]) -> None:
        self._subscribers.append(cb)

    def head(self, mission_id: str) -> str:
        """The chain head (hash of the mission's last event). Anchor it outside the log's writer's reach."""
        with self._lock:
            return self._heads.get(mission_id, "")

    def verify(self) -> ChainReport:
        with self._lock:
            return verify_chain(list(self._events))

    def for_mission(self, mission_id: str) -> list[Event]:
        return list(_mission_index(self).get(mission_id, ()))

    def all(self) -> list[Event]:
        return list(self._events)

    def mission_ids(self) -> list[str]:
        return [m for m in list(_mission_index(self)) if m]


# Durable store names: ``EventStore`` is the canonical durable (JSONL-backed) implementation; ``JsonlEventStore``
# is an alias so either name resolves to the same backend across the kernel and its overlays.
JsonlEventStore = EventStore


class MemoryEventStore(_ChainState):
    """In-memory EventStore with identical append/fold semantics to the durable store but no persistence sink —
    for fast, isolated replay in tests and ephemeral runs. Same event sequence → same folded state + order."""

    def __init__(self) -> None:
        self._init_chain()
        self._events: list[Event] = []
        self._seq = 0
        self._heads: dict[str, str] = {}
        self._lock = threading.Lock()
        self._subscribers: list[Callable[[Event], None]] = []

    def head(self, mission_id: str) -> str:
        with self._lock:
            return self._heads.get(mission_id, "")

    def verify(self) -> ChainReport:
        with self._lock:
            return verify_chain(list(self._events))

    def check_anchor(self) -> IntegrityReport:
        """Nothing durable to anchor in memory."""
        with self._lock:
            return IntegrityReport(True, "unanchored", "in-memory store: no anchor", len(self._events), 0)

    def check_integrity(self, mission_id: str | None = None) -> IntegrityReport:
        """The hash chain of every record (``mission_id`` is ignored: see ``EventStore.check_integrity``); nothing durable to anchor."""
        with self._lock:
            self._advance_chain()
            bad, n = self._chain_bad, len(self._events)
        return IntegrityReport(True, "unanchored", "in-memory store: no anchor", n, 0) if bad is None else \
            IntegrityReport(False, "chain", f"{bad[1]} (seq {bad[0]})", n, 0)

    def append(self, type: str, mission_id: str, payload: dict[str, Any]) -> Event:
        with self._lock:
            self._seq += 1
            ev = Event(type=type, mission_id=mission_id, payload=to_jsonable(payload), seq=self._seq)
            ev.prev = self._heads.get(mission_id, "")
            ev.hash = entry_hash(ev.prev, ev.seq, ev.ts, ev.type, ev.mission_id, ev.payload)
            self._heads[mission_id] = ev.hash
            self._events.append(ev)
        for cb in list(self._subscribers):
            try:
                cb(ev)
            except Exception:  # noqa: BLE001 - a subscriber must never break the log
                pass
        return ev

    def subscribe(self, cb: Callable[[Event], None]) -> None:
        self._subscribers.append(cb)

    def for_mission(self, mission_id: str) -> list[Event]:
        return list(_mission_index(self).get(mission_id, ()))

    def all(self) -> list[Event]:
        return list(self._events)

    def mission_ids(self) -> list[str]:
        return [m for m in list(_mission_index(self)) if m]


# Durable store names: ``EventStore`` is the canonical durable (JSONL-backed) implementation; ``JsonlEventStore``
# is an alias so either name resolves to the same backend across the kernel and its overlays.
JsonlEventStore = EventStore


class WorldState:
    """An event-sourced blackboard for one mission. Capabilities read facts and write
    OBSERVATIONS; observations are fused into confidence-weighted BELIEFS (see belief.py)
    before they become the fact a downstream capability reads."""

    def __init__(self, mission_id: str, store: EventStore, fuse: Callable[[list[dict]], Belief]):
        self.mission_id = mission_id
        self._store = store
        self._fuse = fuse

    def _observations(self, key: str) -> list[dict]:
        obs = []
        for e in self._store.for_mission(self.mission_id):
            if e.type == "ObservationWritten" and e.payload.get("key") == key:
                obs.append(e.payload)
        return obs

    def observe(self, key: str, value: Any, source: str, confidence: float = 1.0,
                source_type: str = "prior", source_ref: str = "") -> None:
        self._store.append("ObservationWritten", self.mission_id,
                            {"key": key, "value": value, "source": source, "confidence": confidence,
                             "source_type": source_type, "source_ref": source_ref})

    def belief(self, key: str) -> Belief | None:
        obs = self._observations(key)
        if not obs:
            return None
        return self._fuse(obs, key)

    def get(self, key: str, default: Any = None) -> Any:
        b = self.belief(key)
        return b.value if b is not None else default

    def snapshot(self) -> dict[str, Belief]:
        keys = []
        for e in self._store.for_mission(self.mission_id):
            if e.type == "ObservationWritten":
                k = e.payload.get("key")
                if k and k not in keys:
                    keys.append(k)
        return {k: self.belief(k) for k in keys}


# ─── repositories (fold events -> current state) ─────────────────────────────
class MissionRepository:
    def __init__(self, store: EventStore):
        self.store = store

    def state(self, mission_id: str) -> MissionState | None:
        st: MissionState | None = None
        for e in self.store.for_mission(mission_id):
            if e.type == "MissionCreated":
                st = MissionState.PLANNING
            elif e.type == "MissionStateChanged":
                st = MissionState(e.payload["state"])
        return st

    def active_plan_id(self, mission_id: str) -> str | None:
        pid = None
        for e in self.store.for_mission(mission_id):
            if e.type == "PlanActivated":
                pid = e.payload["plan_id"]
        return pid

    def goal(self, mission_id: str) -> str | None:
        for e in self.store.for_mission(mission_id):
            if e.type == "MissionCreated":
                return e.payload.get("goal")
        return None

    def node_status(self, mission_id: str) -> dict[str, NodeState]:
        """Current status of every node this mission has touched (fold of node events)."""
        status: dict[str, NodeState] = {}
        for e in self.store.for_mission(mission_id):
            if e.type in ("NodeDispatched", "NodeSucceeded", "NodeFailed", "NodeParked",
                          "NodeResumed", "NodeCompensated", "NodeSkipped"):
                nid = e.payload["node_id"]
                status[nid] = {
                    "NodeDispatched": NodeState.RUNNING,
                    "NodeSucceeded": NodeState.DONE,
                    "NodeFailed": NodeState.FAILED,
                    "NodeParked": NodeState.WAITING,
                    "NodeResumed": NodeState.RUNNING,
                    "NodeCompensated": NodeState.COMPENSATED,
                    "NodeSkipped": NodeState.SKIPPED,
                }[e.type]
        return status

    def node_results(self, mission_id: str) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for e in self.store.for_mission(mission_id):
            if e.type == "NodeSucceeded":
                out[e.payload["node_id"]] = e.payload.get("result") or {}
        return out

    def pending_human(self, mission_id: str) -> dict | None:
        """The open human task, if the mission is parked (fold: parked minus resolved)."""
        parked: dict[str, dict] = {}
        for e in self.store.for_mission(mission_id):
            if e.type == "NodeParked":
                parked[e.payload["node_id"]] = {"capability": e.payload.get("capability"),
                                                **(e.payload.get("human_task") or {})}
            elif e.type == "GateExpired":
                # expiry is a notice-only staleness marker: the gate stays open, nothing is decided
                if e.payload.get("node_id") in parked:
                    parked[e.payload["node_id"]]["expired"] = True
                    parked[e.payload["node_id"]]["expired_at"] = e.payload.get("expired_at")
            elif e.type in ("NodeResumed", "NodeSkipped"):
                parked.pop(e.payload["node_id"], None)
        if not parked:
            return None
        nid, task = next(iter(parked.items()))
        return {"node_id": nid, **task}

    def pending_reconciliation(self, mission_id: str) -> list[dict]:
        """Dispatched nodes whose outcome is unknown and not yet reconciled (fold: required minus resolved). Event-derived, so it
        survives a restart and cannot be cleared by overwriting the mission state."""
        pending: dict[str, dict] = {}
        for e in self.store.for_mission(mission_id):
            if e.type == "ReconciliationRequired":
                pending[e.payload["node_id"]] = dict(e.payload)
            elif e.type == "ReconciliationResolved":
                pending.pop(e.payload["node_id"], None)
        return list(pending.values())

    def last_reconciliation(self, mission_id: str, node_id: str) -> dict | None:
        out = None
        for e in self.store.for_mission(mission_id):
            if e.type == "ReconciliationResolved" and e.payload.get("node_id") == node_id:
                out = dict(e.payload)
        return out

    def timeline(self, mission_id: str) -> list[dict]:
        return [{"seq": e.seq, "ts": e.ts, "type": e.type, "payload": e.payload}
                for e in self.store.for_mission(mission_id)]

    def created(self, mission_id: str) -> dict:
        for e in self.store.for_mission(mission_id):
            if e.type == "MissionCreated":
                return e.payload
        return {}

    def list_missions(self) -> list[dict]:
        """Every mission the store knows about (durable across restarts) — for the cockpit list."""
        out = []
        for mid in self.store.mission_ids():
            st = self.state(mid)
            c = self.created(mid)
            out.append({"id": mid, "goal": c.get("goal"), "template": c.get("template"),
                        "state": st.value if st else None})
        return out
