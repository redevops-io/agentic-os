"""The effect outbox: outbound effects that survive crashes, never repeat on an unknown outcome, and are checked again at the last moment.

Every outbound effect (a message, a post, a CRM write) is one row keyed by ``(tenant, binding, idempotency key)``. Its life::

    pending ──claim──▶ unknown_outcome ──provider answered "done"──▶ sent ──lookup/receipt──▶ confirmed
                              │  ├──provider answered "refused"──────────▶ failed
                              │  └──guard refused (no consent, no quota…)▶ failed   (the provider was never called)
                              └──nobody knows (timeout, crash)──▶ stays unknown_outcome ──reconcile──▶ confirmed | failed

The point of the arrows:

* A row leaves ``pending`` **before** the provider is called, in its own committed transaction. From then on a crash, a timeout or a
  lost answer leaves ``unknown_outcome``, and nothing in this module sends an ``unknown_outcome`` row again: ``run_pending`` only
  picks ``pending`` rows. The way out is :meth:`reconcile`, which asks the *provider* (a provider-specific lookup callback) whether the
  effect happened, once per call, and records the answer. A lookup that cannot say leaves the row unknown.
* ``failed`` after a reconcile that found nothing is *not* retried either; a person can release it (:meth:`release_for_retry`), which
  is recorded with who and why.
* The guard (consent, binding, provider policy and quota, standing grant) runs **after** the claim and immediately before the call, so
  an opt-out recorded after approval blocks the send. A refusal is terminal (``failed`` with the reason code) and the provider is not called.
* ``idempotency_key`` is per effect and is scoped by tenant and binding: the same key on another binding is another effect. The
  provider is handed a derived token so a provider that dedups on one (Stripe) does so too.

Design reference: the pattern of ``mission/gate_notify.py``'s SQLite outbox (insert-if-absent row key, compare-and-swap claim, receipt
before re-send). It is a re-implementation for effects rather than notices.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ._sqlite import SqliteFile
from .bindings import BindingStore
from .consent_store import ConsentStore
from .provider_policy_table import PolicyDecision, PolicyEnforcer

if TYPE_CHECKING:        # the standing-authorization layer is optional: the outbox imports without it
    from .standing_authorization import StandingAuthorizer

PENDING, SENT, UNKNOWN, CONFIRMED, FAILED = "pending", "sent", "unknown_outcome", "confirmed", "failed"
STATES = (PENDING, SENT, UNKNOWN, CONFIRMED, FAILED)


class IdempotencyConflict(ValueError):
    """The same idempotency key was presented with different content."""


class GuardRequired(RuntimeError):
    """An outbox built with ``require_guard=True`` was asked to run an effect with no guard: nothing leaves without one."""


#: the moments of ``execute`` a test can interrupt (a hook that kills the process stands in for a crash at that point). ``claimed``: the row left
#: ``pending``; ``reserved``: the guard allowed it and took the allowance; ``dispatched``: the single-use door was taken, the provider has not been
#: called; ``returned``: the provider answered (or timed out), nothing is settled yet; ``settled``: the allowance is settled, the row is not final yet.
HOOK_POINTS = ("claimed", "reserved", "dispatched", "returned", "settled")


@dataclass(frozen=True)
class Effect:
    tenant: str
    binding_id: str
    provider: str
    operation: str                      # a capability name, e.g. chat.message.send
    idempotency_key: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    subject: str = ""                   # who is contacted; empty for an effect that contacts nobody (a CRM write)
    channel: str = ""
    purpose: str = ""
    template_class: str = ""
    cost_minor: int = 0
    last_inbound_at: Optional[float] = None      # for a provider window: when the person last wrote to us
    grant_id: str = ""                  # set when the send runs under a standing grant instead of a per-action approval
    message_class: str = ""             # the routine class a standing policy covers (acknowledgement, appointment_reminder, ...)
    content_flags: Tuple[str, ...] = () # classes the sender knows apply (a never-automatic class here always refuses a standing send)
    cost_declared: bool = False         # True when ``cost_minor`` (even 0) is the sender's stated estimate rather than an absent value

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_flags", tuple(self.content_flags))

    @property
    def effect_id(self) -> str:
        return hashlib.sha256(json.dumps([self.tenant, self.binding_id, self.idempotency_key]).encode()).hexdigest()

    def content_digest(self) -> str:
        body = {"provider": self.provider, "operation": self.operation, "payload": dict(self.payload), "subject": self.subject, "channel": self.channel,
                "purpose": self.purpose, "template_class": self.template_class, "cost_minor": self.cost_minor, "grant_id": self.grant_id}
        if self.message_class or self.content_flags or self.cost_declared:        # absent for every effect that does not use them: digests unchanged
            body.update(message_class=self.message_class, content_flags=list(self.content_flags), cost_declared=self.cost_declared)
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


@dataclass(frozen=True)
class SendOutcome:
    kind: str                           # "sent" (the provider accepted it) | "rejected" (definitely not done) | "unknown"
    provider_ref: str = ""
    error: str = ""


class DefiniteFailure(Exception):
    """Raised by a sender when the provider certainly did not perform the effect (a 4xx that creates nothing, a refused credential)."""


@dataclass(frozen=True)
class LookupResult:
    found: Optional[bool]               # True: it happened; False: the provider has no trace of it; None: the lookup could not say
    provider_ref: str = ""
    error: str = ""


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    code: str = "ok"
    reason: str = ""
    policy: Optional[PolicyDecision] = None
    lease_id: str = ""                  # the standing-authorization reservation backing an allowed execution-time check ("" otherwise)

    def canonical_form(self) -> dict:
        return {"allowed": self.allowed, "code": self.code, "reason": self.reason, "policy": self.policy.canonical_form() if self.policy else None}


class OutboundGuard:
    """Everything that must hold for an effect to leave: binding, provider policy and quota, grant, consent. Same checks at approval
    time (read-only) and at execution time (quota slot taken). Fails closed: a missing binding or policy is a refusal."""

    def __init__(self, *, bindings: BindingStore, policies: PolicyEnforcer, consent: Optional[ConsentStore] = None,
                 clock: Callable[[], float] = time.time, standing: "Optional[StandingAuthorizer]" = None,
                 rules: "Sequence[Callable[[Effect, Any, bool], Optional[GuardDecision]]]" = (),
                 inbound_oracle: "Optional[Callable[[Effect], Optional[Tuple[Optional[float]]]]]" = None) -> None:
        self.bindings, self.policies, self.consent, self.clock = bindings, policies, consent, clock
        #: when set, an effect's ``grant_id`` names a compiled standing policy (an ``AuthorityEnvelope`` grant); when not, the older terms-only
        #: grant in the binding store. Consent, the binding and the provider policy are checked either way, before and independently of it.
        self.standing = standing
        #: extra, workflow-owned refusals evaluated after the provider policy and before authority: ``rule(effect, binding, execution) -> GuardDecision | None``. A rule can only
        #: refuse; none can allow what consent, provider policy or authority refused. (W2: channel rules such as the WhatsApp production gate and the Human Agent limits.)
        self.rules = tuple(rules)
        #: where the person last wrote, for an effect whose window belongs to a conversation the workflow keeps: ``oracle(effect)`` is ``None`` for an effect it does not govern, else a
        #: one-tuple holding the epoch seconds of the person's last inbound message (``(None,)`` when none is known). It REPLACES what the sender declared, so a sender cannot extend a window.
        self.inbound_oracle = inbound_oracle

    def inbound_at(self, effect: Effect) -> Optional[float]:
        """The last-inbound time the window is judged on: the conversation's own record when the workflow keeps one, else what the sender declared."""
        if self.inbound_oracle is not None:
            known = self.inbound_oracle(effect)
            if known is not None:
                return known[0]
        return effect.last_inbound_at

    def rule_refusal(self, effect: Effect, binding: Any, execution: bool) -> Optional[GuardDecision]:
        if effect.payload.get("conversation_ref") and not any(getattr(r, "governs_conversations", False) for r in self.rules):
            # an effect inside a support conversation is only ever decided by a guard that knows the conversations: without it, nothing about who the conversation belongs to is checked
            return GuardDecision(False, "conversation_rules_missing", "this guard has no record of conversations, so it cannot say whose this one is")
        for rule in self.rules:
            d = rule(effect, binding, execution)
            if d is not None and not d.allowed:
                return d
        return None

    def check(self, effect: Effect, *, execution: bool) -> GuardDecision:
        b = self.bindings.get(effect.tenant, effect.binding_id)
        if b is None or b.provider != effect.provider:
            return GuardDecision(False, "unknown_binding", f"no binding {effect.binding_id} for {effect.provider}")
        if effect.subject and effect.channel:
            if self.consent is None:
                return GuardDecision(False, "consent_unavailable", "this effect contacts a person and no consent store is configured")
            v = self.consent.check(effect.tenant, effect.subject, effect.channel, effect.purpose, binding_id=effect.binding_id)
            if not v.allowed:
                return GuardDecision(False, f"consent_{v.reason}", f"consent refused: {v.reason}")
        elif effect.subject or effect.channel:
            return GuardDecision(False, "consent_incomplete", "subject and channel must be given together")
        args = dict(tenant=effect.tenant, binding_id=b.binding_id, provider=b.provider, mode=b.mode, environment=b.environment,
                    operation=effect.operation, recipient=effect.subject, template_class=effect.template_class, last_inbound_at=self.inbound_at(effect), channel=effect.channel)
        refused = self.rule_refusal(effect, b, execution)               # a workflow's own channel rules: before the provider's window and quota, so the reason named is the first true one
        if refused is not None:
            return GuardDecision(False, refused.code, refused.reason)
        pd = self.policies.evaluate(**args, reserve=False)             # read-only pass first: nothing is consumed by a refusal
        if not pd.allowed:
            return GuardDecision(False, pd.code, pd.reason, pd)
        cost = effect.cost_minor or pd.cost_minor
        lease = ""
        if effect.grant_id and self.standing is not None:
            sd = self.standing.authorize(effect, cost_minor=cost, metered=pd.metered_by != "none", currency=pd.currency, execution=execution)
            if not sd.allowed:
                return GuardDecision(False, sd.code, sd.reason, pd)
            lease = sd.lease_id
        elif effect.grant_id:
            g = self.bindings.evaluate(effect.tenant, effect.grant_id, operation=effect.operation, cost_minor=cost,
                                       charge_effect_id=effect.effect_id if execution else "", binding_id=effect.binding_id)
            if not g.allowed:
                return GuardDecision(False, f"grant_{g.reason.value}", f"the standing grant does not cover this: {g.reason.value}", pd)
        if execution:
            pd = self.policies.evaluate(**args, reserve=True)           # the slot is taken in the transaction that checked it
            if not pd.allowed:
                if lease:
                    self.standing.release(lease)
                elif effect.grant_id:
                    self.bindings.refund_use(effect.tenant, effect.grant_id, effect.effect_id)
                return GuardDecision(False, pd.code, pd.reason, pd)
        return GuardDecision(True, "ok", "", pd, lease_id=lease)

    def check_for_approval(self, effect: Effect) -> GuardDecision:
        return self.check(effect, execution=False)

    def check_before_send(self, effect: Effect) -> GuardDecision:
        return self.check(effect, execution=True)

    # The life of a standing reservation after the check: dispatch (re-reading revocation and the kill switch), then settle or give back.
    def begin_dispatch(self, effect: Effect, verdict: GuardDecision) -> GuardDecision:
        if not verdict.lease_id or self.standing is None:
            return verdict
        d = self.standing.begin_dispatch(effect, verdict.lease_id)
        return verdict if d.allowed else GuardDecision(False, d.code, d.reason, verdict.policy)

    def finished(self, effect: Effect, verdict: GuardDecision, kind: str) -> None:
        """``kind``: sent | rejected | unknown. A sent effect settles the reservation, a refusal returns it, an unknown outcome keeps it spent."""
        if not verdict.lease_id or self.standing is None:
            return
        if kind == "sent":
            self.standing.settle(verdict.lease_id)
        elif kind == "rejected":
            self.standing.not_executed(verdict.lease_id)
        else:
            self.standing.unknown(verdict.lease_id)

    def reconciled(self, effect: Effect, found: bool) -> None:
        """A reconcile found the effect at the provider (settle) or found no trace of it (return the allowance)."""
        if self.standing is not None and effect.grant_id:
            self.standing.reconciled(effect.effect_id, found)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS effects(
  effect_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, binding_id TEXT NOT NULL, provider TEXT NOT NULL, operation TEXT NOT NULL,
  idempotency_key TEXT NOT NULL, content_digest TEXT NOT NULL, effect TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('pending','sent','unknown_outcome','confirmed','failed')),
  attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, started_at REAL, finished_at REAL,
  provider_ref TEXT NOT NULL DEFAULT '', failure_code TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '',
  reconcile_attempts INTEGER NOT NULL DEFAULT 0, releases INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS effects_state ON effects(state, created_at);
CREATE TABLE IF NOT EXISTS effect_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, effect_id TEXT NOT NULL, at REAL NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL);
"""

Sender = Callable[[Effect, str], SendOutcome]
Lookup = Callable[[Effect], LookupResult]


class EffectOutbox:
    def __init__(self, path: str, *, clock: Callable[[], float] = time.time, require_guard: bool = False,
                 hooks: Optional[Callable[[str, str], None]] = None) -> None:
        self.clock = clock
        #: when True, :meth:`execute` and :meth:`run_pending` refuse to run without a guard (raising :class:`GuardRequired`)
        self.require_guard = require_guard
        #: ``hooks(point, effect_id)`` is called at each of ``HOOK_POINTS``; it is a test seam and does nothing by default
        self.hooks = hooks
        self._db = SqliteFile(path, _SCHEMA, what="effect outbox")

    def close(self) -> None:
        self._db.close()

    @staticmethod
    def provider_token(effect: Effect) -> str:
        """The idempotency token handed to the provider: stable per effect, scoped by tenant and binding."""
        return "aos-" + effect.effect_id[:40]

    # ── enqueue ──────────────────────────────────────────────────────────────────────────────────────
    def enqueue(self, effect: Effect) -> str:
        """Insert-if-absent. The same key with the same content is the same effect; with different content it is a conflict."""
        eid = effect.effect_id
        digest = effect.content_digest()
        body = json.dumps({"tenant": effect.tenant, "binding_id": effect.binding_id, "provider": effect.provider, "operation": effect.operation,
                           "idempotency_key": effect.idempotency_key, "payload": dict(effect.payload), "subject": effect.subject,
                           "channel": effect.channel, "purpose": effect.purpose, "template_class": effect.template_class,
                           "cost_minor": effect.cost_minor, "last_inbound_at": effect.last_inbound_at, "grant_id": effect.grant_id,
                           "message_class": effect.message_class, "content_flags": list(effect.content_flags), "cost_declared": effect.cost_declared},
                          sort_keys=True, default=str)
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO effects(effect_id,tenant,binding_id,provider,operation,idempotency_key,content_digest,effect,state,created_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?)", (eid, effect.tenant, effect.binding_id, effect.provider, effect.operation,
                                                             effect.idempotency_key, digest, body, PENDING, self.clock()))
            if cur.rowcount == 0:
                if c.execute("SELECT content_digest FROM effects WHERE effect_id=?", (eid,)).fetchone()["content_digest"] != digest:
                    raise IdempotencyConflict(f"idempotency key {effect.idempotency_key!r} was already used with different content")
            else:
                self._log(c, eid, "enqueued", "")
        return eid

    def _log(self, c, eid: str, event: str, detail: str) -> None:
        c.execute("INSERT INTO effect_log(effect_id,at,event,detail) VALUES(?,?,?,?)", (eid, self.clock(), event, detail[:300]))

    def get(self, effect_id: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM effects WHERE effect_id=?", (effect_id,)).fetchone()
        return dict(r) if r else None

    def list_ids(self, tenant: str, *, state: str = "", limit: int = 5000) -> List[str]:
        """Effect ids of the tenant, newest first, optionally of one state. Read-only."""
        with self._db.tx() as c:
            q, a = "SELECT effect_id FROM effects WHERE tenant=?", [tenant]
            if state:
                q, a = q + " AND state=?", a + [state]
            return [r["effect_id"] for r in c.execute(q + " ORDER BY created_at DESC, rowid DESC LIMIT ?", a + [int(limit)]).fetchall()]

    def effect_of(self, effect_id: str) -> Effect:
        row = self.get(effect_id)
        d = json.loads(row["effect"])
        return Effect(**d)

    def log(self, effect_id: str) -> List[dict]:
        with self._db.tx() as c:
            return [dict(r) for r in c.execute("SELECT at,event,detail FROM effect_log WHERE effect_id=? ORDER BY seq", (effect_id,)).fetchall()]

    def counts(self) -> Dict[str, int]:
        with self._db.tx() as c:
            rows = c.execute("SELECT state, COUNT(*) AS n FROM effects GROUP BY state").fetchall()
        out = {s: 0 for s in STATES}
        out.update({r["state"]: int(r["n"]) for r in rows})
        return out

    # ── execute ──────────────────────────────────────────────────────────────────────────────────────
    def execute(self, effect_id: str, sender: Sender, guard: Optional[OutboundGuard] = None) -> str:
        """Run one pending effect. Returns its state afterwards. An effect that is not ``pending`` is never run again."""
        if guard is None and self.require_guard:
            raise GuardRequired("this outbox runs nothing without a guard (consent, provider policy, binding, authorization)")
        now = self.clock()
        with self._db.tx() as c:                                     # 1. claim: committed before the provider is ever called
            cur = c.execute("UPDATE effects SET state='unknown_outcome', attempts=attempts+1, started_at=? WHERE effect_id=? AND state='pending'",
                            (now, effect_id))
            if cur.rowcount != 1:
                r = c.execute("SELECT state FROM effects WHERE effect_id=?", (effect_id,)).fetchone()
                return r["state"] if r else ""
            self._log(c, effect_id, "claimed", "")
        self._hook("claimed", effect_id)
        effect = self.effect_of(effect_id)
        if guard is not None:                                         # 2. the last-moment checks, after the claim and before the call
            verdict = guard.check_before_send(effect)
            if verdict.allowed:
                self._hook("reserved", effect_id)
                verdict = guard.begin_dispatch(effect, verdict)         # revocation / kill switch read again; the single-use door
            if not verdict.allowed:
                self._finish(effect_id, FAILED, failure_code=verdict.code, error=verdict.reason, event="blocked")
                return FAILED
            self._hook("dispatched", effect_id)
        else:
            verdict = None
        try:                                                          # 3. the call
            out = sender(effect, self.provider_token(effect))
        except DefiniteFailure as e:
            out = SendOutcome("rejected", error=str(e))
        except Exception as e:  # noqa: BLE001 - a timeout or crash after the request left means we do not know
            out = SendOutcome("unknown", error=f"{type(e).__name__}: {e}")
        self._hook("returned", effect_id)
        if guard is not None and verdict is not None:
            guard.finished(effect, verdict, out.kind)
        self._hook("settled", effect_id)
        if out.kind == "sent":
            self._finish(effect_id, SENT, provider_ref=out.provider_ref, event="sent")
            return SENT
        if out.kind == "rejected":
            self._finish(effect_id, FAILED, failure_code="rejected", error=out.error, event="rejected")
            return FAILED
        with self._db.tx() as c:                                      # unknown: stays unknown_outcome, never auto-retried
            c.execute("UPDATE effects SET last_error=? WHERE effect_id=?", (out.error[:200], effect_id))
            self._log(c, effect_id, "unknown", out.error)
        return UNKNOWN

    def _hook(self, point: str, effect_id: str) -> None:
        if self.hooks is not None:
            self.hooks(point, effect_id)

    def _finish(self, effect_id: str, state: str, *, provider_ref: str = "", failure_code: str = "", error: str = "", event: str) -> None:
        with self._db.tx() as c:
            c.execute("UPDATE effects SET state=?, finished_at=?, provider_ref=?, failure_code=?, last_error=? WHERE effect_id=? AND state IN ('unknown_outcome','sent')",
                      (state, self.clock(), provider_ref, failure_code, error[:200], effect_id))
            self._log(c, effect_id, event, failure_code or provider_ref)

    def run_pending(self, senders: Mapping[str, Sender], guard: Optional[OutboundGuard] = None, *, limit: int = 100) -> Dict[str, int]:
        """Execute ``pending`` effects only, oldest first. ``unknown_outcome`` rows are never touched here."""
        if guard is None and self.require_guard:
            raise GuardRequired("this outbox runs nothing without a guard (consent, provider policy, binding, authorization)")
        with self._db.tx() as c:
            ids = [(r["effect_id"], r["provider"]) for r in c.execute("SELECT effect_id, provider FROM effects WHERE state='pending' ORDER BY created_at, effect_id LIMIT ?", (limit,))]
        stats = {s: 0 for s in STATES}
        for eid, provider in ids:
            sender = senders.get(provider)
            if sender is None:
                continue
            stats[self.execute(eid, sender, guard)] += 1
        return stats

    # ── reconcile ────────────────────────────────────────────────────────────────────────────────────
    def reconcile(self, effect_id: str, lookup: Lookup, guard: Optional[OutboundGuard] = None) -> str:
        """Ask the provider what happened to an ``unknown_outcome`` (or confirm a ``sent``) effect. One lookup per call; at most one caller wins
        a given attempt. Returns the state afterwards. A terminal state is never looked up again."""
        with self._db.tx() as c:
            r = c.execute("SELECT state, reconcile_attempts FROM effects WHERE effect_id=?", (effect_id,)).fetchone()
            if r is None or r["state"] not in (UNKNOWN, SENT):
                return r["state"] if r else ""
            cur = c.execute("UPDATE effects SET reconcile_attempts=reconcile_attempts+1 WHERE effect_id=? AND reconcile_attempts=? AND state IN ('unknown_outcome','sent')",
                            (effect_id, r["reconcile_attempts"]))
            if cur.rowcount != 1:
                return r["state"]
            was = r["state"]
        try:
            res = lookup(self.effect_of(effect_id))
        except Exception as e:  # noqa: BLE001 - a failing lookup says nothing about the effect
            res = LookupResult(None, error=f"{type(e).__name__}: {e}")
        with self._db.tx() as c:
            if res.found is True:
                c.execute("UPDATE effects SET state='confirmed', finished_at=?, provider_ref=COALESCE(NULLIF(?,''),provider_ref), last_error='' "
                          "WHERE effect_id=? AND state IN ('unknown_outcome','sent')", (self.clock(), res.provider_ref, effect_id))
                self._log(c, effect_id, "confirmed", res.provider_ref)
                outcome, state = True, CONFIRMED
            elif res.found is False and was == UNKNOWN:
                c.execute("UPDATE effects SET state='failed', finished_at=?, failure_code='absent_at_reconcile', last_error='' WHERE effect_id=? AND state='unknown_outcome'",
                          (self.clock(), effect_id))
                self._log(c, effect_id, "absent_at_reconcile", "")
                outcome, state = False, FAILED
            else:
                outcome, state = None, ""
        if outcome is not None:
            if guard is not None:
                guard.reconciled(self.effect_of(effect_id), outcome)      # settle the standing reservation, or return the allowance
            return state
        with self._db.tx() as c:
            c.execute("UPDATE effects SET last_error=? WHERE effect_id=?", (res.error[:200] or "lookup inconclusive", effect_id))
            self._log(c, effect_id, "reconcile_inconclusive", res.error)
            return was

    def reconcile_pending(self, lookups: Mapping[str, Lookup], guard: Optional[OutboundGuard] = None) -> Dict[str, int]:
        """One reconcile attempt for every ``unknown_outcome`` effect whose provider has a lookup."""
        with self._db.tx() as c:
            rows = [(r["effect_id"], r["provider"]) for r in c.execute("SELECT effect_id, provider FROM effects WHERE state='unknown_outcome' ORDER BY created_at")]
        stats = {s: 0 for s in STATES}
        for eid, provider in rows:
            if provider in lookups:
                stats[self.reconcile(eid, lookups[provider], guard)] += 1
        return stats

    def release_for_retry(self, effect_id: str, *, actor: str, reason: str) -> bool:
        """A person's decision to try an effect again that a reconcile found absent. Recorded; only from ``failed`` with ``absent_at_reconcile``."""
        if not actor.strip() or not reason.strip():
            raise ValueError("a release needs who and why")
        with self._db.tx() as c:
            cur = c.execute("UPDATE effects SET state='pending', releases=releases+1, failure_code='', last_error='' "
                            "WHERE effect_id=? AND state='failed' AND failure_code='absent_at_reconcile'", (effect_id,))
            if cur.rowcount == 1:
                self._log(c, effect_id, "released_for_retry", f"{actor}: {reason}")
            return cur.rowcount == 1
