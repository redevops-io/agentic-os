"""A small durable SQLite file for the integration stores: one connection per thread, explicit transactions, private permissions.

``BEGIN IMMEDIATE`` makes every write transaction exclusive across threads and processes, which is what the claim/lease and
insert-if-absent patterns in the inbox, outbox, consent store and idempotency store rely on. ``synchronous=FULL`` means a
commit that returned survives a power cut; ``busy_timeout`` makes a contending writer wait instead of failing.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import warnings


class SqliteFile:
    def __init__(self, path: str, schema: str, *, what: str = "integration store") -> None:
        if not path or path == ":memory:":
            raise ValueError(f"a durable {what} needs a file path")
        self.path = path
        self._tl = threading.local()
        d = os.path.dirname(os.path.abspath(path))
        existed = os.path.isdir(d)
        os.makedirs(d, mode=0o700, exist_ok=True)
        if existed and os.stat(d).st_mode & 0o077:
            warnings.warn(f"{what} directory {d} is accessible to other users", RuntimeWarning)
        old = os.umask(0o077)                           # new db/-wal/-shm files are created 0600
        try:
            self.conn().executescript(schema)
        finally:
            os.umask(old)
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(path + suffix, 0o600)
            except OSError:
                pass

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._tl, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")
            c.row_factory = sqlite3.Row
            self._tl.c = c
        return c

    def tx(self) -> "_Tx":
        return _Tx(self.conn())

    def close(self) -> None:
        c = getattr(self._tl, "c", None)
        if c is not None:
            c.close()
            self._tl.c = None


class _Tx:
    def __init__(self, c: sqlite3.Connection) -> None:
        self.c = c

    def __enter__(self) -> sqlite3.Connection:
        self.c.execute("BEGIN IMMEDIATE")
        return self.c

    def __exit__(self, et, ev, tb) -> bool:
        self.c.execute("COMMIT" if et is None else "ROLLBACK")
        return False
