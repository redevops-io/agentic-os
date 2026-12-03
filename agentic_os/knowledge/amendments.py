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
* ``value`` / scoped: when the sentence (or the line it is in) names a registered instrument by its title or by its signing date, what it changes is looked for inside that instrument only: the figure it replaces
  ("replaces the 25 in the seats summary"), or the line with all the words of the subject. ``instrument``: "Amendment 1 is revoked" links the heading of that instrument and its amending lines.
* ``defined_term``: a subject that is defined in quotation marks ("Security Sum" means ...) resolves to the one line that defines it.

An amender whose own signing date (heading, first three lines) is earlier than the one of the line it would amend is not linked to it: it is returned in ``Analysis.predating``. An amender that names an
instrument (two words or more) that is not registered is ``foreign``: unresolved, and about that instrument only.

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
#: Documents are untrusted, and several of the patterns below look back and forth inside one sentence: a sentence is only read when it is no longer than this, a line no longer than that, and a line makes at
#: most so many claims. A longer line is not read for amendments; it is reported in ``Analysis.too_long`` (a caller says so), never silently counted as read.
MAX_ANALYSED_CHARS = 4000
MAX_SENTENCE_CHARS = 1200
MAX_CLAIMS_PER_LINE = 12
HOPS = 3                      # how far a chain of amendments is followed (an amendment of an amendment of an amendment of a base)

#: What this extractor does not find. Each is a silent miss unless another rule of the caller catches it (dependencies.py documents its own).
LIMITS = (
    "an amendment worded without a section, an instrument title, a subject with its old value, a signing date, or a 'same as' (for example 'the uptime promise now stands at 99.9% in place of what was agreed before')",
    "a target that is only implied (a later instrument 'as amended' without saying what changed)",
    "instruments that are not among the lines it was given",
    "conditions and effective dates ('45 days after the Consent Notice'): they are not evaluated, and nothing is ordered by date",
    "any language other than English",
    "a line longer than MAX_ANALYSED_CHARS, or a sentence longer than MAX_SENTENCE_CHARS (a long line is reported in Analysis.too_long)",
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
    foreign: bool = False                    # it names an instrument (by a title of two words or more, or with a number) that is not among the documents: it concerns that instrument, not any registered one


@dataclass(frozen=True)
class Analysis:
    edges: Tuple[Edge, ...] = ()
    unresolved: Tuple[Unresolved, ...] = ()
    amenders: FrozenSet[Ref] = frozenset()   # every line recognised as amending, resolved or not
    predating: Tuple[Edge, ...] = ()         # links that the words support but that were not made: the amending instrument states an earlier signing date than the one it would amend
    too_long: Tuple[Ref, ...] = ()           # lines with words an amendment uses that were too long to be read for amendments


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
_DATE = re.compile(rf"\b(?:(?P<y1>\d{{4}})-(?P<m1>\d{{2}})-(?P<d1>\d{{2}})|(?P<mon2>{_MON})\s+(?P<d2>\d{{1,2}}),?\s+(?P<y2>\d{{4}})|(?P<d3>\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?\s+(?P<mon3>{_MON}),?\s+(?P<y3>\d{{4}}))\b")
_PARTIAL = re.compile(rf"\b(?P<d>\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?\s+(?P<mon>{_MON})\b(?!,?\s+\d{{4}})")
_SIGNING_REF = re.compile(r"\b(?:signed|executed|dated|made|entered\s+into)\b[\s:*]*(?:on\s+)?", re.I)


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


def partial_dates_in(text: str) -> List[Tuple[int, str]]:
    """(start, 'MM-DD') of every day and month written without a year ("9 March")."""
    return [(m.start(), f"{_MONTHS[m.group('mon').lower()]:02d}-{int(m.group('d')):02d}") for m in _PARTIAL.finditer(text or "") if 1 <= int(m.group("d")) <= 31]


_SIGNED = re.compile(r"\b(?:executed|signed|dated|made|entered into|concluded)\b[\s:*]*(?:on\s+)?", re.I)


def signing_date(document_head: str) -> Optional[str]:
    """The date the instrument says it was signed, from its own heading only (its first three lines): the first date written straight after executed/signed/dated/made."""
    line = document_head or ""
    for m in _SIGNED.finditer(line):
        for s, e, iso in dates_in(line[m.end():m.end() + 40]):
            if s == 0:
                return iso
    return None


# ── what a sentence says ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
_V = r"(?:amended|revised|varied|replaced|deleted|restated|substituted|superseded|revoked|changed|modified|rescinded|withdrawn|omitted|increased|reduced|raised|lowered|decreased|overridden)"
_BE = r"(?:is|are|shall\s+be|will\s+be|be|has\s+been|have\s+been)(?:\s+(?:hereby|further|now|each))*"
_ACT = r"(?:amend|vary|revise|replace|delete|restate|substitute|supersede|revoke|modify|rescind)(?:s|d)?"
_REPLACE = re.compile(r"\bin\s+place\s+of\b|\binstead\s+of\b|\b(?:is|are)\s+now\s+(?:[A-Z]{2,3}\s*)?[£$€]?\s*\d|\b(?:replaces|overrides|supersedes)\b", re.I)
_MONEY = r"(?:[A-Z]{2,3}\s*)?[£$€]?\s*\d[\d,]*(?:\.\d+)?(?:\s*(?:%|days?|months?|years?|weeks?|hours?|seats?|users?|licen[cs]es?|per\s+\w+))?"
_NUMBERS = re.compile(_MONEY)
_OLD = re.compile(r"\b(?:in\s+place\s+of|instead\s+of|replaces?|replacing|overrides?|supersedes?)\s+(?:the\s+)?(?P<old>[^,;.]*?\d[^,;.]*?)(?=\s+(?:in|of|under|with|from)\b|\s*[,;.]|$)", re.I)
_CHANGE_TO = re.compile(r"\b(?:(?:increased|reduced|raised|lowered|decreased|changed|amended|varied|revised|set|extended|shortened)\s+to|is\s+now|are\s+now|shall\s+be|will\s+be)\s+(?P<new>" + _MONEY + r")", re.I)
_INSTRUMENT = re.compile(r"^(?:Re:\s*)?(?P<t>(?:[A-Z][A-Za-z]*\s+){1,4}(?:No\.?\s*\d+|\d+|[A-Z]\b))\s+(?:is|are)\s+(?:hereby\s+)?(?:amended|revoked|withdrawn|superseded|replaced|restated|varied|cancelled|terminated)\b")
_PASSIVE = re.compile(rf"\b(?:in\s+place\s+of|instead\s+of)\b|\b{_BE}\s+(?:\w+\s+){{0,2}}?{_V}\b|\b(?:now\s+reads?|shall\s+read|stands?\s+for|now\s+stands?)\b", re.I)
_ACTIVE = re.compile(rf"\b(?:the\s+parties|parties|supplier|customer)\s+(?:hereby\s+|each\s+)?(?:agree\s+(?:to|that)\s+)?{_ACT}\b|\b(?:hereby)\s+{_ACT}\b", re.I)
_SENTENCE = re.compile(r"(?<=[a-z\)\"”’%])\.\s+(?=[A-Z\"“(])|;\s+")
_KINDS = r"(?:Section|Clause|Paragraph|Article|Schedule|Appendix|Annex|Exhibit|Part)"
_LOC = re.compile(rf"\b(?P<kind>{_KINDS})s?\s+(?P<n>\d+(?:\.\d+)*)(?:\s*\((?P<cap>[^()]{{2,60}})\))?")
_REFER = re.compile(r"\b(?:pursuant\s+to|subject\s+to|in\s+accordance\s+with|as\s+set\s+out\s+in|as\s+defined\s+in|referred\s+to\s+in|under|see)\s*$", re.I)
_TITLE_AFTER = re.compile(r"^\s*(?:,\s*)?of\s+(?:the\s+)?(?P<t>[A-Z][A-Za-z0-9&'’./\- ]*?(?:\s*\([^)]{1,30}\))?)(?=\s+(?:is|are|shall|will|be|hereby|now|has|have|and|as|so|by|to)\b|\s*[,;:]|\s*$)")
_FROMTO = re.compile(r"\bfrom\s+(?!time\s+to\s+time)(?P<old>[^,;]+?)\s+to\s+(?P<new>[^,;]+?)(?=\s*(?:[,;]|\.\s|\.$|$)|\s+(?:in|under|with)\b)", re.I)
_REPLACING = re.compile(r"\breplacing\s+[\"“](?P<old>[^\"”]+)[\"”]\s+with\s+[\"“](?P<new>[^\"”]+)[\"”]", re.I)
_SUBJECT = re.compile(rf"^(?:(?:The|Each|Every)\s+)?(?P<s>[A-Za-z][A-Za-z'’\- ]{{2,70}}?)\s+(?:{_BE}\s+(?:\w+\s+){{0,2}}?{_V}|now\s+reads?|shall\s+read|stands?\s+for|(?:shall\s+be|is|are|will\s+be)\s+now\b|(?:shall\s+be|is|are|will\s+be)\s+(?=[A-Z]{{2,3}}\s*[£$€]?\s*\d|[£$€]\s*\d))(?P<rest>.*)$", re.I | re.S)
_SAME_AS = re.compile(r"^(?:(?:The|Each)\s+)?(?P<s>[A-Za-z][A-Za-z'’\- ]{2,50}?)\s+(?:shall\s+be|is|are|will\s+be)\s+(?:the\s+same\s+as|equal\s+to|equivalent\s+to|identical\s+to)\s+(?:the\s+)?(?P<y>[A-Za-z][A-Za-z'’\- ]{2,50}?)\s*[.;,]?\s*$", re.I)
_MODAL = re.compile(r"\b(?:may|might|must|can|could|should|would|also|only|not|never|unless|if|that|which|who|whose)\b", re.I)
_TAIL = re.compile(r"\b(?:so\s+that|as\s+follows|by\s+(?:replacing|deleting|substituting|inserting|adding|striking|omitting|restating|the\s+following)|in\s+place\s+of|instead\s+of)\b|:", re.I)
_REPORTING = re.compile(r"\b(?:requires?|provides?|states?|says|specifies|establishes|directs|that|which|where|if|when)\b", re.I)
_NOT_SUBJECT = re.compile(r"^(?:this|these|the\s+parties|each\s+party|either\s+party|any\s+|all\s+|except|as\s+|where\s+|if\s+|subject\s+to|nothing|no\s+)", re.I)
_DATEREF = re.compile(r"\b(?:instrument|agreement|letter|order|notice|amendment|variation|addendum|deed|document|change\s+order|contract)\b[^.;]{0,40}?\b(?:signed|executed|dated|made|entered\s+into)\b(?:\s+on)?\s+(?P<d>[^.;]{6,30})", re.I)
_LEAD_NUMBER = re.compile(rf"^\s*(?P<kind>{_KINDS})?\s*(?P<n>\d+(?:\.\d+)*)\.?(?=[\s:(])")
_CAPTION = re.compile(r"^\s*(?:" + _KINDS + r"\s+)?\d+(?:\.\d+)*\.?\s*[\(\[]?(?P<c>[A-Za-z][A-Za-z '’\-/]{2,60}?)[\)\]]?\s*[:.–—\-]")
_RECITAL = re.compile(r"\b(?:the|THE)\s+(?P<t>[A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){0,5})(?=\s+(?:made|dated|of|entered|concluded)\b|\s*[,.;:(]|[ \t]*(?:\r?\n|$))")
_NUMBERING = re.compile(r"^\s*(?:\d+\.\s+)")

_DOC_PREFIX = re.compile(r"^DOC-[0-9A-Fa-f]+[_\- ]")


def title_words(lines: Sequence[DocLine]) -> FrozenSet[str]:
    """The distinctive words that name the instruments themselves (in file names and headings): they say which document a sentence is about, not what it is about."""
    out: Set[str] = set()
    seen: Set[str] = set()
    for l in lines:
        if l.doc not in seen:
            seen.add(l.doc)
            out |= content_stems(doc_title(l.doc))
            head = l.text.split("\n", 1)[0]
            if len(head.split()) <= 6:                                  # a heading that is a title ("LEASE OF UNIT 7, CINDER LANE"), not a sentence about something
                out |= content_stems(head)
    return frozenset(out)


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
    sentence: str = ""                  # the sentence it was read from (the titles of other instruments it mentions scope what it can mean)
    numbers: Tuple[str, ...] = ()       # value: the figures the sentence states
    context: str = ""                   # the whole line the sentence is in ("Re: the agreement signed on 9 March." is a sentence before it)


def sentences(text: str) -> List[str]:
    """The sentences of a line: a physical line that ends with . ; : ? or ! ends one (a clause per line, a message per line), and so does a SHORT line (a heading, a date line); a long line that stops mid-sentence is wrapped text and joins the next."""
    out: List[str] = []
    for part in re.split(r"(?<=[.;:?!])[ \t]*\r?\n", text or ""):
        pieces: List[str] = []
        for ln in re.split(r"\r?\n", part):
            if pieces and len(pieces[-1].strip()) >= 50 and not pieces[-1].rstrip().endswith(("-", ",")):
                pieces[-1] += " " + ln.strip()                      # the previous line ran to the margin: wrapped text
            elif pieces:
                pieces.append(ln.strip())                           # a short line is a heading, a date line, a one-line clause: it stands alone
            else:
                pieces.append(ln.strip())
        for piece in pieces:
            out += [x.strip() for x in _SENTENCE.split(piece) if x and x.strip()]
    return out


def _values(sentence: str) -> Tuple[str, str]:
    m = _REPLACING.search(sentence)
    if m:
        return m.group("old").strip(), m.group("new").strip()
    m = _FROMTO.search(sentence)
    if m:
        return m.group("old").strip(), m.group("new").strip()
    old = ""
    mo = _OLD.search(sentence)
    if mo:
        old = mo.group("old").strip()
    m = re.search(r"\b(?:to\s+read|now\s+reads?|shall\s+read|stands\s+for|operative\s+figure\s+is)\s+(?P<new>[^.;]+)", sentence, re.I)
    new = m.group("new").strip() if m else ""
    if not new:
        mc = _CHANGE_TO.search(sentence)
        new = mc.group("new").strip() if mc else ""
    return (old if re.search(r"\d", old) else "", new if re.search(r"\d|[\"\u201c]", new) else "")          # a value (a figure, a quotation), not "the manual"


def _only_reported(sentence: str, after: int) -> bool:
    """A provision that is only CITED: between it and the next amending verb the sentence reports ("Section 4 of the Act requires that the rates are increased"): the verb is about something else."""
    verb = _PASSIVE.search(sentence, after)
    return bool(verb) and bool(_REPORTING.search(sentence[after:verb.start()]))


def claims_of(text: str) -> List[_Claim]:
    """The amendments a line makes, as claims about what it changes (nothing is looked up here)."""
    out: List[_Claim] = []
    if len(text or "") > MAX_ANALYSED_CHARS:
        return out
    for raw in sentences(re.sub(r"[^\S\n]{2,}", " ", text or "")):
        if len(out) >= MAX_CLAIMS_PER_LINE:
            break
        if len(raw) > MAX_SENTENCE_CHARS:
            continue
        s = _NUMBERING.sub("", raw, count=1)
        m_same = _SAME_AS.match(s)
        if m_same and not _NOT_SUBJECT.match(m_same.group("s")):
            out.append(_Claim("same_as", s, subject=norm(m_same.group("s")), other=norm(m_same.group("y")), sentence=s))
            continue
        m_inst = _INSTRUMENT.match(s)
        if m_inst:
            out.append(_Claim("instrument", m_inst.group("t"), title=m_inst.group("t"), sentence=s))
            continue
        if not (_PASSIVE.search(s) or _ACTIVE.search(s) or _REPLACE.search(s)):
            continue
        old, new = _values(s)
        locs = [m for m in _LOC.finditer(s) if not _REFER.search(s[max(0, m.start() - 24):m.start()]) and not s.startswith("(", m.end()) and not _only_reported(s, m.end())]
        if locs:
            for i, m in enumerate(locs):
                tail = s[m.end():locs[i + 1].start()] if i + 1 < len(locs) else s[m.end():]
                title = _TITLE_AFTER.match(tail)
                title_text = title.group("t").strip() if title else ""
                if not title_text and i > 0 and out and out[-1].kind == "locator":
                    title_text = out[-1].title                       # "Section 6.3 and Section 5.1 of the Master Agreement": the title belongs to both
                out.append(_Claim("locator", m.group(0) + (" of " + title_text if title_text else ""), n=m.group("n"), loc_kind=m.group("kind").capitalize(),
                                  title=title_text, old=old, new=new, caption=m.group("cap") or "", sentence=s))
            continue
        dr = _DATEREF.search(s)
        if dr:
            ds = dates_in(dr.group("d"))
            if ds and ds[0][0] == 0:
                out.append(_Claim("date", s[dr.start():dr.start("d") + ds[0][1]].strip(), date=ds[0][2], old=old, new=new, sentence=s))
                continue
        sm = _SUBJECT.match(s)
        if sm is None and "," in s[:90]:
            sm = _SUBJECT.match(s.split(",", 1)[1].strip())            # "Following our conversation, the notice period is amended to 90 days"
        said = bool(old or new or _TAIL.search(sm.group("rest") if sm else ""))      # an amendment says what it becomes (a value, "so that", "by", "with", "as follows", a colon): "is amended yearly" does not
        if sm and said and not _NOT_SUBJECT.match(sm.group("s")) and not _MODAL.search(sm.group("s")) and not any(c.isdigit() for c in sm.group("s")):
            parts = re.split(r"\s+(?:in|under|of)\s+(?:the\s+|your\s+|our\s+|this\s+|that\s+)", sm.group("s"), maxsplit=1)        # "the notice period in your tenancy agreement": what changes, then where
            subj = parts[0]
            where = re.match(r"(?P<t>[A-Z][A-Za-z]*(?:\s+[A-Z][A-Za-z]*){1,4})\b", parts[1].strip()) if len(parts) > 1 else None
            out.append(_Claim("subject", subj, subject=norm(subj), old=old, new=new, sentence=s, title=where.group("t") if where else ""))
            continue
        nums = tuple(dict.fromkeys(x.strip() for x in _NUMBERS.findall(s) if re.search(r"\d", x)))
        if nums and (old or _REPLACE.search(s)) and not _NOT_SUBJECT.match(s) and not re.search(r"\b(?:may|might|must|can|could|should|would)\s+(?:\w+\s+){0,2}be\b", s, re.I):
            out.append(_Claim("value", old or nums[0], old=old, new=new, sentence=s, numbers=nums))      # no name for what changes, only figures: meaningful only next to the title of an instrument
    return out[:MAX_CLAIMS_PER_LINE]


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
            self.signed[d] = signing_date("\n".join(self.lines[refs[0]].text.split("\n")[:3]))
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
        return [d for d, h in self.heading.items() if h.startswith(t + " ")]

    def by_date(self, text: str, own: str) -> List[str]:
        """The documents whose signing date is written in this text after a signing word ("the agreement signed on 9 March 2025", "signed on 9 March": any year)."""
        found: List[str] = []
        for m in _SIGNING_REF.finditer(text or ""):
            tail = (text or "")[m.end():m.end() + 40]
            exact = [iso for st, e_, iso in dates_in(tail) if st == 0]
            partial = [md for st, md in partial_dates_in(tail) if st == 0]
            for d, iso in self.signed.items():
                if d != own and iso and ((exact and iso in exact) or (not exact and partial and iso[5:] in partial)) and d not in found:
                    found.append(d)
        return found

    def scope(self, c: "_Claim", own: str) -> List[str]:
        """The documents a claim is about, when it says so: a title in the sentence, a signing date in the sentence, or either in the line it is in."""
        for text in (c.sentence, c.context):
            found = self.titles_in(text, own) or self.by_date(text, own)
            if found:
                return found
        return []

    def titles_in(self, sentence: str, own: str) -> List[str]:
        """The documents whose own title (file name, or a short heading) is written in this sentence, as whole words: "in Addendum A", "the licence summary". The longest titles win ("Lease of Unit 4" over "Lease")."""
        hay = " " + norm(sentence) + " "
        found: Dict[str, int] = {}
        for d in self.docs:
            if d == own:
                continue
            for t in {self.stem_title[d], self.heading[d] if len(self.heading[d].split()) <= 8 else ""}:
                if t and (len(t.split()) >= 2 or any(c.isdigit() for c in t)) and (" " + t + " ") in hay:
                    found[d] = max(found.get(d, 0), len(t.split()))
        if not found:
            return []
        best = max(found.values())
        return [d for d, n in found.items() if n == best]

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
            for m in _RECITAL.finditer(self.lines[r].text[:MAX_ANALYSED_CHARS]):
                names.append(m.group("t"))
        found: List[str] = []
        for name in names:
            found += [d for d in self.docs_titled(name) if d != doc and d not in found]
        return found or None

    def states(self, r: Ref, value: str, amender_new: Optional[str]) -> bool:
        """Does this line state ``value`` as its current value? A line that is itself an amendment states its NEW value, not the one it replaced."""
        v = norm(value)
        if not v:
            return True
        if amender_new is not None:
            n = norm(amender_new)
            return bool(n) and (v == n or (" " + v + " ") in (" " + n + " "))
        return (" " + v + " ") in self.norm_of(r)


def _defines(text: str, subject: str) -> bool:
    for m in re.finditer(r"[\u201c\"']\s*([^\u201c\"'\u201d]{2,60}?)\s*[\u201d\"']\s*(?:means|shall\s+mean|has\s+the\s+meaning)", text or "", re.I):
        if norm(m.group(1)) == subject:
            return True
    return False


def _word_of(line: str, stems: FrozenSet[str]) -> str:
    """The first word of ``line`` (verbatim) whose stem is one of ``stems``."""
    for w in _WORD.findall(line or ""):
        if stem(w) in stems:
            return w
    return ""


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
    too_long: List[Ref] = []
    for n, (r, l) in enumerate(corpus.lines.items()):
        if n % 200 == 0:
            tick()
        if len(l.text) < 12 or not re.search(r"amend|revis|vari|replac|delet|restat|substitut|supersed|revok|chang|modif|rescind|withdr|omit|read|stands?\b|same\s+as|equal|identical|equivalent|increas|reduc|rais|lower|decreas|overrid|\bnow\b|place\s+of|instead\s+of|cancel|terminat", l.text, re.I):
            continue
        if len(l.text) > MAX_ANALYSED_CHARS:
            too_long.append(r)
            continue
        cl = claims_of(l.text)
        if cl:
            for c_ in cl:
                c_.context = l.text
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

    predating: List[Edge] = []

    def add(e: Edge) -> None:
        if (e.amender, e.target) not in seen_edges and e.amender != e.target:
            seen_edges.add((e.amender, e.target))
            da, dt = corpus.signed.get(e.amender[0]), corpus.signed.get(e.target[0])
            if da and dt and da < dt and e.target[0] != e.amender[0] and e.rule not in ("date_heading", "instrument_heading"):
                predating.append(e)                      # a written date is taken at face value; the words support the link but the dates do not: it is reported, not made
                return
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
        for c in claims[r]:
            tick()
            if c.kind == "locator":
                key = ("Schedule" if c.loc_kind == "Schedule" else c.loc_kind if c.loc_kind in ("Appendix", "Annex", "Exhibit") else "", c.n)
                pool = [x for x in corpus.by_number.get(key, ()) if x[0] != doc]
                scope = corpus.scope(c, doc) if not c.title else []
                if c.title:
                    titled = corpus.docs_titled(c.title)
                    pool = [x for x in pool if x[0] in titled]
                elif scope:
                    pool = [x for x in pool if x[0] in scope]
                else:
                    pool = [x for x in pool if x not in amenders]          # "Section 3.1 is revised..." starts with 3.1 too: an untitled reference is to the provision, not to another amendment of it
                    base = corpus.recital_docs(doc)
                    if base is not None:
                        pool = [x for x in pool if x[0] in base]
                if c.title and not corpus.docs_titled(c.title) and len(c.title.split()) >= 2:
                    unresolved.append(Unresolved(r, "locator", "no_candidate", c.anchor, (), content_stems(" ".join((c.title, c.caption))), foreign=True))
                    continue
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
                scope = corpus.scope(c, doc)
                if c.title:
                    named = [d for d in corpus.docs_titled(c.title) if d != doc]
                    if not named:
                        unresolved.append(Unresolved(r, "subject", "no_candidate", c.anchor, (), content_stems(c.title), foreign=True))
                        continue
                    scope = named
                inside = (lambda x: x[0] != doc and (not scope or x[0] in scope))
                tier1 = list(dict.fromkeys([x for x in corpus.by_caption.get(c.subject, ()) if inside(x)] + [x for x in corpus.containing(c.subject) if inside(x)]))
                tier1 = [x for x in tier1 if corpus.states(x, c.old, new_value.get(x) if x in amenders else None)] if c.old else tier1
                rule = "subject"
                defined = [x for x in tier1 if _defines(corpus.lines[x].text, c.subject)]
                if len(defined) == 1:
                    tier1, rule = defined, "defined_term"                 # the one line that defines the term ("Security Sum" means ...) is what an amendment of the term is about
                if not tier1 and scope and stems:
                    tier1 = [x for d in scope for x in corpus.docs[d] if x not in amenders and (x[1] != corpus.docs[d][0][1] or len(corpus.docs[d]) == 1) and stems <= corpus.words_of(x)]
                    rule = "subject_scoped"                               # inside the one instrument it names, the line that has all the words of the subject
                if tier1:
                    cands = tier1
                elif c.old and stems:
                    cands = [x for x in corpus.containing(norm(c.old)) + [x for x in amenders if norm(c.old) in norm(new_value.get(x, ""))] if inside(x) and (corpus.words_of(x) & stems)
                             and corpus.states(x, c.old, new_value.get(x) if x in amenders else None)]
                    rule = "subject_value"
                else:
                    cands = []
                cands = list(dict.fromkeys(cands))
                if len(cands) == 1:
                    add(Edge(r, cands[0], rule, c.anchor, _anchor(corpus.lines[cands[0]].text, c.old or c.subject) or _word_of(corpus.lines[cands[0]].text, stems) or c.subject))
                else:
                    unresolved.append(Unresolved(r, "subject", "ambiguous" if cands else "no_candidate", c.anchor, tuple(sorted(cands)), stems))
            elif c.kind == "value":
                scope = corpus.scope(c, doc)
                if scope:
                    found = [x for d in scope for x in corpus.docs[d] if any((" " + norm(n) + " ") in corpus.norm_of(x) for n in ((c.old,) if c.old else c.numbers))]
                    if not found and not c.old:
                        found = [x for d in scope for x in corpus.docs[d] if any(t in corpus.norm_of(x).split() for n in c.numbers for t in norm(n).split() if t.isdigit())]
                    found = list(dict.fromkeys(found))
                    if len(found) == 1:
                        add(Edge(r, found[0], "value", c.old or c.numbers[0], _anchor(corpus.lines[found[0]].text, c.old or c.numbers[0]) or (c.old or c.numbers[0])))
                    else:
                        unresolved.append(Unresolved(r, "value", "ambiguous" if found else "no_candidate", c.old or c.numbers[0], tuple(sorted(found)), content_stems(" ".join(corpus.stem_title[d] for d in scope))))
                elif c.old and len(norm(c.old).split()) >= 2:                  # no title named: a whole phrase with a figure in it ("GBP 2,075") that exactly one other line states as its current value
                    found = [x for x in corpus.containing(norm(c.old)) + [a_ for a_ in amenders if norm(c.old) in norm(new_value.get(a_, ""))]
                             if x[0] != doc and corpus.states(x, c.old, new_value.get(x) if x in amenders else None)]
                    found = list(dict.fromkeys(found))
                    if len(found) == 1:
                        add(Edge(r, found[0], "value", c.old, _anchor(corpus.lines[found[0]].text, c.old) or c.old))
            elif c.kind == "instrument":
                insts = [d for d in corpus.docs_titled(c.title) if d != doc]
                if len(insts) != 1:
                    unresolved.append(Unresolved(r, "instrument", "ambiguous" if insts else "no_candidate", c.anchor, (), content_stems(c.title), foreign=not insts))
                    continue
                head = corpus.docs[insts[0]][0]
                add(Edge(r, head, "instrument_heading", c.anchor, corpus.lines[head].text.split("\n", 1)[0][:80]))
                for t in corpus.docs[insts[0]]:
                    if t in amenders:
                        add(Edge(r, t, "instrument", c.anchor, corpus.lines[t].text.split("\n", 1)[0][:60]))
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
                head_line = "\n".join(corpus.lines[head].text.split("\n")[:3])
                written = next((head_line[x:y] for x, y, iso in dates_in(head_line) if iso == c.date), c.date)
                add(Edge(r, head, "date_heading", c.anchor, written))
                for t in theirs:
                    add(Edge(r, t, "date", c.anchor, corpus.lines[t].text.split("\n", 1)[0][:60]))
    still: List[Unresolved] = []
    for u in unresolved:
        base = corpus.recital_docs(u.amender[0]) if u.reason == "no_candidate" and not u.foreign else None
        da = corpus.signed.get(u.amender[0])
        if base and da and all(corpus.signed.get(b) and da < corpus.signed[b] for b in base):
            predating.append(Edge(u.amender, corpus.docs[base[0]][0], "unlinked", u.anchor, ""))
        else:
            still.append(u)
    return Analysis(tuple(edges), tuple(still), amenders, tuple(predating), tuple(too_long))
