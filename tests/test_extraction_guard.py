"""The process-wide limits on extraction children (agentic_os/knowledge/extraction_guard.py).

``KillBudget`` (three kills) belongs to ONE indexing run; these tests are about not being able to get around it by asking again, asking
many times at once, or asking for the same folder twice: a cap on concurrent children, a rolling ledger of kills across every run, a memory
of files that killed a child, and one pass per index at a time. The "children" are small fake workers (a sleeper that also starts a
grandchild), so the tests are fast and the same on every OS; the real hostile PDFs are in test_knowledge_hostile_inputs.py and in the
frozen-path harness (packaging/acceptance/hostile_extraction.py).
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import List

import pytest

from agentic_os.knowledge import extraction_guard, isolated
from agentic_os.knowledge.extract import SKIP_REASONS, Limits
from agentic_os.knowledge.extraction_guard import DETAILS, ExtractionGuard, ProcessLimits
from agentic_os.knowledge.fts_store import FtsStore, StoreLimits
from agentic_os.knowledge.isolated import KillBudget, extract_isolated

POSIX = os.name == "posix"
MARKER = "aos-xp1-marker-" + uuid.uuid4().hex


class FakeWorkers:
    """Replaces ``isolated.build_command``: every 'child' sleeps (and leaves a grandchild asleep) until the parent kills its group."""

    def __init__(self, tmp_path: Path, monkeypatch, behaviour: str = "sleep"):
        self.script = tmp_path / "fake_worker.py"
        self.launches: List[str] = []
        self._lock = threading.Lock()
        if behaviour == "sleep":
            self.script.write_text("import subprocess, sys, time\n"
                                   "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)', sys.argv[1]])\n"
                                   "time.sleep(600)\n")
        else:                                                   # a child that answers at once: a normal, readable document
            self.script.write_text("import json, sys\n"
                                   "print(json.dumps({'status': 'ok', 'reason': '', 'text': 'quiet harbour ledger', 'locator': [[0, 1]]}))\n")
        monkeypatch.setattr(isolated, "build_command", self._build)

    def _build(self, path, limits, timeout):
        with self._lock:
            self.launches.append(path)
        return [sys.executable, str(self.script), MARKER, path]


def leftover_marked_processes() -> List[str]:
    """Command lines of processes still carrying this test's marker (POSIX ``ps``); the marker is passed to the child and its grandchild."""
    out = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=20).stdout
    return [ln for ln in out.splitlines() if MARKER in ln]


def wait_no_orphans(seconds: float = 5.0) -> List[str]:
    end = time.monotonic() + seconds
    left = leftover_marked_processes()
    while left and time.monotonic() < end:
        time.sleep(0.1)
        left = leftover_marked_processes()
    return left


def hostile_folder(root: Path, n_pdf: int = 8, n_docx: int = 0) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for i in range(n_pdf):
        (root / f"h{i}.pdf").write_bytes(b"%PDF-1.4\n%" + b"%d-%s" % (i, root.name.encode()))     # distinct bytes: distinct files
    for i in range(n_docx):
        (root / f"w{i}.docx").write_bytes(b"PK\x03\x04" + b"%d-%s" % (i, root.name.encode()))
    (root / "note.md").write_text("an ordinary note about pelicans\n", encoding="utf-8")
    return root


def store(tmp_path: Path, name: str = "s", **kw) -> FtsStore:
    kw.setdefault("child_timeout_seconds", 0.5)
    return FtsStore(str(tmp_path / "idx" / f"{name}.sqlite"), limits=StoreLimits(**kw))


def run(st: FtsStore, root: Path):
    return st.index_files(str(root), sorted(str(p) for p in root.iterdir()))


# ── the guard itself ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_defaults_and_environment():
    assert ProcessLimits() == ProcessLimits.from_env({})
    assert (ProcessLimits().max_children, ProcessLimits().max_kills, ProcessLimits().window_seconds) == (2, 6, 600.0)
    env = {"AOS_EXTRACT_MAX_CHILDREN": "4", "AOS_EXTRACT_MAX_KILLS": "9", "AOS_EXTRACT_KILL_WINDOW_SECONDS": "30", "AOS_EXTRACT_SLOT_WAIT_SECONDS": "7"}
    assert ProcessLimits.from_env(env) == ProcessLimits(4, 9, 30.0, 7.0)
    junk = {"AOS_EXTRACT_MAX_CHILDREN": "many", "AOS_EXTRACT_MAX_KILLS": "0", "AOS_EXTRACT_KILL_WINDOW_SECONDS": "-5"}
    assert ProcessLimits.from_env(junk) == ProcessLimits()        # a bad value, and zero, are the default: the ledger cannot be switched off


def test_the_ledger_is_a_rolling_window(tmp_path):
    now = [100.0]
    g = ExtractionGuard(ProcessLimits(max_children=2, max_kills=3, window_seconds=60), clock=lambda: now[0])
    files = []
    for i in range(5):
        f = tmp_path / f"f{i}.pdf"
        f.write_bytes(b"x" * (i + 1))
        files.append(f)
    for f in files[:3]:
        s = g.admit(str(f))
        assert s
        g.record_kill(str(f), s)
        s.release()
        now[0] += 10
    assert g.exhausted() and g.kills_in_window() == 3
    refused = g.admit(str(files[3]))
    assert not refused and refused.refused == "process_kill_budget"
    now[0] += 35                                                  # t=165: the first kill (t=100) is 65 s old, outside the 60 s window; 110 and 120 are inside
    assert g.kills_in_window() == 2 and not g.exhausted()
    ok = g.admit(str(files[3]))
    assert ok
    ok.release()
    assert g.snapshot()["total_kills"] == 3 and g.snapshot()["refused"]["process_kill_budget"] == 1


def test_a_file_that_killed_a_child_is_remembered_until_it_changes(tmp_path):
    g = ExtractionGuard(ProcessLimits(max_kills=100))
    f = tmp_path / "bad.pdf"
    f.write_bytes(b"%PDF-1.4 bad")
    s = g.admit(str(f))
    g.record_kill(str(f), s)
    s.release()
    again = g.admit(str(f))
    assert not again and again.refused == "known_killer"
    copy = tmp_path / "renamed-copy.pdf"                         # same content, another name: known by its digest
    copy.write_bytes(f.read_bytes())
    assert g.admit(str(copy)).refused == "known_killer"
    f.write_bytes(b"%PDF-1.4 bad, but edited")                   # changed size and content: a new file
    changed = g.admit(str(f))
    assert changed
    changed.release()
    same_size = tmp_path / "other.pdf"                           # different content of any size is unrelated
    same_size.write_bytes(b"%PDF-1.4 fine")
    ok = g.admit(str(same_size))
    assert ok
    ok.release()


def test_the_memory_of_killers_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction_guard, "MAX_REMEMBERED_FILES", 3)
    g = ExtractionGuard(ProcessLimits(max_kills=100))
    for i in range(10):
        f = tmp_path / f"k{i}.pdf"
        f.write_bytes(b"%d" % i)
        g.record_kill(str(f))
    snap = g.snapshot()
    assert snap["remembered_files"] == 3 and snap["total_kills"] == 10


def test_at_most_max_children_run_at_once_and_a_waiter_gives_up_as_busy(tmp_path):
    g = ExtractionGuard(ProcessLimits(max_children=2, max_kills=100, slot_wait_seconds=0.3))
    f = tmp_path / "a.pdf"
    f.write_bytes(b"a")
    a, b = g.admit(str(f)), g.admit(str(f))
    assert a and b and g.running() == 2
    t = time.monotonic()
    c = g.admit(str(f))
    assert not c and c.refused == "busy" and 0.25 < time.monotonic() - t < 3
    a.release()
    d = g.admit(str(f))
    assert d and g.running() == 2 and g.snapshot()["peak_running"] == 2
    b.release()
    d.release()
    assert g.running() == 0


def test_process_guard_is_one_object_and_configure_replaces_it():
    assert extraction_guard.process_guard() is extraction_guard.process_guard()
    g = extraction_guard.configure(ProcessLimits(max_children=1))
    assert extraction_guard.process_guard() is g and g.limits.max_children == 1


def test_every_refusal_detail_is_documented():
    docs = (Path(__file__).resolve().parent.parent / "docs" / "USER_CONTEXT.md").read_text(encoding="utf-8")
    for d in DETAILS:
        assert d in docs, f"docs/USER_CONTEXT.md does not describe the skip detail {d}"
    assert "limit_exceeded" in SKIP_REASONS                       # every refusal keeps the one stable reason; the detail says which


# ── across registrations ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_second_scan_does_not_get_a_fresh_budget(tmp_path, monkeypatch):
    """The per-run budget (3) restarts with every scan; the process ledger (4 here) does not."""
    workers = FakeWorkers(tmp_path, monkeypatch)
    extraction_guard.configure(ProcessLimits(max_children=2, max_kills=4, window_seconds=600, slot_wait_seconds=30))
    first = run(store(tmp_path, "a", max_child_kills=3), hostile_folder(tmp_path / "one"))
    assert first["extraction_children_killed"] == 3 and first["skipped_by_detail"] == {"run_kill_budget": 5}
    second = run(store(tmp_path, "b", max_child_kills=3), hostile_folder(tmp_path / "two"))
    assert second["extraction_children_killed"] == 1                       # one more kill reaches the ledger's 4
    assert second["skipped_by_detail"] == {"process_kill_budget": 7}
    third = run(store(tmp_path, "c", max_child_kills=3), hostile_folder(tmp_path / "three"))
    assert third["extraction_children_killed"] == 0 and third["skipped_by_detail"] == {"process_kill_budget": 8}
    assert len(workers.launches) == 4                                       # four children ever, over three scans of eight PDFs each
    for rep in (first, second, third):
        assert rep["files"] == 1 and rep["skipped_by_reason"] == {"limit_exceeded": 8}     # the plain-text note is indexed every time
    if POSIX:
        assert wait_no_orphans() == []


def test_the_report_says_which_documents_were_skipped_and_why(tmp_path, monkeypatch):
    FakeWorkers(tmp_path, monkeypatch)
    extraction_guard.configure(ProcessLimits(max_children=2, max_kills=10, window_seconds=600, slot_wait_seconds=30))
    root = hostile_folder(tmp_path / "docs", n_pdf=4, n_docx=1)
    (root / "photo.png").write_bytes(b"\x89PNG")
    rep = run(store(tmp_path, max_child_kills=2), root)
    by_file = {i["file"]: i for i in rep["skipped"]}
    assert rep["extraction_children_killed"] == 2 and rep["skipped_after_kill_budget"] == 3
    assert [i["detail"] for i in rep["skipped"] if i["reason"] == "limit_exceeded" and "detail" in i] == ["run_kill_budget"] * 3
    killed = [f for f, i in by_file.items() if i["reason"] == "limit_exceeded" and "detail" not in i]
    assert len(killed) == 2                                                 # killed for time: limit_exceeded, no detail (it was run)
    assert by_file["photo.png"]["reason"] == "unsupported_type" and "detail" not in by_file["photo.png"]
    assert rep["files"] == 1 and all(i["reason"] in SKIP_REASONS for i in rep["skipped"])
    # and it reaches the registration's stats, bounded and without the files nobody asked to be read
    from agentic_os.sources_rag import RagIndexer
    rag = RagIndexer(db_dir=str(tmp_path / "rag"), rag_factory=lambda p: store(tmp_path, "viarag", max_child_kills=2), db_suffix=".sqlite")
    extraction_guard.reset()
    r = rag.index_report("p1", "s1", sorted(str(p) for p in root.iterdir()))
    assert r.skipped_detail == {"run_kill_budget": 3} and r.files == 1
    assert {d["file"] for d in r.skipped_documents} <= {i["file"] for i in rep["skipped"]} and "photo.png" not in {d["file"] for d in r.skipped_documents}
    rag.drop("p1", "s1")


def test_repeating_a_killer_file_does_not_start_another_child(tmp_path, monkeypatch):
    workers = FakeWorkers(tmp_path, monkeypatch)
    extraction_guard.configure(ProcessLimits(max_children=2, max_kills=50, window_seconds=600, slot_wait_seconds=30))
    root = hostile_folder(tmp_path / "docs", n_pdf=2)
    first = run(store(tmp_path, "a", max_child_kills=5), root)
    assert first["extraction_children_killed"] == 2 and len(workers.launches) == 2
    again = run(store(tmp_path, "b", max_child_kills=5), root)
    assert again["extraction_children_killed"] == 0 and again["skipped_by_detail"] == {"known_killer": 2} and len(workers.launches) == 2
    (root / "h0.pdf").write_bytes(b"%PDF-1.4\n% edited, so it is a different file now")
    third = run(store(tmp_path, "c", max_child_kills=5), root)
    assert third["extraction_children_killed"] == 1 and third["skipped_by_detail"] == {"known_killer": 1} and len(workers.launches) == 3


def test_a_normal_document_is_not_remembered_or_refused(tmp_path, monkeypatch):
    workers = FakeWorkers(tmp_path, monkeypatch, behaviour="answer")
    extraction_guard.configure(ProcessLimits(max_children=2, max_kills=1, window_seconds=600, slot_wait_seconds=30))
    root = hostile_folder(tmp_path / "ok", n_pdf=6)
    rep = run(store(tmp_path, child_timeout_seconds=20), root)
    assert rep["files"] == 7 and "extraction_children_killed" not in rep and "skipped_by_detail" not in rep and len(workers.launches) == 6
    assert extraction_guard.process_guard().snapshot()["total_kills"] == 0


def test_twenty_concurrent_registrations_of_a_hostile_folder_are_bounded(tmp_path, monkeypatch):
    """20 registrations (20 projects, so 20 different indexes) of the same hostile folder at the same moment."""
    workers = FakeWorkers(tmp_path, monkeypatch)
    limits = ProcessLimits(max_children=2, max_kills=4, window_seconds=600, slot_wait_seconds=60)
    g = extraction_guard.configure(limits)
    root = hostile_folder(tmp_path / "hostile", n_pdf=10, n_docx=2)
    reports, errors = [None] * 20, []
    start = threading.Barrier(20)

    def register(i: int) -> None:
        try:
            st = store(tmp_path, f"proj{i}", max_child_kills=3)
            start.wait(timeout=30)
            reports[i] = run(st, root)
        except BaseException as e:                                # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=register, args=(i,)) for i in range(20)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    took = time.monotonic() - t0
    assert not errors and all(r is not None for r in reports) and not any(t.is_alive() for t in threads)
    snap = g.snapshot()
    assert snap["total_kills"] <= limits.max_kills + limits.max_children - 1, snap    # 4 + 2 - 1: the children already running when the ledger filled
    assert len(workers.launches) == snap["total_kills"]                                # every child that was ever started was a killed one
    assert snap["peak_running"] <= limits.max_children and snap["running"] == 0
    assert took < 30, took                                                               # (20 registrations x 12 hostile files x 0.5 s unbounded would be 120 s)
    for rep in reports:
        assert rep["files"] == 1                                                         # the plain note is indexed in every registration
        assert rep["skipped_by_reason"] == {"limit_exceeded": 12}                        # every hostile document is reported, with the one stable reason
        assert sum(rep["skipped_by_detail"].values()) + rep.get("extraction_children_killed", 0) == 12
    if POSIX:
        assert wait_no_orphans() == [], "children or grandchildren survived"


def test_repeated_registration_of_the_same_index_joins_the_running_pass(tmp_path, monkeypatch):
    workers = FakeWorkers(tmp_path, monkeypatch)
    extraction_guard.configure(ProcessLimits(max_children=2, max_kills=50, window_seconds=600, slot_wait_seconds=60))
    root = hostile_folder(tmp_path / "docs", n_pdf=4)
    st = store(tmp_path, "same", max_child_kills=50, child_timeout_seconds=0.6)
    reports, errors = [None] * 12, []
    start = threading.Barrier(12)

    def register(i: int) -> None:
        try:
            start.wait(timeout=30)
            reports[i] = run(st, root)
        except BaseException as e:                                # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=register, args=(i,)) for i in range(12)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    took = time.monotonic() - t0
    assert not errors and all(r is not None for r in reports)
    assert len(workers.launches) == 4, workers.launches                    # one pass: four files, four children, not 48
    joined = [r for r in reports if r.get("joined_running_pass")]
    assert len(joined) == 11 and len([r for r in reports if not r.get("joined_running_pass")]) == 1
    assert took < 10, took
    for r in reports:
        assert r["files"] == 1 and r["extraction_children_killed"] == 4 and r["skipped_by_reason"] == {"limit_exceeded": 4}
    # a request after the pass has finished is a new registration: it runs again (and the killers are remembered, so no child starts)
    after = run(st, root)
    assert "joined_running_pass" not in after and after["skipped_by_detail"] == {"known_killer": 4} and len(workers.launches) == 4
    if POSIX:
        assert wait_no_orphans() == []


def test_a_request_for_other_files_waits_its_turn_and_is_not_joined(tmp_path, monkeypatch):
    FakeWorkers(tmp_path, monkeypatch, behaviour="answer")
    root = hostile_folder(tmp_path / "docs", n_pdf=2)
    st = store(tmp_path, child_timeout_seconds=20)
    a = st.index_files(str(root), [str(root / "h0.pdf")])
    b = st.index_files(str(root), [str(root / "h1.pdf"), str(root / "note.md")])
    assert a["files"] == 1 and b["files"] == 2 and "joined_running_pass" not in a and "joined_running_pass" not in b


def test_direct_callers_of_extract_isolated_are_covered_too(tmp_path, monkeypatch):
    """Not only the indexer: ``extract_isolated`` itself asks the process guard, with or without a per-run budget."""
    workers = FakeWorkers(tmp_path, monkeypatch)
    extraction_guard.configure(ProcessLimits(max_children=2, max_kills=1, window_seconds=600, slot_wait_seconds=30))
    f1, f2 = tmp_path / "one.pdf", tmp_path / "two.pdf"
    f1.write_bytes(b"%PDF-1.4 one")
    f2.write_bytes(b"%PDF-1.4 two")
    assert extract_isolated(str(f1), Limits(), timeout=0.4).reason == "limit_exceeded" and len(workers.launches) == 1
    b = KillBudget(3)
    t = time.monotonic()
    r = extract_isolated(str(f2), Limits(), timeout=30, budget=b)
    assert r.reason == "limit_exceeded" and time.monotonic() - t < 2 and len(workers.launches) == 1
    assert b.refused == 1 and b.kills == 0 and b.details == {"process_kill_budget": 1}


def test_concurrent_children_never_exceed_the_cap_with_real_threads(tmp_path, monkeypatch):
    """Eight threads each extract a normal document through the fake worker; the guard's own peak counter never passes the cap."""
    class Slow(FakeWorkers):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.script.write_text("import json, time\ntime.sleep(0.3)\n"
                                   "print(json.dumps({'status': 'ok', 'reason': '', 'text': 'a quiet harbour', 'locator': []}))\n")
    Slow(tmp_path, monkeypatch)
    g = extraction_guard.configure(ProcessLimits(max_children=2, max_kills=5, window_seconds=600, slot_wait_seconds=60))
    files = []
    for i in range(8):
        f = tmp_path / f"d{i}.docx"
        f.write_bytes(b"PK%d" % i)
        files.append(f)
    results = []
    threads = [threading.Thread(target=lambda f=f: results.append(extract_isolated(str(f), Limits(), timeout=20))) for f in files]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(results) == 8 and all(r.ok for r in results)
    assert g.snapshot()["peak_running"] == 2 and g.running() == 0
