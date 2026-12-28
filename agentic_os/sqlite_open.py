"""Opening a SQLite store that several processes may open at the same moment.

``sqlite3.connect(timeout=...)`` installs a busy handler, but SQLite does not call it everywhere. Switching a file to WAL
needs an exclusive lock, and when two connections both hold a shared lock and both want to go further, SQLite answers
``database is locked`` at once instead of waiting, because waiting could deadlock. Several processes opening the same
fresh file therefore crash at ``PRAGMA journal_mode=WAL`` even with a 30 s timeout. A schema statement in WAL mode can be
refused the same way when another connection committed in between (a stale snapshot).

:func:`connect` sets the busy timeout before any statement, switches to WAL only when the file is not WAL already, and
retries a busy refusal until the same timeout runs out. :func:`retry_busy` gives schema setup the same treatment; the
setup it retries must be safe to repeat (``CREATE ... IF NOT EXISTS``, a check before each change). Durability settings
are unchanged: the store is WAL as before, and ``synchronous`` is left as each store sets it.
"""
from __future__ import annotations

import random
import sqlite3
import time
from typing import Callable, TypeVar

__all__ = ["BUSY_TIMEOUT_S", "connect", "ensure_wal", "is_busy", "retry_busy"]

BUSY_TIMEOUT_S = 30.0
T = TypeVar("T")


def is_busy(e: BaseException) -> bool:
    """True for SQLite's "locked"/"busy" refusals, the ones that pass when the other connection is done."""
    if not isinstance(e, sqlite3.OperationalError):
        return False
    text = str(e).lower()
    return "locked" in text or "busy" in text


def retry_busy(fn: Callable[[], T], timeout: float = BUSY_TIMEOUT_S) -> T:
    """``fn()``, run again while SQLite refuses it as busy, until ``timeout`` seconds have passed (then the last error is raised).
    The pause between tries grows from a few milliseconds and is jittered so that processes started together spread out."""
    deadline = time.monotonic() + timeout
    pause = 0.005
    while True:
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if not is_busy(e) or time.monotonic() >= deadline:
                raise
        time.sleep(min(pause * (0.5 + random.random()), max(0.0, deadline - time.monotonic())))
        pause = min(pause * 2, 0.25)


def ensure_wal(c: sqlite3.Connection, timeout: float = BUSY_TIMEOUT_S) -> None:
    """Put the file in WAL mode unless it already is, waiting out a concurrent opener. A file that cannot be WAL (``:memory:``)
    keeps the mode SQLite gives it, as an unconditional ``PRAGMA journal_mode=WAL`` would."""
    def switch() -> None:
        if str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            c.execute("PRAGMA journal_mode=WAL")
    retry_busy(switch, timeout)


def connect(path, *, timeout: float = BUSY_TIMEOUT_S, wal: bool = True, **kwargs) -> sqlite3.Connection:
    """``sqlite3.connect(path, timeout=timeout, **kwargs)`` that is safe to call from several processes on a fresh file: the busy
    timeout applies before the first statement, and the WAL switch waits for a concurrent opener instead of failing."""
    c = sqlite3.connect(path, timeout=timeout, **kwargs)
    if wal:
        try:
            ensure_wal(c, timeout)
        except BaseException:
            c.close()
            raise
    return c
