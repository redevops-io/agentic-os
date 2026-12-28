"""Durable execution state of governed MCP calls, and the receipts.

State is an append-only, hash-chained event log: the kernel's own ``EventStore`` (a JSONL file, fsync'd per append) or any
``EventStoreProtocol``. It can be the SAME store the gateway's audit sink writes to, so one verifiable chain holds both the gateway's
decisions and the execution of each call. Each call is a stream ``mcp-call:<call_id>``.

The order that makes recovery safe::

    mcp.call.planned   (before anything is sent)
    mcp.call.sent      (written and flushed BEFORE the request leaves)
    mcp.call.outcome   (what came back, or that nothing did)
    mcp.call.readback  (the independent observation)
    mcp.call.receipt   (the settled record)

A process that ends between ``planned`` and ``sent`` provably sent nothing. A process that ends after ``sent`` and before ``outcome`` may
have caused the effect: on restart that call is UNCERTAIN. It is never sent again by this package; it is looked up (read-back) or resolved
by a named person with evidence.
"""
from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional

PREFIX = "mcp.call."
PLANNED, SENT, UNCERTAIN, VERIFIED, UNVERIFIED, REFUTED, FAILED, COMPLETED = (
    "planned", "sent", "uncertain", "verified", "unverified", "refuted", "failed", "completed")
#: states in which an effect may exist and nobody has established whether it does: an identical call is not sent while one is open
OPEN_STATES = frozenset({SENT, UNCERTAIN, UNVERIFIED, REFUTED})
#: COMPLETED: a read that returned, or a write the operator declared acceptable without a read-back (the receipt says 'not_configured')
TERMINAL_STATES = frozenset({VERIFIED, FAILED, COMPLETED})


def stream_of(call_id: str) -> str:
    return f"mcp-call:{call_id}"


def digest(value: Any) -> str:
    from agentic_os.agent_gateway.idempotency import canonical_arguments  # noqa: PLC0415
    if isinstance(value, Mapping):
        text = canonical_arguments(value)
    else:
        text = str(value)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class CallRecord:
    call_id: str
    server: str = ""
    tool: str = ""
    capability: str = ""
    schema_hash: str = ""
    args_sha256: str = ""
    dedupe_key: str = ""
    side_effecting: bool = False
    subject: str = ""
    tenant: str = ""
    request_id: str = ""
    idempotency_key: str = ""
    approval_ref: str = ""
    plan: Optional[dict] = None             # the read-back plan (what to look for and what must be true), resolved from the approved arguments
    state: str = PLANNED
    reason: str = ""
    planned_at: float = 0.0
    sent_at: float = 0.0
    result_sha256: str = ""
    result_flags: tuple = ()
    readback: Optional[dict] = None
    receipts: List[dict] = field(default_factory=list)
    resolved_by: str = ""

    @property
    def is_open(self) -> bool:
        return self.state in OPEN_STATES

    def summary(self) -> dict:
        return {"call_id": self.call_id, "capability": self.capability, "state": self.state, "reason": self.reason,
                "schema_hash": self.schema_hash, "args_sha256": self.args_sha256, "sent_at": self.sent_at or None,
                "receipts": [r.get("receipt_id") for r in self.receipts]}


class McpJournal:
    """The execution journal. ``store`` is an ``EventStoreProtocol``; ``McpJournal.memory()`` is for tests and single-process use only."""

    def __init__(self, store: Any, *, clock=time.time) -> None:
        self._store = store
        self._clock = clock
        self._lock = threading.RLock()
        self._calls: Dict[str, CallRecord] = {}
        self._rebuild()

    @classmethod
    def memory(cls) -> "McpJournal":
        from agentic_os.mission.store import MemoryEventStore  # noqa: PLC0415
        return cls(MemoryEventStore())

    @classmethod
    def at(cls, path: str) -> "McpJournal":
        from agentic_os.mission.store import EventStore  # noqa: PLC0415
        return cls(EventStore(path))

    # ── folding ────────────────────────────────────────────────────────────────
    def _rebuild(self) -> None:
        self._calls = {}
        for ev in self._store.all():
            if str(ev.type).startswith(PREFIX):
                self._apply(ev.type[len(PREFIX):], ev.payload)

    def _apply(self, kind: str, p: Mapping[str, Any]) -> None:
        rec = self._calls.get(p.get("call_id", ""))
        if kind == "planned":
            self._calls[p["call_id"]] = CallRecord(
                call_id=p["call_id"], server=p["server"], tool=p["tool"], capability=p["capability"], schema_hash=p["schema_hash"],
                args_sha256=p["args_sha256"], dedupe_key=p["dedupe_key"], side_effecting=bool(p["side_effecting"]), subject=p.get("subject", ""),
                tenant=p.get("tenant", ""), request_id=p.get("request_id", ""), idempotency_key=p.get("idempotency_key", ""),
                approval_ref=p.get("approval_ref", ""), plan=p.get("plan"), planned_at=p.get("at", 0.0))
            return
        if rec is None:
            return                                      # an event of a call this log never planned: ignored, never invented
        if kind == "sent":
            rec.state, rec.sent_at = SENT, p.get("at", 0.0)
        elif kind == "outcome":
            rec.reason = p.get("reason", "")
            rec.result_sha256 = p.get("result_sha256", rec.result_sha256)
            rec.result_flags = tuple(p.get("flags", ()))
            rec.state = {"returned": SENT, "uncertain": UNCERTAIN, "not_sent": FAILED, "rejected": FAILED, "refused": FAILED,
                         "server_error": FAILED}.get(p["outcome"], rec.state)
        elif kind == "readback":
            rec.readback = {k: p.get(k) for k in ("status", "attempts", "observed_sha256", "authoritative", "independence", "detail", "at")}
            status = p.get("status")
            if status == "confirmed":
                rec.state = VERIFIED
            elif status == "conflict":
                rec.state = REFUTED
            elif status == "absent" and p.get("authoritative"):
                rec.state = FAILED
                rec.reason = "confirmed not executed (authoritative read-back)"
            elif rec.state in (SENT, UNCERTAIN, UNVERIFIED):
                rec.state = UNCERTAIN if p.get("recovery") else UNVERIFIED
        elif kind == "settled":
            rec.state = p["state"]
            rec.reason = p.get("reason", rec.reason)
        elif kind == "receipt":
            rec.receipts.append(dict(p["receipt"]))
        elif kind == "resolved":
            rec.state = VERIFIED if p["executed"] else FAILED
            rec.reason = p.get("reason", "")
            rec.resolved_by = p.get("actor", "")

    def _append(self, kind: str, payload: dict) -> None:
        with self._lock:
            self._store.append(PREFIX + kind, stream_of(payload["call_id"]), payload)      # raises when it cannot be written: the caller must not send
            self._apply(kind, payload)

    # ── writing ───────────────────────────────────────────────────────────────
    def plan(self, **fields: Any) -> None:
        self._append("planned", {**fields, "at": self._clock()})

    def sent(self, call_id: str) -> None:
        self._append("sent", {"call_id": call_id, "at": self._clock()})

    def outcome(self, call_id: str, outcome: str, reason: str = "", *, result_sha256: str = "", flags: Iterable[str] = ()) -> None:
        self._append("outcome", {"call_id": call_id, "outcome": outcome, "reason": reason[:300], "result_sha256": result_sha256,
                                 "flags": list(flags), "at": self._clock()})

    def readback(self, call_id: str, *, status: str, attempts: int, observed_sha256: str = "", authoritative: bool = False,
                 independence: str = "", detail: str = "", recovery: bool = False) -> None:
        self._append("readback", {"call_id": call_id, "status": status, "attempts": attempts, "observed_sha256": observed_sha256,
                                  "authoritative": authoritative, "independence": independence, "detail": detail[:300], "recovery": recovery,
                                  "at": self._clock()})

    def settle(self, call_id: str, state: str, reason: str = "") -> None:
        self._append("settled", {"call_id": call_id, "state": state, "reason": reason[:300], "at": self._clock()})

    def receipt(self, call_id: str, receipt: Mapping[str, Any]) -> None:
        self._append("receipt", {"call_id": call_id, "receipt": dict(receipt)})

    def resolve(self, call_id: str, *, executed: bool, evidence: Mapping[str, Any], actor: str, reason: str) -> None:
        self._append("resolved", {"call_id": call_id, "executed": bool(executed), "evidence": dict(evidence), "actor": actor, "reason": reason[:500],
                                  "at": self._clock()})

    # ── reading ───────────────────────────────────────────────────────────────
    def get(self, call_id: str) -> Optional[CallRecord]:
        with self._lock:
            return self._calls.get(call_id)

    def open_for(self, dedupe_key: str) -> Optional[CallRecord]:
        with self._lock:
            return next((r for r in self._calls.values() if r.dedupe_key == dedupe_key and r.is_open), None)

    def all_calls(self) -> List[CallRecord]:
        with self._lock:
            return list(self._calls.values())

    def unresolved(self) -> List[CallRecord]:
        """Calls that were planned or sent and have no settled outcome: what a restart must look at."""
        with self._lock:
            return [r for r in self._calls.values() if r.state in (PLANNED, SENT, UNCERTAIN, UNVERIFIED)]

    def find(self, capability: str, idempotency_key: str) -> Optional[CallRecord]:
        if not idempotency_key:
            return None
        with self._lock:
            matches = [r for r in self._calls.values() if r.capability == capability and r.idempotency_key == idempotency_key]
            return matches[-1] if matches else None

    def events(self) -> list:
        return [e for e in self._store.all() if str(e.type).startswith(PREFIX)]

    def verify_chain(self) -> bool:
        report = self._store.verify()
        return bool(getattr(report, "ok", report))
