"""One mapping between the two risk scales, in one place.

The business-connector registry (``connector_capabilities.yaml``, redevops-connectors) grades a capability 0..4; the Governed Agent
Gateway grades it ``RiskTier`` 0..3. Both feed the same approval decision, so they must agree on what a number means:

====================  ==================  =======================================================  =================
connector tier        gateway ``RiskTier``  what it is                                               approval default
====================  ==================  =======================================================  =================
0, 1                  READ (0)            a read, a probe, a lookup                                auto
2                     BOUNDED_WRITE (1)   a bounded, reversible write (a CRM upsert, a note)        if policy allows
3                     CONSEQUENTIAL (2)   an external, hard-to-take-back effect (a message, a post) required
4                     CRITICAL (3)        money, destruction, legal, security                      mandatory
====================  ==================  =======================================================  =================

Two rules on top: a capability that **writes** is never lower than ``BOUNDED_WRITE`` whatever tier it declares, and one flagged
``human_required`` is ``MANDATORY`` whatever its tier. ``connector_tier_of`` is the inverse for the lowest connector tier of a risk
(READ -> 1: the registry grades reads as 1, and 0 is not used by any capability).
"""
from __future__ import annotations

from typing import Dict

CONNECTOR_TO_GATEWAY: Dict[int, int] = {0: 0, 1: 0, 2: 1, 3: 2, 4: 3}
_GATEWAY_TO_CONNECTOR: Dict[int, int] = {0: 1, 1: 2, 2: 3, 3: 4}


def gateway_tier(connector_tier: int, *, write: bool = False):
    """The gateway ``RiskTier`` of a connector capability. An unknown tier fails closed to the highest."""
    from agentic_os.agent_gateway.contracts import RiskTier   # noqa: PLC0415 - keeps this module importable without the gateway
    mapped = CONNECTOR_TO_GATEWAY.get(connector_tier, 3) if isinstance(connector_tier, int) and not isinstance(connector_tier, bool) else 3
    if write and mapped < 1:
        mapped = 1
    return RiskTier(mapped)


def connector_tier_of(risk) -> int:
    return _GATEWAY_TO_CONNECTOR[int(risk)]


def approval_policy_for(connector_tier: int, *, write: bool = False, human_required: bool = False):
    from agentic_os.agent_gateway.contracts import ApprovalPolicy, RiskTier   # noqa: PLC0415
    if human_required:
        return ApprovalPolicy.MANDATORY
    return ApprovalPolicy.default_for(gateway_tier(connector_tier, write=write))
