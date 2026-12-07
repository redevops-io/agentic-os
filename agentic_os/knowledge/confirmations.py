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
                 "documents", "approval_ref", "runtime", "fact_ref", "resolution_version", "decided_at_resolution_version", "relation")
#: states of a recorded decision, as the backend reports them (the app never computes one)
RECORD_STATES = ("active", "rejected", "invalidated")


def binding_view(record: Dict[str, Any], candidate_ref: str, fact: Any = None) -> Optional[Dict[str, Any]]:
    """The binding fields of a model proposal as the documents stand NOW, from a fact record in any state (withheld, or in force after
    Context Runtime applied a confirmation): the same proposal by ref, or, after a document changed (a new ref), the model item read from
    the same place. None: it is gone."""
    evs = [e for e in record.get("evidence") or [] if (e.get("extractor") or {}).get("kind") == "model"]
    ev = next((e for e in evs if e.get("ref") == candidate_ref), None)
    if ev is None:
        loc = candidate_ref.split("@", 1)[0]
        ev = next((e for e in evs if str(e.get("ref", "")).split("@", 1)[0] == loc), None)
    if ev is None:
        return None
    entry = next((e for e in (record.get("candidates") or []) + (record.get("citations") or []) if e.get("ref") == ev.get("ref")), {})
    value = entry.get("value")
    if value is None and record.get("presentable") and ev.get("role") == "controlling":
        value = record.get("value_wire")                        # the figure Context Runtime put in force from it
    view = {"slot_ref": record.get("slot_ref", ""), "value_wire": value, "span": dict(ev.get("span") or {}),
            "content_hash": ev.get("content_hash", ""), "model": dict(ev.get("extractor") or {}),
            "verifier": {"version": record.get("verifier_version", "")}, "documents": list(record.get("documents") or []),
            **binding_inputs(fact, ev.get("ref"))}
    view["binding"] = binding_of(view)
    return view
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
                   source_names: Optional[Dict[str, str]] = None, fact: Any = None) -> Dict[str, Any]:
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
    entry = next((e for e in record.get("candidates") or [] if e.get("ref") == candidate_ref), {})
    card = {
        "schema": CARD_SCHEMA,
        "fact_ref": record.get("fact_ref", ""), "resolution_version": record.get("resolution_version", ""),
        "slot": record.get("slot", ""), "slot_ref": record.get("slot_ref", ""), "as_of": record.get("as_of", ""),
        "candidate_ref": candidate_ref, "value": ev.get("value"), "value_wire": entry.get("value"), "file": ev.get("file", ""),
        "source": names.get(ev.get("registration", ""), ""), "sentence": sentence, "effective_from": ev.get("effective_from", ""),
        "model": dict(ev.get("extractor") or {}), "verification": ev.get("verification", ""),
        "verifier": {"name": "Context Runtime deterministic verifier", "version": record.get("verifier_version") or _verifier()},
        # the checks exactly as the decision gives them: a confirmation does not bypass any of them
        "checks": {"status": record.get("status", ""), "uncertainty": list(record.get("reasons") or []),
                   "candidates": list(record.get("candidates") or []), "gaps": list(record.get("gaps") or []),
                   "completeness": {"complete": record.get("analysis_complete"), "reasons": list(record.get("reasons") or [])}},
        "document_version": ev.get("source_version", ""), "content_hash": ev.get("content_hash", ""),
        "documents": list(record.get("documents") or []),
        "span": dict(ev.get("span") or {}), "snapshot_id": snapshot_id,
        # what the binding is computed over (the slot, the whole item, the confirmed relationship): recorded with the decision
        **binding_inputs(fact, candidate_ref),
    }
    card["binding"] = binding_of(card)
    if not card["binding"]:
        raise ConfirmationRefused("not_grounded", "This proposal could not be bound to what the documents say; ask again.")
    card["digest"] = card_digest(card)
    return card


def _verifier() -> str:
    from .facts import verifier_version
    return verifier_version()


def binding_v3() -> bool:
    """runtime-contracts carries the v3 binding recipe (``resolved.binding_of_item`` with the confirmed relationship)."""
    import inspect
    from runtime_contracts.graph import resolved as RV
    f = getattr(RV, "binding_of_item", None)
    return f is not None and "relation" in inspect.signature(f).parameters


def relation_of(fact: Any, item_ref: str) -> Optional[Dict[str, Any]]:
    """The confirmed relationship of an item (v3): runtime-contracts ``step_content`` of the chain step that applies it, or None."""
    if fact is None or not binding_v3():
        return None
    from runtime_contracts.graph import resolved as RV
    step = next((st for st in getattr(fact, "chain", ()) or () if getattr(st, "ref", None) == item_ref), None)
    return RV.step_content(step) if step is not None else None


def rc_binding(*, slot: Any, item: Any, relation: Optional[Dict[str, Any]], verifier_version: str, documents: Any) -> str:
    """THE one call of runtime-contracts' binding recipe in agentic-os: the card's binding and the binding recomputed at use both come
    from here, never computed by hand. ``slot``: a ``SlotRef`` or its wire form; ``item``: an ``EvidenceItem`` or its wire form;
    ``relation``: the confirmed relationship (``step_content``), v3 only. v3 (#55 ``deba019c``): ``resolved.binding_of_item``, a hash
    over the slot, the canonical whole item and the relationship. Before it: ``analysis.binding_of`` over the item's value, span,
    document version and extractor."""
    from runtime_contracts.graph import resolved as RV
    slot_ref = slot if hasattr(slot, "ref") else RV.SlotRef.from_dict(slot)
    if binding_v3():
        return RV.binding_of_item(slot_ref, item, relation=relation, verifier_version=verifier_version, documents=list(documents or []))
    from runtime_contracts.graph.analysis import binding_of as rc
    from runtime_contracts.graph.typed_value import TypedValue
    w = item.to_dict() if hasattr(item, "to_dict") else dict(item or {})
    vw = w.get("value")
    span = w.get("span") or {}
    return rc(slot_ref=slot_ref.ref, value_key=TypedValue.from_dict(vw).value_key() if isinstance(vw, dict) else None,
              locator=span.get("locator", ""), quote_hash=span.get("quote_hash", ""), content_hash=w.get("content_hash", ""),
              extractor=w.get("extractor") or {}, verifier_version=verifier_version, documents=list(documents or []))


def binding_inputs(fact: Any, item_ref: str) -> Dict[str, Any]:
    """What a binding is computed over, from the resolved fact: the slot and the whole item (wire forms) and the confirmed relationship.
    Empty when the fact has no such item."""
    item = next((e for e in getattr(fact, "evidence", ()) or () if e.ref == item_ref), None) if fact is not None else None
    if item is None:
        return {}
    return {"slot_wire": fact.slot.to_dict(), "item": item.to_dict(), "relation": relation_of(fact, item_ref)}


def binding_of(card: Dict[str, Any]) -> str:
    """The normative binding of what the card (or a binding view) shows, over the item it carries (:func:`binding_inputs`): "" when
    it carries none (nothing can be bound, so nothing is decided)."""
    if not card.get("item") or not card.get("slot_wire"):
        return ""
    return rc_binding(slot=card["slot_wire"], item=card["item"], relation=card.get("relation"),
                      verifier_version=(card.get("verifier") or {}).get("version", ""), documents=card.get("documents") or [])


def hand_to_runtime(record: Dict[str, Any]) -> str:
    """Pass an issued confirmation to Context Runtime's confirmation API. TODO(P5, context-runtime #117 follow-up): not released, so nothing is
    handed over and the figure stays withheld; the returned word is stored with the record."""
    return "not_handed_over: Context Runtime has no confirmation API in this build"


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
            record["runtime"] = hand_to_runtime(record) if d.decision == "confirm" else ""
            try:
                self._sink().append(record)
            except OSError:
                raise ConfirmationRefused("not_recorded", "The decision could not be recorded, so it was not taken.", 503) from None
        return {**record, **self.state(record, card)}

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
