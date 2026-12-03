"""A durable idempotency store for the gateway: the same protocol as ``InMemoryIdempotencyStore`` (begin/complete/abandon/seed), on SQLite.

What changes when the store outlives the process, and what is decided about it:

* A **completed** entry survives a restart and is served as a replay until its time-to-live ends, in any process that opens the file.
* An **in-flight claim** is bound to the process that took it, and that process may be gone. A claim carries a lease. After the lease:
  a **read** claim can be taken again (re-running a read is harmless); a **write** claim is *not* released: it keeps answering
  ``IN_PROGRESS``, because the effect may have happened and nothing here can tell. The way out is ``seed`` (a result established by
  reconciliation) or the TTL; time alone never lets a write run twice. This is the same stance as the gateway's ``outcome_unknown``.
* Results are stored as JSON with a closed set of types (the gateway's own result classes and enums, tuples, plain data). A result
  that cannot be represented raises, and the gateway then releases the claim exactly as it does for the in-memory store.
* The size bound is on rows, per tenant and in total, like the in-memory store; completed writes are never evicted before their TTL.

Select it with ``AGENTIC_OS_IDEMPOTENCY_DB`` (a file path). The production profile requires a durable store and defaults the path
to the directory of ``AGENTIC_OS_AUTHORITY_DB`` or ``AGENTIC_OS_STATE_DIR``. Tests and the development profile without the variable keep
the in-memory store.
"""
from __future__ import annotations

import enum
import json
import os
import time
from dataclasses import fields, is_dataclass
from typing import Any, Callable, Mapping, Optional, Tuple

from agentic_os.integration._sqlite import SqliteFile

from .contracts import DataClass, EgressAction, GatewayDecision, GatewayResult, GatewayStatus, RiskTier
from .idempotency import (
    CONFLICT, DEFAULT_MAX_ENTRIES, DEFAULT_TTL_S, IN_PROGRESS, NEW, REPLAY, IdempotencyError, IdempotencyStoreFull,
)

ENV_DB = "AGENTIC_OS_IDEMPOTENCY_DB"
DEFAULT_LEASE_S = 15 * 60.0

_CLASSES = {c.__name__: c for c in (GatewayResult, GatewayDecision)}
_ENUMS = {e.__name__: e for e in (GatewayStatus, RiskTier, EgressAction, DataClass)}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency(
  tenant TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, result TEXT,
  keep INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, expires_at REAL NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
  PRIMARY KEY(tenant, key));
CREATE INDEX IF NOT EXISTS idempotency_done ON idempotency(tenant, done, created_at);
"""


def encode(value: Any) -> Any:
    if isinstance(value, enum.Enum):                       # before the scalar test: RiskTier is an IntEnum and must come back as one
        if type(value).__name__ not in _ENUMS:
            raise IdempotencyError(f"a {type(value).__name__} value cannot be stored durably")
        return {"__enum__": type(value).__name__, "v": value.name}
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if is_dataclass(value) and type(value).__name__ in _CLASSES:
        return {"__dc__": type(value).__name__, **{f.name: encode(getattr(value, f.name)) for f in fields(value)}}
    if isinstance(value, tuple):
        return {"__tuple__": [encode(v) for v in value]}
    if isinstance(value, list):
        return [encode(v) for v in value]
    if isinstance(value, Mapping):
        if not all(isinstance(k, str) for k in value):
            raise IdempotencyError("a result with non-string keys cannot be stored")
        return {"__map__": {k: encode(v) for k, v in value.items()}}
    raise IdempotencyError(f"a {type(value).__name__} result cannot be stored durably")


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(v) for v in value]
    if not isinstance(value, dict):
        return value
    if "__enum__" in value:
        return _ENUMS[value["__enum__"]][value["v"]]
    if "__tuple__" in value:
        return tuple(decode(v) for v in value["__tuple__"])
    if "__map__" in value:
        return {k: decode(v) for k, v in value["__map__"].items()}
    if "__dc__" in value:
        cls = _CLASSES[value["__dc__"]]
        return cls(**{k: decode(v) for k, v in value.items() if k != "__dc__"})
    raise IdempotencyError("unrecognised stored result")


class SqliteIdempotencyStore:
    def __init__(self, path: str, *, ttl_s: float = DEFAULT_TTL_S, max_entries: int = DEFAULT_MAX_ENTRIES,
                 max_entries_per_tenant: Optional[int] = None, lease_s: float = DEFAULT_LEASE_S,
                 clock: Callable[[], float] = time.time) -> None:
        if ttl_s <= 0 or max_entries < 1:
            raise ValueError("ttl_s must be positive and max_entries at least 1")
        self.ttl_s, self.max_entries, self.lease_s, self.clock = ttl_s, max_entries, lease_s, clock
        self.max_entries_per_tenant = max_entries_per_tenant or max_entries
        self._db = SqliteFile(path, _SCHEMA, what="idempotency store")

    def close(self) -> None:
        self._db.close()

    def __len__(self) -> int:
        with self._db.tx() as c:
            return int(c.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0])

    def _make_room(self, c, now: float, tenant: str) -> None:
        c.execute("DELETE FROM idempotency WHERE done=1 AND expires_at<=?", (now,))
        def over() -> bool:
            n_t = c.execute("SELECT COUNT(*) FROM idempotency WHERE tenant=?", (tenant,)).fetchone()[0]
            n = c.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0]
            return n_t >= self.max_entries_per_tenant or n >= self.max_entries
        while over():
            # the oldest completed READ of the tenant holding the most rows; completed writes and in-flight claims are never evicted
            victim = c.execute("SELECT tenant FROM idempotency GROUP BY tenant ORDER BY COUNT(*) DESC").fetchall()
            order = [tenant] + [r["tenant"] for r in victim if r["tenant"] != tenant]
            for t in order:
                row = c.execute("SELECT key FROM idempotency WHERE tenant=? AND done=1 AND keep=0 ORDER BY created_at LIMIT 1", (t,)).fetchone()
                if row:
                    c.execute("DELETE FROM idempotency WHERE tenant=? AND key=?", (t, row["key"]))
                    break
            else:
                raise IdempotencyStoreFull("the idempotency store is full of in-flight calls and completed writes")

    def begin(self, tenant: str, key: str, fingerprint: str, write: bool = False) -> Tuple[str, Any]:
        now = self.clock()
        with self._db.tx() as c:
            row = c.execute("SELECT * FROM idempotency WHERE tenant=? AND key=?", (tenant, key)).fetchone()
            if row is not None and row["done"] and now >= row["expires_at"]:
                c.execute("DELETE FROM idempotency WHERE tenant=? AND key=?", (tenant, key))
                row = None
            if row is None:
                self._make_room(c, now, tenant)
                c.execute("INSERT INTO idempotency(tenant,key,fingerprint,done,keep,created_at,lease_until) VALUES(?,?,?,0,?,?,?)",
                          (tenant, key, fingerprint, 1 if write else 0, now, now + self.lease_s))
                return NEW, None
            if row["fingerprint"] != fingerprint:
                return CONFLICT, None
            if row["done"]:
                return REPLAY, decode(json.loads(row["result"]))
            if now >= row["lease_until"] and not row["keep"]:
                c.execute("UPDATE idempotency SET lease_until=?, created_at=? WHERE tenant=? AND key=?", (now + self.lease_s, now, tenant, key))
                return NEW, None                  # an abandoned READ claim: the process that held it is gone and re-running a read is harmless
            return IN_PROGRESS, None              # a live claim, or a WRITE claim whose outcome nobody knows

    def complete(self, tenant: str, key: str, fingerprint: str, result: Any) -> None:
        text = json.dumps(encode(result), sort_keys=True)
        with self._db.tx() as c:
            c.execute("UPDATE idempotency SET done=1, result=?, expires_at=?, created_at=? WHERE tenant=? AND key=? AND done=0 AND fingerprint=?",
                      (text, self.clock() + self.ttl_s, self.clock(), tenant, key, fingerprint))

    def abandon(self, tenant: str, key: str, fingerprint: str) -> None:
        with self._db.tx() as c:
            c.execute("DELETE FROM idempotency WHERE tenant=? AND key=? AND done=0 AND fingerprint=?", (tenant, key, fingerprint))

    def seed(self, tenant: str, key: str, fingerprint: str, result: Any) -> None:
        text = json.dumps(encode(result), sort_keys=True)
        now = self.clock()
        with self._db.tx() as c:
            row = c.execute("SELECT done, lease_until, keep FROM idempotency WHERE tenant=? AND key=?", (tenant, key)).fetchone()
            if row is not None and not row["done"] and now < row["lease_until"]:
                return                            # a live call holds the claim: it will store its own result
            if row is None:
                self._make_room(c, now, tenant)
            else:
                c.execute("DELETE FROM idempotency WHERE tenant=? AND key=?", (tenant, key))
            c.execute("INSERT INTO idempotency(tenant,key,fingerprint,done,result,keep,created_at,expires_at) VALUES(?,?,?,1,?,1,?,?)",
                      (tenant, key, fingerprint, text, now, now + self.ttl_s))


def from_env(env: Optional[Mapping[str, str]] = None, *, production: Optional[bool] = None) -> Optional[SqliteIdempotencyStore]:
    """The durable store the environment asks for, or ``None`` to keep the in-memory one (tests, development without the variable).
    In the production profile the variable is not required: the path defaults beside the authority database or in the state directory."""
    env = os.environ if env is None else env
    path = (env.get(ENV_DB) or "").strip()
    if not path and production:
        base = os.path.dirname(os.path.abspath(env["AGENTIC_OS_AUTHORITY_DB"])) if env.get("AGENTIC_OS_AUTHORITY_DB", "").strip() \
            else (env.get("AGENTIC_OS_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".agentic-os"))
        path = os.path.join(base, "idempotency.db")
    return SqliteIdempotencyStore(path) if path else None
