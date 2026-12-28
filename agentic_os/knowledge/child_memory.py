"""A memory cap for the extraction child, on every OS.

``RLIMIT_AS`` (set by ``extract_worker.apply_rlimits``) bounds the child on Linux. macOS ignores it and Windows has no equivalent, so
there the PARENT bounds the child: it polls the child's memory every ``POLL_INTERVAL`` seconds and kills it when it is above the cap.
The skip reason is the existing ``limit_exceeded``.

* macOS and other POSIX systems except Linux: resident memory of the child's whole process group (the frozen sidecar is a one-file
  build, so the real parser is a grandchild of the process the parent started), read with ``ps -o rss= -g PGID``.
* Windows: the child is also put into a Job Object whose per-process memory limit is a quarter above the cap, so one large allocation
  between two polls is refused by the OS (Python raises ``MemoryError``; the child then answers ``limit_exceeded`` itself). Job members
  include the children of the child. The polling reads the job's peak per-process commit, or, when no job could be made, the child's
  own commit (``PagefileUsage``). EVERY Windows call here is best effort: if one fails the guard is simply not enforcing, and the
  parent's wall-clock kill (isolated.DEFAULT_TIMEOUT) remains. This module could not be run on Windows when it was written: its
  structure sizes are checked by a test on every OS (tests/test_knowledge_hostile_inputs.py) and the first Windows run must be
  recorded in the build qualification.
* Linux: nothing is polled; ``RLIMIT_AS`` (twice the cap, because address space is larger than resident memory) is the bound.
"""
from __future__ import annotations

import ctypes
import functools
import os
import subprocess
import sys
import threading
from typing import Any, Callable, Optional
from agentic_os._platform.child_env import child_environment

POLL_INTERVAL = 0.1
JOB_SLACK_NUM, JOB_SLACK_DEN = 5, 4           # the Job Object refuses allocations at cap * 5/4; the polling kills at cap
_WINDOWS = os.name == "nt"

# Windows constants (winnt.h / jobapi2.h)
_PROCESS_TERMINATE, _PROCESS_SET_QUOTA, _PROCESS_QUERY_LIMITED_INFORMATION = 0x0001, 0x0100, 0x1000
_JOB_OBJECT_LIMIT_PROCESS_MEMORY, _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x0100, 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9


def polling_applies() -> bool:
    """True where the parent has to watch the child's memory (everywhere except Linux, whose RLIMIT_AS is enforced)."""
    return not sys.platform.startswith("linux")


# ── Windows structures: fixed-width types, so the layout is the same on every OS and can be checked off Windows ──────────────────
@functools.lru_cache(maxsize=None)
def _win_structures() -> Any:
    u32, i64, usize = ctypes.c_uint32, ctypes.c_int64, ctypes.c_size_t

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", i64), ("PerJobUserTimeLimit", i64), ("LimitFlags", u32), ("MinimumWorkingSetSize", usize),
                    ("MaximumWorkingSetSize", usize), ("ActiveProcessLimit", u32), ("Affinity", usize), ("PriorityClass", u32),
                    ("SchedulingClass", u32)]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", IO_COUNTERS), ("ProcessMemoryLimit", usize),
                    ("JobMemoryLimit", usize), ("PeakProcessMemoryUsed", usize), ("PeakJobMemoryUsed", usize)]

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [("cb", u32), ("PageFaultCount", u32), ("PeakWorkingSetSize", usize), ("WorkingSetSize", usize),
                    ("QuotaPeakPagedPoolUsage", usize), ("QuotaPagedPoolUsage", usize), ("QuotaPeakNonPagedPoolUsage", usize),
                    ("QuotaNonPagedPoolUsage", usize), ("PagefileUsage", usize), ("PeakPagefileUsage", usize)]

    class NS:
        pass

    ns = NS()
    ns.JOBOBJECT_EXTENDED_LIMIT_INFORMATION = JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    ns.PROCESS_MEMORY_COUNTERS = PROCESS_MEMORY_COUNTERS
    return ns


def _kernel32() -> Any:                                        # pragma: no cover - Windows only
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)         # type: ignore[attr-defined]
    k.OpenProcess.restype, k.OpenProcess.argtypes = wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.CreateJobObjectW.restype, k.CreateJobObjectW.argtypes = wintypes.HANDLE, [ctypes.c_void_p, wintypes.LPCWSTR]
    k.SetInformationJobObject.restype = wintypes.BOOL
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.QueryInformationJobObject.restype = wintypes.BOOL
    k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
    k.AssignProcessToJobObject.restype, k.AssignProcessToJobObject.argtypes = wintypes.BOOL, [wintypes.HANDLE, wintypes.HANDLE]
    k.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    k.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    k.CloseHandle.restype, k.CloseHandle.argtypes = wintypes.BOOL, [wintypes.HANDLE]
    return k


def posix_group_rss(pgid: int) -> Optional[int]:
    """Resident bytes of every process in the group (the child was started with ``start_new_session``, so its pid is the group id)."""
    ps = "/bin/ps" if os.path.exists("/bin/ps") else "ps"
    try:
        out = subprocess.run([ps, "-o", "rss=", "-g", str(pgid)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=2, check=False, env=child_environment()).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    kib = [int(t) for t in out.split() if t.isdigit()]
    return sum(kib) * 1024 if kib else None


class MemoryGuard:
    """What the parent knows about one child's memory. ``attach`` once after the spawn, ``usage`` while it runs, ``close`` at the end."""

    def __init__(self, cap_bytes: int):
        self.cap = cap_bytes
        self.job_active = False                                 # Windows: the child is in a Job Object with a memory limit
        self._k: Any = None
        self._proc_handle: Any = None
        self._job: Any = None

    @property
    def enabled(self) -> bool:
        return self.cap > 0 and (polling_applies() or _WINDOWS)

    def attach(self, pid: int) -> None:
        """Windows: open the child, make a Job Object with a per-process memory limit and put the child in it. Never raises."""
        if not _WINDOWS or not self.enabled:
            return
        try:                                                   # pragma: no cover - Windows only
            k = self._k = _kernel32()
            st = _win_structures()
            handle = k.OpenProcess(_PROCESS_TERMINATE | _PROCESS_SET_QUOTA | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return
            self._proc_handle = handle
            job = k.CreateJobObjectW(None, None)
            if not job:
                return
            info = st.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_PROCESS_MEMORY | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            info.ProcessMemoryLimit = self.cap * JOB_SLACK_NUM // JOB_SLACK_DEN
            if (k.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(info), ctypes.sizeof(info))
                    and k.AssignProcessToJobObject(job, handle)):
                self._job, self.job_active = job, True
            else:
                k.CloseHandle(job)
        except Exception:                                      # noqa: BLE001 - the guard is best effort: polling and the wall clock remain
            self.job_active = False

    def usage(self, pid: int) -> Optional[int]:
        """Bytes in use by the child now (None when unknown)."""
        try:
            if _WINDOWS:                                       # pragma: no cover - Windows only
                st, k = _win_structures(), self._k
                if k is None:
                    return None
                if self.job_active:
                    info = st.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                    if k.QueryInformationJobObject(self._job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(info),
                                                   ctypes.sizeof(info), None):
                        return int(info.PeakProcessMemoryUsed)
                if self._proc_handle:
                    pmc = st.PROCESS_MEMORY_COUNTERS()
                    pmc.cb = ctypes.sizeof(pmc)
                    if k.K32GetProcessMemoryInfo(self._proc_handle, ctypes.byref(pmc), pmc.cb):
                        return int(pmc.PagefileUsage)
                return None
            return posix_group_rss(pid) if polling_applies() else None
        except Exception:                                      # noqa: BLE001
            return None

    def close(self) -> None:
        for h in (self._job, self._proc_handle):
            if h and self._k is not None:
                try:
                    self._k.CloseHandle(h)                     # pragma: no cover - Windows only
                except Exception:                              # noqa: BLE001
                    pass
        self._job = self._proc_handle = None
        self.job_active = False


def watch(proc: "subprocess.Popen[bytes]", guard: MemoryGuard, on_exceed: Callable[[int], None], stop: threading.Event,
          interval: float = POLL_INTERVAL) -> None:
    """Poll ``guard.usage`` until the child ends or ``stop`` is set; call ``on_exceed(bytes)`` once when it is above the cap."""
    while not stop.is_set() and proc.poll() is None:
        used = guard.usage(proc.pid)
        if used is not None and used > guard.cap:
            on_exceed(used)
            return
        stop.wait(interval)
