"""Who is calling through the gateway: the three agent kinds, on the gateway's one identity model.

Every agent principal id starts with ``agent:``. A tenant's own agent is ``agent:<id>`` (a token file entry) or ``agent:conn-<id>`` (an OAuth
connection); an agent acting under authority one customer of the tenant delegated (``delegation.py``) is ``agent:dlg:<grant_id>``; the runtime's
own agents are mission children with a child credential. Because a customer's agent keeps the ``agent:`` prefix, every check that asks "is this
an agent?" refuses it what it refuses any agent (an approval decision, a preauthorization), with no change to that check.

The records mirror ``runtime_contracts.delegation`` (``external-principal/v1``); this module is the kernel's classification of a
:class:`~agentic_os.agent_gateway.contracts.GatewayPrincipal`, not a second identity.
"""
from __future__ import annotations

from typing import Any, Callable, FrozenSet

AGENT_PREFIX = "agent:"
DELEGATED_PREFIX = "agent:dlg:"
DELEGATED_CLIENT_PREFIX = "dlg:"

TENANT_AGENT = "tenant_agent"
CUSTOMER_AGENT = "customer_agent"
RAILS_AGENT = "rails_agent"
KINDS: FrozenSet[str] = frozenset({TENANT_AGENT, CUSTOMER_AGENT, RAILS_AGENT})

#: the only capabilities a customer's agent can ever be granted (the tenant's ceiling and the customer's grant narrow this further). Each is
#: scoped by ``customer_ref`` and ``order_id``. Nothing that moves money is here, and nothing a tenant's own staff or agents use.
CUSTOMER_FACING: FrozenSet[str] = frozenset({"retail.claim.submit", "retail.claim.add_evidence", "retail.claim.status",
                                             "retail.order.read_own"})
#: what anything a customer's agent submits counts as: the customer's own assertion, never verified by being submitted and never
#: superseding authoritative evidence (``runtime_contracts.delegation.AGENT_CLAIM_EVIDENCE``).
AGENT_CLAIM_EVIDENCE = "agent_claim"


def canonical_id(value: Any) -> str:
    """The form principal ids are compared in: surrounding whitespace dropped, case folded. Non-text is ""."""
    return value.strip().casefold() if isinstance(value, str) else ""


def is_agent_principal(principal_id: Any) -> bool:
    """Any agent, of any kind, in any case and with any surrounding whitespace (``AGENT:x`` and `` agent:x`` too). Anything that is not
    text counts as an agent: it can never be the person an approval needs."""
    return not isinstance(principal_id, str) or canonical_id(principal_id).startswith(AGENT_PREFIX)


def actor_kind(gp: Any) -> str:
    """The kind of agent a gateway principal is, or "" for a caller that is not an agent (a person, the shared bearer). A declared kind
    other than customer_agent is honoured only for an agent id: a person-shaped principal never becomes an agent kind by declaring one."""
    declared = str(getattr(gp, "actor_kind", "") or "")
    subject = str(getattr(gp, "subject", "") or "")
    if declared == CUSTOMER_AGENT or getattr(gp, "delegation_id", "") or canonical_id(subject).startswith(DELEGATED_PREFIX):
        return CUSTOMER_AGENT                     # any one of the three marks makes it a customer's agent: never less restricted
    if not is_agent_principal(subject):
        return ""
    return declared if declared in KINDS else TENANT_AGENT


def is_customer_agent(gp: Any) -> bool:
    return actor_kind(gp) == CUSTOMER_AGENT


# ── who may not decide a customer agent's request ───────────────────────────────────────────────────────
_EXCLUSIONS: "Callable[[str], FrozenSet[str]] | None" = None


def set_approval_exclusions(resolver: "Callable[[str], FrozenSet[str]] | None") -> None:
    """Installed by ``DelegationService.install()``: requester -> the persons who may not decide what it asked for."""
    global _EXCLUSIONS
    _EXCLUSIONS = resolver


def approval_refusal(requester: Any, approver: Any) -> str:
    """Why ``approver`` may not decide a request ``requester`` made, or "". Never an agent of any kind, never the requester; for a request a
    customer's agent made, also never the customer it acts for nor the person who witnessed that customer's consent. A customer agent's
    request with no delegation service installed (or whose grant cannot be read) cannot be decided at all: fail closed."""
    if not canonical_id(approver) or is_agent_principal(approver):
        return "an agent cannot decide this request"
    if canonical_id(approver) == canonical_id(requester):
        return "the requester cannot decide this request"
    if canonical_id(requester).startswith(DELEGATED_PREFIX):
        try:
            excluded = _EXCLUSIONS(requester.strip()) if _EXCLUSIONS is not None else frozenset({"*"})
        except Exception:  # noqa: BLE001 - an exclusion source that fails decides nothing
            excluded = frozenset({"*"})
        if "*" in excluded:
            return "the delegation behind this request cannot be read, so it cannot be decided now"
        if canonical_id(approver) in {canonical_id(x) for x in excluded}:
            return "the customer the agent acts for, or the person who verified their consent, cannot decide this request"
    return ""
