"""The publishing capabilities of workflow W3: ``social.post.draft`` and ``social.post.schedule``.

They are outbound capabilities like the ones in ``outbound_capabilities.py`` and run behind the same ``OutboundBoundary`` (``boundary.handlers()`` already holds their handlers);
they are registered separately, by a deployment that mounts W3, so the base set of outbound capabilities is unchanged.

What is different from ``social.post.publish``:
* the file is named by id AND SHA-256 and the boundary reads the bytes: the approval names exactly those bytes;
* there is no recipient, no mention and no direct message in the arguments (``additionalProperties: false``): a publishing path posts to a channel and addresses nobody;
* there is no ``grant_id``: no standing permission, terms grant or policy can stand in for a person's approval of a public post, and there is no publish-now action;
* ``idempotency_key`` must be the derived one (``integration.publishing.idempotency_key_for``).
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

from .contracts import ApprovalPolicy, CapabilityKind, CapabilityManifest, DataClass, RiskTier
from .registry import CapabilityRegistry

PERMISSIONS: Dict[str, str] = {"social.post.draft": "social.publish", "social.post.schedule": "social.publish"}
PROVIDER_MARKER = "outbound"

_BASE: Dict[str, Any] = {
    "binding_id": {"type": "string"}, "idempotency_key": {"type": "string", "minLength": 4, "maxLength": 200},
    "text": {"type": "string", "minLength": 1, "maxLength": 10000}, "channel_ref": {"type": "string", "minLength": 1, "maxLength": 200},
    "asset": {"type": "object", "additionalProperties": False, "required": ["asset_id", "sha256"],
              "properties": {"asset_id": {"type": "string", "maxLength": 64}, "sha256": {"type": "string", "minLength": 64, "maxLength": 64}}},
    "utm": {"type": "object", "additionalProperties": {"type": "string", "maxLength": 100}},
}


def _schema(required: Tuple[str, ...], **extra: Any) -> Dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "properties": {**_BASE, **extra}, "required": list(required)}


MANIFESTS: Tuple[CapabilityManifest, ...] = (
    CapabilityManifest(
        "social.post.draft", "Save one post with one exported media file as a DRAFT in a social scheduler (Postiz). Nothing is published. A person approves exactly this text, "
        "channel and file (its SHA-256); an AI-generated file must carry its label. Pass the idempotency_key publishing.idempotency_key_for gives; the same key never posts twice.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["social.post.draft"],), risk_tier=RiskTier.CONSEQUENTIAL, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider=PROVIDER_MARKER,
        input_schema=_schema(("binding_id", "text", "idempotency_key", "channel_ref", "asset")), data_classes=(DataClass.PUBLIC,)),
    CapabilityManifest(
        "social.post.schedule", "Hand one post with one exported media file to a social scheduler (Postiz) to publish at a time at least 15 minutes ahead. Public: a person approves "
        "exactly this text, channel, time and file (its SHA-256), one post at a time; no standing grant covers it and there is no publish-now. An AI-generated file must carry its label. "
        "Once handed over, only the scheduler can stop it.",
        CapabilityKind.DIRECT, permissions=(PERMISSIONS["social.post.schedule"],), risk_tier=RiskTier.CONSEQUENTIAL, side_effecting=True,
        approval_policy=ApprovalPolicy.REQUIRED, idempotent=True, provider=PROVIDER_MARKER,
        input_schema=_schema(("binding_id", "text", "idempotency_key", "channel_ref", "asset", "scheduled_for"), scheduled_for={"type": "string", "maxLength": 40}),
        data_classes=(DataClass.PUBLIC,)),
)

PUBLISHING_CAPABILITIES = tuple(m.name for m in MANIFESTS)


def register(registry: CapabilityRegistry, boundary: Any, *, approval_policy: Any = None) -> CapabilityRegistry:
    """Register the two capabilities with their boundary handlers (the same ``approval_policy`` rule as ``outbound_capabilities.register``)."""
    from dataclasses import replace   # noqa: PLC0415
    handlers = boundary.handlers()
    for m in MANIFESTS:
        registry.register(replace(m, approval_policy=approval_policy) if approval_policy is not None else m, handlers[m.name])
    return registry
