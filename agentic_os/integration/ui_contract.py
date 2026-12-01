"""The data half of the integration UI contract (``docs/integrations/UI_CONTRACTS.md``, ``aos.integration-ui/v1``).

Everything here is data or a pure function: the route table, the vocabularies a screen renders its chips and filters from, the form-schema language
(``aos.ui-schema/v1``) with a checker for it, the schemas of the context keys the business workflows read, and the forms for a standing policy, a
connection and a paid-connectivity authorization. ``ui_api`` is the other half (the routes). A new workflow adds data here (or hands it to the hub
through its backend); it does not add a screen.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

from agentic_os.app_kit.route_authz import RoutePolicy

SCHEMA = "aos.integration-ui/v1"
UI_SCHEMA = "aos.ui-schema/v1"
PREFIX = "/api/integrations/v1"
WHY = "only the person who opened the installed app from its launcher: the session the local gate validated"
MAX_BODY = 64 * 1024

#: route -> (capability name, largest body in bytes). Every route that is not a GET is here and is ``human_only``; ``ui_api.mount`` refuses one that is not.
ROUTES: Dict[str, Tuple[str, int]] = {
    f"POST {PREFIX}/context-schemas/validate": ("integrations.validate_context_value", 0),
    f"POST {PREFIX}/policies": ("integrations.policy_create", 0),
    f"POST {PREFIX}/policies/{{policy_id}}/revise": ("integrations.policy_revise", 0),
    f"POST {PREFIX}/policies/{{policy_id}}/revoke": ("integrations.policy_revoke", 0),
    f"POST {PREFIX}/policies/{{policy_id}}/pause": ("integrations.policy_pause", 0),
    f"POST {PREFIX}/policies/{{policy_id}}/resume": ("integrations.policy_resume", 0),
    f"POST {PREFIX}/policies/{{policy_id}}/mode": ("integrations.policy_mode", 0),
    f"POST {PREFIX}/kill-switch": ("integrations.kill_switch", 0),
    f"POST {PREFIX}/receipts/reconcile-all": ("integrations.reconcile_all", 0),
    f"POST {PREFIX}/receipts/{{effect_id}}/reconcile": ("integrations.reconcile", 0),
    f"POST {PREFIX}/receipts/{{effect_id}}/release": ("integrations.release", 0),
    f"POST {PREFIX}/bindings": ("integrations.binding_create", 0),
    f"PUT {PREFIX}/bindings/{{binding_id}}": ("integrations.binding_update", 0),
    f"PUT {PREFIX}/bindings/{{binding_id}}/credential": ("integrations.binding_credential", 0),
    f"POST {PREFIX}/bindings/{{binding_id}}/check": ("integrations.binding_check", 0),
    f"POST {PREFIX}/bindings/{{binding_id}}/attestations": ("integrations.binding_attest", 0),
    f"POST {PREFIX}/roles/{{role}}/switch-preview": ("integrations.switch_preview", 0),
    f"POST {PREFIX}/roles/{{role}}/switch": ("integrations.switch", 0),
    f"POST {PREFIX}/consent/carry-over": ("integrations.consent_carry_over", 0),
    f"POST {PREFIX}/paid-authorizations": ("integrations.paid_authorization_create", 0),
    f"POST {PREFIX}/paid-authorizations/{{authorization_id}}/revoke": ("integrations.paid_authorization_revoke", 0),
}


def policy(route: str) -> RoutePolicy:
    name, body = ROUTES[route]
    return RoutePolicy(name, "human_only", permission="writes:decide", rationale=WHY, **({"max_body": body} if body else {}))


def policies() -> Dict[str, RoutePolicy]:
    return {r: policy(r) for r in ROUTES}


class UiError(Exception):
    """An answer the person's UI can show: HTTP ``status``, a stable ``error``, a sentence, and optionally per-field problems."""

    def __init__(self, status: int, error: str, detail: str, *, fields: Optional[List[Dict[str, str]]] = None, retryable: bool = False,
                 extra: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(detail)
        self.status, self.error, self.detail, self.fields, self.retryable, self.extra = status, error, detail, fields or [], retryable, dict(extra or {})

    def body(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"error": self.error, "detail": self.detail, "retryable": self.retryable}
        if self.fields:
            out["fields"] = self.fields
        out.update(self.extra)
        return out


def field_error(path: str, code: str, message: str) -> Dict[str, str]:
    return {"path": path, "code": code, "message": message}


# ═══ vocabularies: ids the UI renders as words ═══════════════════════════════════════════════════════════════
def _v(id: str, label: str, tone: str, help: str) -> Dict[str, str]:
    return {"id": id, "label": label, "tone": tone, "help": help}


VOCABULARIES: Dict[str, List[Dict[str, str]]] = {
    "policy_state": [
        _v("active", "On", "good", "Sidekick may do what this allows, within its limits."),
        _v("shadow", "Watching only", "neutral", "It checks what it would have allowed and records it. It allows nothing yet."),
        _v("paused", "Paused", "attention", "You paused this one. It allows nothing until you resume it."),
        _v("halted", "Stopped for everything", "bad", "The stop-everything switch is on. Nothing runs on its own."),
        _v("expired", "Ran out", "attention", "Its end date has passed. Give a new permission to continue."),
        _v("revoked", "Taken back", "bad", "You took this back. It cannot be turned on again."),
        _v("needs_reauthorization", "Needs your say-so again", "attention", "The connection it was given for has changed, so it allows nothing until you give it again."),
    ],
    "receipt_state": [
        _v("pending", "Waiting", "neutral", "Not sent yet: waiting for approval or for its turn."),
        _v("sent", "Sent", "good", "The provider accepted it."),
        _v("confirmed", "Sent and confirmed", "good", "The provider's own record confirms it."),
        _v("unknown_outcome", "Sent, but not confirmed", "attention", "It went out but the answer never came back. Nothing will send it again."),
        _v("failed", "Did not go", "bad", "It did not go through. The reason is shown."),
        _v("refused", "Not allowed to go", "bad", "A rule stopped it before anything was sent. The reason is shown."),
    ],
    "setup_state": [
        _v("ready", "Ready", "good", "Everything this connection needs is recorded."),
        _v("setup_needed", "Setup needed", "attention", "Something this connection needs is missing or unconfirmed."),
    ],
    "authority_kind": [
        _v("approval", "You approved it", "neutral", "A person approved exactly this."),
        _v("standing_policy", "A standing permission", "neutral", "A permission you gave in advance covered it."),
        _v("terms_grant", "A standing allowance", "neutral", "An allowance you gave in advance for this kind of change covered it."),
    ],
    "effect": [
        _v("external_communication", "A message to a person", "neutral", "Something a customer or contact will receive."),
        _v("record_write", "A change to your records", "neutral", "A change in another system of yours."),
        _v("publication", "A public post", "neutral", "Something published on your behalf."),
        _v("booking", "A booking", "neutral", "A time reserved on a calendar."),
    ],
    "switch_void_kind": [
        _v("standing_policy", "Standing permission", "attention", "Ends: it was given for the old connection."),
        _v("terms_grant", "Standing allowance", "attention", "Ends: it was given for the old connection."),
        _v("approval", "Approved, not yet sent", "attention", "Ends: you approved it for the old connection."),
    ],
}

#: plain-language labels for the stable codes a refusal, a card or a receipt can carry (the UI falls back to the raw code)
CODES: Dict[str, Tuple[str, str]] = {
    "consent_missing": ("No consent on record", "This person has not said yes to this kind of message on this channel."),
    "consent_suppressed": ("They asked not to be contacted", "This person opted out; nothing can be sent."),
    "suppressed": ("They asked not to be contacted", "This person opted out; nothing can be sent."),
    "consent_binding_changed": ("Consent was given through another connection", "Their consent was recorded through a different connection. Say so explicitly to carry it over."),
    "binding_changed": ("Consent was given through another connection", "Their consent was recorded through a different connection. Say so explicitly to carry it over."),
    "outside_window": ("Outside the provider's reply window", "The provider only allows a free-form message shortly after the person wrote to you."),
    "template_required": ("Needs an approved template", "Outside the reply window the provider requires an approved template."),
    "quota_exceeded": ("Provider limit reached", "The provider's own sending limit is used up for now."),
    "unknown_binding": ("The connection is missing", "The connection this was meant for no longer exists."),
    "halted": ("Stopped for everything", "The stop-everything switch is on."),
    "approval_required": ("Needs your approval", "Nothing covers this message, so it waits for you."),
    "approval_expired": ("The approval ran out", "You approved it, but too long ago."),
    "approval_revoked": ("The approval was taken back", "You took your approval back before it was sent."),
    "approval_binding_changed": ("The connection changed after you approved", "Approve it again for the connection as it is now."),
    "approval_content_changed": ("The message changed after you approved", "Approve the new version."),
    "standing_no_policy": ("No standing permission", "No standing permission covers this."),
    "standing_revoked": ("The standing permission was taken back", "You took it back."),
    "standing_killed": ("Paused", "A pause or the stop-everything switch is on."),
    "standing_expired": ("The standing permission ran out", "Its end date has passed."),
    "standing_binding_changed": ("Given for another connection", "A standing permission never follows you to another connection."),
    "standing_never_automatic": ("Always needs you", "This kind of message is never sent without your approval."),
    "standing_class_not_granted": ("Not a kind this permission covers", "The permission lists which kinds of message it covers."),
    "standing_quiet_hours": ("Quiet hours", "It would go out during the hours you asked for quiet."),
    "standing_cost_unknown": ("The price is not known", "A spend limit cannot be kept for a message whose price is unknown."),
    "standing_cost_cap_exceeded": ("Costs more than one message may", "This one message costs more than the per-message limit."),
    "standing_spend_exhausted": ("Spending limit reached", "The money this permission allows is used up."),
    "standing_call_limit": ("Message limit reached", "The number of messages this permission allows is used up."),
    "standing_rate_limit": ("Too many too fast", "The per-hour limit of this permission is used."),
    "standing_mandatory_tier": ("Always needs you", "This kind of action is never done without your approval."),
    "standing_shadow": ("Watching only", "A permission that is only being watched allows nothing."),
    "outcome_unknown": ("Sent, but not confirmed", "The answer never came back. Check with the provider, or ask here."),
    "absent_at_reconcile": ("Not found at the provider", "The provider has no trace of it, so it was probably never sent."),
    "rejected": ("The provider refused it", "The provider said no."),
    "cost_unknown": ("Cost not known", "The price of this message was not stated."),
    "template_status_unverified": ("Template not checked", "Whether the provider approved the template was not checked."),
    "credential_missing": ("No credential stored", "Add the credential this connection refers to."),
    "no_connectivity_check_available": ("Cannot be checked from here", "The product has no check for this provider. Confirm it in the provider's own console."),
    "connectivity_not_checked": ("Not checked yet", "Run the check."),
    "paid_connectivity_not_authorized": ("A paid connection needs your say-so", "Switching to a metered connection needs an authorization with a spending cap."),
}


#: workflow W3 (a public post): the codes a refusal or a card can carry (docs/integrations/W3.md)
CODES.update({
    "asset_changed": ("The file is not the one you approved", "Its bytes differ from what was approved, so nothing was posted. Propose the post again with the file as it is now."),
    "ai_label_missing": ("The AI-generated label is missing", "A file a model had a part in must carry the label in the picture. Export it again with the label."),
    "ai_provenance_mismatch": ("The file says no model touched it", "It was made from a generated file, so it must be labelled as AI-generated."),
    "asset_not_for_channel": ("This file is not for that channel", "It was exported for another platform. Export it for this channel's platform first."),
    "schedule_too_close": ("Too soon to schedule", "A post must be at least 15 minutes ahead so you can still stop it in the scheduler."),
    "idempotency_key_mismatch": ("This post was already described another way", "A post's key comes from its file, channel and time; use the one the product gives."),
    "asset_unreadable": ("The file could not be read just now", "The media service did not answer. Nothing was spent; try again."),
    "asset_source_unavailable": ("The media service did not answer", "Nothing was decided. Try again."),
    "channels_unreadable": ("The scheduler did not answer", "Its channels could not be read. Nothing was decided; try again."),
    "channel_disabled": ("That channel is switched off", "Turn it on in the scheduler or choose another channel."),
    "unknown_channel": ("No such channel", "The scheduler has no channel with that id on this connection."),
    "publication_never_standing": ("A public post needs you each time", "No standing permission covers a public post."),
    "asset_already_proposed_for_this_channel": ("Posted or proposed before", "This file was already proposed for this channel."),
    "platform_ai_disclosure_not_set_by_this_product": ("Check the platform's AI-content setting", "The product does not set the platform's own AI-content toggle; check it on the draft in the scheduler."),
    "utm_not_in_text": ("The tracked link is not in the text", "The campaign values named must be on a link in the post."),
})


def code_vocabulary() -> List[Dict[str, str]]:
    return [{"code": k, "label": v[0], "help": v[1]} for k, v in sorted(CODES.items())]


#: the channel ids a screen knows how to word; a provider names the ones it serves
CHANNELS: Dict[str, Dict[str, Any]] = {
    "email": {"label": "Email", "recipient": {"kind": "email", "label": "Email address", "masked_example": "a***@example.com"}, "quiet_hours": True, "templates": False},
    "whatsapp": {"label": "WhatsApp", "recipient": {"kind": "phone", "label": "Phone number", "masked_example": "+49 *** ***12"}, "quiet_hours": True, "templates": True},
    "messenger": {"label": "Messenger", "recipient": {"kind": "handle", "label": "Account", "masked_example": "a***"}, "quiet_hours": True, "templates": False},
    "instagram": {"label": "Instagram", "recipient": {"kind": "handle", "label": "Account", "masked_example": "a***"}, "quiet_hours": True, "templates": False},
    "telegram": {"label": "Telegram", "recipient": {"kind": "handle", "label": "Account", "masked_example": "a***"}, "quiet_hours": True, "templates": False},
    "slack": {"label": "Slack", "recipient": {"kind": "handle", "label": "Account", "masked_example": "a***"}, "quiet_hours": True, "templates": False},
    "sms": {"label": "Text message", "recipient": {"kind": "phone", "label": "Phone number", "masked_example": "+49 *** ***12"}, "quiet_hours": True, "templates": False},
}

CONNECTIVITY_MODES: List[Dict[str, str]] = [        # enum order; no field says which is better, and none is a default
    {"id": "direct", "label": "Your own account", "description": "You hold the account and its credential with the provider yourself."},
    {"id": "self_hosted", "label": "A server you run", "description": "A service you operate yourself talks to the provider."},
    {"id": "managed", "label": "A managed service", "description": "A service someone else operates talks to the provider for you. It may be billed."},
]

MESSAGE_CLASS_LABELS = {
    "acknowledgement": "Confirming we got their message", "appointment_confirmation": "Confirming an appointment", "appointment_reminder": "Reminding about an appointment",
    "approved_quote_followup": "Following up a quote you already approved", "missing_info_request": "Asking for a missing detail",
    "agreed_action_reminder": "Reminding about something they agreed to do",
}
NEVER_AUTOMATIC_LABELS = {
    "custom_pricing": "A price made just for them", "discount": "A discount", "contractual_commitment": "A promise that binds you in a contract",
    "dispute": "A complaint or dispute", "sensitive_financial": "Money they owe or their bank details", "unusual_promise": "An unusual promise or guarantee",
}
SELECTOR_LABELS = {
    "existing_customers": ("People who already buy from you", "Customers on record."), "quote_recipients": ("People you sent a quote to", "Anyone who received a quote."),
    "appointment_participants": ("People with an appointment", "Anyone booked on your calendar."), "support_contacts": ("People you give support to", "Anyone with an open support case."),
    "inbound_leads": ("People who wrote to you first", "Someone who sent a verified enquiry and has not opted out."),
}


# ═══ the form-schema language, and a checker for it ══════════════════════════════════════════════════════════
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DEFAULT_MESSAGES = {
    "required": "This is needed.", "type": "This is not the right kind of value.", "min": "This must be at least {minimum}.", "max": "This must be at most {maximum}.",
    "minLength": "This is too short (at least {minLength} characters).", "maxLength": "This is too long ({maxLength} characters at most).",
    "pattern": "This is not in the expected form.", "format": "This is not in the expected form.", "enum": "Choose one of the listed values.",
    "minItems": "Add at least {minItems}.", "maxItems": "No more than {maxItems} are allowed.", "unique": "Each one must be different.", "unknown_field": "This is not something that can be set here.",
}


def _msg(schema: Mapping[str, Any], code: str) -> str:
    text = (schema.get("messages") or {}).get(code) or _DEFAULT_MESSAGES.get(code, "This is not valid.")
    try:
        return text.format(**{k: v for k, v in schema.items() if isinstance(v, (str, int, float))})
    except (KeyError, IndexError, ValueError):
        return text


def _zone_ok(name: Any) -> bool:
    try:
        from zoneinfo import ZoneInfo   # noqa: PLC0415
        ZoneInfo(str(name))
        return True
    except Exception:  # noqa: BLE001
        return False


def check(schema: Mapping[str, Any], value: Any, path: str = "") -> List[Dict[str, str]]:
    """Validate ``value`` against an ``aos.ui-schema/v1`` node. Returns ``[{path, code, message}]`` (empty: valid). A path is a JSON Pointer.
    It is the check a UI runs before it submits; the declaring capability's own validator remains the authority at save."""
    errs: List[Dict[str, str]] = []

    def bad(code: str, node: Mapping[str, Any], at: str) -> None:
        errs.append(field_error(at or "/", code, _msg(node, code)))

    def walk(node: Mapping[str, Any], v: Any, at: str) -> None:
        t = node.get("type", "string")
        if "enum" in node and t != "string_list":
            allowed = [e["value"] if isinstance(e, dict) else e for e in node["enum"]]
            if v not in allowed:
                return bad("enum", node, at)
        if t == "string":
            if not isinstance(v, str):
                return bad("type", node, at)
            if len(v) < int(node.get("minLength", 0)) or (not v.strip() and node.get("minLength", 0)):
                return bad("minLength", node, at)
            if "maxLength" in node and len(v) > int(node["maxLength"]):
                return bad("maxLength", node, at)
            if "pattern" in node and not re.fullmatch(node["pattern"], v):
                return bad("pattern", node, at)
            fmt = node.get("format")
            if fmt == "hhmm" and not _HHMM.match(v):
                return bad("format", node, at)
            if fmt == "timezone" and not (_zone_ok(v) or v in (node.get("allow") or ())):
                return bad("format", node, at)
            if fmt == "currency" and not re.fullmatch(r"[A-Z]{3}", v):
                return bad("format", node, at)
            if fmt == "iso_datetime" and not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:\d\d)", v):
                return bad("format", node, at)
        elif t in ("integer", "number"):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or (t == "integer" and isinstance(v, float) and not v.is_integer()):
                return bad("type", node, at)
            if "minimum" in node and v < node["minimum"]:
                return bad("min", node, at)
            if "maximum" in node and v > node["maximum"]:
                return bad("max", node, at)
        elif t == "boolean":
            if not isinstance(v, bool):
                return bad("type", node, at)
        elif t == "scalar_or_list":
            if not (isinstance(v, (str, int, float, bool)) or (isinstance(v, list) and all(isinstance(x, (str, int, float, bool)) for x in v))):
                return bad("type", node, at)
        elif t == "string_list":
            if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
                return bad("type", node, at)
            if "minItems" in node and len(v) < node["minItems"]:
                return bad("minItems", node, at)
            if "maxItems" in node and len(v) > node["maxItems"]:
                return bad("maxItems", node, at)
            if len(set(v)) != len(v):
                return bad("unique", node, at)
        elif t == "array":
            if not isinstance(v, list):
                return bad("type", node, at)
            if "minItems" in node and len(v) < node["minItems"]:
                return bad("minItems", node, at)
            if "maxItems" in node and len(v) > node["maxItems"]:
                return bad("maxItems", node, at)
            for i, x in enumerate(v):
                walk(node.get("items") or {}, x, f"{at}/{i}")
            if node.get("uniqueBy"):
                keys = [x.get(node["uniqueBy"]) if isinstance(x, dict) else x for x in v]
                if len(set(map(str, keys))) != len(keys):
                    bad("unique", node, at)
        elif t == "tuple":
            items = node.get("items") or []
            if not isinstance(v, list) or len(v) != len(items):
                return bad("type", node, at)
            for i, (sub, x) in enumerate(zip(items, v)):
                walk(sub, x, f"{at}/{i}")
            if node.get("ordered") and len(v) == 2 and isinstance(v[0], str) and isinstance(v[1], str) and not v[0] < v[1]:
                bad("order", node, at)
        elif t == "object":
            if not isinstance(v, dict):
                return bad("type", node, at)
            props = node.get("properties") or {}
            if "keys" in node:                                  # a map keyed by an enum (days of the week)
                allowed = [e["value"] if isinstance(e, dict) else e for e in node["keys"]["enum"]]
                if not v and node.get("minItems"):
                    return bad("minItems", node, at)
                for k, x in v.items():
                    if k not in allowed:
                        errs.append(field_error(f"{at}/{k}", "enum", _msg(node["keys"], "enum")))
                    else:
                        walk(node["values"], x, f"{at}/{k}")
                return
            req = node.get("required") or []
            for name in req:
                if name not in v or v[name] in (None, ""):
                    errs.append(field_error(f"{at}/{name}", "required", _msg(props.get(name, {}), "required")))
            for name, x in v.items():
                if name not in props:
                    errs.append(field_error(f"{at}/{name}", "unknown_field", _DEFAULT_MESSAGES["unknown_field"]))
                elif x is not None and not (x == "" and name not in req):
                    walk(props[name], x, f"{at}/{name}")

    walk(schema, value, path)
    return errs


def S(type: str, title: str = "", help: str = "", **kw: Any) -> Dict[str, Any]:
    """A schema node. Keyword arguments are the schema keywords (docs/integrations/UI_CONTRACTS.md section 3.1); ``None`` values are dropped."""
    out: Dict[str, Any] = {"type": type}
    if title:
        out["title"] = title
    if help:
        out["help"] = help
    out.update({k: v for k, v in kw.items() if v is not None})
    return out


def obj(properties: Mapping[str, Any], required: Tuple[str, ...] = (), **kw: Any) -> Dict[str, Any]:
    return S("object", properties=dict(properties), required=list(required), additionalProperties=False, **kw)


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_LABELS = dict(zip(DAYS, ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")))
OPS = (">=", ">", "<=", "<", "==", "!=", "in", "contains")
OP_LABELS = {">=": "is at least", ">": "is more than", "<=": "is at most", "<": "is less than", "==": "is exactly", "!=": "is anything but", "in": "is one of", "contains": "contains"}
_IDENT = r"[a-z][a-z0-9_-]{0,39}"
_FIELD = r"[a-z][a-z0-9_.]{0,39}"


def _condition() -> Dict[str, Any]:
    return obj({
        "field": S("string", "Which answer to look at", "The name of the field on the lead or case, such as budget or postcode.", pattern=_FIELD, maxLength=40,
                   placeholder="budget", messages={"pattern": "Use lowercase letters, digits, dots or underscores, starting with a letter.", "required": "Say which field to look at."}),
        "op": S("string", "Compared how", "", enum=[{"value": o, "label": OP_LABELS[o]} for o in OPS], messages={"required": "Choose how to compare."}),
        "value": S("scalar_or_list", "Compared with", "A number, a word, true or false. For 'is one of', separate the options with commas.", **{"x-parse": "typed_text"},
                   placeholder="5000", messages={"required": "Say what to compare with."}),
    }, ("field", "op", "value"), title="The test", layout={"inline": ["field", "op", "value"]})


def _context_value_schemas() -> Dict[str, Dict[str, Any]]:
    hhmm = lambda title: S("string", title, format="hhmm", placeholder="09:00", messages={"format": "Use a time such as 09:00.", "required": "Give a time."})  # noqa: E731
    return {
        "business.hours": obj({
            "timezone": S("string", "Time zone", "For example Europe/Berlin or America/New_York.", format="timezone", placeholder="Europe/Berlin",
                          messages={"format": "That is not a time zone name (try Europe/Berlin).", "required": "Give your time zone."}),
            "days": S("object", "Days and hours", "Add each day you are open, with its hours. A day can have up to four stretches.", minItems=1,
                      keys={"enum": [{"value": d, "label": DAY_LABELS[d]} for d in DAYS]},
                      values=S("array", "", minItems=1, maxItems=4, itemLabel="{0} to {1}",
                               items=S("tuple", "Open from", ordered=True, labels=["Opens", "Closes"], items=[hhmm("Opens"), hhmm("Closes")],
                                       messages={"order": "Opening must be before closing, on the same day.", "type": "Give an opening and a closing time."}),
                               messages={"minItems": "Give at least one stretch of hours.", "maxItems": "A day can have up to four stretches."}),
                      messages={"minItems": "Add the days you are open.", "enum": "Days are Monday to Sunday."}),
        }, ("timezone", "days"), title="When your business works"),
        "comms.quiet_hours": obj({
            "start": hhmm("Quiet from"), "end": hhmm("Quiet until"),
            "timezone": S("string", "Time zone", "A zone such as Europe/Berlin, or 'recipient' to use each person's own.", format="timezone", allow=["recipient"], placeholder="Europe/Berlin",
                          messages={"format": "Name a time zone (Europe/Berlin) or write recipient.", "required": "Give a time zone, or write recipient."}),
        }, ("start", "end", "timezone"), title="When not to send", layout={"inline": ["start", "end"]}),
        "comms.max_per_week": S("integer", "Most messages per person per week", "", minimum=0, maximum=100, unit="per week", default=3,
                                messages={"min": "Zero or more.", "max": "At most 100 a week."}),
        "approve.over": S("number", "Ask me above this amount", "Anything involving more than this waits for you.", minimum=0, unit="in your currency",
                          messages={"min": "Zero or more."}),
        "comms.channel_order": S("string_list", "Channels, first choice first", "The first one the person has agreed to and the provider allows is used.",
                                 suggestions=list(CHANNELS), placeholder="email", messages={"type": "List channel names such as email."}),
        "comms.objective": S("string", "What the messages are for", "Shown beside a proposal as the reason. It never decides anything.", maxLength=300, multiline=True),
        "comms.tone": S("string", "Tone", "A few words, such as warm and brief.", minLength=1, maxLength=60, messages={"maxLength": "A few words (60 characters at most).", "minLength": "Say a few words."}),
        "comms.language": S("string", "Language", "A code such as en, de or pt-BR.", pattern=r"[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2}", format="locale", placeholder="en",
                            messages={"pattern": "Use a language code such as en, de or pt-BR."}),
        "scheduling.slot_minutes": S("integer", "Length of an appointment", "", minimum=5, maximum=480, unit="minutes", default=30,
                                     messages={"min": "At least 5 minutes.", "max": "At most 8 hours (480 minutes)."}),
        "scheduling.buffer": S("integer", "Free time around each booking", "", minimum=0, maximum=240, unit="minutes", default=0,
                               messages={"min": "Zero or more.", "max": "At most 4 hours (240 minutes)."}),
        "qualify.criteria": obj({
            "id": S("string", "Short name", "Lowercase letters, digits, - or _. It is how the result refers to this criterion.", pattern=_IDENT, maxLength=40, placeholder="budget",
                    messages={"pattern": "Use lowercase letters, digits, - or _, starting with a letter.", "required": "Give it a short name."}),
            "label": S("string", "What to call it", "Shown to you when a lead is scored.", maxLength=80, placeholder="Budget of at least 5,000",
                       messages={"maxLength": "80 characters at most."}),
            "when": _condition(),
            "weight": S("integer", "How much it counts", "1 counts a little, 100 counts a lot.", minimum=1, maximum=100, default=1,
                        messages={"min": "A weight is from 1 to 100.", "max": "A weight is from 1 to 100.", "required": "Give it a weight from 1 to 100."}),
            "required": S("boolean", "Must be met", "A lead that does not meet a required criterion is not a good lead, whatever its score.", default=False),
        }, ("id", "when", "weight"), title="One criterion for a good lead"),
        "escalate.rules": obj({
            "id": S("string", "Short name", "Lowercase letters, digits, - or _.", pattern=_IDENT, maxLength=40, placeholder="refund-request",
                    messages={"pattern": "Use lowercase letters, digits, - or _, starting with a letter.", "required": "Give it a short name."}),
            "when": _condition(),
            "then": obj({
                "owner": S("string", "Hand it to", "A person or team.", minLength=1, maxLength=60, placeholder="Sam", messages={"required": "Say who.", "maxLength": "60 characters at most."}),
                "channel": S("string", "On", "Where to reach them.", minLength=1, maxLength=60, placeholder="email", messages={"required": "Say where.", "maxLength": "60 characters at most."}),
            }, ("owner", "channel"), title="Who gets it", layout={"inline": ["owner", "channel"]}),
        }, ("id", "when", "then"), title="One hand-off rule"),
        "comms.sent_last_7d": S("number", "Messages sent to this person in the last 7 days"),
        "proposal.amount": S("number", "The amount on the record"),
        "customer.timezone": S("string", "The person's time zone"),
    }


_EXAMPLES: Dict[str, Any] = {
    "business.hours": {"timezone": "Europe/Berlin", "days": {"mon": [["09:00", "17:00"]], "tue": [["09:00", "17:00"]]}},
    "comms.quiet_hours": {"start": "21:00", "end": "08:00", "timezone": "Europe/Berlin"},
    "comms.max_per_week": 3, "approve.over": 500, "comms.channel_order": ["email", "whatsapp"], "comms.objective": "Book a short call with new leads.",
    "comms.tone": "warm and brief", "comms.language": "en", "scheduling.slot_minutes": 30, "scheduling.buffer": 10,
    "qualify.criteria": {"id": "budget", "label": "Budget", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True},
    "escalate.rules": {"id": "refund", "when": {"field": "topic", "op": "==", "value": "refund"}, "then": {"owner": "Sam", "channel": "email"}},
}
_SUMMARIES: Dict[str, str] = {
    "qualify.criteria": "{label}: {when.field} {when.op} {when.value} (counts {weight})",
    "escalate.rules": "When {when.field} {when.op} {when.value}: {then.owner} on {then.channel}",
    "comms.quiet_hours": "Quiet {start} to {end} ({timezone})",
}
_MULTIPLE = {"qualify.criteria", "escalate.rules"}
_FACTS = {"comms.sent_last_7d", "proposal.amount", "customer.timezone"}


def context_schemas(declared: Mapping[str, Any], capabilities_of: Mapping[str, List[str]]) -> List[Dict[str, Any]]:
    """The form for every declared context key. ``declared`` is ``context_keys.declared_keys()`` (key -> ``ContextKey``); a key with no schema of its
    own here is omitted (the UI's generic editor handles it)."""
    values = _context_value_schemas()
    out = []
    for key, k in declared.items():
        if key not in values:
            continue
        out.append({"key": key, "title": values[key].get("title") or getattr(k, "summary", key), "kind": getattr(k, "kind", ""), "role": getattr(k, "role", ""),
                    "capabilities": list(capabilities_of.get(key, [])), "multiple": key in _MULTIPLE, "editable": key not in _FACTS,
                    "help": getattr(k, "summary", ""), "effect": getattr(k, "effect", ""), "value": values[key],
                    "example": _EXAMPLES.get(key), "summary": _SUMMARIES.get(key, ""),
                    "scopes": list(getattr(k, "scopes", ("global",)))})
    return out


# ═══ forms the hub builds for the data it knows ══════════════════════════════════════════════════════════════
def policy_form(*, binding: Mapping[str, Any], channels: List[str], operations: List[str], currency: str, default_days: int = 30, op_labels: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """The form for a standing policy on one connection. Choices come from what the connection's provider can do and what the product allows to run unattended."""
    from .standing_authorization import NEVER_AUTOMATIC, RECIPIENT_SELECTORS, ROUTINE_CLASSES   # noqa: PLC0415
    return obj({
        "binding_id": S("string", "Connection", "", readOnly=True, default=binding.get("binding_id")),
        "channel": S("string", "Channel", "", enum=[{"value": c, "label": CHANNELS.get(c, {}).get("label", c)} for c in channels], messages={"required": "Choose a channel."}),
        "recipient_selector": S("string", "Who it may write to", "", enum=[{"value": s, "label": SELECTOR_LABELS.get(s, (s, ""))[0], "help": SELECTOR_LABELS.get(s, (s, ""))[1]}
                                                                         for s in RECIPIENT_SELECTORS], messages={"required": "Choose who it may write to."}),
        "message_classes": S("array", "What kinds of message", "Only routine kinds can run on their own. The kinds listed under 'always needs you' are never allowed here.",
                             minItems=1, uniqueBy=None, items=S("string", "", enum=[{"value": c, "label": MESSAGE_CLASS_LABELS.get(c, c), "help": ROUTINE_CLASSES[c].description}
                                                                                    for c in sorted(ROUTINE_CLASSES)]),
                             messages={"minItems": "Choose at least one kind of message."}, alwaysNeedsYou=[{"id": c, "label": NEVER_AUTOMATIC_LABELS.get(c, c)} for c in NEVER_AUTOMATIC]),
        "operations": S("array", "What it may do", "", minItems=1, items=S("string", "", enum=[{"value": o, "label": (op_labels or {}).get(o, o)} for o in operations]),
                        messages={"minItems": "Choose at least one."}),
        "max_calls": S("integer", "Most messages in total", "A permission always has a total. When it is used up, it stops.", minimum=1, maximum=1_000_000, unit="messages",
                       messages={"min": "At least 1.", "required": "Give a total."}),
        "spend_limit_minor": S("integer", "Most it may spend in total", "0 means free sends only.", minimum=0, unit={"currency_from": "currency"},
                               default=0, messages={"min": "Zero or more."}),
        "per_action_cap_minor": S("integer", "Most one message may cost", "Leave empty to use the total.", minimum=0, unit={"currency_from": "currency"}),
        "currency": S("string", "Currency", "", format="currency", default=currency, pattern="[A-Z]{3}", messages={"pattern": "A three-letter code such as USD."}),
        "rate_calls": S("integer", "At most this many per window", "Optional.", minimum=1),
        "rate_window_s": S("integer", "Window, in seconds", "", minimum=1, default=3600),
        "quiet_hours": _context_value_schemas()["comms.quiet_hours"] | {"title": "Quiet hours (optional)", "optional": True},
        "expires_at": S("string", "Ends on", f"A permission always ends. The suggestion is {default_days} days from now.", format="iso_datetime",
                        messages={"format": "Use a date and time such as 2026-12-31T00:00:00+00:00.", "required": "Give an end date: a permission never lasts forever."}),
        "mode": S("string", "Start as", "", enum=[{"value": "enforce", "label": "On", "help": "It starts allowing what it covers."},
                                                  {"value": "shadow", "label": "Watching only", "help": "It records what it would allow and allows nothing."}], default="enforce"),
        "note": S("string", "A note for yourself", "", maxLength=200),
    }, ("binding_id", "channel", "recipient_selector", "message_classes", "operations", "max_calls", "currency", "expires_at"), title="Let Sidekick send these on its own")


def grant_form(*, binding: Mapping[str, Any], operations: List[str], currency: str, op_labels: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    return obj({
        "binding_id": S("string", "Connection", "", readOnly=True, default=binding.get("binding_id")),
        "operations": S("array", "What it may change", "", minItems=1, items=S("string", "", enum=[{"value": o, "label": (op_labels or {}).get(o, o)} for o in operations]), messages={"minItems": "Choose at least one."}),
        "max_calls": S("integer", "Most changes in total", "", minimum=1, maximum=1_000_000, unit="changes", messages={"min": "At least 1.", "required": "Give a total."}),
        "spend_limit_minor": S("integer", "Most it may spend in total", "", minimum=0, default=0, unit={"currency_from": "currency"}),
        "currency": S("string", "Currency", "", format="currency", default=currency, pattern="[A-Z]{3}"),
        "expires_at": S("string", "Ends on", "An allowance always ends.", format="iso_datetime", messages={"required": "Give an end date.", "format": "Use a date and time such as 2026-12-31T00:00:00+00:00."}),
    }, ("binding_id", "operations", "max_calls", "currency", "expires_at"), title="Let Sidekick make these changes on its own")


def binding_form(*, providers: List[Dict[str, Any]], existing: Optional[Mapping[str, Any]] = None, credential_write: bool = False) -> Dict[str, Any]:
    ro = bool(existing)
    return obj({
        "binding_id": S("string", "Name of this connection", "Letters, digits, - and _.", pattern=r"[A-Za-z][A-Za-z0-9_-]{0,63}", readOnly=ro, messages={"pattern": "Letters, digits, - and _, starting with a letter."}),
        "provider": S("string", "Service", "", readOnly=ro, enum=[{"value": p["id"], "label": p["label"]} for p in providers], messages={"required": "Choose the service."}),
        "mode": S("string", "How it is connected", "None of these is better; choose what you actually use.", readOnly=ro,
                  enum=[{"value": m["id"], "label": m["label"], "help": m["description"]} for m in CONNECTIVITY_MODES], messages={"required": "Choose how it is connected."}),
        "environment": S("string", "Which account", "", readOnly=ro, enum=[{"value": "sandbox", "label": "A test account", "help": "Nothing real is affected."},
                                                                          {"value": "production", "label": "Your real account", "help": "Real customers, real effects."}],
                         messages={"required": "Say whether this is a test or your real account."}),
        "holder_kind": S("string", "Whose account it is", "", enum=[{"value": "customer", "label": "Yours"}, {"value": "operator", "label": "An operator you use"},
                                                                    {"value": "managed_service", "label": "A managed service"}], default="customer"),
        "holder_id": S("string", "Account holder", "", maxLength=100, default="owner"),
        "base_url": S("string", "Address of the service", "Only for a server you run or a managed service.", pattern=r"(https?://[^\s]+)?", maxLength=300,
                      messages={"pattern": "Start with http:// or https://."}),
        "credential_ref": S("string", "Name of the stored credential", "The credential itself is entered separately and never shown again.", maxLength=200,
                            messages={"required": "Give the credential a name."}),
        "cost_model_ref": S("string", "Billing terms (if someone meters this connection)", "Leave empty when nobody bills for the connection itself.", maxLength=200),
    }, ("provider", "mode", "environment", "credential_ref"), title="A connection", credentialWrite=credential_write)


def paid_authorization_form(currency: str = "USD") -> Dict[str, Any]:
    return obj({
        "cost_cap_minor": S("integer", "Most this may cost in total", "A hard limit: when it is used up, the connection is no longer allowed.", minimum=0, unit={"currency_from": "currency"},
                            messages={"required": "Give a limit.", "min": "Zero or more."}),
        "currency": S("string", "Currency", "", format="currency", default=currency, pattern="[A-Z]{3}"),
        "expires_at": S("string", "Ends on", "", format="iso_datetime", messages={"required": "Give an end date.", "format": "Use a date and time such as 2026-12-31T00:00:00+00:00."}),
    }, ("cost_cap_minor", "currency", "expires_at"), title="Allow a paid connection")
