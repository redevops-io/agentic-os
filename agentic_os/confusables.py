"""Look-alike text, after Unicode Technical Standard #39 (Unicode Security Mechanisms): the confusable skeleton and mixed-script words.

* ``skeleton(text)``: UTS #39 section 4. Two strings whose skeletons are equal look alike on a screen ("Сlaude" with a Cyrillic С and
  "Claude"; "Gеmini" with a Cyrillic е and "Gemini"; a Greek omicron and a Latin o). NFD, every character replaced by its prototype
  from the Unicode confusables mapping, NFD again.
* ``mixed_scripts(word)``: the scripts a single word mixes (UTS #39 section 5.1, the resolved script set, with the Han / Japanese / Korean
  augmentation), or ``()`` when the word is single-script. Common and Inherited characters (digits, punctuation, combining marks) go
  with any script. This uses the Script property, not Script_Extensions.
* ``look_alike_key(text)``: the skeleton for a comparison that also ignores case. Case is folded between two skeleton passes (a
  prototype can be a capital letter), and a Latin small capital (ɢ, ʙ) counts as its capital letter, since case does not count.

The tables are generated from Unicode 18.0.0 data by ``scripts/generate_confusables.py`` into ``agentic_os/_confusables_data.py``
(source files and their SHA-256 are named there). Standard library only.
"""
from __future__ import annotations

import bisect
import unicodedata
from functools import lru_cache
from typing import Dict, FrozenSet, List, Tuple

from agentic_os import _confusables_data as _data

UNICODE_VERSION = _data.UNICODE_VERSION
_NEUTRAL = {"Common", "Inherited", "Unknown"}
# UTS #39 5.1: a Han character can be part of Chinese (Hanb), Japanese (Jpan) or Korean (Kore) writing; kana only of Japanese, Hangul only
# of Korean, Bopomofo only of Chinese with Bopomofo
_AUGMENT = {"Han": {"Han", "Hanb", "Jpan", "Kore"}, "Hiragana": {"Hiragana", "Jpan"}, "Katakana": {"Katakana", "Jpan"},
            "Hangul": {"Hangul", "Kore"}, "Bopomofo": {"Bopomofo", "Hanb"}}


@lru_cache(maxsize=1)
def _mapping() -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in "".join(_data.CONFUSABLES).split(";"):
        src, _, tgt = item.partition(">")
        out[chr(int(src, 16))] = "".join(chr(int(t, 16)) for t in tgt.split())
    return out


@lru_cache(maxsize=1)
def _ranges() -> Tuple[List[int], List[int], List[str]]:
    los: List[int] = []
    his: List[int] = []
    names: List[str] = []
    for item in "".join(_data.SCRIPT_RANGES).split(";"):
        lo, hi, idx = item.split("-")
        los.append(int(lo, 16))
        his.append(int(hi, 16))
        names.append(_data.SCRIPT_NAMES[int(idx)])
    return los, his, names


def script_of(ch: str) -> str:
    """The Script property of one character ("Latin", "Cyrillic", "Common", …); "Unknown" for an unassigned one."""
    los, his, names = _ranges()
    cp = ord(ch)
    i = bisect.bisect_right(los, cp) - 1
    return names[i] if i >= 0 and cp <= his[i] else "Unknown"


def skeleton(text: str) -> str:
    """The UTS #39 skeleton: equal skeletons mean the two strings can be mistaken for each other."""
    table = _mapping()
    nfd = unicodedata.normalize("NFD", text)
    return unicodedata.normalize("NFD", "".join(table.get(ch, ch) for ch in nfd))


@lru_cache(maxsize=4096)
def _small_capital(ch: str) -> str:
    name = unicodedata.name(ch, "")
    prefix = "LATIN LETTER SMALL CAPITAL "
    return name[len(prefix):] if name.startswith(prefix) and len(name) == len(prefix) + 1 else ch


def look_alike_key(text: str) -> str:
    """Equal keys: the two strings can be mistaken for each other when case does not count either."""
    key = text
    for _ in range(2):
        key = skeleton("".join(_small_capital(ch) for ch in key)).casefold()
    return unicodedata.normalize("NFC", key)


def mixed_scripts(word: str) -> Tuple[str, ...]:
    """The scripts ``word`` mixes, sorted, or ``()`` when a single script (as UTS #39 resolves it) covers every letter of it."""
    resolved: FrozenSet[str] | None = None
    seen: List[str] = []
    for ch in unicodedata.normalize("NFKC", word):
        script = script_of(ch)
        if script in _NEUTRAL:
            continue
        if script not in seen:
            seen.append(script)
        aug = frozenset(_AUGMENT.get(script, {script}))
        resolved = aug if resolved is None else resolved & aug
    if resolved is None or resolved:
        return ()
    return tuple(sorted(seen))
