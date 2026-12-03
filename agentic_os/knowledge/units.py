"""The units a document is read in for amendments: a paragraph (text between blank lines), or, when a paragraph is laid out one clause per physical line, each clause.

Also the offered LINES of a passage and the retrieval threshold, which the answer and the search use and the gate recomputes from. Pure and tiny, shared by the index (which stores the units with their exact line numbers) and by the tests. A paragraph is split into its physical lines only when at
least two of its lines start with a clause marker (``1.``, ``3.1``, ``Section 4``, ``(a)``): then each line is a clause. A paragraph that is merely wrapped at a column width is
one unit, so a sentence is never cut.
"""
from __future__ import annotations

import re
from typing import List, NamedTuple

_MARKER = re.compile(r"^\s*(?:(?:Section|Clause|Paragraph|Article|Schedule|Appendix|Annex|Exhibit)\s+)?(?:\d+(?:\.\d+)*[.)]?|\([a-z0-9]{1,4}\))(?=\s)", re.I)


class Unit(NamedTuple):
    first: int        # 1-based first line of the unit in the file
    last: int
    text: str         # exactly as the file has it (the lines joined with a newline)


def split_units(text: str, rows: bool = False) -> List[Unit]:
    """``rows``: a table file, one unit per row."""
    out: List[Unit] = []
    lines = (text or "").split("\n")
    if rows:
        return [Unit(i, i, ln.strip("\r")) for i, ln in enumerate(lines, 1) if ln.strip()]
    i, n = 0, len(lines)
    while i < n:
        if not lines[i].strip():
            i += 1
            continue
        j = i
        while j < n and lines[j].strip():
            j += 1
        block = lines[i:j]
        if len(block) > 1 and sum(1 for ln in block if _MARKER.match(ln)) >= 2:
            starts = [k for k, ln in enumerate(block) if _MARKER.match(ln)]
            if starts[0] != 0:
                starts = [0] + starts
            starts.append(len(block))
            for a, b in zip(starts, starts[1:]):
                out.append(Unit(i + a + 1, i + b, "\n".join(x.rstrip("\r") for x in block[a:b]).strip("\r\n")))
        else:
            out.append(Unit(i + 1, j, "\n".join(x.rstrip("\r") for x in block).strip("\r\n")))
        i = j
    return out


_WORD = re.compile(r"[^\W_]+", re.UNICODE)
TABULAR = (".csv", ".tsv")


def split_lines(file: str, text: str) -> List[str]:
    """The lines of one passage as a model is offered them: a paragraph each, or a row each for a table. Text is not altered; only blank lines between units are dropped (answer.lines_of)."""
    units = text.split("\n") if (file or "").lower().endswith(TABULAR) else re.split(r"\n[ \t]*\n", text)
    return [u.strip("\r\n") for u in units if u.strip()]


def matches_enough(terms: List[str], text: str) -> bool:
    """A hit must match at least two of the query's distinctive words (one, when the query has only one) (search.py)."""
    if not terms:
        return False
    have = {w.casefold() for w in _WORD.findall(text)}
    return sum(1 for t in terms if t.casefold() in have) >= min(2, len(terms))
