"""MIRROR of ``runtime_contracts.delegation`` (contract versions external-principal/v1, delegation-ceiling/v1, delegation-grant/v1,
delegation-revocation/v1), byte-for-byte except the import paths. runtime-contracts owns these schemas; the kernel pins a release that
does not have them yet. ``tests/test_external_principals.py`` (``test_the_kernel_mirror_reproduces_the_contract_golden_vectors``)
reproduces the contract's golden vectors with this copy, so the two cannot drift silently in anything the vectors pin; the code itself
is compared by hand when either changes (the pinned release has no copy to compare with). Delete this package and import ``runtime_contracts.delegation`` when the pin moves to a release that has it.

External principals and delegated authority (opt-in: ``import runtime_contracts.delegation``).

Who may act through an agent gateway, and under whose authority. Three kinds of agent reach a runtime through the same
gateway: a tenant's own agents, an agent a **customer** of that tenant has delegated authority to, and the runtime's own
agents. This package fixes the records the runtime enforces for them; the enforcement (verification, envelopes, ledgers)
stays the implementation's.

* :class:`ExternalPrincipal` — who is calling: kind, tenant, client, and for a customer's agent the delegation it acts
  under and the customer it acts for. A view, like ``ExecutionIdentity``; it carries no permission itself.
* :class:`DelegationCeiling` — what a tenant lets any customer delegation cover at most. Money movement is always
  forbidden in it: a customer's agent may ask (for example, submit a claim that waits for the tenant), never pay.
* :class:`DelegationGrant` — one customer's delegation to one agent: explicit actions, explicit resources (always bound to
  that customer), a call limit, an expiry, the customer's own consent. It narrows a ceiling, or another grant; it never
  widens anything.
* :class:`DelegationRevocation` — append-only. A revoked grant never becomes valid again.

Rules every implementation enforces (``check_mint``, ``check_narrow``, ``may_revoke``, ``evaluate_delegation``):

* only the customer (the grant's subject) can ask for a new grant, and only with consent recorded from that customer;
  no agent mints a grant, and nobody mints one for a customer;
* a grant can only narrow: a wider grant is a new mint with fresh consent;
* the customer, a person of the tenant, or the agent itself (giving its authority up) may revoke; revoking a ceiling ends
  every grant under it;
* an agent never approves an action and never certifies its own success: nothing here grants either. ``may_approve``
  also refuses the customer the agent acts for and the person who witnessed a support-verified consent;
* what a customer's agent submits is evidence of class ``agent_claim`` (the customer's assertion): never verified by
  being submitted, never superseding authoritative evidence;
* guest (account-less) customers are not supported in v1: a grant's subject is the tenant's stable customer id.

Additive: ``runtime_contracts.__all__`` and every existing golden file are unchanged.
"""
from ._common import MONEY_SEGMENTS, MONEY_TOKENS, DelegationContractError, canonical_id, is_agent_principal, is_money_action
from .ceiling import DELEGATION_CEILING_CONTRACT_VERSION, MONEY_MOVEMENT, DelegationCeiling, ceiling_from_record
from .grant import (
    AGENT_CLAIM_EVIDENCE, CONSENT_METHODS, CUSTOMER_REF, DELEGATION_GRANT_CONTRACT_VERSION, DELEGATION_REVOCATION_CONTRACT_VERSION, ConsentEvidence,
    DelegationDecision, DelegationGrant, DelegationReason, DelegationRevocation, check_mint, check_narrow,
    evaluate_delegation, grant_from_record, may_approve, may_revoke, revocation_from_record,
)
from .principal import (
    DELEGATED_PREFIX, EXTERNAL_PRINCIPAL_CONTRACT_VERSION, ExternalPrincipal, PrincipalKind,
)

#: every record version this release reads; a reader refuses any other
SUPPORTED_VERSIONS = frozenset({EXTERNAL_PRINCIPAL_CONTRACT_VERSION, DELEGATION_CEILING_CONTRACT_VERSION,
                                DELEGATION_GRANT_CONTRACT_VERSION, DELEGATION_REVOCATION_CONTRACT_VERSION})

__all__ = [
    "DelegationContractError", "is_agent_principal", "canonical_id", "is_money_action", "MONEY_TOKENS", "MONEY_SEGMENTS",
    "SUPPORTED_VERSIONS", "ceiling_from_record", "grant_from_record", "revocation_from_record",
    "EXTERNAL_PRINCIPAL_CONTRACT_VERSION", "DELEGATED_PREFIX", "ExternalPrincipal", "PrincipalKind",
    "DELEGATION_CEILING_CONTRACT_VERSION", "MONEY_MOVEMENT", "DelegationCeiling",
    "DELEGATION_GRANT_CONTRACT_VERSION", "DELEGATION_REVOCATION_CONTRACT_VERSION", "AGENT_CLAIM_EVIDENCE", "CONSENT_METHODS",
    "CUSTOMER_REF", "ConsentEvidence",
    "DelegationDecision", "DelegationGrant", "DelegationReason", "DelegationRevocation", "check_mint", "check_narrow",
    "evaluate_delegation", "may_approve", "may_revoke",
]
