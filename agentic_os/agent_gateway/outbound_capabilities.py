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
                               "billing.refund.execute": "billing.refund",
                               "calendar.event.create": "calendar.write", "calendar.event.reschedule": "calendar.write", "calendar.event.cancel": "calendar.write",
                               "calendar.availability.read": "calendar.read", "calendar.event.read": "calendar.read"}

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

# ── calendar (workflow W4) ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
# Three writes on the person's calendar through a connection (Google Calendar, Microsoft Graph, ...). Provider-sent invitations are never used: the person is
# told only through ``comms.send`` (consent, window, quiet hours, approval). A booking is refused, with a typed ``slot_conflict``, when the calendar is read
# again inside the effect and the time is taken. Two reads (free/busy and one event) need no approval but go through the same boundary.
_CAL = {"calendar_id": {"type": "string", "maxLength": 160}, "timezone": {"type": "string", "maxLength": 64}, "title": {"type": "string", "maxLength": 200},
        "contact_ref": {"type": "string", "maxLength": 160}, "appointment_id": {"type": "string", "maxLength": 160}, "location": {"type": "string", "maxLength": 200},
        "buffer_minutes": {"type": "integer", "minimum": 0, "maximum": 240}}
CALENDAR_MANIFESTS: Tuple[CapabilityManifest, ...] = (
    CapabilityManifest(
        "calendar.event.create", "Hold a time on a person's calendar for one appointment (nobody is invited by the provider; the person is told through comms.send). Needs a "
        "person's approval of exactly this booking, or a terms grant for the connection. The calendar is read again inside the booking and a time that is taken is refused "
        "with the typed code slot_conflict; an unknown outcome is reconciled by reading the calendar for the idempotency key before any retry.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["calendar.event.create"],), risk_tier=RiskTier.CONSEQUENTIAL, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound", compensation="calendar.event.cancel",
        input_schema=_schema(("binding_id", "start", "end", "idempotency_key"), start={"type": "string"}, end={"type": "string"}, **_CAL),
        data_classes=(DataClass.PII,)),
    CapabilityManifest(
        "calendar.event.reschedule", "Move an appointment this product made to another time on the same calendar. Needs approval of exactly the new time or a terms grant. "
        "The new time is checked for a clash inside the effect and the event's etag is matched, so a booking that was changed in the meantime is refused (stale_etag).",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["calendar.event.reschedule"],), risk_tier=RiskTier.CONSEQUENTIAL, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound",
        input_schema=_schema(("binding_id", "event_ref", "start", "end", "idempotency_key"), event_ref={"type": "string"}, start={"type": "string"}, end={"type": "string"},
                             expected_etag={"type": "string"}, **_CAL),
        data_classes=(DataClass.PII,)),
    CapabilityManifest(
        "calendar.event.cancel", "Release an appointment this product made. Idempotent: cancelling what is already gone succeeds. Needs approval or a terms grant.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["calendar.event.cancel"],), risk_tier=RiskTier.CONSEQUENTIAL, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider="outbound",
        input_schema=_schema(("binding_id", "event_ref", "idempotency_key"), event_ref={"type": "string"}, reason={"type": "string", "maxLength": 300},
                             expected_etag={"type": "string"}, **_CAL),
        data_classes=(DataClass.PII,)),
)
READ_MANIFESTS: Tuple[CapabilityManifest, ...] = (
    CapabilityManifest(
        "calendar.availability.read", "Read when a connected calendar is busy between two times (free/busy only: no titles, no attendees). Changes nothing.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["calendar.availability.read"],), risk_tier=RiskTier.READ, side_effecting=False, provider="outbound",
        input_schema=_schema(("binding_id", "start", "end"), start={"type": "string"}, end={"type": "string"}, calendar_id={"type": "string", "maxLength": 160}),
        data_classes=(DataClass.INTERNAL,)),
    CapabilityManifest(
        "calendar.event.read", "Read one appointment this product made: whether it still exists, its time, its etag and any other booking that now overlaps it. "
        "Name it by event_ref or by lookup_key (the idempotency key it was created under). Changes nothing.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["calendar.event.read"],), risk_tier=RiskTier.READ, side_effecting=False, provider="outbound",
        input_schema=_schema(("binding_id",), event_ref={"type": "string"}, lookup_key={"type": "string", "maxLength": 200}, calendar_id={"type": "string", "maxLength": 160},
                             buffer_minutes={"type": "integer", "minimum": 0, "maximum": 240}),
        data_classes=(DataClass.PII,)),
)
MANIFESTS = MANIFESTS + CALENDAR_MANIFESTS

OUTBOUND_CAPABILITIES = tuple(m.name for m in MANIFESTS)
#: the read capabilities of the boundary (registered too; they are not side-effecting, need no approval and are not in ``OUTBOUND_CAPABILITIES``)
READ_CAPABILITIES = tuple(m.name for m in READ_MANIFESTS)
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
    for m in READ_MANIFESTS:                                       # reads keep their own (automatic) policy: a read needs no approval, whatever the write policy is
        registry.register(m, handlers[m.name])
    return registry


def gateway_kwargs(boundary: Any) -> Mapping[str, Any]:
    """The ``AgentGateway`` arguments this boundary needs: it is the approval store (the gate that parks a card or lets a covered call through)."""
    return {"approvals": boundary}
