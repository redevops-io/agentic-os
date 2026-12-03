"""The runtime's decision about the lines it is about to offer: what must be offered with them, or that nothing may be quoted and no model may be asked.

PURE (it imports only ``amendments`` and ``units``): the application (``dependencies.py``) calls it, and the real-model gate loads it from source to RECOMPUTE, from a saved case's own documents and
question, that a case the app withheld was really a runtime abstention (``recompute.py``).

The rule is: when something DETECTED could make a quoted line read as current when it is not, abstain (what is never detected is in ``amendments.LIMITS``).

* ``dependency_scan_interrupted``: a registration ended while the files were read.
* ``dependency_incomplete``: the analysis is not complete: the files cannot be scanned, a scan cap, a document that was meant to be read and was not, the time budget, an offered line that is in no unit
  read, a line or sentence too long to read that could bear on the question, or a connected line that does not fit the bounded offer (``MAX_DEPENDENCY_LINES``, ``DEPENDENCY_BUDGET_CHARS``,
  ``MAX_UNIT_CHARS``). Every offered line's whole closure is offered or the answer is withheld, so whatever the model then picks can be completed.
* ``dependency_conflict``: two amending lines change one line, neither amends the other, and they are connected to what is offered.
* ``dependency_unresolved``: an amending statement that could not be resolved to one line is RELEVANT.

RELEVANT, defined. With R the offered lines and everything connected to them, an unresolved statement is relevant when ANY of:
(a) its line, or a line it might be changing (it matched more than one), is in R;
(b) a distinctive word of its sentence is a distinctive word of the question;
(c) the subject it names, or the old value it names, is written in an offered line;
(d) a clause number it names starts an offered line of another document;
(e) a word of what it changes is in the caption of an offered line;
(f) what it changes cannot be told at all (a signing date, "that figure") and its document, or the base it names, has offered lines.
A statement that names an instrument which is not among the registered files (``foreign``) is relevant only when a word of that title is in the question.
Distinctive: not a word every contract has, and (for (b) and (e)) not a word that only names the instruments ("lease").
With nothing relevant detected the reply is what it was: ordinary retrieval, nothing added, nothing withheld.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import amendments as am
from .units import split_lines

MAX_DEPENDENCY_LINES = 6            # at most this many lines are added to the offer (the model's own choice stays capped at answer.MAX_LINES)
DEPENDENCY_BUDGET_CHARS = 3600      # and at most this many characters
MAX_UNIT_CHARS = 1000               # a unit longer than a chunk is only ever offered in slices: it cannot be added whole
ANALYSIS_BUDGET_SECONDS = 4.0

WITHHELD_SCAN = "dependency_scan_interrupted"
WITHHELD_INCOMPLETE = "dependency_incomplete"
WITHHELD_CONFLICT = "dependency_conflict"
WITHHELD_UNRESOLVED = "dependency_unresolved"
REASONS = (WITHHELD_SCAN, WITHHELD_INCOMPLETE, WITHHELD_CONFLICT, WITHHELD_UNRESOLVED)


@dataclass(frozen=True)
class UnitT:
    source_id: str
    path: str
    idx: int
    line_start: Optional[int]
    line_end: Optional[int]
    page: Optional[int]
    text: str

    @property
    def doc(self) -> str:
        return f"{self.source_id}\x00{self.path}"

    @property
    def ref(self) -> am.Ref:
        return (self.doc, self.idx)


@dataclass(frozen=True)
class PassageT:
    n: int
    source_id: str
    file: str
    text: str


@dataclass
class Decision:
    status: str = "ok"                    # ok | withhold
    reason: str = ""
    detail: str = ""                      # for tests and records: which rule
    files: Tuple[str, ...] = ()           # the files a person should look at
    added: Tuple[am.Ref, ...] = ()        # units to add to the offer, in order
    units: Dict[am.Ref, UnitT] = field(default_factory=dict)
    edges: Tuple[am.Edge, ...] = ()       # verified change, heading and supporting edges
    line_ref: Dict[str, am.Ref] = field(default_factory=dict)          # offered line id -> its unit, when the line IS that unit
    line_refs: Dict[str, List[am.Ref]] = field(default_factory=dict)   # offered line id -> every unit its text touches
    holds: Dict[am.Ref, str] = field(default_factory=dict)             # unit -> an offered line whose text holds the WHOLE unit


def _squash(text: str) -> str:
    return " ".join((text or "").split())


def _withhold(reason: str, detail: str, files: Sequence[str] = (), **kw) -> Decision:
    return Decision("withhold", reason, detail, tuple(dict.fromkeys(files))[:6], **kw)


def _relevant(u: am.Unresolved, units: Dict[am.Ref, UnitT], reach: Set[am.Ref], offered: Dict[str, Tuple[str, str]], q_all, q_stems, titles, base: Set[str]) -> str:
    """Which rule makes this unresolved statement relevant ("" when none does). ``offered``: line id -> (document, text)."""
    if u.foreign:
        return "foreign:title-in-question" if u.terms & q_all else ""
    if u.amender in reach or any(c in reach for c in u.candidates):
        return "a:offered"
    if (u.sentence_terms - titles) & q_stems:
        return "b:question"
    mine = u.amender[0]
    own_text = _squash(units[u.amender].text)
    others = [(d, t) for d, t in offered.values() if _squash(t) != own_text]
    if u.phrase and len(u.phrase) > 3 and any((" " + u.phrase + " ") in (" " + am.norm(t) + " ") for _d, t in others):
        return "c:subject-in-offered"
    if any(v and any(c.isdigit() for c in v) and len(am.norm(v).split()) >= 2 and any((" " + am.norm(v) + " ") in (" " + am.norm(t) + " ") for _d, t in others) for v in u.values):
        return "c:value-in-offered"
    if u.numbers and any(d != mine and re.match(r"\s*(?:(?:Section|Clause|Paragraph|Article)\s+)?(?:" + "|".join(re.escape(n) for n in u.numbers if "." in n) + r")(?![\d.])", t) for d, t in others
                         if any("." in n for n in u.numbers)):
        return "d:number"
    wanted = u.terms - titles
    if wanted:
        for _d, t in others:
            c = am._CAPTION.match(t.split("\n", 1)[0][:200])
            if c and wanted & am.content_stems(c.group("c")):
                return "e:caption"
    if not u.terms:
        docs = {d for d, _t in offered.values()}
        if mine in docs or base & docs:
            return "f:cannot-tell"
    return ""


def decide(question: str, passages: Sequence[PassageT], units: Sequence[UnitT], *, available: bool = True, complete: bool = True, revoked: bool = False, unread: int = 0,
           budget_seconds: float = ANALYSIS_BUDGET_SECONDS) -> Decision:
    if revoked:
        return _withhold(WITHHELD_SCAN, "revoked")
    if not available:
        return _withhold(WITHHELD_INCOMPLETE, "the files cannot be scanned")
    if not complete:
        return _withhold(WITHHELD_INCOMPLETE, "the scan stopped at a cap or a source could not be scanned")
    if unread:
        return _withhold(WITHHELD_INCOMPLETE, "documents that were meant to be read were not")
    by_ref = {u.ref: u for u in units}
    doclines = [am.DocLine(u.doc, u.idx, u.text) for u in units]
    try:
        analysis = am.analyse(doclines, budget_seconds=budget_seconds)
    except am.AnalysisTimeout:
        return _withhold(WITHHELD_INCOMPLETE, "time budget")
    d = Decision(units=by_ref, edges=analysis.edges + analysis.support)

    # every offered line must be found in what was read
    by_file: Dict[Tuple[str, str], List[UnitT]] = {}
    for u in units:
        by_file.setdefault((u.source_id, u.path), []).append(u)
    squashed = {u.ref: _squash(u.text) for u in units}
    offered: Dict[str, Tuple[str, str]] = {}
    seeds: List[am.Ref] = []
    for p in passages:
        mine = by_file.get((p.source_id, p.file), [])
        doc = f"{p.source_id}\x00{p.file}"
        for i, text in enumerate(split_lines(p.file, p.text), 1):
            lid = f"{p.n}.{i}"
            offered[lid] = (doc, text)
            whole, covers = _squash(text), []
            for u in mine:
                if squashed[u.ref] == whole:
                    d.line_ref[lid] = u.ref
                    covers.append(u.ref)
                elif squashed[u.ref] and squashed[u.ref] in whole:
                    covers.append(u.ref)
            for fragment in (_squash(x) for x in text.split("\n")):
                if not fragment:
                    continue
                holders = [u.ref for u in mine if fragment in squashed[u.ref]]
                if not holders and not any(squashed[r] and squashed[r] in fragment for r in covers):
                    return _withhold(WITHHELD_INCOMPLETE, "an offered line is in no unit that was read", [p.file], units=by_ref)
                covers += holders[:2]
            d.line_refs[lid] = list(dict.fromkeys(covers))
            seeds.extend(d.line_refs[lid])
            for r in d.line_refs[lid]:
                if squashed[r] and squashed[r] in whole:
                    d.holds.setdefault(r, lid)
    seeds = list(dict.fromkeys(seeds))
    near = am.closure(seeds, d.edges)
    reach: Set[am.Ref] = set(seeds) | {r for r, _n in near}

    q_all = am.content_stems(question)
    titles = am.title_words(doclines)
    q_stems = q_all - titles
    corpus = am._Corpus([x for x in doclines if (x.text or "").strip()])
    unread_hits: List[am.Unresolved] = []
    unresolved_hits: List[Tuple[am.Unresolved, str]] = []
    for u in analysis.unresolved:
        if u.amender not in by_ref:
            continue
        if u.kind == "unread":
            if u.amender in reach or (u.terms - titles) & q_stems:
                unread_hits.append(u)
            continue
        why = _relevant(u, by_ref, reach, offered, q_all, q_stems, titles, set(corpus.base_docs(u.amender[0])))
        if why:
            unresolved_hits.append((u, why))
    if unread_hits:
        return _withhold(WITHHELD_INCOMPLETE, "a part too long to read could bear on the question", [by_ref[u.amender].path for u in unread_hits], units=by_ref)
    conflicts = [c for c in analysis.conflicts if c.target in reach or any(a in reach for a in c.amenders)]
    if conflicts:
        return _withhold(WITHHELD_CONFLICT, "two instruments change one line", [by_ref[a].path for c in conflicts for a in c.amenders], units=by_ref)
    if unresolved_hits:
        return _withhold(WITHHELD_UNRESOLVED, ",".join(sorted({w for _u, w in unresolved_hits})), [by_ref[u.amender].path for u, _w in unresolved_hits], units=by_ref)

    # every line anything offered depends on must be quotable WHOLE: the connected lines not offered, and offered units that only appear cut in a slice
    have = set(d.line_ref.values()) | set(d.holds)
    adjacent = am.neighbours(d.edges)
    depended = {x for s in reach for x in adjacent.get(s, ())}
    wanted = [r for r, _n in near] + [r for r in seeds if r in depended]
    added: List[am.Ref] = []
    chars = 0
    for ref in dict.fromkeys(wanted):
        if ref in have:
            continue
        u = by_ref[ref]
        chars += len(u.text)
        if len(u.text) > MAX_UNIT_CHARS or len(added) >= MAX_DEPENDENCY_LINES or chars > DEPENDENCY_BUDGET_CHARS:
            return _withhold(WITHHELD_INCOMPLETE, "a connected line does not fit the bounded offer", [by_ref[r].path for r in wanted if r not in have], units=by_ref)
        added.append(ref)
    d.added = tuple(added)
    n = max((p.n for p in passages), default=0)
    for ref in added:
        n += 1
        d.line_ref[f"{n}.1"] = ref
        d.line_refs[f"{n}.1"] = [ref]
        d.holds[ref] = f"{n}.1"
    return d


@dataclass
class Completion:
    extra_ids: List[str] = field(default_factory=list)          # offered lines to quote besides the shown ones, in offer order
    edges: List[Tuple[str, str, am.Edge]] = field(default_factory=list)   # (amending line id, other line id, edge) that connect the extras
    missing: List[am.Ref] = field(default_factory=list)         # (never non-empty for a decision that said ok: the whole closure of every offered line was offered)


def _key(line_id: str) -> Tuple[int, int]:
    a, b = line_id.split(".")
    return int(a), int(b)


def completion(d: Decision, shown_ids: Sequence[str]) -> Completion:
    """The lines connected to the lines about to be quoted: which offered lines must be quoted with them."""
    c = Completion()
    if d.status != "ok" or not d.edges:
        return c
    shown_refs: List[am.Ref] = []
    for i in shown_ids:
        shown_refs.extend(d.line_refs.get(i, ()))
    shown_set = set(shown_refs)
    reach = [r for r, _n in am.closure(shown_refs, d.edges) if r not in shown_set]
    ref_line: Dict[am.Ref, str] = {}
    for lid in sorted(d.line_ref, key=_key):
        ref_line.setdefault(d.line_ref[lid], lid)
    for ref, lid in d.holds.items():                       # a unit offered only inside a longer line is quoted by quoting that line
        ref_line.setdefault(ref, lid)
    shown = set(shown_ids)
    for r in reach:
        lid = ref_line.get(r)
        if lid is None:
            c.missing.append(r)
        elif lid not in shown and lid not in c.extra_ids:
            c.extra_ids.append(lid)
    c.extra_ids.sort(key=_key)
    ref_any: Dict[am.Ref, str] = dict(ref_line)
    for lid in sorted(d.line_refs, key=_key):
        for r in d.line_refs[lid]:
            ref_any.setdefault(r, lid)
    quote = shown | set(c.extra_ids)
    quoted_refs = {r for lid in quote for r in d.line_refs.get(lid, ())}
    for e in d.edges:
        a, t = ref_any.get(e.amender), ref_any.get(e.target)
        if a and t and a != t and e.amender in quoted_refs and e.target in quoted_refs and (a in c.extra_ids or t in c.extra_ids):
            c.edges.append((a, t, e))
    return c
