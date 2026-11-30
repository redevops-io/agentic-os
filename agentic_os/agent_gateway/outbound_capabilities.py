"""The outbound capabilities of the Governed Agent Gateway: the registered way to send a message or write a record in an external provider.

``register(registry, boundary)`` adds one capability per outbound operation (``comms.send``, ``crm.person.upsert``,
``crm.company.upsert``, ``crm.opportunity.create``, ``crm.opportunity.update_stage``, ``social.post.publish``, ``billing.refund.execute``). Their handlers are the ones ``OutboundBoundary.handlers()`` returns and are the
only code in this repository that makes a provider adapter act (an adapter refuses a call without a ticket the boundary issues). The
gateway's own pipeline runs first: visibility and permission, risk tier, budget, the approval gate (``boundary`` is the gateway's
``ApprovalStore`` for these capabilities, so the gate parks a card for a person or lets a covered call through), idempotency; the handler then
re-checks consent, provider policy, binding and authority at execution.

Every way a call can arrive (REST, MCP, a local or background agent, Sidekick's apply step, a scheduled follow-up, a webhook worker, a mission
node) is a ``GatewayRequest``: ``entry_points.py`` builds them, labelling the ``protocol``. Nothing else calls a handler.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Tuple

from .contracts import ApprovalPolicy, CapabilityKind, CapabilityManifest, DataClass, RiskTier
from .registry import CapabilityRegistry

#: the permission names (grants) an outbound call needs; a deployment grants them to the principals that may act
PERMISSIONS: Dict[str, str] = {"comms.send": "comms.send", "crm.person.upsert": "crm.write", "crm.opportunity.create": "crm.write",
                               "crm.opportunity.update_stage": "crm.write", "crm.company.upsert": "crm.write", "social.post.publish": "social.publish",
                               "billing.refund.execute": "billing.refund"}

_COMMON = {"binding_id": {"type": "string"}, "idempotency_key": {"type": "string", "minLength": 4, "maxLength": 200}, "grant_id": {"type": "string"},
           "cost_minor": {"type": "integer", "minimum": 0}, "provider": {"type": "string"}, "lead_ref": {"type": "string"}}


def _schema(required: Tuple[str, ...], **props: Any) -> Dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "properties": {**_COMMON, **props}, "required": list(required)}


MANIFESTS: Tuple[CapabilityManifest, ...] = (
    CapabilityManifest(
        "comms.send", "Send one message to one person through a connection (email or chat). Consequential: it needs a person's approval of exactly this "
        "message, or a standing grant that covers it. The consent of the person, the provider's rules, the cost and the connection are checked again at "
        "the moment of sending. Pass an idempotency_key; the same key never sends twice, and an unknown outcome is reconciled before any retry.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["comms.send"],), risk_tier=RiskTier.CONSEQUENTIAL, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound",
        input_schema=_schema(("binding_id", "subject", "channel", "purpose", "body", "idempotency_key"), subject={"type": "string"}, channel={"type": "string"},
                             purpose={"type": "string"}, body={"type": "string", "maxLength": 4000}, subject_line={"type": "string", "maxLength": 300},
                             template_class={"type": "string"}, message_class={"type": "string"}, last_inbound_at={"type": "number"},
                             content_flags={"type": "array", "items": {"type": "string"}}),
        data_classes=(DataClass.PII, DataClass.CUSTOMER_CONTENT)),
    CapabilityManifest(
        "crm.person.upsert", "Create the person in the CRM connection unless one with the same email already exists (never a second). Needs approval or a covering grant.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["crm.person.upsert"],), risk_tier=RiskTier.BOUNDED_WRITE, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound",
        input_schema=_schema(("binding_id", "email", "idempotency_key"), email={"type": "string"}, first={"type": "string"}, last={"type": "string"},
                             phone={"type": "string"}, source={"type": "string"}),
        data_classes=(DataClass.PII,)),
    CapabilityManifest(
        "crm.opportunity.create", "Create an opportunity for a person already in the CRM connection. Needs approval or a covering grant.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["crm.opportunity.create"],), risk_tier=RiskTier.BOUNDED_WRITE, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound",
        input_schema=_schema(("binding_id", "person_ref", "name", "idempotency_key"), person_ref={"type": "string"}, name={"type": "string"}, stage={"type": "string"}),
        data_classes=(DataClass.INTERNAL,)),
    CapabilityManifest(
        "crm.opportunity.update_stage", "Move an opportunity to a stage. Needs approval or a covering grant.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["crm.opportunity.update_stage"],), risk_tier=RiskTier.BOUNDED_WRITE, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound",
        input_schema=_schema(("binding_id", "opportunity_ref", "stage", "idempotency_key"), opportunity_ref={"type": "string"}, stage={"type": "string"}),
        data_classes=(DataClass.INTERNAL,)),
    CapabilityManifest(
        "crm.company.upsert", "Create the company in the CRM connection unless one with the same domain already exists (never a second). Needs approval or a covering grant.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["crm.company.upsert"],), risk_tier=RiskTier.BOUNDED_WRITE, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound",
        input_schema=_schema(("binding_id", "name", "domain", "idempotency_key"), name={"type": "string"}, domain={"type": "string"}),
        data_classes=(DataClass.INTERNAL,)),
    CapabilityManifest(
        "social.post.publish", "Publish one post to one channel through a connection (a social network or a scheduler). Consequential and public: a person approves exactly "
        "this text, media and channel, one post at a time; no standing grant covers it. Pass an idempotency_key; the same key never posts twice.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["social.post.publish"],), risk_tier=RiskTier.CONSEQUENTIAL, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound",
        input_schema=_schema(("binding_id", "text", "idempotency_key"), text={"type": "string", "maxLength": 10000}, channel_ref={"type": "string"},
                             media_sha256={"type": "string"}, media_ref={"type": "string"}, scheduled_for={"type": "string"}, link={"type": "string"},
                             kind={"type": "string"}, media={"type": "object"}),
        data_classes=(DataClass.PUBLIC,)),
    CapabilityManifest(
        "billing.refund.execute", "Refund part or all of one invoice through a billing connection. Moves money: a person approves exactly this invoice, amount and currency, "
        "one refund at a time; no grant covers it. Pass an idempotency_key; the same key never refunds twice, and an unknown outcome is reconciled before any retry.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["billing.refund.execute"],), risk_tier=RiskTier.CRITICAL, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound",
        input_schema=_schema(("binding_id", "invoice_ref", "amount_minor", "currency", "idempotency_key"), invoice_ref={"type": "string"},
                             amount_minor={"type": "integer", "minimum": 1}, currency={"type": "string", "minLength": 3, "maxLength": 3}, reason={"type": "string", "maxLength": 300}),
        data_classes=(DataClass.FINANCIAL,)),
)

OUTBOUND_CAPABILITIES = tuple(m.name for m in MANIFESTS)
#: the provider id these manifests carry: the marker the bypass-detection test uses to recognise a capability that must run behind the boundary
PROVIDER_MARKER = "outbound"


def register(registry: CapabilityRegistry, boundary: Any, *, approval_policy: Any = None) -> CapabilityRegistry:
    """Register every outbound capability with its boundary handler. ``approval_policy`` (an ``ApprovalPolicy``) replaces the manifests' own: a gateway
    that also holds the calling agent's authority envelope (the production profile) registers them ``MANDATORY`` so the envelope never stands in for the
    approval, which is the boundary's to decide (a person's approval of exactly this effect, or a standing policy)."""
    from dataclasses import replace   # noqa: PLC0415
    handlers = boundary.handlers()
    for m in MANIFESTS:
        registry.register(replace(m, approval_policy=approval_policy) if approval_policy is not None else m, handlers[m.name])
    return registry


def gateway_kwargs(boundary: Any) -> Mapping[str, Any]:
    """The ``AgentGateway`` arguments this boundary needs: it is the approval store (the gate that parks a card or lets a covered call through)."""
    return {"approvals": boundary}
