"""The frozen-path hostile-extraction harness (packaging/acceptance/hostile_extraction.py) is trusted before it is pointed at an installer:
its corpus, its process observation (peak memory, orphans), and its assertions are tested here on every OS, against real processes."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentic_os.knowledge.extract import Limits, extract_text

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("hostile_extraction", REPO / "packaging" / "acceptance" / "hostile_extraction.py")
hx = importlib.util.module_from_spec(spec)
sys.modules["hostile_extraction"] = hx
spec.loader.exec_module(hx)

from tests import test_knowledge_hostile_inputs as unit            # noqa: E402  (the builders the unit tests use)

MIB = 1024 * 1024


# ── the corpus ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["flate_q_flood", "xref_stream_flood", "circular_page_tree", "ascii85_z_run", "big_content_stream"])
def test_the_harness_builds_the_same_hostile_files_as_the_unit_tests(name):
    assert getattr(hx, name)() == getattr(unit, name)()


def test_the_shared_stream_case_is_the_same_and_variants_differ(tmp_path):
    assert hx.shared_stream_500_pages(3_000_000) == unit.shared_stream_500_pages(3_000_000)
    paths = hx.slow_variants(str(tmp_path / "s"), 4, tag="a")
    blobs = {Path(p).read_bytes() for p in paths}
    assert len(blobs) == 4 and all(Path(p).stat().st_size < 200_000 for p in paths)
    other = hx.slow_variants(str(tmp_path / "t"), 4, tag="b")
    assert not ({Path(p).read_bytes() for p in other} & blobs)       # another folder never repeats a file of this one (a known killer is remembered by content)


def test_ordinary_documents_are_readable_by_the_product_extractor(tmp_path):
    phrases = hx.ordinary_files(str(tmp_path), "t")
    assert set(phrases) == {"harbour-t.txt", "manifest-t.pdf", "handbook-t.docx"}
    for name, phrase in phrases.items():
        res = extract_text(str(tmp_path / name), Limits())
        assert res.ok and phrase in " ".join(res.text.split()), (name, res.reason)


def test_every_case_has_expectations_and_a_builder(tmp_path):
    assert set(hx.CASE_TABLE) == {"flate_q_flood", "xref_stream_flood", "circular_page_tree", "ascii85_z_run", "big_content_stream", "shared_stream_500_pages"}
    for name in hx.CASE_TABLE:
        assert hx.expected_reasons(name) and hx.expected_kills(name)[0] <= hx.expected_kills(name)[1]
    assert hx.expected_reasons("ascii85_z_run", linux=False) == {"limit_exceeded"}
    assert "no_text_layer" in hx.expected_reasons("ascii85_z_run", linux=True)
    assert hx.expected_kills("ascii85_z_run", linux=False, windows=False, mac=True) == (1, 1)         # the polling kills it
    assert hx.expected_kills("ascii85_z_run", linux=True, windows=False, mac=False) == (0, 0)         # RLIMIT_AS: the child answers itself
    assert hx.expected_kills("shared_stream_500_pages") == (1, 1)
    p = hx.write_case(str(tmp_path / "f"), "circular_page_tree")
    assert Path(p).read_bytes() == hx.circular_page_tree()


# ── seeing processes ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_parsing_ps_output():
    text = ("  1     0 Ss  1024 /sbin/init\n 42     1 S   2048 /opt/my app/redevops-sidecar serve --x\nnot a line\n 77 42 R   0 ps -axo pid=\n"
            " 88 42 Z   0 (python3.12)\n")
    procs = hx.parse_ps(text)
    assert set(procs) == {1, 42, 77, 88} and procs[42].rss == 2048 * 1024 and procs[42].ppid == 1 and procs[42].name.startswith("/opt/my app/redevops")
    assert procs[88].zombie and not procs[42].zombie


def test_parsing_proc_stat_with_hard_names():
    page = 4096
    stat = "4321 (my (odd) name) S 100 4321 4321 0 -1 4194304 1 0 0 0 5 6 0 0 20 0 3 0 99 123456789 250 18446744073709551615 0 0"
    p = hx.parse_proc_stat(4321, stat, b"/usr/bin/python\0-c\0print(1)\0", page)
    assert (p.pid, p.ppid, p.rss, p.zombie, p.name) == (4321, 100, 250 * page, False, "/usr/bin/python -c print(1)")
    z = hx.parse_proc_stat(7, "7 (python3) Z 4321 7 7 0 -1 4 0 0 0 0 0 0 0 0 20 0 1 0 5 0 0 18446744073709551615", b"", page)
    assert z.zombie and z.name == "(python3)" and z.ppid == 4321 and hx.is_helper(z)
    assert hx.parse_proc_stat(1, "garbage", b"", page) is None


def _tree():
    P = hx.Proc
    return {1: P(1, 0, "init"), 10: P(10, 1, "sidecar boot"), 11: P(11, 10, "sidecar worker"),                  # the sidecar (a one-file build: two processes)
            20: P(20, 11, "sidecar extract-text a", rss=100), 21: P(21, 20, "sidecar extract-text a", rss=900),   # one child (two processes)
            22: P(22, 11, "/bin/ps -o rss= -g 20", rss=5), 23: P(23, 11, "(python3.12)", zombie=True), 24: P(24, 11, "(ps)"), 30: P(30, 1, "unrelated"), 31: P(31, 30, "unrelated child")}


def test_descendants_and_the_extraction_tree_exclude_the_baseline_and_helpers():
    procs = _tree()
    assert hx.descendants(10, procs) == {11, 20, 21, 22, 23, 24}
    assert hx.descendants(999, procs) == set()
    baseline = {11}                                                  # the sidecar's own worker, present before the case began
    tree = hx.extraction_tree(10, procs, baseline)
    assert tree == {20, 21}                                          # not the baseline, not `ps`, not a dead child waiting to be reaped
    assert hx.top_level(tree, procs) == [20]                         # one child, although it is two processes
    cyc = {5: hx.Proc(5, 6, "a"), 6: hx.Proc(6, 5, "b")}
    assert hx.descendants(5, cyc) == {6}                              # a stale parent id cannot loop forever


def test_survivors_compare_the_name_so_a_reused_pid_is_not_an_orphan():
    procs = _tree()
    assert hx.survivors({20: "sidecar extract-text a"}, procs) == ["20 sidecar extract-text a"]
    assert hx.survivors({20: "something else entirely"}, procs) == []
    assert hx.survivors({999: "gone"}, procs) == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_the_proc_reader_agrees_with_this_process():
    procs = hx.snapshot_proc()
    me = procs[os.getpid()]
    assert me.ppid == os.getppid() and me.rss > 1 * MIB and "python" in me.name.lower() or "pytest" in me.name.lower()


def test_the_sampler_sees_a_real_child_tree_its_peak_memory_and_its_survivors(tmp_path):
    """A child that holds ~200 MB and starts a grandchild: sampled as one top-level child, peak above 150 MB, still alive until its handle ends it."""
    code = ("import subprocess, sys, time\n"
            "x = bytearray(200 * 1024 * 1024)\n"
            "for i in range(0, len(x), 4096): x[i] = 1\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "time.sleep(60)\n")
    baseline = hx.descendants(os.getpid(), hx.snapshot())
    sampler = hx.TreeSampler(os.getpid(), baseline, interval=0.05)
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sampler.start()
    try:
        end = time.monotonic() + 30
        while time.monotonic() < end and not (sampler.peak_bytes > 150 * MIB and len(sampler.seen) >= 2):
            time.sleep(0.1)
        left = hx.survivors(sampler.seen, hx.snapshot())
        assert sampler.peak_bytes > 150 * MIB, sampler.peak_bytes
        assert len(sampler.seen) >= 2 and len(sampler.top_seen) == 1 and sampler.max_children == 1
        assert len(left) >= 2                                         # not terminated: the harness reports them as left over (and kills nothing)
        assert proc.poll() is None
    finally:
        sampler.finish()
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            import signal
            for pid in list(sampler.seen):                           # stop only the pids this test started
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        proc.kill()
        proc.wait(timeout=10)
    assert hx.wait_gone(sampler.seen, grace=10) == []
    assert not sampler.error


# ── identity: a descendant by parent id alone is not enough ────────────────────────────────────────────────────────────────────
def _windows_false_positive():
    """The shape of candidate acceptance run 46576226783 (Windows NSIS): session processes whose parent id points into the sidecar's tree.
    The sidecar and its children were created late; the session processes belong to an earlier logon and run their own executables."""
    P = hx.Proc
    side = "redevops-sidecar.exe"

    def win(pid, ppid, name, at):
        return P(pid, ppid, name, created=at, image=name)
    return {100: P(100, 1, side, created=1000.0, image=side), 101: P(101, 100, side, created=1001.0, image=side),
            200: P(200, 101, side, created=2000.0, image=side), 201: P(201, 200, side, created=2001.0, image=side),
            6684: win(6684, 200, "csrss.exe", 500.0), 6732: win(6732, 200, "winlogon.exe", 501.0),
            6780: win(6780, 6732, "fontdrvhost.exe", 502.0), 6828: win(6828, 6732, "dwm.exe", 503.0)}


def test_a_stale_parent_id_does_not_make_an_older_process_a_child():
    procs, why = _windows_false_positive(), {}
    assert hx.linked(100, procs) == {101, 200, 201, 6684, 6732, 6780, 6828}          # what parent ids alone say (the old rule)
    assert hx.extraction_tree(100, procs, {101}, excluded=why) == {200, 201}
    assert set(why) == {6684, 6732} and "started before its parent" in why[6684]     # what hangs below them goes with them


def test_a_newer_process_that_is_not_the_sidecar_or_its_worker_is_not_counted_and_is_named():
    procs, why = _windows_false_positive(), {}
    for pid in (6684, 6732, 6780, 6828):
        procs[pid].created = 3000.0 + pid                                              # the time rule alone would keep them
    assert hx.extraction_tree(100, procs, {101}, excluded=why) == {200, 201}
    assert set(why) == {6684, 6732, 6780, 6828} and "neither the sidecar nor its worker" in why[6828]


def test_an_unknown_creation_time_or_image_never_hides_a_process():
    procs = _windows_false_positive()
    for pid in (200, 201):
        procs[pid].created, procs[pid].image = None, ""
    assert {200, 201} <= hx.extraction_tree(100, procs, {101})
    procs[100].created, procs[100].image = None, ""
    assert {200, 201} <= hx.extraction_tree(100, procs, {101})


def test_an_orphan_that_lost_its_parent_is_still_reported_and_a_reused_pid_is_not():
    procs = {200: hx.Proc(200, 1, "sidecar extract-text", created=2000.0, image="redevops-sidecar")}      # reparented to 1
    assert hx.survivors({200: "sidecar extract-text"}, procs, {200: 2000.0}) == ["200 sidecar extract-text"]
    assert hx.survivors({200: "sidecar extract-text"}, procs, {200: 1999.0}) == []                         # same pid and name, another process
    procs[200].created = None
    assert hx.survivors({200: "sidecar extract-text"}, procs, {200: 2000.0}) == ["200 sidecar extract-text"]


def test_images_and_the_macos_and_linux_creation_times_are_read():
    import struct
    assert hx.image_name("/a b/Agentic Apps.app/Contents/MacOS/redevops-sidecar") == "redevops-sidecar"
    assert hx.image_name("C:\\Program Files\\X\\RedEvops-Sidecar.EXE") == "redevops-sidecar.exe"
    assert hx.image_name("/usr/bin/redevops-sidecar (deleted)") == "redevops-sidecar"
    raw = bytearray(136)
    struct.pack_into("<QQ", raw, 120, 1_700_000_000, 250_000)
    assert hx.parse_bsdinfo(bytes(raw)) == 1_700_000_000.25 and hx.parse_bsdinfo(bytes(64)) is None
    stat = "4321 (x) S 100 4321 4321 0 -1 4194304 1 0 0 0 5 6 0 0 20 0 3 0 99 123456789 250 18446744073709551615 0 0"
    assert hx.parse_proc_stat(4321, stat, b"x", 4096).created == 99


def test_this_operating_system_tells_the_creation_time_and_executable_of_a_child():
    """The two rules do something on this OS only if both are read here."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        procs = hx.snapshot()
        hx.identify({os.getpid(), child.pid}, procs)
        me, it = procs[os.getpid()], procs[child.pid]
        assert me.created is not None and it.created is not None and it.created >= me.created, (me.created, it.created)
        assert me.image and it.image, (me.image, it.image)
    finally:
        child.kill()
        child.wait(timeout=30)


def _orphan(tmp_path):
    base = getattr(sys, "_base_executable", "") or sys.executable
    return hx.orphan_control([base], str(tmp_path), dict(os.environ), worker=[base, "-c", "import time; time.sleep(120)"], stable=1.0)


def test_the_orphan_control_ends_a_process_the_orphan_started_late(tmp_path):
    """A one-file build's second process appears after the first has unpacked: it must be seen, or at least ended, not left running."""
    base = getattr(sys, "_base_executable", "") or sys.executable
    marker = tmp_path / "late.pid"
    late = ("import subprocess, sys, time\n"
            "time.sleep(2)\n"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            "open(%r, 'w').write(str(c.pid))\n"
            "time.sleep(120)\n" % str(marker))
    r = hx.orphan_control([base], str(tmp_path), dict(os.environ), worker=[base, "-c", late], stable=4.0)
    assert r["child_reported"] and r["left_after_cleanup"] == [], r
    pid = int(marker.read_text())
    deadline = time.monotonic() + 15
    while pid in hx.snapshot() and not hx.snapshot()[pid].zombie and time.monotonic() < deadline:
        time.sleep(0.2)
    now = hx.snapshot()
    assert pid not in now or now[pid].zombie, "the process the orphan started is still running"
    assert r["seen"] >= 2


def test_negative_control_a_real_orphan_is_detected_on_this_operating_system(tmp_path):
    """A parent is ended while its child runs on: a real orphan, on whichever OS this runs. The harness must report it, record the process
    table, and then end exactly what it started."""
    hx.ORPHAN_SNAPSHOTS.clear()
    r = _orphan(tmp_path)
    assert r["child_seen"] and r["child_reported"] and r["snapshot_recorded"] and not r["sampler_error"], r
    assert r["left_after_cleanup"] == []
    table = hx.ORPHAN_SNAPSHOTS[0]["processes"]
    assert table and set(table[0]) == {"pid", "ppid", "created", "image", "zombie"}      # never a command line
    before = len(hx.RESULTS)
    hx.check_orphan_control(r)
    assert [x["ok"] for x in hx.RESULTS[before:]] == [True, True]
    del hx.RESULTS[before:]


def test_the_orphan_control_fails_when_the_orphan_is_not_reported(tmp_path, monkeypatch):
    """The control is itself controlled: blind the report and XP-0.1 must fail."""
    real = hx.wait_gone

    def blind(seen, grace=6.0, born=None, context=None):
        if context and "made on purpose" in context.get("control", ""):
            return []
        return real(seen, grace=grace, born=born, context=context)
    monkeypatch.setattr(hx, "wait_gone", blind)
    r = _orphan(tmp_path)
    assert r["left_after_cleanup"] == []
    before = len(hx.RESULTS)
    hx.check_orphan_control(r)
    first = hx.RESULTS[before]
    del hx.RESULTS[before:]
    assert not r["child_reported"] and first["ok"] is False


def test_a_skipped_check_is_never_a_pass():
    rows = [{"id": "a", "ok": True}, {"id": "XP-1.6 (left out)", "ok": False, "skipped": True}, {"id": "b", "ok": False}]
    passed, failed, skipped = hx.tally(rows, [])
    assert [r["id"] for r in passed] == ["a"] and [r["id"] for r in failed] == ["XP-1.6 (left out)", "b"] and skipped == []
    passed, failed, skipped = hx.tally(rows, ["XP-1.6"])
    assert [r["id"] for r in passed] == ["a"] and [r["id"] for r in failed] == ["b"] and [r["id"] for r in skipped] == ["XP-1.6 (left out)"]
    assert rows[1]["ok"] is False


# ── assertions ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_bounds():
    assert hx.PEAK_BOUND == 2 * 1024 * MIB + 256 * MIB
    assert hx.time_ok(34.9, 20.0) and not hx.time_ok(35.1, 20.0)
    assert hx.memory_ok(1800 * MIB) and not hx.memory_ok(hx.PEAK_BOUND + 1) and not hx.memory_ok(None)
    assert hx.concurrency_bound(5, 4, 2) and not hx.concurrency_bound(6, 4, 2)
    assert hx.timeout_for(0.5) == 4 and hx.timeout_for(2.0) == 6 and hx.timeout_for(100) == 15
    assert hx.concurrency_time_bound(4) < 20 * 5 * 4 / 2          # far below what 20 folders of 5 files at 4 s, two at a time, would take unbounded


def test_the_kill_budget_check_accepts_the_right_report_and_rejects_the_wrong_ones():
    good = {"indexed": 2, "index_children_killed": 3, "index_skipped": {"limit_exceeded": 9},
            "index_skipped_detail": {"run_kill_budget": 6},
            "index_skipped_documents": [{"file": "a%d.pdf" % i, "reason": "limit_exceeded"} for i in range(3)]
            + [{"file": "b%d.pdf" % i, "reason": "limit_exceeded", "detail": "run_kill_budget"} for i in range(6)]}
    assert hx.kill_budget_ok(good, 10)[0]
    assert not hx.kill_budget_ok({**good, "index_children_killed": 2}, 10)[0]                                # not three kills
    assert not hx.kill_budget_ok({**good, "index_skipped_detail": {}}, 10)[0]                                  # nothing refused
    assert not hx.kill_budget_ok({**good, "index_skipped": {"limit_exceeded": 4}}, 10)[0]                     # counted wrongly
    unnamed = dict(good, index_skipped_documents=good["index_skipped_documents"][:5])
    assert not hx.kill_budget_ok(unnamed, 10)[0]                                                               # refused files not named
    assert not hx.kill_budget_ok({"indexed": 1}, 10)[0]


def test_case_reason_and_stats_helpers():
    assert hx.case_reason({"indexed": 1, "index_skipped": {}}) == "ok"
    assert hx.case_reason({"indexed": 0, "index_skipped": {"malformed": 1}, "index_skipped_documents": [{"file": "x.pdf", "reason": "malformed"}]}) == "malformed"
    assert hx.case_reason({"indexed": 0, "index_skipped": {"limit_exceeded": 1}}) == "limit_exceeded"
    assert hx.stats_of([{"stats": {"indexed": 3}}]) == {"indexed": 3} and hx.stats_of("nope") == {}
    assert hx.detail_of({"index_skipped_detail": {"busy": 2}}) == {"busy": 2}


def test_the_report_keys_the_harness_reads_are_the_ones_the_product_writes(tmp_path, monkeypatch):
    """The harness reads index_skipped / index_skipped_detail / index_skipped_documents / index_children_killed / joined_running_pass
    from the confirmed source's stats: produce them through the real connector and indexer and read them back with the harness's own helpers."""
    from agentic_os.knowledge import isolated
    from agentic_os.knowledge.fts_store import FtsStore, StoreLimits
    from agentic_os.sources import IndexingPolicy, LocalFilesConnector, ProposedSource, SourceKind
    from agentic_os.sources_rag import RagIndexer
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(isolated, "build_command", lambda path, limits, timeout: [sys.executable, str(sleeper), path])
    docs = tmp_path / "docs"
    docs.mkdir()
    for i in range(3):
        (docs / ("h%d.pdf" % i)).write_bytes(b"%PDF-1.4\n%" + b"%d" % i)
    (docs / "n.txt").write_text("a pelican ledger\n", encoding="utf-8")
    rag = RagIndexer(db_dir=str(tmp_path / "rag"), db_suffix=".sqlite",
                     rag_factory=lambda p: FtsStore(p, limits=StoreLimits(max_child_kills=1, child_timeout_seconds=0.4)))
    conn = LocalFilesConnector(indexer=rag)
    src = conn.connect_and_scan(ProposedSource(kind=SourceKind.FILES, location=str(docs), indexing_policy=IndexingPolicy.AUTOMATIC), project_id="p", source_id="s")
    st = hx.stats_of([{"stats": dict(src.stats)}])
    assert st["indexed"] == 1 and st["index_children_killed"] == 1 and hx.detail_of(st) == {"run_kill_budget": 2}
    assert st["index_skipped"] == {"limit_exceeded": 3} and len(st["index_skipped_documents"]) == 3
    ok, why = hx.kill_budget_ok(st, 3, run_kills=1)
    assert ok, why
    rag.drop("p", "s")


def test_command_line_and_workflow_wiring():
    import argparse
    with pytest.raises(SystemExit):
        hx.main(["--attach", "http://127.0.0.1:1", "--out", "x"])           # attaching needs the launch code and the pid
    a = argparse.Namespace(sidecar=None, command="python packaging/sidecar_main.py")
    cmd, src = hx.launch_command(a)
    assert cmd[0] == sys.executable and os.path.normpath(cmd[1]) == str(REPO / "packaging" / "sidecar_main.py") and src == str(REPO)      # Windows: mixed separators
    wf = (REPO / ".github" / "workflows" / "desktop-candidate-acceptance.yml").read_text(encoding="utf-8")
    assert 'python packaging/acceptance/hostile_extraction.py --sidecar "$SIDECAR" --out hx-evidence' in wf
    assert "hx-evidence/hostile-extraction.json" in wf
    assert wf.index("hostile_extraction.py") > wf.index("user_context_acceptance.py")


# ── the responsiveness probe reads the reply as the product writes it ───────────────────────────────────────────────────────────
PHRASE = "seventeen gulls"


def test_the_probe_finds_the_phrase_where_the_product_puts_it_not_in_the_apps_own_sentence(tmp_path, monkeypatch):
    """A document answer's ``text`` is only what the app says; the passages are in ``citations``. A probe that looked in ``text`` failed on every case of every installer of
    0.1.10 (found in the first candidate acceptance run), although the app answered at once."""
    from tests._desktop_world import DesktopWorld
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    folder = w.folder("probe docs", {"probe.txt": "The lighthouse keeper logs seventeen gulls every morning.\n"})
    assert w.register(folder).status_code == 200
    reply = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": "how many gulls does the lighthouse keeper log"}).json()
    assert PHRASE not in reply["text"]                                                  # the quotation is not in the app's voice
    assert [c["passage"] for c in reply["citations"]] == ["The lighthouse keeper logs seventeen gulls every morning."]
    assert hx.reply_mentions(reply, PHRASE)
    nothing = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": "what is the weather on Mars"}).json()
    assert "citations" not in nothing and not hx.reply_mentions(nothing, PHRASE)         # the real fallback: no passage, no pass


@pytest.mark.parametrize("reply", [
    None, "", [], {}, [{"text": PHRASE}], PHRASE,
    {"text": "I found no passage about that.", "topic": "Sidekick"},                                       # the real fallback, no citations
    {"error": "model_failed", "detail": PHRASE},                                                           # an error that names the phrase
    {"text": PHRASE, "citations": []},                                                                     # the phrase only in the app's own text
    {"text": "x", "citations": [{"n": 1, "source": "a", "passage": "a different gull count: seven"}]},     # a citation of another passage
    {"text": "x", "citations": [PHRASE], "notes": [PHRASE]},                                               # not a citation record; the phrase elsewhere
    {"text": "x", "citations": {"passage": PHRASE}},                                                       # not a list
])
def test_the_probe_fails_on_a_reply_that_does_not_quote_the_phrase_from_a_citation(reply):
    assert not hx.reply_mentions(reply, PHRASE)


def test_the_probe_passes_only_on_a_cited_passage_with_the_phrase_and_a_probe_of_such_replies_is_not_ok(monkeypatch):
    assert hx.reply_mentions({"text": "x", "citations": [{"n": 1, "passage": "The lighthouse keeper logs seventeen gulls every morning."}]}, PHRASE)
    assert not hx.reply_mentions({"text": "x", "citations": [{"n": 1, "passage": "The lighthouse keeper logs seventeen gulls every morning."}]}, "eighteen gulls")   # another phrase
    replies = iter([{"text": "no passage"}, {}, None])

    class Sc:
        def http(self, *a, **k):
            return 200, {}

        def ask(self, q):
            return next(replies)

    p = hx.Probe(Sc(), "q", PHRASE, every=0.0)
    p.stop_event.set()
    p.stop_event.clear()
    import threading
    orig = p.stop_event.wait
    calls = {"n": 0}

    def wait(t):
        calls["n"] += 1
        if calls["n"] >= 3:
            p.stop_event.set()
        return orig(0)
    p.stop_event.wait = wait
    p.run()
    assert p.answered_ok is False and len(p.answers) == 3                                # a regression cannot pass: the probe records it, and the case fails
