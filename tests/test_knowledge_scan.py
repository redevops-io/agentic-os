"""Reading every unit of a registered source (FtsStore.units, RagIndexer.scan_units, search.scan_as_person): exact lines, the same lease and revocation checks as retrieval, and a stop in the middle."""
from __future__ import annotations

import os
import tempfile

import pytest

from agentic_os.desktop_sources import SourceRevoked, acting_as
from agentic_os.knowledge import search
from agentic_os.knowledge.fts_store import FtsStore
from agentic_os.knowledge.units import split_units
from agentic_os.sources_rag import RagIndexer


@pytest.fixture(params=["fts5", "python-bm25"])
def store(tmp_path, request):
    s = FtsStore(str(tmp_path / "i.sqlite"), engine=request.param)
    d = tmp_path / "d"
    d.mkdir()
    (d / "a.txt").write_text("TITLE\n\n1.1 First. One.\n\n\n\n1.2 Second. Two.\n", encoding="utf-8")
    (d / "b.md").write_text("one\n2. Alpha.\n3. Beta.\nwrapped\nline\n", encoding="utf-8")
    (d / "c.csv").write_text("id,v\n1,2\n", encoding="utf-8")
    s.index(str(d))
    yield s
    s.close()


def test_units_are_paragraphs_with_their_exact_lines_and_clauses_one_per_physical_line(store):
    rows = store.units(0, 100)
    by = {}
    for r in rows:
        by.setdefault(r["path"], []).append((r["idx"], r["line_start"], r["line_end"], r["text"]))
    assert by["a.txt"] == [(0, 1, 1, "TITLE"), (1, 3, 3, "1.1 First. One."), (2, 7, 7, "1.2 Second. Two.")]            # blank lines are not counted away: line 7 is line 7 of the file
    assert by["b.md"] == [(0, 1, 1, "one"), (1, 2, 2, "2. Alpha."), (2, 3, 5, "3. Beta.\nwrapped\nline")]              # a clause per line; a wrapped clause stays whole
    assert by["c.csv"] == [(0, 1, 1, "id,v"), (1, 2, 2, "1,2")]                                                        # a table is read a row at a time: every document that is taken is read


def test_units_come_in_batches_in_file_order_and_nothing_twice(store):
    got, after = [], 0
    while True:
        rows = store.units(after, 2)
        if not rows:
            break
        got += rows
        after = rows[-1]["id"]
    assert [r["id"] for r in got] == sorted({r["id"] for r in got}) and len(got) == len(store.units(0, 100))


def test_a_dropped_store_reads_nothing(store):
    store.drop()
    with pytest.raises(PermissionError):
        store.units(0, 10)


class Lease:
    def __init__(self, owner):
        self.owner = owner

    def check(self):
        self.owner.checks += 1
        if self.owner.revoke_at is not None and self.owner.checks >= self.owner.revoke_at:
            raise SourceRevoked()


class Fake:
    """An indexer around a real store whose registration ends after ``revoke_at`` asks."""

    def __init__(self, store, revoke_at=None):
        self.checks, self.revoke_at = 0, revoke_at
        self.ix = RagIndexer(db_dir=os.path.dirname(store.db_path), rag_factory=lambda p: store)
        self.ix.authorize = self.authorize

    def authorize(self, project, source):
        self.checks += 1
        if self.revoke_at is not None and self.checks >= self.revoke_at:
            raise SourceRevoked()
        return Lease(self)


def test_a_scan_asks_the_registration_before_between_batches_and_after(store):
    f = Fake(store)
    got = f.ix.scan_units("p", "s", batch=2)
    assert got["complete"] is True and len(got["units"]) == len(store.units(0, 100))
    assert f.checks >= 1 + 3 + 1                                              # before, after each of the batches that held rows, and after the last


@pytest.mark.parametrize("revoke_at", [1, 2, 3, 4, 5])
def test_a_registration_that_ends_at_any_point_of_a_scan_returns_nothing(store, revoke_at):
    f = Fake(store, revoke_at=revoke_at)
    with pytest.raises(SourceRevoked):
        f.ix.scan_units("p", "s", batch=2)


def test_a_scan_over_its_cap_says_it_is_incomplete(store):
    got = Fake(store).ix.scan_units("p", "s", max_units=3, batch=2)
    assert got["complete"] is False and len(got["units"]) == 3
    exact = Fake(store).ix.scan_units("p", "s", max_units=len(store.units(0, 100)), batch=2)
    assert exact["complete"] is True


def test_a_store_without_units_cannot_be_scanned_and_says_so():
    class NoUnits:
        def index(self, path): return {}
        def search(self, q, k=8): return []

    ix = RagIndexer(db_dir=tempfile.gettempdir(), rag_factory=lambda p: NoUnits())
    assert ix.scan_units("p", "s") is None


class Authority:
    def __init__(self, indexer, projections):
        self.indexer, self._p = indexer, projections

    def live_projections_for(self, session, project_id):
        return list(self._p)


def test_scan_as_person_reads_only_the_live_registrations_as_the_requests_session_and_marks_a_revocation(store):
    from agentic_os.desktop_sources import current_session
    sess = object()
    token = current_session.set(sess)
    try:
        ok = Authority(Fake(store).ix, [{"source_id": "s1", "name": "docs"}])
        scan = search.scan_as_person(ok, "p")
        assert scan.available and scan.complete and not scan.revoked and {u.source_id for u in scan.units} == {"s1"} and scan.units[0].doc == f"s1\x00{scan.units[0].path}"
        gone = Authority(Fake(store, revoke_at=2).ix, [{"source_id": "s1", "name": "docs"}])
        scan = search.scan_as_person(gone, "p")
        assert scan.revoked and not scan.complete and scan.units == ()
        none = Authority(Fake(store).ix, [])
        assert search.scan_as_person(none, "p").available is False
    finally:
        current_session.reset(token)
    assert search.scan_as_person(Authority(Fake(store).ix, [{"source_id": "s1"}]), "p").available is False               # no session: nothing is read


def test_units_split_like_the_offered_lines_where_the_layout_is_ordinary():
    assert [u.text for u in split_units("a\n\nb\nc\n\n\nd")] == ["a", "b\nc", "d"]
    assert [(u.first, u.last) for u in split_units("a\n\nb\nc\n\n\nd")] == [(1, 1), (3, 4), (7, 7)]
    assert [u.text for u in split_units("1. x\n2. y\n(a) z")] == ["1. x", "2. y", "(a) z"]
    assert split_units("") == [] and split_units("\n\n \n") == []


def test_a_document_that_was_meant_to_be_read_and_was_not_is_reported_to_a_scan(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "good.md").write_text("words", encoding="utf-8")
    (d / "bad.doc").write_bytes(b"\xd0\xcf\x11\xe0")
    (d / "bin.txt").write_bytes(b"a\x00b")
    (d / "pic.png").write_bytes(b"\x89PNG")
    (d / ".env").write_text("K=1", encoding="utf-8")
    s = FtsStore(str(tmp_path / "i.sqlite"))
    s.index(str(d))
    assert sorted(p for p, _r in s.unread()) == ["bad.doc", "bin.txt"]               # a picture and a secrets file are left out by rule, not "not read"
    assert RagIndexer(db_dir=str(tmp_path), rag_factory=lambda p: s).scan_units("p", "s")["unread"] == 2
    s.close()
