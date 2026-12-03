"""The application's side of the amendment closure: what to offer, what to say, what to quote and how to label it. The decision itself is ``closure_decision.decide`` (pure, also run by the gate).

For a question about the person's documents (``projects_api._knowledge_reply``):

1. ``assess``: the units of every registered source are scanned (``search.scan_as_person``: the same lease and revocation checks as retrieval, nothing outside the registered files) and decided on.
2. WITHHOLD: nothing of the documents is quoted and NO MODEL IS ASKED (nothing is sent to any endpoint). Anything that goes wrong while deciding is also a withhold (``dependency_incomplete``).
3. OFFER: the lines connected to what was retrieved are added to the offer as numbered lines of their own passages.
4. After the model has chosen (or, with no model, for all retrieved passages), ``complete`` gives the connected lines that must be quoted too. They were all offered.

What the installed UI shows of a reply is its ``text`` (newlines collapse), each citation's ``n``, ``locator`` and ``passage``, and the provenance label: so the label RUNTIME-SELECTED is written in the
``locator`` of every added citation and in ``text``, added citations have their own ``n``, and nothing a person needs is only in ``notes`` or other fields.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from agentic_os.quoting import quoted

from . import closure_decision as cd
from .answer import lines_of, selected_citations
from .closure_decision import (ANALYSIS_BUDGET_SECONDS, DEPENDENCY_BUDGET_CHARS, MAX_DEPENDENCY_LINES, MAX_UNIT_CHARS, REASONS, WITHHELD_CONFLICT, WITHHELD_INCOMPLETE,  # noqa: F401  (this module is the app's face of them)
                               WITHHELD_SCAN, WITHHELD_UNRESOLVED)
from .search import Passage, Scan

LABEL = "RUNTIME-SELECTED"
LOCATOR_LABEL = f" · {LABEL} (added by the app, not picked by the model)"

RULE_WORDS = {"locator": "by the clause or paragraph number it names", "subject": "by the name of the provision it changes", "date": "by the signing date it names",
              "same_as": "by the term it redefines", "same_as_source": "by the term it points to", "instrument": "by naming that instrument", "defined_term": "by the line that defines the term",
              "effect": "as that instrument's own statement of when it takes effect or ends", "condition": "as what that statement depends on"}
VERBS = {"locator": "amends", "subject": "amends", "defined_term": "amends", "date": "changes or revokes", "instrument": "changes or revokes", "same_as": "redefines", "same_as_source": "points to",
         "effect": "is read with", "condition": "depends on"}


@dataclass
class Assessment:
    status: str = "ok"                                # ok | withhold
    reason: str = ""
    detail: str = ""
    passages: List[Passage] = field(default_factory=list)       # the retrieved passages, then the added ones
    retrieved: int = 0
    withheld_files: List[str] = field(default_factory=list)
    decision: cd.Decision = field(default_factory=cd.Decision)

    @property
    def added(self) -> List[Passage]:
        return self.passages[self.retrieved:]

    def line_locator(self, line_id: str) -> str:
        ref = self.decision.line_ref.get(line_id)
        if ref is None:
            return ""
        u = self.decision.units[ref]
        if u.page:
            return f"{u.path} p.{u.page}"
        if u.line_start:
            return f"{u.path}:{u.line_start}" if u.line_end in (None, u.line_start) else f"{u.path}:{u.line_start}-{u.line_end}"
        return u.path


def assess(question: str, passages: Sequence[Passage], scan: Scan, budget_seconds: float = ANALYSIS_BUDGET_SECONDS) -> Assessment:
    units = [cd.UnitT(u.source_id, u.path, u.idx, u.line_start, u.line_end, u.page, u.text) for u in scan.units]
    d = cd.decide(question, [cd.PassageT(p.n, p.source_id, p.file, p.text) for p in passages], units, available=scan.available, complete=scan.complete, revoked=scan.revoked, unread=scan.unread,
                  budget_seconds=budget_seconds)
    out = Assessment(status=d.status, reason=d.reason, detail=d.detail, passages=list(passages), retrieved=len(passages), withheld_files=list(d.files), decision=d)
    if d.status != "ok":
        return out
    names = {(p.source_id): p.source_name for p in passages}
    names.update({u.source_id: u.source_name for u in scan.units})
    n = max((p.n for p in passages), default=0)
    for ref in d.added:
        u = d.units[ref]
        n += 1
        out.passages.append(Passage(n, u.source_id, names.get(u.source_id, u.source_id), f"{u.path} p.{u.page}" if u.page else (f"{u.path}:{u.line_start}-{u.line_end}" if u.line_start else u.path), u.text, 0))
    return out


def failed(passages: Sequence[Passage], why: str) -> Assessment:
    """A decision that could not be made at all: nothing may be quoted."""
    return Assessment(status="withhold", reason=WITHHELD_INCOMPLETE, detail=why, passages=list(passages), retrieved=len(passages))


def complete(a: Assessment, shown_ids: Sequence[str]) -> cd.Completion:
    return cd.completion(a.decision, shown_ids)


# ── what the app says (its own sentences: no document text, only file names, quoted) ───────────────────────────────────────────────────
def _where(a: Assessment, by_id: Dict[str, Passage], lid: str) -> str:
    p = by_id.get(lid)
    if p is None:
        return quoted(lid)
    m = re.search(r":(\d+)(?:-(\d+))?$", a.line_locator(lid) or "")
    return quoted(p.file) + (f" (line {m.group(1)}{'-' + m.group(2) if m.group(2) and m.group(2) != m.group(1) else ''})" if m else "")


def dependency_sentence(a: Assessment, c: cd.Completion, passages: Sequence[Passage]) -> List[str]:
    """The app's own words about the lines it added, written so that they still read as sentences when the screen runs them together. File names and places only: never a line of a document."""
    if not c.extra_ids:
        return []
    by_id = {ln.id: p for p in passages for ln in lines_of(p)}
    n = len(c.extra_ids)
    out = [f"{LABEL}: {n} of the lines quoted below {'was' if n == 1 else 'were'} added by the app and not picked by the model; {'it is' if n == 1 else 'each is'} marked {LABEL} next to its file name. "
           f"The app added {'it' if n == 1 else 'them'} because the wording of your own files links {'it' if n == 1 else 'each'} to a line quoted here."]
    links = []
    for amender, other, e in c.edges:
        if e.rule in ("date_heading", "instrument_heading"):
            continue
        links.append(f"{_where(a, by_id, amender)} {VERBS.get(e.rule, 'is linked to')} {_where(a, by_id, other)}, {RULE_WORDS.get(e.rule, 'by its wording')}")
    if links:
        out.append("The links: " + "; ".join(f"({i}) {x}" for i, x in enumerate(dict.fromkeys(links), 1)) + ".")
    out.append("This is matching of the words of your files. It does not say which line is in force, I have not worked out what applies on any date or whether any condition has happened, "
               "and instruments that are not among your registered files are not seen.")
    return out


NOTHING = "I have quoted nothing from your documents, and no model was asked: nothing was sent to one. Nothing was guessed."
NOTHING_AFTER_ASKING = "I have quoted nothing from your documents. A model had already been asked to pick lines; what it picked is not used. Nothing was guessed."


def withheld_text(a: Assessment, asked: bool = False) -> List[str]:
    names = ", ".join(quoted(f) for f in a.withheld_files[:6])
    about = f" ({names})" if names else ""
    if a.reason == WITHHELD_SCAN:
        why = "A registration of yours ended while I was reading your files for amendments, so I could not check that what I found is complete."
    elif a.reason == WITHHELD_CONFLICT:
        why = f"Passages of your documents match your question, but more than one instrument changes the same provision{about} and your files do not let me say which of them applies."
    elif a.reason == WITHHELD_INCOMPLETE:
        why = (f"Passages of your documents may match your question, but I could not complete the check for amendments to them{about}: a part of your files was not read, or what amends them does not fit "
               "what I can show together.")
    else:
        why = (f"Passages of your documents may match your question, but your files contain a change{about} that appears to concern what they say and that I could not match to exactly one provision.")
    return [why + " A passage shown on its own could be read as the current text. " + (NOTHING_AFTER_ASKING if asked else NOTHING)]


# ── what the reply carries ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
def runtime_citations(passages: Sequence[Passage], extra_ids: Sequence[str], a: Assessment, first_n: int) -> List[Dict[str, Any]]:
    """The added lines as citations: each marked as chosen by the runtime, in the ``locator`` the screen shows, with its own number and exact place; the passage is exactly the lines, verbatim."""
    want = set(extra_ids)
    out = selected_citations(passages, [ln for p in passages for ln in lines_of(p) if ln.id in want])
    for k, d in enumerate(out):
        places = [a.line_locator(i) for i in d.get("lines", []) if a.line_locator(i)]
        d["locator"] = (", ".join(dict.fromkeys(places)) if places else d["locator"]) + LOCATOR_LABEL
        d["n"] = first_n + k
        d["excerpt"] = False                           # the screen's other title says "picked from this passage", which would be wrong here
        d["selected_by"] = "runtime"
        d["label"] = LABEL
        d["lines_at"] = [{"line": i, "locator": a.line_locator(i)} for i in d.get("lines", []) if a.line_locator(i)]
    return out


def combine_citations(model_cites: Sequence[Dict[str, Any]], runtime: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    mine = []
    for d in model_cites:
        d = dict(d)
        d["selected_by"] = "model"
        mine.append(d)
    return [*mine, *runtime]


def added_record(a: Assessment, passages: Sequence[Passage], c: cd.Completion) -> List[Dict[str, Any]]:
    """For the reply (and for the gate to check): every line the app added, where it is, and the edges that connect it."""
    where = {ln.id: p for p in passages for ln in lines_of(p)}

    def edge(am_id: str, other: str, e: Any) -> Dict[str, str]:
        return {"amender": am_id, "target": other, "rule": e.rule, "anchor_amender": e.anchor_amender, "anchor_target": e.anchor_target, "anchor_old": e.anchor_old}
    return [{"line": lid, "file": where[lid].file, "locator": a.line_locator(lid) or where[lid].locator, "edges": [edge(x, y, e) for x, y, e in c.edges if lid in (x, y)]} for lid in c.extra_ids if lid in where]
