"""Customer delegation: an agent acting under authority one customer of a tenant delegated to it.

The records are the ``runtime_contracts.delegation`` contracts (mirrored in ``delegation_contract`` until the pin moves). This module is the
kernel's enforcement of them, built on what the gateway already has rather than beside it:

* a tenant's :class:`DelegationCeiling` is stored as an authority envelope (``delegation-ceiling:<tenant>:<id>``) that may delegate one
  level; a customer's :class:`DelegationGrant` is compiled into an **attenuated child envelope** (``delegation:<grant_id>``) of it with
  ``AuthorityEnvelope.attenuate``. Narrowing, expiry, revocation, ceiling revocation (``chain_denial``) and per-call re-checking are
  therefore the existing ``mission-authority/v1`` mechanisms, against the same durable, hash-chained store;
* the customer's agent signs in with a ``cdg_`` bearer token (only its SHA-256 is kept) and becomes a
  :class:`~agentic_os.agent_gateway.contracts.GatewayPrincipal` ``agent:dlg:<grant_id>`` of kind ``customer_agent``, with the delegation id
  and the customer it acts for taken from the live grant, re-read on every call;
* only the customer asks for a grant, with their own consent; only a narrower grant replaces one; the customer, the agent itself or a
  person of the tenant revokes it. No agent mints, widens or approves anything (``runtime_contracts.delegation`` rules).

Nothing here moves money: every ceiling forbids it, and a customer's agent can be granted only the customer-facing capabilities
(``principals.CUSTOMER_FACING``), each scoped by ``customer_ref`` and ``order_id``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from agentic_os.overlays import Principal

from .contracts import GatewayPrincipal
from .delegation_contract import (
    ConsentEvidence, DelegationCeiling, DelegationContractError, DelegationGrant, DelegationRevocation, check_mint, check_narrow,
    evaluate_delegation, is_agent_principal, may_revoke)
from .gateway import delegation_key
from .principals import CUSTOMER_AGENT, CUSTOMER_FACING, DELEGATED_CLIENT_PREFIX, DELEGATED_PREFIX

TOKEN_PREFIX = "cdg_"
SERVICE_ID = "kernel-delegation-service"
#: v1: every customer-facing action is scoped by the order(s) it concerns as well as the customer
ORDER_REF = "order_id"
_CEILING_LIFETIME_S = 10 * 366 * 86400


def ceiling_key(tenant: str, ceiling_id: str) -> str:
    return f"delegation-ceiling:{tenant}:{ceiling_id}"


def _ts(iso: str) -> float:
    at = datetime.fromisoformat(iso[:-1] + "+00:00" if iso.endswith(("Z", "z")) else iso)
    return at.astimezone(timezone.utc).timestamp()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def grant_from_record(rec: Mapping[str, Any]) -> DelegationGrant:
    """A grant from its canonical form (as stored, or as another runtime sends it). An unknown version is refused."""
    if rec.get("version") != "delegation-grant/v1":
        raise DelegationContractError("unsupported_version", "only delegation-grant/v1 is read")
    c = dict(rec["consent"])
    return DelegationGrant(
        grant_id=rec["grant_id"], tenant=rec["tenant"], subject=rec["subject"], agent_client_id=rec["agent_client_id"],
        ceiling_id=rec["ceiling_id"], ceiling_digest=rec["ceiling_digest"], actions=tuple(rec["actions"]),
        resources=tuple((k, tuple(v)) for k, v in rec["resources"]), max_calls=rec["max_calls"], issued_at=rec["issued_at"],
        expires_at=rec["expires_at"], minted_by=rec["minted_by"], parent_grant_id=rec.get("parent_grant_id", ""),
        parent_digest=rec.get("parent_digest", ""), max_amount_minor=rec.get("max_amount_minor"), currency=rec.get("currency", ""),
        consent=ConsentEvidence(c["method"], c["consented_by"], c["consented_at"], c["evidence_ref"], c.get("witnessed_by", "")))


def ceiling_from_record(rec: Mapping[str, Any]) -> DelegationCeiling:
    if rec.get("version") != "delegation-ceiling/v1":
        raise DelegationContractError("unsupported_version", "only delegation-ceiling/v1 is read")
    return DelegationCeiling(ceiling_id=rec["ceiling_id"], tenant=rec["tenant"], actions=tuple(rec["actions"]),
                             max_lifetime_s=rec["max_lifetime_s"], max_calls=rec["max_calls"], set_by=rec["set_by"],
                             issued_at=rec["issued_at"], forbidden=tuple(rec["forbidden"]),
                             consent_methods=tuple(rec["consent_methods"]))


class DelegationService:
    """Ceilings, grants, tokens and revocations of customer delegations, durable in SQLite (``path``), compiled into authority envelopes in
    ``envelopes`` (the gateway's own store: pass the ``AuthorityGuard``'s). Thread-safe; every read is from the database, so a revocation by
    another process on the same files applies on the next call."""

    def __init__(self, path: str, envelopes: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.path, self.envelopes, self.clock = path, envelopes, clock
        self._lock = threading.Lock()
        from agentic_os import sqlite_open   # noqa: PLC0415
        self._db = sqlite_open.connect(path, check_same_thread=False, wal=path != ":memory:")
        self._db.row_factory = sqlite3.Row
        with self._db:
            self._db.execute("CREATE TABLE IF NOT EXISTS ceilings(tenant TEXT NOT NULL, ceiling_id TEXT NOT NULL, body TEXT NOT NULL,"
                             " digest TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(tenant, ceiling_id))")
            self._db.execute("CREATE TABLE IF NOT EXISTS grants(grant_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, body TEXT NOT NULL,"
                             " digest TEXT NOT NULL, token_sha256 TEXT UNIQUE, revoked INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL)")
            self._db.execute("CREATE TABLE IF NOT EXISTS revocations(id INTEGER PRIMARY KEY AUTOINCREMENT, grant_id TEXT NOT NULL,"
                             " body TEXT NOT NULL)")

    # ── ceilings ────────────────────────────────────────────────────────────────────────────────────────
    def set_ceiling(self, ceiling: DelegationCeiling) -> str:
        """Store (or replace) a tenant's ceiling. A replaced ceiling has a new digest: every grant minted under the old one stops working
        (``ceiling_changed``) until the customer delegates again.

        One store serves ONE retailer in the public kernel. A ceiling for a second tenant needs the ``multi_retailer_admin`` and
        ``cross_tenant_isolation`` extension points (delegation_extensions.py); without them it is refused (``MissingCapability``), nothing
        stored."""
        from agentic_os.mission.authority import AuthorityEnvelope, AutonomyBudget, Grant   # noqa: PLC0415
        outside = sorted(set(ceiling.actions) - CUSTOMER_FACING)
        if outside:
            raise DelegationContractError("not_customer_facing", f"{outside} cannot be delegated by a customer")
        others = {r["tenant"] for r in self._db.execute("SELECT DISTINCT tenant FROM ceilings").fetchall()} - {ceiling.tenant}
        if others:
            from .delegation_extensions import CROSS_TENANT_ISOLATION, MULTI_RETAILER_ADMIN, require   # noqa: PLC0415
            require(MULTI_RETAILER_ADMIN)
            require(CROSS_TENANT_ISOLATION)
        now = self.clock()
        env = AuthorityEnvelope(
            tenant=ceiling.tenant, principal=f"tenant:{ceiling.tenant}", mission_id=ceiling_key(ceiling.tenant, ceiling.ceiling_id),
            goal="the most a customer of this tenant may delegate to an agent",
            grants=tuple(Grant(capability=a, max_tier=1) for a in ceiling.actions), forbidden=tuple(ceiling.forbidden),
            budget=AutonomyBudget(max_actions=int(ceiling.max_calls), max_children=1_000_000_000, max_depth=1, max_parallel=1),
            may_delegate=True, issued_at=now, expires_at=now + _CEILING_LIFETIME_S)
        with self._lock, self._db:
            self.envelopes.put(env)
            self._db.execute("INSERT INTO ceilings(tenant,ceiling_id,body,digest,revoked) VALUES(?,?,?,?,0) ON CONFLICT(tenant,ceiling_id) "
                             "DO UPDATE SET body=excluded.body, digest=excluded.digest",
                             (ceiling.tenant, ceiling.ceiling_id, json.dumps(ceiling.canonical_form(), sort_keys=True), ceiling.content_hash))
        return ceiling.content_hash

    def ceiling_state(self, tenant: str, ceiling_id: str) -> "tuple[Optional[DelegationCeiling], bool]":
        row = self._db.execute("SELECT body, revoked FROM ceilings WHERE tenant=? AND ceiling_id=?", (tenant, ceiling_id)).fetchone()
        return (None, False) if row is None else (ceiling_from_record(json.loads(row["body"])), bool(row["revoked"]))

    def revoke_ceiling(self, tenant: str, ceiling_id: str, *, by: str) -> None:
        """A person of the tenant ends a ceiling, and with it every grant under it (the envelope chain check)."""
        if not by or is_agent_principal(by):
            raise DelegationContractError("revoke_not_permitted", "a ceiling is revoked by a person of the tenant")
        with self._lock, self._db:
            self._db.execute("UPDATE ceilings SET revoked=1 WHERE tenant=? AND ceiling_id=?", (tenant, ceiling_id))
            self.envelopes.revoke(ceiling_key(tenant, ceiling_id))

    # ── grants ──────────────────────────────────────────────────────────────────────────────────────────
    def _kernel_rules(self, grant: DelegationGrant, ceiling: Optional[DelegationCeiling], ceiling_revoked: bool) -> DelegationCeiling:
        if ceiling is None or ceiling_revoked:
            raise DelegationContractError("no_ceiling", "the tenant has no current ceiling of that id")
        outside = sorted(set(grant.actions) - CUSTOMER_FACING)
        if outside:
            raise DelegationContractError("not_customer_facing", f"{outside} cannot be delegated by a customer")
        if not grant.resource(ORDER_REF):
            raise DelegationContractError("order_not_bound", f"a grant names the {ORDER_REF} values it covers")
        if not _ts(grant.expires_at) > self.clock():
            raise DelegationContractError("expired", "the grant has already expired")
        return ceiling

    def _compile(self, grant: DelegationGrant):
        """The grant as an attenuated child of its ceiling's envelope: AuthorityEnvelope.attenuate refuses anything not covered."""
        from agentic_os.mission.authority import AuthorityError, AutonomyBudget, Grant   # noqa: PLC0415
        parent = self.envelopes.get(ceiling_key(grant.tenant, grant.ceiling_id))
        if parent is None:
            raise DelegationContractError("no_ceiling", "the ceiling's authority is not stored")
        grants = tuple(Grant(capability=a, resources=tuple(grant.resources), max_tier=1, max_calls=grant.max_calls) for a in grant.actions)
        try:
            env = parent.attenuate(mission_id=delegation_key(grant.grant_id), principal=DELEGATED_PREFIX + grant.grant_id, grants=grants,
                                   budget=AutonomyBudget(max_actions=grant.max_calls, max_parallel=1), goal="a customer's delegation",
                                   expires_at=_ts(grant.expires_at), may_delegate=False, now=_ts(grant.issued_at))
        except AuthorityError as e:
            raise DelegationContractError("outside_ceiling", str(e)) from None
        self.envelopes.put(env)

    def _store(self, grant: DelegationGrant) -> str:
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self._db.execute("INSERT INTO grants(grant_id,tenant,body,digest,token_sha256,revoked,created) VALUES(?,?,?,?,?,0,?)",
                         (grant.grant_id, grant.tenant, json.dumps(grant.canonical_form(), sort_keys=True), grant.content_hash,
                          _digest(token), self.clock()))
        return token

    def mint(self, grant: DelegationGrant, *, requested_by: str) -> str:
        """Record a new grant the customer asked for; returns its bearer token, once (only the SHA-256 is kept)."""
        ceiling, revoked = self.ceiling_state(grant.tenant, grant.ceiling_id)
        ceiling = self._kernel_rules(grant, ceiling, revoked)
        check_mint(grant, ceiling, requested_by=requested_by)
        with self._lock, self._db:
            if self._db.execute("SELECT 1 FROM grants WHERE grant_id=?", (grant.grant_id,)).fetchone():
                raise DelegationContractError("duplicate_grant", "a grant with this id exists")
            self._compile(grant)
            return self._store(grant)

    def narrow(self, parent_id: str, child: DelegationGrant, *, requested_by: str) -> str:
        """Replace a live grant by a narrower one (the customer or the agent itself asks). The parent ends at once; a new token is returned."""
        parent = self.grant(parent_id)
        if parent is None or not self.live(parent_id):
            raise DelegationContractError("not_live", "only a live grant can be narrowed")
        ceiling, revoked = self.ceiling_state(child.tenant, child.ceiling_id)
        ceiling = self._kernel_rules(child, ceiling, revoked)
        check_narrow(parent, child, ceiling, requested_by=requested_by)
        with self._lock, self._db:
            self._compile(child)
            token = self._store(child)
            self._revoke_locked(parent, DelegationRevocation(parent_id, parent.tenant, requested_by, _iso(self.clock()), "narrowed"))
            return token

    def revoke(self, grant_id: str, *, revoked_by: Any, reason: str = "") -> None:
        """``revoked_by`` is a ``PrincipalRef`` (runtime_contracts.protocol.security): the customer, the agent itself, or a person of the tenant.
        A proposal already submitted under the grant stays (it is the tenant's to decide); nothing further is accepted from the agent."""
        g = self.grant(grant_id)
        if g is None:
            raise DelegationContractError("no_grant", "no such grant")
        if not may_revoke(g, revoked_by):
            raise DelegationContractError("revoke_not_permitted", "only the customer, the agent itself or a person of the tenant revokes")
        with self._lock, self._db:
            self._revoke_locked(g, DelegationRevocation(grant_id, g.tenant, revoked_by.id, _iso(self.clock()), reason[:500]))

    def _revoke_locked(self, g: DelegationGrant, rec: DelegationRevocation) -> None:
        self._db.execute("UPDATE grants SET revoked=1 WHERE grant_id=?", (g.grant_id,))
        self._db.execute("INSERT INTO revocations(grant_id, body) VALUES(?,?)", (g.grant_id, json.dumps(rec.canonical_form(), sort_keys=True)))
        self.envelopes.revoke(delegation_key(g.grant_id))

    def revocations(self, grant_id: str) -> "list[DelegationRevocation]":
        """Every revocation recorded for this grant, oldest first (the earliest one stands)."""
        rows = self._db.execute("SELECT body FROM revocations WHERE grant_id=? ORDER BY id", (grant_id,)).fetchall()
        out = []
        for row in rows:
            d = json.loads(row["body"])
            out.append(DelegationRevocation(d["grant_id"], d["tenant"], d["revoked_by"], d["revoked_at"], d.get("reason", "")))
        return out

    def grant(self, grant_id: str) -> Optional[DelegationGrant]:
        row = self._db.execute("SELECT body FROM grants WHERE grant_id=?", (grant_id,)).fetchone()
        return None if row is None else grant_from_record(json.loads(row["body"]))

    def _state(self, grant_id: str) -> "tuple[Optional[DelegationGrant], Optional[DelegationCeiling], bool, bool]":
        row = self._db.execute("SELECT body, revoked FROM grants WHERE grant_id=?", (grant_id,)).fetchone()
        if row is None:
            return None, None, True, True
        g = grant_from_record(json.loads(row["body"]))
        c, c_revoked = self.ceiling_state(g.tenant, g.ceiling_id)
        return g, c, bool(row["revoked"]) or self.envelopes.is_revoked(delegation_key(grant_id)), c_revoked

    def live(self, grant_id: str) -> bool:
        """Not revoked, its ceiling current and unrevoked and unchanged, and now inside its validity window."""
        g, c, revoked, c_revoked = self._state(grant_id)
        if g is None or c is None or revoked or c_revoked or g.ceiling_digest != c.content_hash:
            return False
        return _ts(g.issued_at) <= self.clock() < _ts(g.expires_at)

    # ── the gateway's seams ─────────────────────────────────────────────────────────────────────────────
    def verify(self, token: str) -> Optional[GatewayPrincipal]:
        """A :class:`TokenVerifier`: a live grant's token -> its customer agent's principal; anything else -> None."""
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
            return None
        want = _digest(token)
        found = None
        for row in self._db.execute("SELECT grant_id, token_sha256 FROM grants").fetchall():
            if row["token_sha256"] and hmac.compare_digest(want, row["token_sha256"]):
                found = row["grant_id"]
        if found is None or not self.live(found):
            return None
        g = self.grant(found)
        return GatewayPrincipal(Principal(DELEGATED_PREFIX + g.grant_id, "service", ("customer_delegate",), g.tenant),
                                client_id=DELEGATED_CLIENT_PREFIX + g.grant_id, workspace=g.tenant,
                                scopes=tuple(sorted(set(g.actions) & CUSTOMER_FACING)), actor_kind=CUSTOMER_AGENT,
                                delegation_id=g.grant_id, acting_for=g.subject)

    def owns(self, principal: Any) -> bool:
        return str(getattr(principal, "id", "")).startswith(DELEGATED_PREFIX)

    def authorize(self, principal: Any, permission: str) -> bool:
        """Deny by default: only a customer agent's own live grant, and only a customer-facing permission."""
        pid = str(getattr(principal, "id", ""))
        if not pid.startswith(DELEGATED_PREFIX):
            return False
        gid = pid[len(DELEGATED_PREFIX):]
        g = self.grant(gid)
        return (g is not None and g.tenant == getattr(principal, "tenant", None) and permission in g.actions
                and permission in CUSTOMER_FACING and self.live(gid))

    def admit(self, gp: GatewayPrincipal, capability: str, arguments: Mapping[str, Any]) -> str:
        """The contract's evaluation of one call, against the grant as it is now. "" = admitted; otherwise ``delegation_<reason>``. The call limit
        is the envelope's (counted durably by the authority ledger), so it is not counted here."""
        gid = str(gp.delegation_id or "")
        if not gid or gp.subject != DELEGATED_PREFIX + gid:
            return "delegation_principal_mismatch"
        g, c, revoked, c_revoked = self._state(gid)
        if g is None or c is None:
            return "delegation_revoked"
        if gp.acting_for != g.subject or gp.tenant != g.tenant:
            return "delegation_principal_mismatch"
        if capability not in CUSTOMER_FACING:
            return "delegation_action_not_granted"
        d = evaluate_delegation(g, c, tenant=gp.tenant, action=capability, arguments=dict(arguments or {}), now=_iso(self.clock()),
                                revoked=revoked, ceiling_revoked=c_revoked)
        return "" if d.allowed else f"delegation_{d.reason.value}"

    def parties(self, requester: str) -> "frozenset[str]":
        """Who may NOT decide what this requester asked for, beyond any agent and the requester itself: the customer the agent acts for,
        and the person who witnessed the consent. A customer agent whose grant cannot be read: everyone (``{"*"}``), so nothing is decided."""
        if not str(requester).startswith(DELEGATED_PREFIX):
            return frozenset()
        g = self.grant(str(requester)[len(DELEGATED_PREFIX):])
        if g is None:
            return frozenset({"*"})
        return frozenset({g.subject, g.consent.consented_by, g.consent.witnessed_by} - {""})

    def may_approve(self, requester: str, approver: str) -> bool:
        """The contract's ``may_approve`` for a request a customer agent made; for any other requester only the agent and self rules."""
        if is_agent_principal(approver) or not approver or approver == requester:
            return False
        excluded = self.parties(requester)
        return "*" not in excluded and approver not in excluded

    def install(self) -> "DelegationService":
        """Make this service the process's source for approval exclusions (``principals.approval_exclusions``)."""
        from . import principals   # noqa: PLC0415
        principals.set_approval_exclusions(self.parties)
        return self


