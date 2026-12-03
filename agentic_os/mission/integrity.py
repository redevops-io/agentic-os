"""Integrity anchors for durable execution and authority records.

A hash chain detects an edited, reordered or mid-chain-deleted record. It cannot detect the END of the chain being cut off: a
shorter chain is still a valid chain. An *anchor* is a second, small durable record that states how far the chain had got
(record count, last sequence number, running head hash). A reader compares the two: a chain shorter than its anchor was truncated,
and a chain whose first ``count`` records do not hash to the anchor's head was rewritten, even if it was re-chained.

What this detects, and what it does not:

* detected: records cut off the end of the log (or the log deleted); a record edited or replaced behind the anchor, including a
  re-chained edit; an anchor that is unreadable, malformed or (with a key configured) fails its MAC;
* not an error: a log AHEAD of its anchor (the process stopped between appending and anchoring): the anchor is refreshed by the
  next append;
* not detected: a log with no anchor yet (an anchor is created by the first append: trust on first use; a log sealed with a format
  epoch, ``EventStore.seal_epoch``, is the exception and is refused without its anchor); and a writer who can
  write BOTH the log and its anchor, who can rewrite both consistently. With ``AGENTIC_OS_ANCHOR_KEY`` set the anchor carries an
  HMAC-SHA256, so that writer must also hold the key. The anchor is only as strong as its distance from the log's writer:
  keep it on another file system or host, on append-only or write-once storage, or copy its head into a system the log's writer
  cannot edit. By default it is a file next to the log (``<log>.anchor``), which separates it from the log's bytes, not from its
  writer.

Nothing here requires a secret: without a key the anchor is a plain checkpoint.

**The check is mandatory** (``require_integrity``): a mission is replayed or resumed, and a side effect dispatched on the strength of
the log, only when the store can PROVE the log's integrity and the proof succeeds. A store with no ``check_integrity`` (including a
wrapper that does not forward it), a file log opened without its anchor, a check that raises or answers with anything but an
``IntegrityReport``: all are refusals, in every execution profile. Reading a log is not refused.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass

from .._platform import files as _files

ENV_ANCHOR_KEY = "AGENTIC_OS_ANCHOR_KEY"
ANCHOR_VERSION = 1
GENESIS = "sha256:genesis"


class IntegrityError(RuntimeError):
    """A durable record failed an integrity check. Callers fail closed."""


class LogIntegrityError(IntegrityError):
    """The event log is shorter than, or disagrees with, its anchor, or the anchor itself is invalid."""


class LogUnverifiedError(LogIntegrityError):
    """Replay, resume or dispatch was refused: the event log's integrity could not be proven, or its check failed."""

    status = ""                 # the refusing report's status; "unavailable" = the store offers no proof at all


@dataclass(frozen=True)
class IntegrityReport:
    ok: bool
    status: str                 # unanchored | ok | lagging | truncated | mismatch | invalid | chain (| unavailable: no proof at all)
    reason: str = ""
    count: int = 0              # records in the log
    anchored: int = 0           # records the anchor vouches for (0 when there is no anchor)
    truncation_detectable: bool = True      # False: a durable log read without an anchor, so a cut-off end cannot be noticed


def prove_integrity(store, mission_id: "str | None" = None) -> IntegrityReport:
    """What ``store`` can PROVE about its log right now. ``ok`` is True only for a positive proof: the store has a
    ``check_integrity``, it ran, it answered with an ``IntegrityReport`` that passed, and the log is one whose truncation it can
    notice. Everything else is a report with ``ok`` False and a readable reason; nothing is skipped and nothing raises."""
    name = type(store).__name__
    try:
        check = getattr(store, "check_integrity", None)
        if not callable(check):
            why = getattr(store, "INTEGRITY_UNAVAILABLE", "") or ("it has no check_integrity (a wrapper around an event store must "
                                                                   "forward the wrapped store's check_integrity)")
            return IntegrityReport(False, "unavailable", f"{name} cannot prove the log's integrity: {why}")
        rep = check(mission_id)
    except Exception as e:  # noqa: BLE001 - a check that cannot run is a failed check
        return IntegrityReport(False, "invalid", f"the integrity check of {name} could not run: {type(e).__name__}: {e}")
    if not isinstance(rep, IntegrityReport):
        return IntegrityReport(False, "unavailable", f"{name}.check_integrity did not answer with an IntegrityReport")
    if rep.ok is not True:
        return rep if rep.ok is False else IntegrityReport(False, "invalid", f"{name}.check_integrity gave no clear verdict")
    if rep.truncation_detectable is not True:
        return IntegrityReport(False, "unavailable", f"{name} was opened without a tail anchor, so records cut off the end of the log "
                                                     "cannot be detected", rep.count, rep.anchored, False)
    return rep


def require_integrity(store, mission_id: "str | None", action: str, *, error: "type[Exception]" = LogUnverifiedError) -> IntegrityReport:
    """Raise ``error`` unless ``prove_integrity`` succeeds. Call it BEFORE anything is written or sent."""
    rep = prove_integrity(store, mission_id)
    if not rep.ok:
        refusal = error(f"{mission_id or 'event log'}: {action} refused: the event log failed its integrity check "
                        f"({rep.status}): {rep.reason}")
        refusal.status = rep.status
        raise refusal
    return rep


def anchor_key_from_env(env=None) -> "bytes | None":
    raw = (os.environ if env is None else env).get(ENV_ANCHOR_KEY, "")
    return raw.encode("utf-8") if raw else None


def chain_step(head: str, entry_hash: str) -> str:
    """The running head over a sequence of entries: sha256(head | entry_hash)."""
    return "sha256:" + hashlib.sha256((head + "|" + entry_hash).encode("ascii", "replace")).hexdigest()


def _canonical(record: dict) -> bytes:
    return json.dumps({k: v for k, v in record.items() if k != "mac"}, sort_keys=True, separators=(",", ":")).encode("utf-8")


def mac_of(key: bytes, record: dict) -> str:
    return hmac.new(key, _canonical(record), hashlib.sha256).hexdigest()


class AnchorFile:
    """One small JSON record, replaced atomically (temp file, optional fsync, rename, optional directory fsync).

    ``read()`` returns None when no anchor exists yet, the record when it is intact, and raises ``IntegrityError`` when the file
    exists but is unreadable, not an anchor, or fails its MAC (a configured key requires a valid MAC)."""

    def __init__(self, path: str, key: "bytes | None" = None) -> None:
        self.path = os.fspath(path)
        self.key = key

    def read(self) -> "dict | None":
        if not os.path.exists(self.path):
            return None
        try:
            # a concurrent writer replaces this file atomically (`write()` -> `_files.replace_file`); on Windows that
            # atomic rename can make a lock-free reader's own open() meet a transient sharing violation for about a
            # moment, which `read_regular` already retries for (built for exactly this race) instead of raw open()
            rec = json.loads(_files.read_regular(self.path).decode("utf-8"))
        except (OSError, ValueError) as e:
            raise IntegrityError(f"anchor {self.path!r} is unreadable: {e}") from None
        if (not isinstance(rec, dict) or rec.get("version") != ANCHOR_VERSION or not isinstance(rec.get("count"), int)
                or isinstance(rec.get("count"), bool) or rec["count"] < 0 or not isinstance(rec.get("head"), str)):
            raise IntegrityError(f"anchor {self.path!r} is not a valid anchor record")
        if self.key is not None:
            mac = rec.get("mac")
            if not isinstance(mac, str) or not hmac.compare_digest(mac, mac_of(self.key, rec)):
                raise IntegrityError(f"anchor {self.path!r} fails its MAC (or was written without the configured key)")
        return rec

    def write(self, record: dict, *, fsync: bool) -> None:
        rec = {"version": ANCHOR_VERSION, **record}
        if self.key is not None:
            rec["mac"] = mac_of(self.key, rec)
        data = (json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        d = os.path.dirname(self.path) or "."
        fd, tmp = _files.create_private_temp(d, os.path.basename(self.path) + ".", ".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                if fsync:
                    os.fsync(f.fileno())
            _files.replace_file(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if fsync:
            _files.fsync_dir(d)
