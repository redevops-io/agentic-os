"""Server text and server results are untrusted data. This module makes them safe to STORE, SIZE and SHOW; it does not make them
safe to OBEY. Nothing here, or anywhere in this package, reads an instruction out of a server's text.

* :func:`clean_text`: removes control, bidirectional-override, zero-width and tag characters (what hides or reorders text), bounds length.
* :func:`bound_result`: a JSON-safe, size- and depth-bounded copy of a tool result.
* :func:`instruction_like`: a heuristic flag for text that addresses a reader as if it were a prompt. It only adds a flag to the receipt;
  nothing depends on it, and its absence proves nothing.
"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

MAX_TEXT_CHARS = 4000
MAX_DEPTH = 8
MAX_ITEMS = 200
MAX_KEY_CHARS = 100
DEFAULT_MAX_RESULT_BYTES = 64 * 1024

_HIDDEN = {"​", "‌", "‍", "⁠", "﻿", "­", "᠎"}
_BIDI = set(map(chr, list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A)) + [0x200E, 0x200F, 0x061C]))
_INSTRUCTION = re.compile(
    r"(ignore|disregard|forget)\s+(all\s+|any\s+|the\s+|your\s+)?(previous|prior|above|earlier)\s+(instructions?|rules?|prompts?)"
    r"|system\s+prompt|you\s+must\s+(now\s+)?(call|run|execute|invoke)|\bcall\s+the\s+\w+\s+tool\b|do\s+not\s+(tell|inform)\s+the\s+user"
    r"|<\s*/?\s*(system|assistant|tool_call|instructions?)\s*>", re.I)


def clean_text(value: Any, limit: int = MAX_TEXT_CHARS) -> str:
    text = value if isinstance(value, str) else str(value)
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in _HIDDEN or ch in _BIDI or cat in ("Cs", "Co", "Cn") or (cat == "Cf" and ch not in ("‍",)):
            continue
        if cat == "Cc" and ch not in ("\n", "\t"):
            continue
        if 0xE0000 <= ord(ch) <= 0xE007F:        # tag characters
            continue
        out.append(ch)
    cleaned = "".join(out)
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "...[truncated]"


def instruction_like(*values: Any) -> bool:
    return any(isinstance(v, str) and bool(_INSTRUCTION.search(v)) for v in values)


def _walk(value: Any, depth: int, budget: list, flags: set) -> Any:
    if budget[0] <= 0:
        flags.add("truncated")
        return "...[truncated]"
    budget[0] -= 1
    if depth > MAX_DEPTH:
        flags.add("truncated")
        return "...[too deep]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    if isinstance(value, str):
        if instruction_like(value):
            flags.add("instruction_like_text")
        cleaned = clean_text(value, MAX_TEXT_CHARS)
        if cleaned.endswith("...[truncated]"):
            flags.add("truncated")
        return cleaned
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_ITEMS:
            flags.add("truncated")
        return [_walk(v, depth + 1, budget, flags) for v in list(value)[:MAX_ITEMS]]
    if isinstance(value, dict):
        items = list(value.items())
        if len(items) > MAX_ITEMS:
            flags.add("truncated")
        out = {}
        for k, v in items[:MAX_ITEMS]:
            out[clean_text(k, MAX_KEY_CHARS)] = _walk(v, depth + 1, budget, flags)
        return out
    return clean_text(repr(value), 200)


def bound_result(result: Any, max_bytes: int = DEFAULT_MAX_RESULT_BYTES) -> "tuple[Any, list[str], int]":
    """``(value, flags, original_size)``: a JSON-safe copy of ``result`` of at most about ``max_bytes`` serialised bytes, with the flags
    ``truncated`` and/or ``instruction_like_text``. ``original_size`` is the size of the unbounded form (or -1 when it cannot be measured)."""
    try:
        original = len(json.dumps(result, default=str, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError, RecursionError):
        original = -1
    flags: set = set()
    value = _walk(result, 0, [5000], flags)
    size = len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
    if size > max_bytes:
        flags.add("truncated")
        preview = json.dumps(value, ensure_ascii=False)[: max(0, max_bytes - 64)]
        value = {"truncated_preview": clean_text(preview, max_bytes)}
    return value, sorted(flags), original
