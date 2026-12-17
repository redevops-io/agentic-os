"""``DelegationGrant`` — one customer's delegation of bounded authority to one agent, and the rules around it."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Tuple

from runtime_contracts.canonical import content_hash
from runtime_contracts.protocol.security import PrincipalRef
from ._common import DelegationContractError, explicit_names, ident, is_agent_principal, matches_any, minor, when
from .ceiling import DelegationCeiling
from .principal import DELEGATED_PREFIX

DELEGATION_GRANT_CONTRACT_VERSION = "delegation-grant/v1"
DELEGATION_REVOCATION_CONTRACT_VERSION = "delegation-revocation/v1"

#: how the customer's consent was taken. ``support_verified`` (a person of the tenant verified the customer, e.g. on a
#: call) needs that person named as ``witnessed_by``; a ceiling may switch any method off.
CONSENT_METHODS = frozenset({"customer_session", "signed_link", "support_verified"})
#: the argument every grant binds to its customer: the tenant-scoped, stable customer id (never an address or a name).
CUSTOMER_REF = "customer_ref"
#: what anything a customer's agent submits counts as: the customer's assertion. Never verified by being submitted, and it
#: never supersedes authoritative evidence.
AGENT_CLAIM_EVIDENCE = "agent_claim"


@dataclass(frozen=True)
class ConsentEvidence:
    method: str
    consented_by: str                    # the customer: must equal the grant's subject
    consented_at: str
    evidence_ref: str                    # pointer to the consent record (session id, signed-link id, support ticket)
    witnessed_by: str = ""               # required for support_verified: a person of the tenant, never an agent, never the customer

    def __post_init__(self) -> None:
        if self.method not in CONSENT_METHODS:
            raise DelegationContractError("invalid_consent", f"consent method must be one of {sorted(CONSENT_METHODS)}")
        ident(self.consented_by, what="consented_by")
        when(self.consented_at, what="consented_at")
        ident(self.evidence_ref, what="evidence_ref")
        if self.method == "support_verified":
            ident(self.witnessed_by, what="witnessed_by")
            if is_agent_principal(self.witnessed_by):
                raise DelegationContractError("witness_is_agent", "a support-verified consent is witnessed by a person, never an agent")
            if self.witnessed_by == self.consented_by:
                raise DelegationContractError("witness_is_subject", "the customer cannot witness their own consent")
        elif self.witnessed_by:
            raise DelegationContractError("invalid_consent", "only a support-verified consent names a witness")

    def canonical_form(self) -> dict:
        d = {"method": self.method, "consented_by": self.consented_by, "consented_at": self.consented_at,
             "evidence_ref": self.evidence_ref}
        if self.witnessed_by:
            d["witnessed_by"] = self.witnessed_by
        return d


def _resources(raw: Any) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    pairs = raw.items() if isinstance(raw, Mapping) else raw
    out = {}
    for key, values in pairs:
        k = ident(key, what="resource argument")
        if k in out:
            raise DelegationContractError("invalid_field", f"resource argument {k!r} appears twice")
        if isinstance(values, str):
            raise DelegationContractError("invalid_field", f"resource {k!r} takes a list of values")
        vals = explicit_names(values, what=f"resource value of {k!r}")
        if not vals:
            raise DelegationContractError("invalid_field", f"resource {k!r} needs at least one value")
        out[k] = vals
    return tuple(sorted(out.items()))


@dataclass(frozen=True)
class DelegationGrant:
    grant_id: str
    tenant: str
    subject: str                         # the customer (= CUSTOMER_REF value = the grantee's acting_for)
    agent_client_id: str                 # the agent software the customer named
    ceiling_id: str
    ceiling_digest: str                  # DelegationCeiling.content_hash at mint time
    actions: Tuple[str, ...]
    resources: Tuple[Tuple[str, Tuple[str, ...]], ...]
    max_calls: int
    issued_at: str
    expires_at: str
    consent: ConsentEvidence
    minted_by: str                       # the service that recorded the grant (never an agent)
    parent_grant_id: str = ""
    parent_digest: str = ""
    max_amount_minor: Optional[int] = None   # the most a request may ASK for; never an authority to pay
    currency: str = ""

    def __post_init__(self) -> None:
        for f in ("grant_id", "tenant", "subject", "agent_client_id", "ceiling_id", "minted_by"):
            ident(getattr(self, f), what=f)
        if is_agent_principal(self.minted_by):
            raise DelegationContractError("mint_by_agent", "no agent mints a grant")
        if not (isinstance(self.ceiling_digest, str) and self.ceiling_digest.startswith("rcv1:")):
            raise DelegationContractError("invalid_field", "ceiling_digest must be an rcv1 digest of the ceiling")
        acts = explicit_names(self.actions, what="action")
        if not acts:
            raise DelegationContractError("no_actions", "a grant lists the actions it covers")
        object.__setattr__(self, "actions", acts)
        res = _resources(self.resources)
        if dict(res).get(CUSTOMER_REF) != (self.subject,):
            raise DelegationContractError("customer_not_bound", f"a grant binds {CUSTOMER_REF} to exactly its subject")
        object.__setattr__(self, "resources", res)
        minor(self.max_calls, what="max_calls", positive=True)
        if not isinstance(self.consent, ConsentEvidence):
            raise DelegationContractError("invalid_consent", "consent must be a ConsentEvidence record")
        if self.consent.consented_by != self.subject:
            raise DelegationContractError("consent_not_subject", "consent must come from the customer the grant is for")
        issued, expires = when(self.issued_at, what="issued_at"), when(self.expires_at, what="expires_at")
        if not expires > issued:
            raise DelegationContractError("invalid_field", "expires_at must be after issued_at")
        if when(self.consent.consented_at, what="consented_at") > issued:
            raise DelegationContractError("consent_after_issue", "consent must be given before the grant is issued")
        if bool(self.parent_grant_id) != bool(self.parent_digest):
            raise DelegationContractError("invalid_field", "parent_grant_id and parent_digest come together")
        if self.parent_grant_id:
            ident(self.parent_grant_id, what="parent_grant_id")
        if (self.max_amount_minor is None) != (not self.currency):
            raise DelegationContractError("invalid_field", "max_amount_minor and currency come together")
        if self.max_amount_minor is not None:
            minor(self.max_amount_minor, what="max_amount_minor")
            if not (isinstance(self.currency, str) and len(self.currency) == 3 and self.currency.isupper()):
                raise DelegationContractError("invalid_field", "currency must be a three-letter upper-case code")

    @property
    def principal_id(self) -> str:
        return DELEGATED_PREFIX + self.grant_id

    def resource(self, name: str) -> Tuple[str, ...]:
        return dict(self.resources).get(name, ())

    def canonical_form(self) -> dict:
        d: dict = {"version": DELEGATION_GRANT_CONTRACT_VERSION, "grant_id": self.grant_id, "tenant": self.tenant,
                   "subject": self.subject, "agent_client_id": self.agent_client_id, "ceiling_id": self.ceiling_id,
                   "ceiling_digest": self.ceiling_digest, "actions": list(self.actions),
                   "resources": [[k, list(v)] for k, v in self.resources], "max_calls": self.max_calls,
                   "issued_at": self.issued_at, "expires_at": self.expires_at, "consent": self.consent.canonical_form(),
                   "minted_by": self.minted_by}
        if self.parent_grant_id:
            d["parent_grant_id"], d["parent_digest"] = self.parent_grant_id, self.parent_digest
        if self.max_amount_minor is not None:
            d["max_amount_minor"], d["currency"] = self.max_amount_minor, self.currency
        return d

    @property
    def content_hash(self) -> str:
        return content_hash(self.canonical_form())


@dataclass(frozen=True)
class DelegationRevocation:
    grant_id: str
    tenant: str
    revoked_by: str
    revoked_at: str
    reason: str = ""

    def __post_init__(self) -> None:
        for f in ("grant_id", "tenant", "revoked_by"):
            ident(getattr(self, f), what=f)
        when(self.revoked_at, what="revoked_at")
        if not isinstance(self.reason, str) or len(self.reason) > 500:
            raise DelegationContractError("invalid_field", "reason is text of at most 500 characters")

    def canonical_form(self) -> dict:
        d = {"version": DELEGATION_REVOCATION_CONTRACT_VERSION, "grant_id": self.grant_id, "tenant": self.tenant,
             "revoked_by": self.revoked_by, "revoked_at": self.revoked_at}
        if self.reason:
            d["reason"] = self.reason
        return d

    @property
    def content_hash(self) -> str:
        return content_hash(self.canonical_form())


# ── rules ────────────────────────────────────────────────────────────────────────────────────────────
def _within_ceiling(grant: DelegationGrant, ceiling: DelegationCeiling) -> None:
    if grant.tenant != ceiling.tenant or grant.ceiling_id != ceiling.ceiling_id:
        raise DelegationContractError("tenant_mismatch", "the grant names another tenant's or another ceiling")
    if grant.ceiling_digest != ceiling.content_hash:
        raise DelegationContractError("ceiling_changed", "the ceiling the grant was minted under has changed")
    if grant.consent.method not in ceiling.consent_methods:
        raise DelegationContractError("consent_method_disabled", f"the tenant does not accept {grant.consent.method} consent")
    for a in grant.actions:
        if matches_any(a, ceiling.forbidden):
            raise DelegationContractError("forbidden_action", f"{a} is forbidden for customer delegations")
        if a not in ceiling.actions:
            raise DelegationContractError("action_not_in_ceiling", f"{a} is not in the tenant's ceiling")
    life = (when(grant.expires_at, what="expires_at") - when(grant.issued_at, what="issued_at")).total_seconds()
    if life > ceiling.max_lifetime_s:
        raise DelegationContractError("lifetime_exceeds_ceiling", "the grant lasts longer than the ceiling allows")
    if grant.max_calls > ceiling.max_calls:
        raise DelegationContractError("calls_exceed_ceiling", "the grant allows more calls than the ceiling")


def check_mint(grant: DelegationGrant, ceiling: DelegationCeiling, *, requested_by: str) -> None:
    """A new root grant. Only the customer asks for it (``requested_by == subject``): never an agent, and never a person of
    the tenant on the customer's behalf (a support-verified consent still names the customer as the one who asked, and the
    person who verified them as the witness). Raises :class:`DelegationContractError`."""
    if is_agent_principal(requested_by):
        raise DelegationContractError("mint_by_agent", "no agent mints a grant")
    if requested_by != grant.subject:
        raise DelegationContractError("mint_not_by_subject", "only the customer asks for a delegation of their own authority")
    if grant.parent_grant_id:
        raise DelegationContractError("not_a_root_grant", "a grant with a parent is made by narrowing")
    _within_ceiling(grant, ceiling)


def check_narrow(parent: DelegationGrant, child: DelegationGrant, ceiling: DelegationCeiling, *, requested_by: str) -> None:
    """``child`` may replace ``parent`` only if it is no wider in any respect. The customer or the agent itself may narrow;
    nothing widens (a wider grant is a new mint, with fresh consent)."""
    if requested_by not in (parent.subject, parent.principal_id):
        raise DelegationContractError("narrow_not_permitted", "only the customer or the agent holding the grant narrows it")
    if (child.parent_grant_id, child.parent_digest) != (parent.grant_id, parent.content_hash):
        raise DelegationContractError("parent_mismatch", "the narrowed grant must name its parent by id and digest")
    same = ("tenant", "subject", "agent_client_id", "ceiling_id", "ceiling_digest")
    if any(getattr(child, f) != getattr(parent, f) for f in same):
        raise DelegationContractError("delegation_not_narrowing", "a narrowed grant keeps tenant, customer, agent and ceiling")
    wider = (not set(child.actions) <= set(parent.actions)
             or any(not set(child.resource(k)) <= set(v) or not child.resource(k) for k, v in parent.resources)
             or child.max_calls > parent.max_calls
             or when(child.expires_at, what="expires_at") > when(parent.expires_at, what="expires_at")
             or (parent.max_amount_minor is not None
                 and (child.max_amount_minor is None or child.max_amount_minor > parent.max_amount_minor
                      or child.currency != parent.currency)))
    if wider:
        raise DelegationContractError("delegation_not_narrowing", "a delegation can only narrow")
    _within_ceiling(child, ceiling)


def may_revoke(grant: DelegationGrant, revoked_by: PrincipalRef) -> bool:
    """The customer, the agent holding the grant (giving it up), or a person of the grant's tenant."""
    if revoked_by.id in (grant.subject, grant.principal_id):
        return True
    return revoked_by.kind == "user" and revoked_by.tenant == grant.tenant and not is_agent_principal(revoked_by.id)


def may_approve(grant: DelegationGrant, approver_id: str, *, requester: str = "") -> bool:
    """Whether ``approver_id`` may decide something the grant's agent asked for: never an agent, never the requester, never
    the customer the agent acts for, and never the person who witnessed the consent behind the grant."""
    if is_agent_principal(approver_id) or not approver_id:
        return False
    return approver_id not in {requester, grant.principal_id, grant.subject, grant.consent.consented_by,
                               grant.consent.witnessed_by} - {""}


class DelegationReason(str, Enum):
    ALLOWED = "allowed"
    REVOKED = "revoked"
    CEILING_REVOKED = "ceiling_revoked"
    TENANT_MISMATCH = "tenant_mismatch"
    CEILING_CHANGED = "ceiling_changed"
    NOT_YET_VALID = "not_yet_valid"
    EXPIRED = "expired"
    FORBIDDEN = "forbidden"
    ACTION_NOT_GRANTED = "action_not_granted"
    RESOURCE_OUT_OF_SCOPE = "resource_out_of_scope"
    AMOUNT_INVALID = "amount_invalid"
    AMOUNT_OVER_LIMIT = "amount_over_limit"
    CALL_LIMIT_EXCEEDED = "call_limit_exceeded"


@dataclass(frozen=True)
class DelegationDecision:
    allowed: bool
    reason: DelegationReason
    argument: str = ""                   # the resource argument that failed (never its value)

    def canonical_form(self) -> dict:
        d = {"allowed": self.allowed, "reason": self.reason.value}
        if self.argument:
            d["argument"] = self.argument
        return d


def _in_scope(value: Any, allowed: Tuple[str, ...]) -> bool:
    if isinstance(value, (list, tuple)):
        return bool(value) and all(isinstance(v, str) and v in allowed for v in value)
    return isinstance(value, str) and value in allowed


def evaluate_delegation(grant: DelegationGrant, ceiling: DelegationCeiling, *, tenant: str, action: str,
                        arguments: Mapping[str, Any], now: str, revoked: bool = False, ceiling_revoked: bool = False,
                        calls_made: int = 0, amount_argument: str = "amount_minor") -> DelegationDecision:
    """Whether the grant covers one more call. The checks run in a fixed order and the first that fails names the reason.
    A resource the grant names must be present in the arguments and inside the grant (exact values; a list argument must
    have every element inside); a missing argument is out of scope, never a pass."""
    def no(r: DelegationReason, arg: str = "") -> DelegationDecision:
        return DelegationDecision(False, r, arg)

    if revoked:
        return no(DelegationReason.REVOKED)
    if ceiling_revoked:
        return no(DelegationReason.CEILING_REVOKED)
    if tenant != grant.tenant or grant.tenant != ceiling.tenant or grant.ceiling_id != ceiling.ceiling_id:
        return no(DelegationReason.TENANT_MISMATCH)
    if grant.ceiling_digest != ceiling.content_hash:
        return no(DelegationReason.CEILING_CHANGED)
    at = when(now, what="now")
    if at < when(grant.issued_at, what="issued_at"):
        return no(DelegationReason.NOT_YET_VALID)
    if not at < when(grant.expires_at, what="expires_at"):
        return no(DelegationReason.EXPIRED)
    if matches_any(action, ceiling.forbidden):
        return no(DelegationReason.FORBIDDEN)
    if action not in grant.actions or action not in ceiling.actions:
        return no(DelegationReason.ACTION_NOT_GRANTED)
    for key, allowed in grant.resources:
        if key not in arguments or not _in_scope(arguments[key], allowed):
            return no(DelegationReason.RESOURCE_OUT_OF_SCOPE, key)
    if grant.max_amount_minor is not None and amount_argument in arguments:
        amt = arguments[amount_argument]
        if isinstance(amt, bool) or not isinstance(amt, int) or amt < 0:
            return no(DelegationReason.AMOUNT_INVALID, amount_argument)
        if amt > grant.max_amount_minor:
            return no(DelegationReason.AMOUNT_OVER_LIMIT, amount_argument)
    if calls_made + 1 > grant.max_calls:
        return no(DelegationReason.CALL_LIMIT_EXCEEDED)
    return DelegationDecision(True, DelegationReason.ALLOWED)
