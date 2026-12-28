"""Phase 5 — approval inbox + undo window (plan §11).

The Phase 0 pipeline blocks a required-approval request as PENDING_APPROVAL via the ApprovalStore
seam (open-core default: nothing pre-approved). This adds the human side of that loop:

    request gated → an ApprovalRequest lands in an inbox → a person Approves / Rejects / Edits in
    the control plane / Sidekick → the agent retries the same request → it is now satisfied → it runs.

:class:`InboxApprovalStore` implements the seam with no gateway change: a first gated call records a
pending inbox item (keyed by the request's content-addressed identity) and returns not-satisfied; an
approved item makes the identical retry satisfied. For reversible actions, :class:`UndoWindow` holds
a compensation for a bounded time so an approved side effect can still be undone (the capability
declares its reverse via ``CapabilityManifest.compensation``).
"""
from __future__ import annotations

import hashlib
import json
import math
import secrets
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional

from .. import sqlite_open
from .contracts import CapabilityManifest, GatewayRequest


@dataclass
class ApprovalRequest:
    id: str
    fingerprint: str                 # request.intent_hash() — identical retries match
    capability: str
    subject: str
    tenant: str
    tier: int
    status: str = "pending"          # pending | approved | rejected
    decided_by: str = ""
    edit: Optional[dict] = None
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0          # unset deadlines are invalid
    consumed: bool = False           # an approval satisfies exactly ONE execution
    binding: Optional[dict] = None   # what a subclass bound the approval to, shown to the approver (see ``InboxApprovalStore.binding_of``)

    def view(self) -> dict:
        out = {"id": self.id, "capability": self.capability, "subject": self.subject,
               "tenant": self.tenant, "tier": self.tier, "status": self.status,
               "decided_by": self.decided_by, "expires_at": self.expires_at or None,
               "consumed": self.consumed}
        if self.binding:
            out["binding"] = dict(self.binding)
        return out


class ApprovalError(PermissionError):
    """An approval decision that is not allowed (self-approval, expired, already decided)."""


@dataclass
class InboxApprovalStore:
    """An ApprovalStore backed by a human inbox. A gated request creates a pending item; a person
    approves/rejects it; the identical retry then satisfies the gate. Keyed by the request's
    content-addressed identity so approving one request never authorizes a different one.

    An approval is SINGLE-USE (the first satisfied retry consumes it; an identical later call parks a fresh
    item), expires after a finite positive ``ttl`` in seconds, and may not be given by the requesting principal."""

    ttl: float = 900.0
    clock: Callable[[], float] = time.time
    _by_fp: Dict[str, ApprovalRequest] = field(default_factory=dict)
    _by_id: Dict[str, ApprovalRequest] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)   # single-use must be atomic

    # All workers for a deployment must opt into the same local file.
    db_path: Optional[str] = field(default=None, kw_only=True)

    def __post_init__(self):
        if type(self.ttl) not in (int, float) or not math.isfinite(self.ttl) or self.ttl <= 0:
            raise ValueError("approval ttl must be finite and positive")

        if self.db_path is not None:
            if not self.db_path or str(self.db_path) == ":memory:":
                raise ValueError("shared approvals need a file")
            from .idempotency import private_store_path
            self.db_path = private_store_path(self.db_path)
            sqlite_open.retry_busy(self._create)

    def _create(self):
        with closing(sqlite_open.connect(self.db_path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS inbox_approvals (
                seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, fingerprint TEXT NOT NULL,
                status TEXT NOT NULL, payload TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS inbox_lookup ON inbox_approvals(fingerprint, seq)")

    @contextmanager
    def _transaction(self, *, write=True):
        # No inherited connection or per-process cache. Return a decision only after commit.
        with self._lock:
            if self.db_path is None:
                yield None
                return
            with closing(sqlite_open.connect(self.db_path)) as db, db:
                if write:
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                yield db

    def _lookup(self, db, *, aid=None, fp=None):
        if db is None:
            return self._by_fp.get(fp) if fp is not None else self._by_id.get(aid)
        if fp is not None:
            row = db.execute("SELECT payload FROM inbox_approvals WHERE fingerprint=? ORDER BY seq DESC LIMIT 1",
                             (fp,)).fetchone()
        else:
            row = db.execute("SELECT payload FROM inbox_approvals WHERE id=?", (aid,)).fetchone()
        return ApprovalRequest(**json.loads(row[0])) if row else None

    def _save(self, db, ar, *, new=False):
        if db is None:
            self._by_fp[ar.fingerprint] = ar
            self._by_id[ar.id] = ar
            return
        payload = json.dumps(asdict(ar), allow_nan=False)
        if new:
            db.execute("INSERT INTO inbox_approvals(id,fingerprint,status,payload) VALUES(?,?,?,?)",
                       (ar.id, ar.fingerprint, ar.status, payload))
        else:
            db.execute("UPDATE inbox_approvals SET status=?,payload=? WHERE id=?", (ar.status, payload, ar.id))

    # Extension points (a subclass binds an approval to more than the request's own content-addressed identity; the defaults are the
    # behaviour this class has always had). ``fingerprint_of`` must be deterministic and must cover everything the approver is shown.
    def fingerprint_of(self, request: GatewayRequest, manifest: CapabilityManifest) -> str:
        return request.intent_hash()

    def binding_of(self, request: GatewayRequest, manifest: CapabilityManifest) -> Optional[dict]:
        return None

    def _park(self, fp: str, request: GatewayRequest, manifest: CapabilityManifest) -> ApprovalRequest:
        now = self.clock()
        ar = ApprovalRequest(
            id="apr_" + secrets.token_urlsafe(10), fingerprint=fp, capability=request.capability,
            subject=request.principal.subject, tenant=request.principal.tenant,
            tier=int(manifest.risk_tier), created_at=now, expires_at=(now + self.ttl) if self.ttl else 0.0,
            binding=self.binding_of(request, manifest))
        return ar

    def _expired(self, ar: ApprovalRequest) -> bool:
        return not (math.isfinite(ar.expires_at) and 0 < ar.expires_at and self.clock() < ar.expires_at)

    def is_satisfied(self, request: GatewayRequest, manifest: CapabilityManifest) -> bool:
        with self._transaction() as db:
            fp = self.fingerprint_of(request, manifest)
            if db is not None:
                # Preserve subclass action bindings while separating callers sharing a subject.
                gp = request.principal
                key = [fp, gp.tenant, gp.subject, gp.effective_workspace, gp.principal.kind,
                       sorted(gp.principal.roles), gp.client_id, sorted(gp.scopes), gp.actor_kind,
                       gp.delegation_id, gp.acting_for, request.capability, int(manifest.risk_tier)]
                fp = hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()
            return self._is_satisfied(request, manifest, db, fp)

    def _is_satisfied(self, request, manifest, db, fp):
        ar = self._lookup(db, fp=fp)
        if ar is None or ar.consumed or (ar.status != "rejected" and self._expired(ar)):
            self._save(db, self._park(fp, request, manifest), new=True)   # new, used-up or lapsed → pending in the inbox again
            return False
        if ar.status == "approved":
            ar.consumed = True
            self._save(db, ar)
            return True
        return False                            # rejected/pending ⇒ still not satisfied

    # ── control-plane / Sidekick inbox surface ──────────────────────────────────
    def pending(self) -> List[dict]:
        with self._transaction(write=False) as db:
            if db is None:
                return [ar.view() for ar in self._by_id.values() if ar.status == "pending"]
            rows = db.execute("""SELECT payload FROM inbox_approvals AS a WHERE status='pending'
                                  AND NOT EXISTS (SELECT 1 FROM inbox_approvals AS b
                                                  WHERE b.fingerprint=a.fingerprint AND b.seq>a.seq)
                                  ORDER BY seq""")
            items = (ApprovalRequest(**json.loads(row[0])) for row in rows)
            return [ar.view() for ar in items if not self._expired(ar)]

    def get(self, approval_id: str) -> Optional[dict]:
        with self._transaction(write=False) as db:
            ar = self._lookup(db, aid=approval_id)
            return ar.view() if ar else None

    def approve(self, approval_id: str, *, by: str, edit: Optional[dict] = None) -> dict:
        with self._transaction() as db:
            return self._approve(db, approval_id, by=by, edit=edit)

    def _approve(self, db, approval_id: str, *, by: str, edit: Optional[dict] = None) -> dict:
        ar = self._require(db, approval_id)
        if not by:
            raise ApprovalError("an approval needs an identified approver")
        if by == ar.subject:
            raise ApprovalError("the requesting principal cannot approve its own request")
        self._excluded(ar, by)
        if ar.consumed or ar.status != "pending":
            raise ApprovalError(f"approval {approval_id} is already {'used' if ar.consumed else ar.status}")
        if self._expired(ar):
            raise ApprovalError(f"approval {approval_id} has expired; the request must be raised again")
        ar.status, ar.decided_by, ar.edit = "approved", by, edit
        self._save(db, ar)
        return ar.view()

    def reject(self, approval_id: str, *, by: str) -> dict:
        with self._transaction() as db:
            return self._reject(db, approval_id, by=by)

    def _reject(self, db, approval_id: str, *, by: str) -> dict:
        ar = self._require(db, approval_id)
        if not by:
            raise ApprovalError("a rejection needs an identified approver")
        self._excluded(ar, by)
        if ar.consumed:
            raise ApprovalError(f"approval {approval_id} was already used")
        if db is not None and (ar.status != "pending" or self._expired(ar)):
            raise ApprovalError("approval is already decided or expired")
        ar.status, ar.decided_by = "rejected", by
        self._save(db, ar)
        return ar.view()

    @staticmethod
    def _excluded(ar: ApprovalRequest, by: str) -> None:
        """The approver rules every decision here applies (principals.approval_refusal): never an agent of any kind, never the
        requester; for a request a customer's agent made (R4) also never the customer it acts for nor the person who witnessed that
        customer's consent, and nobody while the delegation cannot be read. Callers still authenticate ``by``."""
        from .principals import approval_refusal   # noqa: PLC0415
        refusal = approval_refusal(str(ar.subject or ""), by)
        if refusal:
            raise ApprovalError(refusal)

    def _require(self, db, approval_id: str) -> ApprovalRequest:
        ar = self._lookup(db, aid=approval_id)
        if ar is None:
            raise KeyError(f"no such approval: {approval_id}")
        if self._lookup(db, fp=ar.fingerprint).id != approval_id:
            raise ApprovalError("this approval was superseded")
        return ar


@dataclass
class UndoEntry:
    id: str
    capability: str
    compensation: str                 # the reversing capability's name (declarative)
    expires_at: float
    by: str = ""
    undone: bool = False


@dataclass
class UndoWindow:
    """A bounded window in which an approved, reversible side effect can still be undone via its
    declared compensation (plan §11). The control plane records an entry after a successful
    reversible write and calls :meth:`undo` within the window; the compensation itself runs back
    through the governed gateway (it is a capability), so the undo is audited like any other call."""

    default_ttl: float = 300.0        # 5 minutes
    clock: Callable[[], float] = time.time
    _entries: Dict[str, UndoEntry] = field(default_factory=dict)
    _runners: Dict[str, Callable[[], object]] = field(default_factory=dict)

    def record(self, capability: str, compensation: str, run_compensation: Callable[[], object],
               *, ttl: Optional[float] = None, by: str = "") -> str:
        entry = UndoEntry(id="undo_" + secrets.token_urlsafe(8), capability=capability,
                          compensation=compensation,
                          expires_at=self.clock() + (ttl if ttl is not None else self.default_ttl),
                          by=by)
        self._entries[entry.id] = entry
        self._runners[entry.id] = run_compensation
        return entry.id

    def available(self) -> List[dict]:
        now = self.clock()
        return [{"id": e.id, "capability": e.capability, "compensation": e.compensation,
                 "expires_in": round(e.expires_at - now, 1)}
                for e in self._entries.values() if not e.undone and e.expires_at > now]

    def undo(self, entry_id: str, *, by: str = "") -> object:
        entry = self._entries.get(entry_id)
        if entry is None:
            raise KeyError(f"no such undo entry: {entry_id}")
        if entry.undone:
            raise ValueError("already undone")
        if entry.expires_at <= self.clock():
            raise ValueError("undo window has expired")
        result = self._runners[entry_id]()      # runs the compensation capability (governed)
        entry.undone, entry.by = True, by
        return result
