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
* refused: a file log that holds records and has no anchor (it opens for reading, proves nothing and takes no write: an anchor is
  never made over a log as it stands, and only ``agentic-os ledger adopt-checkpoint`` or ``reanchor()`` accept such a log, on purpose).
  A NEW log gets an empty anchor before its first record, so a crash or a full disk at any step leaves a log that opens;
* not detected: a writer who can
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
import tempfile
import uuid
from dataclasses import dataclass

from .._platform import files as _files, locks as _locks

ENV_ANCHOR_KEY = "AGENTIC_OS_ANCHOR_KEY"
ANCHOR_VERSION = 1
GENESIS = "sha256:genesis"


class IntegrityError(RuntimeError):
    """A durable record failed an integrity check. Callers fail closed."""


class LogIntegrityError(IntegrityError):
    """The event log is shorter than, or disagrees with, its anchor, or the anchor itself is invalid."""


class AdoptionIncomplete(LogIntegrityError):
    """The adoption record is in the log but the checkpoint could not be written. Running the command again writes the checkpoint and
    appends nothing."""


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
    notice. Everything else is a report with ``ok`` False and a readable reason; nothing is skipped and nothing raises.

    The proof is ALWAYS about the whole log, whatever ``mission_id`` says: a record's mission id is part of what its hash covers, so a
    check of one mission's records alone passes after the id of that mission's trailing records was changed. ``mission_id`` only
    names what the caller is about to do."""
    name = type(store).__name__
    try:
        check = getattr(store, "check_integrity", None)
        if not callable(check):
            why = getattr(store, "INTEGRITY_UNAVAILABLE", "") or ("it has no check_integrity (a wrapper around an event store must "
                                                                   "forward the wrapped store's check_integrity)")
            return IntegrityReport(False, "unavailable", f"{name} cannot prove the log's integrity: {why}")
        rep = check(None)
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


def seal_anchor(record: dict, key: "bytes | None") -> str:
    """An anchor record as it is stored, in a file or a database row (with its MAC when there is a key)."""
    rec = {"version": ANCHOR_VERSION, **record}
    if key is not None:
        rec["mac"] = mac_of(key, rec)
    return json.dumps(rec, sort_keys=True, separators=(",", ":"))


def parse_anchor(text: str, key: "bytes | None", name: str) -> dict:
    """The reverse of ``seal_anchor``; raises ``IntegrityError`` for anything that is not an intact anchor record."""
    try:
        rec = json.loads(text)
    except ValueError as e:
        raise IntegrityError(f"anchor {name} is unreadable: {e}") from None
    if (not isinstance(rec, dict) or rec.get("version") != ANCHOR_VERSION or not isinstance(rec.get("count"), int)
            or isinstance(rec.get("count"), bool) or rec["count"] < 0 or not isinstance(rec.get("head"), str)):
        raise IntegrityError(f"anchor {name} is not a valid anchor record")
    if key is not None:
        mac = rec.get("mac")
        if not isinstance(mac, str) or not hmac.compare_digest(mac, mac_of(key, rec)):
            raise IntegrityError(f"anchor {name} fails its MAC (or was written without the configured key)")
    return rec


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
            text = _files.read_regular(self.path).decode("utf-8")
        except (OSError, ValueError) as e:
            raise IntegrityError(f"anchor {self.path!r} is unreadable: {e}") from None
        return parse_anchor(text, self.key, repr(self.path))

    def prepare(self, record: dict, *, fsync: bool) -> str:
        """Write the record to a private temporary file beside the anchor and return its path; nothing is replaced yet. Raises (and leaves
        no file behind) when that cannot be done: an operation that must not half-happen prepares first, writes, then commits."""
        data = (seal_anchor(record, self.key) + "\n").encode("utf-8")
        d = os.path.dirname(self.path) or "."
        fd, tmp = _files.create_private_temp(d, os.path.basename(self.path) + ".", ".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                if fsync:
                    os.fsync(f.fileno())
        except BaseException:
            self.discard(tmp)
            raise
        return tmp

    def commit(self, tmp: str, *, fsync: bool) -> None:
        """Make a prepared record the anchor (atomic replace)."""
        try:
            _files.replace_file(tmp, self.path)
        except BaseException:
            self.discard(tmp)
            raise
        if fsync:
            _files.fsync_dir(os.path.dirname(self.path) or ".")

    @staticmethod
    def discard(tmp: str) -> None:
        try:
            os.unlink(tmp)
        except OSError:
            pass

    def write(self, record: dict, *, fsync: bool) -> None:
        self.commit(self.prepare(record, fsync=fsync), fsync=fsync)


def adoption_command(log_path: str) -> str:
    """The command that gives THIS log its first checkpoint. The approval ledger (``events.jsonl`` beside ``requests.sqlite``) is adopted
    with ``--writes-dir``, which also compares it with the request list; every other log with ``--log``."""
    from ..approval_stores import approval_ledger_folder  # noqa: PLC0415
    folder = approval_ledger_folder(log_path)
    if folder:
        return (f"agentic-os ledger adopt-checkpoint --writes-dir {folder} (the desktop app: redevops-sidecar records adopt-checkpoint). "
                "Do not use --log for this file")
    return f"agentic-os ledger adopt-checkpoint --log {os.path.abspath(log_path)}"


# ── is a service using this log? ─────────────────────────────────────────────────────────────────────────────
# A process that must be stopped before an operator touches a log leaves a marker for it: a file, in the user's temporary folder, that the
# process locks for as long as it lives. A lock the system drops when the process ends cannot go stale and a recycled process number cannot
# fake it. A service on ANOTHER host or under another temporary folder is not seen.
def _presence_dir() -> str:
    return os.path.join(tempfile.gettempdir(), "agentic-os-presence")


def _presence_key(log_path: str) -> str:
    return hashlib.sha256(os.path.realpath(log_path).encode("utf-8")).hexdigest()[:32]


class Presence:
    """Held by a process while it uses ``log_path`` (``release()`` ends it; so does the process)."""

    def __init__(self, log_path: str) -> None:
        d = _presence_dir()
        os.makedirs(d, mode=0o700, exist_ok=True)
        self.path = os.path.join(d, f"{_presence_key(log_path)}.{os.getpid()}.{uuid.uuid4().hex[:8]}")
        self._fh = open(self.path, "wb")
        try:
            _locks.acquire(self._fh, timeout=0)
        except BaseException:
            self._fh.close()
            raise

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            _locks.release(fh)
        except Exception:  # noqa: BLE001
            pass
        fh.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


def running_services(log_path: str) -> int:
    """How many live processes announced that they use ``log_path`` (markers of ended processes are removed)."""
    d, key, live = _presence_dir(), _presence_key(log_path), 0
    try:
        names = [n for n in os.listdir(d) if n.startswith(key + ".")]
    except OSError:
        return 0
    for name in names:
        path = os.path.join(d, name)
        try:
            with open(path, "r+b") as fh:
                try:
                    _locks.acquire(fh, timeout=0)
                except _locks.LockTimeout:
                    live += 1
                    continue
                _locks.release(fh)
            os.unlink(path)                                     # nobody holds it: its process ended
        except OSError:
            continue
    return live
