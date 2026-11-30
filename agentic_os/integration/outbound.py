"""The outbound boundary: the one place an effect that reaches an external provider is decided, reserved, sent, settled and receipted.

I-1 built the parts (consent store, provider policy, bindings, effect outbox, standing authorizer) and tested them as a library. A library
is not a boundary: a workflow can still call a provider client directly. This module closes that, in three moves.

1. **The only handlers.** ``OutboundBoundary.handlers()`` returns the capability handlers for the *registered* outbound capabilities
   (``agent_gateway/outbound_capabilities.py``). A handler runs only after the gateway pipeline (visibility, permission, risk, budget,
   approval gate, idempotency), and then runs the effect through :class:`BoundaryGuard` and an outbox that **refuses to run without a
   guard** (``require_guard=True``). There is no other public way to send.
2. **The ticket.** A provider adapter (:class:`GovernedAdapter`) sends only when handed a :class:`DispatchTicket`, which :class:`TicketMint`
   issues inside the outbox call, after the guard allowed the effect, the allowance was reserved and the single-use dispatch door was taken.
   An adapter called directly, or with a ticket for another effect, raises :class:`UngovernedDispatch` and nothing leaves.
3. **The same checks wherever the call came from.** Sidekick, a REST or MCP call, a scheduled follow-up, a webhook worker, a local or
   background agent, a mission node all become a gateway request (``entry_point`` is its ``protocol``); the boundary records which entry
   point asked and decides the same way for every one.

What the guard checks, in this order, at approval (read-only) and again at execution (after the outbox claimed the effect):
binding exists and matches the provider; consent (suppression first) for an effect that contacts a person; provider policy (operation,
window, template class, quota; the slot is taken atomically at execution); then **authority**, one of

* a compiled standing policy (``grant_id`` names it; communication effects): revocation, kill switch, expiry, binding fingerprint, class,
  recipient selector, quiet hours, call, spend and rate allowance reserved atomically;
* a terms grant (``grant_id`` on a record write): operations, uses, cost, expiry, binding;
* a **per-action approval** a person gave to exactly this content on exactly this connection: not revoked, not expired, not given before
  the connection changed, spent by the single dispatch door so it authorizes one execution;

and a tenant **halt** (kill switch) overrides all three. Immediately before the provider call the revocable things are read again.

Honest limits are in ``docs/integrations/W1.md``: a message already accepted by a provider cannot be recalled; everything here was tested
against simulators (fixture-tested); the Community edition has no per-user permissions on who may approve.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ._sqlite import SqliteFile
from agentic_os.dispatch_guard import boundary_dispatch
from .approval_card import build_card, mask_subject
from .bindings import BindingStore, CredentialUnavailable, SecretStore, resolve_credential
from . import calendar_ops
from .outbox import (
    CONFIRMED, FAILED, PENDING, PROVIDER_REJECTION_CODES, SENT, UNKNOWN, DefiniteFailure, Effect, EffectOutbox, GuardDecision, IdempotencyConflict,
    LookupResult, OutboundGuard, SendOutcome,
)

RECEIPT_SCHEMA = "aos.outbound-receipt/v1"
READ_SCHEMA = "aos.outbound-read/v1"
AUDIT_SCHEMA = "aos.outbound-audit/v1"

#: the operation a send uses, by provider; a provider that is not here is refused (never guessed)
SEND_OPERATIONS: Dict[str, str] = {
    "gmail": "email.message.send", "whatsapp_business": "chat.message.send", "telegram": "chat.message.send", "slack": "chat.message.send",
    "whatsapp_waha": "chat.message.send", "msteams": "chat.message.send", "google_chat": "chat.message.send",
    "postmark": "email.message.send", "smtp": "email.message.send",
}


class UngovernedDispatch(PermissionError):
    """A provider adapter was called without a ticket the boundary issued for this effect: nothing was sent."""


class Refused(Exception):
    """A request the boundary will not turn into an effect, with a stable ``code``."""

    def __init__(self, code: str, reason: str = "") -> None:
        super().__init__(reason or code)
        self.code, self.reason = code, reason or code


# ═══ the ticket: only the boundary can make an adapter send ═════════════════════════════════════════════
@dataclass(frozen=True)
class DispatchTicket:
    effect_id: str
    attempt: int
    nonce: str
    mac: str


class TicketMint:
    """Issues and verifies dispatch tickets. The secret is per mint (random unless given) and never leaves it."""

    def __init__(self, secret: Optional[bytes] = None) -> None:
        self._secret = secret or secrets.token_bytes(32)

    def _mac(self, effect_id: str, attempt: int, nonce: str) -> str:
        return hmac.new(self._secret, f"{effect_id}|{attempt}|{nonce}".encode(), hashlib.sha256).hexdigest()

    def issue(self, effect_id: str, attempt: int) -> DispatchTicket:
        n = secrets.token_hex(8)
        return DispatchTicket(effect_id, int(attempt), n, self._mac(effect_id, int(attempt), n))

    def verify(self, ticket: object, effect_id: str) -> bool:
        return (isinstance(ticket, DispatchTicket) and ticket.effect_id == effect_id
                and hmac.compare_digest(ticket.mac, self._mac(ticket.effect_id, ticket.attempt, ticket.nonce)))


class GovernedAdapter:
    """Base of every provider adapter. ``deliver`` is the only way to make the provider act and it demands a ticket; subclasses implement
    ``_deliver`` (the provider call) and ``lookup`` (a read-only question for reconciliation). ``provider`` names the provider id."""

    provider: str = ""

    def __init__(self, mint: TicketMint) -> None:
        self._mint = mint

    def deliver(self, effect: Effect, ticket: object, token: str) -> SendOutcome:
        if not self._mint.verify(ticket, effect.effect_id):
            raise UngovernedDispatch(f"{type(self).__name__} was called without a dispatch ticket for this effect: nothing was sent")
        with boundary_dispatch(effect.effect_id, effect.provider, effect.operation):       # the provider clients' guard (dispatch_guard) sees this ticket
            return self._deliver(effect, token)

    def _deliver(self, effect: Effect, token: str) -> SendOutcome:           # pragma: no cover - interface
        raise NotImplementedError

    def read(self, effect: Effect, ticket: object) -> Dict[str, Any]:
        """A read that changes nothing at the provider (free/busy, one event). It demands the same ticket as ``deliver``: even a read of a person's calendar
        is asked of the provider only by the boundary, after its checks."""
        if not self._mint.verify(ticket, effect.effect_id):
            raise UngovernedDispatch(f"{type(self).__name__} was asked to read without a dispatch ticket for this request: nothing was read")
        return self._read(effect)

    def _read(self, effect: Effect) -> Dict[str, Any]:                       # pragma: no cover - interface
        raise DefiniteFailure("this adapter has no read operations")

    def lookup(self, effect: Effect) -> LookupResult:                         # pragma: no cover - interface
        return LookupResult(None, error="this adapter has no lookup")


AdapterFactory = Callable[[Any, str], GovernedAdapter]      # (binding, credential) -> adapter for that connection


# ═══ per-action approvals, halts and the audit chain ════════════════════════════════════════════════════
_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals(
  tenant TEXT NOT NULL, effect_id TEXT NOT NULL, digest TEXT NOT NULL, effect TEXT NOT NULL, card TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','revoked','consumed')),
  proposer TEXT NOT NULL, approver TEXT NOT NULL DEFAULT '', binding_fp TEXT NOT NULL DEFAULT '', entry_point TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL, expires REAL NOT NULL, decided REAL, note TEXT NOT NULL DEFAULT '', PRIMARY KEY(tenant, effect_id));
CREATE TABLE IF NOT EXISTS halts(tenant TEXT PRIMARY KEY, halted INTEGER NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, tenant TEXT NOT NULL, effect_id TEXT NOT NULL, entry_point TEXT NOT NULL,
  principal TEXT NOT NULL, capability TEXT NOT NULL, phase TEXT NOT NULL, code TEXT NOT NULL, detail TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_effect ON audit(tenant, effect_id, seq);
"""

DEFAULT_APPROVAL_TTL_S = 15 * 60


class OutboundApprovals:
    """Per-action approvals bound to ONE effect (tenant, connection, idempotency key) and its exact content digest and the connection's
    authority fingerprint at the moment of approval; the tenant halt; and the hash-chained audit log of every boundary decision."""

    def __init__(self, path: str, *, clock: Callable[[], float] = time.time, ttl_s: float = DEFAULT_APPROVAL_TTL_S) -> None:
        self.clock, self.ttl_s = clock, ttl_s
        self._db = SqliteFile(path, _SCHEMA, what="outbound approvals")

    def close(self) -> None:
        self._db.close()

    # ── audit ────────────────────────────────────────────────────────────────────────────────────────
    def audit(self, *, tenant: str, effect_id: str = "", entry_point: str = "", principal: str = "", capability: str = "", phase: str, code: str = "",
              detail: Optional[Mapping[str, Any]] = None) -> int:
        body = json.dumps(dict(detail or {}), sort_keys=True, default=str)[:1500]
        with self._db.tx() as c:
            r = c.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            prev = r["hash"] if r else ""
            at = self.clock()
            h = hashlib.sha256(json.dumps([prev, at, tenant, effect_id, entry_point, principal, capability, phase, code, body]).encode()).hexdigest()
            cur = c.execute("INSERT INTO audit(at,tenant,effect_id,entry_point,principal,capability,phase,code,detail,prev,hash) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (at, tenant, effect_id, entry_point, principal, capability, phase, code, body, prev, h))
            return int(cur.lastrowid)

    def audit_rows(self, tenant: str, effect_id: str = "") -> List[dict]:
        with self._db.tx() as c:
            q, a = ("SELECT * FROM audit WHERE tenant=? AND effect_id=? ORDER BY seq", (tenant, effect_id)) if effect_id else ("SELECT * FROM audit WHERE tenant=? ORDER BY seq", (tenant,))
            return [dict(r) for r in c.execute(q, a)]

    def verify_audit(self) -> bool:
        with self._db.tx() as c:
            prev = ""
            for r in c.execute("SELECT * FROM audit ORDER BY seq"):
                h = hashlib.sha256(json.dumps([prev, r["at"], r["tenant"], r["effect_id"], r["entry_point"], r["principal"], r["capability"], r["phase"], r["code"], r["detail"]]).encode()).hexdigest()
                if r["prev"] != prev or r["hash"] != h:
                    return False
                prev = h
        return True

    # ── the halt (kill switch) ───────────────────────────────────────────────────────────────────────
    def halt(self, tenant: str, *, actor: str, reason: str = "") -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO halts(tenant,halted,actor,reason,at) VALUES(?,?,?,?,?)", (tenant, 1, actor, reason[:200], self.clock()))

    def lift(self, tenant: str, *, actor: str, reason: str = "") -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO halts(tenant,halted,actor,reason,at) VALUES(?,?,?,?,?)", (tenant, 0, actor, reason[:200], self.clock()))

    def halted(self, tenant: str) -> bool:
        with self._db.tx() as c:
            r = c.execute("SELECT halted FROM halts WHERE tenant=?", (tenant,)).fetchone()
        return bool(r and r["halted"])

    def halt_info(self, tenant: str) -> dict:
        """``{halted, by, reason, at}`` as the tenant's halt row stands (never halted: ``halted`` False, the rest empty)."""
        with self._db.tx() as c:
            r = c.execute("SELECT halted, actor, reason, at FROM halts WHERE tenant=?", (tenant,)).fetchone()
        return {"halted": bool(r and r["halted"]), "by": r["actor"] if r else "", "reason": r["reason"] if r else "", "at": r["at"] if r else None}

    def with_status(self, tenant: str, *statuses: str) -> List[dict]:
        """The approval rows of the tenant in any of these statuses, newest first (``effect`` is the stored JSON). Read-only."""
        if not statuses:
            return []
        with self._db.tx() as c:
            rows = c.execute(f"SELECT * FROM approvals WHERE tenant=? AND status IN ({','.join('?' * len(statuses))}) ORDER BY created DESC", (tenant, *statuses)).fetchall()
        return [dict(r) for r in rows]

    # ── proposals and decisions ──────────────────────────────────────────────────────────────────────
    def park(self, effect: Effect, card: Mapping[str, Any], *, proposer: str, entry_point: str) -> dict:
        """Insert-if-absent. The same effect is one proposal however many times and from however many entry points it is asked for."""
        now = self.clock()
        with self._db.tx() as c:
            c.execute("INSERT OR IGNORE INTO approvals(tenant,effect_id,digest,effect,card,status,proposer,entry_point,created,expires) VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (effect.tenant, effect.effect_id, effect.content_digest(), _effect_json(effect), json.dumps(dict(card), sort_keys=True, default=str), "pending",
                       proposer, entry_point, now, now + self.ttl_s if self.ttl_s else 0.0))
            return dict(c.execute("SELECT * FROM approvals WHERE tenant=? AND effect_id=?", (effect.tenant, effect.effect_id)).fetchone())

    def get(self, tenant: str, effect_id: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM approvals WHERE tenant=? AND effect_id=?", (tenant, effect_id)).fetchone()
        return dict(r) if r else None

    def pending(self, tenant: str) -> List[dict]:
        now = self.clock()
        with self._db.tx() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM approvals WHERE tenant=? AND status='pending' ORDER BY created", (tenant,))]
        return [_view(r) for r in rows if not (r["expires"] and now >= r["expires"])]

    def decide(self, tenant: str, effect_id: str, *, approver: str, approve: bool, binding_fp: str = "", note: str = "") -> dict:
        if not approver.strip():
            raise PermissionError("a decision needs an identified person")
        now = self.clock()
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM approvals WHERE tenant=? AND effect_id=?", (tenant, effect_id)).fetchone()
            if r is None:
                raise KeyError(effect_id)
            if r["status"] != "pending":
                raise PermissionError(f"this request is already {r['status']}")
            if r["expires"] and now >= r["expires"]:
                raise PermissionError("this request has expired; it must be raised again")
            if approve and approver == r["proposer"]:
                raise PermissionError("the party that proposed an action cannot approve it")
            c.execute("UPDATE approvals SET status=?, approver=?, decided=?, binding_fp=?, note=? WHERE tenant=? AND effect_id=?",
                      ("approved" if approve else "rejected", approver, now, binding_fp if approve else "", note[:200], tenant, effect_id))
            return dict(c.execute("SELECT * FROM approvals WHERE tenant=? AND effect_id=?", (tenant, effect_id)).fetchone())

    def revoke(self, tenant: str, effect_id: str, *, actor: str, reason: str = "") -> bool:
        with self._db.tx() as c:
            cur = c.execute("UPDATE approvals SET status='revoked', note=? WHERE tenant=? AND effect_id=? AND status IN ('pending','approved')",
                            (f"{actor}: {reason}"[:200], tenant, effect_id))
            return cur.rowcount == 1

    def valid(self, effect: Effect, binding_fp: str) -> Tuple[bool, str]:
        """Is there, right now, a live approval of exactly this effect on exactly this connection? Read-only."""
        if self.halted(effect.tenant):
            return False, "halted"
        r = self.get(effect.tenant, effect.effect_id)
        if r is None or r["status"] == "pending":
            return False, "approval_required"
        if r["status"] == "rejected":
            return False, "approval_rejected"
        if r["status"] == "revoked":
            return False, "approval_revoked"
        if r["status"] == "consumed":
            return False, "approval_used"
        if r["digest"] != effect.content_digest():
            return False, "approval_content_changed"
        if r["expires"] and self.clock() >= r["expires"]:
            return False, "approval_expired"
        if r["binding_fp"] != binding_fp:
            return False, "approval_binding_changed"
        return True, "ok"

    def consume(self, effect: Effect, binding_fp: str) -> Tuple[bool, str]:
        """The single-use door: approved -> consumed, for exactly one caller, re-checking everything in the same transaction."""
        now = self.clock()
        with self._db.tx() as c:
            h = c.execute("SELECT halted FROM halts WHERE tenant=?", (effect.tenant,)).fetchone()
            if h and h["halted"]:
                return False, "halted"
            r = c.execute("SELECT * FROM approvals WHERE tenant=? AND effect_id=?", (effect.tenant, effect.effect_id)).fetchone()
            if r is None or r["status"] != "approved":
                return False, {"revoked": "approval_revoked", "consumed": "approval_used", "rejected": "approval_rejected"}.get(r["status"] if r else "", "approval_required")
            if r["digest"] != effect.content_digest():
                return False, "approval_content_changed"
            if r["expires"] and now >= r["expires"]:
                return False, "approval_expired"
            if r["binding_fp"] != binding_fp:
                return False, "approval_binding_changed"
            c.execute("UPDATE approvals SET status='consumed' WHERE tenant=? AND effect_id=? AND status='approved'", (effect.tenant, effect.effect_id))
            return True, "ok"

    def reopen(self, tenant: str, effect_id: str, *, actor: str, reason: str) -> bool:
        """A person released an effect a reconcile found absent: the approval it spent is theirs to give again, so it is restored (once)."""
        with self._db.tx() as c:
            cur = c.execute("UPDATE approvals SET status='approved', expires=?, note=? WHERE tenant=? AND effect_id=? AND status='consumed'",
                            (self.clock() + self.ttl_s if self.ttl_s else 0.0, f"reopened by {actor}: {reason}"[:200], tenant, effect_id))
            return cur.rowcount == 1


def _effect_json(e: Effect) -> str:
    return json.dumps({"tenant": e.tenant, "binding_id": e.binding_id, "provider": e.provider, "operation": e.operation, "idempotency_key": e.idempotency_key,
                       "payload": dict(e.payload), "subject": e.subject, "channel": e.channel, "purpose": e.purpose, "template_class": e.template_class,
                       "cost_minor": e.cost_minor, "last_inbound_at": e.last_inbound_at, "grant_id": e.grant_id, "message_class": e.message_class,
                       "content_flags": list(e.content_flags), "cost_declared": e.cost_declared}, sort_keys=True, default=str)


def effect_from_json(body: str) -> Effect:
    d = json.loads(body)
    d["content_flags"] = tuple(d.get("content_flags") or ())
    return Effect(**d)


def _view(r: Mapping[str, Any]) -> dict:
    e = json.loads(r["effect"])
    return {"effect_id": r["effect_id"], "tenant": r["tenant"], "status": r["status"], "proposer": r["proposer"], "approver": r["approver"] or None,
            "operation": e["operation"], "binding_id": e["binding_id"], "provider": e["provider"], "channel": e["channel"] or None,
            "recipient": mask_subject(e["subject"]) if e["subject"] else None, "message_class": e["message_class"] or None,
            "payload": e["payload"], "card": json.loads(r["card"] or "{}"), "created": r["created"], "expires": r["expires"] or None, "entry_point": r["entry_point"]}


# ═══ the guard ═══════════════════════════════════════════════════════════════════════════════════════
class BoundaryGuard(OutboundGuard):
    """``OutboundGuard`` plus the authority every effect needs and the checks that are read again at the last moment.

    * communication effect with ``grant_id``: the standing authorizer (as in ``OutboundGuard``);
    * record write with ``grant_id``: the terms grant in the binding store, charged atomically at execution;
    * otherwise: a per-action approval in :class:`OutboundApprovals`, spent by the single-use door at dispatch.

    A tenant halt refuses every one of them."""

    def __init__(self, *, approvals: OutboundApprovals, **kw: Any) -> None:
        super().__init__(**kw)
        self.approvals = approvals

    def _fp(self, effect: Effect) -> str:
        b = self.bindings.get(effect.tenant, effect.binding_id)
        return b.authority_fingerprint() if b is not None else ""

    def _uses_terms_grant(self, effect: Effect) -> bool:
        return bool(effect.grant_id) and not effect.subject

    def check(self, effect: Effect, *, execution: bool) -> GuardDecision:
        if self.approvals.halted(effect.tenant):
            return GuardDecision(False, "halted", "the tenant's kill switch is on")
        inner = replace(effect, grant_id="") if self._uses_terms_grant(effect) else effect
        d = super().check(inner, execution=False)                      # binding, consent, provider policy, standing (read-only)
        if not d.allowed:
            return d
        terms_charged = False
        if self._uses_terms_grant(effect):
            cost = effect.cost_minor or (d.policy.cost_minor if d.policy else 0)
            g = self.bindings.evaluate(effect.tenant, effect.grant_id, operation=effect.operation, cost_minor=cost,
                                       charge_effect_id=effect.effect_id if execution else "", binding_id=effect.binding_id)
            if not g.allowed:
                return GuardDecision(False, f"grant_{g.reason.value}", f"the grant does not cover this: {g.reason.value}", d.policy)
            terms_charged = execution
        elif not effect.grant_id:
            ok, code = self.approvals.valid(effect, self._fp(effect))
            if not ok:
                return GuardDecision(False, code, "no live per-action approval of exactly this content on this connection", d.policy)
        if not execution:
            return d
        full = super().check(inner, execution=True)                    # takes the standing reservation and the provider quota slot atomically
        if not full.allowed and terms_charged:
            self.bindings.refund_use(effect.tenant, effect.grant_id, effect.effect_id)
        return full

    def check_read(self, effect: Effect) -> GuardDecision:
        """A read of a provider (free/busy, one event): no authority is needed (nothing changes, nobody is contacted), but the tenant halt, the connection, the
        provider's own list of operations and its quota apply, and the quota slot is taken in the transaction that checks it."""
        if self.approvals.halted(effect.tenant):
            return GuardDecision(False, "halted", "the tenant's kill switch is on")
        b = self.bindings.get(effect.tenant, effect.binding_id)
        if b is None or b.provider != effect.provider:
            return GuardDecision(False, "unknown_binding", f"no binding {effect.binding_id} for {effect.provider}")
        pd = self.policies.evaluate(tenant=effect.tenant, binding_id=b.binding_id, provider=b.provider, mode=b.mode, environment=b.environment, operation=effect.operation,
                                    reserve=True)
        if not pd.allowed:
            return GuardDecision(False, pd.code, pd.reason, pd)
        return GuardDecision(True, "ok", "", pd)

    def begin_dispatch(self, effect: Effect, verdict: GuardDecision) -> GuardDecision:
        """The last moment: halt, connection fingerprint, consent and the live approval are read again, then the single-use door is taken."""
        def refuse(code: str, reason: str) -> GuardDecision:
            if verdict.lease_id and self.standing is not None:
                self.standing.release(verdict.lease_id)
            if self._uses_terms_grant(effect):
                self.bindings.refund_use(effect.tenant, effect.grant_id, effect.effect_id)
            return GuardDecision(False, code, reason, verdict.policy)
        if self.approvals.halted(effect.tenant):
            return refuse("halted", "the tenant's kill switch is on")
        b = self.bindings.get(effect.tenant, effect.binding_id)
        if b is None or b.provider != effect.provider:
            return refuse("unknown_binding", "the connection is gone")
        if effect.subject and effect.channel and self.consent is not None:
            v = self.consent.check(effect.tenant, effect.subject, effect.channel, effect.purpose, binding_id=effect.binding_id)
            if not v.allowed:
                return refuse(f"consent_{v.reason}", f"consent refused at dispatch: {v.reason}")
        if not effect.grant_id:
            ok, code = self.approvals.valid(effect, b.authority_fingerprint())
            if not ok:
                return refuse(code, "the approval is no longer live")
        d = super().begin_dispatch(effect, verdict)
        if not d.allowed:
            return d
        if not effect.grant_id:
            ok, code = self.approvals.consume(effect, b.authority_fingerprint())
            if not ok:
                return refuse(code, "the approval was spent or withdrawn")
        return d


# ═══ the boundary ═══════════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class OutboundOp:
    """One registered outbound capability: how a gateway request becomes an effect."""
    capability: str
    kind: str                           # "message" (contacts a person) | "record" (writes a record in a provider) | "publish" (content made public) | "charge" (money moves)
    operation: str = ""                 # fixed operation for a record write; a message derives it from the connection's provider
    required: Tuple[str, ...] = ()
    #: may a ``grant_id`` (a terms grant) stand in for the per-action approval? Never for money or public content: a person approves exactly this one.
    grants: bool = True


MESSAGE_OP = OutboundOp("comms.send", "message", required=("binding_id", "subject", "channel", "purpose", "body", "idempotency_key"))
RECORD_OPS: Dict[str, OutboundOp] = {
    "crm.person.upsert": OutboundOp("crm.person.upsert", "record", "crm.person.upsert", ("binding_id", "email", "idempotency_key")),
    "crm.opportunity.create": OutboundOp("crm.opportunity.create", "record", "crm.opportunity.create", ("binding_id", "person_ref", "name", "idempotency_key")),
    "crm.opportunity.update_stage": OutboundOp("crm.opportunity.update_stage", "record", "crm.opportunity.update_stage", ("binding_id", "opportunity_ref", "stage", "idempotency_key")),
}
RECORD_OPS["crm.company.upsert"] = OutboundOp("crm.company.upsert", "record", "crm.company.upsert", ("binding_id", "name", "domain", "idempotency_key"))
# calendar (workflow W4): three writes on a person's calendar (an appointment is held, moved or released) and two reads. A write is a record write for the
# authority rules: it contacts nobody (the provider is never asked to send an invitation: the person hears from us only through ``comms.send``), so it needs a
# person's approval of exactly this booking or a terms grant for the connection. A read changes nothing and needs no approval, but the halt, the connection and
# the provider's operation and quota apply to it.
CALENDAR_OPS: Dict[str, OutboundOp] = {
    "calendar.event.create": OutboundOp("calendar.event.create", "calendar", "calendar.event.create", ("binding_id", "start", "end", "idempotency_key")),
    "calendar.event.reschedule": OutboundOp("calendar.event.reschedule", "calendar", "calendar.event.reschedule", ("binding_id", "event_ref", "start", "end", "idempotency_key")),
    "calendar.event.cancel": OutboundOp("calendar.event.cancel", "calendar", "calendar.event.cancel", ("binding_id", "event_ref", "idempotency_key")),
}
READ_OPS: Dict[str, OutboundOp] = {
    "calendar.availability.read": OutboundOp("calendar.availability.read", "read", "calendar.availability.read", ("binding_id", "start", "end")),
    "calendar.event.read": OutboundOp("calendar.event.read", "read", "calendar.event.read", ("binding_id",)),
}
_CALENDAR_FIELDS = ("calendar_id", "timezone", "title", "contact_ref", "buffer_minutes", "appointment_id", "reason", "expected_etag", "event_ref", "location")
PUBLISH_OP = OutboundOp("social.post.publish", "publish", "content.publish", ("binding_id", "text", "idempotency_key"), grants=False)
CHARGE_OP = OutboundOp("billing.refund.execute", "charge", "billing.refund.execute", ("binding_id", "invoice_ref", "amount_minor", "currency", "idempotency_key"), grants=False)
OPS: Dict[str, OutboundOp] = {MESSAGE_OP.capability: MESSAGE_OP, **RECORD_OPS, PUBLISH_OP.capability: PUBLISH_OP, CHARGE_OP.capability: CHARGE_OP,
                              **CALENDAR_OPS, **READ_OPS}


@dataclass
class OutboundBoundary:
    guard: BoundaryGuard
    outbox: EffectOutbox
    approvals: OutboundApprovals
    mint: TicketMint
    adapters: Dict[str, AdapterFactory]
    secrets: SecretStore
    clock: Callable[[], float] = time.time
    #: a person's reconcile question per provider: ``lookup(effect) -> LookupResult``. Defaults to the adapter's own ``lookup``.
    lookups: Dict[str, Callable[[Effect], LookupResult]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.outbox.require_guard:
            raise ValueError("the outbound boundary needs an outbox built with require_guard=True: an outbox that can run without a guard is a bypass")
        if self.guard.approvals is not self.approvals:
            raise ValueError("the guard and the boundary must share one approvals store")

    # ── from a gateway request to an effect ──────────────────────────────────────────────────────────
    def effect_from_request(self, request: Any) -> Effect:
        op = OPS.get(request.capability)
        if op is None:
            raise Refused("unknown_capability")
        a: Mapping[str, Any] = request.arguments or {}
        missing = [k for k in op.required if a.get(k) in (None, "")]
        if missing:
            raise Refused("invalid_request", f"missing {', '.join(missing)}")
        tenant = request.principal.tenant
        b = self.guard.bindings.get(tenant, str(a["binding_id"]))
        if b is None:
            raise Refused("unknown_binding", f"no connection {a['binding_id']}")
        if a.get("provider") and str(a["provider"]) != b.provider:
            raise Refused("binding_provider_mismatch", "the connection is for another provider")
        key = str(a.get("idempotency_key") or "")
        if not op.grants and a.get("grant_id"):
            raise Refused("grant_not_allowed", f"{op.capability} is approved one at a time by a person; a standing or terms grant cannot stand in for that")
        li = a.get("last_inbound_at")
        try:
            li_f = float(li) if li is not None else None
            cost = int(a.get("cost_minor") or 0)
        except (TypeError, ValueError):
            raise Refused("invalid_request", "last_inbound_at and cost_minor must be numbers") from None
        if op.kind == "message":
            operation = SEND_OPERATIONS.get(b.provider)
            if operation is None:
                raise Refused("unsupported_provider", f"no send operation for {b.provider}")
            payload = {"text": str(a["body"]), **({"subject": str(a["subject_line"])} if a.get("subject_line") else {}),
                       **({"lead_ref": str(a["lead_ref"])} if a.get("lead_ref") else {})}
            return Effect(tenant=tenant, binding_id=b.binding_id, provider=b.provider, operation=operation, idempotency_key=key, payload=payload,
                          subject=str(a["subject"]), channel=str(a["channel"]), purpose=str(a["purpose"]), template_class=str(a.get("template_class") or ""),
                          cost_minor=cost, last_inbound_at=li_f, grant_id=str(a.get("grant_id") or ""), message_class=str(a.get("message_class") or ""),
                          content_flags=tuple(a.get("content_flags") or ()), cost_declared="cost_minor" in a)
        if op.kind in ("calendar", "read"):
            return self._calendar_effect(request, op, b, a, key if op.kind == "calendar" else str(a.get("idempotency_key") or f"read-{request.request_id}"))
        payload = {k: a[k] for k in sorted(a) if k not in ("binding_id", "idempotency_key", "grant_id", "provider", "cost_minor", "last_inbound_at") and a[k] not in (None, "")}
        if op.kind == "publish":                          # the approval binds the exact content: the digest of what will be posted is part of the payload
            payload["content_sha256"] = hashlib.sha256(json.dumps([str(a["text"]), str(a.get("media_sha256") or ""), str(a.get("channel_ref") or ""),
                                                                   str(a.get("scheduled_for") or "")]).encode()).hexdigest()
        if op.kind == "charge":                           # money: a positive whole number of minor units in a three-letter currency, nothing else
            amt = a.get("amount_minor")
            if isinstance(amt, bool) or not isinstance(amt, int) or amt <= 0:
                raise Refused("invalid_request", "amount_minor must be a positive whole number of minor units")
            cur = str(a.get("currency") or "")
            if len(cur) != 3 or not cur.isalpha():
                raise Refused("invalid_request", "currency must be a three-letter code")
            payload["currency"] = cur.upper()
        return Effect(tenant=tenant, binding_id=b.binding_id, provider=b.provider, operation=op.operation, idempotency_key=key, payload=payload,
                      cost_minor=cost, grant_id=str(a.get("grant_id") or ""), cost_declared="cost_minor" in a)

    def _calendar_effect(self, request: Any, op: OutboundOp, b: Any, a: Mapping[str, Any], key: str) -> Effect:
        """An effect for a calendar write or read: the times are validated and normalized to UTC (so what a person approves is one instant however it was
        spelled), the free-text fields are bounded, nothing else of the request reaches the payload."""
        try:
            payload: Dict[str, Any] = {}
            if a.get("start") not in (None, "") or a.get("end") not in (None, ""):
                if op.kind == "read":
                    s0, s1 = calendar_ops.instant(a.get("start"), what="the window start"), calendar_ops.instant(a.get("end"), what="the window end")
                    if not (0 < (s1 - s0).total_seconds() <= 62 * 86400):
                        raise calendar_ops.CalendarInputError("the window must be positive and at most 62 days")
                    payload["start"], payload["end"] = calendar_ops.iso(s0), calendar_ops.iso(s1)
                else:
                    payload["start"], payload["end"] = calendar_ops.window(a.get("start"), a.get("end"))
            for k in _CALENDAR_FIELDS:
                v = a.get(k)
                if v in (None, ""):
                    continue
                if k == "buffer_minutes":
                    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 240:
                        raise calendar_ops.CalendarInputError("buffer_minutes is a whole number from 0 to 240")
                elif k == "timezone":
                    v = calendar_ops.zone_name(v)
                elif not isinstance(v, str) or len(v) > (200 if k in ("title", "location") else 300 if k == "reason" else 160):
                    raise calendar_ops.CalendarInputError(f"{k} is a short text")
                payload[k] = v
            if op.capability == "calendar.event.read" and not (payload.get("event_ref") or a.get("lookup_key")):
                raise calendar_ops.CalendarInputError("name the event: event_ref, or lookup_key (the idempotency key it was created under)")
            if a.get("lookup_key"):
                payload["lookup_key"] = str(a["lookup_key"])[:200]
        except calendar_ops.CalendarInputError as e:
            raise Refused("invalid_request", str(e)) from None
        return Effect(tenant=request.principal.tenant, binding_id=b.binding_id, provider=b.provider, operation=op.operation, idempotency_key=key or f"read-{request.request_id}",
                      payload=payload, grant_id=str(a.get("grant_id") or "") if op.kind == "calendar" else "", cost_declared=False)

    # ── the gateway ApprovalStore seam ───────────────────────────────────────────────────────────────
    def is_satisfied(self, request: Any, manifest: Any) -> bool:
        """Is this request already authorized to RUN? True for a call covered by a standing grant (previewed, nothing reserved) or one a person
        approved; otherwise the exact effect is parked for a person, with its card, and the gateway answers ``pending_approval``. A request that
        cannot become an effect at all returns True so the handler (which re-checks everything) refuses it with a code instead of parking it."""
        if getattr(OPS.get(request.capability), "kind", "") == "read":
            return True                                              # a read changes nothing: no approval; the handler still applies the halt, connection and policy
        try:
            effect = self.effect_from_request(request)
        except Refused:
            return True
        proposer = f"{request.protocol}:{request.principal.subject}"
        if effect.grant_id:
            if self._covered(effect):
                return True
            self.approvals.audit(tenant=effect.tenant, effect_id=effect.effect_id, entry_point=request.protocol, principal=request.principal.subject,
                                 capability=request.capability, phase="grant_not_covering", code=self._grant_code(effect))
            return True                      # the handler refuses with the grant's own code at execution; a named grant is never replaced by an approval
        row = self.approvals.get(effect.tenant, effect.effect_id)
        if row is None:
            card = build_card(self.guard, effect)
            self.approvals.park(effect, card, proposer=proposer, entry_point=request.protocol)
            self.approvals.audit(tenant=effect.tenant, effect_id=effect.effect_id, entry_point=request.protocol, principal=request.principal.subject,
                                 capability=request.capability, phase="proposed", code="approval_required", detail={"blocking": card.get("blocking", [])})
            return False
        if row["status"] == "pending":
            return False                                      # still waiting for a person (the card was parked by the first call)
        # anything else is a decision already made (approved and live, or rejected, revoked, spent, expired, the connection changed): let the handler
        # run, because it re-reads all of it at execution and answers with the specific code; a stale decision is never parked as a new request
        return True

    def _covered(self, effect: Effect) -> bool:
        d = self.guard.check_for_approval(effect)
        return d.allowed

    def _grant_code(self, effect: Effect) -> str:
        return self.guard.check_for_approval(effect).code

    # ── the handlers ─────────────────────────────────────────────────────────────────────────────────
    def handlers(self) -> Dict[str, Callable[[Any, Any], Any]]:
        """Capability name -> handler, for ``agent_gateway.outbound_capabilities.register``. Each handler is tagged with this boundary: the
        bypass-detection test refuses a registered outbound capability whose handler is not."""
        out: Dict[str, Callable[[Any, Any], Any]] = {}
        for name in OPS:
            h = self._make_handler(name)
            h.__governed_boundary__ = id(self)                         # type: ignore[attr-defined]
            h.__outbound_capability__ = name                           # type: ignore[attr-defined]
            out[name] = h
        return out

    def _make_handler(self, name: str) -> Callable[[Any, Any], Any]:
        def handler(request: Any, envelope: Any) -> Any:
            from agentic_os.agent_gateway.registry import HandlerResult   # noqa: PLC0415 (the gateway imports lazily; so does this)
            return self._run(request, HandlerResult)
        return handler

    def _run(self, request: Any, HandlerResult: Any) -> Any:
        tenant, ep, who = request.principal.tenant, request.protocol, request.principal.subject
        try:
            effect = self.effect_from_request(request)
        except Refused as e:
            self.approvals.audit(tenant=tenant, entry_point=ep, principal=who, capability=request.capability, phase="refused", code=e.code, detail={"reason": e.reason})
            return HandlerResult(ok=True, output={"schema": RECEIPT_SCHEMA, "state": "refused", "executed": False, "code": e.code, "reason": e.reason})
        eid = effect.effect_id
        if OPS[request.capability].kind == "read":
            return self._read(request, effect, HandlerResult)
        self.approvals.audit(tenant=tenant, effect_id=eid, entry_point=ep, principal=who, capability=request.capability, phase="call", code="entered",
                             detail={"operation": effect.operation, "binding_id": effect.binding_id})
        if effect.provider not in self.adapters:
            return self._finish(request, effect, HandlerResult, forced=("refused", "no_adapter"))
        try:
            self.outbox.enqueue(effect)
        except IdempotencyConflict:
            return self._finish(request, effect, HandlerResult, forced=("refused", "idempotency_conflict"))
        row = self.outbox.get(eid)
        if row["state"] == PENDING:
            self.outbox.execute(eid, self._sender(effect), self.guard)
        return self._finish(request, effect, HandlerResult)

    def _read(self, request: Any, effect: Effect, HandlerResult: Any) -> Any:
        """A read through the boundary: the halt, the connection and the provider's operation and quota are checked, the adapter is asked with a ticket, and
        nothing is claimed in the outbox (a read may simply be asked again). The answer is the data, or a refusal with its code."""
        tenant, ep, who = effect.tenant, request.protocol, request.principal.subject
        self.approvals.audit(tenant=tenant, effect_id=effect.effect_id, entry_point=ep, principal=who, capability=request.capability, phase="read", code="entered",
                             detail={"operation": effect.operation, "binding_id": effect.binding_id})

        def out(state: str, code: str = "", reason: str = "", **extra: Any) -> Any:
            self.approvals.audit(tenant=tenant, effect_id=effect.effect_id, entry_point=ep, principal=who, capability=request.capability, phase="read_result",
                                 code=code or state)
            doc = {"schema": READ_SCHEMA, "state": state, "executed": False, "code": code, "reason": reason, "operation": effect.operation, "provider": effect.provider,
                   "binding_id": effect.binding_id, "entry_point": ep, "principal": who, "as_of": self.clock(), **extra}
            return HandlerResult(ok=True, output=doc)
        if effect.provider not in self.adapters:
            return out("refused", "no_adapter")
        d = self.guard.check_read(effect)
        if not d.allowed:
            return out("refused", d.code, d.reason)
        b = self.guard.bindings.get(effect.tenant, effect.binding_id)
        try:
            credential = resolve_credential(b, self.secrets)
        except CredentialUnavailable:
            return out("refused", "credential_unavailable")
        try:
            data = self.adapters[effect.provider](b, credential).read(effect, self.mint.issue(effect.effect_id, 0))
        except DefiniteFailure as e:
            return out("failed", e.code or "rejected", str(e))
        except Exception as e:  # noqa: BLE001 - a read that could not be answered is an error the caller may repeat; nothing was changed
            self.approvals.audit(tenant=tenant, effect_id=effect.effect_id, entry_point=ep, principal=who, capability=request.capability, phase="read_result", code="read_failed")
            return HandlerResult(ok=False, error=f"read_failed:{type(e).__name__}")
        return out("read", data=data)

    def _sender(self, effect: Effect) -> Callable[[Effect, str], SendOutcome]:
        def dispatch(e: Effect, token: str) -> SendOutcome:
            b = self.guard.bindings.get(e.tenant, e.binding_id)
            try:
                credential = resolve_credential(b, self.secrets)             # the connection's own credential; no other is ever tried
            except CredentialUnavailable as ex:
                raise DefiniteFailure("credential_unavailable") from ex
            adapter = self.adapters[e.provider](b, credential)
            attempt = int((self.outbox.get(e.effect_id) or {}).get("attempts", 1))
            return adapter.deliver(e, self.mint.issue(e.effect_id, attempt), token)
        return dispatch

    def _finish(self, request: Any, effect: Effect, HandlerResult: Any, *, forced: Optional[Tuple[str, str]] = None) -> Any:
        if forced:
            rc = self._receipt_doc(effect, state=forced[0], code=forced[1], entry_point=request.protocol, principal=request.principal.subject)
        else:
            rc = self.receipt(effect.tenant, effect.effect_id, entry_point=request.protocol, principal=request.principal.subject)
        self.approvals.audit(tenant=effect.tenant, effect_id=effect.effect_id, entry_point=request.protocol, principal=request.principal.subject,
                             capability=request.capability, phase="result", code=rc["code"] or rc["state"], detail={"state": rc["state"], "authority": rc["authority"]["kind"]})
        # Only a receipt that can no longer change is a successful result the gateway may store and replay under the idempotency key: sent, confirmed, a
        # refusal by the guard, a definite rejection by the provider. An outcome that is not known (or was found absent and waits for a person) must be asked
        # about again, so it is an error here: the gateway then releases its claim and the next call reads the effect's state again, sending nothing.
        final = rc["state"] in (SENT, CONFIRMED, "refused") or (rc["state"] == FAILED and rc["code"] in PROVIDER_REJECTION_CODES)
        if final:
            return HandlerResult(ok=True, output=rc, evidence_refs=(rc["provider_ref"],) if rc["provider_ref"] else ())
        return HandlerResult(ok=False, error=f"{rc['code'] or rc['state']}:{effect.effect_id}")

    # ── receipts ─────────────────────────────────────────────────────────────────────────────────────
    def _authority_of(self, effect: Effect) -> Dict[str, str]:
        if effect.grant_id:
            return {"kind": "standing_policy" if effect.subject else "terms_grant", "id": effect.grant_id}
        r = self.approvals.get(effect.tenant, effect.effect_id)
        return {"kind": "approval", "id": (r["approver"] if r else "") or ""}

    def _receipt_doc(self, effect: Effect, *, state: str, code: str = "", provider_ref: str = "", entry_point: str = "", principal: str = "") -> Dict[str, Any]:
        return {"schema": RECEIPT_SCHEMA, "effect_id": effect.effect_id, "tenant": effect.tenant, "binding_id": effect.binding_id, "provider": effect.provider,
                "operation": effect.operation, "state": state, "executed": state in (SENT, CONFIRMED), "code": code, "provider_ref": provider_ref,
                "outcome_known": state != UNKNOWN, "authority": self._authority_of(effect), "recipient": mask_subject(effect.subject) if effect.subject else None,
                "channel": effect.channel or None, "idempotency_key": effect.idempotency_key, "content_digest": effect.content_digest(),
                "next": "reconcile_before_any_retry" if state == UNKNOWN else None, "entry_point": entry_point, "principal": principal, "as_of": self.clock()}

    def receipt(self, tenant: str, effect_id: str, *, entry_point: str = "", principal: str = "") -> Dict[str, Any]:
        row = self.outbox.get(effect_id)
        if row is None or row["tenant"] != tenant:
            raise KeyError(effect_id)
        effect = self.outbox.effect_of(effect_id)
        state = row["state"]
        code = row["failure_code"] if state == FAILED else ("outcome_unknown" if state == UNKNOWN else "")
        out_state = "refused" if state == FAILED and row["failure_code"] not in (*PROVIDER_REJECTION_CODES, "absent_at_reconcile") else state
        if not entry_point:                                               # a receipt read later says which entry point first asked, from the audit chain
            first = next((r for r in self.approvals.audit_rows(tenant, effect_id) if r["phase"] in ("proposed", "call")), None)
            entry_point, principal = (first["entry_point"], first["principal"]) if first else ("", principal)
        rc = self._receipt_doc(effect, state=out_state, code=code, provider_ref=row["provider_ref"] or "", entry_point=entry_point, principal=principal)
        rc["attempts"] = row["attempts"]
        rc["log"] = [e["event"] for e in self.outbox.log(effect_id)]
        return rc

    # ── the people's controls (human routes; never reachable by a gateway principal) ──────────────────
    def approve(self, tenant: str, effect_id: str, *, approver: str, note: str = "") -> dict:
        row = self.approvals.get(tenant, effect_id)
        if row is None:
            raise KeyError(effect_id)
        effect = effect_from_json(row["effect"])
        fp = self.guard._fp(effect)
        if not fp:
            raise PermissionError("the connection no longer exists")
        out = self.approvals.decide(tenant, effect_id, approver=approver, approve=True, binding_fp=fp, note=note)
        self.approvals.audit(tenant=tenant, effect_id=effect_id, principal=approver, phase="approved", code="ok", detail={"note": note[:80]})
        return out

    def reject(self, tenant: str, effect_id: str, *, approver: str, note: str = "") -> dict:
        out = self.approvals.decide(tenant, effect_id, approver=approver, approve=False, note=note)
        self.approvals.audit(tenant=tenant, effect_id=effect_id, principal=approver, phase="rejected", code="ok")
        return out

    def revoke_approval(self, tenant: str, effect_id: str, *, actor: str, reason: str = "") -> bool:
        ok = self.approvals.revoke(tenant, effect_id, actor=actor, reason=reason)
        self.approvals.audit(tenant=tenant, effect_id=effect_id, principal=actor, phase="approval_revoked", code="ok" if ok else "nothing_to_revoke")
        return ok

    def kill(self, tenant: str, *, actor: str, reason: str = "") -> None:
        """Stops every outbound effect of the tenant at the next check, whatever authorizes it: per-action approvals, terms grants and every standing policy."""
        self.approvals.halt(tenant, actor=actor, reason=reason)
        if self.guard.standing is not None:
            self.guard.standing.kill(tenant, actor=actor, reason=reason)
        self.approvals.audit(tenant=tenant, principal=actor, phase="halt", code="killed", detail={"reason": reason[:80]})

    def lift_halt(self, tenant: str, *, actor: str, reason: str = "") -> None:
        """Switch the tenant's kill switch off again (named so it is not mistaken for a mission or approval ``resume``)."""
        self.approvals.lift(tenant, actor=actor, reason=reason)
        if self.guard.standing is not None:
            self.guard.standing.store.append(tenant, "*", "resumed", actor=actor, reason=reason)      # the same event StandingAuthorizer.resume writes
        self.approvals.audit(tenant=tenant, principal=actor, phase="halt", code="resumed")

    # ── uncertain outcomes ───────────────────────────────────────────────────────────────────────────
    def _lookup_for(self, effect: Effect) -> Callable[[Effect], LookupResult]:
        if effect.provider in self.lookups:
            return self.lookups[effect.provider]

        def ask(e: Effect) -> LookupResult:
            b = self.guard.bindings.get(e.tenant, e.binding_id)
            if b is None:
                return LookupResult(None, error="the connection is gone")
            try:
                credential = resolve_credential(b, self.secrets)
            except CredentialUnavailable:
                return LookupResult(None, error="credential unavailable")
            return self.adapters[e.provider](b, credential).lookup(e)
        return ask

    def reconcile(self, tenant: str, effect_id: str, *, actor: str = "system") -> Dict[str, Any]:
        """Ask the provider what happened to an effect whose outcome is not known. Once per call; the answer is recorded; a lookup that cannot
        say leaves the effect unknown. Nothing is ever resent by this call."""
        effect = self.outbox.effect_of(effect_id)
        state = self.outbox.reconcile(effect_id, self._lookup_for(effect), self.guard)
        self.approvals.audit(tenant=tenant, effect_id=effect_id, principal=actor, phase="reconciled", code=state)
        return self.receipt(tenant, effect_id)

    def reconcile_pending(self, tenant: str, *, actor: str = "system") -> Dict[str, str]:
        out = {}
        with self.outbox._db.tx() as c:
            ids = [r["effect_id"] for r in c.execute("SELECT effect_id FROM effects WHERE tenant=? AND state='unknown_outcome' ORDER BY created_at", (tenant,))]
        for eid in ids:
            out[eid] = self.reconcile(tenant, eid, actor=actor)["state"]
        return out

    def release_for_retry(self, tenant: str, effect_id: str, *, actor: str, reason: str) -> bool:
        """A person's decision, after a reconcile found no trace of the effect at the provider, that it may be tried again: the same effect, a
        fresh reservation. The approval it spent is restored for this one retry. The retry itself goes through the gateway like any call."""
        ok = self.outbox.release_for_retry(effect_id, actor=actor, reason=reason)
        if ok:
            self.approvals.reopen(tenant, effect_id, actor=actor, reason=reason)
        self.approvals.audit(tenant=tenant, effect_id=effect_id, principal=actor, phase="released_for_retry", code="ok" if ok else "not_releasable", detail={"reason": reason[:80]})
        return ok


def effect_id_for(tenant: str, binding_id: str, idempotency_key: str) -> str:
    """The id of the effect a call with these three describes (the same as ``Effect.effect_id``): how a caller finds its receipt."""
    return hashlib.sha256(json.dumps([tenant, binding_id, idempotency_key]).encode()).hexdigest()
