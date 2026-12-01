"""A durable webhook inbox: :class:`~agentic_os.integration.events.EventInbox` backed by SQLite.

What it adds to the in-memory ``EventInbox`` (which it extends: same ``ingest`` shape, ``normalize``, ``events``, ``count``):

* **Accept = one transaction.** The raw event (the exact bytes, their SHA-256, allow-listed non-secret headers) and the
  dedup key ``(provider, event_id)`` are written in the same transaction; the caller answers 2xx only after that commit
  returned. A delivery that cannot be recorded is not acknowledged, so the provider retries it.
* **Fail closed.** No configured secret, an oversized body, a bad signature, a malformed identity: refused, and a refused
  delivery leaves no row. (The parent class skips verification when no secret is configured; this one does not.)
* **Crash recovery.** An event is ``pending`` from the commit. A restart finds it and processes it once. An event that was
  being processed when the process died is ``processing`` with a lease; when the lease runs out it is claimed again.
* **Safe concurrency.** ``claim`` is one ``BEGIN IMMEDIATE`` transaction, so two workers (threads or processes) never
  hold the same event at once. Completion is fenced by an attempt token: a worker whose lease was taken over cannot
  mark the event done or failed.
* **DLQ.** A handler that raises is retried with exponential backoff; at ``max_attempts`` (a crash that burns a lease
  counts as an attempt) the event becomes ``dead``, stays readable, and goes back to ``pending`` only through an explicit
  :meth:`requeue`.
* **Replay window.** Dedup keys are kept for ``replay_window_s`` after receipt (``prune`` never removes a younger row), so
  a provider that retries for days (Meta: up to seven days) is deduplicated for as long as it retries.

What it does not claim: "processed exactly once" in the sense of a handler's side effects. A handler can run more than
once if its worker dies after the effect and before ``complete``; its effects must carry an idempotency key (the
:class:`~agentic_os.integration.outbox.EffectOutbox` does, keyed from the event identity), so the second run is a no-op.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import warnings
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional

from .events import EventInbox, EventRejected, RawEvent
from .webhook_verifiers import ProviderSpec, canonical_provider, provider_spec

DEFAULT_REPLAY_WINDOW_S = 7 * 86400.0
DEFAULT_MAX_ATTEMPTS = 6
DEFAULT_LEASE_S = 60.0
BACKOFF_BASE_S = 5.0
BACKOFF_CAP_S = 3600.0
STATES = ("pending", "processing", "done", "dead")
_SAFE_HEADERS = ("content-type", "user-agent", "x-request-id", "x-forwarded-for")
_SAFE_SUFFIXES = ("timestamp", "delivery", "event", "id")
_SECRET_MARKERS = ("signature", "secret", "token", "authorization", "cookie", "key")


class Rejected(EventRejected):
    """A delivery refused before it was stored. ``status`` is the HTTP status the receiving route answers with."""

    def __init__(self, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.status = status


class LeaseLost(RuntimeError):
    """The worker no longer holds this event: its lease expired and another claim took it over."""


@dataclass(frozen=True)
class AcceptResult:
    status: str                     # "accepted" | "duplicate"
    seq: int
    event: Optional[RawEvent] = None


@dataclass(frozen=True)
class ClaimedEvent:
    seq: int
    token: int                      # the attempt number this claim holds; completion is fenced on it
    event: RawEvent
    attempts: int


def _safe_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in headers.items():
        lk = str(k).lower()
        if any(m in lk for m in _SECRET_MARKERS):
            continue
        if lk in _SAFE_HEADERS or lk.endswith(_SAFE_SUFFIXES):
            out[lk] = str(v)[:256]
    return out


_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  provider TEXT NOT NULL, event_id TEXT NOT NULL, event_type TEXT NOT NULL,
  received_at REAL NOT NULL, body BLOB NOT NULL, body_sha256 TEXT NOT NULL, headers TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','processing','done','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL DEFAULT 0,
  lease_until REAL, worker TEXT, last_error TEXT NOT NULL DEFAULT '', processed_at REAL,
  UNIQUE(provider, event_id));
CREATE INDEX IF NOT EXISTS inbox_events_state ON inbox_events(state, seq);
"""


class DurableEventInbox(EventInbox):
    def __init__(self, path: str, *, secrets: Optional[Mapping[str, str]] = None,
                 clock: Callable[[], float] = time.time, replay_window_s: float = DEFAULT_REPLAY_WINDOW_S,
                 max_attempts: int = DEFAULT_MAX_ATTEMPTS, lease_s: float = DEFAULT_LEASE_S) -> None:
        if not path or path == ":memory:":
            raise ValueError("a durable inbox needs a file path")
        super().__init__(secrets=dict(secrets or {}))
        self.path, self.clock = path, clock
        self.replay_window_s, self.max_attempts, self.lease_s = replay_window_s, max_attempts, lease_s
        self._tl = threading.local()
        d = os.path.dirname(os.path.abspath(path))
        existed = os.path.isdir(d)
        os.makedirs(d, mode=0o700, exist_ok=True)
        if existed and os.stat(d).st_mode & 0o077:
            warnings.warn(f"webhook inbox directory {d} is accessible to other users (it holds raw event bodies)", RuntimeWarning)
        old = os.umask(0o077)                           # new db/-wal/-shm files are created 0600
        try:
            self._conn().executescript(_SCHEMA)
        finally:
            os.umask(old)
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(path + suffix, 0o600)
            except OSError:
                pass

    # ── connections: one per thread, explicit transactions ───────────────────────────────────────────
    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._tl, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")        # a commit that returned survives a power cut
            c.row_factory = sqlite3.Row
            self._tl.c = c
        return c

    class _Tx:
        def __init__(self, c: sqlite3.Connection) -> None:
            self.c = c

        def __enter__(self) -> sqlite3.Connection:
            self.c.execute("BEGIN IMMEDIATE")
            return self.c

        def __exit__(self, et, ev, tb) -> bool:
            self.c.execute("COMMIT" if et is None else "ROLLBACK")
            return False

    def _tx(self) -> "DurableEventInbox._Tx":
        return DurableEventInbox._Tx(self._conn())

    def close(self) -> None:
        c = getattr(self._tl, "c", None)
        if c is not None:
            c.close()
            self._tl.c = None

    # ── accept ───────────────────────────────────────────────────────────────────────────────────────
    def secret_for(self, provider: str) -> str:
        p = provider.lower()
        return str(self._secrets.get(p) or self._secrets.get(canonical_provider(p)) or "")

    def accept(self, provider: str, body: bytes, headers: Mapping[str, str], *, spec: Optional[ProviderSpec] = None) -> AcceptResult:
        """Verify the raw bytes, then record them with their dedup key in one transaction. Raises :class:`EventRejected` (nothing stored)
        for an unknown provider, a missing secret, an oversized body, a bad signature or a stale timestamp."""
        spec = spec or provider_spec(provider)
        if spec is None:
            raise Rejected(f"{provider}: unknown provider", 404)
        if len(body) > spec.max_body:
            raise Rejected(f"{provider}: body too large", 413)                  # before any MAC work
        secret = self.secret_for(provider)
        if not secret:
            raise Rejected(f"{provider}: not configured", 503)                  # fail closed: no secret, nothing is accepted
        hdrs = {str(k).lower(): str(v) for k, v in dict(headers).items()}
        now = self.clock()
        v = spec.verify(secret, body, hdrs, now)
        if not v.ok:
            raise Rejected(f"{provider}: {v.reason or 'invalid signature'}", 401)
        event_id, event_type = spec.identify(body, hdrs)                        # parsing starts only now
        return self._record(provider.lower(), event_type, event_id, body, hdrs, now)

    def ingest(self, provider: str, event_type: str, event_id: str, body: bytes,
               *, headers: Optional[dict] = None, signature_header: str = "x-signature") -> Optional[RawEvent]:
        """The parent's call shape, durable and fail-closed: the generic HMAC-SHA256 check over ``signature_header`` is mandatory.
        Returns the stored ``RawEvent`` or ``None`` for a duplicate."""
        hdrs = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}
        secret = self.secret_for(provider)
        if not secret:
            raise Rejected(f"{provider}: no secret configured", 503)
        if len(body) > 256 * 1024:
            raise Rejected(f"{provider}: body too large", 413)
        from .events import verify_hmac
        if not verify_hmac(secret, body, hdrs.get(signature_header.lower(), "")):
            raise Rejected(f"{provider}: invalid signature", 401)
        r = self._record(provider.lower(), event_type, event_id, body, hdrs, self.clock())
        return r.event if r.status == "accepted" else None

    def _record(self, provider: str, event_type: str, event_id: str, body: bytes, headers: Mapping[str, str], now: float) -> AcceptResult:
        if not (0 < len(event_id) <= 200) or not (0 < len(event_type) <= 100):
            raise Rejected(f"{provider}: malformed event identity", 400)
        digest = hashlib.sha256(body).hexdigest()
        hdr_json = json.dumps(_safe_headers(headers), sort_keys=True)
        with self._tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO inbox_events(provider,event_id,event_type,received_at,body,body_sha256,headers) "
                            "VALUES(?,?,?,?,?,?,?)", (provider, event_id, event_type, now, bytes(body), digest, hdr_json))
            if cur.rowcount == 1:
                seq = int(c.execute("SELECT last_insert_rowid()").fetchone()[0])
                fresh = True
            else:
                seq = int(c.execute("SELECT seq FROM inbox_events WHERE provider=? AND event_id=?", (provider, event_id)).fetchone()[0])
                fresh = False
        # the transaction has committed: only now is it safe for the caller to acknowledge
        if not fresh:
            return AcceptResult("duplicate", seq)
        return AcceptResult("accepted", seq, RawEvent(provider=provider, event_type=event_type, event_id=event_id, body=bytes(body),
                                                      received_at=_iso(now), headers=json.loads(hdr_json)))

    # ── process ──────────────────────────────────────────────────────────────────────────────────────
    def claim(self, worker: str, *, lease_s: Optional[float] = None) -> Optional[ClaimedEvent]:
        """Take the oldest event that is due (``pending``, or ``processing`` with an expired lease). Exclusive across threads and processes."""
        lease = self.lease_s if lease_s is None else lease_s
        while True:
            now = self.clock()
            with self._tx() as c:
                row = c.execute("SELECT * FROM inbox_events WHERE (state='pending' AND not_before<=?) OR (state='processing' AND lease_until<=?) "
                                "ORDER BY seq LIMIT 1", (now, now)).fetchone()
                if row is None:
                    return None
                attempts = int(row["attempts"]) + 1
                if attempts > self.max_attempts:        # a poison event that keeps killing its worker ends in the DLQ
                    c.execute("UPDATE inbox_events SET state='dead', lease_until=NULL, worker=NULL, "
                              "last_error=? WHERE seq=?", ("gave up: " + (row["last_error"] or "lease expired repeatedly")[:200], row["seq"]))
                    continue
                c.execute("UPDATE inbox_events SET state='processing', attempts=?, lease_until=?, worker=? WHERE seq=?",
                          (attempts, now + lease, worker, row["seq"]))
            return ClaimedEvent(int(row["seq"]), attempts, RawEvent(
                provider=row["provider"], event_type=row["event_type"], event_id=row["event_id"], body=bytes(row["body"]),
                received_at=_iso(row["received_at"]), headers=json.loads(row["headers"])), attempts)

    def complete(self, claim: ClaimedEvent) -> None:
        with self._tx() as c:
            cur = c.execute("UPDATE inbox_events SET state='done', processed_at=?, lease_until=NULL, worker=NULL, last_error='' "
                            "WHERE seq=? AND state='processing' AND attempts=?", (self.clock(), claim.seq, claim.token))
            if cur.rowcount != 1:
                raise LeaseLost(f"event {claim.seq}: the lease was taken over")

    def fail(self, claim: ClaimedEvent, error: str) -> str:
        """Record a failed attempt. Returns the new state: ``pending`` (retry after backoff) or ``dead``."""
        now = self.clock()
        with self._tx() as c:
            row = c.execute("SELECT attempts, state FROM inbox_events WHERE seq=?", (claim.seq,)).fetchone()
            if row is None or row["state"] != "processing" or int(row["attempts"]) != claim.token:
                raise LeaseLost(f"event {claim.seq}: the lease was taken over")
            if claim.token >= self.max_attempts:
                state, nb = "dead", 0.0
            else:
                state, nb = "pending", now + min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (claim.token - 1))
            c.execute("UPDATE inbox_events SET state=?, not_before=?, lease_until=NULL, worker=NULL, last_error=? WHERE seq=?",
                      (state, nb, str(error)[:200], claim.seq))
        return state

    def process(self, handler: Callable[[ClaimedEvent], None], worker: str, *, limit: int = 100) -> Dict[str, int]:
        """Claim and handle due events until none is due or ``limit`` is reached."""
        stats = {"done": 0, "failed": 0, "dead": 0, "lost": 0}
        for _ in range(limit):
            claim = self.claim(worker)
            if claim is None:
                break
            try:
                handler(claim)
            except Exception as e:  # noqa: BLE001 - a handler failure is an event outcome, not a crash
                try:
                    stats["dead" if self.fail(claim, f"{type(e).__name__}: {e}") == "dead" else "failed"] += 1
                except LeaseLost:
                    stats["lost"] += 1
                continue
            try:
                self.complete(claim)
                stats["done"] += 1
            except LeaseLost:
                stats["lost"] += 1
        return stats

    # ── DLQ and maintenance ──────────────────────────────────────────────────────────────────────────
    def dlq(self) -> List[dict]:
        with self._tx() as c:
            rows = c.execute("SELECT seq, provider, event_id, event_type, received_at, attempts, last_error FROM inbox_events "
                             "WHERE state='dead' ORDER BY seq").fetchall()
        return [dict(r) for r in rows]

    def requeue(self, seq: int) -> bool:
        """Explicit replay of a dead event: back to ``pending`` with a fresh attempt budget."""
        with self._tx() as c:
            cur = c.execute("UPDATE inbox_events SET state='pending', attempts=0, not_before=0, last_error='' WHERE seq=? AND state='dead'", (seq,))
            return cur.rowcount == 1

    def counts(self) -> Dict[str, int]:
        with self._tx() as c:
            rows = c.execute("SELECT state, COUNT(*) AS n FROM inbox_events GROUP BY state").fetchall()
        out = {s: 0 for s in STATES}
        out.update({r["state"]: int(r["n"]) for r in rows})
        return out

    def prune(self) -> int:
        """Drop finished events whose dedup key is older than the replay window. Pending, processing and dead rows are never pruned."""
        with self._tx() as c:
            return int(c.execute("DELETE FROM inbox_events WHERE state='done' AND received_at<?",
                                 (self.clock() - self.replay_window_s,)).rowcount)

    def evidence(self, provider: str, event_id: str) -> Optional[dict]:
        """The stored raw evidence for one event: digest, size, headers, state. ``intact`` re-hashes the stored bytes."""
        with self._tx() as c:
            r = c.execute("SELECT * FROM inbox_events WHERE provider=? AND event_id=?", (provider.lower(), event_id)).fetchone()
        if r is None:
            return None
        body = bytes(r["body"])
        return {"seq": r["seq"], "state": r["state"], "attempts": r["attempts"], "event_type": r["event_type"],
                "received_at": r["received_at"], "body_sha256": r["body_sha256"], "size": len(body), "body": body,
                "headers": json.loads(r["headers"]), "intact": hashlib.sha256(body).hexdigest() == r["body_sha256"]}

    # ── the parent's read surface ────────────────────────────────────────────────────────────────────
    @property
    def events(self) -> List[RawEvent]:
        with self._tx() as c:
            rows = c.execute("SELECT * FROM inbox_events ORDER BY seq").fetchall()
        return [RawEvent(provider=r["provider"], event_type=r["event_type"], event_id=r["event_id"], body=bytes(r["body"]),
                         received_at=_iso(r["received_at"]), headers=json.loads(r["headers"])) for r in rows]

    def count(self, provider: str = "") -> int:
        with self._tx() as c:
            if provider:
                return int(c.execute("SELECT COUNT(*) FROM inbox_events WHERE provider=?", (provider.lower(),)).fetchone()[0])
            return int(c.execute("SELECT COUNT(*) FROM inbox_events").fetchone()[0])


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
