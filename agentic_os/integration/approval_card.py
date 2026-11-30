"""The data an approval card shows for an external communication: what it costs, whether the provider's window and template rules allow
it, whether the person agreed to be contacted, which connection (mode and provider) it would go through, and whether a standing
authorization would have covered it.

This is DATA for a screen, not a screen. ``build_card`` reads the same stores the guard enforces with (consent, provider policy, binding,
standing policy) in their read-only form, so what the person is shown is what the guard will decide: nothing is reserved, consumed or
recorded by rendering a card. Every figure says where it comes from; a thing the product cannot know (whether a template is approved
*at the provider*) is shown as ``unknown`` rather than assumed. The card is a snapshot with an ``as_of`` time: a window can close and
a quota fill between the card and the send, which is why the guard checks again at execution.

``ExternalCommsCards`` is the ``card_provider`` of ``InboxApprovalStore``: a gated call parks an approval request, and the card is built for it.
"""
from __future__ import annotations

import hashlib
from typing import Any, Callable, Dict, Mapping, Optional

from .outbox import Effect, OutboundGuard

CARD_SCHEMA = "aos.approval-card/external-communication/v1"
TEMPLATE_STATUSES = ("approved", "in_review", "paused", "rejected", "disabled", "unknown")
#: the argument names an external-communication capability call carries; the mapping to an Effect is in one place
_ARG = ("binding_id", "provider", "operation", "subject", "channel", "purpose", "template_class", "last_inbound_at", "cost_minor", "message_class", "grant_id")


def mask_subject(subject: str) -> str:
    """A recipient as a person can recognise it without the card carrying the whole identifier."""
    s = (subject or "").strip()
    if "@" in s:
        local, _, host = s.partition("@")
        return (local[:1] + "***@" + host) if local else "***@" + host
    digits = [c for c in s if c.isdigit()]
    if len(digits) >= 7:
        return (s[:2] if s.startswith("+") else "") + "".join(digits[:3 if s.startswith("+") else 2]) + "…" + "".join(digits[-4:])
    return s[:2] + "…" if len(s) > 4 else s


def effect_from_request(request: Any) -> Optional[Effect]:
    """The effect a gateway request for an external communication describes, or ``None`` when it is not one (no recipient and channel)."""
    a: Mapping[str, Any] = getattr(request, "arguments", {}) or {}
    if not (a.get("subject") and a.get("channel") and a.get("binding_id")):
        return None
    li = a.get("last_inbound_at")
    return Effect(
        tenant=request.principal.tenant, binding_id=str(a["binding_id"]), provider=str(a.get("provider", "")),
        operation=str(a.get("operation") or request.capability), idempotency_key=str(request.idempotency_key or request.request_id),
        payload={}, subject=str(a["subject"]), channel=str(a["channel"]), purpose=str(a.get("purpose", "")), template_class=str(a.get("template_class", "")),
        cost_minor=int(a.get("cost_minor") or 0), cost_declared="cost_minor" in a, last_inbound_at=float(li) if li is not None else None,
        grant_id=str(a.get("grant_id", "")), message_class=str(a.get("message_class", "")))


def build_card(guard: OutboundGuard, effect: Effect, *, template_status: str = "unknown", content_flags: tuple = ()) -> Dict[str, Any]:
    """The card for ``effect``. ``template_status`` is what the caller has verified about the chosen template at the provider; the default is ``unknown``."""
    now = guard.clock()
    blocking, warnings = [], []
    b = guard.bindings.get(effect.tenant, effect.binding_id)
    if b is None or (effect.provider and b.provider != effect.provider):
        blocking.append("unknown_binding")
        binding = {"binding_id": effect.binding_id, "provider": effect.provider, "mode": None, "environment": None, "known": False}
        pol, pd = None, None
    else:
        binding = {"binding_id": b.binding_id, "provider": b.provider, "mode": b.mode.value, "environment": b.environment.value, "holder_kind": b.holder_kind.value,
                   "cost_model_ref": b.cost_model_ref or None, "authority_fingerprint": b.authority_fingerprint()[:20], "known": True}
        pol = guard.policies.policy_for_channel(b.provider, b.mode, effect.channel) if effect.channel else guard.policies.policy_for(b.provider, b.mode)
        pd = guard.policies.evaluate(tenant=effect.tenant, binding_id=b.binding_id, provider=b.provider, mode=b.mode, environment=b.environment,
                                     operation=effect.operation, recipient=effect.subject, template_class=effect.template_class,
                                     last_inbound_at=guard.inbound_at(effect), reserve=False, at=now, channel=effect.channel)

    consent: Dict[str, Any]
    if effect.subject and effect.channel:
        if guard.consent is None:
            consent = {"status": "unavailable", "reason": "no consent store is configured", "purpose": effect.purpose, "channel": effect.channel}
            blocking.append("consent_unavailable")
        else:
            v = guard.consent.check(effect.tenant, effect.subject, effect.channel, effect.purpose, binding_id=effect.binding_id, at=now)
            consent = {"status": "granted" if v.allowed else "refused", "reason": v.reason, "purpose": effect.purpose, "channel": effect.channel, "record_id": v.record_id or None}
            if not v.allowed:
                blocking.append(f"consent_{v.reason}")
    else:
        consent = {"status": "not_applicable", "reason": "the effect contacts nobody", "purpose": effect.purpose, "channel": effect.channel}

    cost_minor = effect.cost_minor or (pd.cost_minor if pd else 0)
    metered_by = pd.metered_by if pd else "unknown"
    cost = {"estimate_minor": int(cost_minor), "currency": (pd.currency if pd else "USD"), "metered_by": metered_by,
            "estimate_known": bool(effect.cost_declared or (pd and pd.cost_minor)) or metered_by == "none",
            "source": "declared by the sender" if effect.cost_declared else ("provider policy table" if pd and pd.cost_minor else "none stated")}
    if metered_by not in ("none", "unknown") and not cost["estimate_known"]:
        warnings.append("cost_unknown")

    window: Dict[str, Any] = {"applies": False, "in_window": None, "window_hours": None, "outside_window_rule": None}
    if pol is not None and pol.window is not None and pd is not None:
        window = {"applies": pd.in_window is not None, "in_window": pd.in_window, "window_hours": pol.window.window_hours,
                  "outside_window_rule": pol.window.outside_window.value, "opt_in_required": pol.window.opt_in_required}
    template: Dict[str, Any] = {"class": effect.template_class or None}
    if pd is not None and pd.code == "template_required":
        template.update(required=True, status="required_missing")
        blocking.append("template_required")
    elif effect.template_class:
        st = template_status if template_status in TEMPLATE_STATUSES else "unknown"
        template.update(required=bool(window.get("in_window") is False), status=st)
        if st == "unknown":
            warnings.append("template_status_unverified")
        elif st != "approved":
            blocking.append(f"template_{st}")
    else:
        template.update(required=False, status="not_required")

    provider_policy: Dict[str, Any] = {"allowed": False, "code": "no_binding"}
    rule = guard.rule_refusal(effect, guard.bindings.get(effect.tenant, effect.binding_id), False) if pd is not None else None
    if rule is not None:                                  # a workflow-owned channel rule (guard.rules) refuses it: shown as the reason, never as allowed
        blocking.append(rule.code)
    if pd is not None:
        provider_policy = {"allowed": pd.allowed, "code": pd.code, "reason": pd.reason, "retry_after_s": pd.retry_after_s, "restricted": pd.restricted,
                           "policy_version": pol.policy_version if pol else None}
        if not pd.allowed and pd.code != "template_required":
            blocking.append(pd.code)
        if rule is not None:
            provider_policy.update(allowed=False, code=rule.code, reason=rule.reason)

    standing = None
    if effect.grant_id and guard.standing is not None:
        sd = guard.standing.preview(effect, cost_minor=int(cost_minor), metered=bool(pd and pd.metered_by != "none"), currency=cost["currency"])
        standing = {"policy_id": effect.grant_id, "covered": sd.allowed, "code": sd.code, "shadow": sd.shadow, "would_allow": sd.would_allow,
                    "reason": sd.reason or None}

    return {"schema": CARD_SCHEMA, "kind": "external_communication", "as_of": now, "operation": effect.operation, "channel": effect.channel,
            "recipient": {"display": mask_subject(effect.subject), "digest": hashlib.sha256(effect.subject.strip().lower().encode()).hexdigest()[:16]},
            "message_class": effect.message_class or None, "binding": binding, "cost": cost, "window": window, "template": template, "consent": consent,
            "provider_policy": provider_policy, "standing_authorization": standing, "blocking": sorted(set(blocking)), "warnings": sorted(set(warnings)),
            "sendable_as_it_stands": not blocking}


class ExternalCommsCards:
    """The ``card_provider`` for ``InboxApprovalStore``: ``store = InboxApprovalStore(card_provider=ExternalCommsCards(guard))``."""

    def __init__(self, guard: OutboundGuard, *, to_effect: Callable[[Any], Optional[Effect]] = effect_from_request,
                 template_status: Optional[Callable[[Effect], str]] = None) -> None:
        self.guard, self.to_effect, self.template_status = guard, to_effect, template_status

    def __call__(self, request: Any, manifest: Any = None) -> Dict[str, Any]:
        effect = self.to_effect(request)
        if effect is None:
            return {}
        status = self.template_status(effect) if self.template_status else "unknown"
        return build_card(self.guard, effect, template_status=status)
