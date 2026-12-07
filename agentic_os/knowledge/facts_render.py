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
from .facts import FactsUnavailable, Resolution, span_of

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
    withheld_lines: List[str] = field(default_factory=list)      # line ids ("1.2") not shown
    added: int = 0
    added_locators: List[str] = field(default_factory=list)
    override_prevented: int = 0
    statuses: Dict[str, int] = field(default_factory=dict)       # line status -> count of shown lines
    all_withheld: bool = False
    unavailable: str = ""

    def summary(self) -> Dict[str, Any]:
        ctx = self.context or {}
        return {"snapshot_id": ctx.get("snapshot_id", ""), "as_of": ctx.get("as_of", ""),
                # complete only as the contract says: every fact's completeness complete and no context-level gap (an unavailable folder)
                "complete": (bool(ctx) and not ctx.get("gaps") and not self.unavailable
                             and all(f["completeness"]["complete"] and (f.get("analysis") is None or f["analysis"].get("complete") is True) for f in self.facts)
                             and all(d.get("complete") is True for d in ctx.get("analysis") or [])),
                "analysis": list(ctx.get("analysis") or []),                     # the context's DocumentAnalysis records, unchanged
                "context_gaps": list(ctx.get("gaps") or []),
                "facts": self.facts, "withheld_lines": list(self.withheld_lines), "added_by_app": self.added,
                "added_locators": list(self.added_locators),
                "status_override_prevented": self.override_prevented, "line_statuses": dict(self.statuses),
                "unavailable": self.unavailable}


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


def _line_note(fact: Any, ann_status: Any, ref: str, as_of: str) -> str:
    """What the app says about ONE line that states ``fact``'s slot, from the line's status (never from its text)."""
    st = getattr(ann_status, "value", str(ann_status))
    label = fact.slot.label
    if st == "in_force":
        return f"{label}: in force as of {as_of}: {_value(fact.value)}"
    if st == "deleted":
        return f"{label}: deleted; no value applies as of {as_of}"
    if st == "superseded":
        e = _evidence(fact, ref)
        by = _evidence(fact, e.superseded_by) if e is not None and e.superseded_by else None
        if by is not None:
            sp = span_of(by.span.locator)
            when = f" from {by.effective_from}" if by.effective_from else ""
            return f"{label}: replaced by {_file(sp[0]) if sp else 'a later document'}{when}; not the current value"
        return f"{label}: replaced; not the current value"
    if st == "conditional":
        return f"{label}: depends on a condition your documents do not say was met; no single value applies"
    if st == "conflicted":
        return f"{label}: your documents change this differently and nothing in them says which prevails"
    if st == "unresolved":
        return f"{label}: a change may apply to this; which provision it changes cannot be told"
    if st == "incomplete":
        return f"{label}: withheld, a document of this contract was not read completely"
    return f"{label}: not a checked statement of the current value"


def fact_sentence(f: Any) -> str:
    """The app's own sentence for one resolved fact (structured fields only)."""
    st, label, as_of = f.status.value, f.slot.label, f.as_of
    if st in ("in_force", "deleted"):
        ctrl = [e for e in f.evidence if e.role.value == "controlling"]
        where = ""
        if ctrl:
            sp = span_of(ctrl[-1].span.locator)
            where = f" (from {quoted(_file(sp[0]))})" if sp else ""
        chain = " -> ".join(f"{_value(e.value) or s.op}" + (f" from {s.effective_from}" if s.effective_from else "")
                            for s in f.chain for e in [_evidence(f, s.change)] if e is not None)
        conf = confirmation(f)
        if conf["state"] == "confirmed_by_person":
            where += " (a model's candidate, confirmed by " + ", ".join(b["id"] for b in conf["by"]) + ")"
        head = (f"{label}: in force as of {as_of}: {_value(f.value)}{where}." if st == "in_force"
                else f"{label}: deleted{where}; no value applies as of {as_of}.")
        tail = f" Changes applied: {chain}." if chain else ""
        # (owner policy 2026-12-06: no in-force-with-caveat; a partial analysis withholds the figure, decided by the contract. The fact's
        # gaps stay in its record, unchanged.)
        return head + tail
    if st == "superseded":
        return f"{label}: replaced; no current value is stated in your documents (as of {as_of})."
    if st == "conditional":
        alts = "; ".join(f"{_value(a.value)}" + (f" from {a.applies_from}" if a.applies_from else "") for a in f.alternatives if a.value is not None)
        return (f"{label}: no single value as of {as_of}. A change applies only on a condition, and whether it happened is not stated in "
                f"your documents" + (f" (candidates: {alts})" if alts else "") + ".")
    if st == "conflicted":
        alts = "; ".join(_value(a.value) for a in f.alternatives if a.value is not None)
        return (f"{label}: no value is given as of {as_of}. Your documents change this differently and nothing in them says which "
                f"prevails" + (f" (candidates: {alts})" if alts else "") + ".")
    if st == "unresolved" and confirmation(f)["state"] == "awaiting_confirmation":
        props = [e for e in f.evidence if e.verification.value == "proposed" and e.extractor.kind.value == "model"]
        cand = "; ".join(f"{_value(e.value)} (from {quoted(_file(span_of(e.span.locator)[0]))})" for e in props
                         if e.value is not None and span_of(e.span.locator))
        return (f"{label}: no value is given as of {as_of}. A model proposed " + (cand or "a change") +
                "; it is not in force until a person confirms it.")
    if st == "unresolved":
        why = " ".join(f"{g[:1].upper()}{g[1:]}." for g in f.gaps[:3]) or "A change may apply to this; which provision it changes cannot be told."
        return f"{label}: no value is given as of {as_of}. {why}"
    if st == "incomplete":
        why = "; ".join(f.gaps[:3]) or "a document of this contract was not read completely"
        return f"{label}: withheld as of {as_of}: {why}."
    return ""


def _wire(obj: Any) -> Any:
    """A contract object's own wire form, unchanged (None when the contract version in use has no such field)."""
    if obj is None:
        return None
    to_dict = getattr(obj, "to_dict", None)
    return to_dict() if callable(to_dict) else obj


def _evidence_summary(e: Any) -> Dict[str, Any]:
    sp = span_of(e.span.locator)
    return {"confirmation": _wire(getattr(e, "confirmation", None)),        # runtime-contracts HumanConfirmation (person, at, binding, verifier version, documents)
            "ref": e.ref, "role": e.role.value, "status": e.status.value, "verification": e.verification.value,
            "extractor": {"kind": e.extractor.kind.value, "id": e.extractor.id, "version": e.extractor.version},
            "file": sp[0] if sp else "", "value": _value(e.value) if e.value is not None else None, "effective_from": e.effective_from,
            # where the item was read, so a person can be shown the exact sentence before confirming a model's proposal (D-A7)
            "registration": getattr(getattr(e, "scope", None), "subject", ""), "source_version": getattr(e, "source_version", ""),
            "span": {"locator": e.span.locator, "quote_hash": getattr(e.span, "quote_hash", "")}}


def confirmation(f: Any) -> Dict[str, Any]:
    """Whether a person confirmed what makes this fact, from the evidence's verification state (owner decision D-A7: a model-proposed figure
    is in force only after a named person confirms it). ``awaiting_confirmation``: a model proposed a value, nobody confirmed it, the value is
    withheld and the candidate is listed; ``confirmed_by_person``: a controlling item is ``verified_human``, with the confirming extractor's id
    and version (who and which confirmation); ``not_needed``: rule-verified only."""
    unc = {u.value for u in f.uncertainty}
    human = [e for e in f.evidence if e.role.value == "controlling" and e.verification.value == "verified_human"]
    if human:
        return {"state": "confirmed_by_person", "by": [{"id": e.extractor.id, "version": e.extractor.version, "ref": e.ref,
                                                        "confirmation": _wire(getattr(e, "confirmation", None))} for e in human]}
    # a model's proposal: an item a model extractor wrote that nobody verified (an unverified rule item, such as a change of an instrument whose
    # membership is not established, is an unresolved candidate, not a proposal waiting for a person)
    proposed = [e for e in f.evidence if e.verification.value == "proposed" and e.extractor.kind.value == "model"]
    analysis = _wire(getattr(f, "analysis", None)) or {}
    pending = [p for d in analysis.get("documents") or [] for p in d.get("pending_confirmations") or []]
    if "proposed_only" in unc or proposed or pending:
        return {"state": "awaiting_confirmation", "proposed": [_evidence_summary(e) for e in proposed], "pending": pending}
    return {"state": "not_needed"}


def fact_record(f: Any) -> Dict[str, Any]:
    """THE mapping from the runtime-contracts ``ResolvedFact`` shape to what every consumer receives (Sidekick, closest passages,
    ``knowledge.search``; nothing else in agentic-os reads a ResolvedFact's fields, so a change of the contract's shape is a change here).

    Status and value (only in force / deleted); the candidates of a withheld fact with their sources (never flattened into a bare
    "withheld", never a value); the uncertainty; the completeness exactly as the contract states it, with its reasons (a partial result is
    never reported complete); the confirmation state; the evidence with its verification state. Nothing here decides activation or
    completeness: Context Runtime and runtime-contracts do."""
    return {"slot": f.slot.label, "slot_ref": f.slot.ref, "status": f.status.value, "as_of": f.as_of,
            "value": _value(f.value) if f.status.value in ("in_force", "deleted") else None,
            "may_present_value_as_current": f.presents_value_as_current, "gaps": list(f.gaps),
            "uncertainty": [u.value for u in f.uncertainty],
            "completeness": {**f.completeness.to_dict(), "reasons": list(f.completeness.gaps)},
            # runtime-contracts FactAnalysis (reasons, documents, unresolved candidates, pending confirmations), carried unchanged
            "analysis": _wire(getattr(f, "analysis", None)),
            "candidates": [{"value": _value(a.value) if a.value is not None else None, "refs": list(a.refs), "basis": a.basis.value,
                            "applies_from": a.applies_from} for a in f.alternatives],
            "confirmation": confirmation(f),
            "evidence": [_evidence_summary(e) for e in f.evidence]}


#: The issuer of persons' confirmations (agentic_os/knowledge/confirmations.py ``LocalConfirmationBackend``); the app sets it when it mounts
#: the confirmation routes. None: no confirmation issued here can be verified, so a figure that rests on one is withheld.
CONFIRMATIONS: Any = None
_WHY = {"document_changed": "a document of this contract changed since the person confirmed the model's figure",
        "verifier_changed": "the verifier changed since the person confirmed the model's figure",
        "candidate_gone": "the confirmed proposal is no longer among the documents' facts",
        "binding_changed": "what the person confirmed is not what the documents show now",
        "no_record": "no confirmation by a person is recorded for it here"}


def person_confirmation_failures(ctx: Any, texts: Dict[Any, str]) -> Dict[str, str]:
    """Re-verify, at use, every person's confirmation a fact in force rests on (a controlling model item marked ``verified_human``): the
    record issued here must exist and still bind (documents, verifier, binding). Slot ref -> why not, for those that do not."""
    from .confirmations import binding_inputs
    out: Dict[str, str] = {}
    for f in ctx.facts:
        if f.status.value not in ("in_force", "deleted"):
            continue
        rec = None
        for e in f.evidence:
            if e.role.value == "controlling" and e.verification.value == "verified_human" and e.extractor.kind.value == "model":
                rec = rec or fact_record(f)
                current = binding_inputs(rec, e.ref, texts)
                if CONFIRMATIONS is None:
                    out[f.slot.ref] = _WHY["no_record"]
                    break
                if CONFIRMATIONS.valid_confirmation(f.slot.ref, e.ref, current) is None:
                    # the newest decision about this figure, whichever version of the proposal it was made on (a new document version
                    # gives the proposal a new ref): why it no longer holds
                    rows = [r for r in CONFIRMATIONS._all() if r.get("slot_ref") == f.slot.ref and r.get("decision") == "confirm"]
                    reason = CONFIRMATIONS.state(rows[-1], current).get("reason", "no_record") if rows else "no_record"
                    out[f.slot.ref] = _WHY.get(reason, _WHY["no_record"])
                    break
    return out


def _contract_has_analysis() -> bool:
    """Whether the runtime-contracts version in use defines a fact's analysis (runtime-contracts #55). From then on an absent analysis is a
    missing one, and a missing analysis is never complete."""
    try:
        from runtime_contracts.graph import resolved as RV
        import dataclasses
        return any(fl.name == "analysis" for fl in dataclasses.fields(RV.ResolvedFact))
    except Exception:                                          # noqa: BLE001
        return False


def decisions(ctx: Any, texts: Dict[Any, str]) -> Dict[str, Tuple[str, str]]:
    """THE decision every line label, fact record, added clause and sentence of a reply is derived from, per slot: ``(status, reason)``
    for the slots that may NOT be shown as the contract's status says, after the shared checks (``facts.validate_context`` ran before):

    * the contract's required analysis is absent or not complete (runtime-contracts #55; owner policy 2026-12-06: no in-force-with-caveat,
      an absent analysis is withheld) -> ``incomplete``: no value, no value lines;
    * a person's confirmation the figure rests on is not issued here or no longer binds -> ``unresolved``: no value, labelled.
    Slots not listed keep the contract's own status. Nothing here makes anything current; it only ever withholds."""
    out: Dict[str, Tuple[str, str]] = {}
    if _contract_has_analysis():
        for f in ctx.facts:
            if f.status.value not in ("in_force", "deleted"):
                continue
            a = _wire(getattr(f, "analysis", None))
            if a is None:
                out[f.slot.ref] = ("incomplete", "the analysis of this contract's documents is missing")
            elif a.get("complete") is not True:
                out[f.slot.ref] = ("incomplete", "the analysis of this contract's documents is not complete: " + ", ".join(a.get("reasons") or []))
    for slot, why in person_confirmation_failures(ctx, texts).items():
        out.setdefault(slot, ("unresolved", why))
    return out


def unavailable(err: FactsUnavailable) -> Rendered:
    r = Rendered(all_withheld=True, unavailable=err.reason)
    r.fact_lines = [UNAVAILABLE_WITHHELD.format(why=err.words)]
    return r


def render(resolution: Resolution, passages: Sequence[Any], shown: Optional[Dict[int, Sequence[Line]]] = None,
           sources: Optional[Dict[str, Tuple[str, str]]] = None, question: str = "") -> Rendered:
    """Render ``resolution`` for ``passages``. ``shown``: per passage number, the lines to quote (the model's choice); None quotes every
    line of every passage (closest passages, ``knowledge.search``). ``sources``: registration id -> (source id, source name), for the
    clauses the app adds.

    Which deciding clauses are added beside the quoted lines (at most ``MAX_ADDED``), in this order: first those of facts whose quoted
    lines are not current (superseded, or candidates), so a replaced figure is never quoted without the clause that replaced it; then
    those of facts the question names. Every fact is stated in the app's sentences whatever is added; the order only decides which
    clauses are quoted in full."""
    ctx = resolution.context
    out = Rendered(context=ctx.to_dict())
    as_of = ctx.as_of
    decided = decisions(ctx, resolution.texts)                  # slot ref -> (status, reason) where the reply may not follow the contract's status
    withheld = set(ctx.withheld_lines())
    anns: Dict[str, List[Any]] = {}
    for a in ctx.line_annotations:
        anns.setdefault(a.passage_id, []).append(a)
    sources = dict(sources or {})
    shown_spans: List[Tuple[str, str, int, int]] = []
    chosen_superseded: List[str] = []                           # slot refs of chosen/quoted superseded lines
    not_current: List[str] = []                                 # slot refs with a quoted line that is not current
    total_lines = 0
    for p in passages:
        if p.registration_id and p.registration_id not in sources:
            sources[p.registration_id] = (p.source_id, p.source_name)
        every = lines_of(p)
        mine = sorted(shown.get(p.n, ()), key=lambda ln: ln.i) if shown is not None else every
        if not mine:
            continue
        pid = resolution.passage_ids.get(p.n, "")
        text = resolution.texts.get((p.registration_id, p.path))
        ranges = _Doc(text, p.start).ranges(every)
        statuses: List[Dict[str, Any]] = []
        parts: List[str] = []
        kept: List[Line] = []
        prev_i = None
        for ln in mine:
            total_lines += 1
            rng = ranges.get(ln.id)
            hits = []
            if rng is not None and pid:
                first, last = rng[2], rng[3]
                for a in anns.get(pid, ()):
                    n = int(a.line_id.rsplit(":", 1)[-1])
                    if first <= n <= last:
                        hits.append(a)
            is_withheld = any((pid, a.line_id) in withheld or decided.get(a.slot, ("",))[0] == "incomplete" for a in hits)
            if is_withheld:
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
            for a in hits:
                f = ctx.fact(a.slot)
                if f is None:
                    continue
                if f.slot.ref in decided:                         # the one decision: a line never says more than its fact may
                    st, why = decided[f.slot.ref]
                    notes.append({"slot": f.slot.label, "status": st, "note": f"{f.slot.label}: withheld, {why}"})
                    out.statuses[st] = out.statuses.get(st, 0) + 1
                    continue
                notes.append({"slot": f.slot.label, "status": a.status.value, "note": _line_note(f, a.status, a.ref, as_of)})
                out.statuses[a.status.value] = out.statuses.get(a.status.value, 0) + 1
                if a.status.value == "superseded":
                    chosen_superseded.append(f.slot.ref)
                if a.status.value in ("superseded", "conditional", "conflicted", "unresolved"):
                    not_current.append(f.slot.ref)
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

    # the facts, in the app's words, and the clauses that decide them when no quoted line shows them
    notes: List[str] = []
    qwords = {w for w in _WORDS.findall((question or "").casefold()) if len(w) >= 4}

    def priority(f: Any) -> int:
        if f.slot.ref in not_current:
            return 0
        if qwords & {w for w in _WORDS.findall(f.slot.label.casefold()) if len(w) >= 4}:
            return 1
        return 2
    for f in sorted(ctx.facts, key=priority):
        rec = fact_record(f)
        if f.slot.ref in decided:
            st, why = decided[f.slot.ref]
            rec.update(status=st, contract_status=f.status.value, withheld_reason=why, value=None, may_present_value_as_current=False)
            if st == "unresolved":
                rec["confirmation"] = {"state": "invalidated", "reason": why, "was": rec.get("confirmation")}
            out.facts.append(rec)
            out.fact_lines.append(f"{f.slot.label}: withheld as of {as_of}: {why}." + (" The model's candidate stays listed." if st == "unresolved" else ""))
            continue
        out.facts.append(rec)
        s = fact_sentence(f)
        if s:
            out.fact_lines.append(s)
        # in force: the controlling clause, and for a value taken from another term (a set-by-reference) the clause stating that term's value
        roles = (("controlling", "reference") if f.status.value in ("in_force", "deleted")
                 else (("candidate",) if f.status.value in ("conditional", "conflicted", "unresolved") else ()))
        if f.status.value in ("in_force", "deleted") and f.slot.ref in chosen_superseded:
            out.override_prevented += 1
        for e in f.evidence:
            if e.role.value not in roles or out.added >= MAX_ADDED or priority(f) > 1:
                continue
            sp = span_of(e.span.locator)
            if sp is None:
                continue
            path, a, b = sp
            reg = e.scope.subject
            if any(r == reg and q == path and a < y and x < b for r, q, x, y in shown_spans):
                continue                                         # already quoted
            text = resolution.texts.get((reg, path))
            if not text or not (0 <= a < b <= len(text)):
                continue
            quote = text[a:b]
            if not e.span.matches(quote):                       # re-grounding: the clause is exactly what the fact was read from
                continue
            sid, sname = sources.get(reg, ("", ""))
            first, last = _line_no(text, a), _line_no(text, b - 1)
            loc = f"{path}:{first}" + (f"-{last}" if last != first else "")
            out.added_locators.append(loc)
            out.citations.append({"source": sname, "source_id": sid, "locator": loc,
                                  "passage": quote[:QUOTE_MAX], "excerpt": len(quote) > QUOTE_MAX, "added_by_app": True,
                                  "why": e.role.value, "line_status": [{"line": "", "statuses": [
                                      {"slot": f.slot.label, "status": e.status.value,
                                       "note": (f"{f.slot.label}: in force as of {as_of}: {_value(f.value)}, the value this clause states"
                                                if e.role.value == "reference" else _line_note(f, e.status, e.ref, as_of))}]}]})
            shown_spans.append((reg, path, a, b))
            out.added += 1
    out.fact_lines.extend(notes)
    return out


def resolve_and_render(indexer: Any, readable: Sequence[Tuple[Any, str, str, str]], question: str, passages: Sequence[Any],
                       shown: Optional[Dict[int, Sequence[Line]]] = None) -> Tuple[Optional[Resolution], Rendered]:
    """``facts.resolve`` then :func:`render`, for a consumer. ``readable``: ``(session, project_id, source_id, source_name)``. A failure to
    resolve renders as everything withheld, with the reason (fail closed)."""
    from . import facts
    try:
        res = facts.resolve(indexer, [(s, p, i) for s, p, i, _n in readable], question, passages)
    except FactsUnavailable as e:
        return None, unavailable(e)
    names = {}
    for _s, pid, sid, name in readable:
        fi = indexer.facts_of(pid, sid) if hasattr(indexer, "facts_of") else None
        if fi is not None:
            names[fi.registration_id] = (sid, name)
    return res, render(res, passages, shown, names, question)
