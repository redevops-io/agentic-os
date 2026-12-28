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
* only the customer asks for a grant, with their own consent; only a narrower grant replaces one, inside the calls its parent has left;
  the customer, the agent itself or a person of the tenant with a role revokes it. No agent mints, widens or approves anything
  (``runtime_contracts.delegation`` rules);
* the people the kernel relies on are checked against a role registry (the one the deployment passes, else the ``directory_identity``
  extension point): who sets or revokes a tenant's ceiling, who witnesses a support-verified consent, and a person of the tenant who
  revokes a customer's grant. Without a registry those operations are refused with ``missing_capability``; the customer's own
  operations (asking for, narrowing and revoking their grant) need none;
* one store serves ONE retailer: the tenant of its first ceiling. Every check of a second tenant (setting a ceiling, minting, opening the
  store, admitting a call) needs the ``multi_retailer_admin`` and ``cross_tenant_isolation`` extension points and their consent.

Every operation that reads state and then writes runs in one ``BEGIN IMMEDIATE`` transaction on the store, so two threads or two
processes on the same file see each other's writes before deciding.

Nothing here moves money: every ceiling forbids it, and a customer's agent can be granted only the customer-facing capabilities
(``principals.CUSTOMER_FACING``), each scoped by ``customer_ref`` and ``order_id``.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional

from agentic_os._platform import _acl
from agentic_os.overlays import Principal

from .contracts import GatewayPrincipal
from .delegation_contract import (
    DelegationCeiling, DelegationContractError, DelegationGrant, DelegationRevocation, ceiling_from_record, check_mint, check_narrow,
    evaluate_delegation, grant_from_record, is_agent_principal, may_revoke, revocation_from_record)
from .delegation_ports import MissingCapability, PersonRolePort, PortRefused, RoleRegistry
from .gateway import delegation_key
from .principals import CUSTOMER_AGENT, CUSTOMER_FACING, DELEGATED_CLIENT_PREFIX, DELEGATED_PREFIX

# re-exported: the readers used to live here
__all__ = ["AMOUNT_BEARING", "DelegationService", "ORDER_REF", "SERVICE_ID", "TOKEN_PREFIX", "ceiling_from_record", "ceiling_key",
           "grant_from_record", "roles_from_file"]

TOKEN_PREFIX = "cdg_"
#: the ``minted_by`` of every grant this service records: a grant naming anyone else is refused
SERVICE_ID = "delegation-service"
#: v1: every customer-facing action is scoped by the order(s) it concerns as well as the customer
ORDER_REF = "order_id"
#: the customer-facing actions that ask for money (a claim): under a capped grant they must state ``amount_minor`` (0 for none)
AMOUNT_BEARING = frozenset({"retail.claim.submit"})
_CEILING_LIFETIME_S = 10 * 366 * 86400
_MAX_TOKEN = 512


def ceiling_key(tenant: str, ceiling_id: str) -> str:
    return f"delegation-ceiling:{tenant}:{ceiling_id}"


def _ts(iso: str) -> float:
    at = datetime.fromisoformat(iso[:-1] + "+00:00" if iso.endswith(("Z", "z")) else iso)
    return at.astimezone(timezone.utc).timestamp()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _no_duplicate_keys(pairs: list) -> dict:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("a role registry names a tenant or a person twice")
    return dict(pairs)


def _posix_permissions() -> bool:
    """Whether POSIX owners and modes mean anything on this system. On Windows (``os.name == "nt"``) they do not: ``os.stat`` reports
    every directory as mode 0o777, a file's mode only mirrors its read-only attribute, and there are no user ids. There the same question
    is answered from the access control lists instead (:func:`_check_windows_acls`)."""
    return os.name != "nt"


def _owned_safely(st: os.stat_result) -> bool:
    """Owned by this process's user or by root (POSIX only; on Windows the owner is read from the security descriptor instead)."""
    geteuid = getattr(os, "geteuid", None)
    return geteuid is None or st.st_uid in (0, geteuid())


def _read_dacl(target: "str | int") -> str:
    """The owner and DACL, as SDDL, of a folder (a path) or of the open file (a descriptor). Windows only; elsewhere it raises."""
    from agentic_os._platform import _win32  # noqa: PLC0415 - the Windows API module imports only on Windows
    return _win32.owner_and_dacl_sddl_of_fd(target) if isinstance(target, int) else _win32.owner_and_dacl_sddl(target)


def _running_user() -> "tuple[str, Callable[[str], str]]":
    """The SID of the user this process runs as, and the resolver of SDDL abbreviations (Windows only; elsewhere it raises)."""
    from agentic_os._platform import _win32  # noqa: PLC0415
    return _win32.current_user_sid(), _win32.resolve_sid


def _check_windows_acls(path: str, target: str, fd: int) -> None:
    """Windows: the open file, and every folder above it, must not be changeable by anyone but this process's user, the system, the
    administrators or TrustedInstaller (``_acl.write_exposure_problem``; for a folder, nobody else may delete, rename or replace what it
    holds). Fail-closed: a security descriptor that cannot be read or parsed refuses the file."""
    def problem(what, directory):
        try:
            user, resolve = _running_user()
            return _acl.write_exposure_problem(_read_dacl(what), user, resolve, directory=directory)
        except Exception as e:  # noqa: BLE001 - anything that stops the check refuses the file
            return f"could not have its access control list read ({type(e).__name__}: {e})"
    why = problem(fd, False)
    if why:
        raise ValueError(f"{path}: the role registry {why} (resolved to {target})")
    d = os.path.dirname(target)
    while True:
        why = problem(d, True)
        if why:
            raise ValueError(f"{path}: the directory {d} above the role registry {why}")
        parent = os.path.dirname(d)
        if parent == d:
            return
        d = parent


def _check_directories(path: str, target: str) -> None:
    """Every directory above the resolved file: owned by this process's user or root, and not writable by its group or other users
    unless it is sticky (then nobody may rename over a file they do not own)."""
    d = os.path.dirname(target)
    while True:
        st = os.stat(d)
        if not _owned_safely(st):
            raise ValueError(f"{path}: the directory {d} above the role registry must be owned by this process's user or root")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not st.st_mode & stat.S_ISVTX:
            raise ValueError(f"{path}: the directory {d} above the role registry must not be writable by its group or other users")
        parent = os.path.dirname(d)
        if parent == d:
            return
        d = parent


def roles_from_file(path: str) -> Optional[RoleRegistry]:
    """A basic, local role registry from a JSON file ``{"<tenant>": {"<person id>": "<role>"}}``, read once; None for no path. Refused at
    start-up (``ValueError``) rather than read as "nobody has a role": a file that cannot be read or has another shape; a file (after every
    symbolic link is resolved) that its group or other users may write, since it says who may set a tenant's ceiling and who witnesses a
    customer's consent; a tenant or person named twice (JSON would let the later entry win silently).

    The file is opened first and the checks are made on the OPEN descriptor (``fstat``), which is then read: a file swapped in after the
    check is never the one read. Refused too: a file, or any directory above it, owned by another user than this process's or root (they
    could replace it); a directory above it that its group or other users may write, unless it is sticky (``/tmp``), where nobody may
    rename over another user's file.

    On Windows, which has no POSIX owners or modes (see :func:`_posix_permissions`), the owner and write checks of the file and of every
    directory above it are made on their access control lists instead (:func:`_check_windows_acls`; the file's is read from the open
    descriptor). Everything else is the same."""
    if not path:
        return None
    target = os.path.realpath(path)
    posix = _posix_permissions()
    if posix:
        _check_directories(path, target)
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)   # a FIFO swapped in does not block the open
             | getattr(os, "O_BINARY", 0))
    fd = os.open(target, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path}: a role registry is a regular file")
        if posix and st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ValueError(f"{path}: a role registry must not be writable by its group or other users (resolved to {target})")
        if posix and not _owned_safely(st):
            raise ValueError(f"{path}: a role registry must be owned by this process's user or root (resolved to {target})")
        if not posix:
            _check_windows_acls(path, target, fd)
        f = os.fdopen(fd, encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with f:
        raw = json.load(f, object_pairs_hook=_no_duplicate_keys)
    if not isinstance(raw, dict) or not all(isinstance(t, str) and isinstance(people, dict) for t, people in raw.items()) \
            or not all(isinstance(p, str) and isinstance(r, str) for people in raw.values() for p, r in people.items()):
        raise ValueError(f"{path}: a role registry is {{tenant: {{person id: role}}}}")
    table = {(p, t): r for t, people in raw.items() for p, r in people.items()}
    return lambda principal_id, tenant: table.get((principal_id, tenant), "")


def admin_roles_from_env(value: Optional[str]) -> "frozenset[str]":
    """The roles that may set or revoke a ceiling, from a comma-separated list (``AGENT_GATEWAY_DELEGATION_ADMIN_ROLES``). Unset or empty
    is the empty set: nobody may, until the roles are named."""
    return frozenset(r.strip() for r in (value or "").split(",") if r.strip())


class DelegationService:
    """Ceilings, grants, tokens and revocations of customer delegations, durable in SQLite (``path``), compiled into authority envelopes in
    ``envelopes`` (the gateway's own store: pass the ``AuthorityGuard``'s), with call usage read from ``ledger`` (the guard's ledger; needed
    to narrow a grant). ``roles`` is the deployment's role registry ``(principal_id, tenant) -> role``; ``admin_roles``, when given, are the
    roles that may set or revoke a ceiling (otherwise any role). Thread- and process-safe; every read is from the database, so a revocation
    by another process on the same files applies on the next call.

    Creating a service closes extension-point registration for the process (``delegation_extensions.seal``). Opening a store that holds
    more than one tenant needs the multi-retailer extension points, as setting it up did."""

    def __init__(self, path: str, envelopes: Any, *, clock: Callable[[], float] = time.time, ledger: Any = None,
                 roles: Optional[RoleRegistry] = None, admin_roles: Optional[Iterable[str]] = None) -> None:
        from . import delegation_extensions   # noqa: PLC0415
        delegation_extensions.seal()
        self.path, self.envelopes, self.clock, self.ledger = path, envelopes, clock, ledger
        self.role_registry = roles
        self.roles = PersonRolePort(roles)
        self.admin_roles = frozenset(r.strip() for r in admin_roles) if admin_roles is not None else None
        self._lock = threading.RLock()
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
        tenants = self._tenants()
        for t in sorted(tenants):                       # a store set up for several retailers opens only where that is still provided
            delegation_extensions.admit_retailers(t, tenants)

    # ── transactions and the one-retailer rule ──────────────────────────────────────────────────────────────
    @contextmanager
    def _tx(self) -> Iterator[None]:
        """One write transaction, taken before anything is read: other threads (the lock) and other processes (``BEGIN IMMEDIATE``)
        wait, so what was read is still true when the writes commit."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.rollback()
                raise
            self._db.commit()

    def _q(self, sql: str, args: tuple = ()) -> list:
        """A read on the shared connection, under the lock: one connection is never used by two threads at once."""
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _tenants(self) -> "set[str]":
        """Every tenant this store has held a ceiling for, revoked or not (a store is never re-homed to another retailer)."""
        return {r["tenant"] for r in self._q("SELECT DISTINCT tenant FROM ceilings")}

    def _one_retailer(self, tenant: str, *, administered_by: str = "") -> None:
        """Raises unless ``tenant`` is this store's only retailer or the multi-retailer extension points allow it (delegation_extensions)."""
        from .delegation_extensions import admit_retailers   # noqa: PLC0415
        admit_retailers(tenant, self._tenants(), administered_by=administered_by)

    def _tenant_served(self, tenant: str) -> bool:
        try:
            self._one_retailer(tenant)
        except PortRefused:
            return False
        return True

    # ── people ──────────────────────────────────────────────────────────────────────────────────────────
    def _role(self, principal_id: str, tenant: str) -> str:
        """The role the registry holds for a person at a tenant, "" for none. No registry: ``missing_capability``."""
        if not self.roles.configured:
            from .delegation_extensions import DIRECTORY_IDENTITY   # noqa: PLC0415
            raise MissingCapability(DIRECTORY_IDENTITY)
        return self.roles.role_of(principal_id, tenant)

    def _require_admin(self, principal_id: str, tenant: str, code: str) -> None:
        if not isinstance(principal_id, str) or not principal_id or is_agent_principal(principal_id):
            raise DelegationContractError(code, "a ceiling is set and revoked by a person of the tenant, never an agent")
        role = self._role(principal_id, tenant)
        if not role or (self.admin_roles is not None and role not in self.admin_roles):
            raise DelegationContractError(code, "a ceiling is set and revoked by a person of the tenant with an administrative role")

    # ── ceilings ────────────────────────────────────────────────────────────────────────────────────────
    def set_ceiling(self, ceiling: DelegationCeiling) -> str:
        """Store (or replace) a tenant's ceiling; ``ceiling.set_by`` must hold an administrative role at the tenant. A replaced ceiling has a
        new digest: every grant minted under the old one stops working (``ceiling_changed``) until the customer delegates again. A revoked
        ceiling's id is not reused (``ceiling_revoked``): set one with a new id.

        One store serves ONE retailer in the public kernel: a ceiling for a second tenant needs the ``multi_retailer_admin`` and
        ``cross_tenant_isolation`` extension points, both consenting (delegation_extensions.py); without them it is refused
        (``MissingCapability``), nothing stored."""
        from agentic_os.mission.authority import AuthorityEnvelope, AutonomyBudget, Grant   # noqa: PLC0415
        outside = sorted(set(ceiling.actions) - CUSTOMER_FACING)
        if outside:
            raise DelegationContractError("not_customer_facing", f"{outside} cannot be delegated by a customer")
        self._one_retailer(ceiling.tenant, administered_by=ceiling.set_by)     # reported first; checked again inside the transaction
        self._require_admin(ceiling.set_by, ceiling.tenant, "ceiling_not_permitted")
        now = self.clock()
        env = AuthorityEnvelope(
            tenant=ceiling.tenant, principal=f"tenant:{ceiling.tenant}", mission_id=ceiling_key(ceiling.tenant, ceiling.ceiling_id),
            goal="the most a customer of this tenant may delegate to an agent",
            grants=tuple(Grant(capability=a, max_tier=1) for a in ceiling.actions), forbidden=tuple(ceiling.forbidden),
            budget=AutonomyBudget(max_actions=int(ceiling.max_calls), max_children=1_000_000_000, max_depth=1, max_parallel=1),
            may_delegate=True, issued_at=now, expires_at=now + _CEILING_LIFETIME_S)
        with self._tx():
            self._one_retailer(ceiling.tenant, administered_by=ceiling.set_by)
            row = self._db.execute("SELECT revoked FROM ceilings WHERE tenant=? AND ceiling_id=?",
                                   (ceiling.tenant, ceiling.ceiling_id)).fetchone()
            if row is not None and row["revoked"]:
                raise DelegationContractError("ceiling_revoked", "a revoked ceiling's id is not reused; set a ceiling with a new id")
            self.envelopes.put(env)
            self._db.execute("INSERT INTO ceilings(tenant,ceiling_id,body,digest,revoked) VALUES(?,?,?,?,0) ON CONFLICT(tenant,ceiling_id) "
                             "DO UPDATE SET body=excluded.body, digest=excluded.digest",
                             (ceiling.tenant, ceiling.ceiling_id, json.dumps(ceiling.canonical_form(), sort_keys=True), ceiling.content_hash))
        return ceiling.content_hash

    def ceiling_state(self, tenant: str, ceiling_id: str) -> "tuple[Optional[DelegationCeiling], bool]":
        row = next(iter(self._q("SELECT body, revoked FROM ceilings WHERE tenant=? AND ceiling_id=?", (tenant, ceiling_id))), None)
        return (None, False) if row is None else (ceiling_from_record(json.loads(row["body"])), bool(row["revoked"]))

    def revoke_ceiling(self, tenant: str, ceiling_id: str, *, by: str) -> None:
        """A person of the tenant with an administrative role ends a ceiling, and with it every grant under it (the envelope chain check)."""
        self._require_admin(by, tenant, "revoke_not_permitted")
        with self._tx():
            self._db.execute("UPDATE ceilings SET revoked=1 WHERE tenant=? AND ceiling_id=?", (tenant, ceiling_id))
            self.envelopes.revoke(ceiling_key(tenant, ceiling_id))

    # ── grants ──────────────────────────────────────────────────────────────────────────────────────────
    def _kernel_rules(self, grant: DelegationGrant) -> DelegationCeiling:
        """The kernel's own rules for a grant about to be recorded, read inside the transaction that records it."""
        if grant.minted_by != SERVICE_ID:
            raise DelegationContractError("minted_by_mismatch", f"grants recorded here are minted by {SERVICE_ID}")
        self._one_retailer(grant.tenant)
        ceiling, revoked = self.ceiling_state(grant.tenant, grant.ceiling_id)
        if ceiling is None or revoked:
            raise DelegationContractError("no_ceiling", "the tenant has no current ceiling of that id")
        outside = sorted(set(grant.actions) - CUSTOMER_FACING)
        if outside:
            raise DelegationContractError("not_customer_facing", f"{outside} cannot be delegated by a customer")
        if not grant.resource(ORDER_REF):
            raise DelegationContractError("order_not_bound", f"a grant names the {ORDER_REF} values it covers")
        if not _ts(grant.expires_at) > self.clock():
            raise DelegationContractError("expired", "the grant has already expired")
        if self._db.execute("SELECT 1 FROM grants WHERE grant_id=?", (grant.grant_id,)).fetchone() \
                or self.envelopes.get(delegation_key(grant.grant_id)) is not None:
            raise DelegationContractError("duplicate_grant", "a grant with this id exists")
        return ceiling

    def _witness(self, grant: DelegationGrant) -> None:
        """A support-verified consent is witnessed by a person of the tenant: someone the registry holds a role for there."""
        w = grant.consent.witnessed_by
        if w and not self._role(w, grant.tenant):
            raise DelegationContractError("witness_not_tenant_person", "the witness of a support-verified consent is a person of the tenant")

    def _compile(self, grant: DelegationGrant) -> None:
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
        self._witness(grant)
        with self._tx():
            ceiling = self._kernel_rules(grant)
            check_mint(grant, ceiling, requested_by=requested_by)
            self._compile(grant)
            return self._store(grant)

    def calls_used(self, grant_id: str) -> int:
        """Calls the authority ledger has counted (or holds reserved) under a grant's envelope. No ledger: refused, never 0."""
        if self.ledger is None:
            raise DelegationContractError("usage_unavailable", "narrowing needs the authority ledger that counts the grant's calls")
        used = self.ledger.used(delegation_key(grant_id)) or {}
        return int(math.ceil(float(used.get("actions", 0.0))))

    def narrow(self, parent_id: str, child: DelegationGrant, *, requested_by: str) -> str:
        """Replace a live grant by a narrower one (the customer or the agent itself asks), inside the calls the parent has left. The parent
        ends at once, in the same transaction that checked it was live; a new token is returned. A revoked, expired or already narrowed
        parent is refused (``not_live``)."""
        with self._tx():
            parent = self.grant(parent_id)
            if parent is None or not self.live(parent_id):
                raise DelegationContractError("not_live", "only a live grant can be narrowed")
            ceiling = self._kernel_rules(child)
            check_narrow(parent, child, ceiling, requested_by=requested_by, parent_calls_used=self.calls_used(parent_id))
            self._compile(child)
            token = self._store(child)
            self._revoke_locked(parent, DelegationRevocation(parent_id, parent.tenant, requested_by, _iso(self.clock()), "narrowed"))
            return token

    def revoke(self, grant_id: str, *, revoked_by: Any, reason: str = "") -> None:
        """``revoked_by`` is a ``PrincipalRef`` (runtime_contracts.protocol.security) of the grant's tenant: the customer, the agent itself,
        or a person of the tenant the role registry holds a role for (``missing_capability`` without a registry). Every grant narrowed from
        this one (and from those) is revoked with it, so a narrowing that raced the revocation leaves nothing live. A proposal already
        submitted under the grant stays (it is the tenant's to decide); nothing further is accepted from the agent."""
        g = self.grant(grant_id)
        if g is None:
            raise DelegationContractError("no_grant", "no such grant")
        rid = getattr(revoked_by, "id", None)
        role = ""
        if (isinstance(rid, str) and rid not in (g.subject, g.principal_id) and not is_agent_principal(rid)
                and getattr(revoked_by, "kind", None) == "user" and getattr(revoked_by, "tenant", None) == g.tenant):
            role = self._role(rid, g.tenant)
        if not may_revoke(g, revoked_by, role=role):
            raise DelegationContractError("revoke_not_permitted",
                                          "only the customer, the agent itself or a person of the tenant with a role revokes")
        at = _iso(self.clock())
        with self._tx():
            self._revoke_locked(g, DelegationRevocation(grant_id, g.tenant, rid, at, reason[:500]))
            for child_id in self._descendants(grant_id):           # every narrowed form of it ends with it, whichever came first
                child = self.grant(child_id)
                if child is not None:
                    self._revoke_locked(child, DelegationRevocation(child_id, child.tenant, rid, at, f"grant {grant_id} revoked"))

    def _descendants(self, grant_id: str) -> "list[str]":
        out: "list[str]" = []
        todo = [grant_id]
        while todo:
            parent = todo.pop()
            for row in self._db.execute("SELECT grant_id FROM grants WHERE json_extract(body, '$.parent_grant_id')=?", (parent,)).fetchall():
                if row["grant_id"] not in out and row["grant_id"] != grant_id:
                    out.append(row["grant_id"])
                    todo.append(row["grant_id"])
        return out

    def _revoke_locked(self, g: DelegationGrant, rec: DelegationRevocation) -> None:
        self._db.execute("UPDATE grants SET revoked=1 WHERE grant_id=?", (g.grant_id,))
        self._db.execute("INSERT INTO revocations(grant_id, body) VALUES(?,?)", (g.grant_id, json.dumps(rec.canonical_form(), sort_keys=True)))
        self.envelopes.revoke(delegation_key(g.grant_id))

    def revocations(self, grant_id: str) -> "list[DelegationRevocation]":
        """Every revocation recorded for this grant, oldest first (the earliest one stands). Each is version-checked on read."""
        rows = self._q("SELECT body FROM revocations WHERE grant_id=? ORDER BY id", (grant_id,))
        return [revocation_from_record(json.loads(row["body"])) for row in rows]

    def grant(self, grant_id: str) -> Optional[DelegationGrant]:
        row = next(iter(self._q("SELECT body FROM grants WHERE grant_id=?", (grant_id,))), None)
        return None if row is None else grant_from_record(json.loads(row["body"]))

    def _state(self, grant_id: str) -> "tuple[Optional[DelegationGrant], Optional[DelegationCeiling], bool, bool]":
        row = next(iter(self._q("SELECT body, revoked FROM grants WHERE grant_id=?", (grant_id,))), None)
        if row is None:
            return None, None, True, True
        g = grant_from_record(json.loads(row["body"]))
        c, c_revoked = self.ceiling_state(g.tenant, g.ceiling_id)
        return g, c, bool(row["revoked"]) or self.envelopes.is_revoked(delegation_key(grant_id)), c_revoked

    def live(self, grant_id: str) -> bool:
        """Not revoked, its ceiling current and unrevoked and unchanged, its tenant served by this store, and now inside its validity
        window. A record that cannot be read is not live."""
        try:
            g, c, revoked, c_revoked = self._state(grant_id)
        except DelegationContractError:
            return False
        if g is None or c is None or revoked or c_revoked or g.ceiling_digest != c.content_hash or not self._tenant_served(g.tenant):
            return False
        return _ts(g.issued_at) <= self.clock() < _ts(g.expires_at)

    # ── the gateway's seams ─────────────────────────────────────────────────────────────────────────────
    def verify(self, token: str) -> Optional[GatewayPrincipal]:
        """A :class:`TokenVerifier`: a live grant's token -> its customer agent's principal; anything else (a malformed token, an unreadable
        grant) -> None. One indexed lookup by the token's digest."""
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or len(token) > _MAX_TOKEN:
            return None
        try:
            want = _digest(token)
        except UnicodeError:
            return None
        row = next(iter(self._q("SELECT grant_id FROM grants WHERE token_sha256=?", (want,))), None)
        if row is None or not self.live(row["grant_id"]):
            return None
        try:
            g = self.grant(row["grant_id"])
        except DelegationContractError:
            return None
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
        try:
            g = self.grant(gid)
        except DelegationContractError:
            return False
        return (g is not None and g.tenant == getattr(principal, "tenant", None) and permission in g.actions
                and permission in CUSTOMER_FACING and self.live(gid))

    def admit(self, gp: GatewayPrincipal, capability: str, arguments: Mapping[str, Any]) -> str:
        """The contract's evaluation of one call, against the grant as it is now. "" = admitted; otherwise ``delegation_<reason>``. The call limit
        is the envelope's (counted durably by the authority ledger), so it is not counted here."""
        gid = str(gp.delegation_id or "")
        if not gid or gp.subject != DELEGATED_PREFIX + gid:
            return "delegation_principal_mismatch"
        try:
            g, c, revoked, c_revoked = self._state(gid)
        except DelegationContractError:
            return "delegation_unreadable"
        if g is None or c is None:
            return "delegation_revoked"
        if gp.acting_for != g.subject or gp.tenant != g.tenant:
            return "delegation_principal_mismatch"
        if not self._tenant_served(g.tenant):
            return "delegation_missing_capability"
        if capability not in CUSTOMER_FACING:
            return "delegation_action_not_granted"
        d = evaluate_delegation(g, c, tenant=gp.tenant, action=capability, arguments=dict(arguments or {}), now=_iso(self.clock()),
                                revoked=revoked, ceiling_revoked=c_revoked, amount_required=capability in AMOUNT_BEARING)
        return "" if d.allowed else f"delegation_{d.reason.value}"

    def parties(self, requester: str) -> "frozenset[str]":
        """Who may NOT decide what this requester asked for, beyond any agent and the requester itself: the customer the agent acts for,
        and the person who witnessed the consent. A customer agent whose grant cannot be read: everyone (``{"*"}``), so nothing is decided."""
        if not str(requester).startswith(DELEGATED_PREFIX):
            return frozenset()
        try:
            g = self.grant(str(requester)[len(DELEGATED_PREFIX):])
        except DelegationContractError:
            g = None
        if g is None:
            return frozenset({"*"})
        return frozenset({g.subject, g.consent.consented_by, g.consent.witnessed_by} - {""})

    def may_approve(self, requester: str, approver: str) -> bool:
        """The contract's ``may_approve`` for a request a customer agent made; for any other requester only the agent and self rules."""
        from .principals import approval_refusal   # noqa: PLC0415
        if not str(requester).startswith(DELEGATED_PREFIX):
            return not approval_refusal(requester, approver)
        excluded = self.parties(requester)
        if "*" in excluded:
            return False
        from .principals import canonical_id   # noqa: PLC0415
        return (not approval_refusal("", approver) and canonical_id(approver) != canonical_id(requester)
                and canonical_id(approver) not in {canonical_id(x) for x in excluded})

    def install(self) -> "DelegationService":
        """Make this service the process's source for approval exclusions (``principals.approval_exclusions``)."""
        from . import principals   # noqa: PLC0415
        principals.set_approval_exclusions(self.parties)
        return self
