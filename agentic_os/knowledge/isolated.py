"""Run the extractor in a disposable child process.

PDF and DOCX parsers are large, complex and fed attacker-controlled bytes, so a registered folder's files are parsed OUTSIDE the
sidecar's own process: the child has a scrubbed environment (no tokens, no home directory), no stdin, a private empty working directory,
lowered CPU and memory limits where the platform allows it (Linux: RLIMIT_AS; elsewhere the parent polls the child's memory and kills it
above ``Limits.max_child_memory_bytes``, see child_memory.py), and a wall-clock deadline after which its whole process group is killed.
Its single JSON line on stdout is size-capped and validated; any deviation (garbage, too much output, a crash, a timeout) is a skipped
file with a stable reason. Nothing here raises into the caller and nothing opens a network connection.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from typing import Any, Dict, List, Optional

from . import child_memory
from .extract import ExtractResult, Limits, skipped
from .extraction_guard import ExtractionGuard, process_guard
from agentic_os._platform.child_env import child_environment

DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_KILLS = 3
_WINDOWS = os.name == "nt"


class KillBudget:
    """How many children one indexing run may have KILLED (wall-clock timeout or memory cap) before it stops starting more.

    A hostile folder of files that each burn the whole timeout must not cost the timeout per file. Once ``max_kills`` children have been
    killed, ``extract_isolated`` refuses further files without starting a process (skip ``limit_exceeded``) and counts them in ``refused``.
    ``max_kills <= 0`` means no budget. One instance belongs to one run (``FtsStore.index_files`` makes one); it is safe to share threads.

    This is the PER-RUN budget. It cannot stop a caller from asking again, so every child is also admitted by the process-wide
    ``extraction_guard.ExtractionGuard`` (a cap on concurrent children, a rolling ledger of kills across all runs, a memory of files that
    killed a child); ``refused`` counts every file refused here for either reason and ``details`` says which.
    """

    def __init__(self, max_kills: int = DEFAULT_MAX_KILLS):
        self.max_kills, self.kills, self.refused = max_kills, 0, 0
        self.details: Counter = Counter()                       # refusals by reason: run_kill_budget, process_kill_budget, known_killer, busy
        self.last_detail = ""
        self._lock = threading.Lock()

    @property
    def exhausted(self) -> bool:
        return self.max_kills > 0 and self.kills >= self.max_kills

    def record_kill(self) -> None:
        with self._lock:
            self.kills += 1

    def refuse(self, detail: str = "run_kill_budget") -> None:
        with self._lock:
            self.refused += 1
            self.details[detail] += 1
            self.last_detail = detail


def child_address_space_bytes(limits: Limits) -> int:
    """RLIMIT_AS for the child (Linux): twice the resident cap, since address space is larger than resident memory (2 GiB by default)."""
    return limits.max_child_memory_bytes * 2


def build_command(path: str, limits: Limits, timeout: float, scan: Any = None) -> List[str]:
    """The child's argument vector (tests replace this to run a fake worker). ``--`` ends the options, so a file named ``--x`` is a path.
    ``scan``: the optional document worker (scan_pages.ScanWorker) the child may send a PDF's scanned pages to."""
    opt = ["--scan", json.dumps(scan.to_dict())] if scan is not None else []
    tail = ["--limits", json.dumps(limits.to_dict()), *opt, "--cpu", str(int(timeout) + 5), "--mem", str(child_address_space_bytes(limits)), "--", path]
    if getattr(sys, "frozen", False):                          # the PyInstaller sidecar re-executes itself
        return [sys.executable, "extract-text", *tail]
    return [sys.executable, "-m", "agentic_os.knowledge.extract_worker", *tail]


def child_env() -> Dict[str, str]:
    """A minimal allowlist; nothing of the parent's environment (tokens, API keys, HOME) is inherited."""
    env = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C"}
    if _WINDOWS:
        for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
            if os.environ.get(k):
                env[k] = os.environ[k]
    else:
        env["PATH"] = "/usr/bin:/bin"
    if not getattr(sys, "frozen", False):                      # a source checkout: let the child import the same package this process did
        import agentic_os
        env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(agentic_os.__file__)))
    return env


def _kill(proc: "subprocess.Popen[bytes]", group_alive: bool = False) -> None:
    try:
        if _WINDOWS:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                           env=child_environment())
        elif proc.returncode is None or group_alive:           # a reaped leader's id may be reused, unless its group still has members (the caller knows)
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:                                          # noqa: BLE001 - fall through to the direct kill
        pass
    try:
        proc.kill()
    except Exception:                                          # noqa: BLE001
        pass


def _parse(raw: bytes, limits: Limits) -> ExtractResult:
    try:
        d = json.loads(raw.decode("utf-8"))
        status, reason, text, loc = d["status"], d["reason"], d["text"], d["locator"]
        if (status not in ("ok", "skipped") or not isinstance(reason, str) or not isinstance(text, str) or not isinstance(loc, list)
                or not all(isinstance(x, list) and len(x) == 2 and all(isinstance(n, int) for n in x) for x in loc)):
            return skipped("malformed")
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return skipped("malformed")
    if status == "ok" and len(text) > limits.max_text_chars:
        return skipped("limit_exceeded")
    unread, scanned = d.get("unread_pages", []), d.get("scanned_pages", [])
    parser, scan_status = d.get("scan_parser", ""), d.get("scan_status", "")
    if (not all(isinstance(x, list) and all(isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in x) for x in (unread, scanned))
            or not isinstance(parser, str) or not isinstance(scan_status, str)):
        return skipped("malformed")
    return ExtractResult(status, reason, text, loc, list(unread), list(scanned), parser[:200], scan_status[:64])


def _note_child(raw: bytes, job_active: bool, limits: Limits) -> None:
    """Keep, for the diagnostics, what the last child that answered said about the limits it is under (never raises)."""
    try:
        applied = json.loads(raw.decode("utf-8")).get("applied")
        process_guard().note_child({"applied": applied if isinstance(applied, dict) else None, "job_active": bool(job_active),
                                    "memory_cap_bytes": limits.max_child_memory_bytes,
                                    "address_space_limit_bytes": child_address_space_bytes(limits)})
    except Exception:                                          # noqa: BLE001
        pass


def extract_isolated(path: str, limits: Limits = Limits(), timeout: float = DEFAULT_TIMEOUT,
                     budget: Optional[KillBudget] = None, guard: Optional[ExtractionGuard] = None, scan: Any = None) -> ExtractResult:
    """``extract_text(path, limits)`` in a child process; the same result, or a skip with reason ``limit_exceeded`` / ``malformed``.

    ``budget`` (one per indexing run): a child killed for time or memory is counted in it, and once it is used up no further child is
    started: the file is skipped as ``limit_exceeded``. ``guard`` (default: the process-wide one, extraction_guard.py) is asked first, by
    every caller: it allows at most ``max_children`` children at a time across all runs, refuses every file while too many children were
    killed within its window, and refuses a file that already killed a child until it changes. Each refusal is the same stable reason and is
    counted in ``budget.details`` under its own name.

    ``scan`` (a PDF only): the optional document worker for its scanned pages (scan_pages.py). The child then has longer to finish, by the
    worker's own bound (``ScanWorker.extra_seconds``); its memory limit is unchanged.
    """
    if budget is not None and budget.exhausted:
        budget.refuse("run_kill_budget")
        return skipped("limit_exceeded")
    path = os.path.abspath(path)                                # the child runs in its own empty directory
    guard = guard if guard is not None else process_guard()
    slot = guard.admit(path)
    if not slot:
        if budget is not None:
            budget.refuse(slot.refused)
        return skipped("limit_exceeded")
    try:
        if scan is not None and path.lower().endswith(".pdf"):
            result, killed = _run_child(path, limits, timeout + scan.extra_seconds(), scan)
        else:
            result, killed = _run_child(path, limits, timeout)
        if killed:                                              # killed by the parent for time or memory: spend the run's budget and the process's
            guard.record_kill(path, slot)                       # (before the slot is freed, so a queued request for the same file already sees it)
            if budget is not None:
                budget.record_kill()
    finally:
        slot.release()                                          # the child tree is gone (or was never made) before the slot is free
    return result


def _run_child(path: str, limits: Limits, timeout: float, scan: Any = None):
    """Start the child, bound it, collect and validate its answer. Returns (result, killed for time or memory)."""
    path = os.path.abspath(path)                                # the child runs in its own empty directory
    cap = limits.max_text_chars * 4 + (1 << 20)                 # UTF-8 text plus the JSON envelope
    try:
        with tempfile.TemporaryDirectory(prefix="aos-extract-") as cwd:
            kwargs: Dict[str, Any] = {}
            if _WINDOWS:
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs["start_new_session"] = True              # own process group: the kill reaches a bootloader's child too
            proc = subprocess.Popen((build_command(path, limits, timeout, scan) if scan is not None else build_command(path, limits, timeout)), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=child_env(), cwd=cwd, close_fds=True, shell=False, **kwargs)
            buf = bytearray()
            job_active = False
            over = threading.Event()
            mem_over = threading.Event()
            stop_watch = threading.Event()
            guard = child_memory.MemoryGuard(limits.max_child_memory_bytes)

            def pump() -> None:
                try:
                    while True:
                        chunk = proc.stdout.read(65536)         # type: ignore[union-attr]
                        if not chunk:
                            return
                        buf.extend(chunk)
                        if len(buf) > cap:
                            over.set()
                            _kill(proc)
                            return
                except (OSError, ValueError):
                    return

            reader = threading.Thread(target=pump, name="extract-pump", daemon=True)
            reader.start()
            watcher: Optional[threading.Thread] = None
            if guard.enabled:                                   # macOS, Windows: the parent bounds the child's memory (Linux: RLIMIT_AS)
                guard.attach(proc.pid)
                job_active = guard.job_active                   # (close() clears it: remember it for the diagnostics)

                def exceeded(_used: int) -> None:
                    mem_over.set()
                    _kill(proc)

                watcher = threading.Thread(target=child_memory.watch, args=(proc, guard, exceeded, stop_watch), name="extract-memory", daemon=True)
                watcher.start()
            timed_out = False
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill(proc)
            stop_watch.set()
            if watcher is not None:
                watcher.join(timeout=2)
            guard.close()
            reader.join(timeout=2)
            if reader.is_alive():                               # a descendant still holds the pipe: its group is alive, so the id is ours
                _kill(proc, group_alive=True)
                reader.join(timeout=2)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill(proc)
            if not reader.is_alive():
                try:
                    proc.stdout.close()                         # type: ignore[union-attr]
                except OSError:
                    pass
    except Exception:                                          # noqa: BLE001 - cannot spawn, cannot make a directory: unreadable, not a crash
        return skipped("unreadable"), False
    if timed_out or mem_over.is_set():                          # killed by the parent for time or memory
        return skipped("limit_exceeded"), True
    if over.is_set():                                           # output above its cap: killed, but it ended quickly
        return skipped("limit_exceeded"), False
    code = proc.returncode
    if code is not None and code < 0 and not buf:               # killed by a signal (CPU or memory limit)
        return skipped("limit_exceeded"), False
    _note_child(bytes(buf), job_active, limits)
    return _parse(bytes(buf), limits), False
