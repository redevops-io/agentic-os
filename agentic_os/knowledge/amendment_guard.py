"""The check made on the lines a reply is about to quote: no quoted provision may read as current when the person's own documents show that another line changes it.

PURE (it imports only ``amendments`` and ``units``). The caller (``projects_api._knowledge_reply``) gives it the passages retrieval found, every unit of the registered files
(``search.scan_as_person``) and the identifiers of the lines about to be quoted: the lines a model chose, or every line of the closest passages. ``amendments.analyse`` reads the
whole folder, so an amending document that retrieval did not find is still seen.

For the lines about to be quoted (the VIEW) it decides one of:

* ``ok`` with ``added``: the lines that complete every detected amendment chain of the view (the line that changes a quoted line, the line a quoted amendment changes, the
  statements of when that amendment takes effect and what satisfies its condition). A chain is one unit: the cap on how many lines a model may choose never cuts it. The
  caller quotes them with the chosen lines, as the files have them, and says the app added them.
* ``withhold``: nothing of the view may be quoted, with the reason and the files to look at:
  ``dependency_conflict`` (two lines change one quoted line, neither changes the other: nothing here says which applies);
  ``dependency_unresolved`` (a statement that reads like a change bears on a quoted line, and the line it changes cannot be told for certain);
  ``dependency_incomplete`` (the chain does not fit the bounded addition, a part too long to read is quoted, or the analysis did not finish).

A detected change that bears on NO quoted line changes nothing: the reply is what it was. What is never detected is listed in ``amendments.LIMITS``.

For the closest passages (no model choice) the same check is made line by line: a line whose chain is completed is quoted with the chain; a line that would be withheld is
left out of its passage (the caller shows the passage with ``[...]`` and says which lines were left out and why); when no line is left, the whole reply is withheld.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from . import amendments as am
from .units import split_lines

MAX_ADDED_UNITS = 8                 # lines the app may add to complete the chains of one reply
ADDED_BUDGET_CHARS = 6000           # and their characters
ANALYSIS_BUDGET_SECONDS = 4.0

WITHHELD_UNAVAILABLE = "dependency_scan_unavailable"
WITHHELD_INCOMPLETE = "dependency_incomplete"
WITHHELD_CONFLICT = "dependency_conflict"
WITHHELD_UNRESOLVED = "dependency_unresolved"
REASONS = (WITHHELD_UNAVAILABLE, WITHHELD_INCOMPLETE, WITHHELD_CONFLICT, WITHHELD_UNRESOLVED)

_RANK = {WITHHELD_INCOMPLETE: 0, WITHHELD_UNRESOLVED: 1, WITHHELD_CONFLICT: 2}


@dataclass(frozen=True)
class UnitIn:
    """One unit of a registered file (``search.Unit`` has these fields)."""
    source_id: str
    path: str
    idx: int
    text: str
    locator: str = ""

    @property
    def doc(self) -> str:
        return f"{self.source_id}\x00{self.path}"

    @property
    def ref(self) -> am.Ref:
        return (self.doc, self.idx)


@dataclass(frozen=True)
class PassageIn:
    n: int
    source_id: str
    file: str
    text: str


@dataclass
class Added:
    unit: UnitIn
    because: str            # what it completes, in the app's own words (no document text)
    rule: str               # the edge rule, or "possible" for an amending statement with one possible target


@dataclass
class Check:
    status: str = "ok"                          # ok | withhold
    reason: str = ""
    detail: str = ""
    files: Tuple[str, ...] = ()                 # the files a person should look at
    added: List[Added] = field(default_factory=list)
    dropped: List[str] = field(default_factory=list)          # closest passages only: line ids left out
    dropped_reasons: Dict[str, str] = field(default_factory=dict)
    all_dropped: bool = False                   # closest passages: no line of them could be quoted


@dataclass
class Context:
    """The analysis of the whole folder, made once per question."""
    units: Dict[am.Ref, UnitIn]
    analysis: am.Analysis
    corpus: "am._Corpus"
    by_doc: Dict[str, List[UnitIn]]
    edges: Tuple[am.Edge, ...]
    squashed: Dict[am.Ref, str]
    question: FrozenSet[str] = frozenset()     # distinctive words of the question that do not only name an instrument
    spans: Dict[str, Tuple[str, List[Tuple[int, int, am.Ref]]]] = field(default_factory=dict)


def _squash(text: str) -> str:
    return " ".join((text or "").split())


def _file(doc: str) -> str:
    return doc.split("\x00", 1)[-1]


def analyse(units: Sequence[UnitIn], question: str = "", budget_seconds: float = ANALYSIS_BUDGET_SECONDS) -> Context:
    """Raises ``am.AnalysisTimeout`` when it does not finish within the budget."""
    by_ref = {u.ref: u for u in units}
    lines = [am.DocLine(u.doc, u.idx, u.text) for u in units]
    analysis = am.analyse(lines, budget_seconds=budget_seconds)
    by_doc: Dict[str, List[UnitIn]] = {}
    for u in units:
        by_doc.setdefault(u.doc, []).append(u)
    corpus = am._Corpus([x for x in lines if (x.text or "").strip()])
    return Context(by_ref, analysis, corpus, by_doc, analysis.edges + analysis.support, {u.ref: _squash(u.text) for u in units},
                   am.content_stems(question) - am.title_words(lines))


def line_refs(ctx: Context, p: PassageIn, text: str) -> List[am.Ref]:
    """The units a quoted line overlaps, found by its place in its file (a passage is cut at chunk boundaries, so a line can be part of a unit, or run across two)."""
    whole = _squash(text)
    doc = f"{p.source_id}\x00{p.file}"
    if not whole or doc not in ctx.by_doc:
        return []
    if doc not in ctx.spans:
        parts, spans, pos = [], [], 0
        for u in sorted(ctx.by_doc[doc], key=lambda x: x.idx):
            s = ctx.squashed[u.ref]
            spans.append((pos, pos + len(s), u.ref))
            parts.append(s)
            pos += len(s) + 1
        ctx.spans[doc] = (" ".join(parts), spans)
    flat, spans = ctx.spans[doc]
    at = flat.find(whole)
    if at < 0:
        return []
    end = at + len(whole)
    return [r for a, b, r in spans if a < end and at < b]


def _view_closure(ctx: Context, seeds: Iterable[am.Ref]) -> List[am.Ref]:
    return [r for r, _d in am.closure(list(seeds), ctx.edges)]


def _bears(ctx: Context, u: am.Unresolved, view: Set[am.Ref], displayed: Set[am.Ref] = frozenset()) -> str:
    """Why an amending statement that could not be resolved to one line bears on the lines in view ("" when it does not). Only the lines in view count: a statement about
    something no quoted line says is not a reason to withhold. ``displayed``: the other lines the same reply quotes (a statement quoted there is seen by the reader)."""
    if u.reason == "predating":                               # signed before what it would change
        return ""
    if u.amender in view or u.amender in displayed:                                     # shown itself: the reader sees the change, unless it could change more than one line and not all of them are shown
        cands = set(u.candidates) or set(_holders(ctx, u)) or set(_holders(ctx, u, defining_only=False))
        seen = view | displayed
        if len(cands) == 1:
            return "" if cands <= seen else "target_not_shown"
        return "ambiguous" if len(cands) > 1 and not cands <= seen else ""
    if u.kind == "unread" or u.elsewhere:                     # too long to read (handled as incomplete when quoted), or it changes an instrument that is not among the files
        return ""
    if any(c in view for c in u.candidates):
        return "candidate"
    if u.foreign:
        return ""
    others = [(r, ctx.units[r]) for r in view if r[0] != u.amender[0] and r in ctx.units]
    if u.phrase and len(u.phrase) > 3 and any((" " + u.phrase + " ") in ctx.corpus.norm_of(r) for r, _x in others):
        return "subject"
    for v in u.values:
        if v and any(c.isdigit() for c in v) and len(am.norm(v).split()) >= 2 and any((" " + am.norm(v) + " ") in ctx.corpus.norm_of(r) for r, _x in others):
            return "old_value"
    dotted = [n for n in u.numbers if "." in n]
    if dotted:
        base = set(ctx.corpus.base_docs(u.amender[0]))
        pat = re.compile(r"\s*(?:(?:Section|Clause|Paragraph|Article)\s+)?(?:" + "|".join(re.escape(n) for n in dotted) + r")(?![\d.])", re.I)
        if any(pat.match(x.text) and (not base or r[0] in base) for r, x in others):
            return "clause_number"
    # what it changes cannot be found at all (no line matches it, no line names its subject): it bears on the reply when it is about what the question asks and states a
    # figure, and a quoted line of another document states one too (a synonym such as "the exit charge" for "the Early Termination Fee" is read no other way)
    if not u.candidates and not _holders(ctx, u, defining_only=False) and ctx.question and (u.sentence_terms & ctx.question) \
            and any(c.isdigit() for c in ctx.units[u.amender].text) and any(any(c.isdigit() for c in x.text) for _r, x in others):
        return "question"
    return ""


_DEFINES = r"\s*[\"\u201c\u201d']?\s*(?:means|shall\s+mean|has\s+the\s+meaning|is|shall\s+be|stands\s+for)\b"


def _holders(ctx: Context, u: am.Unresolved, defining_only: bool = True) -> List[am.Ref]:
    """The lines of other documents that state the subject an unresolved statement changes. With ``defining_only``: the one line that defines it, when exactly one does (a defined
    term is changed where it is defined); else every line that names it."""
    if not u.phrase or len(u.phrase) <= 3:
        return []
    named = [r for r in ctx.corpus.containing(u.phrase) if r[0] != u.amender[0] and r in ctx.units]
    if not defining_only:
        return named
    words = r"\W+".join(re.escape(w) for w in u.phrase.split())
    pat = re.compile(r"[\"\u201c']\s*" + words + _DEFINES, re.I)
    defining = [r for r in named if pat.search(ctx.units[r].text)]
    return defining if len(defining) == 1 else (named if len(named) == 1 else [])


def _because(ctx: Context, e: am.Edge, new: am.Ref) -> str:
    amender, target = _file(e.amender[0]), _file(e.target[0])
    if e.rule in am.SUPPORT_RULES:
        return f"{_file(new[0])} says when the change made by {amender} takes effect or whether its condition was met"
    if new == e.amender:
        return f"{amender} changes a quoted line of {target}" if new[0] != e.target[0] else f"another line of {amender} changes a quoted line"
    return f"a quoted line of {amender} changes this line of {target}"


def check_view(ctx: Context, refs: Sequence[am.Ref], displayed: Iterable[am.Ref] = ()) -> Check:
    """The decision for one view (the units of the lines about to be quoted; ``displayed``: other lines the same reply quotes)."""
    view: Set[am.Ref] = set(refs)
    shown_elsewhere = set(displayed)
    added_refs: List[am.Ref] = []
    possible: Dict[am.Ref, str] = {}
    # a statement that could change exactly one quoted line (it names no base, or no form reads it to one line) is pulled in, so the reader sees it: it never pushes a line out
    for _ in range(3):
        grew = False
        for r in _view_closure(ctx, view):
            if r not in view:
                view.add(r)
                added_refs.append(r)
                grew = True
        for u in ctx.analysis.unresolved:
            if u.amender in view and u.reason != "predating" and u.kind != "unread" and not u.elsewhere:
                # a quoted statement that changes exactly one line elsewhere: that line is pulled in, so the change is never quoted without what it changes
                cands = list(u.candidates) or _holders(ctx, u)
                if len(cands) == 1 and cands[0] not in view and cands[0] in ctx.units:
                    view.add(cands[0])
                    added_refs.append(cands[0])
                    possible[cands[0]] = _file(u.amender[0])
                    grew = True
                continue
            if u.amender in shown_elsewhere or u.amender not in ctx.units or u.reason == "predating" or u.kind == "unread" or u.elsewhere:
                continue
            one = u.candidates[0] if len(u.candidates) == 1 and u.candidates[0] in view else None
            if one is None and _bears(ctx, u, view) == "subject":
                held = _holders(ctx, u)
                one = held[0] if len(held) == 1 else None
                if one is not None and one not in view:
                    view.add(one)
                    added_refs.append(one)
                    possible[one] = _file(u.amender[0])
            if one is not None:
                view.add(u.amender)
                added_refs.append(u.amender)
                possible[u.amender] = _file(one[0])
                grew = True
        if not grew:
            break
    files: List[str] = []
    for r in view:
        u = next((x for x in ctx.analysis.unresolved if x.amender == r and x.kind == "unread"), None)
        if u is not None:
            return Check("withhold", WITHHELD_INCOMPLETE, "a quoted part is too long to read for changes", (_file(r[0]),))
    conflicts = [c for c in ctx.analysis.conflicts if c.target in view or any(a in view for a in c.amenders)]
    if conflicts:
        files = [_file(a[0]) for c in conflicts for a in c.amenders] + [_file(c.target[0]) for c in conflicts]
        return Check("withhold", WITHHELD_CONFLICT, "two lines change one quoted line and neither changes the other", tuple(dict.fromkeys(files))[:6])
    bearing = [(u, w) for u in ctx.analysis.unresolved if u.amender in ctx.units for w in [_bears(ctx, u, view, shown_elsewhere)] if w]
    if bearing:
        files = [_file(u.amender[0]) for u, _w in bearing]
        return Check("withhold", WITHHELD_UNRESOLVED, ",".join(sorted({w for _u, w in bearing})), tuple(dict.fromkeys(files))[:6])
    chars = sum(len(ctx.units[r].text) for r in added_refs)
    if len(added_refs) > MAX_ADDED_UNITS or chars > ADDED_BUDGET_CHARS:
        return Check("withhold", WITHHELD_INCOMPLETE, "the amendment chain does not fit what one reply quotes", tuple(dict.fromkeys(_file(r[0]) for r in added_refs))[:6])
    out = Check()
    for r in added_refs:
        if r in possible:
            out.added.append(Added(ctx.units[r], f"{_file(r[0])} may change a quoted line of {possible[r]}", "possible"))
            continue
        e = next((e for e in ctx.edges if (e.amender == r and e.target in view) or (e.target == r and e.amender in view)), None)
        out.added.append(Added(ctx.units[r], _because(ctx, e, r) if e else f"{_file(r[0])} is part of an amendment chain of a quoted line", e.rule if e else "chain"))
    return out


def check_selection(ctx: Context, passages: Sequence[PassageIn], line_ids: Sequence[str]) -> Check:
    """The lines a model chose: complete every chain, or withhold the whole choice."""
    texts = _line_texts(passages)
    refs: List[am.Ref] = []
    for lid in line_ids:
        if lid in texts:
            p, text = texts[lid]
            mine = line_refs(ctx, p, text)
            if not mine:                                  # a quoted line that is in no unit read: nothing can be said about what changes it
                return Check("withhold", WITHHELD_INCOMPLETE, "a quoted line is in no part of the files that was read", (p.file,))
            refs.extend(mine)
    c = check_view(ctx, list(dict.fromkeys(refs)))
    shown = set(refs)
    c.added = [a for a in c.added if a.unit.ref not in shown]
    return c


def check_passages(ctx: Context, passages: Sequence[PassageIn]) -> Check:
    """The closest passages, line by line: a line whose chain fits is kept and its chain added; any other line is left out (until what is kept is stable). Withhold when no line is
    left, or when the kept lines together do not fit."""
    texts = _line_texts(passages)
    refs_of = {lid: line_refs(ctx, p, text) for lid, (p, text) in texts.items()}
    keep = [lid for lid in texts]
    out = Check()
    worst: Optional[Check] = None
    for _ in range(4):
        displayed = {r for lid in keep for r in refs_of[lid]}
        dropped_now = []
        for lid in keep:
            p, _text = texts[lid]
            c = check_view(ctx, refs_of[lid], displayed - set(refs_of[lid])) if refs_of[lid] else \
                Check("withhold", WITHHELD_INCOMPLETE, "a quoted line is in no part of the files that was read", (p.file,))
            if c.status == "withhold":
                dropped_now.append(lid)
                out.dropped_reasons[lid] = c.reason
                out.files = tuple(dict.fromkeys(list(out.files) + list(c.files)))[:6]
                if worst is None or _RANK.get(c.reason, 0) > _RANK.get(worst.reason, 0):
                    worst = c
        if not dropped_now:
            break
        keep = [lid for lid in keep if lid not in dropped_now]
        out.dropped.extend(dropped_now)
    keep_refs = list(dict.fromkeys(r for lid in keep for r in refs_of[lid]))
    if not keep_refs:
        w = worst or Check("withhold", WITHHELD_INCOMPLETE, "no line could be checked")
        return Check("withhold", w.reason, w.detail, out.files or w.files, dropped=list(texts), dropped_reasons=dict(out.dropped_reasons), all_dropped=True)
    whole = check_view(ctx, keep_refs)
    if whole.status == "withhold":                         # the kept lines together do not fit: the reply is withheld (never a cut chain)
        return Check("withhold", whole.reason, whole.detail, whole.files, dropped=list(texts), dropped_reasons=dict(out.dropped_reasons))
    shown = set(keep_refs)
    out.added = [a for a in whole.added if a.unit.ref not in shown]
    if out.dropped:
        out.reason = worst.reason if worst else ""
        out.detail = worst.detail if worst else ""
    return out


def _line_texts(passages: Sequence[PassageIn]) -> Dict[str, Tuple[PassageIn, str]]:
    out: Dict[str, Tuple[PassageIn, str]] = {}
    for p in passages:
        for i, text in enumerate(split_lines(p.file, p.text), 1):
            out[f"{p.n}.{i}"] = (p, text)
    return out


# ── what the reply says and quotes (the app's own words: file names and reasons, never a document's text) ──────────────────────────────────────────────────
_WHY = {
    WITHHELD_CONFLICT: "two of your documents change the same provision and nothing here says which change applies",
    WITHHELD_UNRESOLVED: "a document changes this provision in a way the app cannot match to one line for certain",
    WITHHELD_INCOMPLETE: "the lines that change this provision could not all be read or quoted together",
    WITHHELD_UNAVAILABLE: "your files could not be read for changes (register the folder again to re-read it)",
}


def _names(files: Sequence[str]) -> str:
    names = [f'"{f}"' for f in list(dict.fromkeys(files))[:4]]
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else (names[0] if names else "")


def withheld_words(check: Check, asked: bool) -> List[str]:
    """The app's sentences for a reply that quotes nothing. The first one is the note recorded with the reply."""
    why = _WHY.get(check.reason, _WHY[WITHHELD_INCOMPLETE])
    files = _names(check.files)
    first = (f"I did not quote any line: {why}" + (f" ({files})." if files else ".")
             + " Quoting part of it could show a figure that a later document has replaced as if it still applied.")
    rest = ["Read " + files + " together to see which provision applies." if files else "Read the amending documents together to see which provision applies."]
    if asked:
        rest.append("The lines a model you authorized picked are not shown for this reason.")
    return [first, *rest]


class Guard:
    """The check of one question, made once: the whole folder read for what amends what, and the closest passages checked line by line (so a reply that would quote nothing
    is known before any model is asked)."""

    def __init__(self, question: str, passages: Sequence, units: Sequence, budget_seconds: float = ANALYSIS_BUDGET_SECONDS):
        self.passages = list(passages)
        self.pin = [PassageIn(p.n, p.source_id, p.file, p.text) for p in self.passages]
        self.by_ref = {}
        ins = []
        for u in units:
            x = UnitIn(u.source_id, u.path, u.idx, u.text, getattr(u, "locator", "") or u.path)
            self.by_ref[x.ref] = u
            ins.append(x)
        self.ctx = analyse(ins, question, budget_seconds)
        self.passages_check = check_passages(self.ctx, self.pin) if self.pin else Check()

    def check_selection(self, line_ids: Sequence[str]) -> Check:
        return check_selection(self.ctx, self.pin, line_ids)

    def sentence(self, check: Check) -> str:
        if not check.added:
            return ""
        k = len(check.added)
        files = _names([a.unit.path for a in check.added])
        return (f"The app added {k} line{'s' if k != 1 else ''} from {files}, because {'they change' if k != 1 else 'it changes'} a quoted line, "
                f"{'are' if k != 1 else 'is'} changed by one, or say{'' if k != 1 else 's'} when such a change applies; "
                "a quoted provision is never shown without the lines found to change it.")

    def dropped_sentences(self, check: Check) -> List[str]:
        if not check.dropped:
            return []
        k = len(check.dropped)
        why = _WHY.get(check.reason, _WHY[WITHHELD_INCOMPLETE])
        return [f"{k} line{'s' if k != 1 else ''} of these passages {'are' if k != 1 else 'is'} left out ([...]): {why}"
                + (f" ({_names(check.files)})." if check.files else ".")]

    def passage_citations(self, check: Check) -> List[Dict]:
        """The closest passages, each without its left-out lines (a visible [...] where lines are left out); a passage with no line left is not quoted."""
        out = []
        dropped = set(check.dropped)
        for p, pin in zip(self.passages, self.pin):
            lines = split_lines(pin.file, pin.text)
            keep = [i for i in range(1, len(lines) + 1) if f"{p.n}.{i}" not in dropped]
            if not keep:
                continue
            d = p.public()
            if len(keep) != len(lines):
                parts: List[str] = []
                for k, i in enumerate(keep):
                    if (k and i != keep[k - 1] + 1) or (k == 0 and i != 1):
                        parts.append("[...]")
                    parts.append(lines[i - 1])
                if keep[-1] != len(lines):
                    parts.append("[...]")
                d["passage"] = "\n\n".join(parts)
                d["excerpt"] = True
            out.append(d)
        return out

    def added_citations(self, check: Check, start: int) -> List[Dict]:
        out = []
        for k, a in enumerate(_doc_order(check.added)):
            u = self.by_ref.get(a.unit.ref)
            out.append({"n": start + k, "source": getattr(u, "source_name", ""), "source_id": a.unit.source_id, "locator": a.unit.locator, "passage": a.unit.text,
                        "added_by_app": True, "because": a.because})
        return out

    def added_record(self, check: Check) -> Dict:
        return {"count": len(check.added), "lines": [{"locator": a.unit.locator, "rule": a.rule, "because": a.because} for a in _doc_order(check.added)]}


def _doc_order(added: Sequence[Added]) -> List[Added]:
    return sorted(added, key=lambda a: (a.unit.path, a.unit.idx))
