"""Hostile PDFs against the extraction child (pypdf security review of 2026-11-30, packaging/PINS.md pins-17).

Every file here is built in the test from a few lines of Python (nothing binary is committed; the biggest are a few KiB to 18 MiB of
zlib/ASCII85 that expand to tens of MB) and sent through ``extract_isolated``, the product path. The contract under test:

* each ends as a skip with a stable reason (or a normal result), never an exception, within a wall-clock bound;
* the child's peak resident memory stays near the cap (``Limits.max_child_memory_bytes``, 1 GiB) where the host measures it;
* a child that is KILLED (time or memory) is counted against a per-run budget, after which the remaining PDF/DOCX files are skipped
  as ``limit_exceeded`` without starting a process.

Version (decided 2026-11-30): these tests run against the pypdf the lock files pin, 7.2.0, and are deterministic there: no xfail, no xpass.
``test_installed_pypdf_is_the_locked_one`` fails when anything else is installed, so CI can never run this file on another version silently.
What was measured on the older ones is documentation only (pypdf security review, 2026-11-30, macOS arm64, Python 3.12): on 6.19.0 the Flate ``q``
flood grew the child to 5.7 GB (20 s, stopped by the wall clock) and the xref-stream flood took 20 s at 1.1 GB, so there the CHILD IS KILLED
instead of pypdf refusing the file in under 2 s; 6.21.4 and 7.2.0 refuse both in seconds with no kill.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import threading
import time
import zlib
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from agentic_os.knowledge import child_memory, isolated
from agentic_os.knowledge.extract import SKIP_REASONS, Limits
from agentic_os.knowledge.fts_store import FtsStore, StoreLimits
from agentic_os.knowledge.isolated import KillBudget, extract_isolated

import pypdf                                                   # required (tests/test_required_test_dependencies.py): a missing pypdf is a failure, not a skip
REPO = str(Path(__file__).resolve().parent.parent)
MIB = 1024 * 1024
LINUX = sys.platform.startswith("linux")
WALL_BOUND = 25.0
# What the memory cap allows in practice: the parent polls every 0.1 s (plus a `ps` call) and a hostile parser can add ~2 GB/s in between
# (measured peaks against the 1 GiB cap: 1.03 to 1.56 GiB; uncapped, the same inputs reached 1.8 and 5.7 GiB). Linux has no polling:
# RLIMIT_AS (2 x the cap, as address space) is the bound.
PEAK_BOUND = 2048 * MIB


def locked_pypdf_versions() -> Dict[str, str]:
    """{lock file: the pypdf version it pins}, read from packaging/locks (a line ``pypdf==X \\``)."""
    out: Dict[str, str] = {}
    for lock in sorted((Path(REPO) / "packaging" / "locks").glob("requirements-*.lock")):
        m = re.search(r"^pypdf==([0-9][0-9A-Za-z.]*)", lock.read_text(encoding="utf-8"), re.M)
        assert m, f"{lock.name} does not pin pypdf"
        out[lock.name] = m.group(1)
    return out


# ── building hostile files ───────────────────────────────────────────────────────────────────────────────────────────────────────
def zbomb(unit: bytes, total: int, pre: bytes = b"") -> bytes:
    """A zlib stream whose content is ``pre`` then ``unit`` repeated up to ``total`` bytes (tens of KB for tens of MB)."""
    co = zlib.compressobj(6)
    out = bytearray(co.compress(pre))
    block, left = unit * (1 << 19), total
    while left > 0:
        b = block[:min(len(block), left)]
        out += co.compress(b)
        left -= len(b)
    return bytes(out + co.flush())


def a85_z_run(n: int) -> bytes:
    """``n`` ASCII85 ``z`` groups: each decodes to four NUL bytes."""
    return b"z" * n + b"~>"


def assemble(objects: Dict[int, bytes], root: int = 1, prefix: bytes = b"%PDF-1.4\n") -> bytes:
    """A PDF with a classic xref table from {object number: body}; a body that holds a stream is passed complete."""
    out = bytearray(prefix)
    offsets = {}
    for n in sorted(objects):
        offsets[n] = len(out)
        out += b"%d 0 obj\n" % n + objects[n] + b"\nendobj\n"
    size = max(objects) + 1
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for n in range(1, size):
        out += (b"%010d 00000 n \n" % offsets[n]) if n in offsets else b"0000000000 65535 f \n"
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, root, xref)
    return bytes(out)


def stream(data: bytes, entries: bytes = b"") -> bytes:
    return b"<< /Length %d %s >>\nstream\n" % (len(data), entries) + data + b"\nendstream"


FONT = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
RES = b"/Resources << /Font << /F1 3 0 R >> >>"


def one_page(content: bytes, filters: bytes = b"/Filter /FlateDecode") -> Dict[int, bytes]:
    return {1: b"<< /Type /Catalog /Pages 2 0 R >>", 2: b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>", 3: FONT,
            4: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R " + RES + b" >>", 5: stream(content, filters)}


def flate_q_flood() -> bytes:
    """72 KB of file; a 74 MB content stream of ``q`` operators after one visible line (the review's decisive input)."""
    return assemble(one_page(zbomb(b"q\n", 74_000_000, pre=b"BT /F1 12 Tf (visible) Tj ET\n")))


def xref_stream_flood() -> bytes:
    """An xref stream that declares 12 million entries and holds 10.2 million of them, all with the same offset (a 70 KB file)."""
    entries = 12_000_000
    out = bytearray(b"%PDF-1.4\n%......\n")                      # 17 bytes: the objects start at 17
    assert len(out) == 17
    offsets = {}
    for n, body in ((1, b"<< /Type /Catalog /Pages 2 0 R >>"), (2, b"<< /Type /Pages /Kids [] /Count 0 >>")):
        offsets[n] = len(out)
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    data = zbomb(b"\x01\x00\x00\x00\x11\x00\x00", 72_000_000 // 7 * 7)    # type 1, offset 17, generation 0; just under pypdf's 75 MB decode cap
    pos = len(out)
    out += b"3 0 obj\n" + stream(data, b"/Type /XRef /Size %d /Index [0 %d] /W [1 4 2] /Root 1 0 R /Filter /FlateDecode" % (entries, entries)) + b"\nendobj\n"
    out += b"startxref\n%d\n%%%%EOF\n" % pos
    return bytes(out)


def circular_page_tree() -> bytes:
    return assemble({1: b"<< /Type /Catalog /Pages 2 0 R >>", 2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                     3: b"<< /Type /Pages /Parent 2 0 R /Kids [2 0 R 3 0 R] /Count 1 >>"})


def ascii85_z_run() -> bytes:
    """18 MiB of ``z`` (the file stays under the 20 MiB cap) that decode to 72 MB of NULs: pypdf cannot refuse it by size."""
    return assemble(one_page(a85_z_run(18 * MIB), b"/Filter /ASCII85Decode"))


def big_content_stream() -> bytes:
    """A content stream of about 12 MB once decompressed."""
    return assemble(one_page(zbomb(b"q\n", 12_000_000, pre=b"BT /F1 12 Tf (visible) Tj ET\n")))


def shared_stream_500_pages(size: int = 60_000_000) -> bytes:
    """500 pages (the page cap) that all draw ONE 60 MB stream of whitespace: the work multiplies by 500 (upstream treats this as slowness,
    not a defect: it takes the whole clock on 6.19.0, 6.21.4 and 7.2.0 alike)."""
    n = 500
    objs: Dict[int, bytes] = {1: b"<< /Type /Catalog /Pages 2 0 R >>", 3: FONT,
                              4: stream(zbomb(b" ", size, pre=b"BT /F1 12 Tf (visible) Tj ET\n"), b"/Filter /FlateDecode")}
    kids = []
    for i in range(n):
        pid = 5 + i
        kids.append(b"%d 0 R" % pid)
        objs[pid] = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R " + RES + b" >>"
    objs[2] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % n
    return assemble(objs)


# ── running a case: the product path, in a fresh interpreter, so the child's peak memory is measured per case ───────────────────────
_DRIVER = textwrap.dedent("""
    import json, resource, sys, time
    sys.path.insert(0, sys.argv[1])
    from agentic_os.knowledge.extract import Limits
    from agentic_os.knowledge.isolated import KillBudget, extract_isolated
    budget = KillBudget(3)
    t = time.monotonic()
    r = extract_isolated(sys.argv[2], Limits(), float(sys.argv[3]), budget=budget)
    el = time.monotonic() - t
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    print(json.dumps({"status": r.status, "reason": r.reason, "chars": len(r.text), "seconds": el, "peak": peak, "kills": budget.kills}))
    """)


def run_case(path: Path, timeout: float = isolated.DEFAULT_TIMEOUT) -> dict:
    if sys.platform == "win32":                                  # no RUSAGE_CHILDREN: measure only the outcome and the time
        t = time.monotonic()
        budget = KillBudget(3)
        r = extract_isolated(str(path), Limits(), timeout, budget=budget)
        return {"status": r.status, "reason": r.reason, "chars": len(r.text), "seconds": time.monotonic() - t, "peak": None, "kills": budget.kills}
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1"}
    p = subprocess.run([sys.executable, "-c", _DRIVER, REPO, str(path), str(timeout)], capture_output=True, text=True, timeout=120, env=env)
    assert p.returncode == 0, p.stderr[-2000:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def assert_bounded(res: dict, wall: float = WALL_BOUND) -> None:
    ok_or_skip = res["status"] == "ok" or (res["status"] == "skipped" and res["reason"] in SKIP_REASONS)
    assert ok_or_skip, res
    assert res["seconds"] <= wall, res
    if res["peak"] is not None:
        assert res["peak"] <= PEAK_BOUND, f"peak {res['peak'] / MIB:.0f} MiB > {PEAK_BOUND / MIB:.0f} MiB: {res}"


@pytest.fixture(scope="module")
def corpus(tmp_path_factory) -> Dict[str, Path]:
    d = tmp_path_factory.mktemp("hostile")
    files = {"flate_q_flood": flate_q_flood(), "xref_stream_flood": xref_stream_flood(), "circular_page_tree": circular_page_tree(),
             "ascii85_z_run": ascii85_z_run(), "big_content_stream": big_content_stream()}
    out = {}
    for name, data in files.items():
        out[name] = d / f"{name}.pdf"
        out[name].write_bytes(data)
    assert out["flate_q_flood"].stat().st_size < 200_000 and out["xref_stream_flood"].stat().st_size < 200_000
    assert out["ascii85_z_run"].stat().st_size < Limits().max_file_bytes
    return out


# ── the hostile inputs ─────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["flate_q_flood", "xref_stream_flood", "circular_page_tree", "ascii85_z_run", "big_content_stream"])
def test_each_hostile_pdf_ends_as_a_skip_within_bounds(corpus, name):
    res = run_case(corpus[name])
    assert_bounded(res)
    if name == "circular_page_tree":
        assert res["status"] == "skipped" and res["reason"] in ("malformed", "no_text_layer")
    if name == "ascii85_z_run" and child_memory.polling_applies():     # 1.8 GB of resident memory in under a second on every pypdf version: only the cap stops it
        assert (res["status"], res["reason"], res["kills"]) == ("skipped", "limit_exceeded", 1), res


def test_installed_pypdf_is_the_locked_one():
    """The tests below describe pypdf 7.2.0. Every lock pins the same version, and it is the one installed (CI installs the lock with hashes)."""
    locks = locked_pypdf_versions()
    assert set(locks) == {"requirements-linux.lock", "requirements-macos.lock", "requirements-windows.lock"}, locks
    assert set(locks.values()) == {pypdf.__version__}, f"installed pypdf {pypdf.__version__}, locks pin {locks}: install the lock before running this file"
    assert pypdf.__version__ == "7.2.0"       # the version the expectations below were measured on; change both together


@pytest.mark.parametrize("name", ["flate_q_flood", "xref_stream_flood"])
def test_pypdf_7_2_0_bounds_the_input_itself_without_a_kill(corpus, name):
    """The two inputs that were stopped only by the clock on 6.19.0 (5.7 GB, and 20 s at 1.1 GB): the locked pypdf refuses them in
    seconds, with no child killed."""
    res = run_case(corpus[name])
    assert_bounded(res)
    assert res["kills"] == 0, res
    assert res["seconds"] < 12 and res["status"] == "skipped" and res["reason"] in ("malformed", "no_text_layer"), res


def test_500_pages_sharing_one_stream_is_bounded_by_the_clock(tmp_path):
    """CPU burn on every pypdf version (upstream does not treat slowness as a defect): only the wall-clock kill bounds it, and the kill counts."""
    f = tmp_path / "shared.pdf"
    f.write_bytes(shared_stream_500_pages())
    res = run_case(f, timeout=5.0)                                # a shorter clock than the product's 20 s keeps the test quick; the mechanism is the same
    assert_bounded(res, wall=WALL_BOUND)
    assert (res["status"], res["reason"]) == ("skipped", "limit_exceeded") and res["kills"] == 1, res
    assert res["seconds"] < 5 + 6


# ── the per-run budget of killed children ──────────────────────────────────────────────────────────────────────────────────────
def _sleeper(monkeypatch, tmp_path):
    script = tmp_path / "sleeper.py"
    script.write_text("import time\ntime.sleep(600)\n")
    monkeypatch.setattr(isolated, "build_command", lambda path, limits, timeout: [sys.executable, str(script), path])


def test_a_run_stops_starting_children_after_the_kill_budget(tmp_path, monkeypatch):
    _sleeper(monkeypatch, tmp_path)
    root = tmp_path / "docs"
    root.mkdir()
    for i in range(8):
        (root / f"h{i}.pdf").write_bytes(b"%PDF-1.4\n%" + b"%d" % i)       # distinct content: a repeated file is a different mechanism (a known killer)
    (root / "note.md").write_text("an ordinary note about pelicans\n", encoding="utf-8")
    store = FtsStore(str(tmp_path / "idx" / "s.sqlite"), limits=StoreLimits(max_child_kills=2, child_timeout_seconds=0.7))
    t = time.monotonic()
    rep = store.index_files(str(root), sorted(str(p) for p in root.iterdir()))
    took = time.monotonic() - t
    assert took < 8, took                                          # 2 kills of 0.7 s, not 8
    assert rep["skipped_by_reason"] == {"limit_exceeded": 8}       # the two killed and the six refused, all with the stable reason
    assert rep["extraction_children_killed"] == 2 and rep["skipped_after_kill_budget"] == 6
    assert rep["files"] == 1                                       # the plain text file is still indexed (it never needs a child)
    store.close()


def test_the_budget_object_counts_only_kills_and_zero_means_unlimited(tmp_path, monkeypatch):
    _sleeper(monkeypatch, tmp_path)
    b = KillBudget(1)
    f = tmp_path / "f.pdf"
    f.write_bytes(b"%PDF-1.4\n")
    assert extract_isolated(str(f), timeout=0.5, budget=b).reason == "limit_exceeded" and b.kills == 1 and b.exhausted
    t = time.monotonic()
    assert extract_isolated(str(f), timeout=30, budget=b).reason == "limit_exceeded" and time.monotonic() - t < 1 and b.refused == 1
    assert not KillBudget(0).exhausted
    monkeypatch.setattr(isolated, "build_command", lambda path, limits, timeout: [sys.executable, "-c", "import sys; sys.exit(3)"])
    other = tmp_path / "g.pdf"                                     # (f is remembered as a file that killed a child: extraction_guard.py)
    other.write_bytes(b"%PDF-1.4\n%other")
    fresh = KillBudget(1)
    assert extract_isolated(str(other), timeout=30, budget=fresh).reason == "malformed" and fresh.kills == 0     # a crash is not a kill


def test_an_ordinary_run_reports_nothing_extra(tmp_path):
    (tmp_path / "a.md").write_text("pelican ledger\n", encoding="utf-8")
    store = FtsStore(str(tmp_path / "i" / "s.sqlite"))
    rep = store.index_files(str(tmp_path), [str(tmp_path / "a.md")])
    assert "extraction_children_killed" not in rep and rep["files"] == 1
    store.close()


# ── the memory cap ───────────────────────────────────────────────────────────────────────────────────────────────────────────
class _FakeProc:
    def __init__(self, alive_polls: int):
        self.pid, self._n = 1, alive_polls

    def poll(self):
        self._n -= 1
        return None if self._n >= 0 else 0


class _Guard(child_memory.MemoryGuard):
    def __init__(self, cap, readings):
        super().__init__(cap)
        self.readings = list(readings)

    def usage(self, pid):
        return self.readings.pop(0) if self.readings else None


def test_the_watcher_calls_back_once_when_usage_passes_the_cap_and_stops():
    seen: List[int] = []
    child_memory.watch(_FakeProc(100), _Guard(100, [10, 50, 100, 101, 5000]), seen.append, threading.Event(), interval=0)
    assert seen == [101]                                            # strictly above the cap, once, then the loop ends


def test_the_watcher_does_nothing_for_a_child_that_ends_or_an_unknown_reading():
    seen: List[int] = []
    child_memory.watch(_FakeProc(2), _Guard(100, [1, None, 9999]), seen.append, threading.Event(), interval=0)
    assert seen == []
    stop = threading.Event()
    stop.set()
    child_memory.watch(_FakeProc(100), _Guard(100, [9999]), seen.append, stop, interval=0)
    assert seen == []


@pytest.mark.skipif(not child_memory.polling_applies() or sys.platform == "win32", reason="the ps-based reader is for macOS and other non-Linux POSIX")
def test_a_child_that_allocates_is_killed_by_the_polling_and_the_group_reading_sees_it():
    code = "import time\nx = []\nwhile True:\n    x.append(bytearray(32 * 1024 * 1024))\n    time.sleep(0.02)\n"
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    guard = child_memory.MemoryGuard(300 * MIB)
    hit: List[int] = []
    stop = threading.Event()
    t = threading.Thread(target=child_memory.watch, args=(proc, guard, lambda used: (hit.append(used), isolated._kill(proc)), stop))
    started = time.monotonic()
    t.start()
    try:
        proc.wait(timeout=30)
    finally:
        stop.set()
        t.join(timeout=5)
        isolated._kill(proc)
    assert hit and 300 * MIB < hit[0] < 300 * MIB + 700 * MIB, hit      # noticed above the cap, not wildly above it
    assert proc.returncode is not None and proc.returncode < 0 and time.monotonic() - started < 30


@pytest.mark.skipif(not child_memory.polling_applies() or sys.platform == "win32", reason="polling is the cap only off Linux; Windows has its own path")
def test_extract_isolated_skips_a_child_over_the_cap_as_limit_exceeded_and_spends_the_budget(tmp_path, monkeypatch):
    script = tmp_path / "hog.py"
    script.write_text("import time\nx = []\nwhile True:\n    x.append(bytearray(16 * 1024 * 1024))\n    time.sleep(0.01)\n")
    monkeypatch.setattr(isolated, "build_command", lambda path, limits, timeout: [sys.executable, str(script), path])
    budget = KillBudget(3)
    t = time.monotonic()
    res = extract_isolated(str(tmp_path / "f.pdf"), Limits(max_child_memory_bytes=200 * MIB), timeout=30, budget=budget)
    assert (res.status, res.reason) == ("skipped", "limit_exceeded") and budget.kills == 1 and time.monotonic() - t < 20


def test_the_cap_is_a_limit_and_reaches_the_child_as_twice_the_address_space():
    lim = Limits()
    assert lim.max_child_memory_bytes == 1024 * MIB and isolated.child_address_space_bytes(lim) == 2048 * MIB
    cmd = isolated.build_command("a.pdf", Limits(max_child_memory_bytes=300 * MIB), 20.0)
    assert cmd[cmd.index("--mem") + 1] == str(600 * MIB)
    assert Limits.from_dict(lim.to_dict()) == lim and Limits.from_dict({"max_child_memory_bytes": 5}).max_child_memory_bytes == 5
    assert Limits.from_dict({"max_child_memory_bytes": -1}).max_child_memory_bytes == 1024 * MIB


def test_windows_job_object_structures_have_the_win32_layout_on_every_host():
    """The Windows code cannot run here: at least the ctypes layouts it hands to the kernel are checked against the documented sizes (x64)."""
    import ctypes
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        pytest.skip("sizes below are the 64-bit ones")
    st = child_memory._win_structures()
    assert ctypes.sizeof(st.JOBOBJECT_EXTENDED_LIMIT_INFORMATION) == 144
    assert ctypes.sizeof(st.PROCESS_MEMORY_COUNTERS) == 72
    assert st.JOBOBJECT_EXTENDED_LIMIT_INFORMATION.ProcessMemoryLimit.offset == 112
    assert st.JOBOBJECT_EXTENDED_LIMIT_INFORMATION.PeakProcessMemoryUsed.offset == 128
    assert st.JOBOBJECT_EXTENDED_LIMIT_INFORMATION.BasicLimitInformation.offset == 0


def test_the_guard_never_raises_off_windows_and_attach_is_a_no_op():
    g = child_memory.MemoryGuard(100 * MIB)
    g.attach(os.getpid())
    assert g.job_active is False
    g.close()
    assert child_memory.MemoryGuard(0).enabled is False
