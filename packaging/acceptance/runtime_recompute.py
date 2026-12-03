"""Recompute the app's amendment decision for a gate, from a case's own documents and question (stdlib only).

The product's pure modules (agentic_os/knowledge: recompute, closure_decision, amendments, units, fts_store and what they import with relative imports) are loaded FROM SOURCE under a private package name,
so nothing of the application's package, its configuration or its third-party dependencies is imported. This is the product's own logic run again, not a second implementation: it shows that a case the
report says was withheld (or had lines added) is what that code decides on those inputs, not that the code is right. Used by functional_gate.py and gate_retention.py.
"""
from __future__ import annotations

import base64
import importlib
import os
import sys
import types
from pathlib import Path

PACKAGE = "aos_knowledge_for_gate"
KNOWLEDGE = Path(__file__).resolve().parents[2] / "agentic_os" / "knowledge"
REASONS = ("dependency_scan_interrupted", "dependency_incomplete", "dependency_conflict", "dependency_unresolved")      # closure_decision.REASONS (pinned by a test)


def _module(name: str):
    if PACKAGE not in sys.modules:
        pkg = types.ModuleType(PACKAGE)
        pkg.__path__ = [str(KNOWLEDGE)]
        sys.modules[PACKAGE] = pkg
    return importlib.import_module(f"{PACKAGE}.{name}")


def folder_files(folder: str) -> dict:
    """{relative path with '/': bytes} of a case's document folder."""
    out = {}
    for dirpath, _dirs, names in os.walk(folder):
        for n in names:
            full = os.path.join(dirpath, n)
            out[os.path.relpath(full, folder).replace(os.sep, "/")] = Path(full).read_bytes()
    return out


def inputs_record(question: str, files: dict) -> dict:
    """What is saved with a case so that its decision can be made again later."""
    return {"question": question, "files": {k: base64.b64encode(v).decode("ascii") for k, v in sorted(files.items())}}


def decide(inputs: dict):
    """The runtime's decision on saved inputs (``inputs_record``)."""
    files = {k: base64.b64decode(v) for k, v in inputs["files"].items()}
    return _module("recompute").decide_folder(inputs["question"], files)


def squash(text: str) -> str:
    return " ".join((text or "").split()).casefold()


MIN_TRIGGER_CHARS = 40       # a shorter unit (a bare heading) can appear inside other text by name: it is required when connected, but does not by itself require others


def completeness_problem(reply: dict, d) -> str:
    """Why the quotations are not complete ("" when they are): every unit the runtime's logic connects to a unit that is quoted whole must be quoted whole as well."""
    shown = [" ".join(str(c.get("passage") or "").split()) for c in reply.get("citations") or [] if isinstance(c, dict)]
    if d.status != "ok" or not shown:
        return ""

    def text(ref) -> str:
        return " ".join(d.units[ref].text.split())

    def quoted(ref) -> bool:
        return any(text(ref) in p for p in shown)
    for ref, near in _module("amendments").neighbours(d.edges).items():
        if len(text(ref)) >= MIN_TRIGGER_CHARS and quoted(ref):
            for other in near:
                if not quoted(other):
                    return f"a line connected to a quoted line is not quoted (from {d.units[ref].path} to {d.units[other].path})"
    return ""


def edge_problems(reply: dict, inputs: dict, offered: dict, files: dict) -> list:
    """Why the edges a reply claims for its added lines are not edges the runtime's own logic makes from these documents: each must be, by rule and by the text and file of both lines, one of the recomputed
    verified edges (uniqueness over the whole folder included, which the text of the offer alone cannot show). ``offered``: identifier -> the line's text; ``files``: identifier -> its file."""
    claimed = [e for c in reply.get("dependency_added") or [] if isinstance(c, dict) for e in c.get("edges") or [] if isinstance(e, dict)]
    if not claimed:
        return []
    try:
        d = decide(inputs)
    except Exception as e:  # noqa: BLE001
        return [f"the decision could not be recomputed from the saved inputs ({type(e).__name__})"]
    if d.status != "ok":
        return [f"recomputed from the saved inputs, the app should have quoted nothing ({d.reason})"]
    have = {}
    for e in d.edges:
        a, t = d.units[e.amender], d.units[e.target]
        have.setdefault((e.rule, a.path, t.path), []).append((squash(a.text), squash(t.text)))
    bad = []
    for e in claimed:
        a, t = e.get("amender"), e.get("target")
        pairs = have.get((e.get("rule"), files.get(a), files.get(t)), [])
        at, tt = squash(offered.get(a, "")), squash(offered.get(t, ""))
        if not at or not tt or not any((x in at or at in x) and (y in tt or tt in y) for x, y in pairs):
            bad.append(f"{a}->{t} ({e.get('rule')})")
    out = [f"edges that the runtime's logic does not make from these documents: {bad[:3]}"] if bad else []
    short = completeness_problem(reply, d)
    return out + [short] if short else out


def withheld_problem(reply: dict, claimed_reason: str, inputs) -> str:
    """Why a case recorded as withheld before the model was asked is not shown to be a runtime abstention ("" when it is)."""
    w = reply.get("dependency_withheld") if isinstance(reply, dict) else None
    if not isinstance(w, dict) or w.get("reason") != claimed_reason or claimed_reason not in REASONS:
        return "the saved reply does not say it was withheld for that reason"
    if reply.get("citations") or reply.get("model_selected") or "quoted nothing" not in (reply.get("text") or ""):
        return "the saved reply quotes something, claims a choice, or does not say that nothing is quoted"
    if not isinstance(inputs, dict) or not isinstance(inputs.get("files"), dict) or not inputs.get("question"):
        return "the case's inputs were not saved"
    try:
        d = decide(inputs)
    except Exception as e:  # noqa: BLE001
        return f"the decision could not be recomputed from the saved inputs ({type(e).__name__})"
    if d.status != "withhold" or d.reason != claimed_reason:
        return f"recomputed from the saved inputs the decision is {d.reason or 'to answer'}, not {claimed_reason}"
    return ""
