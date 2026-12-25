"""What the app could not read for an answer, and which contract figures that may bear on (owner decision D6, 2026-12-25).

"For authoritative document-derived figures, incomplete access could conceal an amendment, superseding agreement or contradictory
evidence. A disclaimer alone does not make a potentially outdated figure safe to present as current."

An *inaccessible part* is one of:

* a registered folder the app cannot read now (its permission was removed, the drive is gone): ``kind`` "folder";
* a file or subfolder of a registered folder that was not read (locked, encrypted, scanned, too large, damaged): ``kind`` "file";
* a registered folder whose reading did not complete: ``kind`` "incomplete".

Behaviour, per figure (a contract fact Context Runtime resolved over the folders read in full):

=====================================  ==========================================================================================
Every registered folder read in full   the figure as resolved and verified (nothing here applies)
A part is related to the figure        the figure is withheld; the answer says which part, why, and what to do
Every part demonstrably unrelated      the verified figure is shown, and the answer still names what was not read
Relevance cannot be established        related (fail closed)
=====================================  ==========================================================================================

THE RELEVANCE RULE (``RULE``; deterministic, no model is asked). A part is *demonstrably unrelated* to a figure only when ALL hold;
anything else, including anything that cannot be established, makes it *related* and the figure is withheld:

1. Separate folder. The part lies in a registered folder that holds none of the documents the figure rests on (every evidence
   document, any role), and the folders do not contain one another. A part that was not read in the same folder as one of the
   figure's documents is always related. A folder whose place on disk is unknown is related.
2. Known parties. The documents the figure rests on name the contract's parties (Context Runtime's extraction), each with a
   distinctive word the rule can look for ("HP Inc" or "BP plc" has none). Otherwise: related.
3. Nothing read there points to this contract. For a folder it cannot read now, its last complete reading is used (none, an incomplete
   one, or one that found no document: related). No document read there names a party to the figure's contract other than the
   reader's own organisation (the one party to every agreement or restatement the app has read, when it has read three or more
   between different parties, each party named; otherwise no party is excepted); no instrument there that changes, replaces or moves an agreement (an amendment, restatement or notice, a title such
   as novation, assignment, termination or renewal, or the same title as a document the figure rests on, or one
   whose words are all among its title's or the other way round) names any party to it, the reader's own organisation included; and every contract
   instrument read there names its parties (one that names none could amend by title or date). Only a document that is not a
   contract instrument may name no parties.
4. Its own name names another contract's party and none of this one's. The names the app can still read (the registered folder's
   name, its folder name and the part's path) name a party to another contract the app has read, taken only from documents that name
   no party to the figure's contract but the reader's own organisation: all the distinctive words of that party's name in order in
   one name ("Corbel Media" of "Corbel Media Ltd"), or its first distinctive word alone, as the whole name but for legal or common words, when
   that word has four letters or more and is not a common one ("Corbel", but never "Old" of "Old Mutual plc" or "Global" of "Global Payments"). No distinctive word of any party
   of the figure's contract appears in those names or in the name of any folder above it. A name such as "private", "scans" or
   "notes" names no party: relevance cannot be established, so related. The folders above it never count as evidence that it is
   unrelated (a home folder carries a person's name).

The rule trusts one thing: that a person keeps a counterparty's documents under that counterparty's name, apart from the folder
of the contract asked about. A folder's last complete reading counts only together with that name (rule 4), and a reading that found
nothing counts as none; the absence of a name and the size of a folder never count.

Quoted text: unchanged from KN-5. Passages of a folder with a part that was not read are not quoted (its readable files could be
read out of their context); passages of the folders read in full are quoted, and a line that states a withheld figure is withheld.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

RULE = "d6/4"

#: Words of a party's name that say what kind of entity it is, not which one (never distinctive).
_LEGAL = frozenset("""ltd limited plc inc incorporated llc llp lp corp corporation co company gmbh ag sa sas sarl bv nv pty pte oy ab as
srl spa kk kft sro the and of for de der la le les et und group holdings holding international partners trust bank""".split())
_TOKEN = re.compile(r"[^\W_]+", re.U)
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")
#: Instrument kinds that can change a contract figure (Context Runtime ``extract._kind_of``); "other" cannot.
_CONTRACT_KINDS_EXCLUDED = frozenset({"other"})
#: Instruments that change, replace or move an agreement: one that names any party of a contract may bear on it.
_CHANGING_KINDS = frozenset({"amendment", "restatement", "notice"})
_CHANGING_TITLE = re.compile(r"amend|restat|supersed|replac|novat|assign|transfer|terminat|variation|addend|supplement|renew|extens", re.I)
#: Common words a name may start with that do not on their own say which party it is ("Old Mutual", "Global Payments", "Archive Ltd"):
#: such a party's name counts only in full (rule 4).
_COMMON = frozenset("""old new first second third global national general united international archive archives scan scans scanned document
documents docs file files note notes private shared personal misc other others contract contracts agreement agreements legal finance
financial client clients customer customers supplier suppliers project projects work backup backups copy copies draft drafts final signed
paper papers record records data home desktop downloads public temp tmp mail email inbox north south east west central city capital premier
prime royal standard universal american british european pacific atlantic asian euro digital media service services system systems solution
solutions technology technologies tech software consulting management investment investments venture ventures industries industrial products
retail freight logistics energy health care trading holdings partners group drive drives dropbox cloud icloud onedrive box sync synced
google office sharepoint teams workspace storage mount volume disk usb external summit apex blue direct express legacy master""".split())

WITHHELD_TAIL = "could contain a later amendment or a superseding agreement of this contract"


SESSION_ONLY = " (this session only)"


def _plain(name: str) -> str:
    return str(name or "").replace(SESSION_ONLY, "")


def _tokens(text: str) -> List[str]:
    return [t.casefold() for t in _TOKEN.findall(_CAMEL.sub(" ", text or ""))]


def distinctive(party: str) -> List[str]:
    """The words of a party's name that say which party it is, in order ("Dunmore Retail plc" -> ["dunmore", "retail"])."""
    return [t for t in _tokens(party) if len(t) >= 3 and t not in _LEGAL and not t.isdigit()]


def brand(party: str) -> str:
    """The first distinctive word of a party's name ("" when it has none)."""
    d = distinctive(party)
    return d[0] if d else ""


@dataclass(frozen=True)
class Part:
    kind: str                     # folder | file | incomplete
    folder: str                   # the registered folder's name
    location: str                 # the registered folder's path ("" unknown)
    path: str = ""                # the part within it ("" for the whole folder; "x/" for a subfolder)
    why: str = ""                 # an access reason (folder_access) or a skip reason (extract.SKIP_REASONS)
    why_words: str = ""
    message: str = ""             # what to do (folder_access.explain), when known
    remedy: Tuple[Any, ...] = ()
    project: str = ""
    source_id: str = ""

    def label(self) -> str:
        if self.kind == "error":
            return "what the app read"
        if self.kind == "file":
            return f"{self.path} in {self.folder}"
        return self.folder or self.location or "a registered folder"

    def phrase(self) -> str:
        """``<part> could not be read`` / ``<file> in <folder> was not read (<why>)``: true of the part, for a sentence of the app."""
        if self.kind == "folder":
            return f"{self.label()} could not be read"
        if self.kind == "error":
            return "the app could not check what it read against what it could not read"
        if self.kind == "incomplete":
            return f"{self.label()} was not read completely"
        if self.why == "pages_unread":
            return f"{self.label()} was only partly read ({self.why_words})"
        return f"{self.label()} was not read ({self.why_words or 'it could not be read'})"

    def name_runs(self, parents: bool = True) -> List[List[str]]:
        """The words of each name the app can still read for this part, one list per name: the registered folder's name, its own folder
        name and each folder and file of the part's path; with ``parents``, also every folder above it (a home folder's name is a
        person's, so it never names a counterparty)."""
        comps = [c for c in re.split(r"[\\/]+", self.location or "") if c]
        comps = (comps if parents else comps[-1:]) + [c for c in re.split(r"[\\/]+", self.path or "") if c]
        runs = [_tokens(_plain(self.folder))]
        for comp in comps:
            runs += [_tokens(os.path.splitext(comp)[0]), _tokens(comp)]
        return [r for r in runs if r]

    def names(self, parents: bool = True) -> List[str]:
        """Every word of :meth:`name_runs`."""
        return [t for r in self.name_runs(parents) for t in r]

    def public(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"kind": self.kind, "folder": self.folder, "part": self.path, "why": self.why, "why_words": self.why_words}
        if self.message:
            d["message"] = self.message
        if self.remedy:
            d["remedy"] = list(self.remedy)
        return d


@dataclass
class Scope:
    """A reader's scope now: the registrations it can read (``facts.reader_registrations_for_*`` tuples), the registered folders it can no
    longer read (projections, ``access.state`` "denied"), and where each readable registration is on disk."""

    readable: List[Tuple[Any, str, str, str]] = field(default_factory=list)
    lost: List[Dict[str, Any]] = field(default_factory=list)
    locations: Dict[str, str] = field(default_factory=dict)       # source id -> location
    project: str = ""


def _scope_of(pairs: Iterable[Tuple[Any, Dict[str, Any]]], project_id: str) -> Scope:
    s = Scope(project=project_id)
    for sess, p in pairs:
        sid = str(p.get("source_id", ""))
        if (p.get("access") or {}).get("state") == "denied":
            s.lost.append(dict(p))
        else:
            s.readable.append((sess, project_id, sid, str(p.get("name", ""))))
        s.locations[sid] = str(p.get("location", "") or "")
    return s


def _takes_unreadable(fn: Any) -> bool:
    import inspect
    try:
        return "unreadable" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def person_scope(authority: Any, session: Any, project_id: str) -> Scope:
    """The person's reader scope (``facts.reader_registrations_for_person``) and the folders of theirs the app cannot read now, from ONE
    look at their registrations. (An authority that cannot list the lost folders, a test double, gives the readable ones only.)"""
    fn = authority.live_projections_for
    projections = fn(session, project_id, unreadable=True) if _takes_unreadable(fn) else fn(session, project_id)
    return _scope_of(((session, p) for p in projections), project_id)


def agent_scope(authority: Any, project_id: str, agent_id: str) -> Scope:
    """An agent's reader scope (``facts.reader_registrations_for_agent``) and the folders authorized for it that the app cannot read now."""
    fn = authority.agent_registrations
    return _scope_of(fn(project_id, agent_id, unreadable=True) if _takes_unreadable(fn) else fn(project_id, agent_id), project_id)


def parts_of(indexer: Any, scope: Scope, env: Optional[Mapping[str, str]] = None) -> List[Part]:
    """Every inaccessible part of ``scope``: the files its readable registrations did not read, and the folders it cannot read now."""
    from agentic_os import folder_access

    from .facts import UNREAD_WHY
    out: List[Part] = []
    facts_of = getattr(indexer, "facts_of", None)
    for _s, pid, sid, name in scope.readable:
        fi = facts_of(pid, sid) if callable(facts_of) else None
        if fi is None or not hasattr(fi, "unread_files"):
            continue
        loc = scope.locations.get(sid, "")
        for f, why in fi.unread_files():
            if not f or f.startswith("("):                      # "(indexing did not complete)", "(more files)": nothing is known of it
                out.append(Part("incomplete", name or sid, loc, "", why or "incomplete", "its reading did not complete", project=pid, source_id=sid))
                continue
            words = UNREAD_WHY.get(why, "it could not be read")
            message, remedy = "", ()
            if (why or "unreadable") == "unreadable" and loc:  # a locked file or subfolder: the access fix, in this platform's words
                ex = folder_access.explain(os.path.join(loc, f.rstrip("/")), "denied", env)
                message, remedy = str(ex.get("message", "")), tuple(ex.get("remedy") or ())
            out.append(Part("file", name or sid, loc, f, why or "unreadable", words, message, remedy, project=pid, source_id=sid))
    for p in scope.lost:
        access = p.get("access") or {}
        out.append(Part("folder", _plain(p.get("name", "")), str(p.get("location", "") or ""), "", str(access.get("reason", "denied")),
                        "the app cannot read it now", str(access.get("message", "")), tuple(access.get("remedy") or ()),
                        project=scope.project, source_id=str(p.get("source_id", ""))))
    return out


@dataclass
class Judgement:
    """Per fact ref: the parts that withhold it (with why each is related), and the parts it is shown despite (with why each is not)."""

    parts: List[Part] = field(default_factory=list)
    withheld: Dict[str, List[Tuple[Part, str]]] = field(default_factory=dict)
    allowed: Dict[str, List[Tuple[Part, str]]] = field(default_factory=dict)
    #: per fact ref, the contract it belongs to in the app's words (:func:`contract_words`): two figures of one name from two contracts
    #: ("MONTHLY FEE" of each) are told apart wherever this answer names them; "" when the documents do not say it in words a screen shows
    contracts: Dict[str, str] = field(default_factory=dict)

    def named(self, fact_ref: str, label: str) -> str:
        """``label`` with the figure's contract: "MONTHLY FEE (Master Services Agreement, Dunmore Retail plc and Ivel Freight Ltd)"."""
        c = self.contracts.get(fact_ref, "")
        return f"{label} ({c})" if c and _shown(c) else label

    def reason(self, fact_ref: str) -> str:
        """Why a withheld figure is not shown, in the app's words ("" when it is not withheld here)."""
        hits = self.withheld.get(fact_ref)
        if not hits:
            return ""
        phrases = list(dict.fromkeys(p.phrase() for p, _w in hits))
        if all(p.kind == "error" for p, _w in hits):
            return f"not shown because {_join(phrases)}"
        return f"not shown because {_join(phrases)}, and what was not read {WITHHELD_TAIL}"

    def public(self, labels: Mapping[str, str]) -> Dict[str, Any]:
        return {"rule": RULE, "complete": not self.parts,
                "not_read": [p.public() for p in self.parts],
                "withheld": [{"fact_ref": ref, "slot": self.named(ref, labels.get(ref, "")) if labels.get(ref) else "", "words": self.reason(ref),
                              "because": [{"kind": p.kind, "folder": p.folder, "part": p.path, "related": w} for p, w in hits]}
                             for ref, hits in self.withheld.items()],
                "shown_despite": [{"fact_ref": ref, "slot": self.named(ref, labels.get(ref, "")) if labels.get(ref) else "",
                                   "unrelated": [{"kind": p.kind, "folder": p.folder, "part": p.path, "unrelated": w} for p, w in hits]}
                                  for ref, hits in self.allowed.items()]}


def _join(items: Sequence[str]) -> str:
    items = list(items)
    return items[0] if len(items) == 1 else "; ".join(items[:-1]) + "; and " + items[-1]


class _Readings:
    """The documents read per registration (``FactsIndex.instruments``), looked up by registration id or source id."""

    def __init__(self, indexer: Any, scope: Scope) -> None:
        self.by_reg: Dict[str, Optional[List[Tuple[str, str, str, Tuple[str, ...]]]]] = {}
        self.reg_of_sid: Dict[str, str] = {}
        self.sid_of_reg: Dict[str, str] = {}
        self.unread_of_reg: Dict[str, bool] = {}
        facts_of = getattr(indexer, "facts_of", None)
        pairs = [(pid, sid) for _s, pid, sid, _n in scope.readable] + [(scope.project, str(p.get("source_id", ""))) for p in scope.lost]
        for pid, sid in pairs:
            fi = facts_of(pid, sid) if callable(facts_of) and sid else None
            if fi is None:
                continue
            reg = str(getattr(fi, "registration_id", ""))
            self.reg_of_sid[sid], self.sid_of_reg[reg] = reg, sid
            reading = getattr(fi, "reading", None)
            if callable(reading):                              # what was read and what was not, from ONE pass
                self.by_reg[reg], unread = reading()
                self.unread_of_reg[reg] = bool(unread)
            else:
                ins = getattr(fi, "instruments", None)
                self.by_reg[reg] = ins() if callable(ins) else None
                self.unread_of_reg[reg] = bool(fi.unread()) if hasattr(fi, "unread") else True
        # the reader's own organisation: the one party to every contract the app has read, when it has read three or more with different
        # parties; nothing otherwise (with two, the shared party may as well be the counterparty)
        sets = {frozenset(brand(p) for p in parties) for docs in self.by_reg.values() for _p, kind, _t, parties in docs or ()
                if kind in ("base", "restatement") and len(parties) >= 2 and all(brand(p) for p in parties)}
        common = frozenset.intersection(*sets) if len(sets) >= 3 else frozenset()
        self.own: frozenset = common if len(common) == 1 else frozenset()

    def parties_known(self, contract_brands: Iterable[str]) -> List[str]:
        """The parties of the documents read that name no party of this contract other than the reader's own organisation: the names a
        folder may carry to say it holds another contract's documents (a document that names a party of this one is never such evidence)."""
        others = set(contract_brands) - set(self.own)
        out: List[str] = []
        for docs in self.by_reg.values():
            for _p, _k, _t, parties in docs or ():
                if not ({brand(p) for p in parties} & others):
                    out += list(parties)
        return list(dict.fromkeys(out))

    def title_of(self, reg: str, path: str) -> str:
        for p, _k, title, _parties in self.by_reg.get(reg) or ():
            if p == path:
                return title
        return ""

    def parties_of(self, reg: str, path: str) -> Tuple[str, ...]:
        for p, _k, _t, parties in self.by_reg.get(reg) or ():
            if p == path:
                return parties
        return ()


def _shown(text: str) -> bool:
    """Words a screen shows as they are (runtime-contracts' strict free-text rule, the UI's ``freeTextProblem``): no figure in them."""
    from .decision_adapter import free_text_problem
    return isinstance(text, str) and bool(text.strip()) and not free_text_problem(text) and len(text) <= 160


def contract_words(fact: Any, readings: "_Readings") -> str:
    """(``fact``: one figure, or every figure of one contract.)"""
    return _contract_words(list(fact) if isinstance(fact, (list, tuple)) else [fact], readings)


def _contract_words(facts: Sequence[Any], readings: "_Readings") -> str:
    """The contract a figure belongs to, in the app's words, from ONE document it rests on as Context Runtime read them (its agreement or
    restatement: the latest restatement, else the earliest agreement; otherwise a controlling document): the title and the
    parties ("Master Services Agreement, Dunmore Retail plc and Ivel Freight Ltd", parties in alphabetical order); the title alone, or "the
    contract of" its parties, when only one of them can be shown; "" when neither can (a title or a party name with a number in it is never
    shown, so no figure travels as a name). Only to tell figures of one name apart; never a reason to show or withhold one."""
    from .facts import evidence_span
    docs: List[Tuple[str, str, Tuple[str, ...], bool]] = []
    for e in [e for fact in facts for e in (getattr(fact, "evidence", ()) or ())]:
        sp = evidence_span(e)
        reg, path = str(e.scope.subject), (sp[0] if sp else "")
        controlling = str(getattr(getattr(e, "role", None), "value", getattr(e, "role", "")) or "") == "controlling"
        signed = str(getattr(e, "signed", "") or "")
        for p, kind, title, parties in readings.by_reg.get(reg) or ():
            if p == path:
                docs.append((str(kind or ""), title if isinstance(title, str) else "", tuple(q for q in parties if isinstance(q, str)),
                             controlling, signed, f"{reg}/{p}"))
    # one fixed choice, whatever order the figures come in: the latest restatement, else the earliest agreement, else a controlling
    # document, else any (ties by where it is)
    rest = sorted((d for d in docs if d[0] == "restatement"), key=lambda d: (d[4], d[5]), reverse=True)
    base = sorted((d for d in docs if d[0] == "base"), key=lambda d: (d[4] or "~", d[5]))
    ctrl = sorted((d for d in docs if d[3]), key=lambda d: d[5])
    doc = (rest or base or ctrl or sorted(docs, key=lambda d: d[5]) or [None])[0]
    if doc is None:
        return ""
    title = doc[1] if _shown(doc[1]) else ""
    parties = sorted(dict.fromkeys(q for q in doc[2] if _shown(q)), key=str.casefold)
    named = _join_and(parties[:4]) if parties else ""
    for words in ((f"{title}, {named}" if title and named else ""), title, (f"the contract of {named}" if named else "")):
        if words and _shown(words):
            return words
    return ""


def _with(q: str, more: str) -> str:
    return f"{q}, {more}" if q else more


def _signed(fact: Any) -> str:
    """The earliest signing date of the documents a figure rests on, as written in its evidence ("" when none says)."""
    dates = [str(getattr(e, "signed", "") or getattr(e, "effective_from", "") or "") for e in getattr(fact, "evidence", ()) or ()]
    return min((d for d in dates if d), default="")


def _first_path(fact: Any) -> str:
    from .facts import evidence_span
    paths = []
    for e in getattr(fact, "evidence", ()) or ():
        sp = evidence_span(e)
        paths.append(f"{e.scope.subject}/{sp[0] if sp else ''}")
    return min(paths, default="")


def _join_and(items: Sequence[str]) -> str:
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _title_key(title: str) -> str:
    return " ".join(_tokens(title))


def _similar_title(title: str, titles: Iterable[str]) -> bool:
    """The same title as one of ``titles``, or one whose words are all among the other's ("Services Agreement" and "Master Services
    Agreement"): such an instrument may replace the other."""
    mine = set(_title_key(title).split())
    return bool(mine) and any(mine <= set(t.split()) or set(t.split()) <= mine for t in titles if t)


def _norm(p: str) -> str:
    """A registered location as text, compared without touching the disk (a lost folder may be a mount that no longer answers); the
    registry already holds each folder's real path."""
    return (os.path.normcase(os.path.normpath(p)).rstrip("/\\") or os.sep).casefold()


def _nested(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep) or a.startswith(b + "/") or b.startswith(a + "/")


def _names_party(runs: Sequence[Sequence[str]], party: str) -> bool:
    """Whether one of the names (``runs``) names ``party``: every distinctive word of it, in order, in one name; or its first one alone
    when that word is not a common one and has four letters or more."""
    words = distinctive(party)
    if not words:
        return False
    n = len(words)
    if n >= 2:                                                 # a name of two words or more, in full and in order
        for r in runs:
            if any(list(r[i:i + n]) == words for i in range(len(r) - n + 1)):
                return True
    b = words[0]
    if len(b) < 4 or b in _COMMON:
        return False
    return any(b in r and set(r) - {b} <= (_LEGAL | _COMMON) for r in runs)   # the word as the name, not inside a longer one


def relation(fact: Any, part: Part, readings: _Readings, scope: Scope) -> Tuple[bool, str]:
    """(related, why) for one fact and one inaccessible part: THE RULE in the module docstring, in its order."""
    from .facts import evidence_span
    if part.kind == "incomplete":
        return True, "the reading of that folder did not complete, so nothing is known of what it holds"
    docs: List[Tuple[str, str]] = []
    for e in getattr(fact, "evidence", ()) or ():
        sp = evidence_span(e)
        docs.append((str(e.scope.subject), sp[0] if sp else ""))
    regs = {r for r, _p in docs}
    if not regs:
        return True, "the documents this figure rests on are not known"
    # 1. separate folder
    part_reg = readings.reg_of_sid.get(part.source_id, "")
    if part_reg and part_reg in regs:
        return True, "it is in the same registered folder as a document this figure rests on"
    if not part.location:
        return True, "where that folder is on disk is not known"
    for reg in regs:
        loc = scope.locations.get(readings.sid_of_reg.get(reg, ""), "")
        if not loc:
            return True, "where the folder of a document this figure rests on is on disk is not known"
        if _nested(loc, part.location):
            return True, "that folder and the folder of a document this figure rests on contain one another"
    # 2. known parties
    contract = list(dict.fromkeys(p for r, path in docs for p in readings.parties_of(r, path)))
    if not any(brand(p) for p in contract):
        return True, "the documents this figure rests on do not name the contract's parties"
    if not all(brand(p) for p in contract):                    # "HP Inc", "BP plc": a name the rule cannot look for
        return True, "a party to this contract has no name the app can look for in other documents"
    titles = {_title_key(readings.title_of(r, path)) for r, path in docs} - {""}
    # 3. nothing read there points to this contract
    read = readings.by_reg.get(part_reg) if part_reg else None
    if read is None:
        return True, "the app has no reading of that folder"
    if part.kind == "folder" and readings.unread_of_reg.get(part_reg, True):
        return True, "the app's last reading of that folder was not complete"
    if part.kind == "folder" and not read:
        return True, "the app's last reading of that folder found no document in it"
    contract_brands = {brand(p) for p in contract if brand(p)}
    others = contract_brands - set(readings.own)              # this contract's parties but the reader's own organisation
    for path, kind, title, parties in read:
        named = {brand(p) for p in parties if brand(p)}
        changing = kind in _CHANGING_KINDS or bool(_CHANGING_TITLE.search(title or "")) or _similar_title(title, titles)
        doc = os.path.basename(path)
        if not named and kind not in _CONTRACT_KINDS_EXCLUDED:
            return True, f"a document read there ({doc}) does not name its parties, so it could amend this contract by title or date"
        if changing and named & contract_brands:
            return True, (f"a document read there ({doc}) changes, replaces or moves an agreement, or has the title of this contract, and names "
                          f"a party to this contract")
        if named & others:
            return True, f"a document read there ({doc}) names a party to this contract"
    # 4. its own name names another contract's party and none of this one's
    mine = {t for p in contract for t in distinctive(p)}
    if set(part.names(parents=True)) & mine:                  # any folder of its path: conservative
        return True, "its name, or the name of a folder it is in, shares a word with the name of a party to this contract"
    runs = part.name_runs(parents=False)                       # only its own names may say whose documents it holds
    for q in readings.parties_known(contract_brands):
        b = brand(q)
        if b and b not in contract_brands and b not in mine and _names_party(runs, q):
            return False, (f"its name names {q}, a party to another contract, and none of this contract's parties, and no document the app read "
                           f"there names a party to this contract")
    return True, "nothing shows it cannot hold a document of this contract"


def judge_or_withhold(facts: Sequence[Any], indexer: Any, scope: Scope) -> Judgement:
    """:func:`parts_of` then :func:`judge`; if either fails unexpectedly, every fact is withheld (fail closed), never an error page."""
    import logging
    try:
        return judge(facts, parts_of(indexer, scope), indexer, scope)
    except Exception as e:                                     # noqa: BLE001 - what could not be judged is withheld
        logging.getLogger(__name__).warning("coverage: judging what was not read failed (%s): every figure withheld", type(e).__name__)
        part = Part("error", "", "", "", "error", "what was read could not be checked")
        j = Judgement(parts=[part])
        for f in facts or ():
            j.withheld[f.slot.ref] = [(part, "what was read could not be checked")]
        return j


def judge(facts: Sequence[Any], parts: Sequence[Part], indexer: Any, scope: Scope) -> Judgement:
    """Each fact against each part (THE RULE): withheld when any part is related to it."""
    j = Judgement(parts=list(parts))
    if not parts:
        return j
    readings = _Readings(indexer, scope)
    for f in facts or ():
        ref = f.slot.ref
        rel, unrel = [], []
        for part in parts:
            related, why = relation(f, part, readings, scope)
            (rel if related else unrel).append((part, why))
        if rel:
            j.withheld[ref] = rel
        elif unrel:
            j.allowed[ref] = unrel
    try:
        _name_contracts(j, facts or (), readings, scope)
    except Exception:                                          # noqa: BLE001 - only a name: never a reason to withhold a figure
        j.contracts = {}
    return j


def _family(fact: Any) -> str:
    fam = getattr(fact.slot, "family", None)
    return str(fam) if isinstance(fam, str) and fam else str(fact.slot.ref).rsplit("#slot:", 1)[0]


#: letters that name contracts apart: never K or M (the strict free-text rule reads them as numbers), nor I or O (read as one and nought)
_LETTERS = "ABCDEFGHJLNPQRSTUVWXYZ"


def _name_contracts(j: "Judgement", facts: Sequence[Any], readings: "_Readings", scope: Scope) -> None:
    """Each figure's contract in words (:func:`contract_words`), worked out once per contract (the figure's family), so every figure of
    one contract reads the same. Contracts whose words read the same (two statements of work between the same parties, whose titles carry
    a number) are also named by the registered folder their documents are in when that tells them apart, otherwise by a letter each, in
    the order their documents were signed: one letter per contract, the same for every figure of it."""
    fams: Dict[str, List[Any]] = {}
    for f in facts:
        fams.setdefault(_family(f), []).append(f)
    words = {fam: contract_words(fs, readings) for fam, fs in fams.items()}
    names = {sid: name for _s, _p, sid, name in scope.readable}
    same: Dict[str, List[str]] = {}
    for fam, w in words.items():
        same.setdefault(w, []).append(fam)
    letters = iter(_LETTERS)                                   # one letter per contract across the whole answer: no letter names two
    for w, group in same.items():
        if len(group) < 2:
            continue
        where: Dict[str, str] = {}
        for fam in group:
            folders = {_own_name(names.get(readings.sid_of_reg.get(str(e.scope.subject), ""), ""))
                       for f in fams[fam] for e in getattr(f, "evidence", ()) or ()}
            where[fam] = next(iter(folders)) if len(folders) == 1 else ""
        if len(set(where.values())) == len(group) and all(where.values()) and all(_shown(_with(w, f"in {where[g]}")) for g in group):
            for fam in group:                                  # (the folder only with the words: a folder alone could name another group)
                words[fam] = _with(w, f"in {where[fam]}")
            continue

        def first_signed(g: str) -> Tuple[int, str]:          # a contract no document of which says when it was signed comes last
            dates = [d for d in (_signed(f) for f in fams[g]) if d]
            return (0, min(dates)) if dates else (1, "")
        order = sorted(group, key=lambda g: (first_signed(g), min((_first_path(f) for f in fams[g]), default=""), g))
        mine = [next(letters, "") for _ in order]
        if not all(mine):
            continue                                           # more than the letters: the screen numbers them
        _suffix(words, w, {fam: f"contract {letter}" for letter, fam in zip(mine, order)})
    for fam, fs in fams.items():
        for f in fs:
            j.contracts[f.slot.ref] = words[fam] if _shown(words[fam]) else ""


def _suffix(words: Dict[str, str], w: str, more: Dict[str, str]) -> None:
    """Each contract's words with what tells it apart; only that, for every one of them, when the words with it would be too long to
    show (never the words alone, which name them all the same)."""
    whole = {fam: _with(w, m) for fam, m in more.items()}
    use = whole if all(_shown(x) for x in whole.values()) else more
    for fam, x in use.items():
        words[fam] = x


def _own_name(name: str) -> str:
    """A registered folder's name without the app's own " (this session only)" note."""
    return re.sub(r"\s*\(this session only\)$", "", name or "").strip()


def searched(indexer: Any, readable: Sequence[Tuple[Any, str, str, str]], held: Iterable[str]) -> List[str]:
    """The names of the readable registrations searched in full (those with no part that was not read)."""
    held = set(held)
    facts_of = getattr(indexer, "facts_of", None)
    out = []
    for _s, pid, sid, name in readable:
        fi = facts_of(pid, sid) if callable(facts_of) else None
        if fi is None or getattr(fi, "registration_id", "") not in held:
            out.append(name or sid)
    return out


def unread_folders(j: Judgement) -> List[Dict[str, str]]:
    """The folders the app cannot read now, as entries of a reply's ``unread`` list (``file`` "all of it")."""
    return [{"folder": p.folder, "file": "all of it", "why": p.why or "denied", "why_words": p.why_words} for p in j.parts if p.kind == "folder"]


def _file_entries(j: Judgement) -> List[Dict[str, str]]:
    return [{"folder": p.folder, "file": p.path or "(its reading did not complete)", "why": p.why, "why_words": p.why_words or "it could not be read"}
            for p in j.parts if p.kind in ("file", "incomplete")]


def not_searched(j: Judgement) -> List[str]:
    """``Not searched: <folder>, because the app cannot read it now. <what to do>`` for each folder the app cannot read now (the words of a
    person's reply, ``projects_api._unreadable_folders``), for a record that has no such line of its own."""
    return [f"Not searched: {p.folder}, because the app cannot read it now. {p.message}".rstrip() for p in j.parts if p.kind == "folder"]


def remedies(j: Judgement, folders: bool = False) -> List[str]:
    """What to do about the parts that were not read, once each. A folder the app cannot read now is told by the reply's "Not searched"
    line with its own remedy; ``folders`` includes those remedies here too (a record that stands on its own)."""
    from .facts import unread_sentences
    files = _file_entries(j)
    out = unread_sentences(files, quoted=False)[len(files):]
    out += [p.message for p in j.parts if (p.kind == "file" or (folders and p.kind == "folder")) and p.message]
    return list(dict.fromkeys(out))


def sentences(j: Judgement, labels: Mapping[str, str], searched_names: Sequence[str]) -> List[str]:
    """What the person is told, true in every case: what was searched in full; each part that was not read, why, and that its folder is
    not quoted (``facts.unread_sentences``); each figure shown although something was not read, and why that cannot bear on it; and
    what to do. (Each withheld figure says why in its own line: ``Judgement.reason``; a folder the app cannot read now is told by the
    reply's "Not searched" line.)"""
    from .facts import unread_sentences
    if not j.parts:
        return []
    out: List[str] = []
    if searched_names:
        out.append(f"Searched in full: {', '.join(dict.fromkeys(searched_names))}.")
    files = _file_entries(j)
    out += unread_sentences(files, quoted=False)
    if any(p.kind == "error" for p in j.parts):
        out.append("The app could not check what it read against what it could not read, so every figure is withheld. Ask again; if it "
                   "happens again, the app's log says why.")
    for ref, hits in j.allowed.items():
        out.append(f"{j.named(ref, labels.get(ref) or 'A figure')} is shown although {_join([p.phrase() for p, _w in hits])}: "
                   + "; ".join(f"{p.label()}: {w}" for p, w in hits) + ".")
    out += list(dict.fromkeys(p.message for p in j.parts if p.kind == "file" and p.message))
    return out
