"""The ports an application behind the gateway codes against to learn who is acting: an authenticated principal, the live grant, the
platform's clock, and the role of a verified person.

An application (for example a claims workflow) never builds these itself and never accepts them from a caller. The gateway's transport layer
makes them, here, from the one thing it trusts: the :class:`~agentic_os.agent_gateway.contracts.GatewayPrincipal` a verifier produced for
this call (the request a capability handler receives), checked again against the live grant at the moment of the call. A customer's agent's
grant that was revoked, expired, or whose tenant ceiling changed, yields no principal: the call is refused before the application sees it.

The kernel's ``DelegationGrant`` is the single source of truth for a delegation. An application that keeps its own view of a grant rebuilds
it from :meth:`GrantStorePort.read` on every call (a read-only projection) and never stores a grant of its own. Application-specific glue
(its own principal and grant types) lives with the application; these dataclasses are the stable surface it pins.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Tuple

from .contracts import GatewayRequest
from .principals import AGENT_CLAIM_EVIDENCE, CUSTOMER_AGENT, DELEGATED_CLIENT_PREFIX, DELEGATED_PREFIX, actor_kind, is_agent_principal

#: the shape version of the dataclasses below; bumped on any field change, so an application's glue test can pin it
PORTS_VERSION = "delegation-ports/v1"


class PortRefused(PermissionError):
    """No principal can be given for this call. ``code`` is one fixed word; nothing about the grant is revealed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class MissingCapability(PortRefused):
    """What was asked needs an extension point the public kernel does not provide (delegation_extensions.py) and none is registered.
    ``code`` is ``missing_capability``; ``capability`` (the extension point's name) is the only field beyond a :class:`PortRefused`.
    Nothing was changed. A caller that maps ``PortRefused.code`` to a public answer reports it like any other refusal."""

    def __init__(self, capability: str) -> None:
        super().__init__("missing_capability")
        self.capability = capability
        self.args = (f"missing_capability: {capability} is an extension point the public kernel does not provide, and no edition registered it; "
                     f"refused, nothing changed",)


def _all_fields(obj: Any) -> dict:
    return {f.name: getattr(obj, f.name) for f in fields(obj)}


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Who is acting on this call, as the platform verified it. ``principal_kind`` is always set (an application refuses a kind it does
    not know). ``evidence_class`` says what the application may treat its submissions as: for a customer's agent ``agent_claim`` (the
    customer's assertion: never verified by being submitted, never superseding authoritative evidence)."""
    principal_id: str                   # customer_agent: "agent:dlg:<delegation_id>"
    principal_kind: str                 # tenant_agent | customer_agent | rails_agent
    tenant: str                         # the tenant (a merchant)
    client_id: str                      # customer_agent: "dlg:<delegation_id>"
    delegation_id: str = ""             # customer_agent only: the grant id (= the id inside principal_id)
    acting_for: str = ""                # customer_agent only: the tenant's stable customer id (= the grant's subject)
    grant_digest: str = ""              # customer_agent only: the content hash of the live grant
    evidence_class: str = ""
    authenticated_at: str = ""          # the platform clock (RFC 3339, UTC), never the caller's: an application's "received at"

    def canonical_form(self) -> dict:
        """Every field, always (empty strings included): a fixed shape."""
        return _all_fields(self)


@dataclass(frozen=True)
class GrantView:
    """A grant as the kernel holds it now: everything an application's read-only projection needs. Revoked or expired grants are readable
    (``live`` False, ``revoked_at`` set) so a projection can say why it is not live; nothing here can be written back."""
    grant_id: str
    tenant: str
    subject: str                                        # the customer (the tenant's stable customer id)
    principal_id: str                                   # "agent:dlg:<grant_id>"
    agent_client_id: str                                # the agent client the customer delegated to
    actions: Tuple[str, ...]                            # capability names
    resources: Tuple[Tuple[str, Tuple[str, ...]], ...]  # e.g. (("customer_ref", ("cust-42",)), ("order_id", ("ord-1001",)))
    max_calls: Optional[int]
    max_amount_minor: Optional[int]
    currency: str
    issued_at: str                                      # valid from
    expires_at: str                                     # valid until
    consent_method: str                                 # customer_session | signed_link | support_verified
    consent_evidence_ref: str
    consented_by: str
    consented_at: str
    witnessed_by: str                                   # support_verified only: the tenant person who witnessed it
    minted_by: str
    ceiling_id: str
    ceiling_digest: str
    parent_grant_id: str
    grant_digest: str                                   # the content hash of the grant (its canonical form)
    revoked_at: str                                     # the EARLIEST revocation, "" if none
    revoked_by: str                                     # who made that revocation
    ceiling_revoked: bool
    live: bool                                          # not revoked, ceiling current and unrevoked, inside its validity window, now
    read_at: str                                        # the platform clock at this read

    def resource(self, name: str) -> Tuple[str, ...]:
        return dict(self.resources).get(name, ())

    def canonical_form(self) -> dict:
        d = _all_fields(self)
        d["actions"] = list(self.actions)
        d["resources"] = [[k, list(v)] for k, v in self.resources]
        return d


@dataclass(frozen=True)
class VerifiedPerson:
    """A person the platform authenticated on this call, with the role a registry holds for them at this tenant (for example
    ``merchant_reviewer`` or ``merchant_operator``). The kernel does not interpret the role; it only reports what the registry holds."""
    principal_id: str
    tenant: str
    role: str
    verified_at: str

    def canonical_form(self) -> dict:
        return _all_fields(self)


class PlatformClock:
    """The platform's time. An application reads time from here, never from a claim or a request body."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock

    def now(self) -> str:
        return datetime.fromtimestamp(self._clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def timestamp(self) -> float:
        return float(self._clock())


class GrantStorePort:
    """Read-only view of the grants: an application can read a grant and whether it is live now; it can never mint, widen or revoke one
    through this port. Every call reads the kernel's store again (no cache)."""

    def __init__(self, service: Any, clock: Optional[PlatformClock] = None) -> None:
        self._s = service
        self._clock = clock or PlatformClock(getattr(service, "clock", time.time))

    def get(self, grant_id: str) -> Optional[Mapping[str, Any]]:
        """The contract's canonical record of a LIVE grant, or None (unknown, revoked, expired, or under a changed or revoked ceiling)."""
        if not self._s.live(grant_id):
            return None
        g = self._s.grant(grant_id)
        return None if g is None else g.canonical_form()

    def read(self, grant_id: str) -> Optional[GrantView]:
        """The grant as it is now, live or not; None only for an unknown grant."""
        g = self._s.grant(grant_id)
        if g is None:
            return None
        revs = sorted(self._s.revocations(grant_id), key=lambda r: r.revoked_at)
        _, ceiling_revoked = self._s.ceiling_state(g.tenant, g.ceiling_id)
        c = g.consent
        return GrantView(
            grant_id=g.grant_id, tenant=g.tenant, subject=g.subject, principal_id=DELEGATED_PREFIX + g.grant_id,
            agent_client_id=g.agent_client_id, actions=tuple(g.actions), resources=tuple((k, tuple(v)) for k, v in g.resources),
            max_calls=g.max_calls, max_amount_minor=g.max_amount_minor, currency=g.currency or "", issued_at=g.issued_at,
            expires_at=g.expires_at, consent_method=c.method, consent_evidence_ref=c.evidence_ref, consented_by=c.consented_by,
            consented_at=c.consented_at, witnessed_by=c.witnessed_by or "", minted_by=g.minted_by, ceiling_id=g.ceiling_id,
            ceiling_digest=g.ceiling_digest, parent_grant_id=g.parent_grant_id or "", grant_digest=g.content_hash,
            revoked_at=revs[0].revoked_at if revs else "", revoked_by=revs[0].revoked_by if revs else "",
            ceiling_revoked=bool(ceiling_revoked), live=bool(self._s.live(grant_id)), read_at=self._clock.now())

    def is_live(self, grant_id: str) -> bool:
        return bool(self._s.live(grant_id))

    def may_approve(self, requester: str, approver: str) -> bool:
        return bool(self._s.may_approve(requester, approver))


#: (person principal id, tenant) -> the role the registry holds for that person at that tenant, or "" / None
RoleRegistry = Callable[[str, str], Optional[str]]


class PersonRolePort:
    """The role of a person at a tenant, from a registry: the one the deployment passes (a basic, local registry), else the
    ``directory_identity`` extension point if an edition registered one (its ``role_of``). With neither, there is no registry
    (``configured`` False): roles are "" and :meth:`DelegationPorts.person` refuses ``missing_capability``. An agent has no role; an
    unknown person has none; a registry that fails, or answers anything but non-blank text, holds no role. A role is returned stripped."""

    def __init__(self, registry: Optional[RoleRegistry]) -> None:
        if registry is not None and not callable(registry):
            raise TypeError("a role registry is a callable (principal_id, tenant) -> role")
        self._registry = registry

    def _source(self) -> Optional[RoleRegistry]:
        if self._registry is not None:
            return self._registry
        from .delegation_extensions import DIRECTORY_IDENTITY, provider   # noqa: PLC0415 - registered at deployment time, sealed after
        impl = provider(DIRECTORY_IDENTITY)
        return None if impl is None else impl.role_of

    @property
    def configured(self) -> bool:
        return self._source() is not None

    def role_of(self, principal_id: str, tenant: str) -> str:
        source = self._source()
        if source is None or not isinstance(principal_id, str) or not principal_id.strip() or not isinstance(tenant, str) \
                or not tenant or is_agent_principal(principal_id):
            return ""
        try:
            role = source(principal_id, tenant)
        except Exception:  # noqa: BLE001 - a registry that fails holds no role
            return ""
        return role.strip() if isinstance(role, str) else ""


class DelegationPorts:
    """The adapter the transport layer hands an application: ``principal(request)``, ``person(request)``, ``grants``, ``clock``, ``roles``."""

    def __init__(self, service: Any, *, clock: Optional[PlatformClock] = None, roles: Optional[RoleRegistry] = None) -> None:
        self._s = service
        self.clock = clock or PlatformClock(getattr(service, "clock", time.time))
        self.grants = GrantStorePort(service, self.clock)
        # one registry per deployment: the one passed here, else the delegation service's
        own = getattr(service, "roles", None)
        self.roles = PersonRolePort(roles) if roles is not None or not isinstance(own, PersonRolePort) else own

    def principal(self, request: GatewayRequest) -> AuthenticatedPrincipal:
        """The principal of THIS call, from the verified gateway principal and the live grant re-read now. Raises :class:`PortRefused`.

        For a customer's agent every field but the time comes from the live grant (``client_id`` is ``dlg:<grant_id>``, whatever the
        request says). For a tenant's or the runtime's agent it is the gateway principal as its verifier made it: an id that is not an
        agent id is never given an agent kind. Any code in the process can build a ``GatewayRequest``; these ports trust the one the
        gateway hands a handler (the same in-process limit as the rest of the gateway)."""
        if not isinstance(request, GatewayRequest):
            raise PortRefused("not_a_gateway_request")
        gp = request.principal
        kind = actor_kind(gp)
        if not kind or not is_agent_principal(gp.subject):
            raise PortRefused("not_an_agent")
        now = self.clock.now()
        if kind != CUSTOMER_AGENT:
            return AuthenticatedPrincipal(principal_id=gp.subject, principal_kind=kind, tenant=gp.tenant, client_id=gp.client_id,
                                          authenticated_at=now)
        gid = str(gp.delegation_id or "")
        if not gid or gp.subject != DELEGATED_PREFIX + gid or not self._s.live(gid):
            raise PortRefused("delegation_not_live")
        g = self._s.grant(gid)
        if g is None or g.subject != gp.acting_for or g.tenant != gp.tenant:
            raise PortRefused("delegation_not_live")
        return AuthenticatedPrincipal(principal_id=DELEGATED_PREFIX + g.grant_id, principal_kind=CUSTOMER_AGENT, tenant=g.tenant,
                                      client_id=DELEGATED_CLIENT_PREFIX + g.grant_id, delegation_id=g.grant_id, acting_for=g.subject,
                                      grant_digest=g.content_hash, evidence_class=AGENT_CLAIM_EVIDENCE, authenticated_at=now)

    def person(self, request: GatewayRequest) -> VerifiedPerson:
        """The PERSON making this call (never an agent) and the role the registry holds for them at this tenant. Raises
        :class:`PortRefused` (``not_a_person``, ``no_role``)."""
        if not isinstance(request, GatewayRequest):
            raise PortRefused("not_a_gateway_request")
        gp = request.principal
        if actor_kind(gp) or is_agent_principal(gp.subject) or getattr(gp.principal, "kind", "") != "user":
            raise PortRefused("not_a_person")
        if not self.roles.configured:
            raise MissingCapability("directory_identity")         # no role registry passed and none registered: never a default role
        role = self.roles.role_of(gp.subject, gp.tenant)
        if not role:
            raise PortRefused("no_role")
        return VerifiedPerson(principal_id=gp.subject, tenant=gp.tenant, role=role, verified_at=self.clock.now())
