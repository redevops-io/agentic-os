"""``DelegationCeiling`` — the most a tenant lets any customer delegation in it cover."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

from runtime_contracts.canonical import content_hash
from ._common import DelegationContractError, explicit_names, ident, is_agent_principal, is_money_action, matches_any, minor, when

DELEGATION_CEILING_CONTRACT_VERSION = "delegation-ceiling/v1"

_CONSENT_METHODS = frozenset({"customer_session", "signed_link", "support_verified"})   # = grant.CONSENT_METHODS

#: capability patterns no customer delegation may ever cover: money leaves or is committed. Every ceiling forbids them;
#: a ceiling that leaves one out is refused. They are matched case-insensitively, and ``is_money_action`` also refuses any
#: name with a money word in it (``MONEY_TOKENS``, ``MONEY_SEGMENTS``), whatever its shape. (A claim that ASKS for money is a
#: proposal a person of the tenant decides.)
MONEY_MOVEMENT: Tuple[str, ...] = ("billing.*", "payments.*", "*.refund*", "*.payout*", "*.transfer*", "*.charge.create*")


@dataclass(frozen=True)
class DelegationCeiling:
    ceiling_id: str
    tenant: str
    actions: Tuple[str, ...]             # explicit capability names a customer may delegate, at most
    max_lifetime_s: int                  # the longest a grant under this ceiling may last
    max_calls: int                       # the most calls a grant under this ceiling may allow
    set_by: str                          # the person of the tenant who set it (never an agent)
    issued_at: str
    forbidden: Tuple[str, ...] = MONEY_MOVEMENT
    #: the consent methods this tenant accepts; a tenant may switch ``support_verified`` (or any other) off
    consent_methods: Tuple[str, ...] = ("customer_session", "signed_link", "support_verified")

    def __post_init__(self) -> None:
        ident(self.ceiling_id, what="ceiling_id")
        ident(self.tenant, what="tenant")
        ident(self.set_by, what="set_by")
        if is_agent_principal(self.set_by):
            raise DelegationContractError("set_by_agent", "a ceiling is set by a person of the tenant, never by an agent")
        acts = explicit_names(self.actions, what="action")
        if not acts:
            raise DelegationContractError("no_actions", "a ceiling lists the actions it allows")
        forb = tuple(sorted(set(self.forbidden)))
        for p in forb:
            if not isinstance(p, str) or not p.strip() or p != p.strip() or len(p) > 200:
                raise DelegationContractError("invalid_field", "a forbidden pattern is a non-empty pattern without surrounding whitespace")
        missing = sorted(set(MONEY_MOVEMENT) - set(forb))
        if missing:
            raise DelegationContractError("money_not_forbidden", f"a ceiling must forbid money movement (missing {missing})")
        bad = [a for a in acts if is_money_action(a) or matches_any(a, forb)]
        if bad:
            raise DelegationContractError("forbidden_action", f"actions {bad} are forbidden for customer delegations")
        minor(self.max_lifetime_s, what="max_lifetime_s", positive=True)
        minor(self.max_calls, what="max_calls", positive=True)
        when(self.issued_at, what="issued_at")
        methods = tuple(sorted(set(self.consent_methods)))
        if not methods or not set(methods) <= _CONSENT_METHODS:
            raise DelegationContractError("invalid_consent", f"consent_methods must be a non-empty subset of {sorted(_CONSENT_METHODS)}")
        object.__setattr__(self, "actions", acts)
        object.__setattr__(self, "forbidden", forb)
        object.__setattr__(self, "consent_methods", methods)

    def canonical_form(self) -> dict:
        return {"version": DELEGATION_CEILING_CONTRACT_VERSION, "ceiling_id": self.ceiling_id, "tenant": self.tenant,
                "actions": list(self.actions), "forbidden": list(self.forbidden), "max_lifetime_s": self.max_lifetime_s,
                "max_calls": self.max_calls, "set_by": self.set_by, "issued_at": self.issued_at,
                "consent_methods": list(self.consent_methods)}

    @property
    def content_hash(self) -> str:
        return content_hash(self.canonical_form())


def ceiling_from_record(rec: object) -> DelegationCeiling:
    """A ceiling from its canonical form (as stored, or as another runtime sends it). Any other version is refused; the
    record is rebuilt, so every construction rule applies again."""
    if not isinstance(rec, dict) or rec.get("version") != DELEGATION_CEILING_CONTRACT_VERSION:
        raise DelegationContractError("unsupported_version", f"only {DELEGATION_CEILING_CONTRACT_VERSION} is read")
    try:
        return DelegationCeiling(ceiling_id=rec["ceiling_id"], tenant=rec["tenant"], actions=tuple(rec["actions"]),
                                 max_lifetime_s=rec["max_lifetime_s"], max_calls=rec["max_calls"], set_by=rec["set_by"],
                                 issued_at=rec["issued_at"], forbidden=tuple(rec["forbidden"]),
                                 consent_methods=tuple(rec["consent_methods"]))
    except DelegationContractError:
        raise
    except (KeyError, TypeError, ValueError):
        raise DelegationContractError("invalid_record", "the ceiling record is incomplete or malformed") from None
