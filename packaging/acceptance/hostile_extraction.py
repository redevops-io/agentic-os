#!/usr/bin/env python3
"""Hostile-document acceptance of the extraction path, against an INSTALLED (frozen) sidecar or a source checkout, on macOS, Windows and Linux.

    python3 packaging/acceptance/hostile_extraction.py --sidecar PATH_TO_redevops-sidecar[.exe] --out DIR
    python3 packaging/acceptance/hostile_extraction.py --command "python packaging/sidecar_main.py" --out DIR      # a source checkout
    python3 packaging/acceptance/hostile_extraction.py --attach http://127.0.0.1:PORT --launch-code CODE --pid PID --out DIR   # a running app

Standard library only. It builds a compact hostile corpus in code (the same cases as tests/test_knowledge_hostile_inputs.py), registers each case
as a folder through the real HTTP API as the person would, and measures, per case: wall time, the skip reason the report gives, the PEAK MEMORY of
the extraction child tree (sampled: ``ps`` on macOS and Linux, the Toolhelp and PSAPI calls through ctypes on Windows), and whether any
process of that tree is still alive afterwards (never killed by name: the harness only looks, and compares pids it saw). Then it asserts
the limits, the per-run kill budget (3), the process-wide limits of agentic_os/knowledge/extraction_guard.py (at most 2 children at once, a
rolling ledger of kills across ALL registrations, a file that killed a child is not run again, one pass per index at a time), explicit
reporting of skipped documents, that the app stays responsive and that an ordinary document registered afterwards is searchable.

Which processes count as extraction: a process below the sidecar (by parent id) counts only if it was not created before its parent (a parent
id outlives its process on Windows, so an older process can seem to be a child) and runs the sidecar's own executable (the extraction worker is
the sidecar re-executing itself). A process whose creation time or executable the OS does not tell is kept, so an unknown cannot hide an
orphan. Every process left out is listed in the result ("excluded_processes"), and when a process is reported as left over, the whole process
table (pid, parent, creation time, executable name; never a command line) is recorded ("orphan_snapshots"). Two controls keep the filter from
passing everything: XP-0 makes the installed binary's own extraction worker a real orphan and requires it to be reported, and every case
requires that the sampler saw the extraction child at all.

Three sidecar processes are started in throwaway profiles (nothing of the real user is read or written), each stopped by its own handle:

  1. default configuration (20 s clock): one registration per hostile case, with probes of /api/desktop and Sidekick during each;
  2. ``AOS_EXTRACT_TIMEOUT_SECONDS`` and ``AOS_EXTRACT_MAX_KILLS=4``: the per-run budget, then repeated registrations of one folder;
  3. the same configuration, fresh: 20 concurrent registrations of 20 hostile folders.
  (The shorter clock only bounds this harness's own run time; the limits being tested are the same code. Attached to a running app the
  configuration cannot be changed, so phases 2 and 3 are reported as skipped and counted as failures unless --allow-skip names them.)

The result is DIR/hostile-extraction.json: {platform, python, pypdf, ..., cases: [{name, seconds, peak_bytes, reason, kills, orphans, recovered}],
checks: [{id, ok, detail}]}; the exit status is 0 only if every check passed. A check that cannot run here says why and counts as a failure
unless --allow-skip names it. Bounds (documented slack): time <= the child clock + TIME_SLACK; peak memory <= twice the 1 GiB cap + MEM_SLACK
(the cap is held by a poll every 0.1 s on macOS and Windows, which a parser that allocates about 2 GB/s overshoots; RLIMIT_AS on Linux is twice
the cap as address space).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

MIB = 1024 * 1024
CAP_BYTES = 1024 * MIB                      # Limits.max_child_memory_bytes
MEM_SLACK = 256 * MIB
PEAK_BOUND = 2 * CAP_BYTES + MEM_SLACK
TIME_SLACK = 15.0                           # process start (a frozen one-file build unpacks itself), the polling interval, the kill, the scan
DEFAULT_CLOCK = 20.0
RESPONSE_BOUND = 8.0                        # seconds: GET /api/desktop and a Sidekick answer while a hostile file is being read
RUN_KILLS, PROCESS_KILLS, MAX_CHILDREN = 3, 4, 2
LINUX = sys.platform.startswith("linux")
WINDOWS = os.name == "nt"
MAC = sys.platform == "darwin"

RESULTS: List[Dict[str, Any]] = []
CASES: List[Dict[str, Any]] = []
SKIPPED_IDS: Set[str] = set()
ORPHAN_SNAPSHOTS: List[Dict[str, Any]] = []
EXCLUDED: Dict[str, Dict[str, Any]] = {}                    # processes below the sidecar by parent id that were not counted, with the reason


def check(cid: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append({"id": cid, "ok": bool(ok), "detail": str(detail)[:500]})
    print(("PASS " if ok else "FAIL ") + cid + ((" - " + str(detail)[:200]) if detail else ""), flush=True)
    return bool(ok)


def skip_check(cid: str, why: str) -> None:
    SKIPPED_IDS.add(cid)
    RESULTS.append({"id": cid, "ok": False, "skipped": True, "detail": why})
    print("SKIP " + cid + " - " + why, flush=True)


# ── the hostile corpus: PDFs built in code (same cases as tests/test_knowledge_hostile_inputs.py) ───────────────────────────────────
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


def assemble(objects: Dict[int, bytes], root: int = 1, prefix: bytes = b"%PDF-1.4\n") -> bytes:
    """A PDF with a classic xref table from {object number: body}."""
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
    """72 KB of file; a 74 MB content stream of ``q`` operators after one visible line."""
    return assemble(one_page(zbomb(b"q\n", 74_000_000, pre=b"BT /F1 12 Tf (visible) Tj ET\n")))


def xref_stream_flood() -> bytes:
    """An xref stream that declares 12 million entries and holds 10.2 million of them, all with the same offset (a 70 KB file)."""
    entries = 12_000_000
    out = bytearray(b"%PDF-1.4\n%......\n")
    offsets = {}
    for n, body in ((1, b"<< /Type /Catalog /Pages 2 0 R >>"), (2, b"<< /Type /Pages /Kids [] /Count 0 >>")):
        offsets[n] = len(out)
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    data = zbomb(b"\x01\x00\x00\x00\x11\x00\x00", 72_000_000 // 7 * 7)
    pos = len(out)
    out += b"3 0 obj\n" + stream(data, b"/Type /XRef /Size %d /Index [0 %d] /W [1 4 2] /Root 1 0 R /Filter /FlateDecode" % (entries, entries)) + b"\nendobj\n"
    out += b"startxref\n%d\n%%%%EOF\n" % pos
    return bytes(out)


def circular_page_tree() -> bytes:
    return assemble({1: b"<< /Type /Catalog /Pages 2 0 R >>", 2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                     3: b"<< /Type /Pages /Parent 2 0 R /Kids [2 0 R 3 0 R] /Count 1 >>"})


def ascii85_z_run() -> bytes:
    """18 MiB of ``z`` (the file stays under the 20 MiB cap) that decode to 72 MB of NULs: only the memory cap stops it."""
    return assemble(one_page(b"z" * (18 * MIB) + b"~>", b"/Filter /ASCII85Decode"))


def big_content_stream() -> bytes:
    """A content stream of about 12 MB once decompressed."""
    return assemble(one_page(zbomb(b"q\n", 12_000_000, pre=b"BT /F1 12 Tf (visible) Tj ET\n")))


def shared_stream_500_pages(size: int = 60_000_000) -> bytes:
    """500 pages (the page cap) that all draw ONE 60 MB stream of whitespace: the work multiplies by 500; only the wall-clock kill bounds it.
    ``size`` makes distinct files of the same kind (a file that killed a child is remembered by its content)."""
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


def ordinary_pdf(pages: Sequence[str]) -> bytes:
    """A small, valid PDF with real text on each page."""
    objs: Dict[int, bytes] = {1: b"<< /Type /Catalog /Pages 2 0 R >>", 3: FONT}
    kids = []
    for i, text in enumerate(pages):
        page, content = 4 + 2 * i, 5 + 2 * i
        kids.append(b"%d 0 R" % page)
        objs[page] = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R " % content + RES + b" >>"
        objs[content] = stream(("BT /F1 12 Tf 72 720 Td (%s) Tj ET" % text).encode("latin-1"))
    objs[2] = b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % len(pages)
    return assemble(objs)


def ordinary_docx(path: str, paragraphs: Sequence[str]) -> None:
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    body = "".join("<w:p><w:r><w:t>%s</w:t></w:r></w:p>" % p for p in paragraphs)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="xml" ContentType="application/xml"/></Types>')
        z.writestr("word/document.xml", '<?xml version="1.0"?><w:document %s><w:body>%s</w:body></w:document>' % (ns, body))


# The six hostile cases: name -> (builder, reasons the report may give, kills expected where the cap is held by polling, kills expected elsewhere)
LIMIT = {"limit_exceeded"}
SKIP_PARSE = {"malformed", "no_text_layer"}
CASE_TABLE: Dict[str, Dict[str, Any]] = {
    "flate_q_flood": {"build": flate_q_flood, "reasons": SKIP_PARSE, "kills": (0, 0)},
    "xref_stream_flood": {"build": xref_stream_flood, "reasons": SKIP_PARSE, "kills": (0, 0)},
    "circular_page_tree": {"build": circular_page_tree, "reasons": SKIP_PARSE, "kills": (0, 0)},
    # 1.8 GB resident in under a second: only the memory cap ends it. Polling (macOS) kills the child; Linux's RLIMIT_AS makes the child answer
    # limit_exceeded itself; on Windows either the Job Object (the child answers) or the polling (a kill) ends it.
    "ascii85_z_run": {"build": ascii85_z_run, "reasons": LIMIT, "reasons_linux": LIMIT | SKIP_PARSE, "kills": (0, 1), "kills_linux": (0, 0), "kills_windows": (0, 1), "kills_mac": (1, 1)},
    "big_content_stream": {"build": big_content_stream, "reasons": {"ok"} | SKIP_PARSE | LIMIT, "kills": (0, 0)},
    "shared_stream_500_pages": {"build": shared_stream_500_pages, "reasons": LIMIT, "kills": (1, 1), "clock": True},
}


def write_case(folder: str, name: str) -> str:
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name + ".pdf")
    with open(path, "wb") as f:
        f.write(CASE_TABLE[name]["build"]())
    return path


def slow_variants(folder: str, n: int, tag: str = "") -> List[str]:
    """``n`` distinct PDFs that burn the whole clock (500 pages sharing one stream, a different size each)."""
    os.makedirs(folder, exist_ok=True)
    paths = []
    for i in range(n):
        p = os.path.join(folder, "slow%02d.pdf" % i)
        with open(p, "wb") as f:
            f.write(shared_stream_500_pages(60_000_000 - 1000 * (i + 1) - (zlib.crc32(tag.encode()) % 997)))
        paths.append(p)
    return paths


def ordinary_files(folder: str, tag: str = "x") -> Dict[str, str]:
    """A text file, a PDF and a DOCX with a phrase each that a search can find; returns {file name: phrase}."""
    os.makedirs(folder, exist_ok=True)
    phrases = {"harbour-%s.txt" % tag: "pelican ledger lists forty crates", "manifest-%s.pdf" % tag: "quokka manifest is signed by the customer",
               "handbook-%s.docx" % tag: "otter covenant needs two approvers"}
    with open(os.path.join(folder, "harbour-%s.txt" % tag), "w", encoding="utf-8") as f:
        f.write("The harbour %s.\n" % phrases["harbour-%s.txt" % tag])
    with open(os.path.join(folder, "manifest-%s.pdf" % tag), "wb") as f:
        f.write(ordinary_pdf(["cover", "page two: the %s" % phrases["manifest-%s.pdf" % tag]]))
    ordinary_docx(os.path.join(folder, "handbook-%s.docx" % tag), ["Handbook", "Refunds above 500: the %s." % phrases["handbook-%s.docx" % tag]])
    return phrases


# ── process observation: look, never kill ───────────────────────────────────────────────────────────────────────────────────────
class Proc:
    __slots__ = ("pid", "ppid", "name", "rss", "commit", "zombie", "created", "image")

    def __init__(self, pid: int, ppid: int, name: str, rss: Optional[int] = None, commit: Optional[int] = None, zombie: bool = False,
                 created: Optional[float] = None, image: str = ""):
        self.pid, self.ppid, self.name, self.rss, self.commit, self.zombie = pid, ppid, name, rss, commit, zombie
        # created: when the process started, on a clock that is the same for every process of ONE operating system (Linux: ticks since boot;
        # macOS: seconds since the epoch; Windows: FILETIME). None: not read or not told. image: the executable's file name, "" if unknown.
        self.created, self.image = created, image

    def __repr__(self) -> str:
        return "Proc(%d<-%d %s rss=%s)" % (self.pid, self.ppid, self.name, self.rss)


def parse_ps(text: str) -> Dict[int, Proc]:
    """Output of ``ps -axo pid=,ppid=,stat=,rss=,command=`` (rss in KiB) -> {pid: Proc}. A process in state Z is dead and not yet reaped by its parent."""
    out: Dict[int, Proc] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) >= 4 and parts[0].isdigit() and parts[1].isdigit() and parts[3].isdigit():
            out[int(parts[0])] = Proc(int(parts[0]), int(parts[1]), parts[4] if len(parts) > 4 else "", int(parts[3]) * 1024, zombie=parts[2].startswith("Z"))
    return out


def parse_proc_stat(pid: int, stat_text: str, cmdline: bytes, page_size: int) -> Optional[Proc]:
    """One Linux ``/proc/PID/stat`` (the command name may hold spaces and parentheses: the LAST ``)`` ends it) and ``cmdline`` -> Proc.
    An empty command line (a zombie, a kernel thread) is shown as ``(comm)``, like macOS."""
    try:
        lp, rp = stat_text.index("("), stat_text.rindex(")")
        rest = stat_text[rp + 2:].split()
        state, ppid, rss_pages = rest[0], int(rest[1]), int(rest[21])
        started = int(rest[19])                                 # field 22, starttime: clock ticks since boot
    except (ValueError, IndexError):
        return None
    cmd = cmdline.replace(b"\0", b" ").decode("utf-8", "replace").strip() or "(%s)" % stat_text[lp + 1:rp]
    return Proc(pid, ppid, cmd, rss_pages * page_size, zombie=state.startswith("Z"), created=started)


def snapshot_proc() -> Dict[int, Proc]:
    """Linux: read /proc directly (a minimal container may have no ``ps``)."""
    page = os.sysconf("SC_PAGE_SIZE")
    out: Dict[int, Proc] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name, "rb") as f:
                st = f.read().decode("utf-8", "replace")
            with open("/proc/%s/cmdline" % name, "rb") as f:
                cmd = f.read()
        except OSError:                                        # it ended while we looked
            continue
        p = parse_proc_stat(int(name), st, cmd, page)
        if p is not None:
            out[p.pid] = p
    return out


def _win_structs():                                            # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
    return ctypes, wintypes, PROCESSENTRY32W, PROCESS_MEMORY_COUNTERS


def snapshot() -> Dict[int, Proc]:
    """Every process: pid, parent, name; on POSIX also resident bytes (Windows: memory is read per pid by ``win_memory``)."""
    if LINUX and os.path.isdir("/proc/self"):
        procs = snapshot_proc()
        if not procs:
            raise OSError("/proc listed no process")
        return procs
    if not WINDOWS:
        ps = "/bin/ps" if os.path.exists("/bin/ps") else "ps"
        out = subprocess.run([ps, "-axo", "pid=,ppid=,stat=,rss=,command="], stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True).stdout
        procs = parse_ps(out.decode("utf-8", "replace"))
        if not procs:
            raise OSError("ps returned no process the harness could read")           # a measurement that sees nothing must fail, not pass
        return procs
    ctypes, wintypes, ENTRY, _PMC = _win_structs()             # pragma: no cover - Windows only
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype, k.CreateToolhelp32Snapshot.argtypes = ctypes.c_void_p, [wintypes.DWORD, wintypes.DWORD]
    k.Process32FirstW.restype = k.Process32NextW.restype = wintypes.BOOL
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ENTRY)]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)                  # TH32CS_SNAPPROCESS
    if snap in (None, ctypes.c_void_p(-1).value):
        raise OSError("CreateToolhelp32Snapshot failed")
    out = {}
    try:
        e = ENTRY()
        e.dwSize = ctypes.sizeof(e)
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = Proc(int(e.th32ProcessID), int(e.th32ParentProcessID), e.szExeFile)
            ok = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    return out


def win_memory(pid: int) -> Tuple[Optional[int], Optional[int]]:   # pragma: no cover - Windows only
    """(working set, commit) of one process in bytes, or (None, None)."""
    ctypes, wintypes, _E, PMC = _win_structs()
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype, k.OpenProcess.argtypes = ctypes.c_void_p, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    k.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k.OpenProcess(0x1000, False, pid)                      # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None, None
    try:
        pmc = PMC()
        pmc.cb = ctypes.sizeof(pmc)
        if k.K32GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return int(pmc.WorkingSetSize), int(pmc.PagefileUsage)
        return None, None
    finally:
        k.CloseHandle(h)


def image_name(path: str) -> str:
    """The file name of an executable path, lower-cased, without the " (deleted)" Linux adds after a replaced file."""
    name = os.path.basename(path.replace("\\", "/")).lower()
    return name[:-len(" (deleted)")] if name.endswith(" (deleted)") else name


def parse_bsdinfo(raw: bytes) -> Optional[float]:
    """macOS ``struct proc_bsdinfo`` (136 bytes; sys/proc_info.h) -> the start time in seconds since the epoch."""
    if len(raw) < 136:
        return None
    sec, usec = struct.unpack_from("<QQ", raw, 120)            # pbi_start_tvsec, pbi_start_tvusec
    return sec + usec / 1e6 if sec else None


def _mac_identity(pid: int) -> Tuple[Optional[float], str]:    # pragma: no cover - macOS only
    import ctypes
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    lib.proc_pidinfo.restype, lib.proc_pidinfo.argtypes = ctypes.c_int, [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidpath.restype, lib.proc_pidpath.argtypes = ctypes.c_int, [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    info = ctypes.create_string_buffer(136)
    created = parse_bsdinfo(info.raw) if lib.proc_pidinfo(pid, 3, 0, info, 136) == 136 else None   # 3: PROC_PIDTBSDINFO
    path = ctypes.create_string_buffer(4096)
    n = lib.proc_pidpath(pid, path, 4096)
    return created, image_name(path.raw[:n].decode("utf-8", "replace")) if n > 0 else ""


def _win_created(pid: int) -> Optional[float]:                 # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype, k.OpenProcess.argtypes = ctypes.c_void_p, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.GetProcessTimes.restype = wintypes.BOOL
    k.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k.OpenProcess(0x1000, False, pid)                      # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(h, *[ctypes.byref(t) for t in times]):
            return None
        return float((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    finally:
        k.CloseHandle(h)


def identify(pids: Iterable[int], procs: Dict[int, Proc]) -> None:
    """Fill ``created`` and ``image`` of these processes where the OS tells them (read only for the pids asked about)."""
    for pid in pids:
        p = procs.get(pid)
        if p is None or (p.created is not None and p.image):
            continue
        try:
            if WINDOWS:                                        # pragma: no cover - Windows only
                p.image = p.image or image_name(p.name)        # the Toolhelp entry's own executable name
                p.created = p.created if p.created is not None else _win_created(pid)
            elif LINUX:
                p.image = p.image or image_name(os.readlink("/proc/%d/exe" % pid))
            elif MAC:
                created, image = _mac_identity(pid)
                p.created, p.image = p.created if p.created is not None else created, p.image or image
        except OSError:                                        # it ended while we looked, or it is another user's: stays unknown
            pass


def born_before(child: Proc, parent: Optional[Proc]) -> bool:
    """True when the OS says ``child`` started before ``parent`` did: then the parent id is stale and ``child`` is not its child."""
    return parent is not None and child.created is not None and parent.created is not None and child.created < parent.created


def linked(root: int, procs: Dict[int, Proc]) -> Set[int]:
    """Every pid reachable from ``root`` by parent id alone (what ``identify`` is asked about before the rules are applied)."""
    kids: Dict[int, List[int]] = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p.pid)
    out: Set[int] = set()
    todo = list(kids.get(root, []))
    while todo:
        pid = todo.pop()
        if pid in out or pid == root:
            continue
        out.add(pid)
        todo.extend(kids.get(pid, []))
    return out


def descendants(root: int, procs: Dict[int, Proc], excluded: Optional[Dict[int, str]] = None) -> Set[int]:
    """The pids below ``root`` (not root itself), following parent links; cycle-safe (a stale parent id on Windows can point anywhere).
    A process that started before its parent is not its child: it and what hangs below it are left out (and named in ``excluded``)."""
    kids: Dict[int, List[int]] = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p.pid)
    out: Set[int] = set()
    todo = [(pid, root) for pid in kids.get(root, [])]
    while todo:
        pid, parent = todo.pop()
        if pid in out or pid == root:
            continue
        if pid in procs and born_before(procs[pid], procs.get(parent)):
            if excluded is not None:
                excluded[pid] = "started before its parent %d: the parent id is stale" % parent
            continue
        out.add(pid)
        todo.extend((kid, pid) for kid in kids.get(pid, []))
    return out


HELPERS = frozenset({"ps", "taskkill", "taskkill.exe", "conhost.exe"})      # short-lived tools the sidecar itself starts to watch and to kill a child


def is_helper(p: Proc) -> bool:
    """``ps`` (the memory poll of child_memory.py on macOS), ``taskkill`` (the kill on Windows) are children of the sidecar but not extraction,
    and neither is a process that is only half made or half gone.
    (A process that has ended and is waiting to be reaped is a zombie: not alive, and left out of the tree by ``extraction_tree``.)"""
    if p.name.startswith("(") and p.name.endswith(")"):        # macOS shows a process that has just been forked, or that is exiting, as "(name)"
        return True
    first = p.name.split(None, 1)[0] if p.name else ""
    return os.path.basename(first.replace("\\", "/")).lower() in HELPERS or p.name.lower() in HELPERS


def extraction_tree(root: int, procs: Dict[int, Proc], baseline: Set[int], extra_images: Iterable[str] = (),
                    excluded: Optional[Dict[int, str]] = None) -> Set[int]:
    """What belongs to extraction right now: everything below the sidecar that was not already running when the case began (the sidecar's own
    bootloader/worker pair and long-lived helpers are the baseline), without the short-lived tools it uses to watch and kill a child. It must
    also run the sidecar's own executable (``root``'s image, or one of ``extra_images``); an unknown image is kept."""
    allowed = {i for i in [procs[root].image if root in procs else ""] + [image_name(x) for x in extra_images] if i}
    out: Set[int] = set()
    for pid in descendants(root, procs, excluded) - baseline:
        p = procs.get(pid)
        if p is None or is_helper(p) or p.zombie:
            continue
        if allowed and p.image and p.image not in allowed:
            if excluded is not None:
                excluded[pid] = "runs %s, which is neither the sidecar nor its worker (%s)" % (p.image, ", ".join(sorted(allowed)))
            continue
        out.add(pid)
    return out


def process_table(procs: Dict[int, Proc]) -> List[Dict[str, Any]]:
    """The evidence snapshot: pid, parent, creation time and executable name of every process. No command line (it may hold paths or secrets)."""
    identify(list(procs), procs)
    return [{"pid": p.pid, "ppid": p.ppid, "created": p.created, "image": p.image or "(not told)", "zombie": p.zombie}
            for p in sorted(procs.values(), key=lambda x: x.pid)]


def top_level(tree: Set[int], procs: Dict[int, Proc]) -> List[int]:
    """The children of the sidecar itself: members of the tree whose parent is not in the tree (a one-file build has two processes per child)."""
    return sorted(pid for pid in tree if pid in procs and procs[pid].ppid not in tree)


def survivors(seen: Dict[int, str], procs: Dict[int, Proc], born: Optional[Dict[int, float]] = None) -> List[str]:
    """Pids this harness saw in the extraction tree that are still alive and still look like the same process (pid reuse: the name is compared,
    and the creation time where both are known). The parent id is NOT compared: an orphan has lost its parent and is still an orphan."""
    out = []
    for pid, name in seen.items():
        p = procs.get(pid)
        then = (born or {}).get(pid)
        if p is not None and p.name == name and not (then is not None and p.created is not None and p.created != then):
            out.append("%d %s%s" % (pid, name[:80], " (defunct)" if p.zombie else ""))
    return out


class TreeSampler(threading.Thread):
    """Samples the extraction tree of one sidecar until stopped: peak total memory, every pid seen, the most children at once."""

    def __init__(self, root: int, baseline: Set[int], interval: float = 0.05, extra_images: Iterable[str] = ()):
        super().__init__(name="tree-sampler", daemon=True)
        self.root, self.baseline, self.interval = root, baseline, interval
        self.extra_images = tuple(extra_images)
        self.born: Dict[int, float] = {}
        self.excluded: Dict[int, Dict[str, Any]] = {}
        self.stop_event = threading.Event()
        self.peak_bytes, self.peak_commit, self.max_children = 0, 0, 0
        self.seen: Dict[int, str] = {}
        self.top_seen: Set[int] = set()
        self.widest: List[str] = []                            # the top-level children at the moment there were most of them (evidence)
        self.samples, self.error = 0, ""

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.sample()
            except Exception as e:                             # noqa: BLE001 - the measurement failing is itself reported
                self.error = "%s: %s" % (type(e).__name__, e)
            self.stop_event.wait(self.interval)

    def sample(self) -> None:
        procs = snapshot()
        if self.root not in procs:
            raise OSError("the sidecar (pid %d) is not in the process list" % self.root)
        identify(linked(self.root, procs) | {self.root}, procs)
        left_out: Dict[int, str] = {}
        tree = extraction_tree(self.root, procs, self.baseline, self.extra_images, left_out)
        for pid, why in left_out.items():
            if pid not in self.excluded and pid not in self.baseline:
                p = procs[pid]
                self.excluded[pid] = {"pid": pid, "ppid": p.ppid, "created": p.created, "image": p.image or "(not told)", "why": why, "sidecar_pid": self.root}
                EXCLUDED["%d:%s" % (pid, p.created)] = self.excluded[pid]
        total = commit = 0
        for pid in tree:
            p = procs[pid]
            self.seen[pid] = p.name
            if p.created is not None:
                self.born[pid] = p.created
            if WINDOWS:
                p.rss, p.commit = win_memory(pid)
            total += p.rss or 0
            commit += p.commit or 0
        tops = top_level(tree, procs)
        self.top_seen.update(tops)
        self.samples += 1
        self.peak_bytes, self.peak_commit = max(self.peak_bytes, total), max(self.peak_commit, commit)
        if len(tops) > self.max_children:
            self.max_children = len(tops)
            self.widest = ["%d<-%d ...%s" % (pid, procs[pid].ppid, procs[pid].name[-34:]) for pid in tops]

    def finish(self) -> "TreeSampler":
        self.stop_event.set()
        self.join(timeout=30)
        return self


def wait_gone(seen: Dict[int, str], grace: float = 6.0, born: Optional[Dict[int, float]] = None, context: Optional[Dict[str, Any]] = None) -> List[str]:
    """Pids of the extraction tree that are still alive after ``grace`` seconds (the harness waits, then reports; it kills nothing).
    When some are, the process table of that moment is recorded in ORPHAN_SNAPSHOTS."""
    def look() -> Tuple[Dict[int, Proc], List[str]]:
        procs = snapshot()
        identify(list(seen), procs)
        return procs, survivors(seen, procs, born)
    end = time.monotonic() + grace
    procs, left = look()
    while left and time.monotonic() < end:
        time.sleep(0.25)
        procs, left = look()
    if left:
        ORPHAN_SNAPSHOTS.append({**(context or {}), "orphans": left, "seen": {str(k): born.get(k) if born else None for k in seen}, "processes": process_table(procs)})
    return left


# ── negative control: a REAL orphaned extraction child must be reported on this operating system ───────────────────────────────────
#: a stand-in parent: starts the given command as its child, prints the child's pid, and stays until it is ended
STAND_IN = ("import json, subprocess, sys, time\n"
            "c = subprocess.Popen(json.loads(sys.argv[1]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=json.loads(sys.argv[2]))\n"
            "print(c.pid, flush=True)\n"
            "time.sleep(600)\n")


def end_own(seen: Dict[int, str], born: Dict[int, float]) -> List[str]:
    """End processes THIS run started and saw, and what they have started since (by pid, only while the name and creation time still match;
    never by name). Returns what is left."""
    procs = snapshot()
    identify(list(seen), procs)
    for root in [int(line.split()[0]) for line in survivors(seen, procs, born)]:
        below = linked(root, procs)
        identify(below, procs)
        for pid in descendants(root, procs) & below:           # a process older than its parent is not below it
            if pid not in seen and not procs[pid].zombie:
                seen[pid] = procs[pid].name
                if procs[pid].created is not None:
                    born[pid] = procs[pid].created
    for line in survivors(seen, procs, born):
        pid = int(line.split()[0])
        try:
            if WINDOWS:                                        # pragma: no cover - Windows only
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=30)
            else:
                os.kill(pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
    return wait_gone(seen, grace=15, born=born, context={"control": "cleanup of the orphan the control made"})


TREE_STABLE_S = 5.0       # a one-file build unpacks itself before it starts its second process: the control waits until the tree stops growing


def orphan_control(command: Sequence[str], root: str, env: Dict[str, str], wait: float = 90.0, worker: Optional[List[str]] = None,
                   stable: float = TREE_STABLE_S) -> Dict[str, Any]:
    """Start the extraction worker of the build under test (``<sidecar> extract-text``) on a document that takes longer than this control, as
    the child of a stand-in parent; sample the parent's tree the way a case does; end ONLY the parent. The worker is then a real orphan. The
    harness must report it as left over. Afterwards it ends the processes it started."""
    folder = os.path.join(root, "orphan-control")
    os.makedirs(folder, exist_ok=True)
    document = write_case(folder, "shared_stream_500_pages")
    if worker is None and command[0] == sys.executable:        # a source checkout
        worker = [sys.executable, "-m", "agentic_os.knowledge.extract_worker", "--", document]
    elif worker is None:
        worker = [command[0], "extract-text", "--", document]
    # the interpreter itself, not a virtual environment's launcher: a Windows launcher ends the processes below it when it is ended
    stand_in = getattr(sys, "_base_executable", "") or sys.executable
    parent = subprocess.Popen([stand_in, "-I", "-c", STAND_IN, json.dumps(worker), json.dumps(env)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=folder)
    sampler = TreeSampler(parent.pid, set(), extra_images=[worker[0], os.path.realpath(worker[0])])
    result: Dict[str, Any] = {"seen": 0, "child_seen": False, "reported": [], "child_reported": False, "left_after_cleanup": []}
    child = 0
    try:
        child = int(parent.stdout.readline().split()[0])
        sampler.start()
        end = time.monotonic() + wait
        count, since = 0, time.monotonic()
        while time.monotonic() < end and sampler.error == "":
            if len(sampler.seen) != count:
                count, since = len(sampler.seen), time.monotonic()
            if child in sampler.seen and time.monotonic() - since >= stable:
                break
            time.sleep(0.05)
        sampler.finish()
        parent.kill()                                          # by this handle: only the parent
        parent.wait(timeout=30)
        before = len(ORPHAN_SNAPSHOTS)
        result["reported"] = wait_gone(sampler.seen, grace=2.0, born=sampler.born, context={"control": "negative control: this orphan is made on purpose"})
        result["snapshot_recorded"] = len(ORPHAN_SNAPSHOTS) > before
        result["seen"], result["child_seen"] = len(sampler.seen), child in sampler.seen
        result["child_reported"] = any(line.split()[0] == str(child) for line in result["reported"])
    finally:
        if sampler.is_alive():
            sampler.finish()
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=30)
        result["left_after_cleanup"] = end_own(sampler.seen, sampler.born) if sampler.seen else []
        result["sampler_error"] = sampler.error
        result["excluded"] = list(sampler.excluded.values())
    return result


def check_orphan_control(r: Dict[str, Any]) -> None:
    check("XP-0.1 negative control: a real orphaned extraction child of this build (its parent ended, the worker still running) is reported as left over",
          bool(r.get("child_seen")) and bool(r.get("child_reported")) and bool(r.get("snapshot_recorded")),
          "seen=%s reported=%s error=%s excluded=%s" % (r.get("seen"), r.get("reported"), r.get("sampler_error"), r.get("excluded")))
    check("XP-0.2 the control ends the processes it started and nothing of them is left", not r.get("left_after_cleanup"), str(r.get("left_after_cleanup")))


# ── the sidecar: installed binary, source checkout, or an app that is already running ────────────────────────────────────────────
class Sidecar:
    def __init__(self, command: Sequence[str], home: str, extra_env: Optional[Dict[str, str]] = None, source_root: str = ""):
        self.command, self.home, self.extra, self.source_root = list(command), home, dict(extra_env or {}), source_root
        self.proc: Optional[subprocess.Popen] = None
        self.base, self.sess, self.pid = "", {}, 0
        self.log: List[str] = []

    def env(self) -> Dict[str, str]:
        h, t = self.home, os.path.join(self.home, "tmp")
        os.makedirs(t, exist_ok=True)
        e = {"HOME": h, "USERPROFILE": h, "TMPDIR": t, "TEMP": t, "TMP": t, "LOCALAPPDATA": os.path.join(h, "AppData", "Local"), "APPDATA": os.path.join(h, "AppData", "Roaming"),
             "XDG_DATA_HOME": os.path.join(h, ".local", "share"), "XDG_STATE_HOME": os.path.join(h, ".local", "state"), "XDG_CONFIG_HOME": os.path.join(h, ".config"),
             "PROJECTS_PORT": "0", "PROJECTS_HOST": "127.0.0.1", "PATH": "/usr/bin:/bin",
             "AGENTIC_OS_DOCUMENT_ANSWERS": "1"}   # document answers are off for people until qualified; this acceptance qualifies them
        if WINDOWS:
            root = os.environ.get("SystemRoot", r"C:\Windows")
            e.update({"SYSTEMROOT": root, "SystemRoot": root, "PATH": root + r"\System32;" + root, "COMSPEC": root + r"\System32\cmd.exe"})
        if self.source_root:
            e["PYTHONPATH"] = self.source_root
        e.update(self.extra)
        return e

    def start(self) -> "Sidecar":
        self.proc = subprocess.Popen(self.command + ["serve", "--exit-on-stdin-eof"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     env=self.env(), cwd=self.home)
        self.pid = self.proc.pid
        threading.Thread(target=lambda: [self.log.append(l.decode("utf-8", "replace")) for l in iter(self.proc.stdout.readline, b"")], daemon=True).start()
        end, text = time.time() + 180, ""
        while time.time() < end and self.proc.poll() is None:
            text = "".join(self.log)
            if re.search(r"http://127\.0\.0\.1:(\d+)/#lc=([A-Za-z0-9_-]+)", text) and "startup complete" in text.lower():
                break
            time.sleep(0.3)
        m = re.search(r"http://127\.0\.0\.1:(\d+)/#lc=([A-Za-z0-9_-]+)", "".join(self.log))
        if not m:
            raise RuntimeError("the sidecar did not come up:\n" + "".join(self.log)[-1500:])
        self.base = "http://127.0.0.1:" + m.group(1)
        self.login(m.group(2))
        return self

    def login(self, code: str) -> None:
        s, d = self.http("POST", "/api/local/session", {"code": code}, anon=True)
        if s != 200 or not isinstance(d, dict):
            raise RuntimeError("no session: %s %s" % (s, d))
        self.sess = {"t": d.get("session_token"), "c": d.get("csrf_token")}

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            self.proc.stdin.close()                            # the sidecar ends when its stdin does
        except Exception:                                      # noqa: BLE001
            pass
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.terminate()                              # by this handle only: never by name
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def http(self, method: str, path: str, body: Any = None, anon: bool = False, timeout: float = 300.0) -> Tuple[int, Any]:
        h = {"content-type": "application/json"}
        if self.sess and not anon:
            h["X-Agentic-Session"] = self.sess["t"]
            if method not in ("GET", "HEAD"):
                h["X-Agentic-CSRF"] = self.sess["c"]
        req = urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw, code = r.read(), r.status
        except urllib.error.HTTPError as e:
            raw, code = e.read(), e.code
        try:
            return code, json.loads(raw or b"null")
        except ValueError:
            return code, raw.decode("utf-8", "replace")

    # ── as the person ───────────────────────────────────────────────────────────────────────────────────
    def register(self, folder: str, project: str = "main") -> Tuple[int, Any]:
        self.http("POST", "/api/sources/propose", {"project_id": project, "text": 'use the files in "%s" as context' % folder})
        return self.http("POST", "/api/sources/confirm", {"project_id": project, "confirmed_by": "acceptance", "sources": [{"kind": "files", "location": folder}]})

    def ask(self, question: str, project: str = "main") -> Any:
        return self.http("POST", "/api/sidekick", {"ctx": {"project": project}, "text": question}, timeout=60)[1]

    def knowledge(self) -> Dict[str, Any]:
        s, d = self.http("GET", "/api/context/state", timeout=30)
        return (d.get("knowledge") or {}) if isinstance(d, dict) else {}

    def base_pids(self) -> Set[int]:
        procs = snapshot()
        identify(linked(self.pid, procs) | {self.pid}, procs)
        return descendants(self.pid, procs)


def stats_of(body: Any) -> Dict[str, Any]:
    return (body[0].get("stats") or {}) if isinstance(body, list) and body and isinstance(body[0], dict) else {}


def case_reason(stats: Dict[str, Any]) -> str:
    """One word for what happened to the single document of a case: ``ok`` or the report's own reason (``limit_exceeded``/...)."""
    if stats.get("indexed", 0) >= 1 and not stats.get("index_skipped"):
        return "ok"
    docs = stats.get("index_skipped_documents") or []
    if docs:
        return str(docs[0].get("reason", "unknown"))
    reasons = stats.get("index_skipped") or {}
    return next(iter(reasons), "unknown") if reasons else "unreported"


def detail_of(stats: Dict[str, Any]) -> Dict[str, int]:
    return dict(stats.get("index_skipped_detail") or {})


def reply_mentions(reply: Any, phrase: str) -> bool:
    """Whether a Sidekick reply quotes ``phrase`` from the person's own documents. Since #989 the app's own sentence (``text``) never carries a document's words: the passages
    it found are in ``citations`` (each with its ``passage`` and ``locator``). The phrase must be in a cited passage: an empty reply, an error, a fallback without citations
    or a ``text`` that merely repeats the phrase is not an answer from the documents."""
    if not isinstance(reply, dict):
        return False
    cites = reply.get("citations")
    return isinstance(cites, list) and any(isinstance(c, dict) and phrase in str(c.get("passage", "")) for c in cites)


class Probe(threading.Thread):
    """While a registration runs: ask for /api/desktop and a Sidekick answer repeatedly and keep the slowest."""

    def __init__(self, sc: Sidecar, question: str, phrase: str, every: float = 0.7):
        super().__init__(name="probe", daemon=True)
        self.sc, self.question, self.phrase, self.every = sc, question, phrase, every
        self.stop_event = threading.Event()
        self.desktop: List[float] = []
        self.answers: List[float] = []
        self.answered_ok = True
        self.errors: List[str] = []

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                t = time.monotonic()
                s, _ = self.sc.http("GET", "/api/desktop", timeout=RESPONSE_BOUND * 3)
                self.desktop.append(time.monotonic() - t)
                if s != 200:
                    self.errors.append("desktop %s" % s)
                t = time.monotonic()
                r = self.sc.ask(self.question)
                self.answers.append(time.monotonic() - t)
                if not reply_mentions(r, self.phrase):
                    self.answered_ok = False
            except Exception as e:                             # noqa: BLE001
                self.errors.append("%s: %s" % (type(e).__name__, e))
            self.stop_event.wait(self.every)

    def finish(self) -> "Probe":
        self.stop_event.set()
        self.join(timeout=RESPONSE_BOUND * 4)
        return self

    def worst(self) -> float:
        return max(self.desktop + self.answers + [0.0])


# ── assertions that are plain functions, so the harness's logic is tested before the real run (tests/test_hostile_extraction_harness.py) ──
def time_ok(seconds: float, clock: float, slack: float = TIME_SLACK) -> bool:
    return seconds <= clock + slack


def memory_ok(peak_bytes: Optional[int], bound: int = PEAK_BOUND) -> bool:
    return peak_bytes is not None and peak_bytes <= bound


def expected_reasons(case: str, linux: bool = LINUX) -> Set[str]:
    spec = CASE_TABLE[case]
    return set(spec["reasons_linux"] if linux and "reasons_linux" in spec else spec["reasons"])


def expected_kills(case: str, linux: bool = LINUX, windows: bool = WINDOWS, mac: bool = MAC) -> Tuple[int, int]:
    spec = CASE_TABLE[case]
    key = "kills_linux" if linux else "kills_windows" if windows else "kills_mac" if mac else "kills"
    return tuple(spec.get(key, spec["kills"]))             # type: ignore[return-value]


def tally(results: Sequence[Dict[str, Any]], allow: Iterable[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(passed, failed, skipped but allowed). A skipped check is never a pass: allowed by --allow-skip it does not fail the run, and it stays
    ``ok: false, skipped: true`` in the result; not allowed, it is a failure."""
    allow = tuple(allow)
    skipped = [r for r in results if r.get("skipped") and any(r["id"].startswith(x) for x in allow)]
    passed = [r for r in results if r["ok"]]
    failed = [r for r in results if not r["ok"] and r not in skipped]
    return passed, failed, skipped


def kill_budget_ok(stats: Dict[str, Any], hostile_total: int, run_kills: int = RUN_KILLS) -> Tuple[bool, str]:
    """After ``run_kills`` kills in ONE registration, every remaining PDF/DOCX is skipped with limit_exceeded, counted and named; plain text is indexed.
    ``hostile_total`` is the number of PDF/DOCX files in the folder."""
    killed = int(stats.get("index_children_killed") or 0)
    detail = detail_of(stats)
    refused = sum(detail.values())
    docs = stats.get("index_skipped_documents") or []
    limited = [d for d in docs if d.get("reason") == "limit_exceeded"]
    refused_named = [d for d in limited if d.get("detail") == "run_kill_budget"]
    indexed_docs = hostile_total - killed - refused                    # PDF/DOCX that were read normally before the budget ran out
    ok = (killed == run_kills and detail.get("run_kill_budget", 0) >= 1 and refused == detail.get("run_kill_budget", 0)
          and len(refused_named) == refused and len(limited) >= killed + refused and indexed_docs >= 0
          and int((stats.get("index_skipped") or {}).get("limit_exceeded", 0)) == killed + refused)
    return ok, "killed=%s refused=%s detail=%s named=%d/%d" % (killed, refused, detail, len(refused_named), refused)


def concurrency_bound(kills: int, max_kills: int = PROCESS_KILLS, children: int = MAX_CHILDREN) -> bool:
    """Children already running when the ledger fills can still be killed and counted: kills <= max_kills + children - 1."""
    return kills <= max_kills + children - 1


def concurrency_time_bound(timeout: float, max_kills: int = PROCESS_KILLS, children: int = MAX_CHILDREN, slack: float = TIME_SLACK) -> float:
    """Kills happen ``children`` at a time, each taking at most ``timeout``; plus the slack for starting and scanning."""
    rounds = -(-(max_kills + children - 1) // children)
    return rounds * timeout + slack + 2 * timeout


# ── the phases ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def probe_phrase_setup(sc: Sidecar, home: str) -> Tuple[str, str]:
    """Register one ordinary text folder so that Sidekick has something to answer from while hostile files are read."""
    folder = os.path.join(home, "probe docs")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "probe.txt"), "w", encoding="utf-8") as f:
        f.write("The lighthouse keeper logs seventeen gulls every morning.\n")
    s, body = sc.register(folder)
    check("setup: the folder used for the responsiveness probes is registered and answers", s == 200 and "seventeen gulls" in json.dumps(sc.ask("how many gulls does the lighthouse keeper log")), str(s))
    return "how many gulls does the lighthouse keeper log", "seventeen gulls"


def run_case(sc: Sidecar, name: str, folder: str, clock: float, q: Tuple[str, str], recover_phrase: str) -> Dict[str, Any]:
    """Register ONE hostile document through the API and measure it."""
    write_case(folder, name)
    baseline = sc.base_pids()
    tmp_before = leftover_temp(sc.home)
    sampler = TreeSampler(sc.pid, baseline)
    probe = Probe(sc, q[0], q[1])
    sampler.start()
    probe.start()
    t0 = time.monotonic()
    status, body = sc.register(folder)
    seconds = time.monotonic() - t0
    probe.finish()
    sampler.finish()
    stats = stats_of(body)
    orphans = wait_gone(sampler.seen, born=sampler.born, context={"case": name, "sidecar_pid": sc.pid})
    t = time.monotonic()
    desktop_ok = sc.http("GET", "/api/desktop", timeout=RESPONSE_BOUND * 3)[0] == 200
    again = sc.ask(q[0])
    recovered = desktop_ok and isinstance(again, dict) and reply_mentions(again, q[1]) and time.monotonic() - t < RESPONSE_BOUND
    return {"name": name, "http_status": status, "seconds": round(seconds, 2), "peak_bytes": sampler.peak_bytes if sampler.samples else None,
            "peak_commit_bytes": sampler.peak_commit or None, "reason": case_reason(stats), "kills": int(stats.get("index_children_killed") or 0),
            "detail": detail_of(stats), "orphans": orphans, "recovered": bool(recovered), "samples": sampler.samples, "sampler_error": sampler.error,
            "max_children_at_once": sampler.max_children, "probe": {"worst_seconds": round(probe.worst(), 2), "count": len(probe.desktop) + len(probe.answers),
                                                                  "answers_ok": probe.answered_ok, "errors": probe.errors[:3]},
            "processes_seen": len(sampler.seen), "excluded_processes": list(sampler.excluded.values()),
            "leftover_temp_dirs": sorted(set(leftover_temp(sc.home)) - set(tmp_before))}


def leftover_temp(home: str) -> List[str]:
    """Extraction children work in ``aos-extract-*`` directories under the profile's temp directory; none may stay behind."""
    try:
        return [n for n in os.listdir(os.path.join(home, "tmp")) if n.startswith("aos-extract-")]
    except OSError:
        return []


def phase_default(sc: Sidecar, home: str, only: Optional[Set[str]] = None) -> Dict[str, Any]:
    """Phase 1: the default configuration (the product's 20 s clock)."""
    k = sc.knowledge()
    ext = k.get("extraction") or {}
    check("XP-1.0 the installed build reports its extraction limits", bool(ext) and ext.get("limits", {}).get("max_children") == MAX_CHILDREN
          and ext.get("limits", {}).get("max_kills") == 6 and ext.get("memory_cap_bytes") == CAP_BYTES, json.dumps(ext)[:300])
    clock = float(ext.get("limits", {}).get("child_timeout_seconds") or DEFAULT_CLOCK)
    q = probe_phrase_setup(sc, home)

    # an ordinary PDF, DOCX and text file first: it also tells what the memory limit really is on this OS (the child reports it)
    folder = os.path.join(home, "ordinary docs")
    phrases = ordinary_files(folder, "one")
    t0 = time.monotonic()
    s, body = sc.register(folder)
    normal_seconds = time.monotonic() - t0
    st = stats_of(body)
    found = {n: p.split()[0] in json.dumps(sc.ask("what about the %s" % p)) for n, p in phrases.items()}
    check("XP-1.1 ordinary text, PDF and DOCX are indexed and found", s == 200 and st.get("indexed") == 3 and all(found.values()), "%s %s %s" % (s, json.dumps(st)[:160], found))
    k = sc.knowledge()
    last = (k.get("extraction") or {}).get("last_child") or {}
    enforce = (k.get("extraction") or {}).get("memory_enforcement")
    applied = last.get("applied") or {}
    if LINUX:
        check("XP-1.2 Linux: the child lowered RLIMIT_AS to twice the memory cap (read back from the child itself)", enforce == "rlimit_as" and applied.get("rlimit_as") == 2 * CAP_BYTES,
              "enforcement=%s applied=%s" % (enforce, applied))
    elif WINDOWS:
        check("XP-1.2 Windows: the extraction child ran inside a Job Object with a memory limit (job_active)", enforce == "job_object+polling" and last.get("job_active") is True,
              "enforcement=%s job_active=%s" % (enforce, last.get("job_active")))
    else:
        check("XP-1.2 macOS: the parent polls the child's memory (RLIMIT_AS is not enforced by this OS)", enforce == "polling" and last.get("memory_cap_bytes") == CAP_BYTES,
              "enforcement=%s last=%s" % (enforce, last))
    results: Dict[str, Any] = {"normal_seconds": normal_seconds, "clock": clock, "pypdf": k.get("pypdf", ""), "extraction_after_ordinary": k.get("extraction")}

    for name, spec in CASE_TABLE.items():
        if only and name not in only:
            continue
        r = run_case(sc, name, os.path.join(home, "case-" + name), clock, q, q[1])
        CASES.append(r)
        reasons, (kmin, kmax) = expected_reasons(name), expected_kills(name)
        check("%s: the sampler saw the extraction child (the memory and orphan checks of this case measured a process)" % name,
              r["processes_seen"] > 0 and (r["peak_bytes"] or 0) > 0, "processes seen %s, excluded %s" % (r["processes_seen"], r["excluded_processes"]))
        check("%s: finishes within the clock plus slack" % name, r["http_status"] == 200 and time_ok(r["seconds"], clock), "%ss (clock %ss + %ss)" % (r["seconds"], clock, TIME_SLACK))
        check("%s: peak memory of the extraction child tree stays under %d MiB" % (name, PEAK_BOUND // MIB), r["samples"] > 0 and not r["sampler_error"] and memory_ok(r["peak_bytes"]),
              "peak %s MiB over %d samples %s" % ((r["peak_bytes"] or 0) // MIB, r["samples"], r["sampler_error"]))
        check("%s: ends as one of %s" % (name, sorted(reasons)), r["reason"] in reasons, "reason=%s kills=%s" % (r["reason"], r["kills"]))
        check("%s: children killed in this registration between %d and %d" % (name, kmin, kmax), kmin <= r["kills"] <= kmax, "kills=%s" % r["kills"])
        check("%s: no extraction process or temporary directory is left" % name, not r["orphans"] and not r["leftover_temp_dirs"], "%s %s" % (r["orphans"], r["leftover_temp_dirs"]))
        check("%s: stays responsive while it runs (desktop and Sidekick under %ss) and recovers" % (name, RESPONSE_BOUND),
              r["probe"]["worst_seconds"] <= RESPONSE_BOUND and not r["probe"]["errors"] and r["probe"]["answers_ok"] and r["recovered"], json.dumps(r["probe"]))
        if spec.get("clock"):
            check("%s: the probes ran while it was being read (at least 6)" % name, r["probe"]["count"] >= 6, "%d probes in %ss" % (r["probe"]["count"], r["seconds"]))
    # after all of it: an ordinary document registered now is searchable (the ledger holds at most the kills above, below the default of 6)
    folder2 = os.path.join(home, "ordinary docs two")
    phrases2 = ordinary_files(folder2, "two")
    s, body = sc.register(folder2)
    st2 = stats_of(body)
    found2 = {n: p.split()[0] in json.dumps(sc.ask("what about the %s" % p)) for n, p in phrases2.items()}
    check("XP-1.9 after every hostile case, ordinary text, PDF and DOCX registered afterwards are indexed and found", s == 200 and st2.get("indexed") == 3 and all(found2.values()),
          "%s %s" % (st2.get("indexed"), found2))
    ext2 = sc.knowledge().get("extraction") or {}
    results["extraction_final"] = ext2
    return results


def timeout_for(normal_seconds: float) -> int:
    """The shortened clock of phases 2 and 3: at least 4 s, and three times what one ordinary document took (a frozen one-file build unpacks itself)."""
    return int(min(15, max(4, -(-normal_seconds * 3 // 1))))


def hostile_folder(home: str, name: str, n_slow: int, with_ordinary: bool = True) -> Tuple[str, int]:
    """A folder of ``n_slow`` distinct clock-burning PDFs, a text file, and (optionally) an ordinary PDF and DOCX. Returns (path, PDF/DOCX count)."""
    folder = os.path.join(home, name)
    slow_variants(folder, n_slow, tag=name)
    with open(os.path.join(folder, "note.txt"), "w", encoding="utf-8") as f:
        f.write("The %s note mentions a pelican ledger.\n" % name)
    n = n_slow
    if with_ordinary:
        ordinary_files(folder, name)
        n += 2
    return folder, n


def phase_budget(sc: Sidecar, home: str, timeout: int, q: Tuple[str, str]) -> None:
    """Phase 2: the per-run budget, the process-wide ledger shared by every registration, a known killer, and repeated registrations."""
    folder, npd = hostile_folder(home, "budget docs", 8)
    baseline = sc.base_pids()
    sampler = TreeSampler(sc.pid, baseline)
    sampler.start()
    t0 = time.monotonic()
    s, body = sc.register(folder)
    seconds = time.monotonic() - t0
    sampler.finish()
    st = stats_of(body)
    ok, why = kill_budget_ok(st, npd)
    check("XP-1.3 after 3 killed children in one registration the remaining PDF and DOCX files are skipped (limit_exceeded, run_kill_budget), counted and named", s == 200 and ok, why)
    # decision B (2026-12-08): a folder with a file that was not read quotes nothing (that file could be an amendment); it says which file and why
    held = sc.ask("what does the budget docs note mention about a ledger")
    held = held if isinstance(held, dict) else {}
    unread = ((held.get("contract_facts_withheld") or held.get("contract_facts_partial") or {}).get("unread")) or []
    check("XP-1.3 the plain text file of the same folder is still indexed; the folder is withheld with the reason, naming its files that were not read",
          st.get("indexed", 0) >= 1 and any(str(u.get("folder", "")).startswith("budget docs") and u.get("file") and u.get("why") for u in unread)
          and not any(str(c.get("source", "")).startswith("budget docs") for c in held.get("citations") or []) and "budget docs" in str(held.get("text", "")),
          "indexed=%s unread=%s" % (st.get("indexed"), json.dumps(unread)[:200]))
    check("XP-1.3 it cost about three clocks, not one per file (%d files)" % npd, seconds <= 3 * timeout + TIME_SLACK + 2 * timeout, "%.1fs (clock %ss)" % (seconds, timeout))
    check("XP-1.3 the sampler saw the extraction children that were killed (so 'no child' and 'no orphan' below mean something)", bool(sampler.top_seen),
          "%d samples, excluded %s %s" % (sampler.samples, list(sampler.excluded.values())[:3], sampler.error))
    orphans = wait_gone(sampler.seen, born=sampler.born, context={"case": "XP-1.3", "sidecar_pid": sc.pid})
    check("XP-1.3 no extraction process is left", not orphans, str(orphans))
    CASES.append({"name": "budget_folder_8_slow", "seconds": round(seconds, 2), "peak_bytes": sampler.peak_bytes or None, "reason": "limit_exceeded", "kills": st.get("index_children_killed", 0),
                  "detail": detail_of(st), "orphans": orphans, "recovered": True})

    # the same folder again: its killers are remembered; one more kill reaches the process ledger (4); then nothing is run
    ext_before = (sc.knowledge().get("extraction") or {}).get("counters", {})
    folder2, _n2 = hostile_folder(home, "repeat docs", 3, with_ordinary=False)
    baseline = sc.base_pids()
    sampler = TreeSampler(sc.pid, baseline)
    sampler.start()
    results: List[Any] = [None] * 10
    start = threading.Barrier(10)

    def go(i: int) -> None:
        try:
            start.wait(timeout=60)
            results[i] = sc.register(folder2)
        except Exception as e:                                 # noqa: BLE001
            results[i] = (0, str(e))
    threads = [threading.Thread(target=go, args=(i,)) for i in range(10)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    seconds = time.monotonic() - t0
    sampler.finish()
    allstats = [stats_of(r[1]) for r in results if r and r[0] == 200]
    own = [x for x in allstats if not x.get("joined_running_pass")]
    kills = sum(int(x.get("index_children_killed") or 0) for x in own)
    ext_after = (sc.knowledge().get("extraction") or {}).get("counters", {})
    check("XP-1.4 ten simultaneous registrations of one folder all answer", len(allstats) == 10, "%d of 10" % len(allstats))
    check("XP-1.4 they share the passes (some joined a running one) and start at most %d extraction children in total" % MAX_CHILDREN,
          len(own) < 10 and len(sampler.top_seen) <= MAX_CHILDREN and kills <= MAX_CHILDREN, "own passes=%d joined=%d children seen=%d kills=%d" % (len(own), 10 - len(own), len(sampler.top_seen), kills))
    check("XP-1.4 the process-wide ledger counts the kills of every registration: now %s of %s" % (ext_after.get("kills_in_window"), PROCESS_KILLS),
          int(ext_after.get("kills_in_window", 0)) >= int(ext_before.get("kills_in_window", 0)) and concurrency_bound(int(ext_after.get("total_kills", 0))), "%s -> %s" % (ext_before, ext_after))
    # the budget folder once more: nothing is run: every PDF/DOCX is a known killer or refused by the ledger, and text is still indexed
    baseline = sc.base_pids()
    sampler = TreeSampler(sc.pid, baseline)
    sampler.start()
    t0 = time.monotonic()
    s, body = sc.register(folder)
    seconds = time.monotonic() - t0
    sampler.finish()
    st3 = stats_of(body)
    d3 = detail_of(st3)
    check("XP-1.5 the same folder registered again starts no child: killers are remembered, the ledger is full, plain text is still indexed",
          s == 200 and not sampler.top_seen and int(st3.get("index_children_killed") or 0) == 0 and (d3.get("known_killer", 0) + d3.get("process_kill_budget", 0)) >= 1
          and st3.get("indexed", 0) >= 1 and seconds < timeout + TIME_SLACK, "%s %.1fs children=%d" % (d3, seconds, len(sampler.top_seen)))
    docs = st3.get("index_skipped_documents") or []
    check("XP-1.5 the report names the skipped documents with the reason and the detail", len(docs) >= 8 and all(d.get("reason") == "limit_exceeded" and d.get("detail") for d in docs[:8]), json.dumps(docs[:2]))
    check("XP-1.5 no extraction process is left", not wait_gone(sampler.seen, born=sampler.born, context={"case": "XP-1.5", "sidecar_pid": sc.pid}), "")


def phase_concurrent(sc: Sidecar, home: str, timeout: int) -> None:
    """Phase 3: 20 simultaneous registrations of 20 different hostile folders against a fresh process."""
    n_folders, n_slow = 20, 5
    folders = [hostile_folder(home, "hostile-%02d" % i, n_slow, with_ordinary=False)[0] for i in range(n_folders)]
    q = probe_phrase_setup(sc, home)
    probe = Probe(sc, q[0], q[1], every=1.0)
    baseline = sc.base_pids()
    sampler = TreeSampler(sc.pid, baseline)
    sampler.start()
    probe.start()
    results: List[Any] = [None] * n_folders
    start = threading.Barrier(n_folders)

    def go(i: int) -> None:
        try:
            start.wait(timeout=60)
            results[i] = sc.register(folders[i])
        except Exception as e:                                 # noqa: BLE001
            results[i] = (0, str(e))
    threads = [threading.Thread(target=go, args=(i,)) for i in range(n_folders)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=600)
    seconds = time.monotonic() - t0
    probe.finish()
    sampler.finish()
    stats = [stats_of(r[1]) for r in results if r and r[0] == 200]
    kills = sum(int(x.get("index_children_killed") or 0) for x in stats)
    bound_t = concurrency_time_bound(timeout)
    check("XP-1.6 twenty simultaneous registrations of hostile folders all answer", len(stats) == n_folders, "%d of %d" % (len(stats), n_folders))
    check("XP-1.6 the children killed across all of them are bounded by the process-wide ledger (at most %d)" % (PROCESS_KILLS + MAX_CHILDREN - 1), concurrency_bound(kills),
          "%d kills; the per-run budget alone would allow %d" % (kills, n_folders * RUN_KILLS))
    check("XP-1.6 at most %d extraction children ever ran at the same time (sampled)" % MAX_CHILDREN, sampler.samples > 0 and sampler.max_children <= MAX_CHILDREN, "max %d over %d samples %s" % (sampler.max_children, sampler.samples, sampler.widest))
    check("XP-1.6 it took %.0fs, within %.0fs (unbounded: about %.0fs)" % (seconds, bound_t, n_folders * n_slow * timeout / MAX_CHILDREN), seconds <= bound_t, "%.1fs" % seconds)
    check("XP-1.6 every registration indexed its plain text, and reported every refused PDF with a detail",
          all(x.get("indexed", 0) >= 1 and sum(detail_of(x).values()) + int(x.get("index_children_killed") or 0) == n_slow for x in stats),
          json.dumps([detail_of(x) for x in stats[:3]]))
    check("XP-1.6 the sampler saw extraction children while they ran", sampler.max_children >= 1, "%d samples %s" % (sampler.samples, sampler.error))
    orphans = wait_gone(sampler.seen, born=sampler.born, context={"case": "XP-1.6", "sidecar_pid": sc.pid})
    check("XP-1.6 no extraction process is left", not orphans and not leftover_temp(home), str(orphans))
    check("XP-1.6 the app answered while all of it ran (worst %.1fs)" % probe.worst(), probe.worst() <= RESPONSE_BOUND and not probe.errors and len(probe.desktop) >= 2, json.dumps(probe.errors[:2]))
    CASES.append({"name": "concurrent_20_hostile_folders", "seconds": round(seconds, 2), "peak_bytes": sampler.peak_bytes or None, "reason": "limit_exceeded", "kills": kills,
                  "detail": {}, "orphans": orphans, "recovered": probe.worst() <= RESPONSE_BOUND, "max_children_at_once": sampler.max_children})
    ext = sc.knowledge().get("extraction") or {}
    check("XP-1.7 the build reports the counters of the process (kills %s of %s in the window)" % ((ext.get("counters") or {}).get("kills_in_window"), PROCESS_KILLS),
          (ext.get("counters") or {}).get("peak_running", 99) <= MAX_CHILDREN, json.dumps(ext.get("counters"))[:200])


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def launch_command(a: argparse.Namespace) -> Tuple[List[str], str]:
    if a.sidecar:
        return [os.path.abspath(a.sidecar)], ""
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parts = shlex.split(a.command, posix=not WINDOWS)
    if parts and parts[0] in ("python", "python3"):
        parts[0] = sys.executable
    return [os.path.join(repo, p) if p.endswith("sidecar_main.py") and not os.path.isabs(p) else p for p in parts], repo


def run(a: argparse.Namespace) -> int:
    root = tempfile.mkdtemp(prefix="aos-hostile-")
    allow = {s.strip() for s in (a.allow_skip or "").split(",") if s.strip()}
    meta: Dict[str, Any] = {"platform": platform.platform(), "machine": platform.machine(), "python": sys.version.split()[0],
                            "mode": "attached" if a.attach else ("installed" if a.sidecar else "source"), "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    sidecars: List[Sidecar] = []
    t_start = time.monotonic()
    try:
        only = set(a.only.split(",")) if a.only else None
        if a.attach:
            sc = Sidecar([], os.path.join(root, "home"))
            os.makedirs(sc.home, exist_ok=True)
            sc.base, sc.pid = a.attach.rstrip("/"), int(a.pid)
            sc.login(a.launch_code)
            home = a.profile or sc.home
            p1 = phase_default(sc, home, only)
            for cid in ("XP-0.1", "XP-0.2"):
                skip_check(cid + " (needs the installed executable; not possible on a running app)", "attached")
            for cid in ("XP-1.3", "XP-1.4", "XP-1.5", "XP-1.6"):
                skip_check(cid + " (needs the sidecar started with AOS_EXTRACT_* settings; not possible on a running app)", "attached")
        else:
            cmd, src = launch_command(a)
            meta["command"] = os.path.basename(cmd[0]) if a.sidecar else " ".join(os.path.basename(c) for c in cmd[:2])
            home = os.path.join(root, "p1")
            os.makedirs(home)
            sc = Sidecar(cmd, home, {}, src).start()
            sidecars.append(sc)
            meta["orphan_control"] = orphan_control(cmd, root, sc.env())
            check_orphan_control(meta["orphan_control"])
            p1 = phase_default(sc, home, only)
            sc.stop()
            timeout = timeout_for(p1["normal_seconds"])
            meta["short_clock_seconds"] = timeout
            env = {"AOS_EXTRACT_TIMEOUT_SECONDS": str(timeout), "AOS_EXTRACT_MAX_KILLS": str(PROCESS_KILLS)}
            if only:
                for name in sorted(set(CASE_TABLE) - only):
                    skip_check("case %s (left out by --only)" % name, "not run")
            if a.skip_budget:
                for cid in ("XP-1.3", "XP-1.4", "XP-1.5"):
                    skip_check(cid + " (left out by --skip-budget)", "not run")
            if a.skip_concurrent:
                for cid in ("XP-1.6", "XP-1.7"):
                    skip_check(cid + " (left out by --skip-concurrent)", "not run")
            if not a.skip_budget:
                home2 = os.path.join(root, "p2")
                os.makedirs(home2)
                sc2 = Sidecar(cmd, home2, env, src).start()
                sidecars.append(sc2)
                q = probe_phrase_setup(sc2, home2)
                phase_budget(sc2, home2, timeout, q)
                sc2.stop()
            if not a.skip_concurrent:
                home3 = os.path.join(root, "p3")
                os.makedirs(home3)
                sc3 = Sidecar(cmd, home3, env, src).start()
                sidecars.append(sc3)
                phase_concurrent(sc3, home3, timeout)
                sc3.stop()
        meta.update({"pypdf": p1.get("pypdf", ""), "short_clock_seconds": meta.get("short_clock_seconds"), "extraction": p1.get("extraction_final")})
    except Exception as e:                                     # noqa: BLE001 - one failed check records why the run could not finish
        check("harness: the run completed", False, "%s: %s" % (type(e).__name__, e))
    finally:
        for sc in sidecars:
            sc.stop()
        shutil.rmtree(root, ignore_errors=True)
        meta["seconds"] = round(time.monotonic() - t_start, 1)
        passed, failed, skipped = tally(RESULTS, allow)
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, "hostile-extraction.json"), "w") as f:
            json.dump({**meta, "passed": len(passed), "failed": len(failed), "skipped": len(skipped), "cases": CASES, "checks": RESULTS,
                       "excluded_processes": list(EXCLUDED.values()), "orphan_snapshots": ORPHAN_SNAPSHOTS}, f, indent=1)
        print("\nHOSTILE EXTRACTION ACCEPTANCE: %d/%d passed, %d skipped, %d failed on %s in %ss" % (len(passed), len(RESULTS), len(skipped), len(failed), platform.platform(), meta.get("seconds")))
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--sidecar", help="the installed redevops-sidecar binary")
    g.add_argument("--command", help='a command that launches the sidecar from source, e.g. "python packaging/sidecar_main.py"')
    g.add_argument("--attach", help="base URL of a running app (needs --launch-code and --pid)")
    ap.add_argument("--launch-code")
    ap.add_argument("--pid", type=int)
    ap.add_argument("--profile", help="attached only: the app's own folder inside which folders may be registered")
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", help="comma-separated hostile case names (default: all)")
    ap.add_argument("--skip-budget", action="store_true")
    ap.add_argument("--skip-concurrent", action="store_true")
    ap.add_argument("--allow-skip", help="comma-separated check id prefixes that may be skipped")
    a = ap.parse_args(argv)
    if a.attach and not (a.launch_code and a.pid):
        ap.error("--attach needs --launch-code and --pid")
    return run(a)


if __name__ == "__main__":
    sys.exit(main())
