"""Refuse credentials in user context.

A context pack is exported, imported, shown in a window and, when the person authorizes an endpoint, sent to a model. It is the wrong place for a secret.
``find_secret`` returns a short, generic REASON when text looks like a credential (never the text), or ``None``. It errs towards refusing: a person
can always keep a real value in the credential store and write its NAME here.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Optional

_PATTERNS = (
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("API key", re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}")),
    ("JSON web token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("bearer token", re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{20,}", re.I)),
    ("password assignment", re.compile(r"\b(?:pass(?:word|wd|phrase)?|pwd|secret|api[_ -]?key|access[_ -]?token|auth[_ -]?token|client[_ -]?secret)\b\s*[:=]\s*\S{6,}", re.I)),
    ("credentials in a URL", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]{3,}@")),
)
_TOKENISH = re.compile(r"[A-Za-z0-9_+/=-]{32,}")


def _entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def _scan(text: str) -> Optional[str]:
    for reason, rx in _PATTERNS:
        if rx.search(text):
            return reason
    for m in _TOKENISH.finditer(text):
        tok = m.group(0)
        classes = sum(bool(re.search(p, tok)) for p in ("[a-z]", "[A-Z]", "[0-9]"))
        if classes >= 2 and _entropy(tok) >= 4.0 and "/" not in tok[:1]:
            return "long random-looking token"
    return None


def find_secret(value: Any, _depth: int = 0) -> Optional[str]:
    if _depth > 6:
        return None
    if isinstance(value, str):
        return _scan(value)
    if isinstance(value, dict):
        for k, v in value.items():
            r = find_secret(k, _depth + 1) or find_secret(v, _depth + 1)
            if r:
                return r
    elif isinstance(value, (list, tuple)):
        for v in value:
            r = find_secret(v, _depth + 1)
            if r:
                return r
    return None
