"""Chunking: identical to redevops_rag.ingest.chunk_text (pinned when that file is available), with correct offsets and line ranges."""
from __future__ import annotations

import importlib.util
import os
import random
import sys
import uuid
from pathlib import Path

import pytest

from agentic_os.knowledge.chunk import chunk_spans, chunk_text, line_range

REFERENCE = Path(os.environ.get("REDEVOPS_RAG_REFERENCE_INGEST", "")) if os.environ.get("REDEVOPS_RAG_REFERENCE_INGEST") else Path("/nonexistent/redevops_rag/ingest.py")  # a checkout of the sibling repo's ingest.py; the equivalence test skips without it


def _reference(path=REFERENCE):
    # Load only the selected file and its relative imports. Importing the public
    # package instead would require the optional database dependencies and could
    # select a different installed build.
    name = "_rag_ingest_ref_" + uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(
        name, path, submodule_search_locations=[str(path.parent)]
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
        return mod.chunk_text
    finally:
        for key in list(sys.modules):
            if key == name or key.startswith(name + "."):
                sys.modules.pop(key, None)


def test_reference_resolves_siblings_from_the_selected_checkout(tmp_path):
    for label in ("first", "second"):
        folder = tmp_path / label
        folder.mkdir()
        (folder / "__init__.py").write_text("raise AssertionError", encoding="utf-8")
        (folder / "helper.py").write_text(f"label = {label!r}", encoding="utf-8")
        path = folder / "ingest.py"
        path.write_text("from .helper import label\ndef chunk_text(): return label", encoding="utf-8")
        assert _reference(path)() == label
        assert not any(key.startswith("_rag_ingest_ref_") for key in sys.modules)


def _samples():
    rnd = random.Random(7)
    words = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta"]
    out = ["", "   ", "one paragraph", "a\n\nb\n\n\n\nc", "x" * 2500, "  lead\n\n   \n\nmid\n\ntail  ", "p" * 1000 + "\n\n" + "q" * 998,
           "r" * 999 + "\n\n" + "s" * 3]
    for _ in range(60):
        paras = []
        for _ in range(rnd.randint(1, 12)):
            paras.append(" ".join(rnd.choice(words) for _ in range(rnd.randint(1, rnd.choice([5, 60, 400])))))
        out.append(rnd.choice(["\n\n", "\n\n\n", "\n\n \n\n"]).join(paras))
    return out


@pytest.mark.skipif(not REFERENCE.is_file(), reason="redevops-rag sibling repo not present")
@pytest.mark.parametrize("size,overlap", [(1000, 150), (200, 30), (50, 49), (10, 0)])
def test_equivalent_to_the_reference_chunker(size, overlap):
    ref = _reference()
    for text in _samples():
        assert chunk_text(text, size, overlap) == ref(text, size, overlap)


def test_chunk_spans_bound_the_source_of_every_chunk():
    for text in _samples():
        for c in chunk_spans(text, 300, 40):
            assert 0 <= c.start < c.end <= len(text)
            first, last = c.text.split("\n\n")[0], c.text.rsplit("\n\n", 1)[-1]
            assert text[c.start:].startswith(first)          # starts where its first paragraph (or hard-split piece) starts
            assert text[:c.end].endswith(last)               # and ends where its last one ends


def test_a_hard_split_piece_is_an_exact_slice():
    text = "word " * 600
    for c in chunk_spans(text.strip(), 1000, 150):
        assert text[c.start:c.end] == c.text


def test_line_ranges():
    text = "title\n\nfirst line\nsecond line\n\nlast"
    spans = chunk_spans(text, 24, 5)
    by_text = {c.text: c for c in spans}
    first = by_text["title"]
    assert line_range(text, first.start, first.end) == (1, 1)
    two = by_text["first line\nsecond line"]
    assert line_range(text, two.start, two.end) == (3, 4)
    last = by_text["last"]
    assert line_range(text, last.start, last.end) == (6, 6)
