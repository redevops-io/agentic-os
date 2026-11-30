"""Connectivity bindings, standing grants, and credential resolution: no mode is privileged and nothing falls back on its own.

* :class:`BindingStore` keeps ``ConnectivityBinding`` records (provider, mode ``direct`` | ``self_hosted`` | ``managed``, credential
  *reference*, who holds it). The history is append-only. Under one ``binding_id`` the provider, mode, environment and tenant never
  change (a different provider, mode or environment is a different binding with a different id): that is what keeps consent and
  grants captured through one connection from being read as covering another.
* :class:`GrantStore` keeps ``StandingGrantTerms`` bound to a binding's authority fingerprint, their revocations and what they have
  spent. A grant that is evaluated against a binding that has changed answers ``binding_changed``.
* :func:`select_binding` never chooses between modes for a caller: with more than one candidate it refuses, and the caller names one.
* :func:`resolve_credential` reads the binding's own ``credential_ref`` and nothing else. If that fails it raises; it does not try the
  environment, another binding, or a metered service. The one exception is an explicit, per-call :class:`EnvFallback` the operator
  constructs on purpose; it is audited with a warning every time it is used.

This is the Community pattern for what the private enterprise service does with ``CONNECTIONS_ALLOW_ENV_SECRET_FALLBACK``: a fallback
exists only as an opt-in object carrying who authorized it, never as a default.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Callable, List, Mapping, Optional, Protocol

from runtime_contracts.integration import (
    ConnectivityBinding, ConnectivityMode, Environment, GrantDecision, GrantReason, HolderKind, StandingGrantTerms, evaluate_grant,
)
from runtime_contracts.integration._common import require_text

from ._sqlite import SqliteFile


class BindingChangeRefused(ValueError):
    """The change would make one binding id stand for a different connection. Create a new binding instead."""


class NoBinding(LookupError):
    pass


class AmbiguousBinding(LookupError):
    """More than one binding could serve the request and the caller did not say which. Nothing is chosen on the caller's behalf."""


class CredentialUnavailable(RuntimeError):
    """The binding's own credential could not be read. No other credential, binding or mode was tried."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS bindings(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, binding_id TEXT NOT NULL, provider TEXT NOT NULL, mode TEXT NOT NULL,
  environment TEXT NOT NULL, fingerprint TEXT NOT NULL, body TEXT NOT NULL, recorded_at REAL NOT NULL, actor TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS bindings_id ON bindings(tenant, binding_id, seq);
CREATE TABLE IF NOT EXISTS grants(
  grant_id TEXT NOT NULL, tenant TEXT NOT NULL, binding_id TEXT NOT NULL, body TEXT NOT NULL, recorded_at REAL NOT NULL, actor TEXT NOT NULL,
  PRIMARY KEY(tenant, grant_id));
CREATE TABLE IF NOT EXISTS grant_revocations(
  tenant TEXT NOT NULL, grant_id TEXT NOT NULL, recorded_at REAL NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(tenant, grant_id));
CREATE TABLE IF NOT EXISTS grant_usage(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, grant_id TEXT NOT NULL, operation TEXT NOT NULL, cost_minor INTEGER NOT NULL,
  effect_id TEXT NOT NULL, recorded_at REAL NOT NULL, UNIQUE(tenant, grant_id, effect_id));
"""


def _binding(body: str) -> ConnectivityBinding:
    d = json.loads(body)
    d.pop("version", None)
    d["mode"], d["holder_kind"], d["environment"] = ConnectivityMode(d["mode"]), HolderKind(d["holder_kind"]), Environment(d["environment"])
    return ConnectivityBinding(**d)


class BindingStore:
    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _SCHEMA, what="binding store")

    def close(self) -> None:
        self._db.close()

    # ── bindings ─────────────────────────────────────────────────────────────────────────────────────
    def put(self, binding: ConnectivityBinding, *, actor: str) -> bool:
        """Record ``binding`` as the current version of its id. Returns False when it is identical to the current one."""
        require_text(actor, what="actor")
        with self._db.tx() as c:
            cur = c.execute("SELECT body FROM bindings WHERE tenant=? AND binding_id=? ORDER BY seq DESC LIMIT 1", (binding.tenant, binding.binding_id)).fetchone()
            if cur is not None:
                old = _binding(cur["body"])
                for f in ("provider", "mode", "environment"):
                    if getattr(old, f) != getattr(binding, f):
                        raise BindingChangeRefused(f"binding {binding.binding_id}: {f} cannot change under one id ({getattr(old, f)} -> {getattr(binding, f)}); create a new binding")
                if old == binding:
                    return False
            c.execute("INSERT INTO bindings(tenant,binding_id,provider,mode,environment,fingerprint,body,recorded_at,actor) VALUES(?,?,?,?,?,?,?,?,?)",
                      (binding.tenant, binding.binding_id, binding.provider, binding.mode.value, binding.environment.value,
                       binding.authority_fingerprint(), json.dumps(binding.canonical_form(), sort_keys=True), self.clock(), actor))
        return True

    def get(self, tenant: str, binding_id: str) -> Optional[ConnectivityBinding]:
        with self._db.tx() as c:
            row = c.execute("SELECT body FROM bindings WHERE tenant=? AND binding_id=? ORDER BY seq DESC LIMIT 1", (tenant, binding_id)).fetchone()
        return _binding(row["body"]) if row else None

    def history(self, tenant: str, binding_id: str) -> List[ConnectivityBinding]:
        with self._db.tx() as c:
            rows = c.execute("SELECT body FROM bindings WHERE tenant=? AND binding_id=? ORDER BY seq", (tenant, binding_id)).fetchall()
        return [_binding(r["body"]) for r in rows]

    def list(self, tenant: str, provider: str = "") -> List[ConnectivityBinding]:
        with self._db.tx() as c:
            ids = [r[0] for r in c.execute("SELECT DISTINCT binding_id FROM bindings WHERE tenant=? ORDER BY binding_id", (tenant,)).fetchall()]
        out = [b for b in (self.get(tenant, i) for i in ids) if b is not None]
        return [b for b in out if not provider or b.provider == provider]

    # ── standing grants ──────────────────────────────────────────────────────────────────────────────
    def grant(self, terms: StandingGrantTerms, *, actor: str) -> bool:
        """Record a standing grant. The binding it names must exist and the terms must carry that binding's *current* fingerprint."""
        require_text(actor, what="actor")
        b = self.get(terms.tenant, terms.binding_id)
        if b is None:
            raise NoBinding(f"no binding {terms.binding_id} for tenant {terms.tenant}")
        if b.authority_fingerprint() != terms.binding_fingerprint:
            raise BindingChangeRefused("the grant was written against a different version of the binding")
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO grants(grant_id,tenant,binding_id,body,recorded_at,actor) VALUES(?,?,?,?,?,?)",
                            (terms.grant_id, terms.tenant, terms.binding_id, json.dumps(terms.canonical_form(), sort_keys=True), self.clock(), actor))
            return cur.rowcount == 1

    def get_grant(self, tenant: str, grant_id: str) -> Optional[StandingGrantTerms]:
        with self._db.tx() as c:
            return self._terms(c, tenant, grant_id)

    @staticmethod
    def _terms(c, tenant: str, grant_id: str) -> Optional[StandingGrantTerms]:
        row = c.execute("SELECT body FROM grants WHERE tenant=? AND grant_id=?", (tenant, grant_id)).fetchone()
        if row is None:
            return None
        d = json.loads(row["body"])
        d.pop("version", None)
        d["operations"] = tuple(d["operations"])
        return StandingGrantTerms(**d)

    def revoke_grant(self, tenant: str, grant_id: str, *, actor: str, reason: str = "") -> bool:
        require_text(actor, what="actor")
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO grant_revocations(tenant,grant_id,recorded_at,actor,reason) VALUES(?,?,?,?,?)",
                            (tenant, grant_id, self.clock(), actor, reason[:200]))
            return cur.rowcount == 1

    def grants(self, tenant: str, binding_id: str = "") -> List[StandingGrantTerms]:
        """Every terms grant of the tenant (oldest first), optionally for one connection. Read-only; a person's screen lists them."""
        with self._db.tx() as c:
            ids = [r["grant_id"] for r in c.execute("SELECT grant_id FROM grants WHERE tenant=? ORDER BY recorded_at, grant_id", (tenant,)).fetchall()]
            out = [self._terms(c, tenant, i) for i in ids]
        return [t for t in out if t is not None and (not binding_id or t.binding_id == binding_id)]

    def grant_revocation(self, tenant: str, grant_id: str) -> Optional[dict]:
        """``{at, actor, reason}`` when the grant was revoked, else None."""
        with self._db.tx() as c:
            r = c.execute("SELECT recorded_at, actor, reason FROM grant_revocations WHERE tenant=? AND grant_id=?", (tenant, grant_id)).fetchone()
        return {"at": r["recorded_at"], "actor": r["actor"], "reason": r["reason"]} if r else None

    def grant_recorded(self, tenant: str, grant_id: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT recorded_at, actor FROM grants WHERE tenant=? AND grant_id=?", (tenant, grant_id)).fetchone()
        return {"at": r["recorded_at"], "actor": r["actor"]} if r else None

    def grant_uses(self, tenant: str, grant_id: str) -> List[dict]:
        """What ran under the grant, oldest first: ``{effect_id, operation, cost_minor, at}``."""
        with self._db.tx() as c:
            return [{"effect_id": r["effect_id"], "operation": r["operation"], "cost_minor": int(r["cost_minor"]), "at": r["recorded_at"]}
                    for r in c.execute("SELECT effect_id, operation, cost_minor, recorded_at FROM grant_usage WHERE tenant=? AND grant_id=? ORDER BY seq", (tenant, grant_id))]

    def usage(self, tenant: str, grant_id: str) -> tuple:
        with self._db.tx() as c:
            return self._usage(c, tenant, grant_id)

    @staticmethod
    def _usage(c, tenant: str, grant_id: str) -> tuple:
        r = c.execute("SELECT COALESCE(SUM(cost_minor),0) AS s, COUNT(*) AS n FROM grant_usage WHERE tenant=? AND grant_id=?", (tenant, grant_id)).fetchone()
        return int(r["s"]), int(r["n"])

    def evaluate(self, tenant: str, grant_id: str, *, operation: str, cost_minor: int, at: Optional[float] = None,
                 charge_effect_id: str = "", binding_id: str = "") -> GrantDecision:
        """Whether the standing grant covers one more ``operation`` on its binding as that binding is NOW. An unknown grant is refused.
        With ``charge_effect_id`` the use is charged in the same transaction that checked the limits (idempotent per effect), so two
        concurrent sends cannot both spend the last of the budget; :meth:`refund_use` undoes the charge. ``binding_id`` is the connection the
        use is on: a grant never covers a use on a binding other than the one it was given for."""
        ts = self.clock() if at is None else at
        with self._db.tx() as c:
            terms = self._terms(c, tenant, grant_id)
            if terms is None:
                return GrantDecision(False, GrantReason.OPERATION_NOT_GRANTED)
            if binding_id and binding_id != terms.binding_id:      # the use is on another connection than the one the grant was given for
                return GrantDecision(False, GrantReason.BINDING_CHANGED)
            brow = c.execute("SELECT body FROM bindings WHERE tenant=? AND binding_id=? ORDER BY seq DESC LIMIT 1", (tenant, terms.binding_id)).fetchone()
            if brow is None:
                return GrantDecision(False, GrantReason.BINDING_CHANGED)
            revoked = c.execute("SELECT 1 FROM grant_revocations WHERE tenant=? AND grant_id=?", (tenant, grant_id)).fetchone() is not None
            already = bool(charge_effect_id) and c.execute("SELECT 1 FROM grant_usage WHERE tenant=? AND grant_id=? AND effect_id=?",
                                                           (tenant, grant_id, charge_effect_id)).fetchone() is not None
            spent, calls = self._usage(c, tenant, grant_id)
            if already:                                           # this effect's own earlier charge is not counted against it
                own = c.execute("SELECT cost_minor FROM grant_usage WHERE tenant=? AND grant_id=? AND effect_id=?", (tenant, grant_id, charge_effect_id)).fetchone()
                spent, calls = spent - int(own["cost_minor"]), calls - 1
            d = evaluate_grant(terms, _binding(brow["body"]), operation=operation, cost_minor=cost_minor, spent_minor=spent, calls_made=calls,
                               now=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)), revoked=revoked)
            if d.allowed and charge_effect_id and not already:
                c.execute("INSERT INTO grant_usage(tenant,grant_id,operation,cost_minor,effect_id,recorded_at) VALUES(?,?,?,?,?,?)",
                          (tenant, grant_id, operation, int(cost_minor), charge_effect_id, ts))
            return d

    def refund_use(self, tenant: str, grant_id: str, effect_id: str) -> None:
        with self._db.tx() as c:
            c.execute("DELETE FROM grant_usage WHERE tenant=? AND grant_id=? AND effect_id=?", (tenant, grant_id, effect_id))


def select_binding(store: BindingStore, tenant: str, provider: str, *, binding_id: str = "") -> ConnectivityBinding:
    """The binding to use. With ``binding_id`` that one (it must be for this provider). Without it there must be exactly one for the
    provider; with several (a direct and a managed one, say) the call is ambiguous and refused: the mode is never picked for the caller."""
    if binding_id:
        b = store.get(tenant, binding_id)
        if b is None or b.provider != provider:
            raise NoBinding(f"no binding {binding_id} for {provider}")
        return b
    cands = store.list(tenant, provider)
    if not cands:
        raise NoBinding(f"no binding for {provider}")
    if len(cands) > 1:
        raise AmbiguousBinding(f"{len(cands)} bindings for {provider}; name one: {sorted(b.binding_id for b in cands)}")
    return cands[0]


class SecretStore(Protocol):
    def get(self, ref: str) -> Optional[str]: ...


@dataclass(frozen=True)
class EnvFallback:
    """An explicit, audited permission to read ONE environment variable when a binding's own credential is missing. Never a default."""
    env_name: str
    authorized_by: str
    reason: str


def resolve_credential(binding: ConnectivityBinding, secrets: SecretStore, *, env_fallback: Optional[EnvFallback] = None,
                       audit: Optional[Callable[[dict], None]] = None, environ: Optional[Mapping[str, str]] = None) -> str:
    """The secret behind ``binding.credential_ref``. Raises :class:`CredentialUnavailable` if the store has none, unless an explicit
    :class:`EnvFallback` was passed, in which case the environment variable is read and an audit record with a warning is emitted."""
    value = secrets.get(binding.credential_ref)
    if value:
        return value
    if env_fallback is not None:
        env = os.environ if environ is None else environ
        v = env.get(env_fallback.env_name, "")
        if v:
            if audit is not None:
                audit({"event": "credential.env_fallback", "level": "warning", "binding_id": binding.binding_id, "provider": binding.provider,
                       "mode": binding.mode.value, "env_name": env_fallback.env_name, "authorized_by": env_fallback.authorized_by,
                       "reason": env_fallback.reason, "warning": "a deployment-held credential was used because the binding's own credential was missing"})
            return v
    raise CredentialUnavailable(f"binding {binding.binding_id} ({binding.provider}, {binding.mode.value}): its credential is not available; no other credential, binding or mode was tried")
