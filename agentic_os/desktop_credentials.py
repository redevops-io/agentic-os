"""The credentials a person enters in the desktop app (a model's API key, an app's token), kept encrypted on this computer.

A desktop build has this store when its launcher keeps the key and hands it over (the launcher of each build: macOS Developer ID and Mac App Store, Windows, Linux deb and snap). Why the key arrives from the
launcher: the sidecar is started from an allowlisted environment (the sandboxed Store app by LaunchServices, with no user shell at all), so a
key named by an environment variable often cannot reach it. Each credential is an AES-GCM encrypted file instead
(:class:`agentic_os.secrets.stores.EncryptedFileSecretStore`) under the app's per-user state directory, behind a
:class:`agentic_os.secrets.factory.ProductionCredentialBroker`. The store's 32-byte master key is not beside the files: the launcher
keeps it in the operating system's secret store and reads it at start (``deploy/launcher/src-tauri/src/credentials_key.rs``):

    macos-keychain               a generic-password item in the person's login Keychain (both macOS builds)
    windows-credential-manager   a generic credential in Windows Credential Manager (protected by DPAPI for the user)
    secret-service               an item in the desktop keyring over the Secret Service API (GNOME Keyring, KWallet)
    key-file                     only where no secret service answers (for example the strict snap): a file only the user can read

How the key arrives: the launcher writes one JSON line on the sidecar's stdin, the tether pipe that only it holds, before the
folder-grants record: ``{"credentials_key": "<base64url of 32 bytes>", "credentials_store": "<one of the four above>"}``
(``credentials_store`` may be absent: a launcher that does not say). The sidecar reads it only when started with
``serve --exit-on-stdin-eof --credentials-key-on-stdin``, which a desktop launcher that keeps the key passes. A ``model`` or ``config`` command that
the launcher starts receives the same values inside the one JSON request it reads on stdin. The key is never on a command line, in
the environment, in a file the sidecar writes or in a log. The first key received is kept for the life of the process: a later,
different one is refused.

The internal API (this module's :data:`CREDENTIALS`):

    CREDENTIALS.available            True once the launcher has handed over the key
    CREDENTIALS.put(name, value)     keep ``value`` (str) under ``name``; replaces an earlier value
    CREDENTIALS.get(name)            the value, or None (none kept, or it cannot be decrypted with this key)
    CREDENTIALS.has(name)            whether a value is kept under ``name`` (nothing is decrypted)
    CREDENTIALS.delete(name)         forget it; True when something was removed
    CREDENTIALS.names()              the names kept, sorted (never the values)
    CREDENTIALS.broker()             the ProductionCredentialBroker over the same store, for capability code
    CREDENTIALS.state()              {"available", "store", "words"}: what a screen may say (never a path, a name or a value)

A name is one to four ``/``-separated parts of lower-case letters, digits, ``.``, ``_`` and ``-`` (each 1 to 63 characters, not
starting with ``.``, ``_`` or ``-``), for example ``model/me_0123456789`` or ``apps/slack``. Every method raises
:class:`CredentialsUnavailable` (with words a person can read) while no key has arrived, and :class:`ValueError` for a bad name.
A value is never logged, never put in an exception and never returned by any HTTP route: routes say only whether one is kept.

**Which key the saved credentials were locked with.** Beside the records, ``key-check`` holds a key check value: an HMAC-SHA256 of a fixed
label under the master key (``v1:<hex>``), which tells whether a key is the right one without revealing it. It is written once, create-only,
when the store is first opened with a key that the saved records (if any) accept. Every later open compares it: a different key keeps the store
closed (``state()["problem"] == "key_mismatch"``), so nothing is saved under the wrong key, also when no record exists yet. A ``key-check``
that is not a private regular file, or not a check value, keeps the store closed the same way.

A sidecar started without a launcher (a source checkout, a server) receives no key: :attr:`DesktopCredentials.available` stays False,
and the existing secret handling (a key named by an environment variable, ``REDEVOPS_SECRET_BACKEND``) is unchanged.
"""
from __future__ import annotations

import base64
import binascii
import errno
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import threading
from typing import List, Optional

RECORD_KEY = "credentials_key"
#: The optional second field of a key record: which secret store of the operating system holds the master key.
STORE_FIELD = "credentials_store"
#: What a screen says for each store the launcher may name (the words are shown under a key field).
STORE_WORDS = {
    "macos-keychain": "Keys you enter are kept encrypted on this computer. The key that unlocks them is in your macOS Keychain.",
    "windows-credential-manager": "Keys you enter are kept encrypted on this computer. The key that unlocks them is in Windows Credential Manager.",
    "secret-service": "Keys you enter are kept encrypted on this computer. The key that unlocks them is in your desktop's keyring (Secret Service).",
    "key-file": ("Keys you enter are kept encrypted on this computer, but this computer has no keyring service, so the key that unlocks them is in "
                 "a file that only your user account can read. Anyone who can read your files can read these keys."),
}
STORE_KINDS = tuple(STORE_WORDS)
#: The key file of a strict snap: a keyring may well be running; the snap's confinement does not let it use one (no password-manager-service plug).
KEY_FILE_SNAP_WORDS = ("Keys you enter are kept encrypted on this computer. This snap is not allowed to use your desktop's keyring, so the key "
                       "that unlocks them is in a file that only your user account can read. Anyone who can read your files can read these keys.")
#: Where the key that unlocks the kept keys is, as Settings > Security says it (one sentence per store the launcher may name).
KEY_PLACE = {
    "macos-keychain": "The key that unlocks them is in your macOS Keychain, in an item that belongs to this app.",
    "windows-credential-manager": "The key that unlocks them is in Windows Credential Manager, in an entry that belongs to this app.",
    "secret-service": "The key that unlocks them is in your desktop's keyring (Secret Service), in an item that belongs to this app.",
    "key-file": "The key that unlocks them is in a file that only your user account can read: anyone who can read your files can read these keys.",
}
KEY_PLACE_UNKNOWN = "The key that unlocks them is kept outside the app's own storage."


#: A snap's systemd scope as the kernel names it in /proc/self/cgroup: ``snap.<snap name>.<app>-<uuid>.scope`` (one path segment).
_SNAP_SCOPE = re.compile(r"^snap\.([a-z0-9](?:-?[a-z0-9])*)\.[A-Za-z0-9][A-Za-z0-9-]*-[0-9a-f-]+\.scope$")


def _snap_from_cgroup() -> str:
    """The snap name from this process's cgroup, or "": a segment ``snap.<name>.<app>-<uuid>.scope`` (what snapd starts every app in)."""
    try:
        with open("/proc/self/cgroup", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return ""
    for line in lines:
        for segment in line.rpartition(":")[2].split("/"):
            m = _SNAP_SCOPE.match(segment)
            if m:
                return m.group(1)
    return ""


def snap_name() -> str:
    """The name of the strict snap this process is confined in, or "" when it is not in one. Asked of the kernel, never of an environment
    variable (the launcher starts the sidecar with an allowlisted environment, so SNAP and SNAP_NAME do not reach it).

    First the AppArmor label (``snap.<name>.<app>``). A strict snap's own profile may refuse that read: railsapps 0.1.12 gets EACCES on both
    attr files (``apparmor="DENIED" ... name="/proc/<pid>/attr/apparmor/current"``). Only when a security module refused that read (EACCES or
    EPERM) and no label could be read is the cgroup asked: snapd starts every app in a scope named ``snap.<name>.<app>-<uuid>.scope``. A
    classic snap's children share that scope but can read their label (``unconfined``), and a host with no security module answers the read
    with another error, so neither is taken for a strict snap. A label that can be read decides alone."""
    if not sys.platform.startswith("linux"):
        return ""
    refused = False
    for path in ("/proc/self/attr/apparmor/current", "/proc/self/attr/current"):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                label = f.read().strip()
        except OSError as e:
            refused = refused or e.errno in (errno.EACCES, errno.EPERM)
            continue
        if not label.startswith("snap."):
            return ""
        return label.split(" ", 1)[0].split(".")[1]
    return _snap_from_cgroup() if refused else ""


def snap_confined() -> bool:
    """Whether this process runs under a strict snap's confinement (see :func:`snap_name` for how that is asked of the kernel)."""
    return bool(snap_name())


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

def _platform_key(platform: Optional[str] = None) -> str:
    p = sys.platform if platform is None else platform
    return "win32" if p.startswith("win") else "linux" if p.startswith("linux") else p


#: The secret store of the operating system that holds the key which unlocks the saved keys, as a sentence names it, by platform: never
#: "keychain" on Windows or Linux (B8-01 W-C2). ``ITEM``: the app's own entry in it.
STORE_NAME = {"darwin": "the computer's keychain", "win32": "Windows Credential Manager", "linux": "your desktop's keyring"}
STORE_ITEM = {"darwin": "the keychain item", "win32": "the app's entry in Windows Credential Manager", "linux": "the app's item in your keyring"}
_STORE_NAME_OTHER = "the computer's secret store"


def store_name(platform: Optional[str] = None) -> str:
    """:data:`STORE_NAME` for ``platform`` (``sys.platform`` by default)."""
    return STORE_NAME.get(_platform_key(platform), _STORE_NAME_OTHER)


def store_item(platform: Optional[str] = None) -> str:
    """:data:`STORE_ITEM` for ``platform`` (``sys.platform`` by default)."""
    return STORE_ITEM.get(_platform_key(platform), "the app's item in " + _STORE_NAME_OTHER)


#: Why the store is closed, without what to do about it: where a platform's remedy (:func:`unavailable_remedy`) follows, it is said instead of
#: the rest of :func:`unavailable_words`, so that one remedy is given, not two (B8-01 N-D8).
UNAVAILABLE_REASON = ("This app's credential store is not open, so a new key cannot be saved here, and any key saved earlier cannot be read now "
                      "(it stays saved).")


def unavailable_words(platform: Optional[str] = None) -> str:
    """Why no new key can be saved, and a saved one cannot be read, while the store is closed (the saved one is kept: B8-01 F10), naming ``platform``'s secret store (:data:`UNAVAILABLE` is this platform's).
    It claims no saved key: there may be none (B8-01 W-C7)."""
    return (UNAVAILABLE_REASON + " Open the app from its launcher window (Start & open); "
            f"if this stays, {store_name(platform)} did not give the app its key.")


UNAVAILABLE = unavailable_words()
#: What a person can do while the store is not open (no key was handed over at Start), by the platform the app runs on. The launcher reads its
#: key again when Start & open is pressed in its window while the app runs (or its Model view acts), and hands it to the running app, so the
#: way back needs no restart: the computer's secret store has to answer that time. Shown after :data:`UNAVAILABLE`.
UNAVAILABLE_REMEDY = {
    # the locked keychain's prompt offers Cancel and OK; the prompt for the app's item offers Always Allow, Deny and Allow (B8-01 F7). A
    # missing or replaced item (a keychain reset) is not fixed by unlocking: said, as for Windows (B8-01 N-D2)
    "darwin": ("To keep a key: press Start & open in the app's window again. If macOS asks for your keychain password, enter it and choose "
               "Always Allow (or OK, when that prompt offers only Cancel and OK); Deny or Cancel leaves the store closed. If this stays, quit "
               "the app and open it again. If it still stays, the app's keychain item may be missing or replaced, which unlocking does not "
               "fix: the app's window says which when you open its Model view."),
    # Windows asks nothing: a closed store is the app's entry missing, damaged or not readable, which quitting does not bring back (B8-01 W-2)
    "win32": ("To keep a key: press Start & open in the app's window again. If this stays, the app's entry in Windows Credential Manager is "
              "missing, damaged or could not be read, and quitting the app does not bring it back: the app's window says which when you open "
              "its Model view. If the entry can be restored (from a backup, or on the computer and user the keys were saved on), restore it, "
              "then press Start & open again."),
    # a locked keyring is unlocked; no keyring service, a missing or replaced keyring item, or a key file that cannot be read, is not, and the
    # launcher says which (B8-01 N5-L, L-R2)
    "linux": ("If your desktop's keyring is locked (or its unlock prompt was cancelled or timed out), unlock it, then press Start & open in the "
              "app's window again: the running app then gets its key, with no restart. If no keyring service is running, the app's keyring "
              "item is missing or replaced, or the app's key file cannot be read, unlocking does not help: the app's window says which "
              "when you open its Model view, and what to do."),
    # the strict snap keeps the key in a file in its own folder (KEY_FILE_SNAP_WORDS): no keyring to unlock
    "snap": ("To keep a key: press Start & open in the app's window again. If this stays, the app's key file could not be read: the app's "
             "window says why when you open its Model view."),
}


def unavailable_remedy(platform: Optional[str] = None) -> str:
    """:data:`UNAVAILABLE_REMEDY` for ``platform`` (``sys.platform`` by default); "" for a platform without a desktop build."""
    p = sys.platform if platform is None else platform
    if p.startswith("linux") and platform is None and snap_confined():
        return UNAVAILABLE_REMEDY["snap"]
    return UNAVAILABLE_REMEDY.get(_platform_key(p), "")


#: The launcher handed over a key, and none of the saved credentials opens with it: they were saved under another key (the keychain item was
#: replaced or a second key was made). The store is NOT opened, so nothing is saved over them and nothing is shown as empty.
def key_mismatch_words(platform: Optional[str] = None) -> str:
    """:data:`KEY_MISMATCH` naming ``platform``'s secret store."""
    return (f"The keys saved in this app were locked with a different key than the one {store_name(platform)} gave the app now, so they "
            f"cannot be opened. Nothing was changed. If {store_item(platform)} was replaced or removed, restore it and start the app again.")


KEY_MISMATCH = key_mismatch_words()
#: The key check value beside the records: which key they were locked with, without revealing it.
CHECK_FILE = "key-check"
_CHECK_LABEL = b"aos.desktop-credentials.key-check/v1"
_CHECK_MAX = 256
#: The launcher handed over a key, no saved credential is left, but the store was first opened with another key (its key check value is
#: another key's): for example the app's data was restored on a new computer, or the keychain item was deleted. That key cannot come
#: back, and nothing is lost by starting again, so the words say how (review N1).
KEY_LOST_NOTHING_SAVED = (f"The key {store_name()} gave the app is not the one its credential store was set up with, and no saved key "
                          "is left in that store, so nothing is lost by starting it again. Quit the app, move the folder {root} away (or "
                          f"delete the file key-check in it), then start the app again: a new store is set up with the key from {store_name()}.")
#: Saved credentials exist, but not one of them is a private regular file, so none can be tried with the key (review N2).
RECORDS_NOT_PRIVATE = ("The keys saved in this app are in files that other users of this computer can read (or that are not regular files), "
                       "so the app does not open them. Nothing was changed. Make the folder {root} private to your user (for example "
                       "chmod -R go-rwx on it), then start the app again.")
#: How many saved credentials are tried when the store is opened (one that opens is enough).
_PROBE = 16


class CredentialsUnavailable(RuntimeError):
    """No key has arrived from the launcher (no launcher, or the operating system's secret store could not be read)."""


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
    if not isinstance(obj, dict) or RECORD_KEY not in obj or set(obj) - {RECORD_KEY, STORE_FIELD}:
        return None
    if STORE_FIELD in obj and obj[STORE_FIELD] not in STORE_KINDS:
        return None
    return decode_key(obj[RECORD_KEY])


def store_kind(value: object) -> str:
    """The store a launcher named (one of :data:`STORE_KINDS`), or ``""`` for anything else."""
    return value if isinstance(value, str) and value in STORE_KINDS else ""


def parse_store(line: bytes) -> str:
    """The ``credentials_store`` of one valid record line, or ``""``."""
    if parse_record(line) is None:
        return ""
    try:
        return store_kind(json.loads(bytes(line).decode("utf-8")).get(STORE_FIELD))
    except (UnicodeDecodeError, ValueError, AttributeError):
        return ""


def default_root(env=None, home: Optional[str] = None, platform: Optional[str] = None) -> str:
    """``<per-user application state>/<app id>/credentials``: beside ``authority`` (agentic_os/desktop_profile.py)."""
    from .desktop_profile import state_dir
    # The platform in effect, as state_dir decides it: with ``platform`` left out on Windows, ``(platform or "")`` chose posixpath, whose
    # dirname of a backslash path is "", so the store's root was the RELATIVE path "credentials" in the process's working directory.
    platform = sys.platform if platform is None else platform
    d = state_dir(env, home, platform)
    import ntpath
    import posixpath
    path = ntpath if platform.startswith("win") else posixpath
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
        self._kind = ""
        self._mismatch = False
        self._words = ""                                     # why the store stays closed, when it is not the plain mismatch
        self.launcher = False                                # a desktop launcher hands this process its key (expect_launcher)

    def expect_launcher(self) -> None:
        """This process was started by a desktop launcher that hands it the store's key (``serve --credentials-key-on-stdin``, or its
        ``model`` command): a closed store is then the launcher's key that did not arrive, and the screens say what to do about it. A
        server or a container (which may be a packaged build too) never calls this."""
        self.launcher = True

    @property
    def available(self) -> bool:
        return self._store is not None

    @property
    def root(self) -> str:
        return self._root or default_root()

    def open(self, key: bytes, store: str = "") -> bool:
        """Open the store with ``key``. True when it is open with this key; False for a bad key or a key other than the one already in use
        (the first key stays). ``store``: which secret store of the operating system the launcher read the key from (kept with the first key)."""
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
            opened = EncryptedFileSecretStore(root, key=bytes(key))
            check = _key_check(root, bytes(key))
            probe = None
            if check in ("absent", "empty"):
                probe = _probe(opened)
                if probe == "unsafe":
                    # saved credentials exist but none could be tried: never take this key as the store's (N2)
                    return self._closed(RECORDS_NOT_PRIVATE.format(root=root))
                if probe == "mismatch":
                    # saved credentials exist and this key opens none of them: never start as if the store were empty
                    return self._closed(KEY_MISMATCH)
                if check == "empty":
                    _remove_empty_check(root)                   # an interrupted write: set up again (nothing saved, or this key opens them)
                    check = "absent"
                if check == "absent":
                    check = _write_key_check(root, bytes(key))  # create-only: a second process that wrote first decides
            if check != "ok":
                # another key's check value, or one that cannot be trusted
                if check == "mismatch" and (probe or _probe(opened)) == "none":
                    return self._closed(KEY_LOST_NOTHING_SAVED.format(root=root))
                return self._closed(KEY_MISMATCH)
            self._mismatch, self._words = False, ""
            self._store, self._broker, self._kind = opened, ProductionCredentialBroker(opened), store_kind(store)
        return True

    def local_approval_secret(self) -> str:
        """Domain-separated installation secret, available only after the launcher key check."""
        with self._lock:
            if self._store is None:
                return ""
            return hmac.new(self._store._key, b"agentic-os/desktop/approval/v1", hashlib.sha256).hexdigest()

    def _closed(self, words: str) -> bool:
        self._mismatch, self._words = True, words
        return False

    def _require(self):
        store = self._store
        if store is None:
            raise CredentialsUnavailable((self._words or KEY_MISMATCH) if self._mismatch else UNAVAILABLE)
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

    def file_kept(self, name: str) -> bool:
        """Whether the saved credential ``name`` still has its encrypted file (a regular file, not a link) in this store's folder. Needs neither
        the store's key nor the computer's secret store, so it is known while the store is closed (B8-01 N-FD1): with no file the key is
        missing, never "saved, but it cannot be read now". The file is not opened. A folder that cannot be looked into says nothing, so the key
        is taken as kept (True)."""
        _check_name(name)
        target = os.path.join(self.root, NAMESPACE, *name.split("/")) + ".enc"
        try:
            st = os.lstat(target)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True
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
        """What a screen may say about the store: whether it is open, which secret store of the operating system holds its key, and that in
        words. Never a saved credential's name or value. The words of a key that no longer opens the store name the credentials folder
        (review N1: the way out is to move it away), and reach only the person's own screens (/api/model-egress, /api/installation-config)."""
        if not self.available:
            if self._mismatch:
                return {"available": False, "store": "", "words": self._words or KEY_MISMATCH, "problem": "key_mismatch"}
            return {"available": False, "store": "", "words": UNAVAILABLE}
        kind = self._kind
        words = KEY_FILE_SNAP_WORDS if kind == "key-file" and snap_confined() else STORE_WORDS.get(
            kind, "Keys you enter are kept encrypted on this computer, with the key that unlocks them outside the app's files.")
        return {"available": True, "store": kind, "words": words}


def _check_value(key: bytes) -> bytes:
    return b"v1:" + hmac.new(bytes(key), _CHECK_LABEL, hashlib.sha256).hexdigest().encode("ascii")


def _key_check(root: str, key: bytes) -> str:
    """``ok`` (the check value is this key's), ``absent`` (none written yet) or ``mismatch`` (another key's, or a file that cannot be trusted:
    a link, not a regular file, readable by others, too long, not a check value)."""
    path = os.path.join(root, CHECK_FILE)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return "absent" if not os.path.lexists(path) else "mismatch"
    except OSError:
        return "mismatch"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return "mismatch"
        from ._platform import files as _files
        if _files.HAS_POSIX_MODES:
            if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                return "mismatch"
        elif _files.private_file_problem(path):
            return "mismatch"
        raw = os.read(fd, _CHECK_MAX + 1)
    except OSError:
        return "mismatch"
    finally:
        os.close(fd)
    if len(raw) > _CHECK_MAX:
        return "mismatch"
    if not raw.strip():
        return "empty"                                          # an interrupted first write (no hard links: written in place)
    return "ok" if hmac.compare_digest(raw.strip(), _check_value(key)) else "mismatch"


def _write_key_check(root: str, key: bytes) -> str:
    """Write this key's check value if none exists (a private temporary file hard-linked into place, so an existing one is never
    replaced), then read it back: the answer of :func:`_key_check`."""
    from ._platform import files as _files
    path = os.path.join(root, CHECK_FILE)
    tmp = os.path.join(root, f".{CHECK_FILE}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    except OSError:
        return _key_check(root, key)
    try:
        try:
            os.write(fd, _check_value(key) + b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        if not _files.HAS_POSIX_MODES:
            _files.make_private(tmp)
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass                                                # another process wrote first: its value decides
        except OSError:
            # a file system without hard links (N3): create the final name exclusively and write it in place; an interrupted write
            # leaves an empty file, which the next open sets up again while nothing is saved
            try:
                fd2 = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
            except FileExistsError:
                return _key_check(root, key)
            try:
                os.write(fd2, _check_value(key) + b"\n")
                os.fsync(fd2)
            finally:
                os.close(fd2)
            if not _files.HAS_POSIX_MODES:
                _files.make_private(path)
    except OSError:
        return "mismatch"
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return _key_check(root, key)


def _remove_empty_check(root: str) -> None:
    path = os.path.join(root, CHECK_FILE)
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode) and st.st_size == 0:
            os.unlink(path)
    except OSError:
        pass


def _probe(store) -> str:
    """What the saved credentials say about ``store``'s key: ``none`` (no saved credential), ``opens`` (one of them decrypts with it),
    ``mismatch`` (none of the first :data:`_PROBE` does) or ``unsafe`` (some exist, but not one could be tried: not private, not a
    regular file). Nothing is decrypted beyond what is needed."""
    from runtime_contracts.secrets_local.store import SecretAccessError
    base = os.path.join(store.root, NAMESPACE)
    tried = skipped = 0
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(dirpath, d)))
        for f in sorted(filenames):
            if not f.endswith(".enc"):
                continue
            full = os.path.join(dirpath, f)
            try:
                store._check_safe(full)                               # noqa: SLF001 - the store's own file checks
                with open(full, "rb") as fh:
                    blob = fh.read(MAX_VALUE + 4096)
            except (SecretAccessError, OSError):
                skipped += 1
                continue
            try:
                store._open(blob)                                     # noqa: SLF001 - decrypt only; the value is dropped at once
                return "opens"
            except SecretAccessError:
                tried += 1
            if tried >= _PROBE:
                return "mismatch"
    if tried:
        return "mismatch"
    return "unsafe" if skipped else "none"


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
        (CREDENTIALS if credentials is None else credentials).open(key, parse_store(raw))
    return True


__all__ = ["CREDENTIALS", "CredentialsUnavailable", "UNAVAILABLE_REASON", "DesktopCredentials", "KEY_FILE_SNAP_WORDS", "KEY_MISMATCH", "KEY_PLACE", "KEY_PLACE_UNKNOWN", "RECORD_KEY", "STORE_FIELD", "STORE_KINDS", "STORE_WORDS", "UNAVAILABLE", "UNAVAILABLE_REMEDY", "unavailable_remedy",
           "STORE_NAME", "STORE_ITEM", "store_name", "store_item", "unavailable_words", "key_mismatch_words",
           "decode_key", "default_root", "feed", "is_record", "parse_record", "parse_store", "snap_confined", "snap_name", "store_kind", "valid_name"]
