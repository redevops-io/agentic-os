"""Which lines of a person's documents amend which others: found by text matching only, never by a model, and built to ABSTAIN rather than guess.

PURE. Lines of documents in; verified edges, supporting lines, conflicts and unresolved amending statements out. This module imports nothing of the application (no retrieval, no presentation, no store,
no network): ``amendment_guard.py`` decides what a reply adds, leaves out or withholds. It is not a legal reasoner: it does not decide which provision is in
force, orders nothing by date except to refuse an amender signed before its target, and evaluates no condition. It is shaped so that Context Runtime's ``context_planning.closure``
(``verify_dependencies``, ``ExplicitEdgeClosure``) can replace the closure half later: ``all_dependencies`` and ``verify_dependencies`` below are the same functions.

An edge is ``verified`` only when exactly one line matches what the amending sentence names, in one of these forms and no other:

* ``locator``: ``Section|Clause|Paragraph|Article|Schedule|Appendix|Annex|Exhibit|Part N`` with ``of <instrument title>`` (the file name or heading that IS that title); or, without a title, the number
  inside the instrument that the amending document's own recital or heading names ("the Master Services Agreement of ..."), agreeing with the date it gives. No recital, no edge.
* ``subject``: ``The <subject> is varied from <old> to <new>``: the one line that has those words AND states the old value (an amending line states its new value, not the one it replaced); or
  ``... is amended to read <new>``: the one line whose caption IS the subject.
* ``defined_term``: a subject that exactly one line defines in quotation marks ("Security Sum" means ...).
* ``same_as`` / ``same_as_source``: ``The <A> shall be the same as the <B>``: the one line captioned A and the one captioned B.
* ``date`` / ``date_heading``: ``the change made by the instrument signed on <full date>``: the one instrument whose own heading says it was signed then, and its amending lines.
* ``instrument`` / ``instrument_heading``: ``<Title> is revoked``: the one instrument with that title, its heading and its amending lines.

SUPPORT (``effect``, ``condition``): the statements of an amending instrument about when it takes effect or ends, and the statements of another instrument that satisfies or withdraws a condition of it,
are lines a reader needs beside the amendment; an instrument it refers to that cannot be found makes the amendment unresolved.

Everything else that reads like a change is UNRESOLVED, never silently dropped: a claim that matched no line or more than one; a sentence that says something is changed in a way none of the forms above
reads ("unparsed"); an amender dated before its target ("predating"); a line or sentence too long to read ("unread"). A word such as "amended" in ordinary boilerplate ("as amended from time to time",
"may be varied only in writing", "supersedes all prior agreements") is not a change. See ``LIMITS`` for what is still invisible.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

VERIFIED = "verified"
UNRESOLVED = "unresolved"
HOPS = 64                          # a chain is followed to its end: a chain that is cut is an incomplete chain (the cap on what is offered is the caller's)
MAX_ANALYSED_CHARS = 20_000        # a longer line is not read (it is reported as unread when it uses words of change)
MAX_SENTENCE_CHARS = 1200          # nor a longer sentence (documents are untrusted, and the patterns look back and forth inside one sentence)
MAX_CLAIMS_PER_LINE = 24
MAX_SIGNAL_SCAN_CHARS = 200_000

#: Rules of edges that say one line changes another. ``date_heading``/``instrument_heading`` point at the heading that identifies the instrument meant.
CHANGE_RULES = ("locator", "subject", "defined_term", "same_as", "date", "instrument")
HEADING_RULES = ("date_heading", "instrument_heading", "same_as_source")
SUPPORT_RULES = ("effect", "condition")

LIMITS = (
    "a change written with none of the words of change this module looks for (a bare new figure: 'the fee for 2027 is EUR 12', a table that simply states new rates)",
    "a change whose subject is named by a synonym that shares no word with the question or with any offered line",
    "instruments that are not among the lines given (and, for an instrument named by title, one the question does not mention)",
    "whether a condition has happened, which provision is in force on a date, and any ordering beyond refusing an amender dated before its target",
    "any language but English",
)

Ref = Tuple[str, int]


@dataclass(frozen=True)
class DocLine:
    doc: str                  # the document's name: unique among the documents given
    idx: int                  # the line's place in its document, from 0
    text: str                 # exactly as the file has it


@dataclass(frozen=True)
class Edge:
    amender: Ref
    target: Ref
    rule: str
    anchor_amender: str       # the words of the amending line that name the target (verbatim)
    anchor_target: str        # the words of the target line that matched (verbatim)
    anchor_old: str = ""      # subject rule: the old value, stated by both lines
    status: str = VERIFIED


@dataclass(frozen=True)
class Unresolved:
    amender: Ref
    kind: str                 # the form that was recognised, or "unparsed" | "unread" | "condition"
    reason: str               # ambiguous | no_candidate | no_base | predating | unparsed | unread | condition
    anchor: str
    candidates: Tuple[Ref, ...] = ()
    terms: FrozenSet[str] = frozenset()        # stems of the words that say WHAT it changes (not generic ones); empty: it cannot be told
    sentence_terms: FrozenSet[str] = frozenset()   # stems of the whole sentence
    phrase: str = ""                           # the subject as written (normalised)
    numbers: Tuple[str, ...] = ()              # clause numbers the sentence names
    values: Tuple[str, ...] = ()               # old values it names
    status: str = UNRESOLVED
    foreign: bool = False                      # it names an instrument, by a title with a distinctive word or a number, that is not among the documents
    elsewhere: bool = False                    # it names, by title, the instrument it changes, and no document here is that instrument


@dataclass(frozen=True)
class Conflict:
    target: Ref
    amenders: Tuple[Ref, ...]


@dataclass(frozen=True)
class Analysis:
    edges: Tuple[Edge, ...] = ()
    support: Tuple[Edge, ...] = ()
    unresolved: Tuple[Unresolved, ...] = ()
    amenders: FrozenSet[Ref] = frozenset()
    conflicts: Tuple[Conflict, ...] = ()


class AnalysisTimeout(Exception):
    """The analysis did not finish within its budget; nothing of it is usable."""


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
    """What must be read with each line: both ends of every change edge (and of the heading edges that identify an instrument); the supporting lines of an amending line (one way only: a notice or a
    commencement clause quoted alone says nothing superseded)."""
    out: Dict[Ref, List[Ref]] = defaultdict(list)

    def link(a: Ref, b: Ref) -> None:
        if a != b and b not in out[a]:
            out[a].append(b)
    for e in edges:
        if e.status != VERIFIED:
            continue
        link(e.amender, e.target)
        if e.rule not in SUPPORT_RULES:
            link(e.target, e.amender)
    return out


def closure(seeds: Iterable[Ref], edges: Sequence[Edge], hops: int = HOPS) -> List[Tuple[Ref, int]]:
    """The lines connected to ``seeds`` within ``hops`` steps, nearest first, as (line, distance). A seed is not returned. Terminates on cycles."""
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


#: words that are in nearly every document of this kind: sharing one says nothing about what a line changes
_GENERIC_WORDS = ("a an and are as at be by for from has have in is it its of on or that the this to was were will with not you your we our i my me do does did can could should "
                  "would what which who when where how whom any all each per than then there their they them these those such other more most some under over into upon within without "
                  "agreement agreements contract contracts services service master party parties section clause paragraph article schedule appendix annex exhibit part instrument instruments "
                  "amendment amendments amend amended variation variations vary varied change changed changes order orders letter letters side supplemental addendum addenda notice "
                  "folder folders document documents file files term terms period periods date dates amount amounts value values figure figures number numbers time apply applies applied "
                  "applicable currently current now effect force provision provisions following above below said hereby herein herewith customer supplier provider client company "
                  "respect regard related relating question please tell show give state say determine new read reads may usd eur gbp as_of day days month months year years week weeks hour hours "
                  "use used using other no yes one two three also must shall per").split()
GENERIC = frozenset(stem(w) for w in _GENERIC_WORDS)


def content_stems(text: str) -> FrozenSet[str]:
    return frozenset(s for s in (stem(w) for w in _WORD.findall((text or "").casefold())) if len(s) > 2 and s not in GENERIC and not s.isdigit())


# ── dates ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
_MONTHS = {m: i for i, m in enumerate("january february march april may june july august september october november december".split(), 1)}
_MON = "(?:" + "|".join(m.capitalize() for m in _MONTHS) + ")"
_DATE = re.compile(rf"\b(?:(?P<y1>\d{{4}})-(?P<m1>\d{{2}})-(?P<d1>\d{{2}})|(?P<mon2>{_MON})\s+(?P<d2>\d{{1,2}}),?\s+(?P<y2>\d{{4}})|(?P<d3>\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?\s+(?P<mon3>{_MON}),?\s+(?P<y3>\d{{4}}))\b")


def dates_in(text: str) -> List[Tuple[int, int, str]]:
    """(start, end, ISO date) of every full date written as 2022-08-18, August 18, 2022 or 18 August 2022 (1st of June 2026)."""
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


_SIGNED = re.compile(r"\b(?:executed|signed|dated|made|entered into|concluded)\b[\s:*]*(?:on\s+)?", re.I)


def signing_date(document_head: str) -> Optional[str]:
    """The date the instrument says it was signed, from its own heading (first three lines): the first date written straight after executed/signed/dated/made."""
    line = (document_head or "")[:2000]
    for m in _SIGNED.finditer(line):
        for s, _e, iso in dates_in(line[m.end():m.end() + 40]):
            if s == 0:
                return iso
    return None


# ── what a sentence says ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
_V = r"(?:amended|revised|varied|replaced|deleted|restated|substituted|superseded|revoked|changed|modified|rescinded|withdrawn|omitted|overridden|increased|reduced|raised|lowered|decreased)"
_BE = r"(?:is|are|was|were|shall\s+be|will\s+be|be|has\s+been|have\s+been)(?:\s+(?:hereby|further|now|each))*"
_ACT = r"(?:amend|vary|revise|replace|delete|restate|substitute|supersede|revoke|modify|rescind)(?:s|d)?"
_MONEY = r"(?:[A-Z]{3}\s*)?[£$€]?\s*\d[\d,]*(?:\.\d+)?(?:\s*(?:%|days?|months?|years?|weeks?|hours?|seats?|users?))?"
_KINDS = r"(?:Section|Clause|Paragraph|Article|Schedule|Appendix|Annex|Exhibit|Part)"
_PASSIVE = re.compile(rf"\b{_BE}\s+(?:\w+\s+){{0,2}}?{_V}\b|\b(?:now\s+reads?|shall\s+read|stands?\s+for|now\s+stands?)\b", re.I)
_ACTIVE = re.compile(rf"\b(?:the\s+parties|parties|supplier|customer)\s+(?:hereby\s+|each\s+)?(?:agree\s+(?:to|that)\s+)?{_ACT}\b|\b(?:hereby)\s+{_ACT}\b", re.I)

#: boilerplate that uses the words of change and changes nothing; removed from a sentence before looking for a change
_BOILERPLATE = re.compile(
    r"\b(?:is|are|be)\s+\w+ed\s+(?:from\s+time\s+to\s+time|yearly|annually|periodically|regularly)\b|"     # "the handbook is amended yearly"
    r"\b(?:except|save|other\s+than)\s+(?:only\s+)?(?:as\s+)?(?:expressly\s+|specifically\s+|otherwise\s+)?(?:amended|modified|varied|supplemented|restated|revised|updated|replaced|extended)"
    r"(?:\s+(?:from\s+time\s+to\s+time|by\s+this\s+\w+|herein|hereby))*"                                  # "except as amended by this Amendment, ..."
    r"|\bas\s+(?:so\s+)?(?:amended|modified|varied|supplemented)\s+(?:hereby|by\s+this\s+\w+),?\s+(?:the\s+[\w ]{2,40}?\s+)?(?:shall\s+|will\s+)?(?:remains?|continues?|is\s+(?:hereby\s+)?(?:ratified|confirmed))"
    r"|\bas\s+(?:expressly\s+|otherwise\s+)?(?:amended|modified|varied|supplemented|restated|revised|updated|replaced|extended)(?:\s+from\s+time\s+to\s+time)?(?!\s+(?:(?:by|in|under)\s+this\b|herein\b|hereby\b))"
    r"|\b(?:may|might|can|could|must|should|would|cannot|may\s+not|will\s+not|shall\s+not)\s+(?:(?:also|only|not|later|further|then)\s+)*(?:be\s+(?:\w+ly\s+)?)?(?:amend|vary|varie|chang|modif|replac|revis|waiv|delet|restat|supersed|cancel|terminat|extend|increas|reduc|suspend|withdr|updat|correct|remov|add|insert|move|revok)\w*"
    r"|\bno\s+(?:amendment|variation|waiver|modification|change)\b[^.;]*"
    r"|\b(?:amendments?|variations?|waivers?|modifications?|changes?)\b[^.;]{0,60}?\b(?:in\s+writing|signed\s+by)\b"
    r"|\bsupersedes?\s+(?:all|any)\s+(?:prior|previous|earlier)\b[^.;]*|\bfrom\s+time\s+to\s+time\b"
    r"|\bnotwithstanding\s+(?:the\s+foregoing|the\s+above|anything\b[^,.;]*)"
    r"|\b(?:shall|will|may|can)\s+only\s+be\s+\w+"                                                          # "shall only be changed with 30 days notice"
    r"|\bdeemed\s+to\s+(?:have\s+been|be)\s+\w+"                                                          # "shall not be deemed to have been waived"
    r"|\bin\s+addition\s+to\s+or\s+in\s+(?:lieu|place)\s+of"
    r"|\b(?:such|that)\s+provision\s+shall\s+be\s+\w+\s+and\s+(?:interpreted|construed|enforced)[^.;]*", re.I)    # severability

#: the words that make a sentence read like a change. Used to ABSTAIN when no form above reads the sentence: wide on the verbs of amendment, narrow (a value must follow) on words ordinary prose uses.
_SIGNAL = re.compile(
    rf"\b(?:is|are|be|shall\s+be|will\s+be|has\s+been|have\s+been)(?:\s+(?:hereby|further|now|each|also))*\s+(?:(?:amended|revised|varied|replaced|deleted|restated|substituted|superseded|revoked|changed|modified|rescinded|withdrawn|overridden|waived|disapplied)\b"
    rf"|(?:increased|reduced|raised|lowered|decreased|extended|shortened|updated|corrected|moved|cancelled|canceled|suspended|removed|inserted)\s+(?:(?:from|to|by)\s+{_MONEY}|(?:from|to)\s+\d))"
    r"|\b(?:amends|varies|restates|supersedes|revokes|rescinds|modifies|overrides|replaces|deletes)\s+(?:the\s+(?:previous|earlier|existing|original|above)\b|(?:this|the)\s+(?:\w+\s+){0,2}?(?:clause|section|paragraph|schedule|agreement|contract|lease|rate|fee|price|figure|amount|date|period|term)\b|clause\b|section\b|paragraph\b|schedule\b)"
    r"|\b(?:this|which)\s+(?:replaces|supersedes|overrides)\b|\b(?:hereby)\s+(?:amend|vary|replace|delete|restate|substitute|supersede|revoke|modify)\w*"
    r"|\bin\s+(?:place|lieu|substitution)\s+(?:of|for)\b|\bin\s+substitution\b|\bno\s+longer\s+appl\w+|\bfrom\s+now\s+on\b|\bgoing\s+forward\b|\bnow\s+(?:reads?|stands?)\b|\bshall\s+now\b"
    rf"|\b(?:is|are)\s+now\s+(?:\w+\s+){{0,2}}?(?:{_MONEY})"
    rf"|\b(?:amended|changed|revised|moved|varied|increased|reduced|extended)\s+to\s+(?:{_MONEY}|read\b)"
    r"|\bmove\s+the\s+\w+(?:\s+\w+){0,2}\s+to\b|\b(?:takes?\s+(?:priority|precedence)|prevails?)\s+over\b"
    r"|\bas\s+(?:so\s+)?(?:amended|modified|varied|replaced|restated|revised|substituted|superseded)\s+(?:(?:by|in|under)\s+this\b|herein\b|hereby\b)"
    r"|\btakes?\s+the\s+place\s+of\b|\b(?:amends|restates|replaces|supersedes|revises|updates|varies|deletes)\s+(?:row|item|line|entry|part|point|appendix|annex|exhibit)\b"
    r"|\b(?:shall|will|is\s+to)\s+(?:now\s+)?read\s+as\s+follows\b|\b(?:replace|delete|substitute)\s+(?:the\s+)?(?:clause|section|paragraph|schedule)\s+\d"
    r"|\bvaried\s+from\b|\breplacing\b", re.I)
#: the standard form "is deleted and (the following is) substituted / replaced" is ONE change, written with two verbs
_DELETE_AND_SUBSTITUTE = re.compile(r"\b(?:is|are|shall\s+be|will\s+be)\s+(?:hereby\s+)?deleted\s+(?:in\s+(?:its|their)\s+entirety\s+)?and\s+"
                                    r"(?:(?:the\s+following\s+)?(?:(?:is|are|shall\s+be|will\s+be)\s+)?(?:substituted|inserted)(?:\s+(?:therefor|in\s+(?:its|their)\s+place))?|replaced)\b", re.I)

_SENTENCE = re.compile(r"(?<=[a-z\)\"”’%])\.\s+(?=[A-Z\"“(])|;\s+")
_LOC = re.compile(rf"\b(?P<kind>{_KINDS})s?\s+(?P<n>\d+(?:\.\d+)*)(?:\s*\((?P<cap>[^()]{{2,60}})\))?")
_REFER = re.compile(r"\b(?:pursuant\s+to|subject\s+to|in\s+accordance\s+with|as\s+set\s+out\s+in|as\s+defined\s+in|referred\s+to\s+in|under|see)\s*$", re.I)
_REPORTING = re.compile(r"\b(?:requires?|provides?|states?|says|specifies|establishes|directs|that|which|where|if|when)\b", re.I)
_TITLE_AFTER = re.compile(r"^\s*(?:,\s*)?of\s+(?:the\s+)?(?P<t>[A-Z][A-Za-z0-9&'’./\- ]*?(?:\s*\([^)]{1,30}\))?)(?=\s+(?:is|are|shall|will|be|hereby|now|has|have|and|as|so|by|to)\b|\s*[,;:]|\s*$)")
_FROMTO = re.compile(r"\bfrom\s+(?!time\s+to\s+time)(?P<old>[^,;]{1,80}?)\s+to\s+(?P<new>[^,;]{1,80}?)(?=\s*(?:[,;]|\.\s|\.$|$)|\s+(?:in|under|with)\b)", re.I)
_REPLACING = re.compile(r"\breplacing\s+[\"“](?P<old>[^\"”]{1,200})[\"”]\s+with\s+[\"“](?P<new>[^\"”]{1,200})[\"”]", re.I)
_SUBJECT = re.compile(rf"^(?:(?:The|Each|Every)\s+)?(?P<s>[A-Za-z][A-Za-z'’\- ]{{2,70}}?)\s+(?:{_BE}\s+(?:\w+\s+){{0,2}}?{_V}|now\s+reads?|shall\s+read|(?:is|are|shall\s+be)\s+now\b)(?P<rest>.*)$", re.I | re.S)
_SAME_AS = re.compile(r"^(?:(?:The|Each)\s+)?(?P<s>[A-Za-z][A-Za-z'’\- ]{2,50}?)\s+(?:shall\s+be|is|are|will\s+be)\s+(?:the\s+same\s+as|equal\s+to|equivalent\s+to|identical\s+to)\s+(?:the\s+)?(?P<y>[A-Za-z][A-Za-z'’\- ]{2,50}?)\s*[.;,]?\s*$", re.I)
_INSTRUMENT = re.compile(r"^(?:Re:\s*)?(?P<t>(?:[A-Z][A-Za-z]*\s+){1,4}(?:No\.?\s*\d+|\d+|\((?:First|Second|Third|Fourth)\)))\s+(?:is|are)\s+(?:hereby\s+)?(?:amended|revoked|withdrawn|superseded|replaced|restated|varied|cancelled|terminated)\b")
_MODAL = re.compile(r"\b(?:may|might|must|can|could|should|would|also|only|not|never|unless|if|that|which|who|whose)\b", re.I)
_NOT_SUBJECT = re.compile(r"^(?:this|these|the\s+parties|each\s+party|either\s+party|any\s+|all\s+|except|as\s+|where\s+|if\s+|subject\s+to|nothing|no\s+)", re.I)
_DATEREF = re.compile(r"\b(?:instrument|agreement|letter|order|notice|amendment|variation|addendum|deed|document|change\s+order|contract)\b[^.;]{0,40}?\b(?:signed|executed|dated|made|entered\s+into)\b(?:\s+on)?\s+(?P<d>[^.;]{6,30})", re.I)
_LEAD_NUMBER = re.compile(rf"^\s*(?P<kind>{_KINDS})?\s*(?P<n>\d+(?:\.\d+)*)\.?(?=[\s:(])")
_CAPTION = re.compile(r"^\s*(?:" + _KINDS + r"\s+)?\d+(?:\.\d+)*\.?\s*[\(\[]?(?P<c>[A-Za-z][A-Za-z '’\-/]{2,60}?)[\)\]]?\s*[:.–—\-]")
_RECITAL = re.compile(r"\b(?:the|THE)\s+(?P<t>[A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){0,5})(?:\s+(?:made\s+(?:on\s+)?|dated\s+(?:on\s+)?|of\s+|entered\s+into\s+(?:on\s+)?)(?P<when>[^,.;()]{6,30})|(?=\s+(?:made|dated|of|entered|concluded)\b|\s*[,.;:(]|[ \t]*(?:\r?\n|$)))")
_NUMBERING = re.compile(r"^\s*(?:\d+\.\s+)")
#: a statement about when an instrument takes effect, ends or depends on something
_EFFECT = re.compile(r"\b(?:effective|with\s+effect|takes?\s+effect|enters?\s+into\s+force|comes?\s+into\s+(?:force|effect)|appl(?:y|ies)\s+(?:from|until|only)|ceases?\s+to\s+(?:apply|have\s+effect)|expir\w+|"
                     r"until|lapses?|conditions?|conditional|satisf\w+|retrospective\w*|appl(?:y|ies)\s+again|revives?|commenc\w+|valid\s+(?:from|until))\b", re.I)
_CONDITION = re.compile(r"\b(?:satisf\w+|condition\w*|fulfil\w+|occurred|revok\w+|withdr\w+|terminat\w+|waiv\w+|suspend\w+|rescind\w+)\b", re.I)
_NAMED_REF = re.compile(r"\b(?:date\s+of|satisfaction\s+of|condition\s+(?:in|of)|described\s+in|set\s+out\s+in|signature\s+of|issue\s+of|receipt\s+of)\s+(?:the\s+)?(?P<ref>[A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]*){0,4}(?:\s+No\.?\s*\d+)?(?:\s*\([A-Za-z0-9]{1,8}\))?)")

_DOC_PREFIX = re.compile(r"^DOC-[0-9A-Fa-f]+[_\- ]")


def doc_title(doc: str) -> str:
    """The title a document's file name gives it: ``DOC-D8F449_Supplemental_Agreement_First.txt`` is 'supplemental agreement first'."""
    base = re.split(r"[\\/:\x00]", doc)[-1]
    base = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", base)
    return re.sub(r"^the ", "", norm(_DOC_PREFIX.sub("", base).replace("_", " ")))


def title_words(lines: Sequence[DocLine]) -> FrozenSet[str]:
    """The distinctive words that name the instruments themselves (file names and short headings): they say which document a sentence is about, not what it is about."""
    out: Set[str] = set()
    seen: Set[str] = set()
    for l in lines:
        if l.doc not in seen:
            seen.add(l.doc)
            out |= content_stems(doc_title(l.doc))
            head = l.text.split("\n", 1)[0][:200]
            if len(head.split()) <= 6:
                out |= content_stems(head)
    return frozenset(out)


@dataclass
class _Claim:
    kind: str                           # locator | subject | date | same_as | instrument
    anchor: str
    n: str = ""
    loc_kind: str = ""
    title: str = ""
    subject: str = ""
    other: str = ""
    old: str = ""
    new: str = ""
    date: str = ""
    caption: str = ""
    sentence: str = ""


def sentences(text: str) -> List[str]:
    """The sentences of a line: a physical line that ends with . ; : ? or ! ends one, and so does a SHORT line (a heading, a date line); a long line that stops mid-sentence is wrapped text and joins the next."""
    out: List[str] = []
    for part in re.split(r"(?<=[.;:?!])[ \t]*\r?\n", text or ""):
        pieces: List[str] = []
        for ln in re.split(r"\r?\n", part):
            if pieces and len(pieces[-1].strip()) >= 50 and not pieces[-1].rstrip().endswith(("-", ",")):
                pieces[-1] += " " + ln.strip()
            else:
                pieces.append(ln.strip())
        for piece in pieces:
            out += [x.strip() for x in _SENTENCE.split(piece) if x and x.strip()]
    return out


def _clean(text: str) -> str:
    return re.sub(r"[^\S\n]{2,}", " ", text or "")


def signals(sentence: str) -> List[str]:
    """The words of change in a sentence once its boilerplate is taken out. Empty: nothing reads like a change."""
    return [m.group(0) for m in _SIGNAL.finditer(_BOILERPLATE.sub(" ", sentence))]


def _values(sentence: str) -> Tuple[str, str]:
    m = _REPLACING.search(sentence)
    if m:
        return m.group("old").strip(), m.group("new").strip()
    m = _FROMTO.search(sentence)
    if m:
        return m.group("old").strip(), m.group("new").strip()
    m = re.search(r"\b(?:to\s+read|now\s+reads?|shall\s+read|stands\s+for|operative\s+figure\s+is)\s+(?P<new>[^.;]{1,120})", sentence, re.I)
    if not m:
        m = re.search(r"\b(?:(?:increased|reduced|raised|lowered|decreased|changed|amended|varied|revised|set|extended|shortened)\s+to|is\s+now|are\s+now)\s+(?P<new>" + _MONEY + r")", sentence, re.I)
    new = m.group("new").strip() if m else ""
    return "", new if re.search(r"\d|[\"“]", new) else ""


def _only_reported(sentence: str, after: int) -> bool:
    """A provision that is only CITED: between it and the next amending verb the sentence reports ("Section 4 of the Act requires that the rates are increased"): the verb is about something else."""
    verb = _PASSIVE.search(sentence, after)
    return bool(verb) and bool(_REPORTING.search(sentence[after:verb.start()]))


def claims_of_sentence(raw: str) -> List[_Claim]:
    """What one sentence claims to change, in one of the readable forms (nothing is looked up here)."""
    s = _NUMBERING.sub("", raw, count=1)
    m_same = _SAME_AS.match(s)
    if m_same and not _NOT_SUBJECT.match(m_same.group("s")):
        return [_Claim("same_as", s, subject=norm(m_same.group("s")), other=norm(m_same.group("y")), sentence=s)]
    m_inst = _INSTRUMENT.match(s)
    if m_inst:
        return [_Claim("instrument", m_inst.group("t"), title=m_inst.group("t"), sentence=s)]
    if not (_PASSIVE.search(s) or _ACTIVE.search(s)):
        return []
    old, new = _values(s)
    locs = [m for m in _LOC.finditer(s) if not _REFER.search(s[max(0, m.start() - 24):m.start()]) and not s.startswith("(", m.end()) and not _only_reported(s, m.end())]
    if locs:
        out: List[_Claim] = []
        for i, m in enumerate(locs[:8]):
            tail = s[m.end():locs[i + 1].start()] if i + 1 < len(locs) else s[m.end():]
            title = _TITLE_AFTER.match(tail)
            title_text = title.group("t").strip() if title else ""
            if not title_text and out:
                title_text = out[-1].title
            out.append(_Claim("locator", m.group(0) + (" of " + title_text if title_text else ""), n=m.group("n"), loc_kind=m.group("kind").capitalize(), title=title_text, old=old, new=new,
                              caption=m.group("cap") or "", sentence=s))
        return out
    dr = _DATEREF.search(s)
    if dr:
        ds = dates_in(dr.group("d"))
        if ds and ds[0][0] == 0:
            return [_Claim("date", s[dr.start():dr.start("d") + ds[0][1]].strip(), date=ds[0][2], old=old, new=new, sentence=s)]
    sm = _SUBJECT.match(s)
    if sm is None and "," in s[:90]:
        sm = _SUBJECT.match(s.split(",", 1)[1].strip())
    if sm and (old or new) and not _NOT_SUBJECT.match(sm.group("s")) and not _MODAL.search(sm.group("s")) and not any(c.isdigit() for c in sm.group("s")):
        parts = re.split(r"\s+(?:in|under|of)\s+(?:the\s+|your\s+|our\s+|this\s+|that\s+)", sm.group("s"), maxsplit=1)
        where = re.match(r"(?P<t>[A-Z][A-Za-z]*(?:\s+[A-Z][A-Za-z]*){1,4})\b", parts[1].strip()) if len(parts) > 1 else None
        return [_Claim("subject", parts[0], subject=norm(parts[0]), old=old, new=new, sentence=s, title=where.group("t") if where else "")]
    return []


def claims_of(text: str) -> List[_Claim]:
    out: List[_Claim] = []
    for raw in sentences(_clean(text[:MAX_ANALYSED_CHARS])):
        if len(raw) <= MAX_SENTENCE_CHARS and len(out) < MAX_CLAIMS_PER_LINE:
            out += claims_of_sentence(raw)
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
            head = self.lines[refs[0]].text[:2000]
            self.heading[d] = norm(head.split("\n", 1)[0])[:200]
            self.signed[d] = signing_date("\n".join(head.split("\n")[:3]))
        self.by_number: Dict[Tuple[str, str], List[Ref]] = defaultdict(list)
        self.caption: Dict[Ref, str] = {}
        self.by_caption: Dict[str, List[Ref]] = defaultdict(list)
        for r, l in self.lines.items():
            m = _LEAD_NUMBER.match(l.text)
            if m:
                kind = (m.group("kind") or "").capitalize()
                self.by_number[(kind if kind in ("Schedule", "Appendix", "Annex", "Exhibit", "Part") else "", m.group("n"))].append(r)
            c = _CAPTION.match(l.text.split("\n", 1)[0][:200])
            if c:
                self.caption[r] = norm(c.group("c"))
                self.by_caption[self.caption[r]].append(r)
        self._norm: Dict[Ref, str] = {}
        self._post: Optional[Dict[str, List[Ref]]] = None
        self._base: Dict[str, Tuple[str, ...]] = {}

    def norm_of(self, r: Ref) -> str:
        if r not in self._norm:
            self._norm[r] = " " + norm(self.lines[r].text) + " "
        return self._norm[r]

    def containing(self, phrase: str) -> List[Ref]:
        """Every line whose words contain this phrase as whole words, found through the rarest word of the phrase."""
        words = phrase.split()
        if not words:
            return []
        if self._post is None:
            self._post = defaultdict(list)
            for r in self.lines:
                for w in set(self.norm_of(r).split()):
                    self._post[w].append(r)
        lists = [self._post.get(w) for w in words]
        if any(x is None for x in lists):
            return []
        needle = " " + " ".join(words) + " "
        return [r for r in min(lists, key=len) if needle in self.norm_of(r)]

    def docs_titled(self, title: str) -> List[str]:
        """The documents that ARE this title: by file name, else by their whole heading, else by a heading that begins with it (two words or more)."""
        t = re.sub(r"^the ", "", norm(title))
        if not t:
            return []
        exact = [d for d, s in self.stem_title.items() if s == t]
        if exact:
            return exact
        exact = [d for d, h in self.heading.items() if h == t]
        if exact:
            return exact
        return [d for d, h in self.heading.items() if h.startswith(t + " ")] if len(t.split()) >= 2 else []

    def titles_in(self, text: str, own: str) -> List[str]:
        """The documents whose title (file name or short heading, two words or more) is written in this text."""
        hay = " " + norm(text) + " "
        out = []
        for d in self.docs:
            if d != own and any(t and len(t.split()) >= 2 and (" " + t + " ") in hay for t in (self.stem_title[d], self.heading[d] if len(self.heading[d].split()) <= 8 else "")):
                out.append(d)
        return out

    def base_docs(self, doc: str) -> Tuple[str, ...]:
        """The documents the amending document's own heading or recital names as what it amends ("the Master Services Agreement of 15 January 2022"), agreeing with the date given."""
        if doc not in self._base:
            dated: List[str] = []
            plain: List[str] = []
            for r in self.docs[doc][:3]:
                text = self.lines[r].text[:2000]
                for m in _RECITAL.finditer(text):
                    if re.search(r"(?:date|issue|receipt|signature|satisfaction)\s+of\s*$", text[:m.start()], re.I):
                        continue                                     # "45 days after the date of the Consent Notice": a date it waits for, not what it amends
                    docs = [d for d in self.docs_titled(m.group("t")) if d != doc]
                    when = dates_in(m.group("when") or "")
                    if when:
                        docs = [d for d in docs if self.signed.get(d) in (None, when[0][2])]
                        dated += [d for d in docs if d not in dated]
                    else:
                        plain += [d for d in docs if d not in plain]
            self._base[doc] = tuple(dated or plain)                  # a base named with its date outranks a title mentioned in passing
        return self._base[doc]

    def states(self, r: Ref, value: str, amender_new: Optional[str]) -> bool:
        v = norm(value)
        if not v:
            return True
        if amender_new is not None:
            n = norm(amender_new)
            return bool(n) and (v == n or (" " + v + " ") in (" " + n + " "))
        return (" " + v + " ") in self.norm_of(r)

    def foreign(self, title: str) -> bool:
        """A title that names an instrument none of these documents is: two words or more (or a number), with a distinctive word or number that no document's title or heading has."""
        if self.docs_titled(title):
            return False
        words = content_stems(title)
        numbers = re.findall(r"\d+", title)
        known = content_stems(" ".join(list(self.stem_title.values()) + list(self.heading.values())))
        known_numbers = set(re.findall(r"\d+", " ".join(list(self.stem_title.values()) + list(self.heading.values()))))
        return bool(words - known) or bool(numbers and not set(numbers) & known_numbers)


def _anchor(line: str, needle: str) -> str:
    i = line.casefold().find(needle.casefold())
    return line[i:i + len(needle)] if i >= 0 else ""


def _defines(text: str, subject: str) -> bool:
    return any(norm(m.group(1)) == subject for m in re.finditer(r"[“\"']\s*([^“\"'”]{2,60}?)\s*[”\"']\s*(?:means|shall\s+mean|has\s+the\s+meaning)", text or "", re.I))


def analyse(lines: Sequence[DocLine], budget_seconds: Optional[float] = None) -> Analysis:
    """Every amending statement among ``lines``: resolved to the line it changes when exactly one matches, otherwise unresolved. Deterministic; no model; the same answer whatever the order of ``lines``."""
    started = time.monotonic()

    def tick() -> None:
        if budget_seconds is not None and time.monotonic() - started > budget_seconds:
            raise AnalysisTimeout()
    ordered = sorted((l for l in lines if (l.text or "").strip()), key=lambda l: (l.doc, l.idx))
    corpus = _Corpus(ordered)
    tick()
    claims: Dict[Ref, List[_Claim]] = {}
    unresolved: List[Unresolved] = []

    def un(r: Ref, kind: str, reason: str, anchor: str, sentence: str, cands: Sequence[Ref] = (), terms: str = "", phrase: str = "", numbers: Tuple[str, ...] = (), values: Tuple[str, ...] = (), foreign: bool = False, elsewhere: bool = False) -> None:
        unresolved.append(Unresolved(r, kind, reason, anchor[:120], tuple(sorted(cands))[:200], content_stems(terms), content_stems(sentence[:MAX_SENTENCE_CHARS]), norm(phrase),
                                     numbers, tuple(v for v in values if v), foreign=foreign, elsewhere=elsewhere))

    for n, (r, l) in enumerate(corpus.lines.items()):
        if n % 200 == 0:
            tick()
        text = l.text
        if len(text) < 8:
            continue
        if len(text) > MAX_ANALYSED_CHARS:
            # (runs of white space are collapsed first: a pattern that allows space on both sides of a figure is quadratic in a long run of it)
            if _SIGNAL.search(" ".join(text[:MAX_SIGNAL_SCAN_CHARS].split())) or len(text) > MAX_SIGNAL_SCAN_CHARS:
                un(r, "unread", "unread", "a very long paragraph", text[:MAX_SENTENCE_CHARS], terms=text[:MAX_SIGNAL_SCAN_CHARS])
            continue
        found: List[_Claim] = []
        for raw in sentences(_clean(text)):
            if len(raw) > MAX_SENTENCE_CHARS or len(found) >= MAX_CLAIMS_PER_LINE:
                if _SIGNAL.search(raw):
                    un(r, "unread", "unread", "a very long sentence", raw[:MAX_SENTENCE_CHARS], terms=raw[:8000])
                continue
            cl = claims_of_sentence(raw)
            sig = signals(raw)
            found += cl
            # a sentence that reads like a change and is read by no form, or that states more changes than were read, is not ignored
            # (with one numbered reference only: a second one inside the substituted words could not be told from the one being changed)
            counted = signals(_DELETE_AND_SUBSTITUTE.sub(" is replaced ", raw)) if len(re.findall(rf"\b{_KINDS}s?\s+\d", raw, re.I)) == 1 else sig
            if sig and (not cl or len([x for x in counted if re.search(r"^(?:is|are|was|were|shall|will|be|been|has|have)\b", x, re.I)]) > 1):
                loc = tuple(m.group("n") for m in _LOC.finditer(raw))[:8]
                named = [t.group("t") for t in (_TITLE_AFTER.match(raw[m.end():]) for m in _LOC.finditer(raw)) if t]
                sub = _SUBJECT.match(_NUMBERING.sub("", raw, count=1))
                foreign = any(corpus.foreign(t) for t in named)
                about = sub.group("s") if sub and not _NOT_SUBJECT.match(sub.group("s")) else ""
                if not about:
                    quoted_term = re.search(r"\bterm\s+[\u201c\"']([^\u201c\"'\u201d]{2,60})[\u201d\"']", raw)
                    about = quoted_term.group(1) if quoted_term else ""
                un(r, "unparsed", "unparsed", sig[0], raw, terms=" ".join(named) if foreign else about, phrase=about, numbers=loc,
                   values=(_values(raw)[0],), foreign=foreign)
        if found:
            claims[r] = found
    new_value: Dict[Ref, str] = {}
    for r, cl in claims.items():
        for c in cl:
            if c.new:
                new_value.setdefault(r, c.new)
    amenders = set(claims)
    edges: List[Edge] = []
    seen: Set[Tuple[Ref, Ref, str]] = set()

    def add(r: Ref, target: Ref, rule: str, c: _Claim, anchor_target: str, anchor_old: str = "") -> None:
        if r == target or (r, target, rule) in seen:
            return
        seen.add((r, target, rule))
        da, dt = corpus.signed.get(r[0]), corpus.signed.get(target[0])
        if rule in CHANGE_RULES and da and dt and da < dt and target[0] != r[0]:
            un(r, c.kind, "predating", c.anchor, c.sentence, (target,), terms=c.subject or c.caption or c.title, phrase=c.subject)
            return
        edges.append(Edge(r, target, rule, c.anchor, anchor_target, anchor_old))

    for r in sorted(claims):
        doc = r[0]
        for c in claims[r]:
            tick()
            numbers = (c.n,) if c.n else ()
            if c.kind == "locator":
                key = (c.loc_kind if c.loc_kind in ("Schedule", "Appendix", "Annex", "Exhibit", "Part") else "", c.n)
                pool = [x for x in corpus.by_number.get(key, ()) if x[0] != doc]
                what = " ".join((c.caption, c.title))
                if c.title:
                    titled = corpus.docs_titled(c.title)
                    if not titled:
                        un(r, "locator", "no_candidate", c.anchor, c.sentence, terms=" ".join((c.title, c.caption)), numbers=numbers, foreign=corpus.foreign(c.title), elsewhere=True)
                        continue
                    pool = [x for x in pool if x[0] in titled]
                else:
                    base = corpus.base_docs(doc)
                    pool = [x for x in pool if x not in amenders]
                    if len(base) != 1:
                        un(r, "locator", "no_base", c.anchor, c.sentence, pool, terms=c.caption, numbers=numbers, values=(c.old,))
                        continue
                    pool = [x for x in pool if x[0] == base[0]]
                pool = list(dict.fromkeys(pool))
                if len(pool) == 1:
                    add(r, pool[0], "locator", c, _anchor(corpus.lines[pool[0]].text, c.n) or c.n)
                else:
                    un(r, "locator", "ambiguous" if pool else "no_candidate", c.anchor, c.sentence, pool, terms=what, numbers=numbers, values=(c.old,))
            elif c.kind == "same_as":
                for rule, name in (("same_as", c.subject), ("same_as_source", c.other)):
                    pool = [x for x in corpus.by_caption.get(name, ()) if x[0] != doc]
                    if len(pool) == 1:
                        add(r, pool[0], rule, c, _anchor(corpus.lines[pool[0]].text, name) or name)
                    else:
                        un(r, "same_as", "ambiguous" if pool else "no_candidate", c.anchor, c.sentence, pool, terms=name, phrase=name)
            elif c.kind == "subject":
                if c.title:
                    named = [d for d in corpus.docs_titled(c.title) if d != doc]
                    if not named:
                        un(r, "subject", "no_candidate", c.anchor, c.sentence, terms=c.title if corpus.foreign(c.title) else c.subject, phrase=c.subject, foreign=corpus.foreign(c.title), elsewhere=True)
                        continue
                holders = [x for x in corpus.containing(c.subject) if x[0] != doc and (not c.title or x[0] in corpus.docs_titled(c.title))]
                defined = [x for x in holders if _defines(corpus.lines[x].text, c.subject)]
                rule = "subject"
                if len(defined) == 1 and c.new:
                    pool, rule = defined, "defined_term"
                elif c.old:
                    pool = [x for x in holders if corpus.states(x, c.old, new_value.get(x) if x in amenders else None)]
                else:
                    pool = [x for x in corpus.by_caption.get(c.subject, ()) if x[0] != doc]
                if len(pool) == 1:
                    t = corpus.lines[pool[0]].text
                    old_there = _anchor(t, c.old) if c.old and rule == "subject" else ""
                    add(r, pool[0], rule, c, _anchor(t, c.subject) or c.subject, old_there)
                else:
                    un(r, "subject", "ambiguous" if pool else "no_candidate", c.anchor, c.sentence, pool or holders, terms=c.subject, phrase=c.subject, values=(c.old,))
            elif c.kind == "instrument":
                insts = [d for d in corpus.docs_titled(c.title) if d != doc]
                if len(insts) != 1:
                    un(r, "instrument", "ambiguous" if insts else "no_candidate", c.anchor, c.sentence, terms=c.title, foreign=not insts and corpus.foreign(c.title))
                    continue
                head = corpus.docs[insts[0]][0]
                add(r, head, "instrument_heading", c, corpus.lines[head].text.split("\n", 1)[0][:80])
                for t in corpus.docs[insts[0]]:
                    if t in amenders:
                        add(r, t, "instrument", c, corpus.lines[t].text.split("\n", 1)[0][:60])
            elif c.kind == "date":
                insts = [d for d, iso in corpus.signed.items() if iso == c.date and d != doc]
                theirs = [x for x in corpus.docs[insts[0]] if x in amenders] if len(insts) == 1 else []
                if not theirs:
                    un(r, "date", "ambiguous" if len(insts) > 1 else "no_candidate", c.anchor, c.sentence)
                    continue
                head = corpus.docs[insts[0]][0]
                head3 = "\n".join(corpus.lines[head].text.split("\n")[:3])
                add(r, head, "date_heading", c, next((head3[x:y] for x, y, iso in dates_in(head3) if iso == c.date), c.date))
                for t in theirs:
                    add(r, t, "date", c, corpus.lines[t].text.split("\n", 1)[0][:60])

    support = _support(corpus, edges, un, tick)
    conflicts = _conflicts(edges)
    return Analysis(tuple(edges), tuple(support), tuple(unresolved), frozenset(amenders), tuple(conflicts))


def _support(corpus: "_Corpus", edges: Sequence[Edge], un, tick) -> List[Edge]:
    """What a reader needs beside each amending line: its instrument's statements of effect and end, and what satisfies or withdraws a condition of it. A referred instrument that is not found is unresolved."""
    by_doc: Dict[str, List[Ref]] = defaultdict(list)
    said: Dict[Ref, str] = {}                                   # the amending line's own words, for the edges to its supporting lines
    for e in edges:
        said.setdefault(e.amender, e.anchor_amender)
        if e.rule in CHANGE_RULES or e.rule == "instrument_heading":
            if e.amender not in by_doc[e.amender[0]]:
                by_doc[e.amender[0]].append(e.amender)
    out: List[Edge] = []
    seen: Set[Tuple[Ref, Ref]] = set()
    changed_docs = {e.target[0] for e in edges}

    def link(a: Ref, t: Ref, rule: str, anchor: str) -> None:
        if a != t and (a, t) not in seen:
            seen.add((a, t))
            out.append(Edge(a, t, rule, said.get(a, ""), anchor))

    for doc, amending in by_doc.items():
        tick()
        extra: List[Tuple[Ref, str, str]] = []
        problems: List[Tuple[str, str]] = []
        base = set(corpus.base_docs(doc))
        for r in corpus.docs[doc]:
            text = corpus.lines[r].text[:MAX_ANALYSED_CHARS]
            hit = _EFFECT.search(_BOILERPLATE.sub(" ", text))
            if not hit:
                continue
            extra.append((r, "effect", hit.group(0)))
            referred = [d for d in corpus.titles_in(text, doc) if d not in base and d not in changed_docs]
            for m in _NAMED_REF.finditer(text):
                ref = m.group("ref")
                found = [d for d in corpus.docs_titled(ref) if d != doc]
                if found:
                    referred += [d for d in found if d not in referred]
                elif len(ref.split()) >= 2 or "(" in ref:
                    problems.append((ref, text))
            for other in referred:
                title_words_ = (corpus.stem_title[doc], corpus.heading[doc].split(" made ")[0])
                supporting = [x for x in corpus.docs[other] if _CONDITION.search(corpus.lines[x].text[:MAX_ANALYSED_CHARS]) or any(t and (" " + t + " ") in corpus.norm_of(x) for t in title_words_)]
                if supporting:
                    for x in [corpus.docs[other][0], *supporting]:
                        said_there = _CONDITION.search(corpus.lines[x].text[:MAX_ANALYSED_CHARS])
                        extra.append((x, "condition", said_there.group(0) if said_there else corpus.lines[x].text.split("\n", 1)[0][:60]))
                elif other not in base:
                    problems.append((corpus.stem_title[other], text))
        # another instrument that speaks of this one and satisfies, withdraws or suspends something
        names = [t for t in {corpus.stem_title[doc], re.split(r" (?:made|between|dated|signed|executed|relating|to the) ", corpus.heading[doc] + " ")[0].strip()} if len(t.split()) >= 2]
        for name in names:
            for x in corpus.containing(name):
                spoken = _CONDITION.search(_BOILERPLATE.sub(" ", corpus.lines[x].text[:MAX_ANALYSED_CHARS])) if x[0] != doc else None
                if spoken:
                    head = corpus.docs[x[0]][0]
                    extra.append((head, "condition", corpus.lines[head].text.split("\n", 1)[0][:60]))
                    extra.append((x, "condition", spoken.group(0)))
        for a in amending:
            for x, rule, anchor in extra:
                link(a, x, rule, anchor)
            for ref, sentence in problems:
                un(a, "condition", "condition", ref, sentence)
    return out


def _conflicts(edges: Sequence[Edge]) -> List[Conflict]:
    """A line that two amending lines change, neither of which amends the other: nothing here says which applies."""
    amends: Dict[Ref, List[Ref]] = defaultdict(list)
    onto: Dict[Ref, List[Ref]] = defaultdict(list)
    for e in edges:
        if e.rule in CHANGE_RULES:
            amends[e.amender].append(e.target)
            if e.amender not in onto[e.target]:
                onto[e.target].append(e.amender)

    def reaches(a: Ref, b: Ref) -> bool:
        seen, todo = set(), [a]
        while todo:
            for n in amends.get(todo.pop(), ()):
                if n == b:
                    return True
                if n not in seen:
                    seen.add(n)
                    todo.append(n)
        return False
    out = []
    for target, who in onto.items():
        clash = [a for a in who if any(a != b and not reaches(a, b) and not reaches(b, a) for b in who)]
        if clash:
            out.append(Conflict(target, tuple(sorted(clash))))
    return out
