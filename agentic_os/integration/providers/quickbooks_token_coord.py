"""Safe QuickBooks refresh-token rotation across processes, and a Vault-backed home for the token.

Intuit rotates the refresh token on EVERY refresh. :class:`.quickbooks_core.QuickBooksTokenManager` (byte-pinned, not edited here)
serialises refreshes inside one process and persists the new token before handing out the access token. Two processes sharing one
token store can still race: both read refresh token R1, both refresh, the second response (R3) overwrites the first (R2) or the
other way round, and one of them ends up holding a dead token. This module closes that gap without touching the pinned core:

* a **lock around the refresh** (``flock`` on a lock file locally; a CAS-protected lease inside the Vault secret for the shared store);
* a **sequence number on the record** with compare-and-swap on save (local: checked under the file lock; Vault: KV v2 ``cas`` equals
  the secret's version). A save based on a stale sequence raises :class:`StaleTokenRecord` and never overwrites a newer record;
* **adopt, don't refresh again**: after taking the lock the manager re-reads the store; if another process already rotated the token
  (the sequence moved) and its access token is still valid, that one is used and Intuit is not called;
* **the previous record is kept until the new one is durable**: saves are atomic (temp + fsync + rename locally; one KV v2 PATCH in
  Vault) and each new record carries ``previous_refresh_token``. If the save fails, the manager keeps the rotated record in memory
  AND in a 0600 recovery file next to the store, and flushes it first on the next call; a crash between Intuit's answer and the
  save leaves the old record intact, never a half-written or older-over-newer one.

Whether Intuit still honours the previous refresh token after a rotation is NOT verified here: the fake endpoint in the tests models
both answers, and in the unrecoverable case the failure is loud (``auth_revoked``: run the connect step again), never silent.

Vault: the secret (default ``vibexgen/intuit-test``) already holds the client id and secret. This store only ever sends a KV v2
**PATCH** (``application/merge-patch+json``) that sets its own keys, so the others are preserved; it never replaces the whole secret.
It needs the ``patch`` capability on that single data path (plus ``read``); see ``docs/STRIPE_QUICKBOOKS_INTEGRATION.md`` for the
minimal policy. The token comes from ``VAULT_TOKEN`` in the environment and is never printed, logged or put in an error.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Tuple

from . import quickbooks_core as core

__all__ = ["StaleTokenRecord", "LockTimeout", "SequencedFileStore", "VaultTokenStore", "CoordinatedTokenManager",
           "migrate_local_to_vault", "store_from_env", "vault_store_from_env", "approle_login", "build_token_manager", "VAULT_KEY_RECORD", "VAULT_KEY_LEASE"]

VAULT_KEY_RECORD = "QUICKBOOKS_TOKEN_RECORD"      # one JSON value: refresh_token, access_token, expiries, seq, previous_refresh_token
VAULT_KEY_LEASE = "QUICKBOOKS_TOKEN_LEASE"        # "<owner>:<expires_at>" while a refresh is in flight
LEASE_SECONDS = 60.0


class StaleTokenRecord(OSError):
    """A save was based on a record that is no longer the stored one (another process rotated the token meanwhile)."""


class LockTimeout(OSError):
    pass


# ── local: file lock + sequence/CAS store ────────────────────────────────────────────────────────────────
class _FileLock:
    """A cross-process lock on ``<path>.lock`` through the platform helper (``flock`` on POSIX, ``LockFileEx`` on Windows).
    Re-entrant per instance, and exclusive between threads of one process."""

    def __init__(self, path: str, *, timeout: float = 30.0):
        self._path, self._timeout = path + ".lock", timeout
        self._depth = 0
        self._stack: Optional[contextlib.ExitStack] = None
        self._mu = threading.RLock()

    @contextlib.contextmanager
    def held(self) -> Iterator[None]:
        from ..._platform import locks
        with self._mu:
            if self._depth == 0:
                os.makedirs(os.path.dirname(self._path) or ".", mode=0o700, exist_ok=True)
                stack = contextlib.ExitStack()
                try:
                    stack.enter_context(locks.file_lock(self._path, timeout=self._timeout))
                except locks.LockTimeout:
                    stack.close()
                    raise LockTimeout("the token store lock is held by another process") from None
                self._stack = stack
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0 and self._stack is not None:
                    stack, self._stack = self._stack, None
                    stack.close()


class SequencedFileStore(core.TokenStore):
    """:class:`.quickbooks_core.FileTokenStore` plus a sequence number: ``save`` is a compare-and-swap against the sequence this
    instance last loaded, taken under the file lock. Records written before this existed have no ``seq`` (read as 0)."""

    def __init__(self, path: str, *, lock_timeout: float = 30.0):
        self._inner = core.FileTokenStore(path)
        self.path = self._inner.path
        self._lock = _FileLock(self.path, timeout=lock_timeout)
        self._seen = 0

    def lock(self) -> "contextlib.AbstractContextManager[None]":
        return self._lock.held()

    def load(self) -> Optional[Dict[str, Any]]:
        rec = self._inner.load()
        self._seen = int((rec or {}).get("seq") or 0)
        return rec

    def save(self, record: Mapping[str, Any]) -> None:
        with self._lock.held():
            cur = self._inner.load() or {}
            cur_seq = int(cur.get("seq") or 0)
            if cur_seq != self._seen:
                raise StaleTokenRecord("the stored token record changed since it was read")
            new = dict(record)
            new["seq"] = cur_seq + 1
            old_rt = cur.get("refresh_token")
            if old_rt and old_rt != new.get("refresh_token"):
                new["previous_refresh_token"] = old_rt           # kept until the next rotation: the old record is never the only copy lost
            self._inner.save(new)
            self._seen = new["seq"]


# ── shared: Vault KV v2 ──────────────────────────────────────────────────────────────────────────────────
#: http(method, url, headers, body_bytes_or_None) -> (status, parsed_json_or_{})
Http = Callable[[str, str, Mapping[str, str], Optional[bytes]], Tuple[int, Any]]


def _urllib_http(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never send the token through an env proxy
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with opener.open(req, timeout=15) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except OSError:
        return 0, {}


class VaultTokenStore(core.TokenStore):
    """The token record in one key of a KV v2 secret, written only by PATCH with ``options.cas`` = the version last read.

    ``mount``/``path`` are the data location (``vibexgen`` / ``intuit-test``). Sequence = the secret's KV version, so a second process'
    write (or a lease taken for a refresh) makes a save based on an older read fail with :class:`StaleTokenRecord`."""

    def __init__(self, address: str, token: str = "", *, login: Optional[Callable[[], str]] = None, mount: str = "vibexgen",
                 path: str = "intuit-test", http: Http = _urllib_http,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 owner: str = "", lease_wait: float = 45.0):
        if not address or not (token or login):
            raise ValueError("Vault address and a token (or an AppRole login) are required")
        self._base = address.rstrip("/")
        self._login = login                      # AppRole: returns a fresh short-lived client token; called again after a 403
        self._token = token or (login() if login else "")
        self._mount, self._path = mount.strip("/"), path.strip("/")
        self._http, self._clock, self._sleep = http, clock, sleep
        self._owner = owner or f"{os.getpid()}-{os.urandom(4).hex()}"
        self._lease_wait = lease_wait
        self._version = 0
        self._holding = 0

    # -- low level (the token never reaches a message) --
    def _url(self, kind: str) -> str:
        return f"{self._base}/v1/{self._mount}/{kind}/{self._path}"

    def _fail(self, what: str, status: int) -> OSError:
        hint = " (the identity needs read and patch on that one path)" if status == 403 else ""
        return OSError(f"Vault {what} failed: HTTP {status}{hint}")

    def _call(self, method: str, url: str, body: Optional[bytes], ctype: str = "application/merge-patch+json") -> Tuple[int, Any]:
        def go() -> Tuple[int, Any]:
            h = {"X-Vault-Token": self._token, "Content-Type": ctype, "Accept": "application/json"}
            return self._http(method, url, h, body)
        status, data = go()
        if status == 403 and self._login is not None:        # the short-lived token expired: log in again once
            self._token = self._login()
            status, data = go()
        return status, data

    def _read(self) -> Tuple[Dict[str, Any], int]:
        status, body = self._call("GET", self._url("data"), None)
        if status == 404:
            return {}, 0
        if status != 200 or not isinstance(body, Mapping):
            raise self._fail("read", status)
        d = body.get("data") or {}
        return dict(d.get("data") or {}), int((d.get("metadata") or {}).get("version") or 0)

    def _patch(self, data: Mapping[str, Any], cas: int) -> int:
        payload = json.dumps({"options": {"cas": cas}, "data": dict(data)}).encode()
        status, body = self._call("PATCH", self._url("data"), payload)
        if status == 400 and "check-and-set" in json.dumps(body):
            raise StaleTokenRecord("Vault: the secret changed since it was read")
        if status not in (200, 204):
            raise self._fail("patch", status)
        return int(((body or {}).get("data") or {}).get("version") or (cas + 1))

    def capabilities(self, paths: "list[str]") -> Dict[str, "list[str]"]:
        """What this identity may do on the given paths (``sys/capabilities-self``: a read-only question, nothing is written)."""
        status, body = self._call("POST", f"{self._base}/v1/sys/capabilities-self", json.dumps({"paths": paths}).encode(), "application/json")
        if status != 200 or not isinstance(body, Mapping):
            raise self._fail("capabilities check", status)
        d = body.get("data") if isinstance(body.get("data"), Mapping) else body
        return {p: sorted(d.get(p) or []) for p in paths}

    # -- TokenStore --
    def load(self) -> Optional[Dict[str, Any]]:
        data, self._version = self._read()
        raw = data.get(VAULT_KEY_RECORD)
        if not raw:
            return None
        try:
            rec = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except ValueError:
            return None
        rec["seq"] = self._version                 # sequence = KV version (a lease write also moves it: that is intended)
        return rec if isinstance(rec, dict) else None

    def save(self, record: Mapping[str, Any]) -> None:
        data, version = self._read()
        if version != self._version:
            raise StaleTokenRecord("Vault: the secret changed since it was read")
        cur = {}
        with contextlib.suppress(ValueError, TypeError):
            cur = json.loads(data.get(VAULT_KEY_RECORD) or "{}")
        new = {k: v for k, v in dict(record).items() if k != "seq"}
        if cur.get("refresh_token") and cur["refresh_token"] != new.get("refresh_token"):
            new["previous_refresh_token"] = cur["refresh_token"]
        patch = {VAULT_KEY_RECORD: json.dumps(new, separators=(",", ":"))}
        if self._holding:
            patch[VAULT_KEY_LEASE] = ""            # the lease is released in the same atomic write that stores the token
        self._version = self._patch(patch, version)
        self._holding = 0 if self._holding else self._holding

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """A lease kept in the secret itself and taken with CAS, so two refreshers cannot both be inside the refresh."""
        deadline = self._clock() + self._lease_wait
        while True:
            data, version = self._read()
            lease = str(data.get(VAULT_KEY_LEASE) or "")
            owner, _, exp = lease.partition(":")
            free = (not lease) or (float(exp or 0) < self._clock()) or owner == self._owner
            if free:
                try:
                    self._version = self._patch({VAULT_KEY_LEASE: f"{self._owner}:{self._clock() + LEASE_SECONDS}"}, version)
                    break
                except StaleTokenRecord:
                    pass
            if self._clock() > deadline:
                raise LockTimeout("the Vault token lease is held by another process")
            self._sleep(0.2)
        self._holding = 1
        try:
            yield
        finally:
            if self._holding:                                  # no save happened: release the lease without touching the token
                with contextlib.suppress(OSError):
                    data, version = self._read()
                    self._version = self._patch({VAULT_KEY_LEASE: ""}, version)
                self._holding = 0


# ── the manager ──────────────────────────────────────────────────────────────────────────────────────────
class CoordinatedTokenManager(core.QuickBooksTokenManager):
    """:class:`.quickbooks_core.QuickBooksTokenManager` whose refresh runs under the store's lock, adopts a token another process
    rotated meanwhile, and keeps a recovery copy if the store cannot be written.

    ``store`` needs ``lock()`` (context manager) in addition to ``load``/``save``; both stores above have it."""

    def __init__(self, *, recovery_path: str = "", **kw: Any):
        super().__init__(**kw)
        self._recovery = recovery_path
        self.adopted = 0                 # refreshes avoided because another process had already rotated the token
        self.superseded = 0              # pending records dropped because the store already holds a newer rotation

    # recovery copy of a rotated record that could not be stored
    def _write_recovery(self, rec: Mapping[str, Any]) -> None:
        if not self._recovery:
            return
        d = os.path.dirname(os.path.abspath(self._recovery))
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd = os.open(self._recovery, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(dict(rec), fh)
            fh.flush()
            os.fsync(fh.fileno())

    def _drop_recovery(self) -> None:
        if self._recovery:
            with contextlib.suppress(OSError):
                os.unlink(self._recovery)

    def _adopt_recovery(self) -> None:
        if self.pending is None and self._recovery and os.path.exists(self._recovery):
            try:
                with open(self._recovery, "r", encoding="utf-8") as fh:
                    rec = json.load(fh)
                if isinstance(rec, dict) and rec.get("refresh_token"):
                    self.pending = rec
            except (OSError, ValueError):
                pass

    def _flush_pending(self) -> None:
        self._adopt_recovery()
        if self.pending is None:
            return
        cur = self._store.load() or {}
        base = int(self.pending.get("seq") or 0)
        if int(cur.get("seq") or 0) > base and cur.get("refresh_token") != self.pending.get("refresh_token"):
            self.superseded += 1                  # someone stored a newer rotation: ours is the older one, keep theirs
            self.pending = None
            self._drop_recovery()
            return
        try:
            self._store.save(self.pending)
        except Exception:  # noqa: BLE001
            raise core.QboError("unknown", "the rotated refresh token is still not persisted; fix the token store "
                                           "(a recovery copy is kept next to the store) before continuing") from None
        self.pending = None
        self._drop_recovery()

    def _refresh(self, rec: Mapping[str, Any]) -> str:
        with self._store.lock():
            cur = self._store.load() or {}
            moved = cur and (cur.get("refresh_token") != (rec or {}).get("refresh_token")
                             or cur.get("access_token") != (rec or {}).get("access_token"))
            if moved:
                tok, exp = cur.get("access_token"), cur.get("expires_at")
                if isinstance(tok, str) and tok and isinstance(exp, (int, float)) and exp - self._skew > self._clock():
                    self.adopted += 1             # another process rotated while we waited: use its token, do not refresh again
                    return tok
            try:
                return super()._refresh(cur or rec)
            except core.QboError:
                if self.pending is not None:
                    self._write_recovery(self.pending)
                raise


def approle_login(address: str, role_id: str, secret_id: str, http: Http = _urllib_http) -> str:
    """AppRole login: returns the short-lived client token. Neither the secret id nor the token reaches an error message."""
    payload = json.dumps({"role_id": role_id, "secret_id": secret_id}).encode()
    status, body = http("POST", f"{address.rstrip('/')}/v1/auth/approle/login", {"Content-Type": "application/json"}, payload)
    tok = ((body or {}).get("auth") or {}).get("client_token") if isinstance(body, Mapping) else None
    if status != 200 or not isinstance(tok, str) or not tok:
        raise OSError(f"Vault AppRole login failed: HTTP {status} (role id or secret id wrong, expired or not bound to this role)")
    return tok


KEYCHAIN_SERVICE = "redevops-intuit-token-rotator"


def keychain_secret(account: str, service: str = KEYCHAIN_SERVICE) -> str:
    """One value from the macOS Keychain (the owner stored it there; the OS asks before this read). Empty when absent."""
    import subprocess
    from ..._platform.child_env import child_environment
    r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"], env=child_environment(),
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def vault_store_from_env(env: Mapping[str, str], *, http: Http = _urllib_http, keychain: Callable[[str], str] = keychain_secret) -> "VaultTokenStore":
    """Credentials, in order: ``VAULT_TOKEN``; else the AppRole identity (``VAULT_ROLE_ID`` / ``VAULT_SECRET_ID`` or the Keychain items
    ``role_id`` / ``secret_id`` under service ``redevops-intuit-token-rotator``)."""
    addr = env.get("VAULT_ADDR", "")
    mount, _, path = (env.get("QUICKBOOKS_VAULT_PATH") or "vibexgen/intuit-test").partition("/")
    if env.get("VAULT_TOKEN"):
        return VaultTokenStore(addr, env["VAULT_TOKEN"], mount=mount, path=path, http=http)
    role = env.get("VAULT_ROLE_ID") or keychain("role_id")
    sid = env.get("VAULT_SECRET_ID") or keychain("secret_id")
    if not role or not sid:
        raise ValueError("no Vault credential: set VAULT_TOKEN, or store the AppRole role_id and secret_id")
    return VaultTokenStore(addr, login=lambda: approle_login(addr, role, sid, http), mount=mount, path=path, http=http)


def store_from_env(env: Mapping[str, str], default_path: str) -> core.TokenStore:
    """The deployment's token store: the sequenced local file (default), or Vault when ``QUICKBOOKS_TOKEN_STORE=vault`` (needs
    ``VAULT_ADDR`` and ``VAULT_TOKEN``; ``QUICKBOOKS_VAULT_PATH`` = ``mount/path``, default ``vibexgen/intuit-test``)."""
    if str(env.get("QUICKBOOKS_TOKEN_STORE", "")).lower() == "vault":
        return vault_store_from_env(env)
    return SequencedFileStore(env.get("QUICKBOOKS_TOKEN_STORE_PATH") or default_path)


def build_token_manager(*, store: core.TokenStore, recovery_path: str = "", **kw: Any) -> core.QuickBooksTokenManager:
    """A :class:`CoordinatedTokenManager` when the store can lock (the two above), else the plain pinned manager (test stores)."""
    if hasattr(store, "lock"):
        if not recovery_path and isinstance(store, SequencedFileStore):
            recovery_path = store.path + ".pending"
        return CoordinatedTokenManager(store=store, recovery_path=recovery_path, **kw)
    return core.QuickBooksTokenManager(store=store, **kw)


def migrate_local_to_vault(local_path: str, vault: VaultTokenStore, *, remove_local: bool = False) -> Dict[str, Any]:
    """Copy the local token record into Vault (PATCH, other keys preserved), read it back with a fresh load and compare by digest.
    The local copy is removed only when ``remove_local`` is set AND the read-back matched. Returns non-secret facts only.

    Vault is never overwritten with an older record: when it already holds the same refresh token, or one rotated from it (its
    ``previous_refresh_token`` is the local one), nothing is written and the local copy only counts as obsolete. A Vault record of an
    unrelated lineage is left alone and reported (the owner decides)."""
    local = core.FileTokenStore(local_path).load()
    if not local or not local.get("refresh_token"):
        return {"migrated": False, "reason": "no local token record"}
    digest = lambda v: hashlib.sha256(str(v or "").encode()).hexdigest()   # noqa: E731
    cur = vault.load() or {}
    same = bool(cur) and digest(cur.get("refresh_token")) == digest(local.get("refresh_token"))
    newer = bool(cur) and not same and digest(cur.get("previous_refresh_token")) == digest(local.get("refresh_token"))
    if cur and not same and not newer:
        return {"migrated": False, "reason": "Vault holds a token of a different lineage; nothing was overwritten", "local_removed": False}
    wrote = False
    if not cur:
        rec = {k: v for k, v in local.items() if k not in ("realm_id", "seq")}
        with vault.lock():
            vault.load()
            vault.save(rec)
        wrote = True
    back = vault.load() or {}
    ok = bool(back) and (digest(back.get("refresh_token")) == digest(local.get("refresh_token"))
                         or digest(back.get("previous_refresh_token")) == digest(local.get("refresh_token")))
    removed = False
    if ok and remove_local:
        for f in (local_path, local_path + ".lock"):
            with contextlib.suppress(OSError):
                os.unlink(f)
        removed = not os.path.exists(local_path)
    return {"migrated": ok, "readback_matches": ok, "wrote_to_vault": wrote, "vault_already_current": not wrote,
            "local_removed": removed, "vault_version": int(back.get("seq") or 0)}


# ── command line (run by the owner: it needs a Vault token with read + patch on the one path) ────────────
def main(argv: Optional[list] = None, *, env: Optional[Mapping[str, str]] = None, out: Callable[[str], None] = print,
         http: Http = _urllib_http, keychain: Callable[[str], str] = keychain_secret) -> int:
    import argparse
    from . import quickbooks_seed as qs
    e = dict(os.environ if env is None else env)
    ap = argparse.ArgumentParser(prog="quickbooks_token_coord", description="QuickBooks sandbox refresh token in Vault: check the identity's "
                                 "capabilities, or migrate the local token (PATCH, other keys preserved, read-back verified). Credentials: "
                                 "VAULT_ADDR plus VAULT_TOKEN, or the AppRole role_id/secret_id (environment or Keychain).")
    ap.add_argument("command", choices=("check", "migrate"))
    ap.add_argument("--vault-path", default=e.get("QUICKBOOKS_VAULT_PATH") or "vibexgen/intuit-test", help="MOUNT/PATH of the KV v2 secret")
    ap.add_argument("--remove-local", action="store_true", help="delete the local token file, only after a matching read-back")
    a = ap.parse_args(argv)
    if not e.get("VAULT_ADDR"):
        out("REFUSED: set VAULT_ADDR (the Vault address, e.g. the ssh tunnel); nothing was changed.")
        return 2
    mount, _, path = a.vault_path.partition("/")
    try:
        store = vault_store_from_env({**e, "QUICKBOOKS_VAULT_PATH": a.vault_path}, http=http, keychain=keychain)
    except ValueError as ex:
        out(f"REFUSED: {ex}; nothing was changed.")
        return 2
    except OSError as ex:
        out(f"FAILED: {str(ex)[:200]}")
        return 1
    try:
        if a.command == "check":
            data = f"{mount}/data/{path}"
            caps = store.capabilities([data, f"{mount}/data/{path}-not-this-one", f"{mount}/metadata/{path}"])
            mine = set(caps[data])
            ok = {"read", "patch"} <= mine and not ({"create", "update", "delete"} & mine)
            out(json.dumps({"path": data, "capabilities": sorted(mine), "has_read_and_patch": {"read", "patch"} <= mine,
                            "can_replace_or_delete": bool({"create", "update", "delete"} & mine),
                            "other_path_capabilities": caps[f"{mount}/data/{path}-not-this-one"]}))
            return 0 if ok else 1
        local = qs.token_path(qs.with_env_aliases(e))
        res = migrate_local_to_vault(local, store, remove_local=a.remove_local)
    except (OSError, ValueError) as ex:
        out(f"FAILED: {str(ex)[:200]}; the local token file is untouched.")
        return 1
    out(json.dumps(res))
    return 0 if res.get("migrated") else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
