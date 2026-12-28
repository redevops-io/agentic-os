"""HubSpot authorization policy: which authorization mode may serve which workload, and who is acting.

This is POLICY over mechanics that already exist. It adds no identity provider, no mandate system and no second policy engine:

  * the person is the platform's ``AuthenticatedPrincipal`` (``agentic_os.mission.principal``, proof verified by its ``PrincipalIssuer``) or a Gateway
    principal (``agent_gateway.contracts.GatewayPrincipal``: the person plus the ``client_id`` of the agent acting for them);
  * the connection's credential is held by reference in the deployment's secret store (``redevops_connectors`` ``SecretResolver``);
  * the provider data-use gate (:class:`~.data_use_gate.DataUseGate`, ``provider_data_use.yaml``) still decides every use of HubSpot data. This module
    decides ONE input of it: whether the ``customer_authorised_connection`` condition may be attested for this connection, this workload and this
    person. A refused authorization attests nothing, so the gate then denies on its own as well.

The three modes (docs/connectors/hubspot-authorization-terms.md) and the rule:

  ======================  ==========================================================================================================
  INTERACTIVE_AI          a Mission in which a model decides what to read or propose, with a person in the session.
                          ONLY ``USER_LEVEL_OAUTH`` (the token enforces what THIS person may see). Account-level OAuth does not mirror the
                          person's permissions; a service key is account-wide and "not tied to an individual employee". Both are refused,
                          with that reason. This is also the default workload: anything not declared otherwise is treated as interactive AI.
  UNATTENDED_NON_AI       a deterministic sync with no model deciding anything and no person in the session: ``ACCOUNT_OAUTH`` or ``SERVICE_KEY``.
                          ``USER_LEVEL_OAUTH`` is refused here: whether a user-level refresh token may serve background work is UNCONFIRMED
                          (HubSpot question 4 in the terms doc), and a person's token is not an unattended service identity.
  TECHNICAL_TESTING       the developer test account only (attested by the caller after the portal check). Any mode. Never a customer tenant.
  ======================  ==========================================================================================================

A service key is therefore a technical-testing and unattended-non-AI credential, and "is NOT enabled for commercial AI workflows until the
requirements are clarified" is enforced here, not described: an AI-driven interactive Mission with a service-key principal is refused.

None of this says a mode is COMMERCIALLY permitted: ``commercial_eligibility`` stays UNKNOWN on every HubSpot row of the capability registry.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

# The mode names are the values of redevops_connectors.providers.hubspot_auth.AuthMode (tests/test_hubspot_authz.py asserts they agree). They are
# repeated here so that agentic-os does not import the optional connectors package to evaluate policy.
USER_LEVEL_OAUTH = "USER_LEVEL_OAUTH"
ACCOUNT_OAUTH = "ACCOUNT_OAUTH"
SERVICE_KEY = "SERVICE_KEY"
AUTH_MODES = (USER_LEVEL_OAUTH, ACCOUNT_OAUTH, SERVICE_KEY)
#: the mode of a HubSpot connection that does not say: the one that meets HubSpot's rule for an AI connector
DEFAULT_AUTHORIZATION_MODE = USER_LEVEL_OAUTH

INTERACTIVE_AI = "interactive_ai"
UNATTENDED_NON_AI = "unattended_non_ai"
TECHNICAL_TESTING = "technical_testing"
WORKLOADS = (INTERACTIVE_AI, UNATTENDED_NON_AI, TECHNICAL_TESTING)

#: record visibility of the HubSpot user a user-level token acts as; "unknown" until something establishes it (the live qualification does)
RECORD_SCOPES = ("unknown", "owned", "team", "all")

CONDITION = "customer_authorised_connection"      # the provider_data_use.yaml condition this module may attest

# decision codes
ALLOWED = "ALLOWED"
MODE_UNDECLARED = "MODE_UNDECLARED"
MODE_NOT_ADMITTED = "MODE_NOT_ADMITTED"
ACCOUNT_OAUTH_NOT_FOR_AI = "ACCOUNT_OAUTH_NOT_FOR_AI"
SERVICE_KEY_NOT_FOR_AI = "SERVICE_KEY_NOT_FOR_AI"
USER_LEVEL_NOT_FOR_UNATTENDED = "USER_LEVEL_NOT_FOR_UNATTENDED"
TEST_ACCOUNT_NOT_ATTESTED = "TEST_ACCOUNT_NOT_ATTESTED"
PRINCIPAL_REQUIRED = "PRINCIPAL_REQUIRED"
PRINCIPAL_NOT_AUTHENTICATED = "PRINCIPAL_NOT_AUTHENTICATED"
PRINCIPAL_MISMATCH = "PRINCIPAL_MISMATCH"
CONNECTION_OWNER_UNKNOWN = "CONNECTION_OWNER_UNKNOWN"
TENANT_MISMATCH = "TENANT_MISMATCH"
CONNECTION_NOT_ACTIVE = "CONNECTION_NOT_ACTIVE"
UNKNOWN_WORKLOAD = "UNKNOWN_WORKLOAD"
IDENTITY_MISMATCH = "IDENTITY_MISMATCH"


class HubSpotAuthorizationDenied(PermissionError):
    """Raised by ``require``. ``decision`` carries the code and the reason (no credential, no record content)."""

    def __init__(self, decision: "AuthorizationDecision") -> None:
        super().__init__(f"[{decision.code}] {decision.reason}")
        self.decision = decision


# ── who is acting ───────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class EffectivePrincipal:
    """The effective execution principal of a call: the PERSON, and the AGENT acting for them. A view over the existing contracts (it is built from an
    ``AuthenticatedPrincipal`` or a ``GatewayPrincipal``), not a new kind of identity: it holds ids only and is what receipts and caches record."""
    id: str
    tenant: str = ""
    kind: str = "user"
    agent: str = ""
    authenticated: bool = False          # the principal carried a proof that this process's authentication layer verified
    method: str = ""                     # how it was authenticated ("projects-sign-in", "control-token", ...)

    def record(self) -> Dict[str, str]:
        return {"principal": self.id, "tenant": self.tenant, "agent": self.agent, "kind": self.kind, "method": self.method,
                "authenticated": "yes" if self.authenticated else "no"}


def effective_principal(who: Any, *, agent: str = "", verifier: Optional[Callable[[Any], bool]] = None) -> EffectivePrincipal:
    """Build the effective principal from what the platform already has. ``who`` is an ``AuthenticatedPrincipal`` (proof checked with ``verifier``, by
    default the process's ``default_issuer().verify``), a ``GatewayPrincipal`` (its ``client_id`` is the agent), or a plain ``overlays.Principal`` (never
    ``authenticated``). Anything else (or None) is an empty principal, which every user-level check refuses."""
    if who is None:
        return EffectivePrincipal("")
    if hasattr(who, "principal") and hasattr(who, "client_id"):              # GatewayPrincipal
        inner = effective_principal(who.principal, verifier=verifier)
        a = agent or str(getattr(who, "client_id", "") or "")
        return EffectivePrincipal(inner.id, inner.tenant, inner.kind, "" if a == "unknown-client" else a, inner.authenticated, inner.method)
    pid, tenant, kind = str(getattr(who, "id", "") or ""), str(getattr(who, "tenant", "") or ""), str(getattr(who, "kind", "user") or "user")
    proof = bool(getattr(who, "proof", ""))
    ok = False
    if proof:
        if verifier is None:
            from agentic_os.mission.principal import default_issuer  # noqa: PLC0415
            verifier = default_issuer().verify
        ok = bool(verifier(who))
    return EffectivePrincipal(pid, tenant, kind, agent, ok, str(getattr(who, "method", "") or "") if ok else "")


# ── the connection ──────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class HubSpotConnectionRecord:
    """A HubSpot connection as the platform records it: whose it is, how it is authorized, where its credential is (a reference, never the secret).

    ``authorization_mode`` defaults to ``USER_LEVEL_OAUTH``: a connection that does not say is treated as the one mode that meets HubSpot's rule for
    an AI connector. ``record_scope`` is how much of the portal's CRM the HubSpot user behind a user-level token can see, WHERE KNOWN; nothing sets it
    automatically (it stays "unknown" until the live qualification or an administrator establishes it), and "unknown" proves no access to anyone."""
    connection_id: str
    principal: str                                   # the person who owns the connection (their token acts as them)
    tenant: str = ""
    authorization_mode: str = DEFAULT_AUTHORIZATION_MODE
    credential_ref: str = ""
    hub_id: str = ""
    hubspot_user_id: str = ""
    scopes: Tuple[str, ...] = ()
    record_scope: str = "unknown"

    def __post_init__(self) -> None:
        if self.record_scope not in RECORD_SCOPES:
            raise ValueError(f"record_scope must be one of {RECORD_SCOPES}")

    @classmethod
    def from_connector(cls, conn: Any, *, record_scope: str = "unknown") -> "HubSpotConnectionRecord":
        """From a ``redevops_connectors`` ``HubSpotConnection`` (the result of a completed OAuth connect)."""
        return cls(connection_id=conn.connection_id, principal=conn.principal, tenant=conn.tenant, authorization_mode=str(getattr(conn.mode, "value", conn.mode)),
                   credential_ref=conn.ref, hub_id=conn.hub_id, hubspot_user_id=conn.hubspot_user_id, scopes=tuple(conn.scopes), record_scope=record_scope)


@dataclass(frozen=True)
class Workload:
    """What the connection is being used for. ``kind`` defaults to INTERACTIVE_AI: the strictest. ``test_account_attested`` is the caller's attestation
    (after a portal check) that the connection is the developer TEST account; it is required for TECHNICAL_TESTING and means nothing otherwise."""
    kind: str = INTERACTIVE_AI
    test_account_attested: bool = False
    mission: str = ""


# ── the decision ────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    code: str
    reason: str
    mode: str
    workload: str
    principal: str
    agent: str
    connection_id: str
    clause: str = ""

    def receipt(self) -> Dict[str, Any]:
        """Ids and codes only."""
        r = {"schema": "hubspot-authorization/v1", "allowed": self.allowed, "code": self.code, "reason": self.reason, "mode": self.mode,
             "workload": self.workload, "principal": self.principal, "agent": self.agent, "connection_id": self.connection_id, "clause": self.clause}
        r["decision_id"] = "hsauth_" + hashlib.sha256(json.dumps(r, sort_keys=True).encode()).hexdigest()[:16]
        return r


_CLAUSE_AI = ("HubSpot Marketplace restrictions: apps where an AI interprets natural language and decides which CRM actions to take 'must enforce "
              "user-level permissions ... Standard OAuth tokens are not sufficient for this purpose'")


def check_authorization(connection: HubSpotConnectionRecord, workload: Workload, who: EffectivePrincipal, *,
                        blocked: Optional[Callable[[str], str]] = None) -> AuthorizationDecision:
    """May this person (and the agent acting for them) use this connection for this workload? Pure, deterministic, no network, no model.

    ``blocked``: ``connection_id -> reason`` ("" = not blocked); the disconnect lifecycle supplies it so that a connection being deleted is not used."""
    mode, kind = connection.authorization_mode, workload.kind

    def deny(code: str, reason: str, clause: str = "") -> AuthorizationDecision:
        return AuthorizationDecision(False, code, reason, mode, kind, who.id, who.agent, connection.connection_id, clause)

    if mode not in AUTH_MODES:
        return deny(MODE_UNDECLARED, f"the connection's authorization mode {mode!r} is not one of {list(AUTH_MODES)}")
    if kind not in WORKLOADS:
        return deny(UNKNOWN_WORKLOAD, f"workload {kind!r} is not one of {list(WORKLOADS)}")
    if blocked is not None:
        why = blocked(connection.connection_id)
        if why:
            return deny(CONNECTION_NOT_ACTIVE, why)
    if kind == INTERACTIVE_AI:
        if mode == SERVICE_KEY:
            return deny(SERVICE_KEY_NOT_FOR_AI, "a service key is for technical testing and unattended non-AI work only: it is account-wide, not tied to a person, "
                        "and is not enabled for AI-driven interactive workflows until HubSpot's requirements are clarified", _CLAUSE_AI)
        if mode == ACCOUNT_OAUTH:
            return deny(ACCOUNT_OAUTH_NOT_FOR_AI, "an account-level OAuth token carries the app's scopes, not this person's permissions (it can read records the "
                        "person cannot open in HubSpot): an AI-driven interactive workflow needs a user-level token", _CLAUSE_AI)
    elif kind == UNATTENDED_NON_AI:
        if mode == USER_LEVEL_OAUTH:
            return deny(USER_LEVEL_NOT_FOR_UNATTENDED, "a person's user-level token is not a service identity: whether it may serve work with no one in the session "
                        "is unconfirmed (terms doc, question 4); use an account-level connection or a service key for an unattended non-AI sync")
    else:  # TECHNICAL_TESTING
        if not workload.test_account_attested:
            return deny(TEST_ACCOUNT_NOT_ATTESTED, "technical testing is for the developer TEST account only: the caller has not attested the portal check")

    # a user-level token acts AS a person: the person must be identified, authenticated, and the connection's owner. (A service key and an account-level
    # connection are attributed to whoever the platform names as their owner; the same ownership rule applies to keep one person from using another's.)
    person_bound = mode == USER_LEVEL_OAUTH or kind == INTERACTIVE_AI
    if person_bound:
        if not who.id:
            return deny(PRINCIPAL_REQUIRED, "a user-level connection is used on behalf of an identified person; none was given")
        if not who.authenticated:
            return deny(PRINCIPAL_NOT_AUTHENTICATED, "the principal carries no proof from this process's authentication layer: a person's HubSpot token is "
                        "not used for an identity that was merely asserted")
        if not connection.principal:
            # an ownerless record would pass the ownership comparison below for anyone: a person's token is never used when nobody is recorded as its owner
            return deny(CONNECTION_OWNER_UNKNOWN, "the connection records no owner: a person-bound credential is not used on an assumption of ownership")
    if connection.principal and who.id != connection.principal:
        return deny(PRINCIPAL_MISMATCH, "this connection belongs to another principal: it is not used on someone else's behalf")
    if connection.tenant != who.tenant and (connection.tenant or who.tenant):
        # strict: a caller that states no tenant does not reach a tenant's connection, and a tenant's caller does not reach an unscoped one
        return deny(TENANT_MISMATCH, "this connection belongs to another tenant (or the tenant of the caller or of the connection is not stated)")
    return AuthorizationDecision(True, ALLOWED, "authorized", mode, kind, who.id, who.agent, connection.connection_id)


def check_effective_identity(connection: HubSpotConnectionRecord, who: EffectivePrincipal, identity: Optional[Mapping[str, Any]]) -> Optional[AuthorizationDecision]:
    """After a call: was it made as the principal and in the mode that was authorized? ``identity`` is ``result.data["_identity"]`` (the adapter's record).
    Returns a denial when it is missing or differs, None when it matches. An adapter that acted as someone else is never trusted."""
    def deny(reason: str) -> AuthorizationDecision:
        return AuthorizationDecision(False, IDENTITY_MISMATCH, reason, connection.authorization_mode, "", who.id, who.agent, connection.connection_id)
    if not identity:
        return deny("the adapter did not report the identity it acted as")
    if str(identity.get("principal", "")) != who.id:
        return deny("the call was made as a different principal than the one authorized")
    if str(identity.get("mode", "")) != connection.authorization_mode:
        return deny("the call was made under a different authorization mode than the connection's")
    if connection.hubspot_user_id and str(identity.get("hubspot_user_id", "")) != connection.hubspot_user_id:
        return deny("the call was made as a different HubSpot user than the connection's")
    return None


@dataclass
class HubSpotAccess:
    """One use of one connection by one person for one workload: the connection, the workload, the effective principal, the adapter bound to that
    connection's credential, and (optionally) the principal-scoped store and the disconnect lifecycle. Pass it to ``HubSpotDealSource`` and
    ``DealToCashExecutor``: they refuse to read or write without ``authorize()`` allowing it, and they check the identity every result reports."""
    connection: HubSpotConnectionRecord
    workload: Workload
    principal: EffectivePrincipal
    adapter: Any
    store: Any = None
    lifecycle: Any = None
    decisions: list = field(default_factory=list)

    def authorize(self) -> AuthorizationDecision:
        blocked = self.lifecycle.blocked_reason if self.lifecycle is not None else None
        d = check_authorization(self.connection, self.workload, self.principal, blocked=blocked)
        self.decisions.append(d.receipt())
        return d

    def require(self) -> AuthorizationDecision:
        d = self.authorize()
        if not d.allowed:
            raise HubSpotAuthorizationDenied(d)
        return d

    @property
    def customer_authorised(self) -> bool:
        """Whether ``customer_authorised_connection`` may be attested to the data-use gate: only when this use is authorized. Never defaulted to True."""
        return self.authorize().allowed

    def verify_result(self, result: Any) -> None:
        """Refuse a result that was not made as the authorized principal (raises ``HubSpotAuthorizationDenied``)."""
        bad = check_effective_identity(self.connection, self.principal, (getattr(result, "data", None) or {}).get("_identity"))
        if bad is not None:
            self.decisions.append(bad.receipt())
            raise HubSpotAuthorizationDenied(bad)

    def identity_record(self) -> Dict[str, str]:
        return {**self.principal.record(), "mode": self.connection.authorization_mode, "connection_id": self.connection.connection_id,
                "hub_id": self.connection.hub_id, "hubspot_user_id": self.connection.hubspot_user_id, "workload": self.workload.kind}
