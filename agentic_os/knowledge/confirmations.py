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

Confirmations are issued and verified HERE (owner scope, 2026-12-06): :class:`LocalConfirmationBackend` authorizes nothing itself (the
routes do: the person's own session, ``human_only``), issues the record with the server's identity and clock, binds it to exactly what
was shown (:func:`binding_of`, the stable part of the card; runtime-contracts PR #55 will publish the normative recipe and a
``verify_binding`` helper, and :func:`binding_of` is the one place to switch to them), stores it in a hash-chained, anchored log with a
reference to the person's approval record in the desktop audit log, and re-verifies it whenever it is used (:meth:`state`): a changed
document, a changed verifier, a binding that no longer matches or a candidate that is gone invalidates it, and the figure is withheld again.

Context Runtime's confirmation API is not released (context-runtime PR #117 and its follow-up). :func:`hand_to_runtime` is where an issued
confirmation is passed to it; until then it records that nothing was handed over, and a confirmation has no effect on resolution: the
figure stays withheld with its candidate (D-A7 holds either way).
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
RECORD_FIELDS = ("id", "slot_ref", "candidate_ref", "decision", "person", "at", "state", "reason", "value", "file", "binding", "verifier_version",
                 "documents", "approval_ref", "runtime")
#: states of a recorded decision, as the backend reports them (the app never computes one)
RECORD_STATES = ("active", "rejected", "invalidated")
#: why a recorded confirmation no longer applies (re-verified at every use)
INVALID_REASONS = ("document_changed", "verifier_changed", "candidate_gone", "binding_changed")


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


def default_backend(path: Optional[str] = None, audit: Any = None) -> Optional["LocalConfirmationBackend"]:
    """The backend this build has: the local one, storing next to the desktop's source-registration audit (``path``), or None when the
    app has no per-user place to keep records (a hosted build)."""
    return LocalConfirmationBackend(path, audit) if path else None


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
    # only a figure Context Runtime withholds BECAUSE it waits for a person (unresolved, proposed_only) can be decided: a condition, a
    # conflict or an incomplete analysis is never decided by a confirmation
    if (conf.get("state") != "awaiting_confirmation" or record.get("may_present_value_as_current") or record.get("status") != "unresolved"
            or "proposed_only" not in (record.get("uncertainty") or [])):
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
        "verifier": {"name": "Context Runtime deterministic verifier", "version": _verifier()},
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
    card["binding"] = binding_of(card)
    card["digest"] = card_digest(card)
    return card


def _verifier() -> str:
    from .facts import verifier_version
    return verifier_version()


BINDING_FIELDS = ("slot_ref", "candidate_ref", "value", "sentence", "file", "model", "documents", "span", "verifier")


def binding_of(card: Dict[str, Any]) -> str:
    """sha256 hex of the stable part of what a person was shown (runtime-contracts PR #55 ``HumanConfirmation.binding``): the slot, the
    candidate, its value, its sentence and document, the model, every document version of the family, the span and the verifier. Not the
    checks: they are re-run at every use. TODO(#55): switch to the normative recipe and ``verify_binding`` when they are released."""
    return hashlib.sha256(_canonical({k: card.get(k) for k in BINDING_FIELDS})).hexdigest()


def binding_inputs(record: Dict[str, Any], candidate_ref: str, texts: Dict[Any, str]) -> Optional[Dict[str, Any]]:
    """The binding fields of ``candidate_ref`` as the documents stand NOW, from a fact record (``facts_render.fact_record``) in any status
    (withheld, or in force after a confirmation). None when the candidate is not among the fact's evidence any more."""
    ev = next((e for e in record.get("evidence") or [] if e.get("ref") == candidate_ref), None)
    if ev is None:
        return None
    return {"slot_ref": record.get("slot_ref", ""), "candidate_ref": candidate_ref, "value": ev.get("value"), "sentence": _sentence(texts, ev),
            "file": ev.get("file", ""), "model": dict(ev.get("extractor") or {}),
            "documents": sorted({str(c.get("source_version")) for c in (record.get("completeness") or {}).get("coverage") or []
                                 if c.get("source_version")} | {str(ev.get("source_version") or "")} - {""}),
            "span": dict(ev.get("span") or {}), "verifier": {"name": "Context Runtime deterministic verifier", "version": _verifier()}}


def hand_to_runtime(record: Dict[str, Any]) -> str:
    """Pass an issued confirmation to Context Runtime's confirmation API. TODO(P5, context-runtime #117 follow-up): not released, so nothing is
    handed over and the figure stays withheld; the returned word is stored with the record."""
    return "not_handed_over: Context Runtime has no confirmation API in this build"


class LocalConfirmationBackend:
    """Issues, stores and re-verifies a person's decisions (see the module docstring). ``audit``: the desktop source-registration audit log
    (``SourceAuditLog``); each decision is recorded there first, and the record keeps its receipt id as its approval reference. A decision
    that cannot be recorded is not given (503)."""

    def __init__(self, path: str, audit: Any = None) -> None:
        import threading
        self.path, self.audit = path, audit
        self._lock = threading.Lock()
        #: how the current binding inputs of a recorded candidate are read (the routes set it, with the person's reader scope)
        self.current: Optional[Any] = None

    def _sink(self):
        from agentic_os.evidence_query.audit import JsonlAuditSink
        return JsonlAuditSink(self.path)

    def decide(self, d: "Decision") -> Dict[str, Any]:
        import uuid
        card = d.card
        record = {"schema": "agentic-os.fact-decision/v1", "id": "fc-" + uuid.uuid4().hex, "slot_ref": d.slot_ref, "candidate_ref": d.candidate_ref,
                  "decision": d.decision, "person": d.person, "at": d.at, "binding": card.get("binding") or binding_of(card), "digest": d.digest,
                  "verifier_version": (card.get("verifier") or {}).get("version", ""), "documents": list(card.get("documents") or []),
                  "value": card.get("value"), "file": card.get("file", ""), "inputs": {k: card.get(k) for k in BINDING_FIELDS}}
        if self.audit is not None:
            from agentic_os.evidence_query.audit import new_receipt
            receipt = new_receipt("knowledge.fact_decision", d.person, "local", action=d.decision, slot_ref=d.slot_ref,
                                  candidate_ref=d.candidate_ref, binding=record["binding"], verifier_version=record["verifier_version"])
            try:
                self.audit.append(receipt)
            except Exception:                                    # noqa: BLE001 - AuditUnavailable: no record, no decision
                raise ConfirmationRefused("not_recorded", "The decision could not be recorded, so it was not taken.", 503) from None
            record["approval_ref"] = receipt["receipt_id"]
        with self._lock:
            # concurrent decisions: the first one recorded wins; a decision about a candidate that already has one that still binds is a
            # conflict (409), whatever it says. A decision that no longer binds (a document or the verifier changed) can be made again.
            for r in reversed(self._all()):
                if r.get("slot_ref") == d.slot_ref and r.get("candidate_ref") == d.candidate_ref:
                    current = self.current(d.slot_ref, d.candidate_ref) if callable(self.current) else record["inputs"]
                    if self.state(r, current)["state"] in ("active", "rejected"):
                        raise ConfirmationRefused("already_decided", "Someone already decided on this proposal. Look at it again.", 409)
                    break
            record["runtime"] = hand_to_runtime(record) if d.decision == "confirm" else ""
            try:
                self._sink().append(record)
            except OSError:
                raise ConfirmationRefused("not_recorded", "The decision could not be recorded, so it was not taken.", 503) from None
        return self.with_state(record)

    def _all(self) -> List[Dict[str, Any]]:
        import json as _json
        import os
        if not os.path.exists(self.path):
            return []
        ok, _n = self._sink().verify()
        if not ok:
            raise ConfirmationRefused("records_damaged", "The record of earlier decisions does not match its chain; nothing is taken from it.", 503)
        with open(self.path, encoding="utf-8") as fh:
            return [_json.loads(line) for line in fh if line.strip()]

    def state(self, record: Dict[str, Any], current: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Re-verify ``record`` against the binding inputs as they are now (``binding_inputs``): ``active`` / ``rejected`` while they bind,
        else ``invalidated`` with the reason. Every use re-verifies; nothing is cached."""
        if current is None:
            return {"state": "invalidated", "reason": "candidate_gone"}
        if sorted(current.get("documents") or []) != sorted(record.get("documents") or []):
            return {"state": "invalidated", "reason": "document_changed"}
        if (current.get("verifier") or {}).get("version") != record.get("verifier_version"):
            return {"state": "invalidated", "reason": "verifier_changed"}
        if binding_of(current) != record.get("binding"):
            return {"state": "invalidated", "reason": "binding_changed"}
        return {"state": "active" if record.get("decision") == "confirm" else "rejected"}

    def with_state(self, record: Dict[str, Any]) -> Dict[str, Any]:
        current = self.current(record["slot_ref"], record["candidate_ref"]) if callable(self.current) else record.get("inputs")
        return {**{k: v for k, v in record.items() if k != "inputs"}, **self.state(record, current)}

    def records(self, slot_refs: Sequence[str]) -> List[Dict[str, Any]]:
        rows = [r for r in self._all() if r.get("slot_ref") in set(slot_refs)]
        return [self.with_state(r) for r in reversed(rows)]

    def valid_confirmation(self, slot_ref: str, candidate_ref: str, current: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """The newest decision about this candidate, if it is a confirmation that still binds to ``current``; else None (the figure is
        withheld). A confirmation of another slot or value never binds: the binding names both."""
        rows = [r for r in self._all() if r.get("slot_ref") == slot_ref and r.get("candidate_ref") == candidate_ref]
        if not rows:
            return None
        r = rows[-1]
        return r if r.get("decision") == "confirm" and self.state(r, current)["state"] == "active" else None
