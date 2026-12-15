"""Disconnect and deletion of a HubSpot connection: revoke, forget, purge, and prove it.

HubSpot Developer Terms E: "If a Customer ends their relationship with You or requests You to delete their data, you must promptly delete all their
Content and Customer Data, including all tokens". This module is that path for one connection, built the way the rest of the Integration Plane
builds a step that must survive a crash (``deal_to_cash_journal``, ``governed_mcp.journal``): a write-ahead journal on the kernel's own hash-chained
``EventStore``, one stream per connection, intent recorded BEFORE each step and the result AFTER it. Nothing new is invented; the order is:

    requested                     (the connection is BLOCKED from this moment: no read, no write, no refresh is made with it, across restarts)
    revoke_refresh_token          DELETE /oauth/v1/refresh-tokens/{token} at HubSpot. It deletes the refresh token ONLY: an access token that was
                                  already issued stays valid until it expires (at most 30 minutes). We stop using it at once and record the
                                  residual window; we cannot shorten it.
    delete_credential             the stored credential (refresh token and metadata) is removed from the deployment's secret store
    purge_cached_data             cached records, retrieved context, derived artifacts and receipts held for this principal and connection
    completed                     a deletion receipt, whose digest is journaled, and which ``verify`` re-checks against the live state

Every step is idempotent and safe to repeat: after a crash anywhere, ``resume`` re-runs the steps the journal does not show as done. A revoke that
reaches HubSpot twice answers "not found" the second time, which is the same end state. A credential that is already gone is already deleted.
A step that could not finish (HubSpot unreachable) leaves the request PENDING, still blocked, and is retried by ``resume``; it is never skipped.

What is NOT deleted, and why (the deletion receipt lists it): the write journal, the data-use receipts, the authorization decisions and the approval
records keep IDS, DIGESTS, STATES AND VERDICTS (no field value, no name, no amount, no token). They are the audit trail of what this platform did in
the customer's HubSpot; whether HubSpot's "Content and Customer Data" reaches an id or a digest is an open legal-review question, so
they are kept minimal, labelled, and listed rather than silently kept or silently dropped. Everything that holds record CONTENT is purged.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

PREFIX = "hs.disconnect."
STEP_REVOKE, STEP_CREDENTIAL, STEP_PURGE = "revoke_refresh_token", "delete_credential", "purge_cached_data"
STEPS = (STEP_REVOKE, STEP_CREDENTIAL, STEP_PURGE)

#: what the deletion receipt says is kept, and why. Ids, digests, states and verdicts only: never a field value, a name, an amount or a token.
RETAINED_AUDIT = {
    "write_journal": "ids, content digests, states and verdicts of the write-backs this platform made in the customer's HubSpot (deal_to_cash_journal): the "
                     "record of what was written, needed to answer 'did this write happen' after a restart; holds no field values",
    "data_use_receipts": "provider data-use decisions (clause, verdict, policy digest): evidence that each use of HubSpot data was checked; no content",
    "authorization_decisions": "which person and agent used which mode for which workload, and why a use was refused; ids and codes only",
    "approval_records": "who approved which proposal (proposal id and content digest); no content",
    "deletion_receipt": "this receipt and the disconnect journal that proves the order of the steps",
}
RETAINED_NOTE = ("whether HubSpot's 'Content and Customer Data' (Developer Terms E) reaches an id or a digest is an open legal-review question; these are minimal on "
                 "purpose, listed here, and deletable on a written instruction")

SCHEMA = "hubspot-deletion-receipt/v1"


class DisconnectRefused(PermissionError):
    """The requester may not disconnect this connection."""


@dataclass(frozen=True)
class DisconnectTarget:
    """What a disconnect needs to know about a connection: ids and a credential REFERENCE. No secret."""
    connection_id: str
    principal: str
    tenant: str = ""
    mode: str = ""
    hub_id: str = ""
    hubspot_user_id: str = ""
    credential_ref: str = ""

    @classmethod
    def of(cls, connection: Any) -> "DisconnectTarget":
        return cls(connection.connection_id, connection.principal, getattr(connection, "tenant", ""), getattr(connection, "authorization_mode", ""),
                   getattr(connection, "hub_id", ""), getattr(connection, "hubspot_user_id", ""), getattr(connection, "credential_ref", ""))

    def as_dict(self) -> Dict[str, str]:
        return dict(self.__dict__)


@dataclass
class _Request:
    target: DisconnectTarget
    requested_by: str = ""
    reason: str = ""
    requested_at: float = 0.0
    started: List[str] = field(default_factory=list)
    done: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    completed: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class DeletionReceipt:
    connection_id: str
    principal: str
    tenant: str
    mode: str
    hub_id: str
    requested_at: float
    completed_at: float
    revoke: Mapping[str, Any]
    credential_deleted: bool
    purged: Mapping[str, int]
    remaining_after_purge: int
    residual_access_until: float
    residual_note: str
    retained: Mapping[str, str]
    steps: Tuple[str, ...]
    digest: str = ""
    schema: str = SCHEMA

    def body(self) -> Dict[str, Any]:
        d = {k: (dict(v) if isinstance(v, Mapping) else list(v) if isinstance(v, tuple) else v) for k, v in self.__dict__.items() if k != "digest"}
        return d

    def computed_digest(self) -> str:
        return "sha256:" + hashlib.sha256(json.dumps(self.body(), sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        return {**self.body(), "digest": self.digest}


@dataclass(frozen=True)
class DisconnectStatus:
    connection_id: str
    state: str                         # NOT_REQUESTED | PENDING | COMPLETED
    pending_step: str = ""
    reason: str = ""
    receipt: Optional[DeletionReceipt] = None

    @property
    def completed(self) -> bool:
        return self.state == "COMPLETED"


class DisconnectLifecycle:
    """``store``: an ``EventStoreProtocol`` (``EventStore(path)`` for the durable form, ``MemoryEventStore`` for tests).

    ``revoke(target) -> object with .state ('revoked' | 'already_invalid' | 'unavailable' | 'refused' | 'token_unavailable'), .http_status,
    .residual_access_until``; ``delete_credential(target) -> bool`` (True: nothing remains); ``credential_absent(target) -> bool``; ``purgers``: objects
    with ``purge(principal, connection_id)`` and ``count_for(principal, connection_id)`` (a ``PrincipalScopedStore``). These are injected so this module
    has no import of the connectors package. ``fault(point)`` is a test seam: a hook that may raise at a named point to simulate a crash."""

    def __init__(self, store: Any, *, revoke: Callable[[DisconnectTarget], Any], delete_credential: Callable[[DisconnectTarget], bool],
                 credential_absent: Callable[[DisconnectTarget], bool], purgers: Sequence[Any] = (), clock: Callable[[], float] = time.time,
                 may_disconnect: Optional[Callable[[DisconnectTarget, str], bool]] = None, fault: Optional[Callable[[str], None]] = None) -> None:
        self._store, self._revoke, self._delete, self._absent = store, revoke, delete_credential, credential_absent
        self._purgers, self._clock = tuple(purgers), clock
        self._may = may_disconnect or (lambda target, who: bool(who) and who == target.principal)
        self._fault = fault or (lambda point: None)
        self._lock = threading.RLock()
        self._reqs: Dict[str, _Request] = {}
        self._rebuild()

    @classmethod
    def at(cls, path: str, **kw: Any) -> "DisconnectLifecycle":
        from agentic_os.mission.store import EventStore  # noqa: PLC0415
        return cls(EventStore(path), **kw)

    # ── journal ─────────────────────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _stream(connection_id: str) -> str:
        return f"hs-disconnect:{connection_id}"

    def _rebuild(self) -> None:
        self._reqs = {}
        for ev in self._store.all():
            if not str(ev.type).startswith(PREFIX):
                continue
            kind, p = ev.type[len(PREFIX):], ev.payload
            cid = p.get("connection_id", "")
            if kind == "requested":
                if cid not in self._reqs:                                    # a repeated request is the same request
                    self._reqs[cid] = _Request(DisconnectTarget(**p["target"]), p.get("requested_by", ""), p.get("reason", ""), p.get("at", 0.0))
                continue
            r = self._reqs.get(cid)
            if r is None:
                continue
            if kind == "step_started" and p["step"] not in r.started:
                r.started.append(p["step"])
            elif kind == "step_done":
                r.done[p["step"]] = dict(p.get("result") or {})
            elif kind == "completed":
                r.completed = dict(p)

    def _append(self, kind: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            self._store.append(PREFIX + kind, self._stream(payload["connection_id"]), payload)
            self._rebuild()

    # ── blocking ────────────────────────────────────────────────────────────────────────────────────────────
    def blocked_reason(self, connection_id: str) -> str:
        """"" when the connection may be used; otherwise why not. True from the moment a disconnect is REQUESTED (not when it completes), so a crash
        between the request and the revoke never leaves a connection that is half-deleted and still usable. Survives a restart: it is read from the journal."""
        with self._lock:
            self._sync()
            r = self._reqs.get(connection_id)
        if r is None:
            return ""
        return "this connection was disconnected" if r.completed else "this connection is being disconnected"

    def _sync(self) -> None:
        refresh = getattr(self._store, "refresh", None)
        if callable(refresh):
            refresh()
        self._rebuild()

    # ── request and run ─────────────────────────────────────────────────────────────────────────────────────
    def request(self, target: DisconnectTarget, requested_by: str, reason: str = "") -> DisconnectStatus:
        """Record the request (which blocks the connection) and run every step. Idempotent: a connection already requested continues from the journal."""
        if not self._may(target, requested_by):
            raise DisconnectRefused("only the connection's owner (or someone the deployment authorizes) may disconnect it")
        with self._lock:
            self._sync()
            if target.connection_id not in self._reqs:
                self._append("requested", {"connection_id": target.connection_id, "target": target.as_dict(), "requested_by": requested_by,
                                           "reason": reason[:200], "at": self._clock()})
        self._fault("after_requested")
        return self.run(target.connection_id)

    def resume(self) -> List[DisconnectStatus]:
        """After a restart: continue every request the journal shows as not completed."""
        with self._lock:
            self._sync()
            todo = [cid for cid, r in self._reqs.items() if r.completed is None]
        return [self.run(cid) for cid in todo]

    def status(self, connection_id: str) -> DisconnectStatus:
        with self._lock:
            self._sync()
            r = self._reqs.get(connection_id)
        if r is None:
            return DisconnectStatus(connection_id, "NOT_REQUESTED")
        if r.completed is not None:
            return DisconnectStatus(connection_id, "COMPLETED", receipt=self.receipt(connection_id))
        nxt = next((s for s in STEPS if s not in r.done), "")
        return DisconnectStatus(connection_id, "PENDING", pending_step=nxt)

    def run(self, connection_id: str) -> DisconnectStatus:
        with self._lock:
            self._sync()
            r = self._reqs.get(connection_id)
        if r is None:
            return DisconnectStatus(connection_id, "NOT_REQUESTED")
        if r.completed is not None:
            return self.status(connection_id)
        t = r.target
        for step in STEPS:
            if step in r.done:
                continue
            self._append("step_started", {"connection_id": connection_id, "step": step, "at": self._clock()})     # intent BEFORE the effect
            self._fault(f"{step}:started")
            result = self._do(step, t)
            self._fault(f"{step}:after_effect")                                                                   # the effect happened; the journal does not know yet
            if result.get("state") == "pending":
                return DisconnectStatus(connection_id, "PENDING", pending_step=step, reason=str(result.get("reason", "")))
            self._append("step_done", {"connection_id": connection_id, "step": step, "result": result, "at": self._clock()})
            self._fault(f"{step}:done")
            with self._lock:
                r = self._reqs[connection_id]
        return self._finish(connection_id)

    # ── the steps ───────────────────────────────────────────────────────────────────────────────────────────
    def _do(self, step: str, t: DisconnectTarget) -> Dict[str, Any]:
        if step == STEP_REVOKE:
            if t.mode == "SERVICE_KEY":
                return {"state": "not_applicable", "note": "a service key has no refresh token; the key itself is deleted by its owner in HubSpot (Settings > Keys)",
                        "residual_access_until": 0.0}
            try:
                res = self._revoke(t)
            except Exception as e:  # noqa: BLE001 - never let a revoke failure look like success
                return {"state": "pending", "reason": f"revocation could not be attempted ({e.__class__.__name__}); retried on resume"}
            state = str(getattr(res, "state", ""))
            if state in ("unavailable", "refused"):
                return {"state": "pending", "reason": f"HubSpot did not accept the revocation ({state}, HTTP {getattr(res, 'http_status', 0)}); retried on resume"}
            return {"state": state, "http_status": int(getattr(res, "http_status", 0) or 0),
                    "residual_access_until": float(getattr(res, "residual_access_until", 0.0) or 0.0)}
        if step == STEP_CREDENTIAL:
            try:
                gone = bool(self._delete(t))
            except Exception as e:  # noqa: BLE001
                return {"state": "pending", "reason": f"the stored credential could not be deleted ({e.__class__.__name__}); retried on resume"}
            if not gone and not self._absent(t):
                return {"state": "pending", "reason": "the stored credential is still present after deletion; retried on resume"}
            return {"state": "deleted"}
        if step == STEP_PURGE:
            removed: Dict[str, int] = {}
            remaining = 0
            for p in self._purgers:
                rep = p.purge(t.principal, t.connection_id)
                for k, n in dict(getattr(rep, "removed", {})).items():
                    removed[k] = removed.get(k, 0) + int(n)
                remaining += int(getattr(rep, "remaining", 0))
            return {"state": "purged", "removed": removed, "remaining": remaining}
        raise ValueError(step)

    # ── the receipt ─────────────────────────────────────────────────────────────────────────────────────────
    def _finish(self, connection_id: str) -> DisconnectStatus:
        with self._lock:
            r = self._reqs[connection_id]
        t, now = r.target, self._clock()
        revoke, purge = r.done.get(STEP_REVOKE, {}), r.done.get(STEP_PURGE, {})
        residual = float(revoke.get("residual_access_until", 0.0) or 0.0)
        if t.mode == "SERVICE_KEY":
            note = "a service key is not revoked by this platform: delete the key in HubSpot; until then anyone holding it can still use it"
        elif revoke.get("state") == "token_unavailable":
            note = ("the refresh token could not be revoked at HubSpot because the stored credential was already absent: the person can uninstall the app in "
                    "HubSpot to end any remaining grant; an access token already issued is valid until it expires (at most 30 minutes after it was issued)")
        elif residual > now:
            note = ("HubSpot deletes the refresh token only: an access token issued before the revocation can still be accepted by HubSpot until the time "
                    "above (30-minute lifetime). This platform no longer sends it.")
        else:
            note = "no unexpired access token was outstanding when the refresh token was revoked"
        receipt = DeletionReceipt(
            connection_id=connection_id, principal=t.principal, tenant=t.tenant, mode=t.mode, hub_id=t.hub_id, requested_at=r.requested_at, completed_at=now,
            revoke={k: revoke.get(k) for k in ("state", "http_status") if k in revoke}, credential_deleted=r.done.get(STEP_CREDENTIAL, {}).get("state") == "deleted",
            purged=dict(purge.get("removed") or {}), remaining_after_purge=int(purge.get("remaining", 0)), residual_access_until=residual if residual > now else 0.0,
            residual_note=note, retained=dict(RETAINED_AUDIT), steps=tuple(s for s in STEPS if s in r.done))
        sealed = DeletionReceipt(**{**receipt.__dict__, "digest": receipt.computed_digest()})
        self._fault("before_completed")
        self._append("completed", {"connection_id": connection_id, "receipt": sealed.to_dict(), "at": now})
        return DisconnectStatus(connection_id, "COMPLETED", receipt=sealed)

    def receipt(self, connection_id: str) -> Optional[DeletionReceipt]:
        with self._lock:
            self._sync()
            r = self._reqs.get(connection_id)
        if r is None or r.completed is None:
            return None
        d = dict(r.completed["receipt"])
        digest = d.pop("digest")
        d["steps"] = tuple(d.get("steps") or ())
        return DeletionReceipt(**d, digest=digest)

    # ── verification ────────────────────────────────────────────────────────────────────────────────────────
    def verify(self, receipt: DeletionReceipt) -> List[str]:
        """Re-check a deletion receipt against the journal and the LIVE state. Returns the problems (empty = verified): the digest matches the body, the
        journal holds a ``completed`` event with the same digest, the order of steps is revoke, credential, purge, the credential is absent now, nothing is
        held for the principal and connection now, and the chain verifies."""
        problems: List[str] = []
        if receipt.computed_digest() != receipt.digest:
            problems.append("the receipt's digest does not match its content")
        with self._lock:
            self._sync()
            r = self._reqs.get(receipt.connection_id)
        if r is None or r.completed is None:
            problems.append("the journal shows no completed disconnect for this connection")
            return problems
        if r.completed["receipt"].get("digest") != receipt.digest:
            problems.append("the journaled receipt differs from the one presented")
        if tuple(receipt.steps) != STEPS:
            problems.append(f"the receipt lists steps {list(receipt.steps)}, expected {list(STEPS)}")
        order = [e.payload.get("step") for e in self._store.all()
                 if str(e.type) == PREFIX + "step_done" and e.payload.get("connection_id") == receipt.connection_id]
        if [s for s in order if s in STEPS][:3] != list(STEPS):
            problems.append("the journal does not show the steps done in order")
        t = r.target
        if not self._absent(t):
            problems.append("a stored credential still exists for this connection")
        for p in self._purgers:
            if p.count_for(t.principal, t.connection_id):
                problems.append("cached or derived data is still held for this principal and connection")
        v = getattr(self._store, "verify", None)
        if callable(v):
            rep = v()
            if not bool(getattr(rep, "ok", rep)):
                problems.append("the disconnect journal's hash chain does not verify")
        return problems
