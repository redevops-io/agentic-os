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
import hashlib
import json
import os
import stat
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

from .._platform import files as _files
from runtime_contracts.protocol.secrets import SecretDescriptor, SecretRef
from runtime_contracts.secrets_local.store import FileSecretStore as _RCFileSecretStore
from runtime_contracts.secrets_local.store import SecretAccessError


class SecretNotFound(SecretAccessError):
    """The store holds nothing at this reference: a definite absence, reported by the store itself. Any other read failure
    stays a plain :class:`SecretAccessError`, so a caller can tell "absent" from "could not be read" without reading
    error text. A subclass of ``SecretAccessError``: code that catches that keeps working unchanged."""


class SecretWriteConflict(SecretAccessError):
    """A conditional write (``put_if``) was refused because the stored value is no longer the one the caller read."""


def _absent_or_unsafe(target: str) -> os.stat_result:
    """``lstat`` of ``target``; :class:`SecretNotFound` only when the path is definitely absent (``ENOENT``). A permission
    or I/O error is a plain :class:`SecretAccessError`, never "absent"."""
    try:
        return os.lstat(target)
    except FileNotFoundError:
        raise SecretNotFound("secret not found") from None
    except OSError:
        raise SecretAccessError("secret could not be examined") from None


# ── dev plaintext file store, made safe on Windows too ────────────────────────────────────────────────

class WindowsSafeFileSecretStore(_RCFileSecretStore):
    """``runtime_contracts``' dev-grade ``FileSecretStore``, with the "is this file private" check made to work
    on Windows. The upstream check tests POSIX group/other mode bits (``S_IRWXG | S_IRWXO``); Windows' ``os.stat``
    emulation does not model real POSIX permissions, so that check is never meaningfully satisfiable there and the
    store would refuse every secret it had just written. This repo already carries the Windows-aware answer
    (``agentic_os._platform.files``, built for :class:`EncryptedFileSecretStore` below) — reuse it here instead of
    duplicating it. On POSIX, behaviour is unchanged: both methods delegate straight to the upstream implementation."""

    def _check_safe(self, target: str) -> None:
        _absent_or_unsafe(target)                       # a definite absence is SecretNotFound; anything else reads on
        if _files.HAS_POSIX_MODES:
            super()._check_safe(target)
            return
        why = _files.private_file_problem(target)
        if why:
            raise SecretAccessError(f"refusing a secret file that is not private to the running user: it {why}")

    def put(self, *, namespace: str, path: str, value: bytes,
            classifications: Tuple[str, ...] = (), metadata: Optional[Dict[str, str]] = None) -> SecretRef:
        if _files.HAS_POSIX_MODES:
            return super().put(namespace=namespace, path=path, value=value,
                               classifications=classifications, metadata=metadata)
        target = self._resolve(namespace, path)
        _files.ensure_private_dir(os.path.dirname(target))
        _files.atomic_write(target, value)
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
        """``(value, version token)``; :class:`SecretNotFound` when absent."""
        target = self._resolve(ref.namespace, ref.path)
        self._check_safe(target)
        with open(target, "rb") as fh:
            blob = fh.read()
        return self._open(blob), self._token(blob)

    def put_if(self, *, namespace: str, path: str, value: bytes, expected: Optional[str]) -> SecretRef:
        """Write ``value`` only if the stored version is still ``expected`` (``None``: only if nothing is stored), else
        :class:`SecretWriteConflict`. The check and the write happen under an exclusive lock file beside the secret, and
        the write is an atomic replace; every conditional writer of this secret takes the same lock."""
        from .._platform import locks  # noqa: PLC0415
        target = self._resolve(namespace, path)
        if _files.HAS_POSIX_MODES:
            os.makedirs(os.path.dirname(target), exist_ok=True)
        else:
            _files.ensure_private_dir(os.path.dirname(target))
        locked = False
        try:
            lock_cm = locks.file_lock(target + ".lock", timeout=30.0, no_follow=True)
            lock_cm.__enter__()
            locked = True
        except (locks.LockTimeout, locks.LockUnavailable, OSError):
            pass
        if not locked:
            raise SecretAccessError("the secret's lock file could not be locked")
        try:
            current: Optional[str]
            try:
                self._check_safe(target)
                with open(target, "rb") as fh:
                    current = self._token(fh.read())
            except SecretNotFound:
                current = None
            if current != expected:
                raise SecretWriteConflict("the stored secret changed since it was read")
            _files.atomic_write(target, self._seal(value))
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
            raise SecretNotFound(f"keyring secret not found: {ref.redacted()}")
        return SecretDescriptor(ref=ref, classifications=("credential",), rotatable=True)

    def _read(self, ref: SecretRef) -> bytes:
        val = self._kr.get_password(self._service(ref.namespace), ref.path)
        if val is None:
            raise SecretNotFound(f"keyring secret not found: {ref.redacted()}")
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
        """The KV v2 read response. HTTP 404 (an absent path) is :class:`SecretNotFound`; every other failure, including
        any other HTTP status, is a plain :class:`SecretAccessError`."""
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
            raise SecretNotFound(f"vault secret not found: {ref.redacted()}")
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

    def read_versioned(self, ref: SecretRef) -> Tuple[bytes, str]:
        """``(value, KV v2 version)``; :class:`SecretNotFound` when absent. A response without a version is refused: a
        later check-and-set could not be anchored to it."""
        resp = self._get(ref)
        body = resp.get("data") or {}
        data = body.get("data") or {}
        version = (body.get("metadata") or {}).get("version")
        field = self._field(ref)
        if field not in data:
            raise SecretAccessError(f"vault secret has no field '{field}': {ref.redacted()}")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise SecretAccessError("vault read returned no version")
        return str(data[field]).encode(), str(version)

    def put_if(self, *, namespace: str, path: str, value: bytes, expected: Optional[str]) -> SecretRef:
        """KV v2 check-and-set: write only if the current version is ``expected`` (``None``: only if the path does not
        exist, ``cas=0``). Vault refuses a stale version with HTTP 400, reported as :class:`SecretWriteConflict`."""
        cas = 0
        if expected is not None:
            cas = int(expected) if expected.isdigit() else -1
        if cas < 0 or (expected is not None and cas == 0):
            raise SecretWriteConflict("not a vault version")
        body = json.dumps({"options": {"cas": cas}, "data": {"value": value.decode("utf-8", "replace")}}).encode()
        conflict = False
        failure = ""
        resp: Any = None
        try:
            resp = self._t("POST", self._data_url(namespace, path), self._headers(), body)
        except urllib.error.HTTPError as e:
            conflict = e.code == 400
            failure = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            failure = type(e).__name__
        if conflict:
            raise SecretWriteConflict("vault check-and-set refused the write")
        if failure:
            raise SecretAccessError(f"vault write failed: {failure}")
        version = str((((resp or {}).get("data") or {}).get("version")) or "1")
        return SecretRef(provider=self.provider, namespace=namespace, path=path, key="value", version=version)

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
