"""Drafting a reply to a customer's message (workflow W2): deterministic templates by default; a model only through the person's own model-egress authorization.

* **Deterministic (the default).** A small set of template classes, each tied to a routine message class a standing policy may cover (``acknowledgement``,
  ``missing_info_request``, ``appointment_confirmation``). The words come from the templates and the person's own context: ``comms.language`` picks the template language, ``comms.tone`` the greeting,
  the ``terms.*`` glossary the nouns. Every draft carries the entries it applied (``provenance``). No model is consulted.
* **A model, only if the person allowed it.** ``ModelDrafter`` asks ``agentic_os.model_egress.ModelEgress.decide`` whether an endpoint is authorized to receive the categories
  this call would send (the customer's message is ``app_state``, the person's entries ``context``). No authorization: no call, the deterministic draft is used and the reason is
  recorded. With one: the model's text is labelled ``model_interpretation`` (a model's reading, not verified), is never a routine class (so no standing policy can cover it: a person
  approves exactly that text), and is refused for a channel the product does not automate (WhatsApp in production).
* A draft is text for a PRIVATE note first. It never reaches the customer from here.

A message whose draft still holds a ``[[placeholder]]`` (an appointment slot the calendar workflow has not supplied) cannot be sent: the boundary refuses it (``placeholder_unresolved``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .proposals import provenance

KIND_ACK, KIND_MISSING, KIND_APPT, KIND_MODEL = "acknowledgement", "missing_info_request", "appointment_confirmation", "model_reply"
PURPOSE = {KIND_ACK: "support", KIND_MISSING: "support", KIND_APPT: "appointment", KIND_MODEL: "support"}
PLACEHOLDER = re.compile(r"\[\[[^\]]{1,40}\]\]")
UNSUBSCRIBE_RE = re.compile(r"\bunsubscribe\b|reply\s+stop\b|antworten\s+sie\s+mit\s+stop|\babmelden\b", re.I)
UNSUBSCRIBE_LINE = {"en": "To stop receiving these messages, reply STOP.", "de": "Wenn Sie diese Nachrichten nicht mehr erhalten möchten, antworten Sie mit STOP."}

TEMPLATES: Dict[str, Dict[str, str]] = {
    "en": {
        KIND_ACK: "{greet}, thank you for your message. We have received it and will get back to you as soon as we can.",
        KIND_MISSING: "{greet}, thank you for your message. To help you with your {order}, could you send us {ask}?",
        KIND_APPT: "{greet}, thank you for asking about an {appointment}. We would like to confirm [[slot]] for you. A person will check it and confirm.",
    },
    "de": {
        KIND_ACK: "{greet}, vielen Dank für Ihre Nachricht. Wir haben sie erhalten und melden uns so bald wie möglich.",
        KIND_MISSING: "{greet}, vielen Dank für Ihre Nachricht. Damit wir Ihnen mit Ihrer {order} helfen können, senden Sie uns bitte {ask}.",
        KIND_APPT: "{greet}, vielen Dank für Ihre Anfrage zu einem {appointment}. Wir möchten [[slot]] für Sie bestätigen. Eine Person prüft das und bestätigt es.",
    },
}
GREETINGS = {("en", False): "Hello {name}", ("en", True): "Dear {name}", ("de", False): "Hallo {name}", ("de", True): "Sehr geehrte Damen und Herren, liebe/r {name}"}
NOUNS = {"en": {"order": "order", "appointment": "appointment"}, "de": {"order": "Bestellung", "appointment": "Termin"}}
_FORMAL = re.compile(r"formal|polite|respectful|förmlich|höflich", re.I)
_APPT = re.compile(r"\b(appointment|book(ing)?|schedule|reschedul\w*|termin|buchen)\b", re.I)


@dataclass(frozen=True)
class InfoRequest:
    """A person's rule for what to ask for: when the message mentions ``topic_words`` and none of ``present_pattern`` is in it, ask for ``ask``."""
    id: str
    topic_words: Tuple[str, ...]
    present_pattern: str
    ask: str
    noun: str = "order"


@dataclass
class Draft:
    kind: str                                  # acknowledgement | missing_info_request | appointment_confirmation | model_reply
    text: str
    message_class: str                         # the routine class a standing policy may cover; "" for a model's text
    purpose: str
    language: str
    provenance_class: str = "deterministic"    # deterministic | model_interpretation
    placeholders: Tuple[str, ...] = ()
    notes: List[str] = field(default_factory=list)
    context: Dict[str, Any] = field(default_factory=dict)

    @property
    def sendable_as_written(self) -> bool:
        return not self.placeholders

    def label(self) -> str:
        if self.provenance_class == "model_interpretation":
            return "A model's reading of the message and your entries. Not verified: you approve exactly this text before anything is sent."
        return "Written from a fixed template and your own entries. No model was used."


def classify(text: str, info_requests: Tuple[InfoRequest, ...] = ()) -> Tuple[str, Optional[InfoRequest]]:
    """The kind of draft for a customer's message, by fixed rules (never a model): the person's own info-request rules first, then scheduling words, else an acknowledgement."""
    low = (text or "").lower()
    for r in info_requests:
        if any(w.lower() in low for w in r.topic_words) and not re.search(r.present_pattern, text or ""):
            return KIND_MISSING, r
    if _APPT.search(text or ""):
        return KIND_APPT, None
    return KIND_ACK, None


def _language(res: Any) -> Tuple[str, Optional[str]]:
    want = str((getattr(res, "values", {}) or {}).get("comms.language") or "en")
    base = want.split("-")[0].lower()
    return (base, None) if base in TEMPLATES else ("en", f"language_fallback: {want} has no template, English was used")


def draft_reply(res: Any, *, name: str, text: str, info_requests: Tuple[InfoRequest, ...] = (), channel: str = "", purpose_override: str = "") -> Draft:
    """The deterministic draft for a message. ``res`` is the person's context resolution for ``operations.support_escalation`` (values, terms, applied entries)."""
    kind, rule = classify(text, info_requests)
    lang, fallback = _language(res)
    values = dict(getattr(res, "values", {}) or {})
    terms = dict(getattr(res, "terms", {}) or {})
    formal = bool(_FORMAL.search(str(values.get("comms.tone") or "")))
    first = (name or "").strip().split(" ")[0] or ("there" if lang == "en" else "dort")
    greet = GREETINGS[(lang, formal)].format(name=first)
    nouns = {k: terms.get(k, v) for k, v in NOUNS[lang].items()}
    if rule is not None:
        nouns["order"] = terms.get(rule.noun, nouns.get(rule.noun, nouns["order"]))
    body = TEMPLATES[lang][kind].format(greet=greet, ask=(rule.ask if rule else ""), **nouns)
    notes = [fallback] if fallback else []
    prov = provenance(res, facts={}, used=("comms.tone", "comms.language"))
    return Draft(kind=kind, text=body, message_class=kind, purpose=purpose_override or PURPOSE[kind], language=lang,
                 placeholders=tuple(PLACEHOLDER.findall(body)), notes=notes,
                 context={"tone": values.get("comms.tone"), "language": values.get("comms.language"), "terms": terms, "info_request": rule.id if rule else None, "provenance": prov})


# ═══ a model, only through the person's own authorization ═══════════════════════════════════════════════
class ModelDrafter:
    """``ModelDrafter(egress)``: ``draft(...)`` returns ``(Draft | None, why)``. ``egress`` is a ``agentic_os.model_egress.ModelEgress`` (or anything with ``decide`` and ``chat_model``)."""

    SYSTEM = ("You draft a reply to a customer for a small business. Write only the reply text, short, polite, in the customer's language. Do not promise prices, discounts, "
              "refunds, deadlines or guarantees. If you cannot answer from the information given, say a person will follow up.")

    def __init__(self, egress: Any, *, categories: Tuple[str, ...] = ("app_state", "context")) -> None:
        self.egress, self.categories = egress, categories

    def draft(self, res: Any, *, name: str, text: str, channel: str, language_hint: str = "") -> Tuple[Optional[Draft], str]:
        decision = self.egress.decide(self.categories)
        if not decision.permitted:
            return None, f"model_not_authorized: {decision.reason}"
        values = dict(getattr(res, "values", {}) or {})
        user = f"Customer ({channel}): {text[:1500]}\nTone: {values.get('comms.tone') or 'friendly and clear'}\nLanguage: {values.get('comms.language') or language_hint or 'same as the customer'}"
        try:
            out = self.egress.chat_model(decision, parts={"app_state": 1, "context": 1}).complete(self.SYSTEM, user)
        except Exception as e:  # noqa: BLE001 - one attempt, one endpoint; a failure is a reason, not a fallback to another provider
            return None, f"model_failed: {type(e).__name__}"
        out = (out or "").strip()
        if not out:
            return None, "model_no_reply"
        return Draft(kind=KIND_MODEL, text=out[:3500], message_class="", purpose=PURPOSE[KIND_MODEL], language=str(values.get("comms.language") or language_hint or ""),
                     provenance_class="model_interpretation", placeholders=tuple(PLACEHOLDER.findall(out)),
                     context={"endpoint": decision.authorization.id if decision.authorization else "", "provenance": provenance(res, facts={}, used=("comms.tone", "comms.language"))}), "ok"
