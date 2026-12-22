"""Scanned pages inside a PDF: never silently dropped; read by the optional document worker when it is set up (scan_pages.py)."""
from __future__ import annotations

import json
import os
import socket
import sys
import types
from dataclasses import dataclass

import pytest

from agentic_os.knowledge import extract_worker, facts, isolated, scan_pages
from agentic_os.knowledge.extract import extract_text
from agentic_os.knowledge.fts_store import FtsStore
from tests._knowledge_fixtures import make_pdf

pytest.importorskip("pypdf")


@dataclass
class _Conv:
    status: str
    text: str = ""
    parser: str = ""


class _FakeWorker:
    """Context Runtime's ``Worker`` as the extractor uses it: one PDF in, a Conversion out. Records what it was sent."""
    sent: list = []
    replies: list = []

    def __init__(self, path, model="500m", timeout=60.0):
        self.path, self.model, self.timeout = path, model, timeout

    def convert(self, pdf: bytes) -> _Conv:
        import io

        import pypdf
        _FakeWorker.sent.append(len(pypdf.PdfReader(io.BytesIO(pdf)).pages))
        return _FakeWorker.replies.pop(0) if _FakeWorker.replies else _Conv("ok", "| Fee | 47,200 |\n$E = mc^2$", "docling/2.x granite-docling-500m")


@pytest.fixture
def worker(monkeypatch):
    mod = types.ModuleType("context_runtime.ingest.docling")
    mod.Worker = _FakeWorker
    monkeypatch.setitem(sys.modules, "context_runtime.ingest.docling", mod)
    _FakeWorker.sent, _FakeWorker.replies = [], []
    return scan_pages.ScanWorker("/run/user/1/docling.sock", "500m", 30.0, 20)


def _pdf(tmp_path, pages, name="mixed.pdf"):
    p = tmp_path / name
    p.write_bytes(make_pdf(pages))
    return str(p)


def test_a_scanned_page_inside_a_readable_pdf_is_reported_not_dropped(tmp_path):
    r = extract_text(_pdf(tmp_path, ["Master Services Agreement", None, "Signed"]))
    assert r.ok and r.unread_pages == [2] and r.scanned_pages == []
    assert [p for _o, p in r.locator] == [1, 3]                  # the pages read keep their own numbers
    assert r.scan_status == ""                                   # no worker was asked


def test_a_fully_scanned_pdf_is_still_no_text_layer_and_names_its_pages(tmp_path):
    r = extract_text(_pdf(tmp_path, [None, None]))
    assert r.reason == "no_text_layer" and r.unread_pages == [1, 2]


def test_the_worker_reads_each_scanned_page_on_its_own_and_the_citation_keeps_the_original_page(tmp_path, worker):
    r = extract_text(_pdf(tmp_path, ["Master Services Agreement", None, "Signed", None]), scan=worker)
    assert r.ok and r.unread_pages == [] and r.scanned_pages == [2, 4]
    assert _FakeWorker.sent == [1, 1]                            # one page per request, never the whole document
    pages = dict((p, o) for o, p in r.locator)
    assert sorted(pages) == [1, 2, 3, 4]
    start, end = pages[2], pages[3]
    assert "47,200" in r.text[start:end] and "mc^2" in r.text[start:end]   # the table and formula are at page 2
    assert r.scan_parser.startswith("docling/") and r.scan_status == "ok"


def test_a_fully_scanned_pdf_is_read_by_the_worker(tmp_path, worker):
    r = extract_text(_pdf(tmp_path, [None]), scan=worker)
    assert r.ok and r.scanned_pages == [1] and r.locator == [[0, 1]]


def test_the_worker_unavailable_leaves_the_pages_unread_and_stops_asking(tmp_path, worker):
    _FakeWorker.replies = [_Conv("unavailable")]
    r = extract_text(_pdf(tmp_path, ["Agreement", None, None, None]), scan=worker)
    assert r.ok and r.unread_pages == [2, 3, 4] and r.scanned_pages == []
    assert r.scan_status == "unavailable" and _FakeWorker.sent == [1]   # gone: not asked again for every page


def test_a_page_the_worker_refuses_stays_unread_and_the_others_are_read(tmp_path, worker):
    _FakeWorker.replies = [_Conv("invalid_reply"), _Conv("ok", "Schedule B", "docling")]
    r = extract_text(_pdf(tmp_path, ["Agreement", None, None]), scan=worker)
    assert r.unread_pages == [2] and r.scanned_pages == [3] and r.scan_status == "invalid_reply"


def test_pages_over_the_cap_stay_unread(tmp_path, worker):
    w = scan_pages.ScanWorker(worker.socket, "500m", 30.0, 2)
    r = extract_text(_pdf(tmp_path, ["Agreement", None, None, None]), scan=w)
    assert r.scanned_pages == [2, 3] and r.unread_pages == [4] and r.scan_status == "page_cap"


def test_without_context_runtime_0_7_5_the_pages_stay_unread(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "context_runtime.ingest.docling", None)   # import fails
    r = extract_text(_pdf(tmp_path, ["Agreement", None]), scan=scan_pages.ScanWorker("/x.sock"))
    assert r.unread_pages == [2] and r.scan_status == "client_unavailable"


# ── settings ───────────────────────────────────────────────────────────────────────────────────────────────
def test_not_set_up_is_off_and_says_nothing():
    assert scan_pages.configured({}) == (None, "")


@pytest.mark.parametrize("env, words", [
    ({"AGENTIC_OS_DOCUMENT_WORKER_SOCKET": "docling.sock"}, "absolute"),
    ({"AGENTIC_OS_DOCUMENT_WORKER_SOCKET": "/nope/docling.sock"}, "does not exist"),
    ({"AGENTIC_OS_DOCUMENT_WORKER_SOCKET": "/x.sock", "AGENTIC_OS_DOCUMENT_WORKER_MODEL": "huge"}, "must be one of"),
    ({"AGENTIC_OS_DOCUMENT_WORKER_SOCKET": "/x.sock", "AGENTIC_OS_DOCUMENT_WORKER_TIMEOUT": "nan"}, "1 to 600"),
    ({"AGENTIC_OS_DOCUMENT_WORKER_SOCKET": "/x.sock", "AGENTIC_OS_DOCUMENT_WORKER_PAGES": "0"}, "1 to 100"),
])
def test_wrong_settings_are_refused_with_the_reason(env, words):
    w, why = scan_pages.configured(env)
    assert w is None and words in why


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or os.name == "nt", reason="Unix sockets")
def test_a_socket_of_this_user_in_a_private_directory_is_used(tmp_path):
    import pathlib
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp(prefix="sk", dir="/tmp" if os.path.isdir("/tmp") else None))   # AF_UNIX paths are short
    os.chmod(d, 0o700)
    path = str(d / "s")
    if len(path) > 100:
        pytest.skip("socket path too long here")
    s = socket.socket(socket.AF_UNIX)
    s.bind(path)
    try:
        w, why = scan_pages.configured({"AGENTIC_OS_DOCUMENT_WORKER_SOCKET": path, "AGENTIC_OS_DOCUMENT_WORKER_MODEL": "2B"})
        assert why == "" and w == scan_pages.ScanWorker(path, "2b", 60.0, 20)
        os.chmod(d, 0o777)
        w, why = scan_pages.configured({"AGENTIC_OS_DOCUMENT_WORKER_SOCKET": path})
        assert w is None and "another user" in why
    finally:
        os.chmod(d, 0o700)
        s.close()
        os.unlink(path)
        os.rmdir(d)


def test_a_regular_file_is_not_a_socket(tmp_path):
    f = tmp_path / "s"
    f.write_text("")
    os.chmod(tmp_path, 0o700)
    assert "not a socket" in scan_pages.configured({"AGENTIC_OS_DOCUMENT_WORKER_SOCKET": str(f)})[1]


# ── the child process boundary ────────────────────────────────────────────────────────────────────────────────
def test_the_child_receives_the_worker_only_when_set_up():
    plain = isolated.build_command("/a.pdf", isolated.Limits(), 20)
    assert "--scan" not in plain
    w = scan_pages.ScanWorker("/run/w.sock", "standard", 10, 3)
    cmd = isolated.build_command("/a.pdf", isolated.Limits(), 50, w)
    assert json.loads(cmd[cmd.index("--scan") + 1]) == w.to_dict()
    assert cmd[-2:] == ["--", "/a.pdf"]
    assert extract_worker.parse_args(cmd[cmd.index("--limits"):])[4] == w


@pytest.mark.parametrize("bad", ['{"socket": "rel.sock"}', '{"socket": "/a", "model": "x"}', '{"socket": "/a", "max_pages": 1000}', "[]", "nope"])
def test_the_child_refuses_settings_that_are_not_exactly_valid(bad):
    assert extract_worker.parse_args(["--scan", bad, "/a.pdf"]) is None


def test_the_parent_validates_the_page_lists_the_child_returns():
    ok = {"status": "ok", "reason": "", "text": "a", "locator": [[0, 1]], "unread_pages": [2], "scanned_pages": [3], "scan_parser": "d", "scan_status": "ok"}
    r = isolated._parse(json.dumps(ok).encode(), isolated.Limits())
    assert r.ok and r.unread_pages == [2] and r.scanned_pages == [3]
    for bad in ({"unread_pages": ["2"]}, {"scanned_pages": [0]}, {"unread_pages": [True]}, {"scan_parser": 5}):
        assert isolated._parse(json.dumps({**ok, **bad}).encode(), isolated.Limits()).reason == "malformed"
    older = {k: ok[k] for k in ("status", "reason", "text", "locator")}       # an older child: nothing unread is claimed
    assert isolated._parse(json.dumps(older).encode(), isolated.Limits()).unread_pages == []


def test_the_child_time_limit_grows_only_for_a_pdf_with_the_worker_set_up(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(isolated, "_run_child", lambda path, limits, timeout, scan=None: (seen.append((timeout, scan)), (extract_text(path), False))[1])
    w = scan_pages.ScanWorker("/w.sock", "500m", 30.0, 4)
    isolated.extract_isolated(_pdf(tmp_path, ["a"]), timeout=20, scan=w)
    isolated.extract_isolated(_pdf(tmp_path, ["a"]), timeout=20)
    assert seen == [(140.0, w), (20, None)]
    assert scan_pages.ScanWorker("/w.sock", "500m", 600, 100).extra_seconds() == scan_pages.MAX_EXTRA_SECONDS


# ── what the person is told ────────────────────────────────────────────────────────────────────────────────
def test_the_index_report_names_the_partly_read_pdf_and_its_pages(tmp_path, monkeypatch):
    monkeypatch.delenv(scan_pages.ENV_SOCKET, raising=False)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "mixed.pdf").write_bytes(make_pdf(["Agreement", None, "Signed"]))
    (root / "clean.pdf").write_bytes(make_pdf(["Pricing"]))
    store = FtsStore(str(tmp_path / "i.db"))
    out = store.index_files(str(root), [str(root / "mixed.pdf"), str(root / "clean.pdf")])
    assert out["files"] == 2
    assert out["partially_read"] == [{"file": "mixed.pdf", "unread_pages": [2], "unread_page_count": 1}]
    assert "document_worker" not in out                          # not set up: the report says nothing about it


def test_a_worker_set_up_wrongly_is_reported_and_the_pdf_is_still_read_natively(tmp_path, monkeypatch):
    monkeypatch.setenv(scan_pages.ENV_SOCKET, str(tmp_path / "missing.sock"))
    root = tmp_path / "docs"
    root.mkdir()
    (root / "mixed.pdf").write_bytes(make_pdf(["Agreement", None]))
    out = FtsStore(str(tmp_path / "i.db")).index_files(str(root), [str(root / "mixed.pdf")])
    assert out["files"] == 1 and out["partially_read"][0]["unread_pages"] == [2]
    assert out["document_worker"]["configured"] is False and "does not exist" in out["document_worker"]["problem"]


def test_a_partly_read_file_is_named_as_partly_read_with_how_to_read_its_pages():
    u = [{"folder": "contracts", "file": "mixed.pdf", "why": "pages_unread", "why_words": facts.UNREAD_WHY["pages_unread"]}]
    lines = facts.unread_sentences(u, quoted=False)
    assert lines[0] == "Partly read in contracts: mixed.pdf (some of its pages are scanned images that were not read)."
    assert facts.UNREAD_PAGES_RECOVERY in lines
    other = [{"folder": "c", "file": "a.pdf", "why": "no_text_layer", "why_words": "x"}]
    assert facts.UNREAD_PAGES_RECOVERY not in facts.unread_sentences(other, quoted=False)
