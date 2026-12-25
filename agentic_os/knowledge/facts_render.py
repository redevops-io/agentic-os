"""The one renderer of contract facts: every consumer that shows text of a person's documents renders through :func:`render`.

Consumers: Sidekick with a model (the lines a model chose), Sidekick's closest passages (no model, or a model whose choice was not
used) and ``knowledge.search`` for connected agents. Each passes the runtime-contracts ``ResolvedContext`` that
``facts.resolve`` returned and the passages it was resolved for; nothing here reads a status from text. Statuses come only from the
``ResolvedContext`` (its facts, their evidence items and its line annotations), and the rendering follows
``runtime_contracts.graph.resolved.RENDERING``:

| status | lines | value presented as current | what the reply says |
|---|---|---|---|
| ``in_force`` | shown | yes | in force as of the date: the value, from the controlling clause (quoted, added by the app when it is not among the passages); the chain; the disclosed limit when the contract was amended |
| ``deleted`` | shown | "none" | deleted by the controlling clause from its date |
| ``superseded`` (a line) | shown, labelled | no | replaced by which document, from when |
| ``conditional`` | shown, labelled | no | the new value applies from the condition; whether it happened is not stated |
| ``conflicted`` | shown, labelled | no | the documents change this differently and nothing says which prevails |
| ``unresolved`` | shown, labelled | no | a change may apply; which provision it changes cannot be told |
| ``not_stated`` | shown | no | closest passages, not a checked answer |
| ``incomplete`` | **withheld** (``[...]``) | no | withheld, with the reason |

A model only ever chooses lines. Whatever it chooses, the statuses of the slots those lines state are the ``ResolvedContext``'s: a
chosen superseded line is labelled superseded and the controlling clause is added beside it (``status_override_prevented``), and
a chosen line of an ``incomplete`` slot is withheld. No word of the model is shown.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from agentic_os.quoting import quoted

from .answer import Line, lines_of
from .facts import FactsUnavailable, Resolution, evidence_span

#: words of a question and of a slot label: only to order which deciding clauses are quoted in full (never a status)
_WORDS = re.compile(r"[^\W\d_]+")
#: Passages the app adds beside the quoted ones (controlling clauses, candidates): bounded.
MAX_ADDED = 6
QUOTE_MAX = 1200

UNAVAILABLE_WITHHELD = ("The lines of your documents are not shown: {why}. Nothing from them is presented as current without the "
                        "check of what later documents change.")


@dataclass
class Rendered:
    citations: List[Dict[str, Any]] = field(default_factory=list)
    fact_lines: List[str] = field(default_factory=list)          # the app's own sentences about the facts (no document line)
    facts: List[Dict[str, Any]] = field(default_factory=list)    # one structured entry per ResolvedFact
    context: Optional[Dict[str, Any]] = None                     # the ResolvedContext itself (runtime-contracts wire form)
    envelope: Optional[Dict[str, Any]] = None                    # the response envelope (aos.resolution-response/v1), forwarded unchanged
    verdicts: Optional[Dict[str, Any]] = None                    # the shared validator's verdicts on it (the server's)
    withheld_lines: List[str] = field(default_factory=list)      # line ids ("1.2") not shown
    added: int = 0
    added_locators: List[str] = field(default_factory=list)
    override_prevented: int = 0
    statuses: Dict[str, int] = field(default_factory=dict)       # line status -> count of shown lines
    all_withheld: bool = False
    unavailable: str = ""
    #: registrations with a file that was not read (Resolution.withheld_for): nothing of theirs is quoted
    facts_withheld_for: List[str] = field(default_factory=list)
    #: what could not be read and which figures it withholds or not (coverage.Judgement.public); None: every folder was read in full
    coverage: Optional[Dict[str, Any]] = None

    def summary(self) -> Dict[str, Any]:
        ctx = self.context or {}
        env_ctx = (self.envelope or {}).get("context") or {}
        return {"snapshot_id": ctx.get("snapshot_id", ""), "as_of": ctx.get("as_of", ""),
                # complete only as the validated decisions say: every fact presentable-or-not with a complete analysis, no context gap
                "complete": (bool(ctx) and not self.unavailable and not ctx.get("gaps") and bool(self.facts) and not self.coverage
                             and all(f.get("analysis_complete") is True for f in self.facts)
                             and all(d.get("complete") is True for d in env_ctx.get("analysis") or [])),
                "analysis": list(env_ctx.get("analysis") or []),                 # the context's DocumentAnalysis records, unchanged
                "context_gaps": list(ctx.get("gaps") or []),
                "facts": self.facts, "withheld_lines": list(self.withheld_lines), "added_by_app": self.added,
                "added_locators": list(self.added_locators),
                "status_override_prevented": self.override_prevented, "line_statuses": dict(self.statuses),
                "unavailable": self.unavailable, "scope": dict(_scope()),
                **({"facts_withheld": {"reason": "not_indexed", "registrations": list(self.facts_withheld_for)}} if self.facts_withheld_for else {}),
                **({"coverage": self.coverage} if self.coverage else {})}

    def resolution(self) -> Dict[str, Any]:
        """The envelope (aos.resolution-response/v1), forwarded unchanged: reply ``resolution``."""
        return self.envelope

    def verdict(self) -> Dict[str, Any]:
        """The server's present() verdicts on it: reply ``verdict`` = {withheld_all, facts: {fact_ref: {presentable, reasons, resolution_version}}}."""
        return self.verdicts or {"withheld_all": self.unavailable or "malformed", "facts": {}}


def _file(path: str) -> str:
    return path.rsplit("/", 1)[-1] if path else ""


def _value(v: Any) -> str:
    if v is None:
        return ""
    raw = getattr(v, "raw", "") or ""
    if raw:
        return raw
    kind = getattr(getattr(v, "kind", None), "value", "")
    return "none" if kind == "none" else str(getattr(v, "value_key", lambda: "")())


def _line_no(text: str, offset: int) -> int:
    return text.count("\n", 0, max(0, offset)) + 1


class _Doc:
    """One passage's place in its document: the document line range of every one of its lines (found in order from the passage start)."""

    def __init__(self, text: Optional[str], start: int):
        self.text, self.start = text, start

    def ranges(self, lines: Sequence[Line]) -> Dict[str, Tuple[int, int, int, int]]:
        out: Dict[str, Tuple[int, int, int, int]] = {}
        if not self.text or self.start < 0:
            return out
        cur = self.start
        for ln in lines:
            probe = ln.text.strip()
            if not probe:
                continue
            at = self.text.find(probe, cur)
            if at < 0:
                continue
            end = at + len(probe)
            out[ln.id] = (at, end, _line_no(self.text, at), _line_no(self.text, max(at, end - 1)))
            cur = end
        return out


def _evidence(fact: Any, ref: str) -> Any:
    for e in fact.evidence:
        if e.ref == ref:
            return e
    return None


# Every line label, fact record, sentence, added clause and export entry below is derived from ONE thing: the verdict of the shared
# validator on the authoritative decision (decision_adapter.present). A current figure comes only from ``Verdict.value``
# (runtime-contracts ``presentable_value``); labels come only from the decision's entries bound to its fact and resolution version.
# Nothing here reads a fact's status or value (tests/test_contract_facts_consumer.py guards it).

_LABEL_WORDS = {
    "superseded": "replaced by a later document; not the current value",
    "not_currently_applicable": "history: not currently applicable",
    "candidate": "a candidate, not a current value",
    "conditional": "depends on a condition the documents do not say was met; no single value applies",
    "conflicted": "the documents change this differently and nothing in them says which prevails",
    "unresolved": "a change may apply to this; which provision it changes cannot be told",
    "incomplete": "withheld: a document of this contract was not analysed completely",
    "not_stated": "not a checked statement of the current value",
}


def _line_note(label_text: str, slot_label: str, verdict: Any, as_of: str) -> str:
    if label_text in ("in_force", "deleted"):
        return (f"{slot_label}: in force as of {as_of}: {verdict.value}" if label_text == "in_force"
                else f"{slot_label}: deleted; no value applies as of {as_of}")
    return f"{slot_label}: {_LABEL_WORDS.get(label_text, 'not a checked statement of the current value')}"


def _decision(verdict: Any) -> Dict[str, Any]:
    return (verdict.decision or {}) if verdict is not None else {}


def fact_sentence(f: Any, verdict: Any = None, as_of: str = "", reason: str = "", *, label: str = "") -> str:
    """The app's own sentence for one fact, from its verdict only. ``label``: the figure's name as the answer gives it (with its contract,
    coverage.Judgement.named); its slot label otherwise."""
    label = label or f.slot.label
    as_of = as_of or f.as_of
    if verdict is None or reason:
        return f"{label}: withheld as of {as_of}: {reason or 'no validated decision was given for it'}."
    d = _decision(verdict)
    if verdict.presentable:
        ctrl = [e for e in verdict.entries("citation") if e.get("label") in ("in_force", "deleted")]
        where = ""
        if ctrl:
            ev = _evidence(f, ctrl[0].get("ref"))
            sp = evidence_span(ev) if ev is not None else None
            where = f" (from {quoted(_file(sp[0]))})" if sp else ""
        conf = confirmation(f, verdict)
        if conf["state"] == "confirmed_by_person":
            where += " (a model's candidate, confirmed by a person)"
        if d.get("status") == "deleted":
            return f"{label}: deleted{where}; no value applies as of {as_of}."
        return f"{label}: in force as of {as_of}: {verdict.value}{where}."
    reasons = ", ".join(r for r in verdict.reasons) or "no current value is established"
    cands = []
    for e in verdict.entries("candidate"):
        ev = _evidence(f, e.get("ref"))
        sp = evidence_span(ev) if ev is not None else None
        v = (e.get("value") or {}).get("raw") if isinstance(e.get("value"), dict) else None
        if v:
            cands.append(f"{v}" + (f" (from {quoted(_file(sp[0]))})" if sp else ""))
    tail = f" Candidates, not current values: {'; '.join(cands)}." if cands else ""
    return f"{label}: no current value is given as of {as_of} ({reasons}).{tail}"


def _wire(obj: Any) -> Any:
    """A contract object's own wire form, unchanged (None when the contract version in use has no such field)."""
    if obj is None:
        return None
    to_dict = getattr(obj, "to_dict", None)
    return to_dict() if callable(to_dict) else obj


def _evidence_summary(e: Any) -> Dict[str, Any]:
    """Where an evidence item was read and how it was verified (never its status or value: those come from the decision)."""
    sp = evidence_span(e)
    return {"confirmation": _wire(getattr(e, "confirmation", None)),
            "ref": e.ref, "role": e.role.value, "verification": e.verification.value,
            "extractor": {"kind": e.extractor.kind.value, "id": e.extractor.id, "version": e.extractor.version},
            "file": sp[0] if sp else "", "effective_from": e.effective_from,
            "registration": getattr(getattr(e, "scope", None), "subject", ""), "source_version": getattr(e, "source_version", ""),
            "content_hash": getattr(e, "content_hash", ""), "span": {"locator": e.span.locator, "quote_hash": getattr(e.span, "quote_hash", "")},
            # where its controlling text lies (v2: the authority for its position; offsets only, never the text, which states the value)
            **({"text": {"start": e.text.start, "end": e.text.end}} if getattr(e, "text", None) is not None else {})}


def confirmation(f: Any, verdict: Any = None) -> Dict[str, Any]:
    """The confirmation state of a fact, from its decision: ``awaiting_confirmation`` when the decision is withheld waiting for a
    person (reason ``proposed_only`` or ``unconfirmed``) and lists model candidates; ``confirmed_by_person`` when the decision applied
    confirmations (its ``confirmations`` entries = the bindings it was resolved from); ``not_needed`` otherwise."""
    d = _decision(verdict)
    if verdict is not None and verdict.entries("confirmation"):
        return {"state": "confirmed_by_person", "bindings": [e.get("ref") for e in verdict.entries("confirmation")]}
    reasons = set(d.get("reasons") or ())
    models = [e for e in (verdict.entries("candidate") if verdict is not None else [])
              if (lambda ev: ev is not None and ev.extractor.kind.value == "model")(_evidence(f, e.get("ref")))]
    if reasons & {"proposed_only", "unconfirmed"} and models:
        return {"state": "awaiting_confirmation", "proposed": [
            {**_evidence_summary(_evidence(f, e.get("ref"))), "value": (e.get("value") or {}).get("raw") if isinstance(e.get("value"), dict) else None}
            for e in models]}
    return {"state": "not_needed"}


def fact_record(f: Any, verdict: Any = None, reason: str = "", analysis: Any = None) -> Dict[str, Any]:
    """THE record of one fact every consumer receives, derived from its verdict (and the fact only for its slot, gaps, analysis and where
    its evidence was read). ``reason``: why the app withholds a figure the verdict would allow (a person's confirmation that no longer
    holds). A fact with no verdict is withheld."""
    d = _decision(verdict)
    ok = bool(verdict is not None and verdict.presentable and not reason)
    return {"slot": f.slot.label, "slot_ref": f.slot.ref, "fact_ref": f.slot.ref, "resolution_version": d.get("resolution_version"),
            "status": d.get("status") if verdict is not None else None, "as_of": f.as_of,
            "presentable": ok, "may_present_value_as_current": ok, "value": verdict.value if ok else None,
            "value_wire": d.get("value") if ok else None,
            "withheld_reason": reason or ("" if verdict is not None else "no validated decision"),
            "reasons": list(verdict.reasons) if verdict is not None else ["missing_decision"],
            "uncertainty": [r for r in (verdict.reasons if verdict is not None else ())],
            "analysis_complete": d.get("analysis_complete"),
            "documents": list((d.get("inputs") or {}).get("documents") or []), "verifier_version": (d.get("inputs") or {}).get("verifier_version", ""),
            "candidates": verdict.entries("candidate") if verdict is not None else [],
            "history": verdict.entries("history") if verdict is not None else [],
            "citations": verdict.entries("citation") if verdict is not None else [],
            "confirmations": verdict.entries("confirmation") if verdict is not None else [],
            "confirmation": confirmation(f, verdict) if not reason else {"state": "invalidated", "reason": reason},
            "gaps": list(f.gaps), "analysis": analysis if analysis is not None else _wire(getattr(f, "analysis", None)),
            "completeness": {**f.completeness.to_dict(), "reasons": list(f.completeness.gaps)},
            "evidence": [_evidence_summary(e) for e in f.evidence]}


def withheld_record(f: Any, reason: str) -> Dict[str, Any]:
    """The record of a fact withheld because a part the app could not read may bear on it (coverage.py): its slot and why, nothing that
    states or implies its value (no decision, candidate, history, citation, confirmation or evidence span)."""
    return {"slot": f.slot.label, "slot_ref": f.slot.ref, "fact_ref": f.slot.ref, "resolution_version": None, "status": None, "as_of": f.as_of,
            "presentable": False, "may_present_value_as_current": False, "value": None, "value_wire": None,
            "withheld_reason": reason, "reasons": ["access_incomplete"], "uncertainty": [], "analysis_complete": None, "documents": [],
            "verifier_version": "", "candidates": [], "history": [], "citations": [], "confirmations": [],
            "confirmation": {"state": "withheld", "reason": "access_incomplete"}, "gaps": [], "analysis": None,
            "completeness": {"reasons": ["access_incomplete"]}, "evidence": []}


#: The issuer of persons' confirmations (agentic_os/knowledge/confirmations.py ``LocalConfirmationBackend``); the app sets it when it mounts
#: the confirmation routes. None: no confirmation issued here can be verified, so a figure that rests on one is withheld.
CONFIRMATIONS: Any = None
#: Context Runtime's source verifier (P5: does the evidence re-ground in its registered document version?), for a caller that has no
#: document text of its own. None: only the text this app indexed can verify evidence, and without it nothing rests on a confirmation.
SOURCE_VERIFIER: Any = None
_WHY = {"document_changed": "a document of this contract changed since the person confirmed the model's figure",
        "verifier_changed": "the verifier changed since the person confirmed the model's figure",
        "candidate_gone": "the confirmed proposal is no longer among the documents' facts",
        "binding_changed": "what the person confirmed is not what the documents show now",
        "no_record": "no confirmation by a person is recorded for it here"}


def _current_binding(f: Any, v: Any, texts: Dict[Any, str]) -> Optional[str]:
    """The binding recomputed from the CURRENT evidence the confirmation rests on, after verifying that evidence against its source: the
    document as indexed now has the evidence's content version (sha256 of its text) and the span re-grounds in it. None: it does not."""
    import hashlib
    from .confirmations import rc_binding, relation_of
    d = _decision(v)
    inputs = d.get("inputs") or {}
    value = d.get("value")
    ev = next((e for e in f.evidence if e.role.value == "controlling" and e.verification.value == "verified_human"), None)
    if ev is None or value is None:
        return None
    sp = evidence_span(ev)
    text = texts.get((ev.scope.subject, sp[0])) if sp else None
    if text is None and SOURCE_VERIFIER is not None:
        if not SOURCE_VERIFIER(ev):                             # Context Runtime's source verifier attests the evidence (P5)
            return None
    elif not text or hashlib.sha256(text.encode("utf-8")).hexdigest() != ev.source_version or not (0 <= sp[1] < sp[2] <= len(text)) \
            or not ev.span.matches(text[sp[1]:sp[2]]):
        return None
    conf = getattr(ev, "confirmation", None)                   # the documents and verifier the person's record bound
    return rc_binding(slot=f.slot, item=ev, relation=relation_of(f, ev.ref),
                      verifier_version=getattr(conf, "verifier_version", None) or inputs.get("verifier_version", ""),
                      documents=list(getattr(conf, "documents", ()) or ()) or inputs.get("documents") or [])


_WHY["confirmation_mismatch"] = "the person's confirmation it rests on is not one this app issued and signed over the current evidence"
_WHY.update({
    "confirmation_replayed": "the person's confirmation it rests on was given for something else",
    "confirmation_revoked": "the person's confirmation it rests on was withdrawn",
    "confirmation_superseded": "a later decision by a person replaced the confirmation it rests on",
    "confirmation_unauthorised": "the person who confirmed it was not allowed to decide for this contract",
})


def _confirmation_obj(f: Any, binding: Any) -> Any:
    """The person's record (``HumanConfirmation``) with ``binding`` as the fact's evidence carries it, or None."""
    for ev in getattr(f, "evidence", ()) or ():
        c = getattr(ev, "confirmation", None)
        if c is not None and getattr(c, "binding", None) == binding:
            return c
    return None


def _confirmation_of(f: Any, binding: Any) -> Optional[Dict[str, Any]]:
    """The person's confirmation with ``binding`` as the fact's evidence carries it (None: only the binding is known)."""
    for ev in getattr(f, "evidence", ()) or ():
        c = getattr(ev, "confirmation", None)
        if c is not None and getattr(c, "binding", None) == binding:
            return c.to_dict() if hasattr(c, "to_dict") else None
    return None


def person_confirmation_failures(presented: Any, ctx: Any, texts: Optional[Dict[Any, str]] = None, verifier: Any = None) -> Dict[str, str]:
    """Re-verify, at use, every person's confirmation a presentable decision applied (its ``confirmations`` entries): each must be issued
    and signed here over a binding that recomputes from the current, source-verified evidence. Slot ref -> the reason class why not."""
    out: Dict[str, str] = {}
    if presented is None or presented.withheld_all:
        return out
    for ref, v in presented.verdicts.items():
        if not v.presentable:
            continue
        f = ctx.fact(ref)
        for e in v.entries("confirmation"):
            current = _current_binding(f, v, texts or {}) if f is not None else None
            if verifier is not None:                           # the caller's approvals check (from_response(confirmation_verifier=))
                conf = _confirmation_obj(f, e.get("ref"))
                try:
                    ok = conf is not None and verifier(conf, e.get("ref")) is True
                except Exception:                              # noqa: BLE001
                    ok = False
                why = "" if ok and current == e.get("ref") else "confirmation_mismatch"
            elif CONFIRMATIONS is None:
                why = "confirmation_mismatch"
            else:
                try:
                    why = CONFIRMATIONS.binding_holds(ref, e.get("ref"), v, current, confirmation=_confirmation_of(f, e.get("ref")))
                except Exception:                              # noqa: BLE001 - unreadable or damaged records: nothing rests on them
                    why = "confirmation_mismatch"
            if why:
                out[ref] = why if why in _WHY else "confirmation_mismatch"
                break
    return out


def _scope() -> Dict[str, str]:
    from .facts import DOCUMENT_ANSWERS_SCOPE
    return DOCUMENT_ANSWERS_SCOPE


def unavailable(err: FactsUnavailable) -> Rendered:
    r = Rendered(all_withheld=True, unavailable=err.reason)
    r.fact_lines = [UNAVAILABLE_WITHHELD.format(why=err.words)]
    return r


WITHHELD_ALL_WORDS = {
    "unsupported_version": "this version of the app does not have a validated decision for the facts of your documents",
    "malformed": "the facts of your documents did not pass the shared contract checks",
}


def render(resolution: Resolution, passages: Sequence[Any], shown: Optional[Dict[int, Sequence[Line]]] = None,
           sources: Optional[Dict[str, Tuple[str, str]]] = None, question: str = "") -> Rendered:
    """Render ``resolution`` for ``passages`` from the verdicts on its authoritative decisions only. ``shown``: per passage number, the
    lines to quote (the model's choice); None quotes every line of every passage (closest passages, ``knowledge.search``). ``sources``:
    registration id -> (source id, source name), for the clauses the app adds.

    * a response the shared validator withholds as a whole (``withheld_all``, including an answer without decisions): nothing is quoted;
    * a line that states a fact is shown only with the label the fact's decision gives its evidence; a line of a fact without a usable
      decision, or whose evidence the decision does not label, is withheld;
    * a current figure is shown only where the verdict is presentable; history is labelled not currently applicable."""
    from . import decision_adapter
    ctx = resolution.context
    presented = resolution.presented
    envelope = resolution.envelope
    if not getattr(resolution, "from_response", False):        # every surface goes through facts.from_response: nothing else renders
        presented = decision_adapter.Presented("malformed", {}, envelope if isinstance(envelope, dict) else None)
    held = tuple(getattr(resolution, "withheld_for", ()) or ())
    if held:
        # a folder with a part that was not read: none of its passages is quoted (KN-5); what that part may bear on is judged below
        passages = [p for p in passages if getattr(p, "registration_id", "") not in held]
    judgement = getattr(resolution, "judgement", None)
    # owner decision D6: a figure that a part the app could not read may bear on (coverage.py, THE RELEVANCE RULE) is withheld, and shown
    # nowhere: no value, no decision, no envelope, no candidate or history entry, no line that states it
    affected: Dict[str, str] = {ref: judgement.reason(ref) for ref in judgement.withheld} if judgement is not None else {}
    cut = None
    if affected and ctx is not None:
        everything = not [f for f in ctx.facts if f.slot.ref not in affected]
        whole = presented.withheld_all if presented is not None and presented.withheld_all else None
        cut = None if (everything or whole) else kept_response(resolution, presented, set(affected))
    if cut is not None:
        # the figures this answer keeps, with their checked decisions: the response cut down to them and checked again (kept_response)
        envelope, presented = cut
        out = Rendered(context=dict(envelope["context"]), envelope=envelope, verdicts=presented.public(), facts_withheld_for=list(held))
    elif affected and ctx is not None:
        # every figure withheld, or the cut-down response did not check out as the whole one did: no envelope, and no decision for any
        kept = {ref: v for ref, v in ((presented.public() if presented is not None else {}).get("facts") or {}).items() if ref not in affected}
        out = Rendered(context={"as_of": ctx.as_of, "snapshot_id": getattr(ctx, "snapshot_id", "")}, envelope=None,
                       verdicts={"withheld_all": whole or ("not_indexed" if everything else None), "facts": {} if (everything or whole) else kept},
                       facts_withheld_for=list(held))
    else:
        out = Rendered(context=ctx.to_dict() if ctx is not None else None, envelope=envelope,
                       verdicts=(presented.public() if presented is not None else None), facts_withheld_for=list(held))
    if judgement is not None and judgement.parts and ctx is not None:
        out.coverage = judgement.public({f.slot.ref: f.slot.label for f in ctx.facts})
    as_of = ctx.as_of if ctx is not None else ""
    if ctx is None or presented is None or presented.withheld_all:
        why = (presented.withheld_all if presented is not None else "unsupported_version") or "malformed"
        out.all_withheld, out.unavailable = True, why
        out.fact_lines = [UNAVAILABLE_WITHHELD.format(why=WITHHELD_ALL_WORDS.get(why, why))]
        for f in (ctx.facts if ctx is not None and not held else ()):
            out.facts.append(fact_record(f, None, WITHHELD_ALL_WORDS.get(why, why)))
        return out
    def named(f: Any) -> str:                                   # D6: each figure with its contract, so two of one name are told apart
        return judgement.named(f.slot.ref, f.slot.label) if judgement is not None and judgement.parts else f.slot.label
    stale = person_confirmation_failures(presented, ctx, resolution.texts, getattr(resolution, "confirmation_verifier", None))
    env_analysis = {}
    for fw in ((envelope or {}).get("context") or {}).get("facts") or []:
        if isinstance(fw, dict) and isinstance(fw.get("slot"), dict):
            env_analysis[f"{fw['slot'].get('family')}#slot:{fw['slot'].get('key')}"] = fw.get("analysis")
    # where each fact's evidence lies (its own spans): lines are placed by these and labelled only by the decision's entries for them
    spans: Dict[Tuple[str, str], List[Tuple[int, int, str, str]]] = {}
    for f in ctx.facts:
        for e in f.evidence:
            sp = evidence_span(e)
            if sp is not None:
                spans.setdefault((e.scope.subject, sp[0]), []).append((sp[1], sp[2], f.slot.ref, e.ref))
    sources = dict(sources or {})
    shown_spans: List[Tuple[str, str, int, int]] = []
    not_current: List[str] = []
    total_lines = 0
    for p in passages:
        if p.registration_id and p.registration_id not in sources:
            sources[p.registration_id] = (p.source_id, p.source_name)
        every = lines_of(p)
        mine = sorted(shown.get(p.n, ()), key=lambda ln: ln.i) if shown is not None else every
        if not mine:
            continue
        text = resolution.texts.get((p.registration_id, p.path))
        ranges = _Doc(text, p.start).ranges(every)
        statuses: List[Dict[str, Any]] = []
        parts: List[str] = []
        kept: List[Line] = []
        prev_i = None
        for ln in mine:
            total_lines += 1
            rng = ranges.get(ln.id)
            doc_spans = spans.get((p.registration_id, p.path), [])
            if rng is not None:
                hits = [(slot, ref) for x, y, slot, ref in doc_spans if x < rng[1] and rng[0] < y]
            else:                                               # a line that cannot be placed: judged by every fact its passage states
                hits = [(slot, ref) for x, y, slot, ref in doc_spans if x < p.end and p.start < y]
            labels: Optional[list] = []
            for slot, ref in dict.fromkeys(hits):
                v = presented.verdict(slot)
                label = v.label_of(ref) if v is not None else None
                f = ctx.fact(slot)
                if v is None or label is None or f is None or slot in stale or slot in affected or label == "incomplete":
                    labels = None                               # no usable decision labels this evidence: the line is withheld
                    break
                labels.append((f, v, label, ref))
            if labels is None:
                out.withheld_lines.append(ln.id)
                if not parts or parts[-1] != "[...]":
                    parts.append("[...]")
                prev_i = None
                continue
            if prev_i is not None and ln.i != prev_i + 1 and parts and parts[-1] != "[...]":
                parts.append("[...]")
            parts.append(ln.text)
            kept.append(ln)
            prev_i = ln.i
            if rng is not None:
                shown_spans.append((p.registration_id, p.path, rng[0], rng[1]))
            notes = []
            for f, v, label, ref in labels:
                notes.append({"slot": f.slot.label, "status": label, "ref": ref, "fact_ref": v.fact_ref,
                              "resolution_version": _decision(v).get("resolution_version"), "note": _line_note(label, named(f), v, as_of)})
                out.statuses[label] = out.statuses.get(label, 0) + 1
                if label in ("superseded", "not_currently_applicable", "candidate", "conditional", "conflicted", "unresolved"):
                    not_current.append(v.fact_ref)
            if notes:
                statuses.append({"line": ln.id, "statuses": notes})
        if not kept:
            continue
        d = p.public()
        whole = len(kept) == len(every) and not any(x == "[...]" for x in parts)
        if not whole:
            d["passage"] = "\n\n".join(parts)
            d["excerpt"] = True
        else:
            d["excerpt"] = False
        d["lines"] = [ln.id for ln in kept]
        if statuses:
            d["line_status"] = statuses
        out.citations.append(d)
    out.all_withheld = total_lines > 0 and len(out.withheld_lines) == total_lines
    if out.all_withheld and (held or affected):                 # what could not be read is why nothing is quoted
        out.unavailable = "not_indexed"

    qwords = {w for w in _WORDS.findall((question or "").casefold()) if len(w) >= 4}

    def priority(f: Any) -> int:
        if f.slot.ref in not_current:
            return 0
        if qwords & {w for w in _WORDS.findall(f.slot.label.casefold()) if len(w) >= 4}:
            return 1
        return 2
    for f in sorted(ctx.facts, key=priority):
        if f.slot.ref in affected:                              # D6: only that it is withheld, and why; nothing of its value
            out.facts.append(withheld_record(f, affected[f.slot.ref]))
            out.fact_lines.append(fact_sentence(f, None, as_of, affected[f.slot.ref], label=named(f)))
            continue
        v = presented.verdict(f.slot.ref)
        cls = stale.get(f.slot.ref, "")
        reason = _WHY.get(cls, "") or ("" if v is not None else "no validated decision was given for it")
        rec = fact_record(f, v, _WHY.get(cls, ""), env_analysis.get(f.slot.ref))
        if cls:
            rec["reasons"] = sorted(set(rec["reasons"]) | {cls})
            rec["confirmation"]["reason"] = cls
        out.facts.append(rec)
        out.fact_lines.append(fact_sentence(f, v, as_of, reason, label=named(f)))
        if v is None or f.slot.ref in stale:
            continue
        if v.presentable and f.slot.ref in not_current:
            out.override_prevented += 1
        # the clauses that decide it: for a figure shown as current, the citations the decision labels in force (and a set-by-reference's
        # source); for a withheld one, its labelled candidates. Never history as current.
        if v.presentable:
            wanted = [(e, e.get("label")) for e in v.entries("citation") if e.get("label") in ("in_force", "deleted")]
            wanted += [(e, "reference") for e in v.entries("citation") if (lambda ev: ev is not None and ev.role.value == "reference")(_evidence(f, e.get("ref")))]
        else:
            wanted = [(e, "candidate") for e in v.entries("candidate")]
        for e, label in wanted:
            if out.added >= MAX_ADDED or priority(f) > 1:
                break
            ev = _evidence(f, e.get("ref"))
            sp = evidence_span(ev) if ev is not None else None
            if sp is None:
                continue
            path, a, b = sp
            reg = ev.scope.subject
            if any(r == reg and q == path and a < y and x < b for r, q, x, y in shown_spans):
                continue                                         # already quoted
            if any(x < b and a < y for x, y, slot, _ref in spans.get((reg, path), []) if slot in affected):
                continue                                         # it would quote the evidence of a figure withheld for what was not read
            text = resolution.texts.get((reg, path))
            if not text or not (0 <= a < b <= len(text)):
                continue
            quote = text[a:b]
            if not ev.span.matches(quote):                      # re-grounding: the clause is exactly what the fact was read from
                continue
            sid, sname = sources.get(reg, ("", ""))
            first, last = _line_no(text, a), _line_no(text, b - 1)
            loc = f"{path}:{first}" + (f"-{last}" if last != first else "")
            out.added_locators.append(loc)
            note = (f"{named(f)}: in force as of {as_of}: {v.value}, the value this clause states" if label == "reference"
                    else _line_note(label, named(f), v, as_of))
            out.citations.append({"source": sname, "source_id": sid, "locator": loc, "passage": quote[:QUOTE_MAX], "excerpt": len(quote) > QUOTE_MAX,
                                  "added_by_app": True, "why": "controlling" if v.presentable else "candidate",
                                  "line_status": [{"line": "", "statuses": [{"slot": f.slot.label, "status": e.get("label") if label == "reference" else label, "ref": e.get("ref"),
                                                                             "fact_ref": v.fact_ref, "resolution_version": _decision(v).get("resolution_version"),
                                                                             "note": note}]}]})
            shown_spans.append((reg, path, a, b))
            out.added += 1
    return out


def kept_response(resolution: Resolution, presented: Any, withheld: set) -> Optional[Tuple[Dict[str, Any], Any]]:
    """Owner decision D6, a figure withheld beside figures kept: the response envelope (``aos.resolution-response/v1``) cut down to the
    kept figures, with nothing at all of a withheld one, and the shared checks' verdicts on it. None when it cannot be made or does not
    check out exactly as the whole response did: the answer then carries no envelope (a screen shows no kept figure as current), and its
    text states the kept figures from the whole response's verdicts, as before this change.

    What is dropped: each withheld figure's fact (``context.facts``), its decision (``decisions``), its verdict, its line annotations, and
    every passage of a document its evidence is in (a passage's ``quote_hash`` is a hash of text that may state the figure), with the
    other annotations of such a passage (an annotation must name a passage of its context). Whatever the producer sent, a cut that still
    holds the withheld figure's fact ref anywhere, or any of its evidence refs, locators, hashes, clause texts or raw values that no kept
    fact rests on too (anywhere but members that hold only fixed words or dates), and a kept decision with an entry not bound to it, are
    refused. The context's identity (``snapshot_id``,
    ``as_of``, ``reader_scope``) and its gaps are kept as they are (they name documents, never a figure); its document analysis keeps the
    documents what is kept rests on, against which a kept decision is checked.

    Integrity: nothing is re-signed or re-hashed, and nothing needs to be. The response has no digest over the whole; each decision's
    ``resolution_version`` is sha256 over its own canonical ``{contract_version, fact_ref, as_of, snapshot_id, inputs}``, which dropping
    other decisions leaves unchanged, and ``snapshot_id`` names the graph snapshot, not the list of facts. The cut-down response is checked
    again, in full, by the same shared checks (runtime-contracts ``present()`` under the same approved verifier and approvals check,
    :func:`facts.present_again`); it is used only when they withhold nothing as a whole and give every kept figure exactly the verdict
    the whole response gave it (presentable, value, reasons, resolution version), and no figure besides."""
    import copy

    from .decision_adapter import slot_ref_of
    from .facts import present_again
    env = resolution.envelope
    if not isinstance(env, dict) or presented is None or presented.withheld_all or not isinstance(env.get("context"), dict):
        return None
    try:
        ctx = env["context"]
        facts_w, decisions = ctx.get("facts"), env.get("decisions")
        if not isinstance(facts_w, list) or not isinstance(decisions, list) or not isinstance(ctx.get("passages"), list) \
                or not isinstance(ctx.get("line_annotations"), list):
            return None
        refs = [slot_ref_of(fw) for fw in facts_w]     # a fact whose figure cannot be told: nothing is cut (fail closed)
        if any(not isinstance(d, dict) or not isinstance(d.get("fact_ref"), str) for d in decisions):
            return None
        anns = [a for a in ctx["line_annotations"] if isinstance(a, dict)]
        if len(anns) != len(ctx["line_annotations"]):
            return None
        # the documents a withheld figure rests on: every passage of one is dropped (a passage's quote_hash is a hash of its text, which may
        # state the figure, and Context Runtime annotates only the lines that state a value)
        # (both keyed on (source_id, source_version), as runtime-contracts' check_annotation matches them)
        docs = {(str(e.get("source_id") or ""), str(e.get("source_version") or ""))
                for fw, ref in zip(facts_w, refs) if ref in withheld for e in (fw.get("evidence") or []) if isinstance(e, dict)}
        gone = {a.get("passage_id") for a in anns if a.get("slot") in withheld}
        gone |= {p.get("id") for p in ctx["passages"] if isinstance(p, dict)
                 and (str(p.get("source_id") or ""), str(p.get("source_version") or "")) in docs}
        cut_ctx = dict(ctx)
        cut_ctx["facts"] = [copy.deepcopy(fw) for fw, ref in zip(facts_w, refs) if ref not in withheld]
        cut_ctx["passages"] = [copy.deepcopy(p) for p in ctx["passages"] if not (isinstance(p, dict) and p.get("id") in gone)]
        cut_ctx["line_annotations"] = [dict(a) for a in anns if a.get("slot") not in withheld and a.get("passage_id") not in gone]
        for k in ("reader_scope", "gaps"):
            cut_ctx[k] = copy.deepcopy(ctx[k])
        # the document analysis: only the documents what is kept rests on (a kept fact's evidence or analysis, a kept decision's inputs, a
        # kept passage); the shared checks below confirm that is enough
        kept_f = cut_ctx["facts"]
        need = {str(e.get("source_version") or "") for fw in kept_f for e in (fw.get("evidence") or []) if isinstance(e, dict)}
        need |= {str(d.get("source_version") or "") for fw in kept_f for d in ((fw.get("analysis") or {}).get("documents") or [])
                 if isinstance(d, dict)}
        need |= {str(v) for d in decisions if d["fact_ref"] not in withheld for v in ((d.get("inputs") or {}).get("documents") or [])}
        need |= {str(p.get("source_version") or "") for p in cut_ctx["passages"] if isinstance(p, dict)}
        cut_ctx["analysis"] = [copy.deepcopy(a) for a in (ctx.get("analysis") or []) if isinstance(a, dict) and str(a.get("source_version") or "") in need]
        cut = {**{k: v for k, v in env.items() if k not in ("context", "decisions")}, "context": cut_ctx,
               "decisions": [copy.deepcopy(d) for d in decisions if d["fact_ref"] not in withheld]}
        # nothing of a withheld figure, whatever the producer sent: not its fact ref anywhere (an entry of a kept decision that names it
        # included), and none of its evidence refs, locators, hashes, clause texts or raw values, unless a kept fact rests on the same
        held_w = [fw for fw, ref in zip(facts_w, refs) if ref in withheld] + [d for d in decisions if d["fact_ref"] in withheld]
        own = _leaves([fw for fw, ref in zip(facts_w, refs) if ref not in withheld], _RESIDUE_KEYS)
        # (its fact refs anywhere; its evidence and values anywhere but in members that hold only fixed words or dates, so a status word
        # such as "deleted" or a date there is never mistaken for one)
        if _leaves([cut], None) & set(withheld) or _leaves_except([cut], _FIXED_WORD_KEYS) & (_leaves(held_w, _RESIDUE_KEYS) - own):
            return None
        # every entry of a kept decision is bound to it: an entry of another figure (which the shared checks would drop unread) is not sent
        for d in cut["decisions"]:
            for k in ("citations", "candidates", "history", "confirmations"):
                for e in d.get(k) or []:
                    if not isinstance(e, dict) or e.get("fact_ref") != d["fact_ref"] or e.get("resolution_version") != d.get("resolution_version"):
                        return None
        again = present_again(resolution, cut)
        if again.withheld_all is not None:
            return None
        want = {ref: v for ref, v in presented.verdicts.items() if ref not in withheld}
        if set(again.verdicts) != set(want):
            return None
        for ref, v in want.items():
            w = again.verdicts[ref]
            if (w.presentable, w.value, tuple(w.reasons), (w.decision or {}).get("resolution_version")) != \
                    (v.presentable, v.value, tuple(v.reasons), (v.decision or {}).get("resolution_version")):
                return None
    except Exception:                                          # noqa: BLE001 - what cannot be cut and checked is not sent: fail closed
        return None
    return cut, again


#: the members of a fact or decision that point to or state its figure: what of a withheld one may not remain in a cut-down response
_RESIDUE_KEYS = frozenset({"ref", "fact_ref", "locator", "quote_hash", "content_hash", "text", "raw"})


#: members that hold only fixed words or dates (a withheld figure's "deleted" or its date may equal one of them without being it)
_FIXED_WORD_KEYS = frozenset({"status", "role", "kind", "verification", "label", "schema", "contract_version", "as_of", "signed",
                              "effective_from", "applies_from", "date", "reasons", "uncertainty", "analysed_at"})


def _leaves_except(objs: Any, keys: frozenset) -> set:
    """Every string in ``objs`` (nested) but those held under one of ``keys``."""
    out: set = set()
    stack: List[Tuple[Any, Optional[str]]] = [(objs, None)]
    while stack:
        o, k = stack.pop()
        if isinstance(o, dict):
            stack.extend((v, kk) for kk, v in o.items())
        elif isinstance(o, (list, tuple)):
            stack.extend((v, k) for v in o)
        elif isinstance(o, str) and k not in keys:
            out.add(o)
    return out


def _leaves(objs: Any, keys: Optional[frozenset]) -> set:
    """Every string in ``objs`` (nested), or only those held under one of ``keys``."""
    out: set = set()
    stack: List[Tuple[Any, Optional[str]]] = [(objs, None)]
    while stack:
        o, k = stack.pop()
        if isinstance(o, dict):
            stack.extend((v, kk) for kk, v in o.items())
        elif isinstance(o, (list, tuple)):
            stack.extend((v, k) for v in o)
        elif isinstance(o, str) and (keys is None or k in keys):
            out.add(o)
    return out


def resolve_and_render(indexer: Any, readable: Sequence[Tuple[Any, str, str, str]], question: str, passages: Sequence[Any],
                       shown: Optional[Dict[int, Sequence[Line]]] = None, *, scope: Any = None) -> Tuple[Optional[Resolution], Rendered]:
    """``facts.resolve`` then :func:`render`, for a consumer. ``readable``: ``(session, project_id, source_id, source_name)``. A failure to
    resolve renders as everything withheld, with the reason (fail closed).

    ``scope`` (coverage.Scope: ``readable``, the registered folders the reader can no longer read, and where each folder is): what could
    not be read is judged against every resolved fact (owner decision D6, coverage.py). Without it, only the files ``readable`` did not
    read are known, and with no place on disk for them every fact they may bear on is withheld (fail closed)."""
    from dataclasses import replace

    from . import coverage, facts
    if scope is None:
        scope = coverage.Scope(readable=list(readable), project=readable[0][1] if readable else "")
    try:
        res = facts.resolve(indexer, [(s, p, i) for s, p, i, _n in readable], question, passages)
    except FactsUnavailable as e:
        res = _read_in_full_only(indexer, readable, question, passages, e)
        if res is None:
            return None, unavailable(e)
    if res.context is not None:
        judged = coverage.judge_or_withhold(res.context.facts, indexer, scope)
        if judged.parts:
            res = replace(res, judgement=judged)
    names = {}
    for _s, pid, sid, name in readable:
        fi = indexer.facts_of(pid, sid) if hasattr(indexer, "facts_of") else None
        if fi is not None:
            names[fi.registration_id] = (sid, name)
    return res, render(res, passages, shown, names, question)


def _read_in_full_only(indexer: Any, readable: Sequence[Tuple[Any, str, str, str]], question: str, passages: Sequence[Any],
                       err: FactsUnavailable) -> Optional[Resolution]:
    """When the scope failed only because some registrations have a file that was not read: the resolution of the registrations read in
    full, marked ``withheld_for`` the others (their passages are not quoted and no fact is shown, see :func:`render`). None otherwise (the
    whole answer stays withheld): another reason, no registration read in full, no passage of one, or the smaller scope fails too."""
    from dataclasses import replace
    from . import facts
    if err.reason != "not_indexed":
        return None
    clean, held, held_ids = facts.split_unread(indexer, readable)
    if not held or not clean:
        return None
    kept = [p for p in passages if getattr(p, "registration_id", "") not in set(held_ids)]
    if not kept:
        return None
    try:
        res = facts.resolve(indexer, [(s, p, i) for s, p, i, _n in clean], question, kept)
    except FactsUnavailable:
        return None
    return replace(res, withheld_for=tuple(held_ids))
