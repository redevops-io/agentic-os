"""A person's confirmation of a model-proposed contract figure (owner decision D-A7: "allow, after a person confirms").

A model may propose that a sentence of a later document changes a contract figure. Context Runtime verifies the proposal
deterministically and, until a named person confirms it, keeps the figure withheld and lists the proposal as a labelled candidate
(``unresolved`` / ``proposed_only``). This module gives the installed app's routes (agentic_os/projects/facts_api.py) two things:

* :func:`candidate_card`: what the person is shown before deciding, built from the one fact mapping
  (``facts_render.fact_record``) and the document text read under the reader's leases: the sentence exactly as the file has it
  (re-grounded against the evidence span), the document, the slot, the proposed value, the model, the verifier, and the results of the
  date, condition, conflict and completeness checks exactly as Context Runtime returned them. :func:`card_digest` binds a decision to
  that card, as an approval binds to what was shown.
* :class:`ConfirmationBackend`: the port through which a decision is recorded with the person's identity and the server's time, and
  through which earlier decisions and their current state are read back.

Nothing here decides whether a relationship is active, whether a confirmation still holds, or which value is in force. Context Runtime
does, in one place, for every consumer (owner directive 2026-12-06: centralized activation; a confirmation is void when a document of
the family or the verifier changes; it never bypasses the effective-date, condition, conflict or authorization checks).

The record a backend returns follows runtime-contracts PR #55 ``HumanConfirmation`` (person, at in UTC, binding = sha256 hex of what was
shown, verifier_version, documents) plus the decision and its current state.

TODO(P5): the backend is Context Runtime's person-confirmation API, which P5 is adding (context-runtime PR #117 and its follow-up).
Its shape is not final. Until it exists, :func:`default_backend` returns None, the routes say confirmation is not available, and the screen
offers no control. The switch is :func:`default_backend` (and the record fields listed in :data:`RECORD_FIELDS`).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, Sequence

from .facts import span_of

CARD_SCHEMA = "aos.fact-candidate-card/v1"
QUOTE_MAX = 1200
DECISIONS = ("confirm", "reject")
#: what a record read back from the backend carries; the screen shows exactly these (TODO(P5): align with Context Runtime's record)
RECORD_FIELDS = ("slot_ref", "candidate_ref", "decision", "person", "at", "state", "reason", "value", "file", "binding", "verifier_version",
                 "documents")
#: states of a recorded decision, as the backend reports them (the app never computes one)
RECORD_STATES = ("active", "invalidated")


class ConfirmationRefused(Exception):
    """The request cannot be served; ``code`` is stable, ``words`` is what the person is told, ``status`` the HTTP status."""

    def __init__(self, code: str, words: str, status: int = 409) -> None:
        super().__init__(words)
        self.code, self.words, self.status = code, words, status


@dataclass(frozen=True)
class Decision:
    """One decision as the app hands it to the backend. ``person`` and ``at`` come from the validated session and the server's clock,
    never from the request body. ``card`` is exactly what the person was shown (its digest is ``digest``)."""

    person: str
    at: str
    decision: str
    slot_ref: str
    candidate_ref: str
    digest: str
    card: Dict[str, Any]


class ConfirmationBackend(Protocol):
    def decide(self, decision: Decision) -> Dict[str, Any]:
        """Record the decision and return the record (fields :data:`RECORD_FIELDS`). Raise :class:`ConfirmationRefused` to refuse."""

    def records(self, slot_refs: Sequence[str]) -> List[Dict[str, Any]]:
        """Every recorded decision about these slots, newest first, each with the state the backend gives it now."""


def default_backend() -> Optional[ConfirmationBackend]:
    """The backend this build has. TODO(P5): Context Runtime's person-confirmation API; none is released yet, so None."""
    return None


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def card_digest(card: Dict[str, Any]) -> str:
    body = {k: v for k, v in card.items() if k not in ("digest", "can_decide", "why_not")}
    return hashlib.sha256(_canonical(body)).hexdigest()       # runtime-contracts (PR #55) HumanConfirmation.binding: sha256 hex


def _sentence(texts: Dict[Any, str], ev: Dict[str, Any]) -> str:
    """The text of the candidate's span exactly as the indexed document has it, or "" when it no longer re-grounds."""
    from runtime_contracts.graph import EvidenceSpan
    span = ev.get("span") or {}
    sp = span_of(str(span.get("locator") or ""))
    if sp is None:
        return ""
    path, a, b = sp
    text = texts.get((ev.get("registration", ""), path))
    if not text or not (0 <= a < b <= len(text)):
        return ""
    quote = text[a:b]
    try:
        ok = EvidenceSpan(span["locator"], span["quote_hash"]).matches(quote)
    except Exception:                                           # noqa: BLE001 - a malformed span never re-grounds
        ok = False
    return quote[:QUOTE_MAX] if ok else ""


def candidate_card(record: Dict[str, Any], candidate_ref: str, texts: Dict[Any, str], snapshot_id: str,
                   source_names: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """The card a person reviews before confirming or rejecting ``candidate_ref`` of the fact ``record`` (``facts_render.fact_record``).

    Refused unless the fact is withheld waiting for a person (its confirmation state is ``awaiting_confirmation``) and the candidate is
    one of the model proposals it lists, and unless its sentence still re-grounds in the document as indexed."""
    conf = record.get("confirmation") or {}
    if conf.get("state") != "awaiting_confirmation" or record.get("may_present_value_as_current"):
        raise ConfirmationRefused("not_awaiting_confirmation", "This figure is not waiting for a person to confirm a model's proposal.")
    ev = next((p for p in conf.get("proposed") or [] if p.get("ref") == candidate_ref), None)
    if ev is None:
        raise ConfirmationRefused("not_a_candidate", "This is not a model's proposal for this figure.")
    sentence = _sentence(texts, ev)
    if not sentence:
        raise ConfirmationRefused("not_grounded", "The sentence of this proposal could not be found exactly as it was read; ask again.")
    names = source_names or {}
    card = {
        "schema": CARD_SCHEMA,
        "slot": record.get("slot", ""), "slot_ref": record.get("slot_ref", ""), "as_of": record.get("as_of", ""),
        "candidate_ref": candidate_ref, "value": ev.get("value"), "file": ev.get("file", ""),
        "source": names.get(ev.get("registration", ""), ""), "sentence": sentence, "effective_from": ev.get("effective_from", ""),
        "model": dict(ev.get("extractor") or {}), "verification": ev.get("verification", ""),
        # TODO(P5): runtime-contracts v0.3.19 carries no verifier identity on an evidence item; Context Runtime's confirmation API will
        "verifier": {"name": "Context Runtime deterministic verifier", "version": ""},
        # the checks exactly as Context Runtime returned them: a confirmation does not bypass any of them
        "checks": {"status": record.get("status", ""), "uncertainty": list(record.get("uncertainty") or []),
                   "candidates": list(record.get("candidates") or []), "gaps": list(record.get("gaps") or []),
                   "completeness": record.get("completeness") or {}},
        "document_version": ev.get("source_version", ""),
        # the content hash of every document of the family the decision depends on (HumanConfirmation.documents, runtime-contracts PR #55)
        "documents": sorted({str(c.get("source_version")) for c in (record.get("completeness") or {}).get("coverage") or []
                             if c.get("source_version")} | {str(ev.get("source_version") or "")} - {""}),
        "span": dict(ev.get("span") or {}), "snapshot_id": snapshot_id,
    }
    card["digest"] = card_digest(card)
    return card
