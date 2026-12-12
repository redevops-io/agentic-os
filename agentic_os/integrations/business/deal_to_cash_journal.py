"""Durable execution state of deal-to-cash write-backs: what was planned, what was sent, what came back, what the read-back showed.

The executor used to keep "have I done this key?" in process memory (``InMemoryIdempotencyStore``), plus an optional file of
``key -> reference`` written ONLY after a verified read-back. That leaves the dangerous case unrecorded: a write that was SENT and whose
result was never confirmed (a timeout, a 5xx, a killed process). After a restart nothing remembered it, so the same approved proposal
could be sent a second time.

This journal reuses the kernel's own durable log (``agentic_os.mission.store.EventStore``: append-only JSONL, hash-chained, fsync'd per
append, flock'd across processes, with a tail anchor), the same infrastructure the governed MCP bridge's ``McpJournal`` uses and with the
same ordering rule. It does not add an orchestration layer; it is a fold over events, one stream per idempotency key::

    d2c.write.planned   (a claim on the key: before anything is sent; a competing claim loses)
    d2c.write.sent      (written and flushed BEFORE the request leaves)
    d2c.write.outcome   (returned with a reference / failed definitely / UNCERTAIN: no usable answer)
    d2c.write.readback  (the independent GET: verified / held / refuted / absent)
    d2c.write.resolved  (a named person settled an open call with evidence)

What a restart may conclude:

* ``planned`` only: provably nothing was sent. A new attempt may claim the key.
* ``sent`` with no ``outcome`` (the process ended mid-call), or an ``outcome`` of ``uncertain``: the write MAY exist. It is never sent
  again on that suspicion. It is looked up (read-back) and settled, or refused until a person resolves it with evidence.
* ``verified``: replay. The recorded outcome is returned (after a fresh read-back); nothing is sent.

Only ids, digests, states and verdicts are stored. No field values, names, amounts or tokens.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

PREFIX = "d2c.write."
PLANNED, SENT, RETURNED, UNCERTAIN, VERIFIED, HELD, REFUTED, FAILED, NOT_EXECUTED = (
    "planned", "sent", "returned", "uncertain", "verified", "held", "refuted", "failed", "not_executed")
#: states in which an effect may exist and nobody has established whether it does, or whether it is as intended: never re-sent
OPEN_STATES = frozenset({SENT, RETURNED, UNCERTAIN, HELD, REFUTED})
#: states a new attempt may follow (nothing sent, a definite failure, or an absence a read-back established)
RETRYABLE_STATES = frozenset({PLANNED, FAILED, NOT_EXECUTED})
#: a claim that was never followed by `sent` stops blocking others after this long (the claimant crashed before sending)
CLAIM_TTL_S = 120.0


def stream_of(key: str) -> str:
    return f"d2c-write:{key}"


class JournalError(RuntimeError):
    """The journal could not record a step. The caller must not send."""


@dataclass
class WriteRecord:
    key: str
    attempt: str = ""
    proposal_id: str = ""
    capability: str = ""
    provider: str = ""
    kind: str = ""
    deal_ref: str = ""
    content_digest: str = ""
    approver: str = ""
    decision_id: str = ""
    state: str = PLANNED
    provider_ref: str = ""
    reason: str = ""
    planned_at: float = 0.0
    sent_at: float = 0.0
    attempts: int = 1
    contended: int = 0                       # claims by other attempts that were refused while this one was open
    resolved_by: str = ""
    principal: str = ""                      # the person the write was made for (ids only); "" for a write made before authorization modes existed
    mode: str = ""                           # HubSpot authorization mode ("USER_LEVEL_OAUTH" ...)
    agent: str = ""                          # the agent acting for the person, if any
    history: List[str] = field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.state in OPEN_STATES

    def summary(self) -> dict:
        return {"key": self.key, "capability": self.capability, "state": self.state, "provider_ref": self.provider_ref,
                "reason": self.reason, "attempts": self.attempts, "approver": self.approver, "decision_id": self.decision_id,
                "content_digest": self.content_digest, "sent_at": self.sent_at or None, "resolved_by": self.resolved_by or None,
                "principal": self.principal, "mode": self.mode, "agent": self.agent}


class DealToCashJournal:
    """``store`` is an ``EventStoreProtocol``. ``DealToCashJournal.at(path)`` is the durable form; ``memory()`` is for tests and for an
    executor that was not given a path (it then protects one process only, as before, but still never re-sends an UNCERTAIN write)."""

    def __init__(self, store: Any, *, clock=time.time) -> None:
        self._store = store
        self._clock = clock
        self._lock = threading.RLock()
        self._recs: Dict[str, WriteRecord] = {}
        self._rebuild()

    @classmethod
    def memory(cls, **kw: Any) -> "DealToCashJournal":
        from agentic_os.mission.store import MemoryEventStore  # noqa: PLC0415
        return cls(MemoryEventStore(), **kw)

    @classmethod
    def at(cls, path: str, **kw: Any) -> "DealToCashJournal":
        from agentic_os.mission.store import EventStore  # noqa: PLC0415
        return cls(EventStore(path), **kw)

    # ── folding ────────────────────────────────────────────────────────────────
    def _rebuild(self) -> None:
        self._recs = {}
        for ev in self._store.all():
            if str(ev.type).startswith(PREFIX):
                self._apply(ev.type[len(PREFIX):], ev.payload)

    def _sync(self) -> None:
        refresh = getattr(self._store, "refresh", None)
        if callable(refresh):
            refresh()                                  # events another process appended since we looked
        self._rebuild()

    def _apply(self, kind: str, p: Mapping[str, Any]) -> None:
        key = p.get("key", "")
        rec = self._recs.get(key)
        if kind == "planned":
            if rec is not None and rec.attempt != p["attempt"]:
                blocking = rec.state in OPEN_STATES or (rec.state == PLANNED and p.get("at", 0.0) - rec.planned_at < CLAIM_TTL_S)
                if blocking:
                    rec.contended += 1                 # a competing claim while the earlier attempt is open: it loses
                    return
            n = (rec.attempts + 1) if rec is not None else 1
            self._recs[key] = WriteRecord(
                key=key, attempt=p["attempt"], proposal_id=p.get("proposal_id", ""), capability=p.get("capability", ""), provider=p.get("provider", ""),
                kind=p.get("kind", ""), deal_ref=p.get("deal_ref", ""), content_digest=p.get("content_digest", ""), approver=p.get("approver", ""),
                decision_id=p.get("decision_id", ""), planned_at=p.get("at", 0.0), attempts=n, principal=p.get("principal", ""), mode=p.get("mode", ""),
                agent=p.get("agent", ""), history=[PLANNED])
            return
        if rec is None or (kind in ("sent", "outcome", "readback", "abandoned") and p.get("attempt") != rec.attempt):
            return                                     # an event of an attempt this log did not accept: ignored, never invented
        if kind == "sent":
            rec.state, rec.sent_at = SENT, p.get("at", 0.0)
        elif kind == "outcome":
            o = p["outcome"]
            rec.reason = str(p.get("reason", ""))
            if o == "returned":
                rec.state, rec.provider_ref = RETURNED, str(p.get("provider_ref", ""))
            elif o == "failed":
                rec.state = FAILED
            elif o == "uncertain":
                rec.state = UNCERTAIN
        elif kind == "readback":
            status = p["status"]
            if p.get("provider_ref"):
                rec.provider_ref = str(p["provider_ref"])
            if status == "verified":
                rec.state = VERIFIED
            elif status == "refuted":
                rec.state, rec.reason = REFUTED, str(p.get("detail", rec.reason))
            elif status == "held":
                rec.state = HELD
            elif status == "absent" and p.get("authoritative"):
                rec.state, rec.reason = NOT_EXECUTED, "confirmed not executed (authoritative read-back)"
            elif rec.state in (SENT, UNCERTAIN):
                rec.state = UNCERTAIN
        elif kind == "abandoned":
            if rec.state == PLANNED:
                rec.state, rec.reason = FAILED, str(p.get("reason", ""))
        elif kind == "resolved":
            rec.state = VERIFIED if p["executed"] else NOT_EXECUTED
            rec.reason, rec.resolved_by = str(p.get("reason", "")), str(p.get("actor", ""))
            if p.get("provider_ref"):
                rec.provider_ref = str(p["provider_ref"])
        rec.history.append(rec.state)

    def _append(self, kind: str, payload: dict) -> None:
        with self._lock:
            try:
                self._store.append(PREFIX + kind, stream_of(payload["key"]), payload)
            except Exception as e:  # noqa: BLE001 - the caller must not send when the step could not be recorded
                raise JournalError(f"the execution journal could not record '{kind}': {e.__class__.__name__}") from None
            self._sync()

    # ── writing ───────────────────────────────────────────────────────────────
    def claim(self, key: str, *, proposal_id: str, capability: str, provider: str, kind: str, deal_ref: str, content_digest: str,
              approver: str, decision_id: str, principal: str = "", mode: str = "", agent: str = "") -> Optional[str]:
        """Plan an attempt. Returns its attempt id, or ``None`` when another attempt holds the key (open, or claimed a moment ago)."""
        attempt = uuid.uuid4().hex[:16]
        self._append("planned", {"key": key, "attempt": attempt, "proposal_id": proposal_id, "capability": capability, "provider": provider,
                                 "kind": kind, "deal_ref": deal_ref, "content_digest": content_digest, "approver": approver,
                                 "decision_id": decision_id, "principal": principal, "mode": mode, "agent": agent, "at": self._clock()})
        with self._lock:
            rec = self._recs.get(key)
            return attempt if rec is not None and rec.attempt == attempt else None

    def sent(self, key: str, attempt: str) -> None:
        self._append("sent", {"key": key, "attempt": attempt, "at": self._clock()})

    def outcome(self, key: str, attempt: str, outcome: str, *, provider_ref: str = "", reason: str = "") -> None:
        self._append("outcome", {"key": key, "attempt": attempt, "outcome": outcome, "provider_ref": provider_ref, "reason": reason[:300],
                                 "at": self._clock()})

    def readback(self, key: str, attempt: str, *, status: str, provider_ref: str = "", authoritative: bool = False, detail: str = "",
                 recovery: bool = False) -> None:
        self._append("readback", {"key": key, "attempt": attempt, "status": status, "provider_ref": provider_ref, "authoritative": authoritative,
                                  "detail": detail[:300], "recovery": recovery, "at": self._clock()})

    def abandon(self, key: str, attempt: str, reason: str) -> None:
        self._append("abandoned", {"key": key, "attempt": attempt, "reason": reason[:300], "at": self._clock()})

    def resolve(self, key: str, *, executed: bool, evidence: Mapping[str, Any], actor: str, reason: str, provider_ref: str = "") -> None:
        """A NAMED person settles an open call with evidence (e.g. they looked in HubSpot). ``executed`` False frees the key for a new attempt."""
        if not str(actor).strip() or not str(reason).strip() or not evidence:
            raise ValueError("resolving an open write needs a named person, a reason and evidence")
        self._append("resolved", {"key": key, "executed": bool(executed), "evidence": dict(evidence), "actor": str(actor).strip(),
                                  "reason": str(reason).strip()[:500], "provider_ref": provider_ref, "at": self._clock()})

    # ── reading ───────────────────────────────────────────────────────────────
    def get(self, key: str) -> Optional[WriteRecord]:
        with self._lock:
            self._sync()
            return self._recs.get(key)

    def open_writes(self) -> List[WriteRecord]:
        with self._lock:
            self._sync()
            return [r for r in self._recs.values() if r.is_open]

    def events(self) -> list:
        return [e for e in self._store.all() if str(e.type).startswith(PREFIX)]

    def verify_chain(self) -> bool:
        report = self._store.verify()
        return bool(getattr(report, "ok", report))
