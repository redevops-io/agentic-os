"""Idempotency for the gateway: what a key is bound to, and the bounded store that remembers it.

A client-chosen idempotency key makes a retry safe: the second call with the same key returns the stored result and the effect is not
executed again. This module defines the two things that make that safe to serve:

* the **fingerprint** a key is bound to (:func:`fingerprint`): a SHA-256 over a canonical form of the execution scope (tenant, workspace,
  subject, the resolved authority key, the capability) and the action's arguments. A key reused with a different fingerprint is a
  conflict, never a replay;
* the **store** (:class:`InMemoryIdempotencyStore`): an atomic claim per key (so concurrent retries execute once), a time-to-live and a
  size bound. An in-flight claim is never evicted.

Canonical form of the arguments (stable across processes and releases of this module): ``idempotency_key`` is dropped (it is the key, not
an input); strings are NFC-normalised; an integral float becomes an int (``1.0`` and ``1`` are the same argument; ``True`` stays a bool);
mapping keys are sorted and must be strings; tuples and lists are the same sequence; anything else that JSON cannot carry is rejected
rather than stringified. The result is JSON with sorted keys and no insignificant whitespace, bounded by ``MAX_CANONICAL_BYTES`` and
``MAX_DEPTH``; a larger or deeper argument set cannot be bound to a key and the call fails closed.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
import hashlib
import json
import threading
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol, Tuple

MAX_KEY_CHARS = 256
MAX_DEPTH = 16
MAX_CANONICAL_BYTES = 256 * 1024
DEFAULT_TTL_S = 24 * 3600.0
DEFAULT_MAX_ENTRIES = 10_000

NEW, REPLAY, CONFLICT, IN_PROGRESS = "new", "replay", "conflict", "in_progress"


class IdempotencyError(ValueError):
    """The key or the arguments cannot be bound (too long, too large, too deep, not JSON). The gateway fails the call closed."""


class IdempotencyStoreFull(RuntimeError):
    """Every slot holds an in-flight claim, so nothing can be evicted to make room."""


def _normal(value: Any, depth: int) -> Any:
    if depth > MAX_DEPTH:
        raise IdempotencyError("arguments are nested too deeply to bind to an idempotency key")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise IdempotencyError("a non-finite number cannot be bound to an idempotency key")
        return int(value) if value.is_integer() else value
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, Mapping):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise IdempotencyError("argument names must be strings")
            name = unicodedata.normalize("NFC", k)
            if name in out:
                raise IdempotencyError("two argument names are the same after normalisation")
            out[name] = _normal(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_normal(v, depth + 1) for v in value]
    raise IdempotencyError(f"a {type(value).__name__} argument cannot be bound to an idempotency key")


def canonical_arguments(arguments: Mapping[str, Any]) -> str:
    """The canonical JSON of the arguments that identify an action (see the module docstring)."""
    body = {k: v for k, v in dict(arguments or {}).items() if k != "idempotency_key"}
    text = json.dumps(_normal(body, 0), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    if len(text) > MAX_CANONICAL_BYTES:
        raise IdempotencyError("arguments are too large to bind to an idempotency key")
    return text


def normalise_key(key: Any) -> str:
    text = unicodedata.normalize("NFC", str(key))
    if not text or len(text) > MAX_KEY_CHARS:
        raise IdempotencyError(f"an idempotency key must be 1..{MAX_KEY_CHARS} characters")
    return text


def fingerprint(*, tenant: str, workspace: str, subject: str, authority_key: str, capability: str, arguments: Mapping[str, Any]) -> str:
    """What an idempotency key is bound to. Two requests with the same key replay each other only if this is equal."""
    scope = json.dumps([tenant, workspace, subject, authority_key, capability], separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256((scope + "\n" + canonical_arguments(arguments)).encode("utf-8")).hexdigest()


class IdempotencyStore(Protocol):
    """Remembers the result of an idempotent call under (tenant, key), bound to a fingerprint.

    ``begin`` is atomic: of any number of concurrent callers presenting the same (tenant, key), exactly one gets ``NEW`` (it holds the claim and
    will execute); the others get ``IN_PROGRESS``, or ``REPLAY`` once the claim is completed, or ``CONFLICT`` if their fingerprint differs.
    A claim ends with ``complete`` (the result is stored) or ``abandon`` (nothing is stored; a retry may claim again). ``seed`` records a
    result that an operator established by reconciliation. ``write=True`` marks the claim as a side-effecting call: a store must not evict the
    completed entry of a write before its time-to-live ends (a retry would send the write again) and should refuse a new claim instead."""

    def begin(self, tenant: str, key: str, fingerprint: str, write: bool = False) -> Tuple[str, Any]: ...
    def complete(self, tenant: str, key: str, fingerprint: str, result: Any) -> None: ...
    def abandon(self, tenant: str, key: str, fingerprint: str) -> None: ...
    def seed(self, tenant: str, key: str, fingerprint: str, result: Any) -> None: ...


@dataclass
class _Entry:
    fingerprint: str
    result: Any = None
    done: bool = False
    expires_at: float = 0.0
    keep: bool = False                    # the call is a write: its completed entry is not evicted before its TTL ends


@dataclass
class InMemoryIdempotencyStore:
    """Process-local store: a time-to-live (``ttl_s``, measured on ``clock``, wall-clock time by default) and a bound on the number of entries
    (``max_entries``, shared by all tenants; ``max_entries_per_tenant`` optionally caps one tenant lower). When the store is full, the oldest *completed*
    entry of the tenant that holds the most entries is evicted, so a busy tenant evicts its own keys before another tenant's. Only completed *reads* are
    evictable: the completed entry of a write (``begin(..., write=True)``, and any reconciled result) is kept until its TTL ends, because evicting it
    would let a retry send the write again. An in-flight claim is never evicted either. If nothing can be evicted a new claim, read or write, is refused
    (:class:`IdempotencyStoreFull`, which the gateway reports as ``gateway_error``) rather than the bound exceeded. The
    bound counts entries, not bytes. After its TTL or eviction a key is simply unknown here: whether a write was sent is
    held by the authority ledger (``outcome_unknown``, ``already_executed``); without one a retry executes again. An in-flight claim has no timeout. Not shared between processes."""

    ttl_s: float = DEFAULT_TTL_S
    max_entries: int = DEFAULT_MAX_ENTRIES
    max_entries_per_tenant: Optional[int] = None
    clock: Callable[[], float] = time.time
    _count: "dict[str, int]" = field(default_factory=dict, repr=False)
    _entries: "OrderedDict[Tuple[str, str], _Entry]" = field(default_factory=OrderedDict, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self) -> None:
        if self.max_entries_per_tenant is None:
            self.max_entries_per_tenant = self.max_entries
        if self.ttl_s <= 0 or self.max_entries < 1 or self.max_entries_per_tenant < 1:
            raise ValueError("ttl_s must be positive and the entry bounds at least 1")

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _drop(self, ident: Tuple[str, str]) -> None:
        del self._entries[ident]
        self._count[ident[0]] -= 1
        if not self._count[ident[0]]:
            del self._count[ident[0]]

    def _add(self, ident: Tuple[str, str], entry: _Entry) -> None:
        self._entries[ident] = entry
        self._count[ident[0]] = self._count.get(ident[0], 0) + 1

    def _live(self, ident: Tuple[str, str], now: float) -> Optional[_Entry]:
        e = self._entries.get(ident)
        if e is not None and e.done and now >= e.expires_at:
            self._drop(ident)                                     # expired: forgotten (an in-flight claim has no expiry)
            return None
        return e

    def _evict_oldest_completed(self, tenant: str) -> bool:
        for ident, e in self._entries.items():                    # insertion order is completion order
            if ident[0] == tenant and e.done and not e.keep:
                self._drop(ident)
                return True
        return False

    def _make_room(self, now: float, tenant: str) -> None:
        if len(self._entries) < self.max_entries and self._count.get(tenant, 0) < self.max_entries_per_tenant:
            return
        for ident in [i for i, e in self._entries.items() if e.done and now >= e.expires_at]:
            self._drop(ident)
        while self._count.get(tenant, 0) >= self.max_entries_per_tenant:
            if not self._evict_oldest_completed(tenant):
                raise IdempotencyStoreFull("this tenant's share of the idempotency store is full of in-flight calls and completed writes")
        while len(self._entries) >= self.max_entries:
            for victim in sorted(self._count, key=lambda x: -self._count[x]):       # the tenant holding the most entries pays first
                if self._evict_oldest_completed(victim):
                    break
            else:
                raise IdempotencyStoreFull("the idempotency store is full of in-flight calls and completed writes")

    def begin(self, tenant: str, key: str, fingerprint: str, write: bool = False) -> Tuple[str, Any]:
        with self._lock:
            now, ident = self.clock(), (tenant, key)
            e = self._live(ident, now)
            if e is None:
                self._make_room(now, tenant)
                self._add(ident, _Entry(fingerprint, keep=bool(write)))
                return NEW, None
            if e.fingerprint != fingerprint:
                return CONFLICT, None
            if not e.done:
                return IN_PROGRESS, None
            return REPLAY, copy.deepcopy(e.result)

    def complete(self, tenant: str, key: str, fingerprint: str, result: Any) -> None:
        with self._lock:
            e = self._entries.get((tenant, key))
            if e is None or e.done or e.fingerprint != fingerprint:
                return                                                         # not our claim: never overwrite someone else's entry
            e.result, e.done, e.expires_at = copy.deepcopy(result), True, self.clock() + self.ttl_s
            self._entries.move_to_end((tenant, key))                           # eviction order is by completion

    def abandon(self, tenant: str, key: str, fingerprint: str) -> None:
        with self._lock:
            e = self._entries.get((tenant, key))
            if e is not None and not e.done and e.fingerprint == fingerprint:
                self._drop((tenant, key))

    def seed(self, tenant: str, key: str, fingerprint: str, result: Any) -> None:
        with self._lock:
            now, ident = self.clock(), (tenant, key)
            e = self._live(ident, now)
            if e is not None and not e.done:
                return                                                         # a call is in flight under this key: it will store its own result
            if e is None:
                self._make_room(now, tenant)
            elif ident in self._entries:
                self._drop(ident)
            self._add(ident, _Entry(fingerprint, copy.deepcopy(result), True, now + self.ttl_s, keep=True))


def private_store_path(path):
    """Reject symlinks and group/world access before connecting to a shared store."""
    import os
    import stat
    if not path or str(path) == ":memory:":
        raise ValueError("shared state requires a file")
    path = os.path.abspath(path)
    if os.path.islink(path):
        raise PermissionError("shared store must not be a symlink")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.geteuid())):
            raise PermissionError("shared store must be private")
    finally:
        os.close(fd)
    return path


class SqliteIdempotencyStore:
    """Shared gateway claims. Store the database in a private, persistent service directory.

    Each invocation gets its own handle with an unguessable owner. A crashed write
    remains pending until verified reconciliation. Only completed reads age out.
    """

    def __init__(self, path, *, ttl_s=DEFAULT_TTL_S, clock=time.time, max_entries=DEFAULT_MAX_ENTRIES):
        import math
        if not path or str(path) == ":memory:" or not math.isfinite(ttl_s) or ttl_s <= 0 or max_entries < 1:
            raise ValueError("a durable path and positive retention limits are required")
        self.path = private_store_path(path)
        self.ttl_s, self.clock, self.max_entries = ttl_s, clock, max_entries
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS gateway_calls (
                tenant TEXT NOT NULL, key TEXT NOT NULL, fp TEXT NOT NULL, owner TEXT NOT NULL,
                writing INTEGER NOT NULL, result TEXT, expires REAL, lease TEXT, PRIMARY KEY(tenant,key))""")

    @contextmanager
    def _transaction(self):
        from .. import sqlite_open
        db = sqlite_open.connect(self.path)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _encode(result):
        from dataclasses import asdict
        from .contracts import GatewayResult
        if not isinstance(result, GatewayResult):
            raise TypeError("expected a gateway result")
        return json.dumps(asdict(result), allow_nan=False, default=lambda value: value.value)

    @staticmethod
    def _decode(value):
        from .contracts import DataClass, EgressAction, GatewayDecision, GatewayResult, GatewayStatus, RiskTier
        data = json.loads(value)
        decision = data["decision"]
        decision["risk_tier"] = RiskTier(decision["risk_tier"])
        decision["egress_action"] = EgressAction(decision["egress_action"])
        decision["policy_rule_ids"] = tuple(decision["policy_rule_ids"])
        data["decision"] = GatewayDecision(**decision)
        data["status"] = GatewayStatus(data["status"])
        data["data_classes"] = tuple(DataClass(v) for v in data["data_classes"])
        for key in ("source_refs", "evidence_refs"):
            data[key] = tuple(data[key])
        return GatewayResult(**data)

    def begin(self, tenant, key, fingerprint, write=False):
        import secrets
        ident = tenant, key
        with self._transaction() as db:
            db.execute("DELETE FROM gateway_calls WHERE writing=0 AND expires<=?", (self.clock(),))
            row = db.execute("SELECT fp,result FROM gateway_calls WHERE tenant=? AND key=?", ident).fetchone()
            if row:
                if row[0] != fingerprint:
                    return CONFLICT, None
                return (IN_PROGRESS, None) if row[1] is None else (REPLAY, self._decode(row[1]))
            if db.execute("SELECT COUNT(*) FROM gateway_calls").fetchone()[0] >= self.max_entries:
                raise IdempotencyStoreFull("shared replay store full")
            owner = secrets.token_hex(24)
            db.execute("INSERT INTO gateway_calls VALUES (?,?,?,?,?,NULL,NULL,NULL)", (*ident, fingerprint, owner, int(write)))
            return NEW, owner

    def _finish(self, tenant, key, fingerprint, result, owner):
        ident = tenant, key
        where = " WHERE tenant=? AND key=? AND fp=? AND owner=? AND result IS NULL"
        args = (*ident, fingerprint, owner)
        with self._transaction() as db:
            if result is None:
                db.execute("DELETE FROM gateway_calls" + where, args)
            else:
                db.execute("UPDATE gateway_calls SET result=?, expires=?" + where,
                                    (self._encode(result), self.clock() + self.ttl_s, *args))

    def complete(self, tenant, key, fingerprint, result, *, owner):
        if result is None:
            raise TypeError("expected a gateway result")
        self._finish(tenant, key, fingerprint, result, owner)

    def abandon(self, tenant, key, fingerprint, *, owner):
        self._finish(tenant, key, fingerprint, None, owner)

    def dispatched(self, tenant, key, fingerprint, lease, *, owner):
        """Fence the winning claim before sending. An interrupted dispatch stays pending."""
        with self._transaction() as db:
            if not db.execute(
                """UPDATE gateway_calls SET lease=? WHERE tenant=? AND key=? AND fp=? AND owner=?
                   AND result IS NULL AND lease IS NULL""", (lease, tenant, key, fingerprint, owner)).rowcount:
                raise IdempotencyError("stale gateway claim")

    def resolve(self, tenant, key, fingerprint, lease, result):
        """Only the exact dispatched attempt can be released or completed by reconciliation."""
        with self._transaction() as db:
            args = tenant, key, fingerprint, lease
            where = " WHERE tenant=? AND key=? AND fp=? AND lease=? AND result IS NULL"
            if result is None:
                db.execute("DELETE FROM gateway_calls" + where, args)
            else:
                db.execute("UPDATE gateway_calls SET result=?, owner='' " + where, (self._encode(result), *args))

    def seed(self, tenant, key, fingerprint, result):
        with self._transaction() as db:
            db.execute("""INSERT OR IGNORE INTO gateway_calls VALUES (?,?,?,'',1,?,NULL,NULL)""",
                       (tenant, key, fingerprint, self._encode(result)))
