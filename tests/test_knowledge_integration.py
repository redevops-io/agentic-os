"""End to end on the desktop sidecar in miniature (tests/_desktop_world.py): a registered folder with a .md, .txt, .csv, .pdf and .docx is
indexed for real, retrieved with citations, and everything is gone (rows AND database files) at Remove, sign-out and shutdown."""
from __future__ import annotations

import os

import pytest

from agentic_os.desktop_sources import SourceRevoked, acting_as
from agentic_os.sources_rag import RagIndexer
from tests._desktop_world import HOST, PROJECT, DesktopWorld
from tests._knowledge_fixtures import make_pdf, write_docx

import pypdf as pypdf  # noqa: E402  (a REQUIRED test dependency: absent means a failure, never a skip)
PHRASES = {"md": "quokka tariff", "txt": "narwhal harbour", "csv": "walrus invoice", "pdf": "pelican manifest", "docx": "otter covenant"}


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch)


def _folder(w):
    d = w.folder("knowledge", {
        "pricing-rules.md": "# Pricing\n\nDiscounts need approval.\n\nThe quokka tariff is 40 dollars per seat.\n",
        "notes.txt": "plain notes\nthe narwhal harbour opens at dawn\n",
        "sales.csv": "id,item\n1,walrus invoice\n2,other\n",
        "ignore.png": b"\x89PNG",
    })
    (d / "report.pdf").write_bytes(make_pdf(["cover page", "page two: the pelican manifest is signed"]))
    write_docx(d / "plan.docx", paragraphs=["Heading", "the otter covenant applies"])
    return d


def _session(w, client=None):
    token = (client or w.client).headers["X-Agentic-Session"]
    s = w.cap.find_session([token], host=HOST)
    assert s is not None
    return s


def _files(root):
    return [os.path.join(dp, n) for dp, _d, ns in os.walk(root) for n in ns]


def _indexes(root):
    """The passage databases (one per source); each has its contract facts beside it in ``<db>.facts`` (agentic_os/knowledge/facts.py)."""
    dbs = [os.path.join(root, n) for n in os.listdir(root) if n.endswith(".sqlite")]
    assert all(os.path.isdir(db + ".facts") for db in dbs), os.listdir(root)
    return dbs


def _register(w):
    r = w.register(_folder(w))
    assert r.status_code == 200, r.text
    return r.json()[0]


def test_default_indexer_is_the_real_local_one(w):
    assert isinstance(w.authority.indexer, RagIndexer)
    assert w.authority.indexer.authorize == w.authority.authorize_current


def test_stats_are_real_and_every_format_is_retrieved_with_a_citation(w):
    src = _register(w)
    st = src["stats"]
    assert st["indexed"] == 5 and st["chunks"] >= 5 and st["discovered"] == 6 and st["skipped"] == 1 and st["index_skipped"] == {}
    sid, idx = src["source_id"], w.authority.indexer
    with acting_as(_session(w)):
        got = {kind: idx.retrieve(PROJECT, sid, phrase, k=3) for kind, phrase in PHRASES.items()}
    expect = {"md": "pricing-rules.md:1-5", "txt": "notes.txt:1-2", "csv": "sales.csv:1-3", "pdf": "report.pdf p.2", "docx": "plan.docx"}
    for kind, ev in got.items():
        ref = ev.refs[0]
        assert ref.kind == "chunk" and ref.source_id == sid and ref.ref.startswith(f"rag:{sid}:") and ref.summary
        assert ref.locator == expect[kind], (kind, ref)
        assert PHRASES[kind] in ref.passage, (kind, ref.passage)
    # the listing the person sees carries the same real numbers
    mine = [s for s in w.listing() if s["source_id"] == sid][0]
    assert mine["stats"]["indexed"] == 5


def test_unreadable_files_are_reported_not_hidden(w):
    d = w.folder("mixed", {"good.md": "findable gazelle text", "bad.pdf": b"not a pdf at all", "bin.txt": b"a\x00b", "old.doc": b"\xd0\xcf\x11\xe0"})
    src = w.register(d).json()[0]
    st = src["stats"]
    assert st["indexed"] == 1 and st["index_skipped"] == {"malformed": 1, "binary": 1, "legacy_doc_unsupported": 1} and st["skipped"] == 3


@pytest.mark.parametrize("how", ["remove", "signout", "shutdown"])
def test_after_revocation_retrieval_raises_and_the_database_files_are_gone(w, how):
    src = _register(w)
    sid, idx = src["source_id"], w.authority.indexer
    sess = _session(w)
    directory = idx.directory
    assert directory and len(_indexes(directory)) == 1
    with acting_as(sess):
        assert idx.retrieve(PROJECT, sid, "quokka").refs
    if how == "remove":
        assert w.remove(sid).status_code == 200
    elif how == "signout":
        assert w.signout().status_code in (200, 204)
    else:
        w.authority.close()
    with acting_as(sess):
        with pytest.raises(SourceRevoked):
            idx.retrieve(PROJECT, sid, "quokka")
    assert _files(directory) == [] if os.path.isdir(directory) else True
    if how == "shutdown":
        assert idx.directory is None and not os.path.exists(directory)         # the private directory itself goes at shutdown


def test_a_second_session_cannot_retrieve(w):
    src = _register(w)
    sid, idx = src["source_id"], w.authority.indexer
    other, _csrf = w.session()
    with acting_as(_session(w, other)):
        with pytest.raises(SourceRevoked):
            idx.retrieve(PROJECT, sid, "quokka")
    with pytest.raises(SourceRevoked):                                         # and a request-less caller (no session at all)
        idx.retrieve(PROJECT, sid, "quokka")
    with acting_as(_session(w)):
        assert idx.retrieve(PROJECT, sid, "quokka").refs                       # the owner still can


def test_removing_one_source_leaves_the_other_indexed(w):
    a = _register(w)
    d2 = w.folder("second", {"b.md": "a second source about a zebra"})
    b = w.register(d2).json()[0]
    idx = w.authority.indexer
    assert len(_indexes(idx.directory)) == 2
    w.remove(a["source_id"])
    assert len(_indexes(idx.directory)) == 1 and len([n for n in os.listdir(idx.directory) if n.endswith(".facts")]) == 1
    with acting_as(_session(w)):
        assert idx.retrieve(PROJECT, b["source_id"], "zebra").refs
