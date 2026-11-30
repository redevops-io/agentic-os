"""Provider onboarding and status: for each connection, what is in place, what is missing, and what that means, as data a screen can show.

This is the data and the rules; there is no screen here. For every ``ConnectivityBinding`` it answers:

* are credentials present (a yes or a no; the value is never read into the answer, never stored, never returned);
* did the last connectivity check pass, **against what** (a simulator, a real service, the provider's sandbox, production) and when;
* which scopes are required, which the check reported as granted, which are missing;
* the account's verification status and each provider approval the account needs (business verification, template approval, a payment
  method, app review), with who said so (a connection check or the owner's own statement);
* which operations the provider policy supports, their tier, whether a standing authorization could ever cover them;
* what it costs (the provider's per-message cost classes; whether the *connectivity itself* is metered by someone);
* sandbox or production, and the connectivity mode (``direct`` | ``self_hosted`` | ``managed``: shown as a value, none preferred, no vendor assumed);
* the integration status class of the provider's claims (``fixture-tested``, ``real-service-tested``, ``provider-sandbox-tested``,
  ``production-verified``), read **only** from ``integration_status.yaml``: a passing check against a simulator never promotes anything;
* an honest ``setup`` section: one entry per missing prerequisite with a stable code, never a silent failure and never an invented "ready".

The product cannot do some of these steps for the person (Business Verification, template approval, a developer token, a payment method).
They appear as setup tasks with a state (``needed``, ``pending``, ``rejected``, ``unknown``) and who has to act.

No automatic fallback to paid connectivity. :meth:`ProviderStatusService.resolve_for_use` returns the binding the caller asked for or
raises :class:`SetupNeeded`; it moves to another binding only when the caller *names* it and, if that connection is metered by anyone
(a managed connection, a cost model), only under an explicit, unexpired, unrevoked :class:`PaidConnectivityAuthorization` that names exactly
this pair of bindings and carries a cost cap. Consent and standing authorizations do not follow a fallback: they have their own bindings.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Tuple

from runtime_contracts.integration import ConnectivityBinding, ConnectivityMode, Environment, HolderKind, ProviderPolicy, select_policy
from runtime_contracts.integration._common import instant, require_ident, require_minor, require_text

from ._sqlite import SqliteFile

STATUS_SCHEMA = "aos.provider-status/v1"
CLASS_RANK = {"fixture-tested": 0, "real-service-tested": 1, "provider-sandbox-tested": 2, "production-verified": 3}
#: what a connectivity check ran against, and which of them is evidence for which environment of the binding
PROBE_SOURCES = ("fixture", "simulator", "real_service", "provider_sandbox", "production")
_EVIDENCE_FOR = {Environment.SANDBOX: ("real_service", "provider_sandbox"), Environment.PRODUCTION: ("real_service", "production")}
APPROVAL_STATES = ("done", "pending", "rejected", "not_started")
_ALIASES = {"whatsapp_business": "meta", "messenger": "meta", "instagram": "meta"}      # webhook.ingress items are recorded under the Meta app


class SecretStore(Protocol):
    def get(self, ref: str) -> Optional[str]: ...


class EnvSecretStore:
    """Reads a credential *reference* as an environment variable name. Used only to learn whether one is present."""

    def __init__(self, environ: Optional[Mapping[str, str]] = None) -> None:
        self.environ = os.environ if environ is None else environ

    def get(self, ref: str) -> Optional[str]:
        return self.environ.get(ref) or None


@dataclass(frozen=True)
class ProbeResult:
    """What one connectivity check found. ``source`` says what it ran against; a simulator or fixture is never evidence of a real account."""
    status: str                                       # ok | failed | unreachable
    source: str                                       # one of PROBE_SOURCES
    detail: str = ""
    granted_scopes: Optional[Tuple[str, ...]] = None  # None: the check cannot tell
    account_verification: Optional[str] = None        # verified | pending | unverified | None (the check cannot tell)
    approvals: Mapping[str, str] = field(default_factory=dict)   # approval id -> state, when the check can confirm one

    def __post_init__(self) -> None:
        if self.status not in ("ok", "failed", "unreachable"):
            raise ValueError("status must be ok, failed or unreachable")
        if self.source not in PROBE_SOURCES:
            raise ValueError(f"source must be one of {PROBE_SOURCES}")


Probe = Callable[[ConnectivityBinding, str], ProbeResult]       # (binding, the credential it may use) -> result; never given the store


class SetupNeeded(RuntimeError):
    """The binding asked for is not ready. ``status`` is its setup section; nothing else was tried."""

    def __init__(self, binding_id: str, needed: List[dict]) -> None:
        super().__init__(f"binding {binding_id} needs setup: {', '.join(n['code'] for n in needed) or 'unknown'}")
        self.binding_id, self.needed = binding_id, needed


class FallbackRefused(RuntimeError):
    """A move to another binding that nobody authorized. ``code`` is stable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class PaidConnectivityAuthorization:
    """The owner's explicit permission to use a metered connection INSTEAD of another, once, for a bounded amount and time."""
    authorization_id: str
    tenant: str
    from_binding_id: str
    to_binding_id: str
    cost_cap_minor: int
    currency: str
    expires_at: str
    authorized_by: str

    def __post_init__(self) -> None:
        for f in ("authorization_id", "tenant", "from_binding_id", "to_binding_id", "authorized_by"):
            require_ident(getattr(self, f), what=f)
        require_minor(self.cost_cap_minor, what="cost_cap_minor")
        if not (isinstance(self.currency, str) and len(self.currency) == 3 and self.currency.isupper()):
            raise ValueError("currency must be a three-letter upper-case code")
        instant(self.expires_at, what="expires_at")
        if self.from_binding_id == self.to_binding_id:
            raise ValueError("an authorization names two different bindings")


def is_metered_connectivity(b: ConnectivityBinding) -> bool:
    """Whether someone meters the connection ITSELF (as opposed to the provider's own per-message fees, which belong to the account holder)."""
    return b.mode is ConnectivityMode.MANAGED or b.holder_kind is HolderKind.MANAGED_SERVICE or bool(b.cost_model_ref)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS probe_results(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, binding_id TEXT NOT NULL, fingerprint TEXT NOT NULL, checked_at REAL NOT NULL,
  actor TEXT NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS probe_key ON probe_results(tenant, binding_id, seq);
CREATE TABLE IF NOT EXISTS attestations(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, binding_id TEXT NOT NULL, item TEXT NOT NULL, state TEXT NOT NULL,
  actor TEXT NOT NULL, evidence_ref TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS attest_key ON attestations(tenant, binding_id, item, seq);
CREATE TABLE IF NOT EXISTS paid_authorizations(
  tenant TEXT NOT NULL, authorization_id TEXT NOT NULL, body TEXT NOT NULL, recorded_at REAL NOT NULL, PRIMARY KEY(tenant, authorization_id));
CREATE TABLE IF NOT EXISTS paid_revocations(tenant TEXT NOT NULL, authorization_id TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL,
  PRIMARY KEY(tenant, authorization_id));
CREATE TABLE IF NOT EXISTS paid_uses(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, authorization_id TEXT NOT NULL, use_id TEXT NOT NULL, cost_minor INTEGER NOT NULL,
  at REAL NOT NULL, UNIQUE(tenant, authorization_id, use_id));
""" + "".join(f"""
CREATE TRIGGER IF NOT EXISTS {t}_no_update BEFORE UPDATE ON {t} BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
CREATE TRIGGER IF NOT EXISTS {t}_no_delete BEFORE DELETE ON {t} BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
""" for t in ("probe_results", "attestations", "paid_authorizations", "paid_revocations", "paid_uses"))


def _redact(text: str, secret: str) -> str:
    out = text.replace(secret, "[redacted]") if secret else text
    return out[:200]


def _load_yaml(rel: str) -> dict:
    import yaml   # noqa: PLC0415
    return yaml.safe_load((Path(__file__).resolve().parent.parent / "integrations" / "business" / rel).read_text()) or {}


class ProviderStatusService:
    def __init__(self, path: str, bindings: Any, secrets: SecretStore, *, probes: Optional[Mapping[str, Probe]] = None,
                 policies: Optional[Iterable[ProviderPolicy]] = None, onboarding: Optional[Mapping[str, Any]] = None,
                 status_items: Optional[Iterable[Mapping[str, Any]]] = None, standing: Any = None,
                 clock: Callable[[], float] = time.time) -> None:
        from .provider_policy_table import load_provider_policies   # noqa: PLC0415
        self.bindings, self.secrets, self.probes, self.standing, self.clock = bindings, secrets, dict(probes or {}), standing, clock
        self.policies = tuple(policies) if policies is not None else load_provider_policies()
        self.onboarding = dict(onboarding) if onboarding is not None else dict(_load_yaml("connector_capabilities.yaml").get("provider_onboarding") or {})
        self.status_items = list(status_items) if status_items is not None else list(_load_yaml("integration_status.yaml").get("items") or [])
        self._db = SqliteFile(path, _SCHEMA, what="provider status store")

    def close(self) -> None:
        self._db.close()

    # ── recording ────────────────────────────────────────────────────────────────────────────────────
    def check(self, tenant: str, binding_id: str, *, actor: str) -> dict:
        """Run the provider's connectivity check once, record what it found, and return the binding's status. Without a credential no check
        runs (there is nothing to check with) and that is recorded as such."""
        require_text(actor, what="actor")
        b = self._binding(tenant, binding_id)
        secret = self.secrets.get(b.credential_ref) or ""
        probe = self.probes.get(b.provider)
        if not secret:
            body = {"status": "not_run", "reason": "credential_missing"}
        elif probe is None:
            body = {"status": "not_run", "reason": "no_check_available"}
        else:
            try:
                r = probe(b, secret)
                body = {"status": r.status, "source": r.source, "detail": _redact(r.detail, secret),
                        "granted_scopes": list(r.granted_scopes) if r.granted_scopes is not None else None,
                        "account_verification": r.account_verification, "approvals": {k: v for k, v in dict(r.approvals).items() if v in APPROVAL_STATES}}
            except Exception as e:  # noqa: BLE001 - a check that raised found the connection unusable, and says so without echoing a secret
                body = {"status": "failed", "source": "fixture", "detail": _redact(f"{type(e).__name__}: {e}", secret), "granted_scopes": None,
                        "account_verification": None, "approvals": {}, "raised": True}
        with self._db.tx() as c:
            c.execute("INSERT INTO probe_results(tenant,binding_id,fingerprint,checked_at,actor,body) VALUES(?,?,?,?,?,?)",
                      (tenant, binding_id, b.authority_fingerprint(), self.clock(), actor, json.dumps(body, sort_keys=True)))
        return self.status(tenant, binding_id)

    def attest(self, tenant: str, binding_id: str, item: str, state: str, *, actor: str, evidence_ref: str = "") -> None:
        """The owner states where one of the provider's approvals stands (the product cannot see inside the provider's console)."""
        b = self._binding(tenant, binding_id)
        require_text(actor, what="actor")
        known = {a["id"] for a in (self.onboarding.get(b.provider) or {}).get("approvals", [])}
        if item not in known:
            raise ValueError(f"{item!r} is not an approval of {b.provider}; known: {sorted(known)}")
        if state not in APPROVAL_STATES:
            raise ValueError(f"state must be one of {APPROVAL_STATES}")
        with self._db.tx() as c:
            c.execute("INSERT INTO attestations(tenant,binding_id,item,state,actor,evidence_ref,at) VALUES(?,?,?,?,?,?,?)",
                      (tenant, binding_id, item, state, actor, evidence_ref[:200], self.clock()))

    def _binding(self, tenant: str, binding_id: str) -> ConnectivityBinding:
        b = self.bindings.get(tenant, binding_id)
        if b is None:
            raise KeyError(binding_id)
        return b

    def _last_probe(self, tenant: str, b: ConnectivityBinding) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT body, checked_at, fingerprint FROM probe_results WHERE tenant=? AND binding_id=? ORDER BY seq DESC LIMIT 1",
                          (tenant, b.binding_id)).fetchone()
        if r is None:
            return None
        d = json.loads(r["body"])
        d["checked_at"] = r["checked_at"]
        d["stale"] = r["fingerprint"] != b.authority_fingerprint()        # the connection changed since: that check says nothing about it now
        return d

    def _attestations(self, tenant: str, binding_id: str) -> Dict[str, dict]:
        with self._db.tx() as c:
            rows = c.execute("SELECT item,state,actor,evidence_ref,at FROM attestations WHERE tenant=? AND binding_id=? ORDER BY seq", (tenant, binding_id)).fetchall()
        return {r["item"]: dict(r) for r in rows}

    # ── reading ──────────────────────────────────────────────────────────────────────────────────────
    def status(self, tenant: str, binding_id: str) -> dict:
        b = self._binding(tenant, binding_id)
        now = self.clock()
        onb = self.onboarding.get(b.provider) or {}
        pol = select_policy(self.policies, provider=b.provider, mode=b.mode)
        present = bool(self.secrets.get(b.credential_ref))
        probe = self._last_probe(tenant, b)
        att = self._attestations(tenant, binding_id)
        needed: List[dict] = []

        def need(code: str, label: str, state: str, detail: str, *, blocks=("sandbox", "production"), actor: str = "owner") -> None:
            needed.append({"code": code, "label": label, "state": state, "detail": detail, "blocks": list(blocks), "who_can_act": actor})

        if pol is None:
            need("provider_policy_missing", "No provider policy is recorded for this provider", "needed",
                 "Sends are refused until the provider's window, quota and cost rules are recorded; this is not something an account setting fixes.", actor="product")
        elif b.environment not in pol.environments:
            need("environment_not_supported", f"{b.environment.value} is not covered by the provider policy", "needed",
                 f"the policy covers {sorted(e.value for e in pol.environments)}", blocks=(b.environment.value,), actor="product")
        if not present:
            need("credential_missing", "No credential is stored for this connection", "needed", "Add the credential the connection refers to; its value is never shown here.")
        # the connectivity check
        conn: Dict[str, Any] = {"status": "not_checked", "checked_at": None, "source": None, "detail": "", "evidence_for_this_binding": False, "stale": False}
        if probe is not None:
            conn.update(status=probe["status"], checked_at=probe["checked_at"], source=probe.get("source"), detail=probe.get("detail") or probe.get("reason", ""),
                        stale=bool(probe["stale"]))
            conn["evidence_for_this_binding"] = bool(probe["status"] == "ok" and probe.get("source") in _EVIDENCE_FOR[b.environment] and not probe["stale"])
        if present:
            if b.provider not in self.probes:
                need("no_connectivity_check_available", "The product has no connectivity check for this provider", "unknown",
                     "Nothing here can confirm the connection works; confirm it in the provider's console. Until a check exists this stays unconfirmed.", actor="product")
            elif probe is None or probe["status"] == "not_run" or probe["stale"]:
                need("connectivity_not_checked", "The connection has not been checked", "needed", "Run the connectivity check." + (" The connection changed since the last check." if probe and probe["stale"] else ""))
            elif probe["status"] == "failed":
                need("connectivity_failed", "The last connectivity check failed", "needed", probe.get("detail", ""))
            elif probe["status"] == "unreachable":
                need("connectivity_unreachable", "The provider could not be reached", "needed", probe.get("detail", ""))
            elif not conn["evidence_for_this_binding"]:
                need("connectivity_unverified_against_real_service", "The only successful check ran against a " + str(probe.get("source")).replace("_", " "), "needed",
                     f"A {probe.get('source')} says nothing about a {b.environment.value} account; check against the real {b.environment.value} service.")
        # scopes
        required = list(onb.get("required_scopes") or [])
        granted = probe.get("granted_scopes") if probe and probe["status"] == "ok" and not probe["stale"] else None
        missing = [s for s in required if granted is not None and s not in granted]
        if required and present and granted is None and b.provider in self.probes:
            need("scopes_unverified", "Granted scopes have not been confirmed", "unknown", f"required: {', '.join(required)}")
        for s in missing:
            need(f"scope_missing:{s}", f"The scope {s} is not granted", "needed", "Grant it in the provider's console and run the check again.")
        # approvals and account verification
        approvals = []
        for a in onb.get("approvals") or []:
            state, who, ev, at = "not_started", "none", "", None
            if a["id"] in att:
                x = att[a["id"]]
                state, who, ev, at = x["state"], "owner_attested", x["evidence_ref"], x["at"]
            if probe and not probe["stale"] and a["id"] in (probe.get("approvals") or {}) and (at is None or probe["checked_at"] >= at):
                state, who, ev, at = probe["approvals"][a["id"]], "connection_check", "", probe["checked_at"]
            blocks = list(a.get("blocks") or [])
            approvals.append({"id": a["id"], "label": a["label"], "state": state if blocks or who != "none" else "conditional", "source": who,
                              "evidence_ref": ev or None, "recorded_at": at, "blocks": blocks, "note": a.get("note", "")})
            if blocks and state != "done":
                need(f"approval:{a['id']}", a["label"], "pending" if state == "pending" else ("rejected" if state == "rejected" else "needed"), a.get("note", ""),
                     blocks=blocks, actor="provider_review" if state == "pending" else "owner")
        if is_metered_connectivity(b) and not b.cost_model_ref:
            need("metering_terms_missing", "This connection is metered by its operator but no cost terms are recorded", "needed",
                 "Record the cost terms so a spend limit can be applied.")
        ready = {e: not any(e in n["blocks"] for n in needed) for e in ("sandbox", "production")}
        return {
            "schema": STATUS_SCHEMA, "as_of": now,
            "binding": {"binding_id": b.binding_id, "tenant": b.tenant, "provider": b.provider, "display_name": onb.get("display_name") or b.provider,
                        "connectivity_mode": b.mode.value, "environment": b.environment.value, "holder_kind": b.holder_kind.value,
                        "base_url": b.base_url or None, "authority_fingerprint": b.authority_fingerprint()[:20]},
            "credentials": {"present": present, "holder_kind": b.holder_kind.value},
            "connectivity": conn,
            "scopes": {"required": required, "granted": list(granted) if granted is not None else None, "missing": missing, "known": bool(required) or bool(onb),
                       "note": onb.get("scopes_note", "")},
            "account": {"verification": (probe.get("account_verification") if probe and not probe["stale"] and probe.get("account_verification") else "unknown"),
                        "source": "connection_check" if probe and not probe["stale"] and probe.get("account_verification") else "none"},
            "approvals": approvals,
            "operations": self._operations(b, pol),
            "costs": self._costs(b, pol),
            "environment": {"binding": b.environment.value, "provider_policy_covers": sorted(e.value for e in pol.environments) if pol else [],
                            "sandbox_available": (onb.get("sandbox") or {}).get("available"), "sandbox_note": (onb.get("sandbox") or {}).get("note", "")},
            "capability_class": self._class(b.provider),
            "standing_authorizations": self.standing.statuses_for_binding(tenant, b.binding_id) if self.standing is not None and hasattr(self.standing, "statuses_for_binding") else [],
            "setup": {"state": "ready" if ready[b.environment.value] else "setup_needed", "ready_for": ready, "needed": needed},
        }

    def statuses(self, tenant: str) -> List[dict]:
        return [self.status(tenant, b.binding_id) for b in self.bindings.list(tenant)]

    def catalog(self) -> List[dict]:
        """What each known provider needs of an account, before any connection exists: the first screen of an onboarding flow."""
        out = []
        for name in sorted(set(self.onboarding) | {p.provider for p in self.policies}):
            onb = self.onboarding.get(name) or {}
            pols = [p for p in self.policies if p.provider == name]
            out.append({"provider": name, "display_name": onb.get("display_name") or name, "required_scopes": list(onb.get("required_scopes") or []),
                        "scopes_note": onb.get("scopes_note", ""), "approvals": list(onb.get("approvals") or []), "sandbox": onb.get("sandbox"),
                        "operations": sorted({o for p in pols for o in p.supported_operations}),
                        "environments": sorted({e.value for p in pols for e in p.environments}), "capability_class": self._class(name),
                        "connectivity_modes": [m.value for m in ConnectivityMode],        # all three, in enum order: none is preferred
                        "has_connectivity_check": name in self.probes, "channels": list(onb.get("channels") or [])})
        return out

    def _operations(self, b: ConnectivityBinding, pol: Optional[ProviderPolicy]) -> List[dict]:
        from .standing_authorization import MAX_STANDING_TIER, registry_operation   # noqa: PLC0415
        out = []
        for op in (pol.supported_operations if pol else ()):
            info = registry_operation(b.provider, op)
            row = {"operation": op, "in_registry": info is not None, "tier": info.tier if info else None, "write": info.write if info else None,
                   "verified_in_registry": info.verified if info else False, "human_required": info.human_required if info else None}
            row["approval"] = None
            if info is not None:
                from .tiers import approval_policy_for   # noqa: PLC0415
                row["approval"] = approval_policy_for(info.tier, write=info.write, human_required=info.human_required).value
            row["standing_eligible"] = bool(info and info.verified and info.write and not info.human_required and info.gateway_tier <= MAX_STANDING_TIER)
            out.append(row)
        return out

    def _costs(self, b: ConnectivityBinding, pol: Optional[ProviderPolicy]) -> dict:
        c: Dict[str, Any] = {"provider_fees": None, "connectivity": {"metered": is_metered_connectivity(b), "mode": b.mode.value, "cost_model_ref": b.cost_model_ref or None}}
        if pol is not None:
            c["provider_fees"] = {"currency": pol.cost.currency, "metered_by": pol.cost.metered_by.value, "default_cost_minor": pol.cost.default_cost_minor,
                                  "template_classes": [{"name": t.name, "cost_minor": t.cost_minor} for t in pol.template_classes],
                                  "note": "a price the provider publishes per country or tier is not carried here; a stated 0 means 'not carried' for a metered provider"
                                  if pol.cost.metered_by.value != "none" else "no per-call fee from the provider"}
        return c

    def _class(self, provider: str) -> dict:
        items = [i for i in self.status_items if i.get("provider") == provider or (i.get("provider") == _ALIASES.get(provider) and i.get("aspect") == "webhook.ingress")]
        shared = [i for i in self.status_items if i.get("provider") == "*"]
        rows = [{"aspect": i["aspect"], "class": i["class"], "note": i.get("note", "")} for i in items]
        low = min((CLASS_RANK[r["class"]] for r in rows), default=None)
        return {"overall": next((k for k, v in CLASS_RANK.items() if v == low), "none-recorded"), "aspects": rows,
                "shared_foundation": sorted({i["class"] for i in shared}), "source": "integration_status.yaml",
                "rule": "the weakest recorded aspect; only a recorded run of a class promotes an item, never a mock or a simulator"}

    # ── choosing a binding: no fallback of its own ───────────────────────────────────────────────────
    def authorize_paid_fallback(self, auth: PaidConnectivityAuthorization) -> bool:
        for bid in (auth.from_binding_id, auth.to_binding_id):
            self._binding(auth.tenant, bid)
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO paid_authorizations(tenant,authorization_id,body,recorded_at) VALUES(?,?,?,?)",
                            (auth.tenant, auth.authorization_id, json.dumps(auth.__dict__, sort_keys=True), self.clock()))
            return cur.rowcount == 1

    def paid_authorizations(self, tenant: str) -> List[dict]:
        """Every paid-connectivity authorization of the tenant with what was used, its state and who revoked it. Read-only."""
        out = []
        with self._db.tx() as c:
            for r in c.execute("SELECT authorization_id, body, recorded_at FROM paid_authorizations WHERE tenant=? ORDER BY recorded_at, authorization_id", (tenant,)).fetchall():
                a = json.loads(r["body"])
                rev = c.execute("SELECT actor, at FROM paid_revocations WHERE tenant=? AND authorization_id=?", (tenant, a["authorization_id"])).fetchone()
                spent = int(c.execute("SELECT COALESCE(SUM(cost_minor),0) FROM paid_uses WHERE tenant=? AND authorization_id=?", (tenant, a["authorization_id"])).fetchone()[0])
                expired = instant(a["expires_at"], what="expires_at").timestamp() <= self.clock()
                out.append({**a, "spent_minor": spent, "recorded_at": r["recorded_at"], "revoked_by": rev["actor"] if rev else None,
                            "state": "revoked" if rev else "expired" if expired else "active"})
        return out

    def revoke_paid_fallback(self, tenant: str, authorization_id: str, *, actor: str) -> None:
        require_text(actor, what="actor")
        with self._db.tx() as c:
            c.execute("INSERT OR IGNORE INTO paid_revocations(tenant,authorization_id,actor,at) VALUES(?,?,?,?)", (tenant, authorization_id, actor, self.clock()))

    def resolve_for_use(self, tenant: str, binding_id: str, *, fallback_binding_id: str = "", authorization_id: str = "", use_id: str = "",
                        estimated_cost_minor: int = 0) -> dict:
        """The binding to use. The one asked for when it is ready; otherwise :class:`SetupNeeded`. Another binding only when the caller names it
        (``fallback_binding_id``) and, if that connection is metered, under a valid authorization (``authorization_id``) that is spent atomically."""
        st = self.status(tenant, binding_id)
        if st["setup"]["state"] == "ready":
            return {"binding_id": binding_id, "via": "requested", "authorization_id": None}
        if not fallback_binding_id:
            raise SetupNeeded(binding_id, st["setup"]["needed"])
        target = self._binding(tenant, fallback_binding_id)
        if fallback_binding_id == binding_id:
            raise FallbackRefused("fallback_is_the_same_binding", "the fallback must be another binding")
        fb = self.status(tenant, fallback_binding_id)
        if fb["setup"]["state"] != "ready":
            raise SetupNeeded(fallback_binding_id, fb["setup"]["needed"])
        if is_metered_connectivity(target):                    # a metered connection is never reached without the owner's explicit, bounded authorization
            self._spend_authorization(tenant, binding_id, fallback_binding_id, authorization_id, use_id, estimated_cost_minor)
        return {"binding_id": fallback_binding_id, "via": "authorized_fallback" if is_metered_connectivity(target) else "named_fallback",
                "authorization_id": authorization_id or None}

    def _spend_authorization(self, tenant: str, frm: str, to: str, authorization_id: str, use_id: str, cost_minor: int) -> None:
        if not authorization_id:
            raise FallbackRefused("paid_fallback_not_authorized", "this connection is metered; moving to it needs an explicit authorization naming both connections")
        if not use_id:
            raise FallbackRefused("use_id_required", "each use of an authorization is recorded under an id so a retry is not charged twice")
        with self._db.tx() as c:
            row = c.execute("SELECT body FROM paid_authorizations WHERE tenant=? AND authorization_id=?", (tenant, authorization_id)).fetchone()
            if row is None:
                raise FallbackRefused("paid_fallback_not_authorized", "no such authorization for this tenant")
            a = json.loads(row["body"])
            if c.execute("SELECT 1 FROM paid_revocations WHERE tenant=? AND authorization_id=?", (tenant, authorization_id)).fetchone():
                raise FallbackRefused("authorization_revoked", "the authorization was revoked")
            if instant(a["expires_at"], what="expires_at").timestamp() <= self.clock():
                raise FallbackRefused("authorization_expired", "the authorization has expired")
            if (a["from_binding_id"], a["to_binding_id"]) != (frm, to):
                raise FallbackRefused("authorization_mismatch", "the authorization names a different pair of connections")
            if c.execute("SELECT 1 FROM paid_uses WHERE tenant=? AND authorization_id=? AND use_id=?", (tenant, authorization_id, use_id)).fetchone():
                return                                                   # the same use again: already counted
            spent = int(c.execute("SELECT COALESCE(SUM(cost_minor),0) FROM paid_uses WHERE tenant=? AND authorization_id=?", (tenant, authorization_id)).fetchone()[0])
            if spent + int(cost_minor) > int(a["cost_cap_minor"]):
                raise FallbackRefused("cost_cap_exceeded", f"{spent} already used of {a['cost_cap_minor']}")
            c.execute("INSERT INTO paid_uses(tenant,authorization_id,use_id,cost_minor,at) VALUES(?,?,?,?,?)", (tenant, authorization_id, use_id, int(cost_minor), self.clock()))
