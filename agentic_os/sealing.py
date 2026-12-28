"""Platform-held, rotating sealing keys: the ``SealKeyring`` port.

A sealed object (a decision record, an action plan, a deal-closing record) carries a MAC that only the platform can
produce or check. Callers never hold key material: they call :meth:`SealKeyring.seal` and get back a
:class:`Seal` (``kid`` + ``mac``), and later call :meth:`SealKeyring.verify` with the payload, the seal and the
verification time, and get back a :class:`Verdict` (``ok`` or a refusal with a reason code).

What the port guarantees:

* **Domain separation.** Every seal names a domain (one per sealed-object family, e.g. ``retail.decision-record``).
  The MAC key is derived per domain from the keyring key, and the domain is also bound into the MAC input, so a
  seal made for one domain never verifies in another.
* **Payload kinds.** A payload is raw bytes or a JSON mapping; the kind is bound into the MAC input, so bytes never
  verify as a mapping (or the reverse). A mapping must be JSON-stable: string keys, lists (not tuples), str / int /
  finite float / bool / None leaves; anything that would not survive a JSON round trip unchanged is refused.
* **Platform-held, persistent keys.** The keyring (each key's ``kid``, ``created_at``, ``retired_at`` and its
  random 32-byte material) is one record kept in the kernel's secret store (any ``runtime_contracts`` SecretStore:
  the encrypted-file, keyring or Vault/OpenBao backends in :mod:`agentic_os.secrets`). It is re-read on every call,
  so a seal made before a restart verifies after it, and a rotation made by another process is seen at once.
* **Conditional writes.** Every write of the record is conditional on the record the writer read: creation only if
  none exists, a rotation only over the generation it read. The production-supported stores do it natively: the
  encrypted-file store (a lock file beside the secret plus an atomic replace) and Vault/OpenBao KV v2 (check-and-set;
  ``cas=0`` to create; a mount that is not KV v2 is refused). Any other store (OS keyring, KeePassXC, the dev file
  stores) needs an explicit ``write_lock_path`` shared by every writer on the host, or ``single_process=True``. Of two
  writers racing, exactly one wins; the loser of a rotation gets ``rotation_conflict``, the loser of a bootstrap adopts
  the winner's keyring.
* **Rotation with a retirement window.** :meth:`SealKeyring.rotate` retires the current key (``retired_at`` = the
  platform clock) and makes a new current key. A retired key keeps verifying while both the caller's ``at`` and the
  platform clock are at most ``retired_at + accept_window``; the window is at least :data:`MIN_ACCEPT_WINDOW` (the 30-day
  decision validity plus a margin) and a configuration below it is refused. Every retired key is kept until its own
  window has passed, so any number of rotations inside 30 days never drops a key that still has a seal in its window.
  Past the window the key material is erased (at the next rotation) and only its id and dates remain.
* **Fail closed.** A missing, unreadable or corrupt keyring, an unknown ``kid``, an expired or not-yet-valid key, a
  malformed seal or a MAC mismatch is a refusal with a distinct reason code (:class:`Reason`); ``verify`` never raises
  and never returns ok on an error. ``seal``, ``initialise``, ``rotate`` and ``status`` raise only
  :class:`SealingError`. The keyring is never created implicitly: only ``initialise(create_if_missing=True)`` (the
  install / first-run step) creates one, only when the store reports it absent with a typed signal, only with a
  create-only write, and never under a store root that does not exist or over a deleted keyring.
* **No key material outside the kernel.** No exception message, ``repr``, status or log line carries key bytes. An
  exception raised by a public method is created fresh in that method's frame (no cause, no context, no inner frames),
  so captured-locals reprs, cause/context chains and traceback walks on error paths reach no key material; key objects
  never repr or pickle their material. MACs are compared in constant time. A record is validated (dumped and re-parsed)
  before it is written.
* **No hidden clock.** The platform ``clock`` is injected; ``verify`` also takes the verification time ``at`` from the
  caller. All times are normalised to UTC.

Rotation is an operator action: it takes an :class:`~agentic_os.mission.principal.AuthenticatedPrincipal` (that exact
class) that the injected verifier (default: the process's authentication-layer issuer) accepts, of kind ``user``, with a
str id, tenant ``*`` (a platform principal, not a tenant-scoped one), a verified authentication method
(:data:`ROTATE_METHODS`) and the exact role ``admin`` or ``operator`` (never ``requester``), plus the ``kid`` the operator
means to retire (a compare-and-swap).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Protocol, Tuple, Union

#: how long an approved decision stays valid; a retired key must keep verifying at least this long
DECISION_VALIDITY = timedelta(days=30)
#: the smallest margin past the decision validity that a retired key keeps verifying
MIN_MARGIN = timedelta(days=1)
#: the smallest accepted ``accept_window``; a configuration below it is refused
MIN_ACCEPT_WINDOW = DECISION_VALIDITY + MIN_MARGIN
#: the default ``accept_window``: the decision validity plus a week
DEFAULT_ACCEPT_WINDOW = DECISION_VALIDITY + timedelta(days=7)
#: default and largest lock wait, seconds
DEFAULT_LOCK_TIMEOUT = 30.0
MAX_LOCK_TIMEOUT = 3600.0

KEYRING_FORMAT = "agentic-os.sealing.keyring"
KEYRING_VERSION = 1
DEFAULT_NAMESPACE = "agentic-os-sealing"
DEFAULT_PATH = "keyring"
#: principal roles that may rotate the keyring (exact names)
ROTATE_ROLES = frozenset({"admin", "operator"})
#: authentication methods a rotating principal may carry (a verified sign-in or a platform credential)
ROTATE_METHODS = frozenset({"control-token", "owner-token", "projects-sign-in"})
#: the tenant of a platform (unscoped) principal
PLATFORM_TENANT = "*"

_KEY_BYTES = 32
_MAX_DEPTH = 64
_MAX_ID = 256
_LABEL = b"agentic-os/seal/v1"
_KID_RE = re.compile(r"[0-9a-f]{16}")
_MAC_RE = re.compile(r"[0-9a-f]{64}")
_DOMAIN_RE = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,127}")
_UTC = timezone.utc


class Reason:
    """Reason codes. ``verify`` returns one of the verification codes; ``SealingError.reason`` is one of these too."""

    OK = "ok"
    # the keyring itself
    KEYRING_MISSING = "keyring_missing"          # the store reports (typed) that it holds no keyring
    KEYRING_UNREADABLE = "keyring_unreadable"    # the store could not be read (access, decryption, transport, any other error)
    KEYRING_CORRUPT = "keyring_corrupt"          # the record was read but is not a valid keyring
    # the seal
    UNKNOWN_KID = "unknown_kid"                  # the seal names a key this keyring never held
    KEY_EXPIRED = "key_expired"                  # the key was retired more than accept_window before ``at`` or the clock
    KEY_NOT_YET_VALID = "key_not_yet_valid"      # ``at`` is earlier than the key's creation
    MAC_MISMATCH = "mac_mismatch"                # the MAC does not match this domain + payload under that key
    MALFORMED_SEAL = "malformed_seal"            # the seal is not {kid: 16 hex, mac: 64 hex}
    # the request
    INVALID_DOMAIN = "invalid_domain"
    INVALID_PAYLOAD = "invalid_payload"
    INVALID_TIME = "invalid_time"                # ``at`` / the clock is not an aware datetime, or the clock went backwards
    CLOCK_UNAVAILABLE = "clock_unavailable"      # the platform clock raised
    INTERNAL_ERROR = "internal_error"
    # rotation / initialisation / configuration
    NOT_AUTHORISED = "not_authorised"
    ROTATION_CONFLICT = "rotation_conflict"      # the record changed since it was read (a lost race), or the wrong kid was named
    LOCK_UNAVAILABLE = "lock_unavailable"
    WRITE_FAILED = "write_failed"
    CONFIG_INVALID = "config_invalid"            # a configuration below the minimum, or one whose window cannot be represented


VERIFY_REFUSALS = frozenset({
    Reason.KEYRING_MISSING, Reason.KEYRING_UNREADABLE, Reason.KEYRING_CORRUPT, Reason.UNKNOWN_KID,
    Reason.KEY_EXPIRED, Reason.KEY_NOT_YET_VALID, Reason.MAC_MISMATCH, Reason.MALFORMED_SEAL, Reason.INVALID_DOMAIN,
    Reason.INVALID_PAYLOAD, Reason.INVALID_TIME, Reason.CLOCK_UNAVAILABLE, Reason.CONFIG_INVALID, Reason.INTERNAL_ERROR,
})


class SealingError(Exception):
    """A sealing operation was refused. ``reason`` is a :class:`Reason` code; the message never carries key material."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason
        self.detail = message


class SealingConfigError(SealingError, ValueError):
    """The keyring was configured below the minimum (e.g. ``accept_window`` < :data:`MIN_ACCEPT_WINDOW`)."""


def _exact_str(value: Any) -> Optional[str]:
    """``value`` as an exact ``str`` (a subclass is copied to a plain str; its overrides are never called), else None."""
    return str.__str__(value) if isinstance(value, str) else None


@dataclass(frozen=True)
class Seal:
    """What a caller stores beside a sealed object. Carries no key material."""

    kid: str
    mac: str

    def as_dict(self) -> Dict[str, str]:
        return {"kid": self.kid, "mac": self.mac}

    @classmethod
    def parse(cls, value: Any) -> Optional["Seal"]:
        """A :class:`Seal` from a ``Seal`` or a ``{"kid", "mac"}`` mapping, or ``None`` if it is not well formed."""
        if isinstance(value, Seal):
            kid, mac = value.kid, value.mac
        elif isinstance(value, Mapping):
            kid, mac = value.get("kid"), value.get("mac")
        else:
            return None
        kid, mac = _exact_str(kid), _exact_str(mac)
        if kid is None or mac is None or not _KID_RE.fullmatch(kid) or not _MAC_RE.fullmatch(mac):
            return None
        return cls(kid, mac)


@dataclass(frozen=True)
class Verdict:
    """The answer of :meth:`SealKeyring.verify`. Truthy only when ``ok``; ``ok`` is always a real bool."""

    ok: bool
    reason: str
    kid: Optional[str] = None

    def __post_init__(self) -> None:
        if type(self.ok) is not bool:
            raise TypeError("Verdict.ok must be a bool")

    def __bool__(self) -> bool:
        return self.ok is True


@dataclass(frozen=True)
class KeyInfo:
    """A key's public facts. ``accepted_until`` is ``None`` for the current key (and the largest representable time when
    ``retired_at + accept_window`` cannot be represented); ``material_held`` is ``False`` once a retired key's window has
    passed and its material was erased."""

    kid: str
    created_at: datetime
    retired_at: Optional[datetime]
    accepted_until: Optional[datetime]
    material_held: bool
    rotated_by: Optional[str] = None


@dataclass(frozen=True)
class KeyringStatus:
    current_kid: str
    generation: int
    accept_window: timedelta
    keys: Tuple[KeyInfo, ...]


# ── storage port ──────────────────────────────────────────────────────────────────────────────────────

class KeyringUnreadable(Exception):
    """Raised by a :class:`KeyringStorage` when the record exists (or may exist) but cannot be read."""


class KeyringConflict(Exception):
    """Raised by :meth:`KeyringStorage.save` when the stored record is not the predecessor of the one being written."""


class KeyringDeleted(KeyringUnreadable):
    """Raised by a :class:`KeyringStorage` when the store holds a deleted keyring (Vault KV v2: the current version is
    soft-deleted or destroyed). Reported as ``keyring_missing`` with its own message, and never re-created."""


class KeyringMisconfigured(KeyringUnreadable):
    """Raised by a :class:`KeyringStorage` when the store is not set up for the keyring: its root does not exist, or the
    Vault mount is not KV v2. Reported as ``config_invalid``."""


class KeyringStorage(Protocol):
    """Where the keyring record lives.

    ``load`` returns the stored bytes, ``None`` only when the store reports (with a typed signal) that it holds no record,
    and raises :class:`KeyringUnreadable` (or :class:`KeyringDeleted` / :class:`KeyringMisconfigured`) on any other
    failure.

    ``save`` is a **conditional** write keyed on the record's ``generation``: a generation-1 record is written only if no
    record exists (create-only); a generation-N record only if the stored record is generation N-1. Anything else raises
    :class:`KeyringConflict` and writes nothing. The check and the write must be atomic against every other writer.

    A storage whose store cannot tell "absent" from "unreadable" sets ``reliable_absence = False``; the keyring is then
    never created through it."""

    location: str

    def load(self) -> Optional[bytes]: ...

    def save(self, blob: bytes) -> None: ...


def _generation_of(blob: Optional[bytes]) -> int:
    """The ``generation`` field of a stored record; 0 for no record, -1 for a record that is not a keyring."""
    if blob is None:
        return 0
    gen: Any = -1
    try:
        doc = json.loads(blob.decode("utf-8"))
        gen = doc.get("generation", -1) if isinstance(doc, dict) else -1
        doc = None
    except (UnicodeDecodeError, ValueError, RecursionError):
        gen = -1
    return gen if type(gen) is int and gen >= 1 else -1


def _is_absent(e: BaseException) -> bool:
    """A typed "nothing stored here" from a store. ``SecretNotFoundError`` from :mod:`agentic_os.secrets.stores`; for the
    ``runtime_contracts`` dev ``FileSecretStore``, which predates that type, only its exact absence error (the base class,
    exact message), never a substring of any other error."""
    from runtime_contracts.secrets_local.store import SecretAccessError  # noqa: PLC0415
    from .secrets.stores import SecretNotFoundError  # noqa: PLC0415
    if isinstance(e, SecretNotFoundError):
        return True
    return type(e) is SecretAccessError and e.args == ("secret not found",)


def _store_error(e: BaseException) -> Exception:
    """The storage-port exception for a store failure (by type only; the store's text is never echoed)."""
    from .secrets.stores import SecretDeletedError, SecretStoreConfigError  # noqa: PLC0415
    if isinstance(e, SecretDeletedError):
        return KeyringDeleted("the secret store holds a deleted keyring")
    if isinstance(e, SecretStoreConfigError):
        return KeyringMisconfigured("the secret store is not set up for the keyring (missing root, not Vault KV v2, or "
                                    "a lock file that can never be taken)")
    return KeyringUnreadable(f"the secret store could not read the keyring ({type(e).__name__})")


def _name(value: Any, what: str) -> str:
    v = _exact_str(value)
    if v is None or not v or len(v) > _MAX_ID or "\x00" in v:
        raise SealingConfigError(Reason.CONFIG_INVALID, f"the keyring {what} must be a non-empty str (at most "
                                                        f"{_MAX_ID} characters, no NUL)")
    return v


def _abs_path(value: Any, what: str) -> Optional[str]:
    if value is None:
        return None
    v = _exact_str(value)
    if v is None or not v or "\x00" in v or not os.path.isabs(v):
        raise SealingConfigError(Reason.CONFIG_INVALID, f"{what} must be an absolute path")
    return v


def _store_root(store: Any) -> Optional[str]:
    """The directory a file-backed store keeps its secrets under (``root``), or None for a store without one."""
    root = getattr(store, "root", None)
    return root if type(root) is str and os.path.isabs(root) else None


class SecretStoreKeyringStorage:
    """The keyring record in a ``runtime_contracts`` SecretStore (``put`` / ``_read``), as one ASCII JSON value at
    ``namespace``/``path``. The kernel reads the store directly (it is the platform side of the boundary); nothing read
    here is returned to a caller.

    Conditional writes: a store with ``read_versioned`` and ``put_if`` (the encrypted-file and Vault/OpenBao KV v2
    stores) does the check-and-set itself, which is safe across processes and, for Vault, across hosts. Any other store
    is written under an exclusive host lock file. Its location never depends on the caller's environment (HOME, state
    directories): it is ``write_lock_path`` when given (an absolute path every writer on the host must share), else, for
    a file-backed store (one with a ``root`` directory), a lock file beside the record inside that root, so every
    process that opens the same store takes the same lock. A store with neither (the OS keyring, KeePassXC) is refused
    unless ``write_lock_path`` is given, or ``single_process=True`` (only this process ever writes: a process lock).
    Nothing is created on disk until the first write, so a verify-only process builds with a read-only HOME.

    A store that is not production grade (the dev ``env`` and file stores) is refused unless
    ``allow_development_store`` is set. The bare ``runtime_contracts`` ``FileSecretStore`` is refused even then: its
    ``put`` truncates the file in place, so a crash or a concurrent reader could see a partial keyring (use
    ``WindowsSafeFileSecretStore``, whose ``put`` is an atomic replace)."""

    def __init__(self, store: Any, *, namespace: str = DEFAULT_NAMESPACE, path: str = DEFAULT_PATH,
                 allow_development_store: bool = False, write_lock_path: Optional[str] = None,
                 single_process: bool = False, lock_timeout: Optional[float] = DEFAULT_LOCK_TIMEOUT) -> None:
        namespace, path = _name(namespace, "namespace"), _name(path, "path")
        if type(single_process) is not bool or type(allow_development_store) is not bool:
            raise SealingConfigError(Reason.CONFIG_INVALID, "single_process and allow_development_store are bools")
        explicit = _abs_path(write_lock_path, "write_lock_path")
        if not getattr(store, "is_production_grade", False) and not allow_development_store:
            raise SealingConfigError(Reason.CONFIG_INVALID, "the sealing keyring needs a production-grade secret store "
                                     "(encrypted-file or vault; see the contract for the others)")
        if _non_atomic_file_store(store):
            raise SealingConfigError(Reason.CONFIG_INVALID, "this dev file store does not write atomically (its put "
                                     "truncates in place); use WindowsSafeFileSecretStore for a development keyring")
        self._store = store
        self._namespace = namespace
        self._path = path
        self._timeout = _lock_timeout(lock_timeout)
        self._root = _store_root(store)
        self.location = f"{getattr(store, 'provider', type(store).__name__)}:{namespace}/{path}"
        self.native_conditional_write = callable(getattr(store, "read_versioned", None)) and \
            callable(getattr(store, "put_if", None))
        self.reliable_absence = getattr(store, "reliable_absence", True) is not False
        self._write_lock_path: Optional[str] = None
        if not self.native_conditional_write and not single_process:
            self._write_lock_path = explicit or self._beside_the_record()
            if self._write_lock_path is None:
                raise SealingConfigError(Reason.CONFIG_INVALID, "this secret store has no conditional write and no "
                                         "directory of its own: pass write_lock_path (an absolute path that every "
                                         "writer on this host shares) or single_process=True")
        self._process_lock = _process_lock("write:" + self.location)

    def _beside_the_record(self) -> Optional[str]:
        if self._root is None or not callable(getattr(self._store, "_resolve", None)):
            return None
        try:
            target = self._store._resolve(self._namespace, self._path)  # noqa: SLF001 — a path, nothing is opened
        except Exception:  # noqa: BLE001
            return None
        if type(target) is not str:
            return None
        return os.path.join(os.path.dirname(target), "." + os.path.basename(target) + ".sealing-lock")

    def __repr__(self) -> str:
        return f"SecretStoreKeyringStorage({self.location!r})"

    def _ref(self) -> Any:
        from runtime_contracts.protocol.secrets import SecretRef  # noqa: PLC0415
        return SecretRef(provider=getattr(self._store, "provider", ""), namespace=self._namespace, path=self._path)

    def load(self) -> Optional[bytes]:
        """The stored record; None on a typed absence. A store with a native conditional write is read through
        ``read_versioned``, so a read also checks what the write will rely on (a Vault mount that is not KV v2 is
        refused on the first read)."""
        missing = False
        failure: Optional[Exception] = None
        raw: Any = None
        try:
            if self.native_conditional_write:
                raw = self._store.read_versioned(self._ref())[0]
            else:
                raw = self._store._read(self._ref())  # noqa: SLF001 — the platform side of the broker boundary
        except Exception as e:  # noqa: BLE001 — classified by type, never echoed
            missing = _is_absent(e)
            failure = None if missing else _store_error(e)
        if missing:
            return None
        if failure is not None:
            raise failure
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if not isinstance(raw, (bytes, bytearray)):
            raise KeyringUnreadable("the secret store returned no bytes for the keyring")
        return bytes(raw)

    def _read_versioned(self) -> Tuple[int, Optional[str]]:
        """(generation of the stored record, its version token); (0, None) when absent."""
        missing = False
        failure: Optional[Exception] = None
        gen, token = -1, None
        try:
            raw, token = self._store.read_versioned(self._ref())
            gen = _generation_of(bytes(raw))
            raw = None
        except Exception as e:  # noqa: BLE001
            missing = _is_absent(e)
            failure = None if missing else _store_error(e)
        if missing:
            return 0, None
        if failure is not None:
            raise failure
        return gen, token

    def save(self, blob: bytes) -> None:
        want = _generation_of(blob) - 1           # the predecessor: 0 = nothing stored
        if want < 0:
            raise KeyringConflict("not a keyring record")
        if self.native_conditional_write:
            from .secrets.stores import SecretLockUnavailableError, SecretWriteConflictError  # noqa: PLC0415
            gen, token = self._read_versioned()
            if gen != want:
                raise KeyringConflict("the stored keyring is not the one this write replaces")
            conflict = False
            busy = False
            failure: Optional[Exception] = None
            try:
                self._store.put_if(namespace=self._namespace, path=self._path, value=blob,
                                   expected=token if want else None, timeout=self._timeout)
            except SecretWriteConflictError:
                conflict = True
            except SecretLockUnavailableError:
                busy = True
            except Exception as e:  # noqa: BLE001 — typed, never echoed; a plain failure becomes write_failed
                failure = _store_error(e)
            if conflict:
                raise KeyringConflict("the stored keyring changed during the write")
            if busy:
                raise SealingError(Reason.LOCK_UNAVAILABLE, "another writer holds the secret store's lock file")
            if failure is not None:
                raise failure
            return
        with self._emulated_lock():
            if _generation_of(self.load()) != want:
                raise KeyringConflict("the stored keyring is not the one this write replaces")
            self._store.put(namespace=self._namespace, path=self._path, value=blob,
                            classifications=("credential", "sealing-keyring"))

    def _prepare_lock_file(self) -> None:
        """Before the first write: the lock file's directory exists. A file-backed store's root is never created here
        (a missing root is an unmounted volume or a mistyped path); a directory inside it, or the parent of an explicit
        ``write_lock_path``, is created private."""
        from ._platform import files  # noqa: PLC0415
        assert self._write_lock_path is not None
        if self._root is not None and not os.path.isdir(self._root):
            raise KeyringMisconfigured("the secret store root does not exist")
        failure: Optional[SealingError] = None
        try:
            files.ensure_private_dir(os.path.dirname(self._write_lock_path))
        except OSError as e:
            failure = _lock_error(e, "the keyring lock file's directory")
        if failure is not None:
            raise failure

    @contextmanager
    def _emulated_lock(self) -> Iterator[None]:
        if not self._process_lock.acquire(timeout=self._timeout):
            raise SealingError(Reason.LOCK_UNAVAILABLE, "another writer in this process holds the keyring write lock")
        try:
            if self._write_lock_path is None:
                if self._root is not None and not os.path.isdir(self._root):
                    raise KeyringMisconfigured("the secret store root does not exist")
                yield
                return
            self._prepare_lock_file()
            with _held_file_lock(self._write_lock_path, self._timeout):
                yield
        finally:
            self._process_lock.release()


# ── the keyring record ────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Key:
    kid: str
    created_at: datetime
    retired_at: Optional[datetime]
    material: Optional[bytes] = field(default=None, repr=False, compare=False)
    rotated_by: Optional[str] = None

    def __getstate__(self) -> Any:      # never pickled with its material
        raise TypeError("a sealing key cannot be pickled")


@dataclass(frozen=True)
class _Ring:
    generation: int
    keys: Tuple[_Key, ...]

    @property
    def current(self) -> _Key:
        return next(k for k in self.keys if k.retired_at is None)

    def get(self, kid: str) -> Optional[_Key]:
        return next((k for k in self.keys if k.kid == kid), None)


class _Corrupt(Exception):
    pass


def _kid_for(material: bytes) -> str:
    return hmac.new(material, _LABEL + b"\x00kid", hashlib.sha256).hexdigest()[:16]


def _ts(value: Any) -> datetime:
    if type(value) is not str:
        raise _Corrupt("timestamp")
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        t = None
    if t is None or t.tzinfo is None or t.utcoffset() is None:
        raise _Corrupt("timestamp")
    return t.astimezone(_UTC)


def _material(value: Any) -> bytes:
    if type(value) is not str:
        raise _Corrupt("material")
    try:
        raw = base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raw = b""
    if len(raw) != _KEY_BYTES:
        raise _Corrupt("material")
    return raw


def _who(value: Any) -> Optional[str]:
    if value is None:
        return None
    if type(value) is not str or not value or len(value) > _MAX_ID:
        raise _Corrupt("rotated_by")
    return value


def _parse(blob: bytes) -> _Ring:
    """The keyring in ``blob``, or :class:`_Corrupt`. Invariants: known format/version, a positive generation, unique
    well-formed kids, each kid derived from its material, tz-aware dates with ``retired_at >= created_at``, exactly one
    current key and it holds material; a key without material is retired."""
    doc: Any = None
    try:
        doc = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        doc = None                       # the decoder's error object holds the document: never let it escape
    if not isinstance(doc, dict) or doc.get("format") != KEYRING_FORMAT or doc.get("v") != KEYRING_VERSION:
        raise _Corrupt("format")
    gen = doc.get("generation")
    if type(gen) is not int or gen < 1:
        raise _Corrupt("generation")
    entries = doc.get("keys")
    if type(entries) is not list or not entries:
        raise _Corrupt("keys")
    keys: List[_Key] = []
    seen = set()
    for e in entries:
        if type(e) is not dict:
            raise _Corrupt("key")
        kid = e.get("kid")
        if type(kid) is not str or not _KID_RE.fullmatch(kid) or kid in seen:
            raise _Corrupt("kid")
        seen.add(kid)
        created = _ts(e.get("created_at"))
        retired = None if e.get("retired_at") is None else _ts(e.get("retired_at"))
        if retired is not None and retired < created:
            raise _Corrupt("dates")
        material = None if e.get("key") is None else _material(e.get("key"))
        if material is None and retired is None:
            raise _Corrupt("current key without material")
        if material is not None and not hmac.compare_digest(_kid_for(material), kid):
            raise _Corrupt("kid does not name its key")
        keys.append(_Key(kid, created, retired, material, _who(e.get("rotated_by"))))
    if sum(1 for k in keys if k.retired_at is None) != 1:
        raise _Corrupt("not exactly one current key")
    return _Ring(gen, tuple(keys))


def _parse_or_none(blob: bytes) -> Optional[_Ring]:
    """``_parse`` without an exception: the caller raises from a frame that never held the record."""
    try:
        return _parse(blob)
    except _Corrupt:
        return None
    except Exception:  # noqa: BLE001 — anything unexpected in a record is corruption
        return None


def _dump(ring: _Ring) -> bytes:
    return json.dumps({
        "format": KEYRING_FORMAT, "v": KEYRING_VERSION, "generation": ring.generation,
        "keys": [{"kid": k.kid, "created_at": k.created_at.astimezone(_UTC).isoformat(),
                  "retired_at": None if k.retired_at is None else k.retired_at.astimezone(_UTC).isoformat(),
                  "key": None if k.material is None else base64.b64encode(k.material).decode("ascii"),
                  "rotated_by": k.rotated_by} for k in ring.keys],
    }, sort_keys=True, separators=(",", ":")).encode("ascii")


# ── inputs ────────────────────────────────────────────────────────────────────────────────────────────

def _domain(domain: Any) -> Optional[str]:
    d = _exact_str(domain)
    return d if d is not None and _DOMAIN_RE.fullmatch(d) else None


class _NotJson(Exception):
    pass


def _json_value(v: Any, depth: int) -> Any:
    """A JSON-stable copy of ``v``: exact str keys, lists, str / int / finite float / bool / None. Anything that a JSON
    round trip would change (a tuple, a non-str key, a set, bytes, a subclass's overrides) is refused."""
    if depth > _MAX_DEPTH:
        raise _NotJson("too deep")
    if v is None or v is True or v is False:
        return v
    t = type(v)
    if t is int:
        return v
    if t is float:
        if not math.isfinite(v):
            raise _NotJson("non-finite")
        return v
    if isinstance(v, str):
        return str.__str__(v)
    if t is list:
        return [_json_value(x, depth + 1) for x in list(v)]
    if isinstance(v, Mapping):
        out: Dict[str, Any] = {}
        for k, x in list(v.items()):
            ks = _exact_str(k)
            if ks is None or ks in out:
                raise _NotJson("key")
            out[ks] = _json_value(x, depth + 1)
        return out
    raise _NotJson("type")


def _canonical(payload: Any) -> Optional[Tuple[bytes, bytes]]:
    """(kind, canonical bytes), or None. Kind ``bytes`` for raw bytes (sealed exactly as given), ``json`` for a mapping."""
    if isinstance(payload, (bytes, bytearray, memoryview)):
        try:
            return b"bytes", bytes(memoryview(payload).cast("B"))
        except (TypeError, ValueError):
            return None
    if isinstance(payload, Mapping):
        try:
            tree = _json_value(payload, 0)
            return b"json", json.dumps(tree, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                       allow_nan=False).encode("utf-8")
        except (_NotJson, TypeError, ValueError, RecursionError):
            return None
    return None


def _mac(material: bytes, kid: str, domain: str, kind: bytes, payload: bytes) -> str:
    dkey = hmac.new(material, _LABEL + b"\x00domain\x00" + domain.encode("ascii"), hashlib.sha256).digest()
    msg = b"\x00".join((_LABEL, b"mac", kid.encode("ascii"), domain.encode("ascii"), kind, payload))
    return hmac.new(dkey, msg, hashlib.sha256).hexdigest()


def _utc(t: Any) -> Optional[datetime]:
    """An exact, aware ``datetime`` as UTC; None for anything else (a subclass, a naive datetime, a broken tzinfo)."""
    if type(t) is not datetime:
        return None
    try:
        off = t.utcoffset()
        if type(off) is not timedelta:
            return None
        return (t.replace(tzinfo=None) - off).replace(tzinfo=_UTC)
    except Exception:  # noqa: BLE001 — a tzinfo that raises, or an out-of-range result
        return None


def _lock_timeout(value: Any) -> float:
    if value is None:
        return DEFAULT_LOCK_TIMEOUT
    if type(value) not in (int, float) or not math.isfinite(value) or not (0 < value <= MAX_LOCK_TIMEOUT):
        raise SealingConfigError(Reason.CONFIG_INVALID,
                                 f"lock_timeout must be a number of seconds in (0, {MAX_LOCK_TIMEOUT:g}], or None")
    return float(value)


# ── locks ─────────────────────────────────────────────────────────────────────────────────────────────

_PROCESS_LOCKS: Dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock(location: str) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        return _PROCESS_LOCKS.setdefault(location, threading.Lock())


def _non_atomic_file_store(store: Any) -> bool:
    """The bare ``runtime_contracts`` dev ``FileSecretStore`` (or a subclass that does not declare ``atomic_writes``):
    its ``put`` truncates in place."""
    from runtime_contracts.secrets_local.store import FileSecretStore  # noqa: PLC0415
    return isinstance(store, FileSecretStore) and getattr(type(store), "atomic_writes", False) is not True


def _lock_error(e: BaseException, what: str) -> SealingError:
    """A failure to take (or prepare) a lock file, by cause: only contention is ``lock_unavailable`` (hold and retry);
    a lock that can never be taken (a symlink, no permission, a read-only directory, no file lock on this platform) is
    ``config_invalid``; any other ``OSError`` is ``write_failed``. Persistent problems are never reported as something a
    retry fixes."""
    from .secrets.stores import SecretLockUnavailableError, SecretStoreConfigError, lock_failure  # noqa: PLC0415
    typed = lock_failure(e, what)
    if isinstance(typed, SecretLockUnavailableError):
        return SealingError(Reason.LOCK_UNAVAILABLE, f"{what} is held by another writer")
    if isinstance(typed, SecretStoreConfigError):
        return SealingError(Reason.CONFIG_INVALID, str(typed))
    return SealingError(Reason.WRITE_FAILED, str(typed))


@contextmanager
def _held_file_lock(path: str, timeout: float) -> Iterator[None]:
    from ._platform import locks  # noqa: PLC0415
    failure: Optional[SealingError] = None
    cm: Any = None
    try:
        cm = locks.file_lock(path, timeout=timeout, no_follow=True)
        cm.__enter__()
    except OSError as e:                        # LockTimeout and LockUnavailable are OSErrors too
        failure = _lock_error(e, "the keyring lock file")
    if failure is not None:
        raise failure
    try:
        yield
    finally:
        cm.__exit__(None, None, None)


# ── the port ──────────────────────────────────────────────────────────────────────────────────────────

Payload = Union[bytes, bytearray, memoryview, Mapping[str, Any]]

#: internal: the store holds a deleted keyring (reported as keyring_missing; never re-created)
_DELETED_REASON = "keyring_missing/deleted"
_DELETED_MESSAGE = ("the store holds a DELETED sealing keyring (soft-deleted or destroyed); it is never re-created "
                    "automatically: restore it (Vault KV v2: `vault kv undelete -versions=<current> <path>`, or roll back "
                    "to an earlier version) or, only if it is gone for good, remove its metadata and initialise again")


class SealKeyring:
    """Seal and verify payloads with platform-held keys. See the module docstring for the guarantees.

    ``storage`` is a :class:`KeyringStorage` (normally :class:`SecretStoreKeyringStorage`, which supplies the conditional
    write); ``clock`` returns the platform time as an aware datetime; ``accept_window`` must be at least
    :data:`MIN_ACCEPT_WINDOW`; ``principal_verifier`` has ``verify(principal) -> bool`` (default: the process's
    authentication-layer issuer); ``lock_path`` optionally names a lock file that serialises this keyring's writers across
    processes on one host (it only spares losers a conflict: correctness comes from the conditional write)."""

    def __init__(self, storage: KeyringStorage, *, clock: Callable[[], datetime],
                 accept_window: timedelta = DEFAULT_ACCEPT_WINDOW, principal_verifier: Any = None,
                 lock_path: Optional[str] = None, lock_timeout: Optional[float] = DEFAULT_LOCK_TIMEOUT) -> None:
        if type(accept_window) is not timedelta or accept_window < MIN_ACCEPT_WINDOW:
            raise SealingConfigError(Reason.CONFIG_INVALID,
                                     f"accept_window must be at least {MIN_ACCEPT_WINDOW} (the {DECISION_VALIDITY.days}-day "
                                     f"decision validity plus a {MIN_MARGIN} margin)")
        if not callable(clock):
            raise SealingConfigError(Reason.CONFIG_INVALID, "the keyring needs the platform clock")
        self._storage = storage
        self._clock = clock
        self.accept_window = accept_window
        self._verifier = principal_verifier
        self._lock_path = _abs_path(lock_path, "lock_path")
        self._lock_timeout = _lock_timeout(lock_timeout)

    @classmethod
    def from_secret_store(cls, store: Any, *, clock: Callable[[], datetime], namespace: str = DEFAULT_NAMESPACE,
                          path: str = DEFAULT_PATH, allow_development_store: bool = False, single_process: bool = False,
                          write_lock_path: Optional[str] = None, **kw: Any) -> "SealKeyring":
        """The production constructor. Writes are conditional and safe across processes natively on the encrypted-file
        and Vault/OpenBao KV v2 stores (the production-supported stores). Any other store (the OS keyring, KeePassXC, the
        dev file stores) is refused unless ``write_lock_path`` names an absolute lock file that EVERY writer of this
        keyring on this host uses (that is the assumption the host lock rests on: one host, one shared path, a local
        filesystem with working ``flock``), or ``single_process=True`` acknowledges that only this process ever writes
        the keyring (a process lock only). Nothing is created on disk here."""
        native = callable(getattr(store, "read_versioned", None)) and callable(getattr(store, "put_if", None))
        if not native and write_lock_path is None and single_process is not True:
            raise SealingConfigError(Reason.CONFIG_INVALID, "this secret store has no native conditional write: pass "
                                     "write_lock_path (an absolute path every writer on this host shares) or "
                                     "single_process=True")
        storage = SecretStoreKeyringStorage(store, namespace=namespace, path=path,
                                            allow_development_store=allow_development_store,
                                            write_lock_path=write_lock_path, single_process=single_process,
                                            lock_timeout=kw.get("lock_timeout", DEFAULT_LOCK_TIMEOUT))
        return cls(storage, clock=clock, **kw)

    def __repr__(self) -> str:
        return f"SealKeyring(storage={getattr(self._storage, 'location', '?')!r}, accept_window={self.accept_window})"

    # ── reading ───────────────────────────────────────────────────────────────────────────────────────

    def _fetch(self) -> Tuple[Optional[_Ring], str]:
        """(ring, "") or (None, reason). The raw record lives only in this frame, which has returned before any caller
        raises, so no frame on an error path holds it. A deleted keyring is the internal reason ``_DELETED_REASON``,
        reported as ``keyring_missing`` with its own message, so that initialise never re-creates it."""
        reason = ""
        blob: Optional[bytes] = None
        try:
            blob = self._storage.load()
        except KeyringDeleted:
            reason = _DELETED_REASON
        except KeyringMisconfigured:
            reason = Reason.CONFIG_INVALID
        except Exception:  # noqa: BLE001 — any other storage failure is "unreadable", never echoed
            reason = Reason.KEYRING_UNREADABLE
        if reason:
            return None, reason
        if blob is None:
            return None, Reason.KEYRING_MISSING
        ring = _parse_or_none(blob)
        blob = None
        return (ring, "") if ring is not None else (None, Reason.KEYRING_CORRUPT)

    @staticmethod
    def _refusal(reason: str) -> SealingError:
        if reason == _DELETED_REASON:
            return SealingError(Reason.KEYRING_MISSING, _DELETED_MESSAGE)
        return SealingError(reason, {
            Reason.KEYRING_MISSING: "no sealing keyring is stored; refusing (initialise(create_if_missing=True) at the "
                                    "install / first-run step creates one)",
            Reason.KEYRING_UNREADABLE: "the sealing keyring could not be read; refusing",
            Reason.CONFIG_INVALID: "the secret store is not set up for the keyring (its root does not exist, the "
                                   "Vault mount is not KV v2, or a lock file can never be taken: a symlink, no "
                                   "permission, a read-only directory); refusing",
        }.get(reason, "the stored sealing keyring is not valid; refusing"))

    def _load(self) -> _Ring:
        ring, reason = self._fetch()
        if ring is None:
            raise self._refusal(reason)
        return ring

    def _now(self) -> datetime:
        failed = False
        raw: Any = None
        try:
            raw = self._clock()
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            raise SealingError(Reason.CLOCK_UNAVAILABLE, "the platform clock failed")
        now = _utc(raw)
        if now is None:
            raise SealingError(Reason.INVALID_TIME, "the platform clock must return an aware datetime")
        return now

    def _until(self, k: _Key) -> datetime:
        """``retired_at + accept_window``; :class:`SealingError` (config_invalid) when that cannot be represented."""
        assert k.retired_at is not None
        overflow = False
        try:
            return k.retired_at + self.accept_window
        except OverflowError:
            overflow = True
        if overflow:
            raise SealingError(Reason.CONFIG_INVALID, "accept_window is too large to represent")
        raise AssertionError  # pragma: no cover

    def _info(self, k: _Key) -> KeyInfo:
        until: Optional[datetime] = None
        if k.retired_at is not None:
            try:
                until = self._until(k)
            except SealingError:
                until = datetime.max.replace(tzinfo=_UTC)
        return KeyInfo(k.kid, k.created_at, k.retired_at, until, k.material is not None, k.rotated_by)

    def _status(self, ring: _Ring) -> KeyringStatus:
        return KeyringStatus(ring.current.kid, ring.generation, self.accept_window,
                             tuple(self._info(k) for k in ring.keys))

    def _guard(self, fn: Callable[[], Any]) -> Any:
        """Run ``fn``. Every failure is raised as a FRESH :class:`SealingError` (same class, reason and message; anything
        that is not a SealingError becomes ``internal_error``) from this frame, outside the handler: the exception a
        caller sees has no cause or context, and its traceback holds only this frame and the public method's, never the
        inner frames that held a loaded keyring."""
        failure: Optional[Tuple[type, str, str]] = None
        try:
            return fn()
        except SealingError as e:
            failure = (type(e), e.reason, e.detail)
        except Exception:  # noqa: BLE001
            failure = (SealingError, Reason.INTERNAL_ERROR, "the sealing operation failed")
        cls, reason, detail = failure
        failure = None
        raise cls(reason, detail)

    def status(self) -> KeyringStatus:
        """The keyring's public facts (no key material). Raises :class:`SealingError` if it cannot be read."""
        return self._guard(lambda: self._status(self._load()))

    # ── sealing ───────────────────────────────────────────────────────────────────────────────────────

    def seal(self, domain: str, payload: Payload) -> Seal:
        """Seal ``payload`` (raw bytes, or a JSON-stable mapping, canonicalised) for ``domain`` with the current key."""
        return self._guard(lambda: self._seal(domain, payload))

    def _seal(self, domain: Any, payload: Any) -> Seal:
        d = _domain(domain)
        if d is None:
            raise SealingError(Reason.INVALID_DOMAIN, "the domain must match [a-z0-9][a-z0-9._:/-]{0,127}")
        body = _canonical(payload)
        if body is None:
            raise SealingError(Reason.INVALID_PAYLOAD, "the payload must be bytes or a JSON-stable mapping "
                                                       "(str keys, lists, str/int/finite float/bool/None)")
        cur = self._load().current                 # the keyring first, then the clock: a rotation that lands in
        now = self._now()                          # between cannot make now earlier than the current key
        if cur.material is None:           # excluded by _parse; checked again so no build flag can drop it
            raise SealingError(Reason.KEYRING_CORRUPT, "the current key holds no material; refusing")
        if now < cur.created_at:
            raise SealingError(Reason.INVALID_TIME, "the platform clock is earlier than the current key's creation")
        return Seal(cur.kid, _mac(cur.material, cur.kid, d, body[0], body[1]))

    def verify(self, domain: str, payload: Payload, seal: Any, at: datetime) -> Verdict:
        """Is ``seal`` a seal of ``payload`` for ``domain``, by a key accepted at time ``at`` (and at the platform clock's
        now)? Never raises."""
        try:
            return self._verify(domain, payload, seal, at)
        except Exception:  # noqa: BLE001 — fail closed
            return Verdict(False, Reason.INTERNAL_ERROR)

    def _verify(self, domain: Any, payload: Any, seal: Any, at: Any) -> Verdict:
        d = _domain(domain)
        if d is None:
            return Verdict(False, Reason.INVALID_DOMAIN)
        body = _canonical(payload)
        if body is None:
            return Verdict(False, Reason.INVALID_PAYLOAD)
        s = Seal.parse(seal)
        if s is None:
            return Verdict(False, Reason.MALFORMED_SEAL)
        when = _utc(at)
        if when is None:
            return Verdict(False, Reason.INVALID_TIME, s.kid)
        try:
            now = self._now()
        except SealingError as e:
            return Verdict(False, e.reason, s.kid)
        ring, reason = self._fetch()
        if ring is None:
            return Verdict(False, Reason.KEYRING_MISSING if reason == _DELETED_REASON else reason, s.kid)
        key = ring.get(s.kid)
        if key is None:
            return Verdict(False, Reason.UNKNOWN_KID, s.kid)
        if when < key.created_at:
            return Verdict(False, Reason.KEY_NOT_YET_VALID, s.kid)
        if key.retired_at is not None:
            try:
                until = self._until(key)
            except SealingError as e:
                return Verdict(False, e.reason, s.kid)
            if when > until or now > until:
                return Verdict(False, Reason.KEY_EXPIRED, s.kid)
        if key.material is None:
            return Verdict(False, Reason.KEY_EXPIRED, s.kid)
        if not hmac.compare_digest(_mac(key.material, key.kid, d, body[0], body[1]).encode("ascii"),
                                   s.mac.encode("ascii")):
            return Verdict(False, Reason.MAC_MISMATCH, s.kid)
        return Verdict(True, Reason.OK, s.kid)

    # ── writing ───────────────────────────────────────────────────────────────────────────────────────

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        lock = _process_lock(getattr(self._storage, "location", "") or f"id:{id(self._storage)}")
        if not lock.acquire(timeout=self._lock_timeout):
            raise SealingError(Reason.LOCK_UNAVAILABLE, "another writer holds the keyring lock")
        try:
            if self._lock_path is None:
                yield
            else:
                with _held_file_lock(self._lock_path, self._lock_timeout):
                    yield
        finally:
            lock.release()

    def _new_key(self, now: datetime, taken: set, rotated_by: str) -> _Key:
        while True:
            material = os.urandom(_KEY_BYTES)
            kid = _kid_for(material)
            if kid not in taken:
                return _Key(kid, now, None, material, rotated_by)

    def _save(self, ring: _Ring) -> _Ring:
        """Validate, conditionally write, re-read. Returns the ring as stored (read back).

        Raises ``rotation_conflict`` when another writer got there first (nothing was written), ``lock_unavailable`` when
        another holder kept the write lock for the whole timeout (contention only), ``keyring_missing`` when the store
        holds a deleted keyring, ``config_invalid`` when the store is not set up for it (including a lock file that can
        never be taken, or a directory the write cannot create a file in), and ``write_failed`` when the record would not
        read back or the store failed (including any other error opening the lock file).

        After a successful write the record is read back and the outcome is decided by what it holds: if the new key is
        in it (current, or already retired by a rotation that followed), the write happened and the stored status is
        returned, even when another writer has since moved the keyring on; if it is not, ``rotation_conflict``."""
        outcome = ""
        if _parse_or_none(_dump(ring)) is None:
            outcome = Reason.WRITE_FAILED            # never persist what the reader would reject
        else:
            try:
                self._storage.save(_dump(ring))
            except KeyringConflict:
                outcome = Reason.ROTATION_CONFLICT
            except KeyringDeleted:
                outcome = _DELETED_REASON
            except KeyringMisconfigured:
                outcome = Reason.CONFIG_INVALID
            except SealingError as e:
                outcome = e.reason
            except Exception:  # noqa: BLE001 — never echoed
                outcome = Reason.WRITE_FAILED
        new_kid = ring.current.kid
        ring = None                                  # the frame keeps no key objects past the write
        if outcome:
            if outcome in (_DELETED_REASON, Reason.CONFIG_INVALID):
                raise self._refusal(outcome)
            raise SealingError(outcome, {
                Reason.ROTATION_CONFLICT: "another writer changed the keyring first; nothing was written",
                Reason.LOCK_UNAVAILABLE: "the keyring write lock could not be taken; nothing was written",
            }.get(outcome, "the sealing keyring could not be written"))
        stored = self._load()
        if stored.get(new_kid) is None:
            raise SealingError(Reason.ROTATION_CONFLICT, "the keyring read back does not hold the key just written")
        return stored

    def initialise(self, *, create_if_missing: bool = False) -> KeyringStatus:
        """Read the keyring, or create it. On a valid keyring: its status (idempotent, nothing is written). On a store
        that reports (typed) that it holds no keyring: ``keyring_missing``, unless ``create_if_missing=True`` (the
        install / first-run step), which creates it with one current key by a create-only write; if another writer
        created one first, this adopts it. Never replaces an unreadable, corrupt or deleted keyring, never creates one on
        a store whose root does not exist, and never creates one on a store without a reliable absence signal."""
        return self._guard(lambda: self._initialise(create_if_missing))

    def _initialise(self, create_if_missing: Any) -> KeyringStatus:
        if type(create_if_missing) is not bool:
            raise SealingError(Reason.CONFIG_INVALID, "create_if_missing must be a bool")
        with self._exclusive():
            ring, reason = self._fetch()
            if ring is not None:
                return self._status(ring)
            if reason != Reason.KEYRING_MISSING or not create_if_missing:
                raise self._refusal(reason)
            if getattr(self._storage, "reliable_absence", True) is False:
                raise SealingError(Reason.CONFIG_INVALID, "this secret store cannot tell an absent keyring from an "
                                                          "unreadable one, so the keyring is never created through it")
            first = _Ring(1, (self._new_key(self._now(), set(), "kernel-bootstrap"),))
            adopt = False
            try:
                stored = self._save(first)
            except SealingError as e:
                if e.reason != Reason.ROTATION_CONFLICT:
                    raise
                adopt = True
            first = None
            if adopt:
                stored = self._load()                       # lost the race to create: adopt the winner's keyring
            return self._status(stored)

    def _authorise(self, principal: Any) -> str:
        """The rotating principal's id, or ``not_authorised``. The principal is copied once, field by field, into a fresh
        object of the exact class; the proof is checked on the copy and every decision is made from the copy."""
        from .mission.principal import AuthenticatedPrincipal  # noqa: PLC0415
        verifier = self._verifier
        if verifier is None:
            from .mission.principal import default_issuer  # noqa: PLC0415
            verifier = default_issuer()
        snap = None
        if type(principal) is AuthenticatedPrincipal:
            try:
                fields = (principal.id, principal.kind, principal.roles, principal.tenant, principal.method,
                          principal.issuer, principal.issued_at, principal.proof)
                pid, kind, tenant, method, issuer, proof = (_exact_str(v) for v in (fields[0], fields[1], fields[3],
                                                                                    fields[4], fields[5], fields[7]))
                roles = tuple(_exact_str(r) for r in tuple(fields[2]))
                issued_at = fields[6]
                if all(v is not None for v in (pid, kind, tenant, method, issuer, proof) + roles) \
                        and type(issued_at) in (int, float):
                    snap = AuthenticatedPrincipal(id=pid, kind=kind, roles=roles, tenant=tenant, method=method,
                                                  issuer=issuer, issued_at=issued_at, proof=proof)
            except Exception:  # noqa: BLE001
                snap = None
        ok = False
        if snap is not None:
            try:
                ok = verifier.verify(snap) is True
            except Exception:  # noqa: BLE001
                ok = False
        if not (ok and snap is not None and snap.kind == "user" and 0 < len(snap.id) <= _MAX_ID
                and snap.tenant == PLATFORM_TENANT and snap.method in ROTATE_METHODS
                and "requester" not in snap.roles and any(r in ROTATE_ROLES for r in snap.roles)):
            raise SealingError(Reason.NOT_AUTHORISED,
                               "rotating the sealing keyring needs an authenticated platform admin or operator principal")
        return snap.id

    def rotate(self, *, principal: Any, expected_kid: str) -> KeyringStatus:
        """Operator rotation: retire the current key (which must be ``expected_kid``) at the platform clock's now, make a
        new current key, and erase the material of retired keys whose window has passed. Returns the status as stored."""
        return self._guard(lambda: self._rotate(principal, expected_kid))

    def _rotate(self, principal: Any, expected_kid: Any) -> KeyringStatus:
        who = self._authorise(principal)
        expected = _exact_str(expected_kid)
        if expected is None or not _KID_RE.fullmatch(expected):
            raise SealingError(Reason.ROTATION_CONFLICT, "expected_kid is not a key id")
        with self._exclusive():
            ring = self._load()
            cur = ring.current
            if not hmac.compare_digest(cur.kid.encode("ascii"), expected.encode("ascii")):
                raise SealingError(Reason.ROTATION_CONFLICT, "the current key is not the one named for rotation")
            now = self._now()
            if now < max(k.retired_at or k.created_at for k in ring.keys):
                raise SealingError(Reason.INVALID_TIME, "the platform clock is earlier than the keyring's last change")
            kept: List[_Key] = []
            for k in ring.keys:
                if k.retired_at is None:
                    k = replace(k, retired_at=now)
                elif k.material is not None and now > self._until(k):
                    k = replace(k, material=None)
                kept.append(k)
            new = self._new_key(now, {k.kid for k in ring.keys}, who)
            return self._status(self._save(_Ring(ring.generation + 1, tuple(kept) + (new,))))


__all__ = [
    "DECISION_VALIDITY", "MIN_MARGIN", "MIN_ACCEPT_WINDOW", "DEFAULT_ACCEPT_WINDOW", "ROTATE_ROLES", "ROTATE_METHODS",
    "PLATFORM_TENANT", "Reason", "VERIFY_REFUSALS", "SealingError", "SealingConfigError", "Seal", "Verdict", "KeyInfo",
    "KeyringStatus", "KeyringStorage", "KeyringUnreadable", "KeyringConflict", "KeyringDeleted", "KeyringMisconfigured",
    "SecretStoreKeyringStorage", "SealKeyring",
]
