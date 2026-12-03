"""Standing authorization: an owner-written policy for routine, bounded outbound work, compiled into the existing ``AuthorityEnvelope``.

There is one authority mechanism in this repository (``agentic_os.mission.authority``: typed grants with resource selectors, call and
amount limits, a rate limit, an expiry, a revocation epoch, and atomic reservations in a durable ledger). This module adds no second
one. It **compiles** a :class:`StandingPolicy` (what the owner writes) into an ``AuthorityEnvelope`` (what the enforcement point
reads), keeps the policy and its audit trail, and adds the checks that an envelope cannot express: the connectivity binding, the
message class table, quiet hours, the recipient selector, the kill switch and the shadow mode.

What a policy says
    message classes (from one table of eligible routine classes), one channel, a recipient selector ("existing customers"), a bounded
    list of operations, ``max_calls``, an optional rate, a spend limit and a per-action cost cap in minor units, an expiry, quiet
    hours, and who wrote it. A policy that never expires, has no call bound, or names a class outside the table is refused.

What can never be standing
    * ``NEVER_AUTOMATIC`` classes (custom pricing, discounts, contractual commitments, disputes, sensitive financial matters, unusual
      promises): refused at compile time **and** at every execution, whatever the policy record says, and a deterministic content
      scan can only add a refusal (it never relaxes one).
    * Operations that are not verified in the connector registry, that need a human (``human_required``) or that map to the
      CRITICAL / MANDATORY tier (money, destruction, legal, security). A standing grant can stand in for an *ordinary* approval only.

How it is bound
    The compiled grants carry the binding's **authority fingerprint** as a resource selector, and the enforcement point re-reads the
    binding as it is *now* and puts its fingerprint in the action. Switching provider, mode, credential reference, credential holder,
    environment or endpoint changes the fingerprint, so the policy answers ``standing_binding_changed``: nothing transfers, a new policy
    with a new id (and a fresh spend ledger) has to be written against the new binding.

Where it is enforced
    ``OutboundGuard`` calls :meth:`StandingAuthorizer.authorize` at approval time (read-only) and at execution time (the call, spend and
    rate allowance is **reserved atomically** in the authority ledger, keyed by the effect, so two concurrent sends cannot both spend the
    last of the budget). Consent, provider policy (window, template class, quota, cost) and the binding are checked by the guard
    independently and *in addition*: a standing policy cannot loosen any of them, and no part of the user's context is an input here.
    Immediately before the provider call :meth:`begin_dispatch` re-reads revocation, kill switch, expiry and binding, and takes the
    single-use dispatch door; after the provider answered, the reservation is settled (sent), returned (definitely not done) or kept
    (unknown outcome, until reconciled).

Revocation and the kill switch are immediate (the next check reads them from the shared store), and every control event is appended to a
hash-chained log (:meth:`StandingStore.verify_chain`). Every allow and refusal is recorded with its code.

Shadow mode runs the same evaluation without reserving anything and records what *would* have been allowed, so an owner can see a
policy's effect before it authorizes anything; a shadow policy never authorizes a send.

Community edition: one tenant boundary per call, no per-user ACL, no tenant resolution. Whether a recipient belongs to the selector is
answered by a :class:`RecipientDirectory` the integrator supplies (this repository has no customer registry); with none, a policy with a
selector authorizes nothing.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Tuple

from agentic_os.mission.authority import (
    Action, AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Decision, Grant, Standing, Verdict,
)
from runtime_contracts.canonical import content_hash
from runtime_contracts.integration import ConnectivityBinding
from runtime_contracts.integration._common import (
    IntegrationContractError, instant, no_wildcard, require_ident, require_minor, require_text,
)

from ._sqlite import SqliteFile

CONTRACT = "standing-policy/v1"
MODE_ENFORCE, MODE_SHADOW = "enforce", "shadow"
#: the highest gateway RiskTier a standing grant may run unattended: CONSEQUENTIAL (an external message). CRITICAL is MANDATORY and never standing.
MAX_STANDING_TIER = 2


# ── the tables ───────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class RoutineClass:
    name: str
    purposes: Tuple[str, ...]            # the consent purposes this class may be sent under
    description: str


#: ONE table of the routine message classes a standing policy may cover. Nothing outside it is eligible.
ROUTINE_CLASSES: Dict[str, RoutineClass] = {c.name: c for c in (
    RoutineClass("acknowledgement", ("service", "support"), "We received your message or request."),
    RoutineClass("appointment_confirmation", ("appointment", "service"), "Confirming an appointment the person asked for or accepted."),
    RoutineClass("appointment_reminder", ("appointment", "service"), "Reminding the person of an appointment they hold."),
    RoutineClass("approved_quote_followup", ("quote", "service"), "Following up on a quote the owner already approved and sent."),
    RoutineClass("missing_info_request", ("service", "support", "appointment", "quote"), "Asking for a detail needed to proceed."),
    RoutineClass("agreed_action_reminder", ("service", "support", "appointment", "quote"), "Reminding the person of something they agreed to do."),
)}

#: Classes that are NEVER satisfied by a standing grant: a person decides each one.
NEVER_AUTOMATIC: Tuple[str, ...] = ("custom_pricing", "discount", "contractual_commitment", "dispute", "sensitive_financial", "unusual_promise")

#: a deterministic, conservative content scan: a match can only ADD a refusal. It is a backstop for a mislabelled message, not a classifier.
_NEVER_AUTOMATIC_PATTERNS: Dict[str, "re.Pattern[str]"] = {k: re.compile(v, re.IGNORECASE) for k, v in {
    "custom_pricing": r"custom(ised|ized)?\s+(price|pricing|rate)|special\s+pric|price\s+match|negotiat|our\s+best\s+price",
    "discount": r"discount|\d\s*%\s*off|percent\s+off|promo(tion)?\s+code|coupon|voucher|waive",
    "contractual_commitment": r"\bwe\s+(guarantee|commit|undertake)\b|binding\s+(agreement|offer)|legally\s+binding|warrant(y|ies)\b|exclusiv(e|ity)\b|\bsla\b",
    "dispute": r"dispute|chargeback|complain|legal\s+action|lawyer|solicitor|\bsue\b|liabilit",
    "sensitive_financial": r"overdue|collections?\b|\bdebt\b|bank\s+account|\biban\b|card\s+number|payment\s+(failed|declined)|tax\s+(id|number)",
    "unusual_promise": r"\bwe\s+promise\b|guaranteed?\b|no\s+matter\s+what|lifetime|100\s*%\s*(safe|sure|certain)|free\s+forever",
}.items()}

#: who a policy may address. The directory the integrator supplies answers whether a subject is in one of these.
#: ``inbound_leads``: people who contacted the business first (a verified form, ad lead or message): an enquiry they sent is the reason a routine reply is expected
RECIPIENT_SELECTORS: Tuple[str, ...] = ("existing_customers", "quote_recipients", "appointment_participants", "support_contacts", "inbound_leads")

#: consent purposes that are never routine: a standing policy cannot send under them.
NON_ROUTINE_PURPOSES: Tuple[str, ...] = ("marketing", "promotion", "advertising", "reactivation", "newsletter", "campaign")


def detect_never_automatic(payload: Mapping[str, Any], flags: Iterable[str] = (), *, message_class: str = "") -> Tuple[str, ...]:
    """The never-automatic classes this effect belongs to, from its declared class, its flags and a scan of its text. Only ever adds."""
    found: List[str] = []
    for f in (message_class, *flags):
        if f in NEVER_AUTOMATIC and f not in found:
            found.append(f)

    def texts(v: Any, depth: int = 0):
        if isinstance(v, str):
            yield v
        elif depth < 4 and isinstance(v, Mapping):
            for x in v.values():
                yield from texts(x, depth + 1)
        elif depth < 4 and isinstance(v, (list, tuple)):
            for x in v:
                yield from texts(x, depth + 1)

    blob = "\n".join(texts(payload))
    for name, rx in _NEVER_AUTOMATIC_PATTERNS.items():
        if name not in found and rx.search(blob):
            found.append(name)
    return tuple(found)


# ── operations ───────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class OperationInfo:
    operation: str
    tier: int                              # connector tier 0..4
    write: bool
    human_required: bool = False
    verified: bool = False

    @property
    def gateway_tier(self) -> int:
        from .tiers import gateway_tier   # noqa: PLC0415
        return int(gateway_tier(self.tier, write=self.write))


OperationLookup = Callable[[str, str], Optional[OperationInfo]]      # (provider, operation) -> info, or None when unknown


def registry_operation(provider: str, operation: str) -> Optional[OperationInfo]:
    """The connector registry's entry for ``operation`` on ``provider``; ``None`` when the registry does not know it (fail closed)."""
    from agentic_os.integrations.business.capabilities import ConnectorCapabilityStatus, connector_capability   # noqa: PLC0415
    c = connector_capability(provider, operation)
    if c.status in (ConnectorCapabilityStatus.UNKNOWN, ConnectorCapabilityStatus.UNSUPPORTED):
        return None
    return OperationInfo(operation, c.tier, c.write, c.human_required, c.status is ConnectorCapabilityStatus.VERIFIED)


class RecipientDirectory(Protocol):
    def member(self, tenant: str, subject: str, selector: str) -> bool: ...


class StaticDirectory:
    """A directory from a mapping ``selector -> subjects`` (tests and small deployments)."""

    def __init__(self, members: Mapping[str, Iterable[str]]) -> None:
        self._m = {k: {s.strip().lower() for s in v} for k, v in members.items()}

    def member(self, tenant: str, subject: str, selector: str) -> bool:
        return subject.strip().lower() in self._m.get(selector, set())


# ── the policy ───────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class QuietHours:
    start: str                 # "HH:MM" local time in ``timezone``; the window may wrap midnight
    end: str
    timezone: str              # an IANA name, e.g. "Europe/Berlin"

    def __post_init__(self) -> None:
        for v in (self.start, self.end):
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v or ""):
                raise IntegrationContractError(f"quiet hours time {v!r} must be HH:MM")
        if self.start == self.end:
            raise IntegrationContractError("quiet hours start and end must differ")
        self.zone()

    def zone(self):
        try:
            from zoneinfo import ZoneInfo   # noqa: PLC0415
            return ZoneInfo(self.timezone)
        except Exception:  # noqa: BLE001 - an unknown zone, or no tz database on this platform
            raise IntegrationContractError(f"quiet hours time zone {self.timezone!r} is not available") from None

    def contains(self, at: float) -> bool:
        local = datetime.fromtimestamp(at, timezone.utc).astimezone(self.zone())
        t = local.strftime("%H:%M")
        return (self.start <= t < self.end) if self.start < self.end else (t >= self.start or t < self.end)

    def canonical_form(self) -> dict:
        return {"start": self.start, "end": self.end, "timezone": self.timezone}


@dataclass(frozen=True)
class StandingPolicy:
    policy_id: str
    tenant: str
    binding_id: str
    binding_fingerprint: str                    # the binding's authority fingerprint when the owner wrote this
    channel: str
    recipient_selector: str
    message_classes: Tuple[str, ...]
    operations: Tuple[str, ...]
    max_calls: int                              # total over the policy's life
    spend_limit_minor: int                      # total spend over the policy's life (0: only free sends)
    currency: str
    expires_at: str                             # ISO 8601 with offset; a policy has no "never"
    granted_by: str
    per_action_cap_minor: Optional[int] = None  # the most one action may cost; default: the spend limit
    rate_calls: Optional[int] = None            # at most this many per ``rate_window_s``
    rate_window_s: int = 3600
    quiet_hours: Optional[QuietHours] = None
    mode: str = MODE_ENFORCE
    note: str = ""

    def __post_init__(self) -> None:
        for f in ("policy_id", "tenant", "binding_id", "granted_by"):
            require_ident(getattr(self, f), what=f)
        no_wildcard(self.channel, what="channel")
        require_ident(self.channel, what="channel")
        if self.recipient_selector not in RECIPIENT_SELECTORS:
            raise IntegrationContractError(f"recipient_selector must be one of {list(RECIPIENT_SELECTORS)}")
        if not str(self.binding_fingerprint).startswith("rcv1:"):
            raise IntegrationContractError("binding_fingerprint must be an rcv1 digest of the binding's authority scope")
        classes = tuple(sorted(set(self.message_classes)))
        if not classes:
            raise IntegrationContractError("a standing policy must name the message classes it covers")
        for c in classes:
            if c in NEVER_AUTOMATIC:
                raise IntegrationContractError(f"{c!r} is never automatic: a person decides each one")
            if c not in ROUTINE_CLASSES:
                raise IntegrationContractError(f"{c!r} is not an eligible routine class; eligible: {sorted(ROUTINE_CLASSES)}")
        object.__setattr__(self, "message_classes", classes)
        ops = tuple(sorted(set(self.operations)))
        if not ops:
            raise IntegrationContractError("a standing policy must list the operations it covers")
        for o in ops:
            no_wildcard(require_ident(o, what="operation"), what="operation")
        object.__setattr__(self, "operations", ops)
        if isinstance(self.max_calls, bool) or not isinstance(self.max_calls, int) or self.max_calls < 1:
            raise IntegrationContractError("max_calls must be a positive integer: a standing policy has a total bound")
        require_minor(self.spend_limit_minor, what="spend_limit_minor")
        if self.per_action_cap_minor is not None:
            require_minor(self.per_action_cap_minor, what="per_action_cap_minor")
        if not (isinstance(self.currency, str) and len(self.currency) == 3 and self.currency.isupper()):
            raise IntegrationContractError("currency must be a three-letter upper-case code")
        instant(self.expires_at, what="expires_at")
        if self.rate_calls is not None and (isinstance(self.rate_calls, bool) or not isinstance(self.rate_calls, int) or self.rate_calls < 1):
            raise IntegrationContractError("rate_calls must be a positive integer")
        if isinstance(self.rate_window_s, bool) or not isinstance(self.rate_window_s, int) or self.rate_window_s < 1:
            raise IntegrationContractError("rate_window_s must be a positive number of seconds")
        if self.mode not in (MODE_ENFORCE, MODE_SHADOW):
            raise IntegrationContractError("mode must be 'enforce' or 'shadow'")

    @classmethod
    def for_binding(cls, binding: ConnectivityBinding, **kw: Any) -> "StandingPolicy":
        return cls(tenant=binding.tenant, binding_id=binding.binding_id, binding_fingerprint=binding.authority_fingerprint(), **kw)

    @property
    def cap_minor(self) -> int:
        return self.spend_limit_minor if self.per_action_cap_minor is None else min(self.per_action_cap_minor, self.spend_limit_minor)

    def purposes(self) -> Tuple[str, ...]:
        return tuple(sorted({p for c in self.message_classes for p in ROUTINE_CLASSES[c].purposes}))

    @property
    def mission_id(self) -> str:
        return f"standing/{self.tenant}/{self.policy_id}"

    def canonical_form(self) -> dict:
        return {"version": CONTRACT, "policy_id": self.policy_id, "tenant": self.tenant, "binding_id": self.binding_id,
                "binding_fingerprint": self.binding_fingerprint, "channel": self.channel, "recipient_selector": self.recipient_selector,
                "message_classes": list(self.message_classes), "operations": list(self.operations), "max_calls": self.max_calls,
                "spend_limit_minor": self.spend_limit_minor, "currency": self.currency, "expires_at": self.expires_at,
                "granted_by": self.granted_by, "per_action_cap_minor": self.per_action_cap_minor, "rate_calls": self.rate_calls,
                "rate_window_s": self.rate_window_s, "quiet_hours": self.quiet_hours.canonical_form() if self.quiet_hours else None,
                "mode": self.mode, "note": self.note[:200]}

    @classmethod
    def from_canonical(cls, d: Mapping[str, Any]) -> "StandingPolicy":
        d = dict(d)
        d.pop("version", None)
        qh = d.pop("quiet_hours", None)
        d["quiet_hours"] = QuietHours(**qh) if qh else None
        d["message_classes"], d["operations"] = tuple(d["message_classes"]), tuple(d["operations"])
        return cls(**d)

    @property
    def digest(self) -> str:
        return content_hash(self.canonical_form())


class PolicyRefused(ValueError):
    """The policy cannot be compiled into a standing grant. ``code`` is stable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def compile_policy(policy: StandingPolicy, binding: ConnectivityBinding, operations: OperationLookup = registry_operation) -> AuthorityEnvelope:
    """Compile ``policy`` into an ``AuthorityEnvelope`` (pure; nothing is stored). Refuses what a standing grant must never cover."""
    if binding.tenant != policy.tenant or binding.binding_id != policy.binding_id:
        raise PolicyRefused("binding_mismatch", "the policy names a different binding")
    if binding.authority_fingerprint() != policy.binding_fingerprint:
        raise PolicyRefused("binding_changed", "the policy was written against a different version of the binding; write it again")
    expires = instant(policy.expires_at, what="expires_at").timestamp()
    tier = 0
    for op in policy.operations:
        info = operations(binding.provider, op)
        if info is None:
            raise PolicyRefused("operation_not_registered", f"{op} on {binding.provider} is not in the connector registry: refused rather than assumed")
        if not info.verified:
            raise PolicyRefused("operation_not_verified", f"{op} on {binding.provider} is not verified in the connector registry")
        if info.human_required or info.gateway_tier > MAX_STANDING_TIER:
            raise PolicyRefused("mandatory_tier", f"{op} needs a person each time (human required, or the CRITICAL tier): never standing")
        if not info.write:
            raise PolicyRefused("not_a_write", f"{op} is a read and needs no standing grant")
        tier = max(tier, info.gateway_tier)
    resources = (("binding_id", (policy.binding_id,)), ("binding_fingerprint", (policy.binding_fingerprint,)), ("channel", (policy.channel,)),
                 ("message_class", policy.message_classes), ("recipient_selector", (policy.recipient_selector,)),
                 ("purpose", policy.purposes()), ("currency", (policy.currency,)))
    grants = tuple(Grant(capability=op, resources=resources, max_tier=tier, amount_param="cost_minor", max_amount=float(policy.cap_minor),
                         max_total_amount=float(policy.spend_limit_minor), max_calls=policy.max_calls, rate_calls=policy.rate_calls,
                         rate_window_s=float(policy.rate_window_s)) for op in policy.operations)
    return AuthorityEnvelope(
        tenant=policy.tenant, principal=f"standing:{policy.policy_id}", mission_id=policy.mission_id,
        goal=f"routine {','.join(policy.message_classes)} on {policy.channel} to {policy.recipient_selector}", grants=grants,
        budget=AutonomyBudget(max_actions=policy.max_calls, max_parallel=1), may_delegate=False, policy_version=CONTRACT,
        issued_at=0.0, expires_at=expires)


# ── decisions ────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class StandingDecision:
    allowed: bool
    code: str = "ok"
    reason: str = ""
    policy_id: str = ""
    lease_id: str = ""
    shadow: bool = False                     # evaluated in shadow mode: never authorizes
    would_allow: Optional[bool] = None       # in shadow mode: what enforcement would have answered

    def canonical_form(self) -> dict:
        return {"allowed": self.allowed, "code": self.code, "reason": self.reason, "policy_id": self.policy_id, "shadow": self.shadow,
                "would_allow": self.would_allow}


def _no(code: str, reason: str, policy_id: str = "") -> StandingDecision:
    return StandingDecision(False, code, reason, policy_id)


# ── the store ────────────────────────────────────────────────────────────────────────────────────────────
_SCHEMA = """
CREATE TABLE IF NOT EXISTS standing_policies(
  tenant TEXT NOT NULL, policy_id TEXT NOT NULL, body TEXT NOT NULL, policy_digest TEXT NOT NULL, envelope_digest TEXT NOT NULL,
  mission_id TEXT NOT NULL, registered_at REAL NOT NULL, actor TEXT NOT NULL, PRIMARY KEY(tenant, policy_id));
CREATE TABLE IF NOT EXISTS standing_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, policy_id TEXT NOT NULL, event TEXT NOT NULL, actor TEXT NOT NULL,
  reason TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS standing_events_key ON standing_events(tenant, policy_id, event, seq);
CREATE TABLE IF NOT EXISTS standing_decisions(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, policy_id TEXT NOT NULL, effect_id TEXT NOT NULL, phase TEXT NOT NULL,
  outcome TEXT NOT NULL, code TEXT NOT NULL, cost_minor INTEGER NOT NULL, message_class TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS standing_decisions_key ON standing_decisions(tenant, policy_id, outcome);
""" + "".join(f"""
CREATE TRIGGER IF NOT EXISTS {t}_no_update BEFORE UPDATE ON {t} BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
CREATE TRIGGER IF NOT EXISTS {t}_no_delete BEFORE DELETE ON {t} BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
""" for t in ("standing_policies", "standing_events", "standing_decisions"))

ALL_POLICIES = "*"          # the policy id of a tenant-wide event (the tenant kill switch)


class StandingStore:
    """Policies, their control events (hash-chained) and every decision. Append-only; state is derived from the log."""

    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _SCHEMA, what="standing authorization store")

    def close(self) -> None:
        self._db.close()

    # events
    def _append(self, c, tenant: str, policy_id: str, event: str, actor: str, reason: str, detail: Mapping[str, Any]) -> None:
        last = c.execute("SELECT hash FROM standing_events ORDER BY seq DESC LIMIT 1").fetchone()
        prev = last["hash"] if last else "0" * 64
        at = self.clock()
        d = json.dumps(dict(detail), sort_keys=True, default=str)
        h = hashlib.sha256(json.dumps([prev, tenant, policy_id, event, actor, reason[:200], d, at], default=str).encode()).hexdigest()
        c.execute("INSERT INTO standing_events(tenant,policy_id,event,actor,reason,detail,at,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?)",
                  (tenant, policy_id, event, actor, reason[:200], d, at, prev, h))

    def append(self, tenant: str, policy_id: str, event: str, *, actor: str, reason: str = "", detail: Optional[Mapping[str, Any]] = None) -> None:
        require_text(actor, what="actor")
        with self._db.tx() as c:
            self._append(c, tenant, policy_id, event, actor, reason, detail or {})

    def events(self, tenant: str, policy_id: str = "") -> List[dict]:
        with self._db.tx() as c:
            q, a = "SELECT seq,policy_id,event,actor,reason,detail,at FROM standing_events WHERE tenant=?", [tenant]
            if policy_id:
                q, a = q + " AND policy_id=?", a + [policy_id]
            return [dict(r) for r in c.execute(q + " ORDER BY seq", a).fetchall()]

    def verify_chain(self) -> bool:
        """True when no control event was altered, removed or inserted (the triggers already refuse UPDATE and DELETE)."""
        with self._db.tx() as c:
            prev = "0" * 64
            for r in c.execute("SELECT * FROM standing_events ORDER BY seq").fetchall():
                h = hashlib.sha256(json.dumps([r["prev_hash"], r["tenant"], r["policy_id"], r["event"], r["actor"], r["reason"], r["detail"], r["at"]],
                                              default=str).encode()).hexdigest()
                if r["prev_hash"] != prev or h != r["hash"]:
                    return False
                prev = r["hash"]
        return True

    # policies
    def add_policy(self, policy: StandingPolicy, envelope: AuthorityEnvelope, *, actor: str) -> bool:
        require_text(actor, what="actor")
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO standing_policies(tenant,policy_id,body,policy_digest,envelope_digest,mission_id,registered_at,actor) "
                            "VALUES(?,?,?,?,?,?,?,?)", (policy.tenant, policy.policy_id, json.dumps(policy.canonical_form(), sort_keys=True), policy.digest,
                                                       envelope.digest(), policy.mission_id, self.clock(), actor))
            if cur.rowcount == 1:
                self._append(c, policy.tenant, policy.policy_id, "registered", actor, "", {"policy_digest": policy.digest, "envelope_digest": envelope.digest(),
                                                                                       "mode": policy.mode})
            return cur.rowcount == 1

    def policy(self, tenant: str, policy_id: str) -> Optional[StandingPolicy]:
        with self._db.tx() as c:
            r = c.execute("SELECT body FROM standing_policies WHERE tenant=? AND policy_id=?", (tenant, policy_id)).fetchone()
        return StandingPolicy.from_canonical(json.loads(r["body"])) if r else None

    def policies(self, tenant: str, binding_id: str = "") -> List[StandingPolicy]:
        with self._db.tx() as c:
            rows = c.execute("SELECT body FROM standing_policies WHERE tenant=? ORDER BY registered_at, policy_id", (tenant,)).fetchall()
        out = [StandingPolicy.from_canonical(json.loads(r["body"])) for r in rows]
        return [p for p in out if not binding_id or p.binding_id == binding_id]

    # derived state
    def _last(self, c, tenant: str, policy_id: str, events: Tuple[str, ...]) -> Optional[str]:
        r = c.execute(f"SELECT event FROM standing_events WHERE tenant=? AND policy_id=? AND event IN ({','.join('?' * len(events))}) "
                      "ORDER BY seq DESC LIMIT 1", (tenant, policy_id, *events)).fetchone()
        return r["event"] if r else None

    def state(self, tenant: str, policy_id: str) -> dict:
        """``{revoked, killed, tenant_killed, mode}`` as the log stands NOW (read by every check)."""
        with self._db.tx() as c:
            revoked = self._last(c, tenant, policy_id, ("revoked",)) is not None
            killed = self._last(c, tenant, policy_id, ("killed", "resumed")) == "killed"
            t_killed = self._last(c, tenant, ALL_POLICIES, ("killed", "resumed")) == "killed"
            m = c.execute("SELECT detail FROM standing_events WHERE tenant=? AND policy_id=? AND event IN ('registered','mode_set') ORDER BY seq DESC LIMIT 1",
                          (tenant, policy_id)).fetchone()
        return {"revoked": revoked, "killed": killed, "tenant_killed": t_killed, "mode": json.loads(m["detail"]).get("mode", MODE_ENFORCE) if m else MODE_ENFORCE}

    # decisions
    def record(self, tenant: str, policy_id: str, effect_id: str, phase: str, outcome: str, code: str, cost_minor: int, message_class: str) -> None:
        with self._db.tx() as c:
            c.execute("INSERT INTO standing_decisions(tenant,policy_id,effect_id,phase,outcome,code,cost_minor,message_class,at) VALUES(?,?,?,?,?,?,?,?,?)",
                      (tenant, policy_id, effect_id, phase, outcome, code, int(cost_minor), message_class, self.clock()))

    def decisions(self, tenant: str, policy_id: str, outcome: str = "") -> List[dict]:
        with self._db.tx() as c:
            q, a = "SELECT effect_id,phase,outcome,code,cost_minor,message_class,at FROM standing_decisions WHERE tenant=? AND policy_id=?", [tenant, policy_id]
            if outcome:
                q, a = q + " AND outcome=?", a + [outcome]
            return [dict(r) for r in c.execute(q + " ORDER BY seq", a).fetchall()]


# ── the authorizer ───────────────────────────────────────────────────────────────────────────────────────
_RULE_CODES = {"revoked": "standing_revoked", "expired": "standing_expired", "no_authority": "standing_no_authority", "rate_limit": "standing_rate_limit",
               "amount_over_limit": "standing_cost_cap_exceeded", "tier_over_grant": "standing_mandatory_tier", "forbidden": "standing_forbidden"}


def _limit_code(dec: Decision) -> str:
    """The stable code for a refusal by the authority guard (it names the counter that was full)."""
    if dec.rule in _RULE_CODES:
        return _RULE_CODES[dec.rule]
    named = " ".join((dec.reason or "", " ".join((dec.amendment or {}).get("extend_budget", {}) or {})))
    if ":amount" in named:
        return "standing_spend_exhausted"
    if ":calls" in named or "actions" in named:
        return "standing_call_limit"
    return f"standing_{dec.rule}"


class StandingAuthorizer:
    """Registers policies, decides whether one more effect is covered, and carries the reservation through dispatch and settlement."""

    def __init__(self, store: StandingStore, authority: AuthorityGuard, bindings: Any, *, directory: Optional[RecipientDirectory] = None,
                 operations: OperationLookup = registry_operation, clock: Callable[[], float] = time.time) -> None:
        self.store, self.authority, self.bindings, self.directory = store, authority, bindings, directory
        self.operations, self.clock = operations, clock

    # ── writing and controlling policies ─────────────────────────────────────────────────────────────
    def register(self, policy: StandingPolicy, *, actor: str) -> AuthorityEnvelope:
        """Compile and store a policy. The binding must exist and the policy must carry its current fingerprint."""
        b = self.bindings.get(policy.tenant, policy.binding_id)
        if b is None:
            raise PolicyRefused("no_binding", f"no binding {policy.binding_id} for tenant {policy.tenant}")
        env = compile_policy(policy, b, self.operations)
        now = self.clock()
        if env.expires_at <= now:
            raise PolicyRefused("already_expired", "the policy expires in the past")
        env = replace(env, issued_at=now, revocation_epoch=self.authority.envelopes.epoch(policy.tenant))
        if self.store.policy(policy.tenant, policy.policy_id) is not None or self.authority.envelopes.get(env.mission_id) is not None:
            raise PolicyRefused("policy_exists", f"policy {policy.policy_id} already exists: a changed policy is a new policy with a new id")
        self.authority.envelopes.put(env)
        self.store.add_policy(policy, env, actor=actor)
        return env

    def kill(self, tenant: str, policy_id: str = ALL_POLICIES, *, actor: str, reason: str = "") -> None:
        """The kill switch: effective on the very next check, reversible only by an explicit :meth:`resume`. ``policy_id='*'`` stops every policy of the tenant."""
        self.store.append(tenant, policy_id, "killed", actor=actor, reason=reason)

    def resume(self, tenant: str, policy_id: str = ALL_POLICIES, *, actor: str, reason: str = "") -> None:
        self.store.append(tenant, policy_id, "resumed", actor=actor, reason=reason)

    def revoke(self, tenant: str, policy_id: str, *, actor: str, reason: str = "") -> None:
        """Permanent. The authority envelope is revoked in the shared store, so every process refuses on its next check."""
        p = self.store.policy(tenant, policy_id)
        if p is None:
            raise KeyError(policy_id)
        self.authority.envelopes.revoke(p.mission_id)
        self.store.append(tenant, policy_id, "revoked", actor=actor, reason=reason)

    def set_mode(self, tenant: str, policy_id: str, mode: str, *, actor: str, reason: str = "") -> None:
        if mode not in (MODE_ENFORCE, MODE_SHADOW) or self.store.policy(tenant, policy_id) is None:
            raise ValueError("a registered policy and a mode of 'enforce' or 'shadow' are required")
        self.store.append(tenant, policy_id, "mode_set", actor=actor, reason=reason, detail={"mode": mode})

    # ── the decision ─────────────────────────────────────────────────────────────────────────────────
    def _static(self, effect: Any, policy: StandingPolicy, st: dict) -> Optional[StandingDecision]:
        """Everything that does not depend on the counters. ``None`` means every check passed."""
        pid = policy.policy_id
        if st["revoked"]:
            return _no("standing_revoked", "this standing authorization was revoked", pid)
        if st["tenant_killed"] or st["killed"]:
            return _no("standing_killed", "the kill switch is on", pid)
        now = self.clock()
        if instant(policy.expires_at, what="expires_at").timestamp() <= now:
            return _no("standing_expired", "this standing authorization has expired", pid)
        if effect.binding_id != policy.binding_id:
            return _no("standing_binding_changed", "the policy was given for another connection; nothing transfers between bindings", pid)
        b = self.bindings.get(policy.tenant, policy.binding_id)
        if b is None or b.authority_fingerprint() != policy.binding_fingerprint or b.provider != effect.provider:
            return _no("standing_binding_changed", "the connection changed (provider, mode, credential, holder, environment or endpoint): a fresh authorization is required", pid)
        if effect.operation not in policy.operations:
            return _no("standing_operation_not_granted", f"{effect.operation} is not among the policy's operations", pid)
        mc = getattr(effect, "message_class", "")
        hits = detect_never_automatic(effect.payload, getattr(effect, "content_flags", ()), message_class=mc)
        if hits:
            return _no("standing_never_automatic", f"never automatic: {', '.join(hits)}; a person decides this", pid)
        if not mc:
            return _no("standing_message_class_required", "a send under a standing policy must declare its message class", pid)
        if mc not in ROUTINE_CLASSES:
            return _no("standing_class_not_eligible", f"{mc!r} is not an eligible routine class", pid)
        if mc not in policy.message_classes:
            return _no("standing_class_not_granted", f"{mc!r} is not among the policy's message classes", pid)
        if effect.purpose in NON_ROUTINE_PURPOSES or effect.purpose not in ROUTINE_CLASSES[mc].purposes:
            return _no("standing_purpose_not_routine", f"consent purpose {effect.purpose!r} is not one a {mc} may be sent under", pid)
        info = self.operations(b.provider, effect.operation)
        if info is None or not info.verified or info.human_required or info.gateway_tier > MAX_STANDING_TIER:
            return _no("standing_mandatory_tier", f"{effect.operation} needs a person each time", pid)
        if effect.channel != policy.channel:
            return _no("standing_channel_not_granted", f"the policy covers {policy.channel}, not {effect.channel}", pid)
        if not effect.subject:
            return _no("standing_recipient_required", "a standing send needs a recipient to check against the selector", pid)
        if self.directory is None or not self.directory.member(policy.tenant, effect.subject, policy.recipient_selector):
            return _no("standing_recipient_not_selected", f"the recipient is not in {policy.recipient_selector}", pid)
        if policy.quiet_hours is not None and policy.quiet_hours.contains(now):
            return _no("standing_quiet_hours", "inside the policy's quiet hours", pid)
        return None

    def _action(self, effect: Any, policy: StandingPolicy, binding: ConnectivityBinding, cost_minor: int) -> Action:
        info = self.operations(binding.provider, effect.operation)
        tier = info.gateway_tier if info is not None else 3          # unknown fails closed to CRITICAL, which no standing grant covers
        return Action(capability=effect.operation, risk_tier=tier, side_effecting=True, arguments={
            "binding_id": binding.binding_id, "binding_fingerprint": binding.authority_fingerprint(), "channel": effect.channel,
            "message_class": effect.message_class, "recipient_selector": policy.recipient_selector, "purpose": effect.purpose,
            "currency": policy.currency, "cost_minor": cost_minor})

    def authorize(self, effect: Any, *, cost_minor: int, metered: bool = False, currency: str = "", execution: bool) -> StandingDecision:
        """Is ``effect`` (whose ``grant_id`` names a policy) covered by that standing authorization right now?

        ``cost_minor`` is the provider-policy price or the declared estimate; ``metered`` says the provider charges for it. With
        ``execution=False`` nothing is reserved. With ``execution=True`` the call, spend and rate allowance is reserved atomically
        (keyed by the effect, so a retry never counts twice); the caller must then :meth:`begin_dispatch`, and settle or release it."""
        phase = "execution" if execution else "approval"
        d = self._decide(effect, cost_minor, metered, currency, execution)
        self._audit(effect, phase, d, cost_minor, shadow=d.shadow)
        return d

    def preview(self, effect: Any, *, cost_minor: int, metered: bool = False, currency: str = "") -> StandingDecision:
        """The same answer as an approval-time :meth:`authorize`, for a screen: nothing is reserved and nothing is recorded."""
        return self._decide(effect, cost_minor, metered, currency, False)

    def _decide(self, effect: Any, cost_minor: int, metered: bool, currency: str, execution: bool) -> StandingDecision:
        policy = self.store.policy(effect.tenant, effect.grant_id)
        if policy is None:
            return _no("standing_no_policy", "no such standing authorization for this tenant", effect.grant_id)
        st = self.store.state(policy.tenant, policy.policy_id)
        d = self._static(effect, policy, st) or self._dynamic(effect, policy, cost_minor, metered, currency, execution and st["mode"] == MODE_ENFORCE)
        if st["mode"] == MODE_SHADOW and d.code not in ("standing_revoked", "standing_killed", "standing_expired"):
            return StandingDecision(False, "standing_shadow", "this policy is in shadow mode: it records what it would allow and authorizes nothing",
                                    policy.policy_id, shadow=True, would_allow=d.allowed)
        return d

    def _dynamic(self, effect: Any, policy: StandingPolicy, cost_minor: int, metered: bool, currency: str, reserve: bool) -> StandingDecision:
        pid = policy.policy_id
        if metered and not getattr(effect, "cost_declared", False) and cost_minor == 0:
            return _no("standing_cost_unknown", "the provider charges for this and its price is not known: a spend limit cannot be applied", pid)
        if cost_minor and currency and currency != policy.currency:
            return _no("standing_currency_mismatch", f"the cost is in {currency} but the policy's limits are in {policy.currency}", pid)
        b = self.bindings.get(policy.tenant, policy.binding_id)
        action = self._action(effect, policy, b, int(cost_minor))
        if reserve:
            dec = self.authority.authorize(policy.mission_id, policy.tenant, action, Standing(), lease_id=effect.effect_id,
                                           lease_meta={"kind": "standing", "policy_id": pid, "effect_id": effect.effect_id})
        else:
            dec = self.authority.check(policy.mission_id, policy.tenant, action)
            if dec.verdict is Verdict.ALLOW:
                dec = self._preview(policy, dec, cost_minor)
        if dec.verdict is not Verdict.ALLOW:
            code = _limit_code(dec)
            return _no(code, dec.reason or dec.rule, pid)
        return StandingDecision(True, "ok", "", pid, lease_id=effect.effect_id if reserve else "")

    def _preview(self, policy: StandingPolicy, dec: Decision, cost_minor: int) -> Decision:
        """Read-only: would one more call and this much spend fit? (The rate window is not previewed; it is enforced at execution.)"""
        used = self.authority.ledger.used(policy.mission_id)
        gi = dec.grant_index
        if used.get(f"g{gi}:amount", 0.0) + cost_minor > policy.spend_limit_minor + 1e-9:
            return Decision(Verdict.ESCALATE, "grant_limit", f"grant limit reached (g{gi}:amount)", {"extend_budget": {f"g{gi}:amount": True}}, dec.envelope_digest)
        if used.get(f"g{gi}:calls", 0.0) + 1 > policy.max_calls + 1e-9:
            return Decision(Verdict.ESCALATE, "grant_limit", f"grant limit reached (g{gi}:calls)", {"extend_budget": {f"g{gi}:calls": True}}, dec.envelope_digest)
        return dec

    def _audit(self, effect: Any, phase: str, d: StandingDecision, cost_minor: int, *, shadow: bool = False) -> None:
        outcome = ("shadow_allow" if d.would_allow else "shadow_deny") if shadow else ("allow" if d.allowed else "deny")
        self.store.record(effect.tenant, d.policy_id or effect.grant_id, effect.effect_id, phase, outcome, d.code, cost_minor, getattr(effect, "message_class", ""))

    def shadow_evaluate(self, effect: Any, *, cost_minor: int, metered: bool = False, currency: str = "") -> StandingDecision:
        """What this policy would have done, recorded, without reserving anything or authorizing anything. For the approval path of a
        send that a person is deciding: the owner can then see what a standing policy would have covered."""
        policy = self.store.policy(effect.tenant, effect.grant_id)
        if policy is None:
            return _no("standing_no_policy", "no such standing authorization for this tenant", effect.grant_id)
        st = self.store.state(policy.tenant, policy.policy_id)
        d = self._static(effect, policy, st) or self._dynamic(effect, policy, cost_minor, metered, currency, False)
        out = StandingDecision(False, d.code, d.reason, policy.policy_id, shadow=True, would_allow=d.allowed)
        self._audit(effect, "shadow", out, cost_minor, shadow=True)
        return out

    # ── dispatch and settlement (the reservation's life) ─────────────────────────────────────────────
    def begin_dispatch(self, effect: Any, lease_id: str) -> StandingDecision:
        """The last moment before the provider call: revocation, kill switch, expiry and the binding are read again, then the single-use
        dispatch door is taken. On any refusal the reservation is returned (the call provably did not leave)."""
        policy = self.store.policy(effect.tenant, effect.grant_id)
        if policy is None:
            self.authority.release(lease_id)
            return _no("standing_no_policy", "no such standing authorization for this tenant", effect.grant_id)
        d = self._static(effect, policy, self.store.state(policy.tenant, policy.policy_id))
        if d is not None:
            self.authority.release(lease_id)
            self._audit(effect, "dispatch", d, 0)
            return d
        if not self.authority.dispatch_once(lease_id):
            return _no("standing_lease_unavailable", "this reservation was already used or is gone", policy.policy_id)
        return StandingDecision(True, "ok", "", policy.policy_id, lease_id=lease_id)

    def release(self, lease_id: str) -> bool:
        """The call provably did not leave (before dispatch): the allowance is returned."""
        return self.authority.release(lease_id)

    def settle(self, lease_id: str) -> bool:
        return self.authority.settle(lease_id)

    def unknown(self, lease_id: str) -> bool:
        """The outcome is not known: the allowance stays spent until a reconcile says what happened."""
        return self.authority.unknown(lease_id)

    def reconciled(self, lease_id: str, executed: bool) -> bool:
        """A reconcile says what happened. A reservation that never reached the dispatch door (a crash between the reservation and the call) is
        still ``reserved``: if the provider has no trace of the effect it is simply returned; if the provider has it (it cannot, short of a
        door taken by another process) it is moved through the door and settled, so the spend is counted once."""
        state = self.authority.ledger.lease_state(lease_id)
        if state == "reserved":
            if not executed:
                return self.authority.release(lease_id)
            return self.authority.dispatch_once(lease_id) and self.authority.settle(lease_id)
        return self.authority.reconcile(lease_id, executed)

    def not_executed(self, lease_id: str) -> bool:
        """The provider definitely refused after the call left: the allowance is returned."""
        return self.authority.reconcile(lease_id, False)

    # ── reading ──────────────────────────────────────────────────────────────────────────────────────
    def status(self, tenant: str, policy_id: str) -> Optional[dict]:
        """What an owner needs to see about one policy: its state, what is left, and whether it needs to be written again."""
        p = self.store.policy(tenant, policy_id)
        if p is None:
            return None
        st = self.store.state(tenant, policy_id)
        used = self.authority.ledger.used(p.mission_id)
        spent = int(max((v for k, v in used.items() if k.endswith(":amount")), default=0.0))
        calls = int(max((v for k, v in used.items() if k.endswith(":calls")), default=0.0))
        b = self.bindings.get(tenant, p.binding_id)
        expired = instant(p.expires_at, what="expires_at").timestamp() <= self.clock()
        changed = b is None or b.authority_fingerprint() != p.binding_fingerprint
        state = ("revoked" if st["revoked"] else "killed" if (st["killed"] or st["tenant_killed"]) else "expired" if expired
                 else "needs_reauthorization" if changed else "shadow" if st["mode"] == MODE_SHADOW else "active")
        return {"policy_id": p.policy_id, "binding_id": p.binding_id, "state": state, "mode": st["mode"], "expires_at": p.expires_at,
                "message_classes": list(p.message_classes), "channel": p.channel, "recipient_selector": p.recipient_selector,
                "operations": list(p.operations), "calls_used": calls, "calls_left": max(0, p.max_calls - calls),
                "spent_minor": spent, "spend_left_minor": max(0, p.spend_limit_minor - spent), "currency": p.currency,
                "needs_reauthorization": changed, "quiet_hours": p.quiet_hours.canonical_form() if p.quiet_hours else None}

    def statuses_for_binding(self, tenant: str, binding_id: str) -> List[dict]:
        """The status of every standing policy written for one connection (for the provider status screen)."""
        return [x for x in (self.status(tenant, p.policy_id) for p in self.store.policies(tenant, binding_id)) if x is not None]

    def shadow_report(self, tenant: str, policy_id: str) -> dict:
        """What the policy would have done: counts by code and the spend and calls it would have used."""
        rows = [r for r in self.store.decisions(tenant, policy_id) if r["outcome"].startswith("shadow")]
        by: Dict[str, int] = {}
        for r in rows:
            by[r["code"]] = by.get(r["code"], 0) + 1
        allowed = {r["effect_id"]: r["cost_minor"] for r in rows if r["outcome"] == "shadow_allow"}
        return {"policy_id": policy_id, "evaluated": len({r["effect_id"] for r in rows}), "would_allow": len(allowed), "would_spend_minor": sum(allowed.values()),
                "by_code": by}
