"""Process-wide limits on extraction children, shared by every registration.

``isolated.KillBudget`` bounds ONE indexing run (three killed children). That alone is bypassed by asking again: every registration, every
repeated request and every concurrent request would get a new budget of three. This module holds what must be shared by all of them, for
the lifetime of the sidecar process:

* a cap on how many extraction children run at once (``max_children``, default 2), across all registrations;
* a rolling ledger of killed children (``max_kills`` within ``window_seconds``: 6 in 10 minutes by default); while it is full no PDF or
  DOCX file is extracted at all (the file is skipped as ``limit_exceeded``; plain text never needs a child and is unaffected);
* a memory of files that killed a child, by (path, size, mtime) and, when it costs little, by content digest, so the same file (or a copy
  of it under another name) is not run again until it changes.

Nothing is persisted: a restart of the sidecar forgets all of it (the hostile file is then tried again, once, and remembered again). All
state is guarded by one lock and only the parent process uses it (the extraction child never imports this module's state).

Bounds that follow (see tests/test_extraction_guard.py): at most ``max_children`` extraction children exist at any moment; the number of
children killed in any window is at most ``max_kills + max_children - 1`` (children that were already running when the ledger filled can
still be killed and counted); a file that killed a child costs one child until it changes.

Configuration (read once, when the first child is wanted): ``AOS_EXTRACT_MAX_CHILDREN``, ``AOS_EXTRACT_MAX_KILLS``,
``AOS_EXTRACT_KILL_WINDOW_SECONDS``, ``AOS_EXTRACT_SLOT_WAIT_SECONDS``; a missing, invalid, zero or negative value is the default
(``max_kills = 0`` is not "unlimited": the process-wide ledger cannot be switched off from the environment). The wall clock of one child
(20 s) is ``AOS_EXTRACT_TIMEOUT_SECONDS`` (1 to 120; the acceptance harness shortens it to bound its own run time).

``diagnostics()`` is what the installed build reports about all of this (``/api/context/state``, ``knowledge.extraction``): the limits, the
counters (never file names), how the memory cap is enforced on this OS and what the last child really had (the limits it applied to
itself on Linux, whether the Windows Job Object was active), so a qualification run reads enforcement instead of assuming it.
"""
from __future__ import annotations

import hashlib
import os
import sys
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, Mapping, Optional, Tuple

DEFAULT_MAX_CHILDREN = 2
DEFAULT_MAX_KILLS = 6
DEFAULT_WINDOW_SECONDS = 600.0
DEFAULT_SLOT_WAIT_SECONDS = 60.0
DEFAULT_CHILD_TIMEOUT = 20.0
MAX_REMEMBERED_FILES = 2048
HASH_MAX_BYTES = 20 * 1024 * 1024               # the extraction size cap: a larger file is refused by the worker anyway, so it is not hashed

# why a file was refused without starting a child (the skip reason is always the stable ``limit_exceeded``)
DETAILS = ("run_kill_budget", "process_kill_budget", "known_killer", "busy")


@dataclass(frozen=True)
class ProcessLimits:
    max_children: int = DEFAULT_MAX_CHILDREN        # extraction children running at once, across all registrations
    max_kills: int = DEFAULT_MAX_KILLS              # children killed (time or memory) within ``window_seconds``, across all registrations
    window_seconds: float = DEFAULT_WINDOW_SECONDS
    slot_wait_seconds: float = DEFAULT_SLOT_WAIT_SECONDS    # how long a file waits for a free child slot before it is skipped as busy

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "ProcessLimits":
        env = os.environ if env is None else env

        def num(name: str, default: float, cast: Callable[[str], float]) -> float:
            try:
                v = cast(str(env.get(name, "")).strip())
            except ValueError:
                return default
            return v if v > 0 else default

        return cls(max_children=int(num("AOS_EXTRACT_MAX_CHILDREN", DEFAULT_MAX_CHILDREN, int)),
                   max_kills=int(num("AOS_EXTRACT_MAX_KILLS", DEFAULT_MAX_KILLS, int)),
                   window_seconds=float(num("AOS_EXTRACT_KILL_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS, float)),
                   slot_wait_seconds=float(num("AOS_EXTRACT_SLOT_WAIT_SECONDS", DEFAULT_SLOT_WAIT_SECONDS, float)))


def default_child_timeout(env: Optional[Mapping[str, str]] = None) -> float:
    """The wall clock of one extraction child: 20 s, or ``AOS_EXTRACT_TIMEOUT_SECONDS`` when it is a number from 1 to 120."""
    env = os.environ if env is None else env
    try:
        v = float(str(env.get("AOS_EXTRACT_TIMEOUT_SECONDS", "")).strip())
    except ValueError:
        return DEFAULT_CHILD_TIMEOUT
    return v if 1.0 <= v <= 120.0 else DEFAULT_CHILD_TIMEOUT


def file_identity(path: str) -> Optional[Tuple[str, int, int]]:
    """(absolute path, size, mtime in ns) or None when the file cannot be examined (the child then reports it as unreadable)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (os.path.abspath(path), int(st.st_size), int(st.st_mtime_ns))


def content_digest(path: str) -> Optional[str]:
    """SHA-256 of the file when it is small enough to be extracted at all, else None. Cheap: at most the 20 MiB extraction cap, read once."""
    h = hashlib.sha256()
    try:
        n = 0
        with open(path, "rb") as f:
            while True:
                b = f.read(1 << 20)
                if not b:
                    return h.hexdigest()
                n += len(b)
                if n > HASH_MAX_BYTES:
                    return None
                h.update(b)
    except OSError:
        return None


class Slot:
    """What ``ExtractionGuard.admit`` hands back: either a held child slot (``refused`` is empty) or the reason none was given."""

    def __init__(self, guard: Optional["ExtractionGuard"], refused: str = "", identity: Optional[Tuple[str, int, int]] = None,
                 digest: Optional[str] = None):
        self._guard, self.refused, self.identity, self.digest = guard, refused, identity, digest

    def __bool__(self) -> bool:
        return not self.refused

    def release(self) -> None:
        g, self._guard = self._guard, None
        if g is not None:
            g._release()


class ExtractionGuard:
    def __init__(self, limits: Optional[ProcessLimits] = None, clock: Callable[[], float] = time.monotonic):
        self.limits = limits or ProcessLimits.from_env()
        self._clock = clock
        self._lock = threading.RLock()
        self._slots = threading.BoundedSemaphore(max(1, self.limits.max_children))
        self._running = 0
        self._kills: Deque[float] = deque()                      # monotonic times of kills still inside the window
        self._killers_by_identity: "OrderedDict[Tuple[str, int, int], None]" = OrderedDict()
        self._killers_by_digest: "OrderedDict[str, None]" = OrderedDict()
        self.total_kills = 0
        self.refused: Dict[str, int] = {d: 0 for d in DETAILS if d != "run_kill_budget"}
        self.peak_running = 0
        self.last_child: Optional[Dict[str, object]] = None      # what the most recent child reported about its own limits (note_child)

    def note_child(self, info: Dict[str, object]) -> None:
        with self._lock:
            self.last_child = dict(info)

    # ── queries ───────────────────────────────────────────────────────────────────────────────────────────
    def _window_kills(self) -> int:
        horizon = self._clock() - self.limits.window_seconds
        while self._kills and self._kills[0] < horizon:
            self._kills.popleft()
        return len(self._kills)

    def kills_in_window(self) -> int:
        with self._lock:
            return self._window_kills()

    def exhausted(self) -> bool:
        with self._lock:
            return self._window_kills() >= self.limits.max_kills

    def running(self) -> int:
        with self._lock:
            return self._running

    def snapshot(self) -> Dict[str, object]:
        """Counters for diagnostics and tests (never file names)."""
        with self._lock:
            return {"max_children": self.limits.max_children, "running": self._running, "peak_running": self.peak_running,
                    "kills_in_window": self._window_kills(), "max_kills": self.limits.max_kills, "window_seconds": self.limits.window_seconds,
                    "total_kills": self.total_kills, "remembered_files": len(self._killers_by_identity), "refused": dict(self.refused)}

    def _known_killer(self, identity: Optional[Tuple[str, int, int]], digest: Optional[str]) -> bool:
        return (identity is not None and identity in self._killers_by_identity) or (digest is not None and digest in self._killers_by_digest)

    # ── admission ─────────────────────────────────────────────────────────────────────────────────────────
    def admit(self, path: str, hash_size_limit: int = HASH_MAX_BYTES) -> Slot:
        """Ask to start ONE extraction child for ``path``. The answer is a held slot (release it when the child is gone) or a refusal naming
        the reason: ``process_kill_budget`` (too many kills across all registrations in the window), ``known_killer`` (this file, or a file with
        the same content, already killed a child and has not changed) or ``busy`` (no slot became free in ``slot_wait_seconds``)."""
        identity = file_identity(path)
        with self._lock:
            if self._window_kills() >= self.limits.max_kills:
                return self._refuse("process_kill_budget")
            check_digest = bool(self._killers_by_digest)
            known = self._known_killer(identity, None)
        if known:
            return self._refuse("known_killer")
        digest = content_digest(path) if check_digest and identity is not None and identity[1] <= hash_size_limit else None
        if digest is not None:
            with self._lock:
                if self._known_killer(None, digest):
                    return self._refuse("known_killer")
        if not self._slots.acquire(timeout=self.limits.slot_wait_seconds):
            return self._refuse("busy")
        with self._lock:                                         # the ledger or the memory may have changed while this request queued
            if self._window_kills() >= self.limits.max_kills:
                reason = "process_kill_budget"
            elif self._known_killer(identity, digest):
                reason = "known_killer"
            else:
                reason = ""
            if reason:
                self.refused[reason] += 1
            else:
                self._running += 1
                self.peak_running = max(self.peak_running, self._running)
        if reason:
            self._slots.release()
            return Slot(None, reason)
        return Slot(self, "", identity, digest)

    def _refuse(self, reason: str) -> Slot:
        with self._lock:
            self.refused[reason] += 1
        return Slot(None, reason)

    def _release(self) -> None:
        with self._lock:
            self._running -= 1
        self._slots.release()

    # ── what happened ─────────────────────────────────────────────────────────────────────────────────────
    def record_kill(self, path: str, slot: Optional[Slot] = None) -> None:
        """A child for ``path`` was killed for time or memory: count it in the window and remember the file until it changes."""
        identity = slot.identity if slot is not None and slot.identity is not None else file_identity(path)
        digest = slot.digest if slot is not None else None
        if digest is None and identity is not None and identity[1] <= HASH_MAX_BYTES:
            digest = content_digest(path)
        with self._lock:
            self._kills.append(self._clock())
            self.total_kills += 1
            if identity is not None:
                self._killers_by_identity[identity] = None
                self._killers_by_identity.move_to_end(identity)
                while len(self._killers_by_identity) > MAX_REMEMBERED_FILES:
                    self._killers_by_identity.popitem(last=False)
            if digest is not None:
                self._killers_by_digest[digest] = None
                self._killers_by_digest.move_to_end(digest)
                while len(self._killers_by_digest) > MAX_REMEMBERED_FILES:
                    self._killers_by_digest.popitem(last=False)


def diagnostics(guard: Optional["ExtractionGuard"] = None, memory_cap_bytes: int = 0) -> Dict[str, object]:
    """What this build says about extraction limits (no file names). ``memory_enforcement`` is how the cap is held on THIS operating system."""
    g = guard or process_guard()
    if sys.platform.startswith("linux"):
        how = "rlimit_as"                                          # the child lowers its own address-space limit; nothing is polled
    elif os.name == "nt":
        how = "job_object+polling"
    else:
        how = "polling"                                            # macOS and other POSIX: the parent reads the child's group memory every 0.1 s
    with g._lock:
        last = dict(g.last_child) if g.last_child else None
    return {"limits": {"max_children": g.limits.max_children, "max_kills": g.limits.max_kills, "window_seconds": g.limits.window_seconds,
                       "slot_wait_seconds": g.limits.slot_wait_seconds, "child_timeout_seconds": default_child_timeout()},
            "memory_cap_bytes": memory_cap_bytes, "memory_enforcement": how, "counters": g.snapshot(), "last_child": last}


_guard: Optional[ExtractionGuard] = None
_guard_lock = threading.Lock()


def process_guard() -> ExtractionGuard:
    """The one guard of this process (made from the environment on first use)."""
    global _guard
    with _guard_lock:
        if _guard is None:
            _guard = ExtractionGuard()
        return _guard


def configure(limits: Optional[ProcessLimits] = None, clock: Callable[[], float] = time.monotonic) -> ExtractionGuard:
    """Replace the process guard with a fresh one (empty ledger, empty memory): for an embedder with its own limits, and for tests."""
    global _guard
    with _guard_lock:
        _guard = ExtractionGuard(limits, clock)
        return _guard


def reset() -> None:
    """Forget everything and re-read the environment at the next use (tests)."""
    global _guard
    with _guard_lock:
        _guard = None
