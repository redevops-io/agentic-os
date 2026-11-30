"""The per-source full-text index: found with file, locator and passage; safe against hostile queries; bounded; dropped completely.
Every behaviour is asserted on BOTH engines (SQLite FTS5 and the pure-Python BM25 fallback)."""
from __future__ import annotations

import os
import sys

import pytest

from agentic_os.knowledge import fts_store
from agentic_os.knowledge.fts_store import FtsStore, StoreLimits, fts5_available, fts_factory, query_terms
from tests._knowledge_fixtures import make_pdf, write_docx

ENGINES = ["python-bm25"] + (["fts5"] if fts5_available() else [])


@pytest.fixture(params=ENGINES)
def engine(request):
    return request.param


def _store(tmp_path, engine, **kw):
    return FtsStore(str(tmp_path / "idx" / "s.sqlite"), engine=engine, **kw)


def _notes(tmp_path):
    d = tmp_path / "notes"
    (d / "sub dir").mkdir(parents=True, exist_ok=True)
    (d / "pricing-rules.md").write_text("# Pricing\n\nDiscounts need approval.\n\nThe quokka tariff is 40 dollars per seat.\nPaid monthly.\n\nEnd.\n", encoding="utf-8")
    (d / "sub dir" / "ünïcode notes.txt").write_text("Zanzibar shipping takes eleven days.\n", encoding="utf-8")
    (d / "table.csv").write_text("name,price\nwidget,10\ngadget,20\n", encoding="utf-8")
    return d


def test_engine_is_reported_and_forced_fallback_works(tmp_path):
    assert FtsStore(str(tmp_path / "a.sqlite"), engine="python-bm25").engine == "python-bm25"
    assert FtsStore(str(tmp_path / "b.sqlite")).engine == ("fts5" if fts5_available() else "python-bm25")
    with pytest.raises(ValueError):
        FtsStore(str(tmp_path / "c.sqlite"), engine="nope")


def test_unique_phrase_is_found_with_file_locator_and_passage(tmp_path, engine):
    d = _notes(tmp_path)
    s = _store(tmp_path, engine)
    rep = s.index(str(d))
    assert rep["files"] == 3 and rep["chunks"] >= 3 and rep["skipped"] == []
    (hit, *rest) = s.search("quokka tariff")
    assert hit["filename"] == "pricing-rules.md" and hit["path"] == "pricing-rules.md"
    assert "quokka tariff is 40 dollars" in hit["text"] and hit["page"] is None and hit["chunk_index"] >= 0
    assert 1 <= hit["line_start"] <= 5 <= 7 and hit["line_start"] <= hit["line_end"]
    assert isinstance(hit["score"], float) and (not rest or rest[0]["score"] <= hit["score"])
    sub = s.search("zanzibar")[0]
    assert (sub["filename"], sub["path"]) == ("ünïcode notes.txt", "sub dir/ünïcode notes.txt") and sub["line_start"] == 1
    assert s.search("ZANZIBAR shipping")[0]["path"].endswith("ünïcode notes.txt")          # case-folded
    assert s.search("zánzíbar")[0]["path"].endswith("ünïcode notes.txt")                    # diacritics are folded, like FTS5's unicode61
    assert s.search("nonexistentword") == []


def test_line_numbers_follow_the_source(tmp_path, engine):
    d = tmp_path / "n"
    d.mkdir()
    pad = " " + "w" * 299
    text = f"marker1{pad}\nsecond line of one{pad}\n\nmarker2{pad}\n\nmarker3{pad}\nline seven of three\n"
    (d / "a.md").write_text(text.replace("\n", "\r\n"), encoding="utf-8")        # CRLF on disk: the numbers are the same
    s = _store(tmp_path, engine)
    assert s.index(str(d / "a.md"))["chunks"] == 2             # a single file is accepted too
    first, last = s.search("marker1")[0], s.search("marker3")[0]
    assert (first["line_start"], first["line_end"]) == (1, 4) and "marker2" in first["text"]
    assert (last["line_start"], last["line_end"]) == (6, 7) and first["chunk_index"] == 0 and last["chunk_index"] == 1


def test_ranking_prefers_more_matching_terms(tmp_path, engine):
    d = tmp_path / "r"
    d.mkdir()
    (d / "one.txt").write_text("the refund policy is generous", encoding="utf-8")
    (d / "two.txt").write_text("refund refund refund refund", encoding="utf-8")
    (d / "both.txt").write_text("refund window policy details", encoding="utf-8")
    (d / "none.txt").write_text("completely unrelated shipping text", encoding="utf-8")
    s = _store(tmp_path, engine)
    s.index(str(d))
    hits = s.search("refund window policy")
    names = [h["filename"] for h in hits]
    assert names[0] == "both.txt" and "none.txt" not in names
    assert all(a["score"] >= b["score"] for a, b in zip(hits, hits[1:]))
    assert len(s.search("refund window policy", k=2)) == 2


@pytest.mark.parametrize("q", ['"unterminated', 'quokka AND (tariff', 'quokka OR', 'NEAR(quokka tariff, 2)', 'quo*', 'tariff NOT quokka', '(((', '"', "'", "quokka'; DROP TABLE chunks;--",
                               'col:quokka', '^quokka', 'quokka -tariff', '\\', 'a:b:c', '{quokka}', 'quokka""tariff', '\x00quokka', 'NEAR', 'AND', '*'])
def test_hostile_queries_do_not_raise_or_change_semantics(tmp_path, engine, q):
    s = _store(tmp_path, engine)
    s.index(str(_notes(tmp_path)))
    plain = {h["path"] for h in s.search("quokka tariff")}
    res = s.search(q)                                           # must not raise
    assert isinstance(res, list)
    assert {h["path"] for h in res} <= plain | {"table.csv", "sub dir/ünïcode notes.txt"}
    assert len(s.search("quokka tariff")) == len(plain)          # and the index is intact afterwards (no injection)


def test_operators_are_plain_words(tmp_path, engine):
    d = tmp_path / "o"
    d.mkdir()
    (d / "a.txt").write_text("alpha beta", encoding="utf-8")
    (d / "b.txt").write_text("alpha gamma", encoding="utf-8")
    s = _store(tmp_path, engine)
    s.index(str(d))
    assert {h["filename"] for h in s.search("alpha NOT beta")} == {"a.txt", "b.txt"}      # NOT is not an operator: it is dropped as a stopword
    assert {h["filename"] for h in s.search('alpha OR "gamma"')} == {"a.txt", "b.txt"}
    assert s.search("alph*") == []                                                         # no prefix expansion: `*` is punctuation


def test_empty_and_stopword_only_queries(tmp_path, engine):
    s = _store(tmp_path, engine)
    s.index(str(_notes(tmp_path)))
    for q in ("", "   ", "the and of to", "a I", "!!! ??? ...", None):
        assert s.search(q) == []
    assert s.search("quokka", k=0) == []
    assert query_terms("The Quokka, the TARIFF!! a") == ["quokka", "tariff"]


def test_exclusions_are_reported_and_never_indexed(tmp_path, engine):
    d = tmp_path / "x"
    for sub in (".git", "node_modules/pkg", "__pycache__", "keep"):
        (d / sub).mkdir(parents=True)
    secret = "supersecretvalue"
    for rel in (".env", ".env.production", "server.pem", "api.key", "id_rsa", "id_rsa.pub", "id_ed25519", ".DS_Store", "store.sqlite", "app.db",
                ".git/config", "node_modules/pkg/readme.md", "__pycache__/x.txt"):
        (d / rel).write_text(f"{secret} {rel}")
    (d / "keep" / "ok.md").write_text("ordinary text visible")
    (d / "keep" / ".env.md").write_text(f"{secret} still excluded")
    s = _store(tmp_path, engine)
    rep = s.index(str(d))
    assert rep["files"] == 1 and s.search(secret) == [] and s.search("ordinary visible")
    excluded = {i["file"] for i in rep["skipped"] if i["reason"] == "excluded"}
    assert {".env", ".env.production", "server.pem", "api.key", "id_rsa", "id_rsa.pub", "id_ed25519", ".DS_Store", "store.sqlite", "app.db",
            ".git/", "node_modules/", "__pycache__/", "keep/.env.md"} <= excluded
    assert rep["skipped_by_reason"]["excluded"] == len(excluded) and rep["skipped_total"] >= len(excluded)


def test_unsupported_unreadable_and_symlinks_are_reported(tmp_path, engine):
    d = tmp_path / "m"
    d.mkdir()
    (d / "pic.png").write_bytes(b"\x89PNG")
    (d / "bin.txt").write_bytes(b"a\x00b")
    (d / "old.doc").write_bytes(b"\xd0\xcf")
    (d / "real.md").write_text("findable words")
    if sys.platform != "win32":
        (d / "link.md").symlink_to(d / "real.md")
        (d / "linkdir").symlink_to(d)
    s = _store(tmp_path, engine)
    rep = s.index(str(d))
    reasons = {i["file"]: i["reason"] for i in rep["skipped"]}
    assert rep["files"] == 1 and reasons["pic.png"] == "unsupported_type" and reasons["bin.txt"] == "binary" and reasons["old.doc"] == "legacy_doc_unsupported"
    if sys.platform != "win32":
        assert reasons["link.md"] == "symlink" and reasons["linkdir/"] == "symlink"
    assert [h["path"] for h in s.search("findable")] == ["real.md"]


def test_limits_are_enforced_and_reported(tmp_path, engine):
    d = tmp_path / "l"
    d.mkdir()
    for i in range(6):
        (d / f"f{i}.txt").write_text(f"file number {i} content")
    s = _store(tmp_path, engine, limits=StoreLimits(max_files=4))
    rep = s.index(str(d))
    assert rep["files"] == 4 and rep["skipped_by_reason"] == {"limit_exceeded": 2}
    s2 = _store(tmp_path / "b", engine, limits=StoreLimits(max_total_chars=30))
    rep2 = s2.index(str(d))
    assert rep2["files"] == 1 and rep2["skipped_by_reason"]["limit_exceeded"] == 5
    t = [0.0]
    def clock():
        t[0] += 50.0
        return t[0]
    s3 = _store(tmp_path / "c", engine, limits=StoreLimits(budget_seconds=120.0), clock=clock)
    rep3 = s3.index(str(d))
    assert 0 < rep3["files"] < 6 and rep3["skipped_by_reason"]["limit_exceeded"] == 6 - rep3["files"]


def test_the_skipped_list_is_bounded_but_counted(tmp_path, engine, monkeypatch):
    monkeypatch.setattr(fts_store, "MAX_SKIPPED_LISTED", 3)
    d = tmp_path / "many"
    d.mkdir()
    for i in range(10):
        (d / f"x{i}.png").write_bytes(b"x")
    rep = _store(tmp_path, engine).index(str(d))
    assert len(rep["skipped"]) == 3 and rep["skipped_total"] == 10 and rep["skipped_by_reason"] == {"unsupported_type": 10}


def test_reindexing_replaces_the_content(tmp_path, engine):
    d = tmp_path / "re"
    d.mkdir()
    (d / "a.txt").write_text("firstversion")
    s = _store(tmp_path, engine)
    s.index(str(d))
    (d / "a.txt").write_text("secondversion")
    s.index(str(d))
    assert s.search("firstversion") == [] and len(s.search("secondversion")) == 1


def test_index_files_indexes_exactly_the_given_files(tmp_path, engine):
    d = _notes(tmp_path)
    s = _store(tmp_path, engine)
    rep = s.index_files(str(d), [str(d / "pricing-rules.md")])
    assert rep["files"] == 1 and s.search("zanzibar") == [] and s.search("quokka")[0]["path"] == "pricing-rules.md"
    rep = s.index_files(str(d), [str(tmp_path / "elsewhere.txt")])                 # outside the root: refused, not read
    assert rep["files"] == 0 and rep["skipped"][0]["reason"] == "excluded"


def test_pdf_and_docx_hits_carry_page_and_text(tmp_path, engine):
    pytest.importorskip("pypdf")
    d = tmp_path / "docs"
    d.mkdir()
    (d / "report.pdf").write_bytes(make_pdf(["first page intro", "second page has the narwhal clause"]))
    write_docx(d / "plan.docx", paragraphs=["intro", "the walrus provision applies"], table=[["k", "v"]])
    s = _store(tmp_path, engine)
    rep = s.index(str(d))
    assert rep["files"] == 2, rep
    pdf = s.search("narwhal")[0]
    assert (pdf["filename"], pdf["page"], pdf["line_start"]) == ("report.pdf", 2, None) and "narwhal clause" in pdf["text"]
    docx = s.search("walrus")[0]
    assert (docx["filename"], docx["page"], docx["line_start"]) == ("plan.docx", None, None) and "walrus provision" in docx["text"]


def test_bad_documents_are_skipped_not_fatal(tmp_path, engine):
    pytest.importorskip("pypdf")
    d = tmp_path / "bad"
    d.mkdir()
    (d / "broken.pdf").write_bytes(b"%PDF-1.4 garbage")
    (d / "broken.docx").write_bytes(b"PK nonsense")
    (d / "ok.txt").write_text("fine content")
    rep = _store(tmp_path, engine).index(str(d))
    assert rep["files"] == 1 and rep["skipped_by_reason"] == {"malformed": 2}


def test_drop_removes_every_file_and_disables_the_store(tmp_path, engine):
    s = _store(tmp_path, engine)
    s.index(str(_notes(tmp_path)))
    assert s.search("quokka")
    s.drop()
    assert os.listdir(tmp_path / "idx") == []
    with pytest.raises(PermissionError):
        s.search("quokka")
    with pytest.raises(PermissionError):
        s.index(str(_notes(tmp_path)))
    s.drop()                                                   # idempotent


def test_factory_and_concurrent_use(tmp_path):
    import threading
    s = fts_factory(str(tmp_path / "f.sqlite"))
    s.index(str(_notes(tmp_path)))
    errors = []

    def work():
        try:
            for _ in range(30):
                assert s.search("quokka tariff")
        except Exception as e:                                 # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=work) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []


def test_no_network_and_no_extension_loading(tmp_path, monkeypatch):
    import socket
    def boom(*a, **k):
        raise AssertionError("network used")
    monkeypatch.setattr(socket.socket, "connect", boom)
    s = FtsStore(str(tmp_path / "n.sqlite"))
    s.index(str(_notes(tmp_path)))
    assert s.search("quokka")
    src = open(fts_store.__file__, encoding="utf-8").read()
    assert "load_extension" not in src and "duckdb" not in src.lower().replace("duckdb fts", "")
