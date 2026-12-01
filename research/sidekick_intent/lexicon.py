"""Normalisation and the small closed vocabularies the classifier reads. Standard library only."""
from __future__ import annotations

import re
import unicodedata
from typing import Dict, FrozenSet, Iterable, List, Optional, Tuple

MAX_CHARS = 1200            # longer input is cut: nothing the FAQ answers needs more, and a 3000-character string must not cost 3000 characters of matching

#: function words: never evidence for or against anything
STOP: FrozenSet[str] = frozenset("""a an the of to in on at by for from with without about as into onto over under up out off per via and or but so if then than that this these those
i me my mine we us our ours you your yours he she it its they them their is am are was were be been being do does did done doing have has had having can could will would shall
should may might must not no nor yes what which who whom whose where when why how there here also too very just still yet even ever again already any some more most much many
such own same other another each every both either neither all one two three please hi hello hey ok okay thanks thank oh well""".split())
#: ordinary words of asking and of describing a service: explained, whatever the topic
GENERIC: FrozenSet[str] = frozenset("""tell explain show give know understand want need wonder wondering curious possible able allowed allow let make made get got getting go goes going come
use used using usage work works working worked run runs running mean means meant difference different between overview describe description details detail
completely permanently forever entirely fully anymore overall listed list available supported isnt enter enters entered type typed put paste pasted give gave hand hands save saved saving
handle handled handles handling keep kept keeping store stored storing send sent sending see sees seen read reads share shared sharing look looks looked visible
whole entire everything anything something thing things way ways really actually exactly basically generally mostly mainly roughly company companies team teams
business businesses organisation organization org startup enterprise consultancy firm client work internal internally commercial commercially anyone anybody
someone somebody everyone people person human humans real long short new old free paid ask asked asking question questions answer answers help helps helping
safe safely secure securely good bad right wrong ready okay fine fully partly part parts side sides place places end ends point points case cases""".split())
#: how a person refers to the software and to its AI
SOFTWARE: FrozenSet[str] = frozenset(("software", "product", "stack", "platform", "app", "apps", "application", "applications", "tool", "tools", "service", "system", "assistant",
                                      "sidekick", "redevops", "agentic", "version", "edition", "hosted", "managed", "selfhosted", "self-hosted", "installation", "install", "edition"))
AI: FrozenSet[str] = frozenset(("ai", "model", "models", "llm", "llms", "agent", "agents", "bot", "bots", "assistant", "sidekick", "mission", "missions", "copilot"))
PRONOUN: FrozenSet[str] = frozenset(("it", "this", "you", "your", "yours", "that", "its"))

_TOKEN = re.compile(r"[a-z0-9]+(?:['\-][a-z0-9]+)*")


def fold(text: str) -> str:
    t = unicodedata.normalize("NFKD", (text or "")[:MAX_CHARS]).lower()
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.replace("\u2019", "'").replace("\u2018", "'")
    t = re.sub(r"(?<=[a-z])'s\b", "", t)          # possessive: "app's" is "app"
    return t.replace("‑", "-").replace("–", "-").replace("—", " - ")


def clauses(text: str) -> List[str]:
    """Sentences, and for a long one its comma / conjunction clauses: a long rambling input is judged where its cue is, not as a whole."""
    out: List[str] = []
    for s in re.split(r"[.?!;\n]+", text):
        s = s.strip()
        if not s:
            continue
        if len(s.split()) > 22:
            out.extend(p.strip() for p in re.split(r",|\b(?:but|so|and then|because|which|meaning)\b", s) if p.strip())
        else:
            out.append(s)
    return out


def tokens(clause: str) -> List[str]:
    return _TOKEN.findall(clause)


def edit_distance_le1(a: str, b: str) -> bool:
    """Damerau-Levenshtein distance <= 1 (one insertion, deletion, substitution or adjacent transposition)."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = [i for i in range(la) if a[i] != b[i]]
        if len(diff) == 1:
            return True
        return len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]
    s, l = (a, b) if la < lb else (b, a)
    i = 0
    while i < len(s) and s[i] == l[i]:
        i += 1
    return s[i:] == l[i + 1:]


def is_transposition(a: str, b: str) -> bool:
    if len(a) != len(b) or a == b:
        return False
    d = [i for i in range(len(a)) if a[i] != b[i]]
    return len(d) == 2 and d[1] == d[0] + 1 and a[d[0]] == b[d[1]] and a[d[1]] == b[d[0]]


def is_missing_letter(typed: str, word: str) -> bool:
    return len(typed) + 1 == len(word) and edit_distance_le1(typed, word)


class Speller:
    """Fixes a token that is one edit away from exactly one word of the vocabulary. Short words are left alone (too many neighbours)."""

    def __init__(self, vocab: Iterable[str], min_len: int = 5, skip=None, strict: bool = False):
        self.strict = strict
        self.skip = skip or (lambda t: False)
        self.vocab = sorted({w for w in vocab if len(w) >= min_len and w.isalpha()})
        self.known = frozenset(vocab)
        self.min_len = min_len
        self._cache: Dict[str, str] = {}

    def fix(self, tok: str) -> str:
        if tok in self.known or len(tok) < self.min_len or not tok.isalpha() or self.skip(tok) or tok in STOP:
            return tok
        if tok in self._cache:
            return self._cache[tok]
        if self.strict:
            # only the typos a person makes: two letters swapped, or one letter left out of a longer word. A one-letter difference that turns a real word into
            # another real word ("contract" -> "contact", "rice" -> "price", "cooked" -> "looked") is never a correction.
            near = [w for w in self.vocab if w[0] == tok[0] and (is_transposition(tok, w) or (len(tok) >= 6 and is_missing_letter(tok, w)))]
        else:
            near = [w for w in self.vocab if abs(len(w) - len(tok)) <= 1 and w[0] == tok[0] and edit_distance_le1(tok, w)]
            if not near:
                near = [w for w in self.vocab if abs(len(w) - len(tok)) <= 1 and w[-1] == tok[-1] and edit_distance_le1(tok, w)]
        out = near[0] if len(near) == 1 else tok
        self._cache[tok] = out
        return out
