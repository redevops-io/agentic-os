"""Which lines of a person's documents amend, or are amended by, other lines: found by text matching only, never by a model.

PURE. Document lines in, edges and unresolved amenders out. This module imports nothing of the application (no retrieval, no presentation, no store, no
network): ``agentic_os/knowledge/dependencies.py`` decides what to scan and what to say about it. It is shaped so that Context Runtime's
``context_planning.closure`` (``verify_dependencies``, ``ExplicitEdgeClosure``) can replace the closure half later: ``all_dependencies`` and
``verify_dependencies`` below are the same functions, and an edge is "verified" only when exactly one line matched.

Vocabulary (Context Runtime's): an edge ``(a, b)`` means "a depends on b". Here a line that amends another depends on it (it cannot be read alone:
it says what changes, not what it was), and the line that is amended depends on the amending one (it is no longer the whole story). So the relation is
used in both directions. An edge is ``verified`` or it does not exist; an amending line whose target cannot be found, or can be found in more than one
place, is ``unresolved``. Nothing is ever guessed to make an amender resolve.

What it recognises (and what it does not: see ``LIMITS``). An amending SENTENCE is one that says a provision "is amended / revised / varied / replaced /
deleted / restated / superseded / revoked / changed / modified" (or that the parties amend it, or that it now reads something else). Its target is named by

* ``locator``: ``Section|Clause|Paragraph|Article|Schedule|Appendix|Annex|Exhibit N``, optionally ``of <instrument title>``; found as the line that starts
  with that number, in the instrument whose file name (or heading) is exactly that title, or in the instrument the amending document's own recital names;
* ``subject``: ``The <subject> is varied from <old> to <new>`` (or ``... to read ...``): the line whose caption or text names that subject and, when an old
  value is written, states it (an amending line states its NEW value as its current one); a different wording for the same thing is matched only through
  words shared with exactly one line that also states the old value;
* ``date``: ``the change made by the instrument signed on <date>``: the one instrument whose own heading says it was signed on that date; its amending lines
  are the targets;
* ``same_as``: ``The <A> shall be the same as the <B>``: the lines captioned A and B.

A word such as "amended" with none of these is NOT an amender (so "Except as expressly modified by this instrument" and "as varied from time to time" are
not). An amender that matches no line, or more than one, is returned as ``unresolved`` with the candidates it had.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

VERIFIED = "verified"
UNRESOLVED = "unresolved"
HOPS = 3                      # how far a chain of amendments is followed (an amendment of an amendment of an amendment of a base)

#: What this extractor does not find. Each is a silent miss unless another rule of the caller catches it (dependencies.py documents its own).
LIMITS = (
    "an amendment worded without a section, an instrument title, a subject with its old value, a signing date, or a 'same as' (for example 'the uptime promise now stands at 99.9% in place of what was agreed before')",
    "a target that is only implied (a later instrument 'as amended' without saying what changed)",
    "instruments that are not among the lines it was given",
    "conditions and effective dates ('45 days after the Consent Notice'): they are not evaluated, and nothing is ordered by date",
    "any language other than English",
)

Ref = Tuple[str, int]         # (document, the place of the line in it)


@dataclass(frozen=True)
class DocLine:
    doc: str                  # the document's name: its path, unique among the documents given
    idx: int                  # the line's place in its document, from 0
    text: str                 # exactly as the file has it


@dataclass(frozen=True)
class Edge:
    amender: Ref
    target: Ref
    rule: str                 # locator | subject | subject_value | date | same_as | same_as_source
    anchor_amender: str       # the words of the amending line that name the target (verbatim)
    anchor_target: str        # the words of the target line that matched (verbatim)
    status: str = VERIFIED


@dataclass(frozen=True)
class Unresolved:
    amender: Ref
    kind: str                 # locator | subject | date | same_as
    reason: str               # ambiguous | no_candidate
    anchor: str               # the words of the amending line that name what it changes (verbatim)
    candidates: Tuple[Ref, ...] = ()
    terms: FrozenSet[str] = frozenset()      # stems of the words that say what it changes (not generic ones)
    status: str = UNRESOLVED


@dataclass(frozen=True)
class Analysis:
    edges: Tuple[Edge, ...] = ()
    unresolved: Tuple[Unresolved, ...] = ()
    amenders: FrozenSet[Ref] = frozenset()   # every line recognised as amending, resolved or not


# ── closure: the same two functions as context_runtime.context_planning.closure (conformance is tested when that file is present) ────────────────────────
def all_dependencies(seed: str, depends_on: Mapping[str, Sequence[str]], hops: int = 64) -> List[str]:
    """Every transitive dependency of ``seed``, in breadth-first declaration order. Pure."""
    out: List[str] = []
    seen = {seed}
    frontier = [seed]
    for _ in range(max(0, hops)):
        nxt: List[str] = []
        for n in frontier:
            for d in depends_on.get(n, ()):
                if d not in seen:
                    seen.add(d)
                    out.append(d)
                    nxt.append(d)
        frontier = nxt
        if not frontier:
            break
    return out


def verify_dependencies(kept: Sequence[str], depends_on: Mapping[str, Sequence[str]], partial: Sequence[str] = ()) -> Tuple[Tuple[str, str], ...]:
    """The (item, dependency) pairs where ``item`` is kept but its direct dependency is not. Empty = closed. A dependency kept only in part does not satisfy."""
    keep, part = set(kept), set(partial)
    return tuple((a, d) for a in kept for d in depends_on.get(a, ()) if d not in keep or d in part)


def neighbours(edges: Sequence[Edge]) -> Dict[Ref, List[Ref]]:
    """Both directions of every verified edge, in the order the edges were found."""
    out: Dict[Ref, List[Ref]] = defaultdict(list)
    for e in edges:
        if e.status != VERIFIED:
            continue
        if e.target not in out[e.amender]:
            out[e.amender].append(e.target)
        if e.amender not in out[e.target]:
            out[e.target].append(e.amender)
    return out


def closure(seeds: Iterable[Ref], edges: Sequence[Edge], hops: int = HOPS) -> List[Tuple[Ref, int]]:
    """The lines connected to ``seeds`` by verified edges within ``hops`` steps, nearest first, as (line, distance). A seed is not returned. Terminates on cycles."""
    adj = neighbours(edges)
    seeds = list(dict.fromkeys(seeds))
    seen = set(seeds)
    out: List[Tuple[Ref, int]] = []
    frontier = seeds
    for d in range(1, max(0, hops) + 1):
        nxt: List[Ref] = []
        for n in frontier:
            for m in adj.get(n, ()):
                if m not in seen:
                    seen.add(m)
                    out.append((m, d))
                    nxt.append(m)
        frontier = nxt
        if not frontier:
            break
    return out


# ── words ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def norm(text: str) -> str:
    return " ".join(_WORD.findall((text or "").casefold()))


def stem(w: str) -> str:
    w = w.casefold()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    for suf, minimum in (("ing", 6), ("ment", 7), ("ed", 5), ("ly", 6)):
        if len(w) >= minimum and w.endswith(suf):
            return w[:-len(suf)]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


#: words that are in nearly every contract: sharing one says nothing about what a line changes
_GENERIC_WORDS = ("a an and are as at be by for from has have in is it its of on or that the this to was were will with not you your we our i my me do does did can could should "
                  "would what which who when where how whom any all each per than then there their they them these those such other more most some under over into upon within without "
                  "agreement agreements contract contracts services service master party parties section clause paragraph article schedule appendix annex exhibit instrument instruments "
                  "amendment amendments amend amended variation variations vary varied change changes changed order orders letter letters side supplemental addendum addenda notice "
                  "folder folders document documents file files term terms period periods date dates amount amounts value values figure figures number numbers time apply applies applied "
                  "applicable currently current now effect force provision provisions following above below said hereby herein herewith customer supplier provider client company "
                  "respect regard related relating question please tell show give state say determine").split()
GENERIC = frozenset(stem(w) for w in _GENERIC_WORDS)


def content_stems(text: str) -> FrozenSet[str]:
    return frozenset(s for s in (stem(w) for w in _WORD.findall((text or "").casefold())) if len(s) > 2 and s not in GENERIC and not s.isdigit())


# ── dates ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
_MONTHS = {m: i for i, m in enumerate("january february march april may june july august september october november december".split(), 1)}
_MON = "(?:" + "|".join(m.capitalize() for m in _MONTHS) + ")"
_DATE = re.compile(rf"\b(?:(?P<y1>\d{{4}})-(?P<m1>\d{{2}})-(?P<d1>\d{{2}})|(?P<mon2>{_MON})\s+(?P<d2>\d{{1,2}}),?\s+(?P<y2>\d{{4}})|(?P<d3>\d{{1,2}})\s+(?P<mon3>{_MON}),?\s+(?P<y3>\d{{4}}))\b")


def dates_in(text: str) -> List[Tuple[int, int, str]]:
    """(start, end, ISO date) of every date in the text, in the three written forms the documents use (2022-08-18, August 18, 2022, 18 August 2022)."""
    out = []
    for m in _DATE.finditer(text or ""):
        if m.group("y1"):
            y, mo, d = int(m.group("y1")), int(m.group("m1")), int(m.group("d1"))
        elif m.group("mon2"):
            y, mo, d = int(m.group("y2")), _MONTHS[m.group("mon2").lower()], int(m.group("d2"))
        else:
            y, mo, d = int(m.group("y3")), _MONTHS[m.group("mon3").lower()], int(m.group("d3"))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            out.append((m.start(), m.end(), f"{y:04d}-{mo:02d}-{d:02d}"))
    return out


_SIGNED = re.compile(r"\b(?:executed|signed|dated|made|entered into|concluded)\b(?:\s+on)?\s+", re.I)


def signing_date(document_first_line: str) -> Optional[str]:
    """The date the instrument says it was signed, from its own first line only (the heading): the first date after executed/signed/dated/made."""
    line = document_first_line or ""
    for m in _SIGNED.finditer(line):
        for s, e, iso in dates_in(line[m.end():m.end() + 40]):
            if s == 0:
                return iso
    return None


# ── what a sentence says ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
_V = r"(?:amended|revised|varied|replaced|deleted|restated|substituted|superseded|revoked|changed|modified|rescinded|withdrawn|omitted)"
_BE = r"(?:is|are|shall\s+be|will\s+be|be|has\s+been|have\s+been)(?:\s+(?:hereby|further|now|each))*"
_ACT = r"(?:amend|vary|revise|replace|delete|restate|substitute|supersede|revoke|modify|rescind)(?:s|d)?"
_PASSIVE = re.compile(rf"\b{_BE}\s+(?:\w+\s+){{0,2}}?{_V}\b|\b(?:now\s+reads?|shall\s+read|stands?\s+for|now\s+stands?)\b", re.I)
_ACTIVE = re.compile(rf"\b(?:the\s+parties|parties|supplier|customer)\s+(?:hereby\s+|each\s+)?(?:agree\s+(?:to|that)\s+)?{_ACT}\b|\b(?:hereby)\s+{_ACT}\b", re.I)
_SENTENCE = re.compile(r"(?<=[a-z\)\"”’%])\.\s+(?=[A-Z\"“(])|;\s+")
_KINDS = r"(?:Section|Clause|Paragraph|Article|Schedule|Appendix|Annex|Exhibit|Part)"
_LOC = re.compile(rf"\b(?P<kind>{_KINDS})s?\s+(?P<n>\d+(?:\.\d+)*)(?:\s*\((?P<cap>[^()]{{2,60}})\))?")
_REFER = re.compile(r"\b(?:pursuant\s+to|subject\s+to|in\s+accordance\s+with|as\s+set\s+out\s+in|as\s+defined\s+in|referred\s+to\s+in|under|see)\s*$", re.I)
_TITLE_AFTER = re.compile(r"^\s*(?:,\s*)?of\s+(?:the\s+)?(?P<t>[A-Z][A-Za-z0-9&'’./\- ]*?(?:\s*\([^)]{1,30}\))?)(?=\s+(?:is|are|shall|will|be|hereby|now|has|have|and|as|so|by|to)\b|\s*[,;:]|\s*$)")
_FROMTO = re.compile(r"\bfrom\s+(?!time\s+to\s+time)(?P<old>[^,;]+?)\s+to\s+(?P<new>[^,;]+?)(?=\s*(?:[,;]|\.\s|\.$|$)|\s+(?:in|under|with)\b)", re.I)
_REPLACING = re.compile(r"\breplacing\s+[\"“](?P<old>[^\"”]+)[\"”]\s+with\s+[\"“](?P<new>[^\"”]+)[\"”]", re.I)
_SUBJECT = re.compile(rf"^(?:(?:The|Each|Every)\s+)?(?P<s>[A-Za-z][A-Za-z'’\- ]{{2,70}}?)\s+(?:{_BE}\s+(?:\w+\s+){{0,2}}?{_V}|now\s+reads?|shall\s+read|stands?\s+for)\b(?P<rest>.*)$", re.I | re.S)
_SAME_AS = re.compile(r"^(?:(?:The|Each)\s+)?(?P<s>[A-Za-z][A-Za-z'’\- ]{2,50}?)\s+(?:shall\s+be|is|are|will\s+be)\s+(?:the\s+same\s+as|equal\s+to|equivalent\s+to|identical\s+to)\s+(?:the\s+)?(?P<y>[A-Za-z][A-Za-z'’\- ]{2,50}?)\s*[.;,]?\s*$", re.I)
_MODAL = re.compile(r"\b(?:may|might|must|can|could|should|would|also|only|not|never|unless|if|that|which|who|whose)\b", re.I)
_TAIL = re.compile(r"\b(?:so\s+that|as\s+follows|by\s+(?:replacing|deleting|substituting|inserting|adding|striking|omitting|restating|the\s+following)|in\s+place\s+of|instead\s+of)\b|:", re.I)
_NOT_SUBJECT = re.compile(r"^(?:this|these|the\s+parties|each\s+party|either\s+party|any\s+|all\s+|except|as\s+|where\s+|if\s+|subject\s+to|nothing|no\s+)", re.I)
_DATEREF = re.compile(r"\b(?:instrument|agreement|letter|order|notice|amendment|variation|addendum|deed|document|change\s+order|contract)\b[^.;]{0,40}?\b(?:signed|executed|dated|made|entered\s+into)\b(?:\s+on)?\s+(?P<d>[^.;]{6,30})", re.I)
_LEAD_NUMBER = re.compile(rf"^\s*(?P<kind>{_KINDS})?\s*(?P<n>\d+(?:\.\d+)*)\.?(?=[\s:(])")
_CAPTION = re.compile(r"^\s*(?:" + _KINDS + r"\s+)?\d+(?:\.\d+)*\.?\s*[\(\[]?(?P<c>[A-Za-z][A-Za-z '’\-/]{2,60}?)[\)\]]?\s*[:.–—\-]")
_RECITAL = re.compile(r"\bthe\s+(?P<t>[A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){0,5})\s+(?:made|dated|of|entered|concluded)\b")
_NUMBERING = re.compile(r"^\s*(?:\d+\.\s+)")

_DOC_PREFIX = re.compile(r"^DOC-[0-9A-Fa-f]+[_\- ]")


def doc_title(doc: str) -> str:
    """The title a document's file name gives it: ``DOC-D8F449_Supplemental_Agreement_First.txt`` is 'supplemental agreement first'."""
    base = re.split(r"[\\/:]", doc)[-1]
    base = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", base)
    return re.sub(r"^the ", "", norm(_DOC_PREFIX.sub("", base).replace("_", " ")))


@dataclass
class _Claim:
    kind: str                           # locator | subject | date | same_as
    anchor: str
    n: str = ""                         # locator: the number
    loc_kind: str = ""
    title: str = ""                     # locator: the instrument it names, as written
    subject: str = ""                   # subject / same_as: what changes
    other: str = ""                     # same_as: what it becomes the same as
    old: str = ""
    new: str = ""
    date: str = ""                      # date: ISO
    caption: str = ""                   # locator: a caption written after the number: "Section 5.1 (Warranty Period)"


def sentences(text: str) -> List[str]:
    return [s.strip() for s in _SENTENCE.split(text or "") if s and s.strip()]


def _values(sentence: str) -> Tuple[str, str]:
    m = _REPLACING.search(sentence)
    if m:
        return m.group("old").strip(), m.group("new").strip()
    m = _FROMTO.search(sentence)
    if m:
        return m.group("old").strip(), m.group("new").strip()
    m = re.search(r"\b(?:to\s+read|now\s+reads?|shall\s+read|stands\s+for|operative\s+figure\s+is)\s+(?P<new>[^.;]+)", sentence, re.I)
    new = m.group("new").strip() if m else ""
    return ("", new if re.search(r"\d|[\"\u201c]", new) else "")          # a value (a figure, a quotation), not "the manual"


def claims_of(text: str) -> List[_Claim]:
    """The amendments a line makes, as claims about what it changes (nothing is looked up here)."""
    out: List[_Claim] = []
    for raw in sentences(text):
        s = _NUMBERING.sub("", raw, count=1)
        m_same = _SAME_AS.match(s)
        if m_same and not _NOT_SUBJECT.match(m_same.group("s")):
            out.append(_Claim("same_as", s, subject=norm(m_same.group("s")), other=norm(m_same.group("y"))))
            continue
        if not (_PASSIVE.search(s) or _ACTIVE.search(s)):
            continue
        old, new = _values(s)
        locs = [m for m in _LOC.finditer(s) if not _REFER.search(s[max(0, m.start() - 24):m.start()])]
        if locs:
            for i, m in enumerate(locs):
                tail = s[m.end():locs[i + 1].start()] if i + 1 < len(locs) else s[m.end():]
                title = _TITLE_AFTER.match(tail)
                title_text = title.group("t").strip() if title else ""
                if not title_text and i > 0 and out and out[-1].kind == "locator":
                    title_text = out[-1].title                       # "Section 6.3 and Section 5.1 of the Master Agreement": the title belongs to both
                out.append(_Claim("locator", m.group(0) + (" of " + title_text if title_text else ""), n=m.group("n"), loc_kind=m.group("kind").capitalize(),
                                  title=title_text, old=old, new=new, caption=m.group("cap") or ""))
            continue
        dr = _DATEREF.search(s)
        if dr:
            ds = dates_in(dr.group("d"))
            if ds and ds[0][0] == 0:
                out.append(_Claim("date", s[dr.start():dr.start("d") + ds[0][1]].strip(), date=ds[0][2], old=old, new=new))
                continue
        sm = _SUBJECT.match(s)
        said = bool(old or new or _TAIL.search(sm.group("rest") if sm else ""))      # an amendment says what it becomes (a value, "so that", "by", "with", "as follows", a colon): "is amended yearly" does not
        if sm and said and not _NOT_SUBJECT.match(sm.group("s")) and not _MODAL.search(sm.group("s")) and not any(c.isdigit() for c in sm.group("s")):
            subj = sm.group("s")
            out.append(_Claim("subject", s[:sm.end("s")], subject=norm(subj), old=old, new=new))
    return out


# ── the corpus ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class _Corpus:
    def __init__(self, lines: Sequence[DocLine]):
        self.lines = {(l.doc, l.idx): l for l in lines}
        self.docs: Dict[str, List[Ref]] = defaultdict(list)
        for l in lines:
            self.docs[l.doc].append((l.doc, l.idx))
        for d in self.docs.values():
            d.sort(key=lambda r: r[1])
        self.stem_title = {d: doc_title(d) for d in self.docs}
        self.heading: Dict[str, str] = {}
        self.signed: Dict[str, Optional[str]] = {}
        for d, refs in self.docs.items():
            first = self.lines[refs[0]].text.split("\n", 1)[0]
            self.heading[d] = norm(first)
            self.signed[d] = signing_date(first)
        self.by_number: Dict[Tuple[str, str], List[Ref]] = defaultdict(list)
        self.caption: Dict[Ref, str] = {}
        self.by_caption: Dict[str, List[Ref]] = defaultdict(list)
        self._words: Dict[Ref, FrozenSet[str]] = {}
        self._norm: Dict[Ref, str] = {}
        for r, l in self.lines.items():
            m = _LEAD_NUMBER.match(l.text)
            if m:
                kind = (m.group("kind") or "").capitalize()
                self.by_number[("Schedule" if kind == "Schedule" else kind if kind in ("Appendix", "Annex", "Exhibit") else "", m.group("n"))].append(r)
            c = _CAPTION.match(l.text.split("\n", 1)[0])
            if c:
                self.caption[r] = norm(c.group("c"))
                self.by_caption[self.caption[r]].append(r)
        self._post: Optional[Dict[str, List[Ref]]] = None
        self._recital: Dict[str, Optional[List[str]]] = {}

    def norm_of(self, r: Ref) -> str:
        if r not in self._norm:
            self._norm[r] = " " + norm(self.lines[r].text) + " "
        return self._norm[r]

    def _index(self) -> Dict[str, List[Ref]]:
        if self._post is None:
            post: Dict[str, List[Ref]] = defaultdict(list)
            for r in self.lines:
                for w in set(self.norm_of(r).split()):
                    post[w].append(r)
            self._post = post
        return self._post

    def containing(self, phrase: str) -> List[Ref]:
        """Every line whose words contain this phrase (as whole words, in order): found through the rarest word of the phrase, so the cost does not grow with the whole folder."""
        words = phrase.split()
        if not words:
            return []
        post = self._index()
        lists = [post.get(w) for w in words]
        if any(x is None for x in lists):
            return []
        rare = min(lists, key=len)
        needle = " " + " ".join(words) + " "
        return [r for r in rare if needle in self.norm_of(r)]

    def words_of(self, r: Ref) -> FrozenSet[str]:
        if r not in self._words:
            self._words[r] = content_stems(self.lines[r].text)
        return self._words[r]

    def docs_titled(self, title: str) -> List[str]:
        t = re.sub(r"^the ", "", norm(title))
        if not t:
            return []
        exact = [d for d, s in self.stem_title.items() if s == t]
        if exact:
            return exact
        exact = [d for d, h in self.heading.items() if h == t]
        if exact:
            return exact
        if len(t.split()) >= 2:
            return [d for d, h in self.heading.items() if h.startswith(t + " ")]
        return []

    def recital_docs(self, doc: str) -> Optional[List[str]]:
        """The documents the amending document's own recital names as its base ("the Master Services Agreement of ..."), when they exist among the documents; None when it names none."""
        if doc in self._recital:
            return self._recital[doc]
        self._recital[doc] = self._recital_of(doc)
        return self._recital[doc]

    def _recital_of(self, doc: str) -> Optional[List[str]]:
        refs = self.docs[doc][:3]
        names: List[str] = []
        for r in refs:
            for m in _RECITAL.finditer(self.lines[r].text):
                names.append(m.group("t"))
        for name in names:
            found = [d for d in self.docs_titled(name) if d != doc]
            if found:
                return found
        return None

    def states(self, r: Ref, value: str, amender_new: Optional[str]) -> bool:
        """Does this line state ``value`` as its current value? A line that is itself an amendment states its NEW value, not the one it replaced."""
        v = norm(value)
        if not v:
            return True
        if amender_new is not None:
            n = norm(amender_new)
            return bool(n) and (v == n or (" " + v + " ") in (" " + n + " "))
        return (" " + v + " ") in self.norm_of(r)


def _anchor(line: str, needle: str) -> str:
    """The words of ``line`` that carry ``needle`` (verbatim), for a reader and for a gate to check."""
    i = line.casefold().find(needle.casefold())
    return line[i:i + len(needle)] if i >= 0 else ""


class AnalysisTimeout(Exception):
    """The analysis did not finish within its budget; nothing of it is usable (a caller says so and claims nothing about amendments)."""


def analyse(lines: Sequence[DocLine], budget_seconds: Optional[float] = None) -> Analysis:
    """Every amending line among ``lines``, resolved to the line it changes when exactly one line matches, otherwise unresolved. Deterministic; no model.
    With ``budget_seconds`` the work stops with :class:`AnalysisTimeout` when it runs over (checked between lines and between claims)."""
    started = time.monotonic()

    def tick() -> None:
        if budget_seconds is not None and time.monotonic() - started > budget_seconds:
            raise AnalysisTimeout()
    corpus = _Corpus([l for l in lines if (l.text or "").strip()])
    claims: Dict[Ref, List[_Claim]] = {}
    for n, (r, l) in enumerate(corpus.lines.items()):
        if n % 2000 == 0:
            tick()
        if len(l.text) < 12 or not re.search(r"amend|revis|vari|replac|delet|restat|substitut|supersed|revok|chang|modif|rescind|withdr|omit|read|stands?\b|same\s+as|equal|identical|equivalent", l.text, re.I):
            continue
        cl = claims_of(l.text)
        if cl:
            claims[r] = cl
    new_value: Dict[Ref, str] = {}
    for r, cl in claims.items():
        for c in cl:
            if c.new:
                new_value.setdefault(r, c.new)
    amenders = frozenset(claims)
    edges: List[Edge] = []
    unresolved: List[Unresolved] = []
    seen_edges: Set[Tuple[Ref, Ref]] = set()

    def add(e: Edge) -> None:
        if (e.amender, e.target) not in seen_edges and e.amender != e.target:
            seen_edges.add((e.amender, e.target))
            edges.append(e)

    def settle(r: Ref, c: _Claim, cands: List[Ref], rule: str, anchor_t) -> None:
        cands = list(dict.fromkeys(cands))
        if len(cands) == 1:
            add(Edge(r, cands[0], rule, c.anchor, anchor_t(cands[0])))
        else:
            unresolved.append(Unresolved(r, c.kind, "ambiguous" if cands else "no_candidate", c.anchor, tuple(sorted(cands)),
                                         content_stems(" ".join((c.subject, c.title, c.caption)))))

    for r in sorted(claims):
        doc = r[0]
        tick()
        for c in claims[r]:
            if c.kind == "locator":
                key = ("Schedule" if c.loc_kind == "Schedule" else c.loc_kind if c.loc_kind in ("Appendix", "Annex", "Exhibit") else "", c.n)
                pool = [x for x in corpus.by_number.get(key, ()) if x[0] != doc]
                if c.title:
                    titled = corpus.docs_titled(c.title)
                    pool = [x for x in pool if x[0] in titled]
                else:
                    pool = [x for x in pool if x not in amenders]          # "Section 3.1 is revised..." starts with 3.1 too: an untitled reference is to the provision, not to another amendment of it
                    base = corpus.recital_docs(doc)
                    if base is not None:
                        pool = [x for x in pool if x[0] in base]
                settle(r, c, pool, "locator", lambda t, c=c: _anchor(corpus.lines[t].text, c.n) or c.n)
            elif c.kind == "same_as":
                for which, name in (("same_as", c.subject), ("same_as_source", c.other)):
                    pool = [x for x in corpus.by_caption.get(name, ()) if x[0] != doc]
                    if not pool:
                        pool = [x for x in corpus.containing(name) if x[0] != doc and x not in amenders]
                    cands = list(dict.fromkeys(pool))
                    if len(cands) == 1:
                        add(Edge(r, cands[0], which, c.anchor, _anchor(corpus.lines[cands[0]].text, name) or name))
                    else:
                        unresolved.append(Unresolved(r, "same_as", "ambiguous" if cands else "no_candidate", c.anchor, tuple(sorted(cands)), content_stems(name)))
            elif c.kind == "subject":
                stems = content_stems(c.subject)
                tier1 = list(dict.fromkeys([x for x in corpus.by_caption.get(c.subject, ()) if x[0] != doc] + [x for x in corpus.containing(c.subject) if x[0] != doc]))
                tier1 = [x for x in tier1 if corpus.states(x, c.old, new_value.get(x) if x in amenders else None)] if c.old else tier1
                rule = "subject"
                if tier1:
                    cands = tier1
                elif c.old and stems:
                    cands = [x for x in corpus.containing(norm(c.old)) + [x for x in amenders if norm(c.old) in norm(new_value.get(x, ""))] if x[0] != doc and (corpus.words_of(x) & stems)
                             and corpus.states(x, c.old, new_value.get(x) if x in amenders else None)]
                    rule = "subject_value"
                else:
                    cands = []
                cands = list(dict.fromkeys(cands))
                if len(cands) == 1:
                    add(Edge(r, cands[0], rule, c.anchor, _anchor(corpus.lines[cands[0]].text, c.old or c.subject) or c.subject))
                else:
                    unresolved.append(Unresolved(r, "subject", "ambiguous" if cands else "no_candidate", c.anchor, tuple(sorted(cands)), stems))
            elif c.kind == "date":
                insts = [d for d, iso in corpus.signed.items() if iso == c.date and d != doc]
                if len(insts) != 1:
                    unresolved.append(Unresolved(r, "date", "ambiguous" if insts else "no_candidate", c.anchor, (), frozenset()))
                    continue
                theirs = [x for x in corpus.docs[insts[0]] if x in amenders]
                if not theirs:
                    unresolved.append(Unresolved(r, "date", "no_candidate", c.anchor, (), frozenset()))
                    continue
                head = corpus.docs[insts[0]][0]
                head_line = corpus.lines[head].text.split("\n", 1)[0]
                written = next((head_line[x:y] for x, y, iso in dates_in(head_line) if iso == c.date), c.date)
                add(Edge(r, head, "date_heading", c.anchor, written))
                for t in theirs:
                    add(Edge(r, t, "date", c.anchor, corpus.lines[t].text.split("\n", 1)[0][:60]))
    return Analysis(tuple(edges), tuple(unresolved), amenders)
