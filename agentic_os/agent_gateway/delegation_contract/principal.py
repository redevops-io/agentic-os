"""``ExternalPrincipal`` — who is calling through an agent gateway, and under whose authority."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

from runtime_contracts.canonical import content_hash
from runtime_contracts.protocol.agent_identity import ExecutionIdentity
from runtime_contracts.protocol.security import PrincipalRef
from ._common import AGENT_PREFIX, DelegationContractError, ident

EXTERNAL_PRINCIPAL_CONTRACT_VERSION = "external-principal/v1"
#: a customer's agent is ``agent:dlg:<grant_id>``: still an agent to every check that asks "is this an agent?"
DELEGATED_PREFIX = "agent:dlg:"


class PrincipalKind(str, Enum):
    TENANT_AGENT = "tenant_agent"        # the tenant's own agents (support, order management, finance, custom)
    CUSTOMER_AGENT = "customer_agent"    # an agent acting under authority one customer of the tenant delegated
    RAILS_AGENT = "rails_agent"          # the runtime's own agents and the child agents of a mission


@dataclass(frozen=True)
class ExternalPrincipal:
    """An authenticated agent caller. ``tenant`` is the tenant whose data and authority are in play (for a customer's
    agent: the tenant the customer is a customer of). ``owner`` is the party accountable for the agent: the tenant for its
    own and the runtime's agents, the customer for a customer's agent."""
    principal_id: str
    kind: PrincipalKind
    tenant: str
    client_id: str
    delegation_id: str = ""
    acting_for: str = ""                 # opaque customer reference (never a raw address or name)
    owner: Optional[PrincipalRef] = None
    assurance_level: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", PrincipalKind(self.kind))
        if not (isinstance(self.principal_id, str) and self.principal_id.startswith(AGENT_PREFIX)
                and len(self.principal_id) > len(AGENT_PREFIX)):
            raise DelegationContractError("not_an_agent", "an external principal id starts with 'agent:'")
        ident(self.tenant, what="tenant")
        ident(self.client_id, what="client_id")
        delegated = self.kind is PrincipalKind.CUSTOMER_AGENT
        if delegated:
            ident(self.delegation_id, what="delegation_id")
            ident(self.acting_for, what="acting_for")
            if self.principal_id != DELEGATED_PREFIX + self.delegation_id:
                raise DelegationContractError("principal_mismatch", "a customer's agent is agent:dlg:<delegation_id>")
            if self.owner is not None and self.owner.id != self.acting_for:
                raise DelegationContractError("owner_mismatch", "a customer's agent is owned by the customer it acts for")
        else:
            if self.delegation_id or self.acting_for:
                raise DelegationContractError("not_delegated", "only a customer's agent carries a delegation and a customer")
            if self.principal_id.startswith(DELEGATED_PREFIX):
                raise DelegationContractError("principal_mismatch", "agent:dlg: ids are reserved for customers' agents")

    @classmethod
    def for_grant(cls, grant: Any, *, assurance_level: str = "") -> "ExternalPrincipal":
        """The principal a :class:`~runtime_contracts.delegation.DelegationGrant` authenticates."""
        return cls(principal_id=grant.principal_id, kind=PrincipalKind.CUSTOMER_AGENT, tenant=grant.tenant,
                   client_id=grant.agent_client_id, delegation_id=grant.grant_id, acting_for=grant.subject,
                   owner=PrincipalRef(grant.subject, "user", grant.tenant), assurance_level=assurance_level)

    def to_execution_identity(self, *, authority_ref: str = "", mission_id: str = "", depth: int = 0) -> ExecutionIdentity:
        """The existing ``ExecutionIdentity`` view of this caller (no second identity hierarchy)."""
        human = PrincipalRef(self.acting_for, "user", self.tenant) if self.acting_for else None
        return ExecutionIdentity(agent_actor=PrincipalRef(self.principal_id, "agent", self.tenant), human_subject=human,
                                 agent_owner=self.owner, tenant=self.tenant, mission_id=mission_id, authority_ref=authority_ref,
                                 delegation_depth=depth, assurance_level=self.assurance_level)

    def canonical_form(self) -> dict:
        d: dict = {"version": EXTERNAL_PRINCIPAL_CONTRACT_VERSION, "principal_id": self.principal_id, "kind": self.kind.value,
                   "tenant": self.tenant, "client_id": self.client_id}
        for k in ("delegation_id", "acting_for", "assurance_level"):
            if getattr(self, k):
                d[k] = getattr(self, k)
        if self.owner is not None:
            d["owner"] = self.owner.canonical_form()
        return d

    @property
    def content_hash(self) -> str:
        return content_hash(self.canonical_form())
