"""RagIndexer over the local store: real counts and skip reasons in the source's stats, citations on retrieved evidence, and the revocation contract."""
from __future__ import annotations

import json
import os

import pytest

from agentic_os.knowledge.fts_store import fts_factory
from agentic_os.knowledge.local_indexer import LocalKnowledgeIndexer
from agentic_os.sources import (ConfirmedSourceIntent, EvidenceRef, IndexReport, LocalFilesConnector, ProposedSource, SourceConnectorRegistry,
                                SourceKind)
from agentic_os.sources_rag import RagIndexer
from tests._knowledge_fixtures import write_docx


def _folder(tmp_path):
    d = tmp_path / "docs"
    d.mkdir(exist_ok=True)
    (d / "pricing-rules.md").write_text("# Pricing\n\nthe quokka tariff is 40 dollars\n", encoding="utf-8")
    (d / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    write_docx(d / "plan.docx", paragraphs=["walrus provision"])
    (d / "notes.txt").write_bytes(b"bad\x00binary")
    (d / "pic.png").write_bytes(b"\x89PNG")
    (d / "locked.doc").write_bytes(b"\xd0\xcf\x11\xe0")
    return d


def _connect(tmp_path, indexer):
    reg = SourceConnectorRegistry().register(LocalFilesConnector(indexer=indexer, clock=lambda: "2026-11-30T00:00:00Z"))
    spec = ProposedSource(kind=SourceKind.FILES, location=str(_folder(tmp_path)))
    (cs,) = reg.connect(ConfirmedSourceIntent(project_id="p", sources=(spec,)))
    return cs


def test_stats_reflect_what_was_really_indexed_and_skipped(tmp_path):
    idx = RagIndexer(db_dir=str(tmp_path / "idx"), rag_factory=fts_factory, db_suffix=".sqlite")
    cs = _connect(tmp_path, idx)
    st = cs.stats
    # eligible by type: md, csv, docx, txt, doc (png is not an eligible type). Indexed: md, csv, docx. Not: the NUL file and the legacy .doc.
    assert (st["indexed"], st["discovered"]) == (3, 6)
    assert st["index_skipped"] == {"binary": 1, "legacy_doc_unsupported": 1}
    assert st["skipped"] == 1 + 2 and st["chunks"] >= 3
    json.dumps(st)


def test_index_keeps_returning_the_chunk_count(tmp_path):
    idx = RagIndexer(db_dir=str(tmp_path / "idx"), rag_factory=fts_factory, db_suffix=".sqlite")
    d = _folder(tmp_path)
    n = idx.index("p", "s", [str(d / "pricing-rules.md"), str(d / "data.csv")])
    assert n >= 2 and idx.index_report("p", "s", [str(d / "data.csv")]) == IndexReport(files=1, chunks=1, skipped=0, skipped_reasons={})
    assert idx.index("p", "s", []) == 0


def test_the_grant_decides_what_is_indexed_not_the_folder(tmp_path):
    idx = RagIndexer(db_dir=str(tmp_path / "idx"), rag_factory=fts_factory, db_suffix=".sqlite")
    d = _folder(tmp_path)
    idx.index("p", "s", [str(d / "pricing-rules.md")])               # the csv/docx in the same folder are not part of the grant
    assert idx.retrieve("p", "s", "quokka").refs
    assert idx.retrieve("p", "s", "walrus").refs == ()


def test_retrieve_returns_citations_and_keeps_the_old_fields(tmp_path):
    idx = RagIndexer(db_dir=str(tmp_path / "idx"), rag_factory=fts_factory, db_suffix=".sqlite")
    d = _folder(tmp_path)
    idx.index("p", "docs", [str(d / "pricing-rules.md"), str(d / "plan.docx")])
    ev = idx.retrieve("p", "docs", "quokka tariff")
    (ref,) = ev.refs
    assert isinstance(ref, EvidenceRef) and ref.kind == "chunk" and ref.source_id == "docs"
    assert ref.ref == "rag:docs:pricing-rules.md#0" and "quokka tariff" in ref.summary
    assert ref.locator == "pricing-rules.md:1-3" and "the quokka tariff is 40 dollars" in ref.passage
    d1 = ref.to_dict()
    assert d1["locator"] == ref.locator and d1["passage"] == ref.passage and d1["summary"] == ref.summary
    docx = idx.retrieve("p", "docs", "walrus").refs[0]
    assert docx.locator == "plan.docx"
    assert EvidenceRef("s", "r", "chunk").to_dict() == {"source_id": "s", "ref": "r", "kind": "chunk", "summary": ""}      # old shape when no citation


def test_locator_formats_and_the_passage_is_bounded():
    from agentic_os.sources_rag import _locator
    assert _locator({"path": "a/b.pdf", "filename": "b.pdf", "page": 2}) == "a/b.pdf p.2"
    assert _locator({"path": "n.md", "line_start": 4, "line_end": 4}) == "n.md:4"
    assert _locator({"filename": "x.md"}) == "x.md" and _locator({}) == ""

    class Big:
        def __init__(self, p): pass
        def index(self, path): return {"files": 1, "chunks": 1}
        def search(self, q, k=8): return [{"filename": "f.txt", "path": "f.txt", "text": "z" * 5000, "line_start": 1, "line_end": 9}]
    ev = RagIndexer(db_dir="x", rag_factory=Big).retrieve("p", "s", "q")
    assert len(ev.refs[0].passage) == 1200 and ev.refs[0].locator == "f.txt:1-9"


def test_drop_deletes_the_database_files(tmp_path):
    idx = RagIndexer(db_dir=str(tmp_path / "idx"), rag_factory=fts_factory, db_suffix=".sqlite")
    idx.index("p", "s", [str(_folder(tmp_path) / "data.csv")])
    assert os.listdir(tmp_path / "idx")
    idx.drop("p", "s")
    assert os.listdir(tmp_path / "idx") == []
    with pytest.raises(PermissionError):
        idx.retrieve("p", "s", "x")


def test_the_local_indexer_makes_a_private_directory_lazily_and_removes_it(tmp_path):
    idx = LocalKnowledgeIndexer()
    assert idx.directory is None
    idx.drop("p", "never-indexed")                                 # does not create a directory to empty it
    assert idx.directory is None
    idx.index("p", "s", [str(_folder(tmp_path) / "data.csv")])
    d = idx.directory
    assert d and os.path.isdir(d) and (os.stat(d).st_mode & 0o077 == 0 or os.name == "nt")
    assert sorted(os.listdir(d)) == ["p_s.sqlite", "p_s.sqlite.facts"]        # the passages, and the source's contract facts beside them
    idx.close()
    assert not os.path.exists(d) and idx.directory is None
    idx.index("p", "s", [str(_folder(tmp_path) / "data.csv")])     # usable again, in a new directory
    assert idx.directory != d
    idx.close()
