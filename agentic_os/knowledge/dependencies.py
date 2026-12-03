"""What the app adds to, and says about, the lines it offers, when the person's own files say that one line amends another.

This sits between retrieval (``search.py``, which reads the person's registered files under their lease) and presentation (``answer.py``, which quotes lines). The extractor itself
(``amendments.py``) is a separate PURE module that knows neither: it is given lines and returns edges and unresolved amenders.

What happens, in order, for a question about the person's documents:

1. ``assess``: the units of every registered source are scanned (``search.scan_as_person``: the same lease and revocation checks as retrieval, nothing outside the registered files) and
   the extractor is run over them. Every offered line is mapped to its unit. The lines connected to them by verified edges (nearest first, at most ``amendments.HOPS`` steps) are
   the CLOSURE.
2. WITHHOLD (nothing is quoted; a model that was authorized is still asked, as it is for every question about the documents, and what it picks is discarded): when an amending line is RELEVANT and could not be resolved to exactly one line (or the scan was interrupted by a revocation).
   Relevance, defined: an unresolved amender is relevant when ANY of
   (a) the amender line is itself one of the offered or closure lines and says nothing about what it changes that could be compared (a signing date, a bare "the rule is changed");
   (b) one of the candidate lines it could be amending (it matched more than one) is an offered or closure line;
   (c) the words that say what it changes (its subject, the title or caption it names; generic contract words and numbers excluded) share at least one word with the question
       AND at least one word with the offered lines;
   (d) its own text shares at least one non-generic word with the question.
   A marker word alone ("amended", "varied") is never enough, and an amender that overlaps nothing the question is about is not relevant: with nothing relevant detected, the
   reply is exactly what it was before.
3. EXPAND: closure lines that are not already offered are added to the offer, as ordinary numbered lines of their own passages (every line the app quotes is therefore a line the model
   was offered). At most ``MAX_DEPENDENCY_LINES`` lines and ``DEPENDENCY_BUDGET_CHARS`` characters are added, nearest first; a unit longer than a chunk (``MAX_UNIT_CHARS``) cannot be
   offered whole and is not offered. What the cap leaves out is remembered.
4. After the model has chosen (or, with no model, for all the offered passages): ``Assessment.complete`` finds the lines connected to what will be quoted. Those that were offered are
   quoted too, labelled RUNTIME-SELECTED. If any of them was left out by a cap, the reply is withheld (an incomplete chain is not shown as if it were the whole).

What is claimed: that the app's own text matching found, for each added line, exactly one line it amends or is amended by. Not which of them is in force, not that the chain is
complete (instruments that are not registered, and amendments worded in ways ``amendments.LIMITS`` lists, are invisible), and nothing about dates.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from agentic_os.quoting import quoted

from . import amendments as am
from .answer import lines_of
from .search import Passage, Scan, Unit

MAX_DEPENDENCY_LINES = 6            # at most this many lines are added to the offer for the closure (the model's own choice stays capped at answer.MAX_LINES)
DEPENDENCY_BUDGET_CHARS = 3600      # and at most this many characters (a third of what four retrieved chunks can hold)
ANALYSIS_BUDGET_SECONDS = 4.0       # reading every unit for amendments stops here; the reply is then what it was, with a note that amendments were not accounted for
MAX_UNIT_CHARS = 1000               # a unit longer than a chunk is only ever offered in slices: it cannot be added whole

LABEL = "RUNTIME-SELECTED"
WITHHELD_UNRESOLVED = "dependency_unresolved"
WITHHELD_INCOMPLETE = "dependency_incomplete"
WITHHELD_SCAN = "dependency_scan_interrupted"

RULE_WORDS = {"locator": "by the clause or paragraph number it names", "subject": "by the name of the provision it changes", "subject_value": "by words they share and the old value it replaces",
              "date": "by the signing date it names", "date_heading": "by the signing date in the other instrument's heading", "same_as": "by the term it redefines",
              "same_as_source": "by the term it points to", "value": "by the figure it replaces, in the instrument it names", "instrument": "by naming that instrument",
              "instrument_heading": "by naming that instrument", "defined_term": "by the line that defines the term", "subject_scoped": "by the words of what it changes, inside the instrument it names"}


@dataclass(frozen=True)
class EdgeView:
    amender: str                    # offered line identifiers ("2.1")
    target: str
    rule: str
    anchor_amender: str
    anchor_target: str

    def public(self) -> Dict[str, str]:
        return {"amender": self.amender, "target": self.target, "rule": self.rule, "anchor_amender": self.anchor_amender, "anchor_target": self.anchor_target}


@dataclass
class Assessment:
    status: str = "none"                              # none | expanded | withhold
    reason: str = ""
    passages: List[Passage] = field(default_factory=list)       # the retrieved passages, then the added ones
    retrieved: int = 0                                # how many of ``passages`` were retrieved
    unresolved: List[am.Unresolved] = field(default_factory=list)   # the relevant ones
    withheld_files: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    dropped: int = 0                                  # closure lines the cap left out of the offer
    conflicts: List[str] = field(default_factory=list)
    # internals for ``complete``
    _edges: Tuple[am.Edge, ...] = ()
    _units: Dict[am.Ref, Unit] = field(default_factory=dict)
    _line_ref: Dict[str, am.Ref] = field(default_factory=dict)   # offered line id -> its unit, for lines offered whole
    _line_refs: Dict[str, List[am.Ref]] = field(default_factory=dict)  # offered line id -> every unit its text covers

    @property
    def added(self) -> List[Passage]:
        return self.passages[self.retrieved:]

    def line_locator(self, line_id: str) -> str:
        """Where an offered line is in its file, exactly (file:line), when the line is a whole unit; "" when only the passage's own range is known."""
        ref = self._line_ref.get(line_id)
        return self._units[ref].locator if ref is not None else ""


@dataclass
class Completion:
    extra_ids: List[str] = field(default_factory=list)          # offered lines to quote besides the shown ones, in offer order
    edges: List[EdgeView] = field(default_factory=list)         # the verified edges that connect them (between offered lines)
    missing: List[am.Ref] = field(default_factory=list)         # connected lines that were not offered
    conflicts: List[str] = field(default_factory=list)


# ── helpers ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _file_label(u: Unit) -> str:
    return u.path


def assess(question: str, passages: Sequence[Passage], scan: Scan) -> Assessment:
    out = Assessment(passages=list(passages), retrieved=len(passages))
    if scan.revoked:
        out.status, out.reason = "withhold", WITHHELD_SCAN
        return out
    if not scan.available:
        return out                                                  # nothing can be read about amendments here: the reply is what it was
    if not scan.complete:
        out.notes.append("I could not read every part of your registered files for amendments, so amendments that I did not read are not accounted for here.")
    units: Dict[am.Ref, Unit] = {(u.doc, u.idx): u for u in scan.units}
    doclines = [am.DocLine(u.doc, u.idx, u.text) for u in scan.units]
    try:
        analysis = am.analyse(doclines, budget_seconds=ANALYSIS_BUDGET_SECONDS)
    except am.AnalysisTimeout:
        out.notes.append("I could not finish reading your files for amendments in the time allowed, so amendments are not accounted for here.")
        return out
    out._edges, out._units = analysis.edges, units
    by_file: Dict[Tuple[str, str], List[am.Ref]] = {}
    for ref, u in units.items():
        by_file.setdefault((u.source_id, u.path), []).append(ref)
    seeds: List[am.Ref] = []
    for p in passages:
        for ln in lines_of(p):
            text = _norm(ln.text)
            whole: Optional[am.Ref] = None
            covers: List[am.Ref] = []
            for ref in by_file.get((p.source_id, p.file), ()):
                ut = _norm(units[ref].text)
                if ut == text:
                    whole = ref
                    covers.append(ref)
                elif text and (text in ut or ut in text):
                    covers.append(ref)
            if whole is not None:
                out._line_ref[ln.id] = whole
            if covers:
                out._line_refs[ln.id] = covers
                seeds.extend(covers)
    seeds = list(dict.fromkeys(seeds))
    near = am.closure(seeds, analysis.edges)
    reach: Set[am.Ref] = set(seeds) | {r for r, _d in near}
    # relevance of an amender that could not be resolved
    q_all = am.content_stems(question)
    q_stems = q_all - am.title_words(doclines)       # the words that name the instruments ("lease", "agreement") are not what a question is about
    around = set()
    for r in reach:
        around |= am.content_stems(units[r].text)
    for p in passages:
        around |= am.content_stems(p.text)
    for un in analysis.unresolved:
        if un.amender not in units:
            continue
        mine = am.content_stems(units[un.amender].text)
        if un.foreign:
            if un.terms & q_all:
                out.unresolved.append(un)
            continue
        if ((un.amender in reach and not un.terms) or any(c in reach for c in un.candidates) or (un.terms & q_stems and un.terms & around) or len(mine & q_stems) >= 1):
            out.unresolved.append(un)
    if analysis.too_long:
        out.notes.append("Some very long paragraphs of your registered files were not read for amendments, so amendments in them are not accounted for here.")
    for e in analysis.predating:
        if e.target in reach or e.amender in reach:
            out.notes.append(f"{quoted(units[e.amender].path)} reads like an amendment of {quoted(units[e.target].path)} but states an earlier date than it, so I did not link them.")
    if out.unresolved:
        out.status, out.reason = "withhold", WITHHELD_UNRESOLVED
        out.withheld_files = list(dict.fromkeys(units[u.amender].path for u in out.unresolved))
        return out
    offered_whole = set(out._line_ref.values())
    added_chars, n = 0, len(passages)
    for ref, _d in near:
        if ref in offered_whole:
            continue
        u = units[ref]
        if len(u.text) > MAX_UNIT_CHARS or len(out.added) >= MAX_DEPENDENCY_LINES or added_chars + len(u.text) > DEPENDENCY_BUDGET_CHARS:
            out.dropped += 1
            continue
        n += 1
        out.passages.append(Passage(n, u.source_id, u.source_name, u.locator, u.text, 0))
        out._line_ref[f"{n}.1"] = ref
        out._line_refs[f"{n}.1"] = [ref]
        added_chars += len(u.text)
    if analysis.edges:                                              # whether the connected lines are offered already (retrieved) or were just added, what is quoted is completed after the choice
        out.status = "expanded"
    return out


def complete(a: Assessment, shown_ids: Sequence[str]) -> Completion:
    """The lines connected, by verified edges, to the lines about to be quoted (``shown_ids``): which of them were offered (to be quoted too, labelled), and which were not."""
    c = Completion()
    if a.status == "none" or not a._edges:
        return c
    shown_refs: List[am.Ref] = []
    for i in shown_ids:
        shown_refs.extend(a._line_refs.get(i, ()))
    shown_set = set(shown_refs)
    reach = [r for r, _d in am.closure(shown_refs, a._edges) if r not in shown_set]
    ref_line: Dict[am.Ref, str] = {}
    for lid, ref in a._line_ref.items():
        ref_line.setdefault(ref, lid)
    shown = set(shown_ids)
    for r in reach:
        lid = ref_line.get(r)
        if lid is None:
            c.missing.append(r)
        elif lid not in shown and lid not in c.extra_ids:
            c.extra_ids.append(lid)
    c.extra_ids.sort(key=lambda i: tuple(int(x) for x in i.split(".")))
    quote = shown | set(c.extra_ids)
    ref_any: Dict[am.Ref, str] = dict(ref_line)
    for lid in sorted(a._line_refs, key=lambda i: tuple(int(x) for x in i.split("."))):
        for r in a._line_refs[lid]:
            ref_any.setdefault(r, lid)
    quote_refs = {r for lid in quote for r in a._line_refs.get(lid, ())}
    for e in a._edges:
        la, lt = ref_any.get(e.amender), ref_any.get(e.target)
        if la and lt and e.amender in quote_refs and e.target in quote_refs and (la in c.extra_ids or lt in c.extra_ids):
            c.edges.append(EdgeView(la, lt, e.rule, e.anchor_amender, e.anchor_target))
    targets: Dict[am.Ref, Set[str]] = {}
    for e in a._edges:
        if e.rule in ("locator", "subject", "subject_value", "same_as", "date") and e.target in quote_refs and e.amender in quote_refs:
            targets.setdefault(e.target, set()).add(e.amender[0])
    for t, docs in targets.items():
        if len(docs) >= 2:
            c.conflicts.append(ref_any.get(t, ""))
    c.conflicts = [x for x in c.conflicts if x]
    return c


# ── what the app says (its own sentences: no document text, only file names, quoted) ───────────────────────────────────────────────────
def file_of(p: Passage) -> str:
    return p.file


VERBS = {"locator": "amends", "subject": "amends", "subject_value": "amends", "date": "changes or revokes (the instrument it names by signing date)", "same_as": "redefines",
         "same_as_source": "points to", "date_heading": "names by signing date", "value": "amends", "instrument": "changes or revokes (the instrument it names)",
         "instrument_heading": "names", "defined_term": "amends", "subject_scoped": "amends"}


def dependency_sentence(a: Assessment, c: Completion, passages: Sequence[Passage]) -> List[str]:
    """The app's own words about the lines it added. File names and places only: never a line of a document."""
    if not c.extra_ids:
        return []
    by_id = {}
    for p in passages:
        for ln in lines_of(p):
            by_id[ln.id] = p

    def where(lid: str) -> str:
        p = by_id.get(lid)
        if p is None:
            return quoted(lid)
        exact = a.line_locator(lid)
        m = re.search(r":(\d+)(?:-(\d+))?$", exact or "")
        return quoted(p.file) + (f" (line {m.group(1)}{'-' + m.group(2) if m.group(2) and m.group(2) != m.group(1) else ''})" if m else "")
    n = len(c.extra_ids)
    out = [f"{LABEL}: {n} of the lines quoted below {'was' if n == 1 else 'were'} not picked by the model. The app added {'it' if n == 1 else 'them'} because your files' own wording links "
           f"{'it' if n == 1 else 'each'} to a line quoted here, and exactly one line matched each link."]
    for e in c.edges:
        if e.rule in ("date_heading", "instrument_heading"):
            continue                                                 # the supporting heading is quoted; the edge it supports is listed
        out.append(f"- {where(e.amender)} {VERBS.get(e.rule, 'is linked to')} {where(e.target)}, {RULE_WORDS.get(e.rule, 'by its wording')}.")
    out.append("This is matching of the words of your files. It does not say which line is in force, I have not worked out which applies on any date, and instruments that are not among your registered files are not seen.")
    if c.conflicts:
        out.append("More than one instrument amends the same line; I have not worked out which of them applies.")
    return out


def withheld_text(a: Assessment) -> List[str]:
    names = ", ".join(quoted(f) for f in a.withheld_files[:6])
    if a.reason == WITHHELD_SCAN:
        return ["A registration of yours ended while I was reading your files for amendments, so I could not check that what I found is complete. I have quoted nothing from your documents. Nothing was guessed."]
    if a.reason == WITHHELD_INCOMPLETE:
        return ["Passages of your documents match your question, but the instruments that amend them, or that they amend, are more than I can show together here. "
                "A passage shown without them could be read as the whole provision, so I have quoted nothing from your documents. Nothing was guessed."]
    return [f"Passages of your documents may match your question, but your files contain an amendment ({names}) that appears to concern what they say and that I could not match to exactly one provision. "
            "A passage shown without it could be read as the current text, so I have quoted nothing from your documents, and whatever a model you authorized may have picked is not shown. Nothing was guessed."]


# ── what the reply carries ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
def runtime_citations(passages: Sequence[Passage], extra_ids: Sequence[str], a: Optional[Assessment] = None) -> List[Dict[str, Any]]:
    """The added lines as citations, each marked as chosen by the runtime and not by the model (same shape as a model's: exactly the lines, verbatim, with the file and place)."""
    from .answer import selected_citations
    want = set(extra_ids)
    out = selected_citations(passages, [ln for p in passages for ln in lines_of(p) if ln.id in want])
    for d in out:
        d["selected_by"] = "runtime"
        d["label"] = LABEL
        if a is not None:
            d["lines_at"] = [{"line": i, "locator": a.line_locator(i)} for i in d.get("lines", []) if a.line_locator(i)]
    return out


def combine_citations(model_cites: Sequence[Dict[str, Any]], runtime: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    mine = []
    for d in model_cites:
        d = dict(d)
        d["selected_by"] = "model"
        mine.append(d)
    return sorted([*mine, *runtime], key=lambda d: (d["n"], d["selected_by"] != "model"))


def added_record(passages: Sequence[Passage], c: Completion) -> List[Dict[str, Any]]:
    """For the reply (and for a gate to recompute): every line the app added, where it is, and the verified edges that connect it."""
    where = {}
    for p in passages:
        for ln in lines_of(p):
            where[ln.id] = p
    return [{"line": lid, "file": where[lid].file, "locator": where[lid].locator, "edges": [e.public() for e in c.edges if lid in (e.amender, e.target)]} for lid in c.extra_ids if lid in where]
