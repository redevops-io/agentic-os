"""The units a document is read in for amendments: a paragraph (text between blank lines), or, when a paragraph is laid out one clause per physical line, each clause.

Pure and tiny, shared by the index (which stores the units with their exact line numbers) and by the tests. A paragraph is split into its physical lines only when at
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


def split_units(text: str) -> List[Unit]:
    out: List[Unit] = []
    lines = (text or "").split("\n")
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
