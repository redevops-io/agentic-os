"""Production-grade SecretStore backends behind the runtime's CredentialBroker seam (P3).

The runtime already ships development-grade stores (``EnvironmentSecretStore`` for dev/CI, ``FileSecretStore``
for local plaintext) plus the authority-scoped ``LocalCredentialBroker``. This module adds three real
backends — all structurally conformant to the ``runtime_contracts`` ``SecretStore`` protocol
(``describe`` / ``put`` / ``rotate`` / ``revoke`` / ``_read``), so the broker and every capability that
resolves a credential work against them UNCHANGED:

  * :class:`EncryptedFileSecretStore` — AES-GCM at rest for a single-user local/desktop install.
  * :class:`KeyringSecretStore`       — OS-native secret service (DPAPI / macOS Keychain / Secret Service).
  * :class:`VaultSecretStore`         — HashiCorp Vault / OpenBao KV v2 for server / multi-user / enterprise.

None of these ever hands the secret to arbitrary runtime code: the value is reached only through ``_read``,
which the broker calls at the capability boundary. Nothing here logs a path together with its value.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import re
import stat
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

from .._platform import files as _files
from runtime_contracts.protocol.secrets import SecretDescriptor, SecretRef
from runtime_contracts.secrets_local.store import FileSecretStore as _RCFileSecretStore
from runtime_contracts.secrets_local.store import SecretAccessError


class SecretNotFoundError(SecretAccessError):
    """The store holds nothing at this reference: a definite absence, reported by the store itself. Any other read failure
    stays a plain :class:`SecretAccessError`, so a caller can tell "absent" from "could not be read" without reading
    error text. A subclass of ``SecretAccessError``: code that catches that keeps working unchanged."""


class SecretWriteConflictError(SecretAccessError):
    """A conditional write (``put_if``) was refused because the stored value is no longer the one the caller read."""


class SecretDeletedError(SecretAccessError):
    """The store holds a deleted value at this reference (Vault KV v2: the current version is soft-deleted or destroyed).
    Not an absence: the value can be restored (``vault kv undelete``), and a create-only write over it is refused."""


class SecretLockUnavailableError(SecretAccessError):
    """A conditional write (``put_if``) could not take the secret's lock file in time (another writer holds it). Nothing
    was written; retrying later is safe. Only contention is this error: a lock file that can never be taken (a symlink,
    no permission, a read-only directory) is :class:`SecretStoreConfigError`."""


class SecretStoreConfigError(SecretAccessError):
    """The store is not set up the way a conditional write needs: the store root does not exist (an unmounted volume, a
    mistyped path), the Vault mount is not KV v2, or the secret's lock file can never be taken (a symlink in its place,
    no permission, a read-only directory, no file lock on this platform). Persistent: retrying does not help."""


class SecretUsageError(SecretAccessError, ValueError):
    """A call the store cannot accept: a malformed version token, a timeout out of range. A caller bug, so it is never a
    conflict and never worth retrying."""


#: errors opening or creating a lock file that no amount of waiting fixes: a symlink in its place (``ELOOP``; ``EMLINK``
#: on the BSDs), no permission, a read-only filesystem, a path component that is not a directory, a name too long, a
#: missing directory (``ENOENT`` from an ``O_CREAT`` open: nothing creates a ``lock_path``'s directory). A Windows
#: sharing or lock violation (a ``PermissionError`` with errno ``EACCES``) is checked first and is contention instead.
_LOCK_CONFIG_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK, errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOTDIR,
                                 errno.EISDIR, errno.ENAMETOOLONG, errno.ENOENT})
_LOCK_CONFIG_WHY = {errno.ELOOP: "a symlink in its place", errno.EMLINK: "a symlink in its place",
                    errno.EACCES: "no permission", errno.EPERM: "no permission", errno.EROFS: "a read-only filesystem",
                    errno.ENOTDIR: "a path component is not a directory", errno.EISDIR: "the path is a directory",
                    errno.ENAMETOOLONG: "the name is too long", errno.ENOENT: "its directory does not exist"}

#: errors writing the secret's temp file or replacing the secret that no amount of waiting fixes: no permission (a
#: read-only directory) or a read-only filesystem. A Windows sharing violation is not one of them.
_WRITE_CONFIG_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})


def lock_failure(e: BaseException, what: str = "the secret's lock file") -> SecretAccessError:
    """The typed error for a failure to take a lock file, by cause: a timeout (another holder) is
    :class:`SecretLockUnavailableError`; a lock that can never be taken (see ``_LOCK_CONFIG_ERRNOS``, or a platform with
    no file lock) is :class:`SecretStoreConfigError`; any other ``OSError`` is a plain :class:`SecretAccessError`. Only
    the errno name is reported, never a path."""
    from .._platform import locks  # noqa: PLC0415
    if isinstance(e, locks.LockTimeout):
        return SecretLockUnavailableError(f"{what} is held by another writer")
    if _files.is_sharing_violation(e):          # Windows: another process holds the file open; passes once it lets go
        return SecretLockUnavailableError(f"{what} is held open by another process")
    if isinstance(e, locks.LockUnavailable):
        return SecretStoreConfigError("this platform has no inter-process file lock, so a conditional write cannot be "
                                      "made")
    code = getattr(e, "errno", None)
    name = errno.errorcode.get(code, "unknown") if isinstance(code, int) else type(e).__name__
    if code in _LOCK_CONFIG_ERRNOS:
        why = _LOCK_CONFIG_WHY.get(code, "")
        return SecretStoreConfigError(f"{what} can never be taken ({name}: {why}); fix the store directory or the "
                                      "configured path")
    return SecretAccessError(f"{what} could not be opened ({name})")


def _absent_or_unsafe(target: str) -> os.stat_result:
    """``lstat`` of ``target``; :class:`SecretNotFoundError` only when the path is definitely absent (``ENOENT``). A
    permission or I/O error is a plain :class:`SecretAccessError`, never "absent"."""
    try:
        return os.lstat(target)
    except FileNotFoundError:
        raise SecretNotFoundError("secret not found") from None
    except OSError:
        raise SecretAccessError("secret could not be examined") from None


def _held_lock(path: str, timeout: float) -> Any:
    """The entered exclusive lock on ``path`` (a lock file, opened without following a symlink). When it cannot be
    taken: :class:`SecretLockUnavailableError` only if another holder kept it for ``timeout`` seconds, else the
    persistent error from :func:`lock_failure`. The caller must ``__exit__`` it."""
    from .._platform import locks  # noqa: PLC0415
    cm: Any = None
    failure: Optional[SecretAccessError] = None
    try:
        cm = locks.file_lock(path, timeout=timeout, no_follow=True)
        cm.__enter__()
    except OSError as e:                        # LockTimeout and LockUnavailable are OSErrors too
        failure = lock_failure(e)
    if failure is not None:
        raise failure
    return cm


def _put_timeout(timeout: Any) -> float:
    if type(timeout) not in (int, float) or not (0 < timeout <= 3600):
        raise SecretUsageError("put_if timeout must be a number of seconds in (0, 3600]")
    return float(timeout)


#: a temp file is removed as a crash leftover only when it is at least this old (and older than the lock timeout)
STALE_TEMP_MIN_AGE = 60.0


def _remove_stale_temps(target: str, older_than: float) -> None:
    """Best effort, under the secret's lock: remove temp files that an interrupted ``atomic_write`` of ``target`` left
    (``<name>.<8 random chars>.tmp``: ``mkstemp`` on POSIX, 8 hex digits on Windows). Only regular files (never a symlink,
    never followed), only that exact pattern, and only when their mtime is more than ``older_than`` seconds ago. A
    failure here never fails the write."""
    directory, base = os.path.split(target)
    pattern = re.compile(re.escape(base) + r"\.[a-z0-9_]{8}\.tmp")
    cutoff = time.time() - older_than
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        if not pattern.fullmatch(entry.name):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                os.unlink(entry.path)
        except OSError:
            continue


# ── dev plaintext file store, made safe on Windows too ────────────────────────────────────────────────

class WindowsSafeFileSecretStore(_RCFileSecretStore):
    """``runtime_contracts``' dev-grade ``FileSecretStore``, with the "is this file private" check made to work
    on Windows. The upstream check tests POSIX group/other mode bits (``S_IRWXG | S_IRWXO``); Windows' ``os.stat``
    emulation does not model real POSIX permissions, so that check is never meaningfully satisfiable there and the
    store would refuse every secret it had just written. This repo already carries the Windows-aware answer
    (``agentic_os._platform.files``, built for :class:`EncryptedFileSecretStore` below) — reuse it here instead of
    duplicating it. On POSIX, behaviour is unchanged: both methods delegate straight to the upstream implementation.

    ``put`` is an atomic replace here (the upstream one truncates in place), which ``atomic_writes`` declares."""

    atomic_writes = True

    def _check_safe(self, target: str) -> None:
        _absent_or_unsafe(target)                       # a definite absence is SecretNotFoundError; anything else reads on
        if _files.HAS_POSIX_MODES:
            super()._check_safe(target)
            return
        why = _files.private_file_problem(target)
        if why:
            raise SecretAccessError(f"refusing a secret file that is not private to the running user: it {why}")

    def put(self, *, namespace: str, path: str, value: bytes,
            classifications: Tuple[str, ...] = (), metadata: Optional[Dict[str, str]] = None) -> SecretRef:
        # temp file + fsync + replace on every platform (upstream truncates in place, so a concurrent reader could see an
        # empty or partial value); new directories are private, the file is 0600 / a user-only DACL
        target = self._resolve(namespace, path)
        _files.ensure_private_dir(os.path.dirname(target))
        _files.atomic_write(target, bytes(value))
        return SecretRef(provider="file", namespace=namespace, path=path, version="1")


# ── local encrypted file store (single-user desktop) ───────────────────────────────────────────────────

class EncryptedFileSecretStore:
    """File-backed store with **AES-GCM encryption at rest**. The master key is injected (or read from
    ``REDEVOPS_SECRET_MASTER_KEY`` as base64) — in a packaged desktop it comes from the OS keychain, so the
    files on disk are ciphertext and the key never sits beside them. Hardened like ``FileSecretStore``:
    confined to a canonical root, refuses symlinks and world/group-accessible files, 0600 on write."""

    provider = "encrypted-file"
    is_production_grade = True

    def __init__(self, root: Optional[str] = None, *, key: Optional[bytes] = None) -> None:
        root = root or os.environ.get("REDEVOPS_SECRET_DIR", "")
        if not root:
            raise SecretAccessError("EncryptedFileSecretStore needs a root (REDEVOPS_SECRET_DIR)")
        self.root = os.path.realpath(root)
        self._key = key if key is not None else self._key_from_env()
        if len(self._key) not in (16, 24, 32):
            raise SecretAccessError("master key must be 16/24/32 bytes (AES-128/192/256)")

    @staticmethod
    def _key_from_env() -> bytes:
        raw = os.environ.get("REDEVOPS_SECRET_MASTER_KEY", "")
        if not raw:
            raise SecretAccessError("no master key: set REDEVOPS_SECRET_MASTER_KEY (base64) or pass key=")
        try:
            return base64.b64decode(raw)
        except Exception as e:  # noqa: BLE001
            raise SecretAccessError("REDEVOPS_SECRET_MASTER_KEY is not valid base64") from e

    def _resolve(self, namespace: str, path: str) -> str:
        target = os.path.realpath(os.path.join(self.root, namespace, path + ".enc"))
        if target != self.root and not target.startswith(self.root + os.sep):
            raise SecretAccessError("secret path escapes the store root")
        return target

    def _check_safe(self, target: str) -> None:
        st = _absent_or_unsafe(target)
        if stat.S_ISLNK(st.st_mode):
            raise SecretAccessError("refusing to read a symlinked secret")
        if _files.HAS_POSIX_MODES:
            if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise SecretAccessError("refusing world/group-accessible secret file")
        else:       # Windows has no mode bits: the file must be under the user's profile with a DACL that shows no access for anyone else
            why = _files.private_file_problem(target)
            if why:
                raise SecretAccessError(f"refusing a secret file that is not private to the running user: it {why}")

    def _seal(self, plaintext: bytes) -> bytes:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = os.urandom(12)
        return nonce + AESGCM(self._key).encrypt(nonce, plaintext, None)

    def _open(self, blob: bytes) -> bytes:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            return AESGCM(self._key).decrypt(blob[:12], blob[12:], None)
        except (InvalidTag, ValueError) as e:
            raise SecretAccessError("secret could not be decrypted (wrong master key or corrupt file)") from e

    def describe(self, ref: SecretRef) -> SecretDescriptor:
        self._check_safe(self._resolve(ref.namespace, ref.path))
        return SecretDescriptor(ref=ref, classifications=("credential",), rotatable=True)

    def _read(self, ref: SecretRef) -> bytes:
        target = self._resolve(ref.namespace, ref.path)
        self._check_safe(target)
        with open(target, "rb") as fh:
            return self._open(fh.read())

    def put(self, *, namespace: str, path: str, value: bytes,
            classifications: Tuple[str, ...] = (), metadata: Optional[Dict[str, str]] = None) -> SecretRef:
        target = self._resolve(namespace, path)
        if _files.HAS_POSIX_MODES:
            os.makedirs(os.path.dirname(target), exist_ok=True)
        else:
            _files.ensure_private_dir(os.path.dirname(target))
        _files.atomic_write(target, self._seal(value))          # temp + fsync + replace, 0600 (a user-only DACL on Windows): never a half-written secret
        return SecretRef(provider=self.provider, namespace=namespace, path=path, version="1")

    # ── conditional write: read with a version token, then write only if the token still holds ──────────────────

    @staticmethod
    def _token(blob: bytes) -> str:
        return hashlib.sha256(blob).hexdigest()          # of the ciphertext: a fresh nonce per write makes every version distinct

    def read_versioned(self, ref: SecretRef) -> Tuple[bytes, str]:
        """``(value, version token)``; :class:`SecretNotFoundError` when absent."""
        target = self._resolve(ref.namespace, ref.path)
        self._check_safe(target)
        with open(target, "rb") as fh:
            blob = fh.read()
        return self._open(blob), self._token(blob)

    def put_if(self, *, namespace: str, path: str, value: bytes, expected: Optional[str],
               timeout: float = 30.0) -> SecretRef:
        """Write ``value`` only if the stored version is still ``expected`` (``None``: only if nothing is stored), else
        :class:`SecretWriteConflictError`. The check and the write happen under an exclusive lock file beside the secret
        (waited for at most ``timeout`` seconds), and the write is an atomic replace; every conditional writer of this
        secret takes the same lock.

        The store root must already exist (:class:`SecretStoreConfigError` otherwise): a missing root is an unmounted
        volume or a mistyped path, never a fresh store, so it is never created here. The namespace directory inside an
        existing root is created (private) when missing.

        Taking the lock: only another holder keeping it for ``timeout`` seconds is :class:`SecretLockUnavailableError`
        (retry later); a lock file that can never be taken (a symlink, no permission, a read-only directory) is
        :class:`SecretStoreConfigError`, and so is a secret directory the write cannot create a file in (no permission,
        a read-only filesystem). Under the lock, temp files that a crash during an earlier write left beside the
        secret are removed when they are older than the timeout (and at least ``STALE_TEMP_MIN_AGE`` seconds)."""
        wait = _put_timeout(timeout)
        target = self._resolve(namespace, path)
        if not os.path.isdir(self.root):
            raise SecretStoreConfigError("the secret store root does not exist; refusing to create it on a write")
        failure: Optional[SecretAccessError] = None
        try:
            _files.ensure_private_dir(os.path.dirname(target))
        except OSError as e:
            failure = lock_failure(e, "the secret's directory")
        if failure is not None:
            raise failure
        lock_cm = _held_lock(target + ".lock", wait)
        try:
            _remove_stale_temps(target, max(wait, STALE_TEMP_MIN_AGE))
            current: Optional[str]
            try:
                self._check_safe(target)
                with open(target, "rb") as fh:
                    current = self._token(fh.read())
            except SecretNotFoundError:
                current = None
            if current != expected:
                raise SecretWriteConflictError("the stored secret changed since it was read")
            failure = None
            try:
                _files.atomic_write(target, self._seal(value))
            except OSError as e:
                if getattr(e, "errno", None) not in _WRITE_CONFIG_ERRNOS or _files.is_sharing_violation(e):
                    raise
                failure = SecretStoreConfigError("the secret's directory is not writable (no permission, or a read-only "
                                                 "filesystem); fix the store directory")
            if failure is not None:
                raise failure
        finally:
            lock_cm.__exit__(None, None, None)
        return SecretRef(provider=self.provider, namespace=namespace, path=path, version="1")

    def rotate(self, ref: SecretRef) -> SecretRef:
        # Re-seal in place with a fresh nonce (new ciphertext at rest) and bump the version label.
        value = self._read(ref)
        self.put(namespace=ref.namespace, path=ref.path, value=value)
        nxt = str(int(ref.version or "1") + 1)
        return SecretRef(provider=self.provider, namespace=ref.namespace, path=ref.path, key=ref.key, version=nxt)

    def revoke(self, ref: SecretRef) -> None:
        target = self._resolve(ref.namespace, ref.path)
        if os.path.exists(target) and not os.path.islink(target):
            os.remove(target)


# ── OS-native keychain store (single-user desktop) ─────────────────────────────────────────────────────

class KeyringSecretStore:
    """Store backed by the OS secret service via the ``keyring`` library — Windows Credential Manager/DPAPI,
    macOS Keychain, or the Linux Secret Service. The backend is injected (defaults to the ``keyring`` module),
    so it is testable with a fake and never hard-depends on a live keychain. Values are stored base64 so
    arbitrary bytes round-trip. ``namespace`` becomes the keychain *service*, ``path`` the *account*."""

    provider = "keyring"
    is_production_grade = True

    def __init__(self, *, service_prefix: str = "redevops", backend: Any = None) -> None:
        self._prefix = service_prefix
        if backend is None:
            import keyring  # noqa: PLC0415 — optional; only needed for the real OS keychain
            backend = keyring
        self._kr = backend

    def _service(self, namespace: str) -> str:
        return f"{self._prefix}:{namespace}" if namespace else self._prefix

    def describe(self, ref: SecretRef) -> SecretDescriptor:
        if self._kr.get_password(self._service(ref.namespace), ref.path) is None:
            raise SecretNotFoundError(f"keyring secret not found: {ref.redacted()}")
        return SecretDescriptor(ref=ref, classifications=("credential",), rotatable=True)

    def _read(self, ref: SecretRef) -> bytes:
        val = self._kr.get_password(self._service(ref.namespace), ref.path)
        if val is None:
            raise SecretNotFoundError(f"keyring secret not found: {ref.redacted()}")
        return base64.b64decode(val)

    def put(self, *, namespace: str, path: str, value: bytes,
            classifications: Tuple[str, ...] = (), metadata: Optional[Dict[str, str]] = None) -> SecretRef:
        self._kr.set_password(self._service(namespace), path, base64.b64encode(value).decode())
        return SecretRef(provider=self.provider, namespace=namespace, path=path, version="1")

    def rotate(self, ref: SecretRef) -> SecretRef:
        # The OS keychain has no native versioning; the value is unchanged, only the label advances.
        nxt = str(int(ref.version or "1") + 1)
        return SecretRef(provider=self.provider, namespace=ref.namespace, path=ref.path, key=ref.key, version=nxt)

    def revoke(self, ref: SecretRef) -> None:
        try:
            self._kr.delete_password(self._service(ref.namespace), ref.path)
        except Exception:  # noqa: BLE001 — deleting a missing entry is a no-op
            pass


# ── Vault / OpenBao KV v2 store (server / multi-user / enterprise) ─────────────────────────────────────

def _urllib_transport(method: str, url: str, headers: Dict[str, str], body: Optional[bytes]) -> Dict[str, Any]:
    req = urllib.request.Request(url, method=method, headers=headers, data=body)
    with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310
        raw = r.read().decode()
    return json.loads(raw) if raw else {}


class VaultSecretStore:
    """HashiCorp Vault / OpenBao **KV v2** store. Reads/writes ``{mount}/data/{namespace}/{path}`` with a
    token, over an injectable ``transport`` (default: urllib) so it is testable without a live Vault. A
    SecretRef's ``key`` names the field within the KV item (default ``value``). This is the deployment
    backend for server / multi-user / enterprise installs; the desktop uses the encrypted-file or keyring
    store instead — capability code never knows which."""

    provider = "vault"
    is_production_grade = True

    def __init__(self, *, addr: Optional[str] = None, token: Optional[str] = None, mount: str = "secret",
                 transport: Optional[Callable[..., Dict[str, Any]]] = None) -> None:
        self.addr = (addr or os.environ.get("VAULT_ADDR", "")).rstrip("/")
        self.token = token or os.environ.get("VAULT_TOKEN", "")
        self.mount = mount
        self._t = transport or _urllib_transport
        self._kv_checked = False
        self._not_kv2 = False
        if not self.addr:
            raise SecretAccessError("VaultSecretStore needs an address (VAULT_ADDR)")

    def _headers(self) -> Dict[str, str]:
        return {"X-Vault-Token": self.token, "Content-Type": "application/json"}

    def _data_url(self, namespace: str, path: str) -> str:
        return f"{self.addr}/v1/{self.mount}/data/{namespace}/{path}".replace("//v1", "/v1")

    def _field(self, ref: SecretRef) -> str:
        return ref.key or "value"

    def describe(self, ref: SecretRef) -> SecretDescriptor:
        self._read(ref)  # raises if absent
        return SecretDescriptor(ref=ref, classifications=("credential",), rotatable=True, renewable=True)

    def _get(self, ref: SecretRef) -> Dict[str, Any]:
        """The KV v2 read response. HTTP 404 (an absent path) is :class:`SecretNotFoundError`; every other failure,
        including any other HTTP status, is a plain :class:`SecretAccessError`."""
        absent = False
        failure = ""
        resp: Any = None
        try:
            resp = self._t("GET", self._data_url(ref.namespace, ref.path), self._headers(), None)
        except urllib.error.HTTPError as e:
            absent = e.code == 404
            failure = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            failure = type(e).__name__
        if absent:
            raise SecretNotFoundError(f"vault secret not found: {ref.redacted()}")
        if failure:
            raise SecretAccessError(f"vault read failed: {failure}")
        if not isinstance(resp, dict):
            raise SecretAccessError("vault read returned no object")
        return resp

    def _read(self, ref: SecretRef) -> bytes:
        resp = self._get(ref)
        data = ((resp.get("data") or {}).get("data")) or {}
        field = self._field(ref)
        if field not in data:
            raise SecretAccessError(f"vault secret has no field '{field}': {ref.redacted()}")
        return str(data[field]).encode()

    def _url(self, kind: str, namespace: str, path: str) -> str:
        return f"{self.addr}/v1/{self.mount}/{kind}/{namespace}/{path}".replace("//v1", "/v1")

    def _check_kv2(self) -> None:
        """Once per store: ask Vault what the mount is (``sys/internal/ui/mounts/<mount>``, the preflight the Vault CLI
        uses; a token with any capability under the mount may read it). A mount that answers and is not KV v2 is
        :class:`SecretStoreConfigError`. When the endpoint gives no usable answer (an older server, a proxy, a policy),
        nothing is decided here: a read without ``metadata.version`` and a write response without ``data.version`` are
        refused anyway."""
        if not self._kv_checked:
            url = f"{self.addr}/v1/sys/internal/ui/mounts/{self.mount}".replace("//v1", "/v1")
            resp: Any = None
            try:
                resp = self._t("GET", url, self._headers(), None)
            except Exception:  # noqa: BLE001 — no answer: undecided; the version checks still apply
                resp = None
            data = resp.get("data") if isinstance(resp, dict) else None
            if isinstance(data, dict) and "type" in data:
                options = data.get("options")
                version = options.get("version") if isinstance(options, dict) else None
                self._not_kv2 = data.get("type") != "kv" or version != "2"
            self._kv_checked = True
        if self._not_kv2:
            raise SecretStoreConfigError("the vault mount is not KV v2: conditional writes need KV v2")

    def _deleted(self, namespace: str, path: str) -> Optional[bool]:
        """Is the current KV v2 version at this path deleted or destroyed (its metadata kept)? ``False`` when no metadata
        exists; ``None`` when the metadata cannot be read (no policy for it, a transport error): undecided."""
        resp: Any = None
        try:
            resp = self._t("GET", self._url("metadata", namespace, path), self._headers(), None)
        except urllib.error.HTTPError as e:
            return False if e.code == 404 else None
        except Exception:  # noqa: BLE001
            return None
        meta = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(meta, dict):
            return None
        current = meta.get("current_version")
        versions = meta.get("versions")
        if type(current) is not int or current < 1 or not isinstance(versions, dict):
            return None
        entry = versions.get(str(current))
        if not isinstance(entry, dict):
            return None
        return entry.get("destroyed") is True or bool(entry.get("deletion_time"))

    def read_versioned(self, ref: SecretRef) -> Tuple[bytes, str]:
        """``(value, KV v2 version)``. :class:`SecretNotFoundError` when absent; :class:`SecretDeletedError` when the path
        holds a soft-deleted or destroyed current version; :class:`SecretStoreConfigError` when the mount is not KV v2 (a
        read without a version could not anchor a later check-and-set)."""
        absent = False
        resp: Dict[str, Any] = {}
        try:
            resp = self._get(ref)
        except SecretNotFoundError:
            absent = True
        if absent:
            self._check_kv2()
            if self._deleted(ref.namespace, ref.path) is True:
                raise SecretDeletedError(f"vault secret is deleted (undelete it to restore): {ref.redacted()}")
            raise SecretNotFoundError(f"vault secret not found: {ref.redacted()}")
        body = resp.get("data")
        body = body if isinstance(body, dict) else {}
        meta = body.get("metadata")
        version = meta.get("version") if isinstance(meta, dict) else None
        if type(version) is not int or version < 1:
            raise SecretStoreConfigError("vault read returned no KV v2 version: the mount is not KV v2")
        data = body.get("data")
        data = data if isinstance(data, dict) else {}
        field = self._field(ref)
        if field not in data:
            raise SecretAccessError(f"vault secret has no field '{field}': {ref.redacted()}")
        return str(data[field]).encode(), str(version)

    def _refusal(self, namespace: str, path: str, expected: Optional[str]) -> SecretAccessError:
        """Why a check-and-set write was answered with HTTP 400, decided by reading the path again (never by the error
        text): a version other than the expected one is stored (a conflict), the path holds a deleted version, or
        neither (the write was refused for another reason: a failure, not a conflict)."""
        current: Optional[int] = None
        known = True
        try:
            resp = self._get(SecretRef(provider=self.provider, namespace=namespace, path=path))
            body = resp.get("data")
            meta = body.get("metadata") if isinstance(body, dict) else None
            v = meta.get("version") if isinstance(meta, dict) else None
            current = v if type(v) is int and v >= 1 else None
            known = current is not None
        except SecretNotFoundError:
            current = None
        except SecretAccessError:
            known = False
        if not known:
            return SecretAccessError("vault write refused (HTTP 400) and the path could not be re-read")
        if current is not None:
            if expected is None or str(current) != expected:
                return SecretWriteConflictError("vault check-and-set refused the write: the version moved on")
            return SecretAccessError("vault write refused (HTTP 400) although the version still matches")
        if expected is not None:
            return SecretWriteConflictError("vault check-and-set refused the write: the secret was removed")
        if self._deleted(namespace, path) is True:
            return SecretDeletedError("vault secret is deleted (undelete it to restore); a create over it is refused")
        return SecretAccessError("vault write refused (HTTP 400)")

    def put_if(self, *, namespace: str, path: str, value: bytes, expected: Optional[str],
               timeout: float = 30.0) -> SecretRef:
        """KV v2 check-and-set: write only if the current version is ``expected`` (``None``: only if the path does not
        exist, ``cas=0``). Only a refusal that a re-read shows to be a version mismatch is
        :class:`SecretWriteConflictError`; a create over a deleted version is :class:`SecretDeletedError`; any other
        refusal or failure is a plain :class:`SecretAccessError`. A response without an int ``data.version`` is
        :class:`SecretStoreConfigError`: the mount is not KV v2 and did not apply the check-and-set. An ``expected`` that
        is not a version this store issued (an ASCII positive int) is :class:`SecretUsageError`, never a conflict.
        ``timeout`` is accepted for interface parity (the server holds no lock for the caller)."""
        _put_timeout(timeout)
        cas = 0
        if expected is not None:
            exp = str.__str__(expected) if isinstance(expected, str) else ""
            if not re.fullmatch(r"[1-9][0-9]{0,17}", exp):
                raise SecretUsageError("expected is not a vault version token (an ASCII positive int)")
            cas = int(exp)
        self._check_kv2()
        body = json.dumps({"options": {"cas": cas}, "data": {"value": value.decode("utf-8", "replace")}}).encode()
        refused = False
        failure = ""
        resp: Any = None
        try:
            resp = self._t("POST", self._url("data", namespace, path), self._headers(), body)
        except urllib.error.HTTPError as e:
            refused = e.code == 400
            failure = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            failure = type(e).__name__
        if refused:
            raise self._refusal(namespace, path, expected)
        if failure:
            raise SecretAccessError(f"vault write failed: {failure}")
        data = resp.get("data") if isinstance(resp, dict) else None
        version = data.get("version") if isinstance(data, dict) else None
        if type(version) is not int or version < 1:
            raise SecretStoreConfigError("vault write returned no KV v2 version: the mount is not KV v2, so the "
                                         "check-and-set was not applied")
        return SecretRef(provider=self.provider, namespace=namespace, path=path, key="value", version=str(version))

    def put(self, *, namespace: str, path: str, value: bytes,
            classifications: Tuple[str, ...] = (), metadata: Optional[Dict[str, str]] = None) -> SecretRef:
        field = "value"
        body = json.dumps({"data": {field: value.decode("utf-8", "replace")}}).encode()
        resp = self._t("POST", self._data_url(namespace, path), self._headers(), body)
        version = str(((resp.get("data") or {}).get("version")) or "1")
        return SecretRef(provider=self.provider, namespace=namespace, path=path, key=field, version=version)

    def rotate(self, ref: SecretRef) -> SecretRef:
        # KV v2 versions on write: re-put the current value to mint a new version (a real rotation swaps in
        # a fresh dynamic secret; this preserves the value while advancing the version).
        return self.put(namespace=ref.namespace, path=ref.path, value=self._read(ref))

    def revoke(self, ref: SecretRef) -> None:
        url = f"{self.addr}/v1/{self.mount}/metadata/{ref.namespace}/{ref.path}".replace("//v1", "/v1")
        try:
            self._t("DELETE", url, self._headers(), None)
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass
