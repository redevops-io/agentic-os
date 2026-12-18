"""The credentials a person enters in the Mac App Store build (a model's API key, an app's token), kept encrypted in the app's container.

Why: the sandboxed Store app is started by LaunchServices. It has no user shell environment, and the launcher starts the sidecar from an
allowlisted environment. A key named by an environment variable can therefore never reach it. The Store build keeps each credential
as an AES-GCM encrypted file instead (:class:`agentic_os.secrets.stores.EncryptedFileSecretStore`) in its own container, behind a
:class:`agentic_os.secrets.factory.ProductionCredentialBroker`. The store's 32-byte master key is not beside the files: it is a
generic-password Keychain item that the launcher creates on the first start and reads with the Security framework
(``deploy/launcher/src-tauri/src/credentials_key.rs``).

How the key arrives: the launcher writes one JSON line on the sidecar's stdin, the tether pipe that only it holds, before the
folder-grants record: ``{"credentials_key": "<base64url of 32 bytes>"}``. The sidecar reads it only when started with
``serve --exit-on-stdin-eof --credentials-key-on-stdin``, which only the Mac App Store launcher passes. A ``model`` command that the
launcher starts receives the same value inside the one JSON request it reads on stdin. The key is never on a command line, in the
environment, in a file or in a log. The first key received is kept for the life of the process: a later, different one is refused.

The internal API (this module's :data:`CREDENTIALS`):

    CREDENTIALS.available            True once the launcher has handed over the key (the Store build)
    CREDENTIALS.put(name, value)     keep ``value`` (str) under ``name``; replaces an earlier value
    CREDENTIALS.get(name)            the value, or None (none kept, or it cannot be decrypted with this key)
    CREDENTIALS.has(name)            whether a value is kept under ``name`` (nothing is decrypted)
    CREDENTIALS.delete(name)         forget it; True when something was removed
    CREDENTIALS.names()              the names kept, sorted (never the values)
    CREDENTIALS.broker()             the ProductionCredentialBroker over the same store, for capability code

A name is one to four ``/``-separated parts of lower-case letters, digits, ``.``, ``_`` and ``-`` (each 1 to 63 characters, not
starting with ``.``, ``_`` or ``-``), for example ``model/me_0123456789`` or ``apps/slack``. Every method raises
:class:`CredentialsUnavailable` (with words a person can read) while no key has arrived, and :class:`ValueError` for a bad name.
A value is never logged, never put in an exception and never returned by any HTTP route: routes say only whether one is kept.

In the default desktop build no key arrives, :attr:`DesktopCredentials.available` stays False, and the existing secret handling (a
key named by an environment variable) is unchanged.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import stat
import threading
from typing import List, Optional

RECORD_KEY = "credentials_key"
KEY_LEN = 32
#: One record line is small; anything longer is not a key record.
MAX_LINE = 1024
#: The longest value kept (an API key or token is far shorter).
MAX_VALUE = 16 * 1024
NAMESPACE = "app"
SUBDIR = "credentials"
_PART = r"[a-z0-9][a-z0-9._-]{0,62}"
_NAME = re.compile(rf"^{_PART}(?:/{_PART}){{0,3}}$")
_B64URL = re.compile(r"^[A-Za-z0-9_-]{43}$")          # 32 bytes, base64url without padding

UNAVAILABLE = ("This app's credential store is not open, so a key cannot be kept here. Quit the app and open it again; if this stays, "
               "the Mac's Keychain did not give the app its key.")


class CredentialsUnavailable(RuntimeError):
    """No key has arrived from the launcher (the default build, or the Keychain could not be read)."""


def decode_key(value: object) -> Optional[bytes]:
    """The 32-byte key from its base64url form, or None when ``value`` is not exactly that."""
    if not isinstance(value, str) or not _B64URL.match(value):
        return None
    try:
        raw = base64.urlsafe_b64decode(value + "=")
    except (binascii.Error, ValueError):
        return None
    return raw if len(raw) == KEY_LEN and any(raw) else None


def is_record(obj: object) -> bool:
    """Whether a parsed stdin line is meant as a key record (it names :data:`RECORD_KEY`), valid or not."""
    return isinstance(obj, dict) and RECORD_KEY in obj


def parse_record(line: bytes) -> Optional[bytes]:
    """The key of one record line, or None when the line is not exactly ``{"credentials_key": "<base64url of 32 bytes>"}``."""
    if not isinstance(line, (bytes, bytearray)) or len(line) > MAX_LINE:
        return None
    try:
        obj = json.loads(bytes(line).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(obj, dict) or set(obj) != {RECORD_KEY}:
        return None
    return decode_key(obj[RECORD_KEY])


def default_root(env=None, home: Optional[str] = None, platform: Optional[str] = None) -> str:
    """``<per-user application state>/<app id>/credentials``: beside ``authority`` (agentic_os/desktop_profile.py)."""
    from .desktop_profile import state_dir
    d = state_dir(env, home, platform)
    import ntpath
    import posixpath
    path = ntpath if (platform or "").startswith("win") else posixpath
    return path.join(path.dirname(d), SUBDIR)


def valid_name(name: object) -> bool:
    return isinstance(name, str) and bool(_NAME.match(name))


def _check_name(name: object) -> str:
    if not valid_name(name):
        raise ValueError("not a credential name")
    return name                                                     # type: ignore[return-value]


class DesktopCredentials:
    """The process's credential store: opened once, with the first key the launcher hands over."""

    def __init__(self, root: Optional[str] = None):
        self._lock = threading.Lock()
        self._root = root
        self._store = None
        self._broker = None
        self._refused = 0

    @property
    def available(self) -> bool:
        return self._store is not None

    @property
    def root(self) -> str:
        return self._root or default_root()

    def open(self, key: bytes) -> bool:
        """Open the store with ``key``. True when it is open with this key; False for a bad key or a key other than the one already in use
        (the first key stays)."""
        if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_LEN or not any(key):
            return False
        from .secrets.factory import ProductionCredentialBroker
        from .secrets.stores import EncryptedFileSecretStore
        with self._lock:
            if self._store is not None:
                same = bytes(key) == self._store._key                # noqa: SLF001 - the store keeps the key it was made with
                if not same:
                    self._refused += 1
                return same
            root = self.root
            os.makedirs(root, mode=0o700, exist_ok=True)
            try:
                os.chmod(root, 0o700)
            except OSError:
                pass
            store = EncryptedFileSecretStore(root, key=bytes(key))
            self._store, self._broker = store, ProductionCredentialBroker(store)
        return True

    def _require(self):
        store = self._store
        if store is None:
            raise CredentialsUnavailable(UNAVAILABLE)
        return store

    def _ref(self, name: str):
        from runtime_contracts.protocol.secrets import SecretRef
        return SecretRef(provider="encrypted-file", namespace=NAMESPACE, path=name, version="1")

    def put(self, name: str, value: str) -> None:
        store = self._require()
        _check_name(name)
        if not isinstance(value, str) or not value or len(value) > MAX_VALUE or "\x00" in value:
            raise ValueError("a credential is 1 to 16384 characters of text")
        store.put(namespace=NAMESPACE, path=name, value=value.encode("utf-8"), classifications=("credential",))

    def get(self, name: str) -> Optional[str]:
        store = self._require()
        _check_name(name)
        from runtime_contracts.secrets_local.store import SecretAccessError
        try:
            raw = store._read(self._ref(name))                        # noqa: SLF001 - the store's read seam, called at the point of use
        except (SecretAccessError, OSError):
            return None                                               # none kept, or not readable with this key: the person enters it again
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def has(self, name: str) -> bool:
        store = self._require()
        _check_name(name)
        target = store._resolve(NAMESPACE, name)                      # noqa: SLF001
        try:
            st = os.lstat(target)
        except OSError:
            return False
        return stat.S_ISREG(st.st_mode)

    def delete(self, name: str) -> bool:
        store = self._require()
        _check_name(name)
        had = self.has(name)
        store.revoke(self._ref(name))
        return had

    def names(self) -> List[str]:
        store = self._require()
        base = os.path.join(store.root, NAMESPACE)
        out: List[str] = []
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for f in filenames:
                if not f.endswith(".enc"):
                    continue
                full = os.path.join(dirpath, f)
                if os.path.islink(full):
                    continue
                rel = os.path.relpath(full, base)[: -len(".enc")].replace(os.sep, "/")
                if valid_name(rel):
                    out.append(rel)
        return sorted(out)

    def broker(self):
        self._require()
        return self._broker

    def state(self) -> dict:
        """What a screen may say about the store: whether it is open. Never a path, a name or a value."""
        return {"available": self.available}


#: The process's one store, opened by the launcher's key record on stdin (``packaging/sidecar_main.py``) or by a ``model`` request.
CREDENTIALS = DesktopCredentials()


def feed(line: bytes, credentials: Optional[DesktopCredentials] = None) -> bool:
    """Handle one stdin line if it is meant as a key record: True when it was one (applied or refused), False when it is some other
    record (for example the folder grants), which the caller handles. Nothing about the line is logged."""
    raw = line.rstrip(b"\r\n") if isinstance(line, (bytes, bytearray)) else line
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_LINE:
        return False
    try:
        obj = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    if not is_record(obj):
        return False
    key = parse_record(raw)
    if key is not None:
        (CREDENTIALS if credentials is None else credentials).open(key)
    return True


__all__ = ["CREDENTIALS", "CredentialsUnavailable", "DesktopCredentials", "RECORD_KEY", "UNAVAILABLE", "decode_key", "default_root",
           "feed", "is_record", "parse_record", "valid_name"]
