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

from .facts import evidence_span

CARD_SCHEMA = "aos.fact-candidate-card/v1"
QUOTE_MAX = 1200
DECISIONS = ("confirm", "reject")
#: what a record read back from the backend carries; the screen shows exactly these (TODO(P5): align with Context Runtime's record)
RECORD_FIELDS = ("id", "slot_ref", "candidate_ref", "decision", "person", "at", "state", "reason", "value", "file", "binding", "verifier_version",
                 "documents", "approval_ref", "runtime", "fact_ref", "resolution_version", "decided_at_resolution_version", "relation")
#: states of a recorded decision, as the backend reports them (the app never computes one)
RECORD_STATES = ("active", "rejected", "invalidated")


def _candidate_evidence(record: Dict[str, Any], candidate_ref: str) -> Optional[Dict[str, Any]]:
    """The model item ``candidate_ref`` names in a fact record, or after a document changed (a new ref) the model item read from the same
    place. None: it is gone."""
    evs = [e for e in record.get("evidence") or [] if (e.get("extractor") or {}).get("kind") == "model"]
    ev = next((e for e in evs if e.get("ref") == candidate_ref), None)
    if ev is None:
        loc = candidate_ref.split("@", 1)[0]
        ev = next((e for e in evs if str(e.get("ref", "")).split("@", 1)[0] == loc), None)
    return ev


def shown_for(cards: Sequence[Any], record: Dict[str, Any], candidate_ref: str) -> Any:
    """Context Runtime's card (``confirm.Shown``) of the model reading ``candidate_ref`` of the fact ``record``: the card of the same slot
    whose sentence holds the item's controlling text. None: Context Runtime offers no card for it."""
    ev = _candidate_evidence(record, candidate_ref)
    if ev is None:
        return None
    sp = evidence_span(ev)
    if sp is None:
        return None
    path, a, b = sp
    for c in cards or ():
        if c.registration_id == ev.get("registration") and c.path == path and c.start <= a and b <= c.end and \
                c.slot_ref == record.get("slot_ref"):
            return c
    return None


def _card_fields(shown: Any) -> Dict[str, Any]:
    """What a card binds, from Context Runtime's card: its binding (Context Runtime's, runtime-contracts' recipe), the family documents, the
    verifier, the relationship and the value as written and bound."""
    import json as _json
    return {"binding": shown.binding, "documents": sorted({d[2] for d in shown.family_documents}),
            "verifier": {"name": "Context Runtime verifier", "version": shown.verifier_version},
            "relation": _json.loads(shown.relation_wire) if shown.relation_wire else None,
            "value": shown.value, "value_wire": _json.loads(shown.value_wire) if shown.value_wire else None,
            "shown": shown.to_dict()}


def binding_view(record: Dict[str, Any], candidate_ref: str, cards: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
    """The binding of a model proposal as the documents stand NOW (Context Runtime's current card of the same reading, decided or not):
    ``{binding, documents, verifier}``. None: it is gone."""
    shown = shown_for(cards, record, candidate_ref)
    if shown is None:
        return None
    f = _card_fields(shown)
    return {"binding": f["binding"], "documents": f["documents"], "verifier": f["verifier"]}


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
    sp = evidence_span(ev)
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
                   source_names: Optional[Dict[str, str]] = None, cards: Sequence[Any] = ()) -> Dict[str, Any]:
    """The card a person reviews before confirming or rejecting ``candidate_ref`` of the fact ``record`` (``facts_render.fact_record``,
    derived from the fact's validated decision).

    Refused unless the decision withholds the figure BECAUSE it waits for a person (confirmation state ``awaiting_confirmation``: reason
    ``proposed_only`` / ``unconfirmed``, never a condition, a conflict or an incomplete analysis), the candidate is one of the model
    candidates the decision lists, and its sentence still re-grounds in the document as indexed. The card names the decision's
    ``fact_ref`` and ``resolution_version``: a decision submitted against another one is stale."""
    conf = record.get("confirmation") or {}
    reasons = set(record.get("reasons") or [])
    if (conf.get("state") != "awaiting_confirmation" or record.get("may_present_value_as_current") or record.get("status") != "unresolved"
            or not reasons & {"proposed_only", "unconfirmed"} or not record.get("resolution_version")):
        raise ConfirmationRefused("not_awaiting_confirmation", "This figure is not waiting for a person to confirm a model's proposal.")
    ev = next((p for p in conf.get("proposed") or [] if p.get("ref") == candidate_ref), None)
    if ev is None:
        raise ConfirmationRefused("not_a_candidate", "This is not a model's proposal for this figure.")
    sentence = _sentence(texts, ev)
    if not sentence:
        raise ConfirmationRefused("not_grounded", "The sentence of this proposal could not be found exactly as it was read; ask again.")
    names = source_names or {}
    shown = shown_for(cards, record, candidate_ref)
    if shown is None:
        raise ConfirmationRefused("not_confirmable", "Context Runtime offers no confirmation for this proposal now; ask again.")
    bound = _card_fields(shown)
    card = {
        "schema": CARD_SCHEMA,
        "fact_ref": record.get("fact_ref", ""), "resolution_version": record.get("resolution_version", ""),
        "slot": record.get("slot", ""), "slot_ref": record.get("slot_ref", ""), "as_of": record.get("as_of", ""),
        "candidate_ref": candidate_ref, "file": ev.get("file", ""),
        "source": names.get(ev.get("registration", ""), ""), "sentence": sentence, "effective_from": ev.get("effective_from", ""),
        "model": dict(ev.get("extractor") or {}), "verification": ev.get("verification", ""),
        # the checks exactly as the decision gives them: a confirmation does not bypass any of them
        "checks": {"status": record.get("status", ""), "uncertainty": list(record.get("reasons") or []),
                   "candidates": list(record.get("candidates") or []), "gaps": list(record.get("gaps") or []),
                   "completeness": {"complete": record.get("analysis_complete"), "reasons": list(record.get("reasons") or [])}},
        "document_version": ev.get("source_version", ""), "content_hash": ev.get("content_hash", ""),
        "span": dict(ev.get("span") or {}), "snapshot_id": snapshot_id,
        # what is bound (Context Runtime's card: its binding, the family documents, the verifier, the relationship, the value)
        **bound,
    }
    card["digest"] = card_digest(card)
    return card


def _verifier() -> str:
    from .facts import verifier_version
    return verifier_version()


def relation_of(fact: Any, item_ref: str) -> Optional[Dict[str, Any]]:
    """The confirmed relationship of an item: runtime-contracts ``step_content`` of the chain step that applies it, or None."""
    if fact is None:
        return None
    from runtime_contracts.graph import resolved as RV
    step = next((st for st in getattr(fact, "chain", ()) or () if (getattr(st, "change", None) or getattr(st, "ref", None)) == item_ref), None)
    return RV.step_content(step) if step is not None else None


def rc_binding(*, slot: Any, item: Any, relation: Optional[Dict[str, Any]], verifier_version: str, documents: Any) -> str:
    """THE one call of runtime-contracts' binding recipe in agentic-os (``resolved.binding_of_item``, binding v3: the slot, the whole item
    and the confirmed relationship), never computed by hand: the binding recomputed at use from the current evidence. A card's binding
    is Context Runtime's (its ``confirm.Shown``), over the same recipe."""
    from runtime_contracts.graph import resolved as RV
    slot_ref = slot if hasattr(slot, "ref") else RV.SlotRef.from_dict(slot)
    return RV.binding_of_item(slot_ref, item, relation=relation, verifier_version=verifier_version, documents=list(documents or []))


def hand_to_runtime(record: Dict[str, Any]) -> str:
    """Without Context Runtime's confirmation API (no store, or no reader scope to submit in): nothing is handed over, and the figure
    stays withheld; the word is stored with the record."""
    return "not_handed_over: no Context Runtime confirmation API for this request"


class LocalConfirmationBackend:
    """Issues, stores and re-verifies a person's decisions. ``audit``: the desktop source-registration audit log (``SourceAuditLog``); each
    decision is recorded there first, and the record keeps its receipt id as its approval reference. A decision that cannot be recorded
    is not given (503)."""

    #: the approvals layer's own signature (agentic_os/mission/approval.py approval tokens: HMAC over a canonical payload with the
    #: installation's approval secret) is what makes a recorded confirmation one THIS app issued: binding_of is a public recipe, so a
    #: producer could recompute it over altered evidence; it cannot sign it.
    OPERATOR, CAPABILITY = "local-owner", "knowledge.fact_confirmation"
    SIGNATURE_TTL_S = 10 * 365 * 24 * 3600                        # a confirmation lives until its inputs change (re-verified at every use)

    def __init__(self, path: str, audit: Any = None, secret: Any = None, tenant: str = "local", authorised: Any = None) -> None:
        import threading
        self.path, self.audit = path, audit
        #: whose decisions these are, and who may decide for it (``(person, tenant, family, at) -> bool``; default: the desktop's one person)
        self.tenant, self.authorised = tenant, authorised
        self._secret = secret                                    # () -> bytes; default: the installation's approval secret
        self._lock = threading.Lock()
        #: how the CURRENT card of a recorded candidate is read (the routes set it, with the person's reader scope): (slot, candidate) -> card|None
        self.current: Optional[Any] = None
        #: hands a signed decision to Context Runtime (the routes set it, for the person's reader scope): (record, authorise) -> None
        self.handover: Optional[Any] = None

    def _sink(self):
        from agentic_os.evidence_query.audit import JsonlAuditSink
        return JsonlAuditSink(self.path)

    def decide(self, d: "Decision") -> Dict[str, Any]:
        import uuid
        card = d.card
        record = {"schema": "agentic-os.fact-decision-record/v1", "id": "fc-" + uuid.uuid4().hex, "slot_ref": d.slot_ref,
                  "candidate_ref": d.candidate_ref, "fact_ref": card.get("fact_ref"), "resolution_version": card.get("resolution_version"),
                  "decision": d.decision, "person": d.person, "at": d.at, "binding": card["binding"], "digest": d.digest,
                  "verifier_version": (card.get("verifier") or {}).get("version", ""), "documents": list(card.get("documents") or []),
                  "value": card.get("value"), "file": card.get("file", ""), "tenant": self.tenant,
                  "family": str(card.get("fact_ref") or d.slot_ref).split("#", 1)[0],
                  "span": dict(card.get("span") or {}), "relation": card.get("relation")}
        if not record["binding"]:
            raise ConfirmationRefused("not_confirmable", "This proposal cannot be bound to what the documents say; ask again.")
        with self._lock:
            # concurrent decisions: the first one recorded wins; a decision about a candidate that already has one that still binds is a
            # conflict (409), whatever it says. One that no longer binds (a document or the verifier changed) can be made again.
            for r in reversed(self._all()):
                if r.get("slot_ref") == d.slot_ref and r.get("candidate_ref") == d.candidate_ref:
                    if self.state(r, card)["state"] in ("active", "rejected"):
                        raise ConfirmationRefused("already_decided", "Someone already decided on this proposal. Look at it again.", 409)
                    break
            if self.audit is not None:
                from agentic_os.evidence_query.audit import new_receipt
                from agentic_os.mission.approval import fact_approval_ref
                receipt = new_receipt("knowledge.fact_decision", d.person, "local", action=d.decision, slot_ref=d.slot_ref,
                                      candidate_ref=d.candidate_ref, binding=record["binding"], resolution_version=record["resolution_version"],
                                      verifier_version=record["verifier_version"])
                try:
                    self.audit.append(receipt)
                except Exception:                                # noqa: BLE001 - AuditUnavailable: no record, no decision
                    raise ConfirmationRefused("not_recorded", "The decision could not be recorded, so it was not taken.", 503) from None
                record["approval_ref"] = fact_approval_ref(receipt["receipt_id"])
            token = self._sign(record)
            if token is None:
                raise ConfirmationRefused("not_signed", "The decision could not be signed by the approvals layer, so it was not taken.", 503)
            record["approval_token"] = token
            record["runtime"] = self._hand_over(record)
            try:
                self._sink().append(record)
            except OSError:
                raise ConfirmationRefused("not_recorded", "The decision could not be recorded, so it was not taken.", 503) from None
        return {**record, **self.state(record, card)}

    def _hand_over(self, record: Dict[str, Any]) -> str:
        """Hand the signed decision to Context Runtime's confirmation API (``self.handover``: the route sets it for the person's reader
        scope; it calls ``ConfirmationService.submit``). Context Runtime refusing it refuses the decision: a stale card (409 stale), an
        earlier decision (409 already_decided) or the approvals check (403 not_authorised). Without the API: ``not_handed_over``."""
        if not callable(self.handover):
            return hand_to_runtime(record)
        try:
            self.handover(record, self.authorise_for(record))
        except Exception as e:                                  # noqa: BLE001 - Context Runtime's refusal, by its class
            name = type(e).__name__
            if name == "StaleConfirmation":
                raise ConfirmationRefused("stale", "This changed since you looked at it. Look at it again before deciding.", 409) from None
            if name == "DecisionConflict":
                raise ConfirmationRefused("already_decided", "Someone already decided on this proposal. Look at it again.", 409) from None
            if name == "NotAuthorised":
                raise ConfirmationRefused("not_authorised", "The approvals layer did not authorise this decision.", 403) from None
            raise ConfirmationRefused("not_handed_over", "Context Runtime could not take the decision, so it was not taken.", 503) from None
        return "handed_over"

    def authorise_for(self, record: Dict[str, Any]) -> Any:
        """Context Runtime's ``authorise(person, shown, approval_ref)``: the approvals check of the decision being handed over (accept or
        reject): this record, signed by the approvals layer, with its approval receipt, by a person authorised for the tenant and the
        contract family, for exactly the card Context Runtime holds."""
        def authorise(person: str, shown: Any, approval_ref: str) -> bool:
            try:
                if getattr(shown, "binding", None) != record.get("binding") or approval_ref != record.get("approval_ref"):
                    return False
                if person != record.get("person") or not self.signature_ok(record):
                    return False
                receipt = self.approval_record(approval_ref)
                if not receipt or receipt.get("binding") != record.get("binding") or receipt.get("principal") != person:
                    return False
                from agentic_os.mission.approval import local_fact_authority
                return bool((self.authorised or local_fact_authority)(person, self.tenant, record.get("family", ""), record.get("at", "")))
            except Exception:                                   # noqa: BLE001 - anything unreadable: not authorised
                return False
        return authorise

    def _key(self) -> bytes:
        if callable(self._secret):
            return self._secret() or b""
        from agentic_os.mission.approval import _secret_bytes
        return _secret_bytes(None)

    @staticmethod
    def _signed_inputs(record: Dict[str, Any]) -> Dict[str, Any]:
        from agentic_os.mission.approval import fact_confirmation_inputs
        return fact_confirmation_inputs(record)

    def _sign(self, record: Dict[str, Any]) -> Optional[str]:
        from agentic_os.mission.approval import mint_approval_token
        key = self._key()
        if not key:
            return None
        return mint_approval_token(key, operator=self.OPERATOR, capability=self.CAPABILITY, mission_id=None, node_id=None,
                                   inputs=self._signed_inputs(record), marker={"by": record.get("person"), "decision": record.get("decision")},
                                   tenant=record.get("tenant"), approver=record.get("person"), ttl_s=self.SIGNATURE_TTL_S)

    def signature_ok(self, record: Dict[str, Any]) -> bool:
        """The approvals layer's signature over exactly this record's binding, documents, verifier, decision and tenant."""
        from agentic_os.mission.approval import _signed
        key = self._key()
        return bool(key) and _signed(record, key, self.tenant)

    def approval_record(self, approval_ref: str) -> Optional[Dict[str, Any]]:
        """The approval receipt ``approval_ref`` names in the audit log (None: there is none, or no log to look in)."""
        import json as _json
        import os
        receipts = getattr(self.audit, "receipts", None)            # MemoryAuditSink
        if receipts is None:
            path = getattr(self.audit, "path", None)
            if not path or not os.path.exists(path):
                return None
            verify = getattr(self.audit, "verify", None)
            if callable(verify) and not (verify() or {}).get("ok", False):
                return None
            with open(path, encoding="utf-8") as fh:
                receipts = [_json.loads(line) for line in fh if line.strip()]
        from agentic_os.mission.approval import fact_approval_receipt
        rid = fact_approval_receipt(approval_ref)
        hits = [r for r in receipts if rid is not None and r.get("receipt_id") == rid and r.get("kind") == "knowledge.fact_decision"]
        return hits[0] if len(hits) == 1 else None

    def revoke(self, approval_ref: str, person: str, at: str, why: str = "") -> Dict[str, Any]:
        """Withdraw an issued confirmation: a signed ``revoke`` record naming its approval reference. Every later use is refused."""
        import uuid
        with self._lock:
            if not any(r.get("approval_ref") == approval_ref and r.get("decision") == "confirm" for r in self._all()):
                raise ConfirmationRefused("not_found", "There is no such confirmation.", 404)
            record = {"schema": "agentic-os.fact-decision-record/v1", "id": "fc-" + uuid.uuid4().hex, "decision": "revoke",
                      "revokes": approval_ref, "person": person, "at": at, "why": why, "tenant": self.tenant}
            token = self._sign(record)
            if token is None:
                raise ConfirmationRefused("not_signed", "The revocation could not be signed by the approvals layer.", 503)
            record["approval_token"] = token
            self._sink().append(record)
        return record

    def verify(self, confirmation: Any, fact_ref: Optional[str], *, documents: Any = None, verifier_version: Optional[str] = None,
               binding: Optional[str] = None) -> str:
        """:func:`agentic_os.mission.approval.verify_fact_confirmation` over this backend's records, key, tenant and authority."""
        from agentic_os.mission.approval import verify_fact_confirmation
        try:
            rows = self._all()
        except Exception:                                        # noqa: BLE001 - damaged records: nothing rests on them
            return "confirmation_mismatch"
        return verify_fact_confirmation(confirmation, fact_ref=fact_ref, records=rows, tenant=self.tenant,
                                        approval_record=self.approval_record, authorised=self.authorised, secret=self._key() or None,
                                        documents=documents, verifier_version=verifier_version, binding=binding)

    def confirmation_verifier(self) -> Any:
        """The callback runtime-contracts ``present(..., confirmation_verifier=)`` calls for every confirmation a figure rests on: True only
        when :meth:`verify` holds."""
        def check(confirmation: Any, binding: Optional[str] = None) -> bool:
            # runtime-contracts calls check(confirmation, binding); the fact is the one the record was issued for
            return self.verify(confirmation, None, binding=binding if binding is not None else getattr(confirmation, "binding", None)) == ""
        return check

    def _all(self) -> List[Dict[str, Any]]:
        import json as _json
        import os
        if not os.path.exists(self.path):
            return []
        ok, _n = self._sink().verify()
        if not ok:
            raise ConfirmationRefused("records_damaged", "The record of earlier decisions does not match its chain; nothing is taken from it.", 503)
        with open(self.path, encoding="utf-8") as fh:
            return [{k: v for k, v in _json.loads(line).items() if k not in ("prev", "hash")} for line in fh if line.strip()]

    @staticmethod
    def state(record: Dict[str, Any], current: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Re-verify ``record`` against the card of the same proposal as the documents stand NOW (None: the proposal is no longer
        awaiting a person, or is gone): ``active`` / ``rejected`` while its binding still holds, else ``invalidated`` with the reason."""
        if current is None:
            return {"state": "invalidated", "reason": "candidate_gone"}
        if sorted(current.get("documents") or []) != sorted(record.get("documents") or []):
            return {"state": "invalidated", "reason": "document_changed"}
        if (current.get("verifier") or {}).get("version") != record.get("verifier_version"):
            return {"state": "invalidated", "reason": "verifier_changed"}
        if current.get("binding") != record.get("binding"):
            return {"state": "invalidated", "reason": "binding_changed"}
        return {"state": "active" if record.get("decision") == "confirm" else "rejected"}

    def with_state(self, record: Dict[str, Any]) -> Dict[str, Any]:
        current = self.current(record["slot_ref"], record["candidate_ref"]) if callable(self.current) else None
        return {**record, **self.state(record, current)}

    def records(self, slot_refs: Sequence[str]) -> List[Dict[str, Any]]:
        rows = [r for r in self._all() if r.get("slot_ref") in set(slot_refs)]
        return [self.with_state(r) for r in reversed(rows)]

    def binding_holds(self, fact_ref: str, binding: str, verdict: Any, current_binding: Optional[str] = None,
                      confirmation: Optional[Dict[str, Any]] = None) -> str:
        """At use: a decision applied confirmation ``binding`` (``confirmation``: the confirmation as the response carries it) to
        ``fact_ref``. "" only when the approvals check (:meth:`verify`: signature, approval record, not revoked, authority, no replay,
        newest decision, the decision's documents and verifier) holds AND the binding recomputes from the CURRENT, source-verified
        evidence (``current_binding``). Otherwise the reason (``agentic_os.mission.approval.FACT_CONFIRMATION_REASONS``)."""
        d = (verdict.decision or {}) if verdict is not None else {}
        inputs = d.get("inputs") or {}
        conf = confirmation if isinstance(confirmation, dict) else {"binding": binding}
        why = self.verify(conf, fact_ref, documents=inputs.get("documents") or [], verifier_version=inputs.get("verifier_version"))
        if why:
            return why
        if current_binding is None or current_binding != binding:
            return "confirmation_mismatch"
        return ""
