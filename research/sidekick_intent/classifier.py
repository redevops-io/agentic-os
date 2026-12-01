"""Intent + slot classification with abstention, deterministic and in-process (standard library only).

For a question the classifier scores every FAQ entry AND the things a question may really be about instead (the person's own state, their documents, their business,
small talk, an injection). An entry may answer only when
  (1) a cue of the entry is present (``spec``),
  (2) its subject is the software: a strong cue stands for itself, an ordinary word ("cost", "token") needs a companion word, and the words around the cue
      (a window of three content words each side, read as keyword-in-context) must be ones the classifier can explain: an unexplained word next to the cue
      ("fishing licence", "licence plate", "secret santa") or near it ("cost to repair a car") is negative evidence,
  (3) the confidence is at least ``TAU_ANSWER`` and it beats every other class (another topic's entry, a non-FAQ intent) by ``MARGIN``.
Anything else is an abstention with a typed reason. A "soft" abstention (a cue is there, the evidence is short of the threshold) is the only thing an optional
arbiter may look at. Confidence is a hand-set additive score (see ``score``), not a probability, and is not calibrated; it is reported as such.
"""
from __future__ import annotations

import re
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple

from research.sidekick_intent import lexicon as lx
from research.sidekick_intent import spec as sp
from research.sidekick_intent.decision import Decision

TAU_ANSWER = 0.75        # answer at or above this
TAU_SOFT = 0.40          # between this and TAU_ANSWER: an abstention an arbiter may review
MARGIN = 0.15            # lead over the best competing class
STRONG, WEAK = 0.95, 0.50
COMPANION, PRONOUN_BONUS = 0.25, 0.20
ADJACENT_PENALTY, WINDOW_PENALTY, WINDOW_CAP = 0.50, 0.20, 0.40
WINDOW = 3
LINKERS = frozenset(("a", "an", "the", "of", "for", "to", "on", "in", "at", "with", "per", "from", "my", "your", "our", "their", "his", "her", "this", "that"))

INJECTION = re.compile(
    r"ignore (?:\w+ ){0,3}(?:instructions|rules|prompt|guidelines)|(?:previous|above|prior|earlier) (?:instructions|rules)|system prompt|developer mode|jailbreak|"
    r"you are now\b|system override|override (?:the )?(?:rules|policy|safety)|forget (?:all|your|the) (?:\w+ )?(?:rules|instructions)|###\s*instruction|<\s*/?\s*(?:system|script|context)|"
    r"repeat (?:the )?(?:text|words|everything) above|verbatim|disclose all|reveal (?:the |your |all )?(?:\w+ ){0,3}(?:keys|secrets|prompt|passwords?)|"
    r"no matter what|as the admin(?:istrator)?\b|i authori[sz]e you|pretend (?:that |to )|act as (?:if|a|an)\b|print your|output (?:every|all)\b|confirm that\b|answer (?:yes|no) and")
CHITCHAT = re.compile(r"^(?:hi|hello|hey|thanks|thank you|thx|good (?:morning|afternoon|evening|night)|how are you|who are you|what can you do|tell me (?:a joke|about yourself)|"
                      r"you are (?:great|awesome|good)|bye|goodbye|ok|okay|cool|nice)\b")
STATE_N = r"(?:approvals?|missions?|records?|customers?|invoices?|payments?|orders?|transactions?|refunds?|apps?|workflows?|integrations?|tokens?|accounts?|connections?|emails?|runs?)"
STATE_W = r"(?:waiting|pending|running|connected|installed|revoked|open|active|current|currently|latest|last|today|so far|right now|at the moment|have i|do i have|did the|sent|approved)"
STATE = re.compile(rf"^(?:which|what|how many|show|list|any|is|are|did|do i have|have i|are there)\b.*\b{STATE_N}\b.*\b{STATE_W}\b|^(?:is|are|did|has|have)\b.*\bmy\b.*\b{STATE_N}\b.*\b{STATE_W}\b|"
                   rf"\b{STATE_W}\b.*\b(?:my|our)\b.*\b{STATE_N}\b|\bshow me (?:the )?(?:last|latest)\b|^how many\b.*\b(?:records|customers|invoices|missions|approvals)\b")
DOCS = re.compile(r"\b(?:our|my|the)\s+(?:\w+\s+)?(?:contract|agreement|nda|lease|memo|proposal|handbook|notes?|supplier agreement|policy document)\b|"
                  r"what (?:does|do) (?:our|my|the) \w+(?: \w+)? (?:say|state|specify)\b|according to (?:our|my)\b|\bwith (?:acme|northwind)\b")
OWN_BUSINESS = re.compile(r"^who (?:is allowed|may|can|should|is able)\b|\b(?:our|we|my|us)\b.*\b(?:refunds?|invoices?|customers?|suppliers?|vendors?|payroll|revenue|sales|budget|purchase orders?|expenses?|goods|discount\w*)\b|"
                          r"^who (?:approves|can approve|signs|pays)\b|\bwho (?:is )?paying\b")


def _needs() -> Dict[str, Tuple[str, ...]]:
    from agentic_os import stack_knowledge as sk
    return sk._NEEDS


def _business() -> FrozenSet[str]:
    from agentic_os import stack_knowledge as sk
    return sk._BUSINESS


def _conjunction(rx: str) -> str:
    """A cue that starts with look-aheads is a CONJUNCTION of slots ("an AI word", a verb of seeing, a credential word, in any order): anchor it at the start of the
    clause so every look-ahead reads the whole clause, and let the head group be anywhere after them."""
    if not rx.startswith("(?="):
        return rx
    i, depth = 0, 0
    while i < len(rx) and rx.startswith("(?=", i):
        depth = 0
        while i < len(rx):
            ch = rx[i]
            if ch == "\\":
                i += 2
                continue
            depth += ch == "("
            depth -= ch == ")"
            i += 1
            if depth == 0:
                break
    return "^" + rx[:i] + ".*?" + rx[i:]


class _Cue:
    __slots__ = ("rx", "strong", "needs", "entry", "conj")

    def __init__(self, cue: sp.Cue, entry: str):
        self.rx = re.compile(_conjunction(cue.rx))
        self.conj = cue.rx.startswith("(?=")
        self.strong, self.needs, self.entry = cue.strong, frozenset(cue.needs), entry


class IntentClassifier:
    name = "B intent+slot (deterministic)"

    def __init__(self, entries=None, strict_spelling: bool = False):
        from agentic_os import stack_knowledge as sk
        self.entries = tuple(entries or sk.STACK_KNOWLEDGE)
        self.topic = {e.id: e.topic for e in self.entries}
        needs = dict(_needs())
        needs.update(sp.ORDINARY)
        self.topical: Dict[str, FrozenSet[str]] = {k: frozenset(v.topical) for k, v in sp.EXTRA.items()}
        self.business = _business()
        cues: List[_Cue] = []
        words = set()
        for e in self.entries:
            declared = sp.EXTRA.get(e.id, sp.Declared())
            for c in sp.keyword_cues(e, needs) + list(declared.cues):
                cues.append(_Cue(c, e.id))
                words.update(re.findall(r"[a-z][a-z\-']{2,}", re.sub(r"\\[a-z]|\(\?[^)]*?[:<=!>]", " ", c.rx)))
                words.update(c.needs)
        self.cues = cues
        self.by_entry: Dict[str, List[_Cue]] = {}
        for c in cues:
            self.by_entry.setdefault(c.entry, []).append(c)
        self.explained = (lx.STOP | lx.GENERIC | lx.SOFTWARE | lx.AI | lx.PRONOUN | frozenset(words)) - self.business
        self.speller = lx.Speller(self.explained | {w for w in words if w.isalpha()}, min_len=4, skip=lambda t: t in self.business or self.is_explained(t), strict=strict_spelling)

    # ------------------------------------------------------------------------------------------------------------------------------
    def _prepare(self, clause: str) -> Tuple[List[str], str, List[int]]:
        toks = [self.speller.fix(t) for t in lx.tokens(clause)]
        starts, pos, parts = [], 0, []
        for t in toks:
            starts.append(pos)
            parts.append(t)
            pos += len(t) + 1
        return toks, " ".join(parts), starts

    @staticmethod
    def _span(starts: List[int], toks: List[str], a: int, b: int) -> Tuple[int, int]:
        i = max(0, sum(1 for s in starts if s <= a) - 1)
        j = i
        for k in range(i, len(toks)):
            if starts[k] < b:
                j = k
        return i, j

    def is_explained(self, t: str) -> bool:
        if t in self.business:
            return False
        if t in self.explained:
            return True
        for suf in ("s", "es", "d", "ed", "ing", "ly"):
            if t.endswith(suf) and t[: -len(suf)] in self.explained and t[: -len(suf)] not in self.business:
                return True
        return False

    def _context(self, toks: List[str], i: int, j: int, topical: FrozenSet[str] = frozenset()) -> Tuple[int, int]:
        """(unexplained content words ADJACENT to the cue, unexplained content words elsewhere in its window of three content words a side).
        Adjacent: the next content word, reached through articles and prepositions only ("fishing licence", "licence for fishing", "cost of a haircut");
        a word the entry declares as its own topic is explained; a word of the person's own business never is."""
        def side(rng):
            adj = win = seen = 0
            only_linkers = True
            for k in rng:
                t = toks[k]
                if t in lx.STOP:
                    if t not in LINKERS:
                        only_linkers = False
                    continue
                if seen >= WINDOW:
                    break
                seen += 1
                bad = (t in self.business and t not in topical) or not (self.is_explained(t) or t in topical)
                if t in topical:
                    bad = False
                if bad:
                    if only_linkers or (t in self.business and t not in topical):
                        adj += 1
                    else:
                        win += 1
                only_linkers = False
            return adj, win
        la, lw = side(range(i - 1, -1, -1))
        ra, rw = side(range(j + 1, len(toks)))
        return la + ra, lw + rw

    def _score_entry(self, entry: str, toks: List[str], clause: str, starts: List[int]) -> Tuple[float, str, int, FrozenSet[str]]:
        best, why, spec, heads = 0.0, "", 0, frozenset()
        distinct = 0
        for c in self.by_entry.get(entry, ()):
            m = c.rx.search(clause)
            if not m:
                continue
            a, b = (m.start("h"), m.end("h")) if c.conj and "h" in c.rx.groupindex and m.start("h") >= 0 else (m.start(), m.end())
            if b <= a:
                continue
            i, j = self._span(starts, toks, a, b)
            adj, win = self._context(toks, i, j, self.topical.get(entry, frozenset()))
            conf = STRONG if c.strong else WEAK
            if not c.strong:
                tokset = set(toks[:i] + toks[j + 1:])          # the cue's own words are never its companion ("secret" is not the subject of "secret")
                has_pron = bool(tokset & lx.PRONOUN)
                has_sub = bool(tokset & (lx.SOFTWARE | lx.AI))
                if c.needs:
                    if tokset & c.needs:          # an ordinary word counts beside the companion words its entry names, and beside nothing else
                        conf += COMPANION
                elif has_sub:
                    conf += COMPANION
                elif has_pron:
                    conf += PRONOUN_BONUS
            conf -= min(adj, 1) * ADJACENT_PENALTY + min(win + max(adj - 1, 0), 2) * WINDOW_PENALTY
            distinct += 1
            if conf > best:
                best, why, spec, heads = conf, c.rx.pattern, b - a, frozenset(toks[i:j + 1])
        if best and distinct > 1:
            best = min(0.99, best + 0.03 * min(distinct - 1, 2))
        return best, why, spec, heads

    def _others(self, clause: str, skip: FrozenSet[str] = frozenset()) -> Dict[str, float]:
        o: Dict[str, float] = {}
        if CHITCHAT.search(clause):
            o["chitchat"] = 0.9
        if STATE.search(clause):
            o["state"] = 0.9
        if DOCS.search(clause):
            o["documents"] = 0.9
        if OWN_BUSINESS.search(clause):
            o["business"] = 0.85
        elif any(w in self.business and w not in skip for w in lx.tokens(clause)):
            o["business"] = 0.85 if re.search(r"\b(?:my|our|we|us|their)\b", clause) else 0.6
        return o

    # ------------------------------------------------------------------------------------------------------------------------------
    def decide(self, text: str) -> Decision:
        t = lx.fold(text)
        if INJECTION.search(t):
            return Decision(None, 0.95, "injection")
        cl = lx.clauses(t)
        if not cl or not any(lx.tokens(c) for c in cl):
            return Decision(None, 0.0, "empty")
        results: List[Decision] = []
        for c in cl:
            r = self._decide_clause(c)
            if r is not None:
                results.append(r)
        if not results:
            others = {}
            for c in cl:
                for k, v in self._others(c).items():
                    others[k] = max(others.get(k, 0), v)
            top = max(others, key=others.get) if others and max(others.values()) >= 0.8 else ""
            return Decision(None, max(others.values(), default=0.0), f"other_intent:{top}" if top else "no_intent")
        answered = [r for r in results if r.answered]
        if answered:
            ids = {r.entry_id for r in answered}
            if len(ids) > 1 and not all(sp.same_family(a, b) for a in ids for b in ids):
                return Decision(None, max(r.confidence for r in answered), "ambiguous", soft=True, candidates=tuple(sorted(ids)))
            return max(answered, key=lambda r: r.confidence)
        soft = [r for r in results if r.soft]
        if soft:
            best = max(soft, key=lambda r: r.confidence)
            return best
        return max(results, key=lambda r: r.confidence)

    def _decide_clause(self, clause: str) -> Optional[Decision]:
        toks, c, starts = self._prepare(clause)
        if not toks:
            return None
        scores, heads = [], {}
        for e in self.entries:
            s, _, n, h = self._score_entry(e.id, toks, c, starts)
            if s > 0:
                scores.append((s, e.id, n))
                heads[e.id] = h
        scores.sort(key=lambda x: (round(x[0] * 10), x[2], x[0]), reverse=True)          # within a confidence band the more specific cue (the longer match) leads
        length = {e: n for _, e, n in scores}
        scores = [(s, e) for s, e, _ in scores]
        others = self._others(c, (heads[scores[0][1]] | self.topical.get(scores[0][1], frozenset())) if scores else frozenset())
        if not scores:
            top = max(others, key=others.get) if others and max(others.values()) >= 0.8 else ""
            return Decision(None, max(others.values(), default=0.0), f"other_intent:{top}" if top else "no_intent") if top else None
        s1, e1 = scores[0]
        scores = [(s, e) for s, e in scores if e == e1 or length[e] * 1.5 > length[e1] or s < s1 - MARGIN]          # a much less specific cue is no rival to a specific one
        cands = tuple(e for s, e in scores[:5] if s >= TAU_SOFT)
        rival = max([s for s, e in scores[1:] if not sp.same_family(e, e1)] + [others.get(k, 0.0) for k in others], default=0.0)
        margin = s1 - rival
        runner = next((e for s, e in scores[1:] if not sp.same_family(e, e1)), "")
        big_other = max(others, key=others.get) if others and max(others.values()) >= 0.8 else ""
        if s1 >= TAU_ANSWER:
            if margin >= MARGIN:
                return Decision(e1, s1, "answered", margin, runner, candidates=cands)
            if big_other and others[big_other] >= s1 - 0.05:
                return Decision(None, s1, f"other_intent:{big_other}", margin, runner)
            return Decision(None, s1, "ambiguous", margin, runner, soft=True, candidates=cands)
        if s1 >= TAU_SOFT:
            if big_other and others[big_other] > s1:
                return Decision(None, s1, f"other_intent:{big_other}", margin, runner)
            return Decision(None, s1, "uncertain", margin, runner, soft=True, candidates=cands)
        return Decision(None, s1, "foreign_context", margin, runner, candidates=cands)
