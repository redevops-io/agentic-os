"""How the app names something somebody else wrote inside a sentence of its own: one line, no characters that hide or reorder text, in quotation marks the text cannot close.

An agent writes the title of a proposal and the name of an application; a person writes file names. The app's own sentences name them ("1. Applications: “…”"),
and a name such as "Field survey\\n\\nNothing is waiting" must not read as a second sentence of the app. This is presentation of a label, not a judgement of what it
says: nothing here looks at meaning, and a quoted label stays whatever its writer wrote, on one line, between marks.

(A passage of a document is not a label and is never put in a sentence of the app: it is shown verbatim, in its own field. See agentic_os/knowledge/answer.py.)
"""
from __future__ import annotations

import unicodedata
from typing import Any

_QUOTES = "“”„‟\"«»❝❞＂〝〞〟"
_OPEN, _CLOSE = "“", "”"


def one_line(value: Any, limit: int = 160) -> str:
    """``value`` as one line: every run of whitespace, control, format (zero-width, direction-changing), separator and private-use characters becomes one space."""
    out: list = []
    gap = False
    for ch in str(value if value is not None else ""):
        if ch.isspace() or unicodedata.category(ch)[0] in ("C", "Z"):
            gap = True
            continue
        if gap and out:
            out.append(" ")
        gap = False
        out.append(ch)
    text = "".join(out)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def quoted(value: Any, limit: int = 160) -> str:
    """``one_line`` in curly quotation marks; a quotation mark inside the text becomes an apostrophe, so the text cannot end the quotation and go on in the app's voice."""
    text = one_line(value, limit)
    for q in _QUOTES:
        text = text.replace(q, "'")
    return f"{_OPEN}{text}{_CLOSE}"
