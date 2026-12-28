"""Paragraph-aware chunking, identical to ``redevops_rag.ingest.chunk_text``, plus the source offsets of every chunk.

The desktop build cannot import redevops-rag (it pulls torch), so the algorithm is replicated here and ``tests/test_knowledge_chunk.py``
pins equivalence against the reference file when it is present. Offsets: a chunk made of whole paragraphs spans from the first
character of its first paragraph to the last character of its last one (the text between paragraphs is collapsed to ``"\\n\\n"`` in the
chunk, so a chunk's own text need not be a substring of the source; its span still bounds where it came from). A hard-split piece
of a long paragraph is an exact slice, and its span is exact.
"""
from __future__ import annotations

from typing import List, NamedTuple, Tuple


class Chunk(NamedTuple):
    text: str
    start: int      # offset of the first source character the chunk covers
    end: int        # offset one past the last


def _paragraphs(text: str) -> List[Tuple[str, int]]:
    """(stripped paragraph, its start offset in ``text``) for every non-blank ``"\\n\\n"``-separated paragraph."""
    out: List[Tuple[str, int]] = []
    pos = 0
    for raw in text.split("\n\n"):
        stripped = raw.strip()
        if stripped:
            out.append((stripped, pos + (len(raw) - len(raw.lstrip()))))
        pos += len(raw) + 2
    return out


def chunk_spans(text: str, size: int = 1000, overlap: int = 150) -> List[Chunk]:
    """Pack paragraphs up to ``size`` characters; hard-split a longer paragraph with ``overlap``. Same chunks as the reference, with offsets."""
    chunks: List[Chunk] = []
    buf, buf_start, buf_end = "", 0, 0
    for p, start in _paragraphs(text):
        end = start + len(p)
        if len(p) > size:
            if buf:
                chunks.append(Chunk(buf, buf_start, buf_end))
                buf = ""
            step = max(size - overlap, 1)
            i = 0
            while i < len(p):
                piece = p[i:i + size]
                chunks.append(Chunk(piece, start + i, start + i + len(piece)))
                i += step
            continue
        if len(buf) + len(p) + 2 <= size:
            if not buf:
                buf_start = start
            buf = (buf + "\n\n" + p).strip()
            buf_end = end
        else:
            if buf:
                chunks.append(Chunk(buf, buf_start, buf_end))
            buf, buf_start, buf_end = p, start, end
    if buf:
        chunks.append(Chunk(buf, buf_start, buf_end))
    return chunks


def chunk_text(text: str, size: int = 1000, overlap: int = 150) -> List[str]:
    """The chunk strings only (the reference function's contract)."""
    return [c.text for c in chunk_spans(text, size, overlap)]


def line_range(text: str, start: int, end: int) -> Tuple[int, int]:
    """1-based inclusive (first line, last line) of ``text[start:end]``."""
    first = text.count("\n", 0, start) + 1
    last = text.count("\n", 0, max(end - 1, start)) + 1
    return first, last
