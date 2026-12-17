"""Platform-held, rotating sealing keys: the ``SealKeyring`` port.

A sealed object (a decision record, an action plan, a deal-closing record) carries a MAC that only the platform can
produce or check. Callers never hold key material: they call :meth:`SealKeyring.seal` and get back a
:class:`Seal` (``kid`` + ``mac``), and later call :meth:`SealKeyring.verify` with the payload, the seal and the
verification time, and get back a :class:`Verdict` (``ok`` or a refusal with a reason code).

What the port guarantees:

* **Domain separation.** Every seal names a domain (one per sealed-object family, e.g. ``retail.decision-record``).
  The MAC key is derived per domain from the keyring key, and the domain is also bound into the MAC input, so a
  seal made for one domain never verifies in another.
* **Platform-held, persistent keys.** The keyring (each key's ``kid``, ``created_at``, ``retired_at`` and its
  random 32-byte material) is one record kept in the kernel's secret store (any ``runtime_contracts`` SecretStore:
  the encrypted-file, keyring or Vault/OpenBao backends in :mod:`agentic_os.secrets`). It is re-read on every call,
  so a seal made before a restart verifies after it, and a rotation made by another process is seen at once.
* **Rotation with a retirement window.** :meth:`SealKeyring.rotate` retires the current key (``retired_at`` = the
  platform clock) and makes a new current key. A retired key keeps verifying while
  ``at <= retired_at + accept_window``; the window is at least :data:`MIN_ACCEPT_WINDOW` (the 30-day decision
  validity plus a margin) and a configuration below it is refused. Every retired key is kept until its own window
  has passed, so any number of rotations inside 30 days never drops a key that still has a seal in its window.
  Past the window the key material is erased and only its id and dates remain.
* **Fail closed.** A missing, unreadable or corrupt keyring, an unknown ``kid``, an expired key, a malformed seal or
  a MAC mismatch is a refusal with a distinct reason code (:class:`Reason`); ``verify`` never raises and never
  returns ok on an error. ``seal`` raises :class:`SealingError` rather than seal with anything but the current key.
  The keyring is never created implicitly: only :meth:`SealKeyring.initialise` creates one, and only when the store
  reports it absent.
* **No key material outside the kernel.** No exception message, ``repr``, status or log line carries key bytes;
  MACs are compared in constant time.
* **No hidden clock.** Rotation and initialisation read the injected platform ``clock``; ``verify`` takes the
  verification time ``at`` from the caller.

Rotation is an operator action: it takes an :class:`~agentic_os.mission.principal.AuthenticatedPrincipal` that the
injected verifier (default: the process's authentication-layer issuer) accepts, of kind ``user``, with role
``admin`` or ``operator`` and never ``requester``, plus the ``kid`` the operator means to retire (a compare-and-swap:
a rotation that lost a race is refused, so there are never two current keys). Rotation is serialised inside the
process and, with ``lock_path``, across processes by an exclusive file lock.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Protocol, Tuple, Union

#: how long an approved decision stays valid; a retired key must keep verifying at least this long
DECISION_VALIDITY = timedelta(days=30)
#: the smallest margin past the decision validity that a retired key keeps verifying
MIN_MARGIN = timedelta(days=1)
#: the smallest accepted ``accept_window``; a configuration below it is refused
MIN_ACCEPT_WINDOW = DECISION_VALIDITY + MIN_MARGIN
#: the default ``accept_window``: the decision validity plus a week
DEFAULT_ACCEPT_WINDOW = DECISION_VALIDITY + timedelta(days=7)

KEYRING_FORMAT = "agentic-os.sealing.keyring"
KEYRING_VERSION = 1
DEFAULT_NAMESPACE = "agentic-os-sealing"
DEFAULT_PATH = "keyring"
#: principal roles that may rotate the keyring
ROTATE_ROLES = frozenset({"admin", "operator"})

_KEY_BYTES = 32
_LABEL = b"agentic-os/seal/v1"
_KID_RE = re.compile(r"^[0-9a-f]{16}$")
_MAC_RE = re.compile(r"^[0-9a-f]{64}$")
_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,127}$")


class Reason:
    """Reason codes. ``verify`` returns one of the verification codes; ``SealingError.reason`` is one of these too."""

    OK = "ok"
    # the keyring itself
    KEYRING_MISSING = "keyring_missing"          # the store holds no keyring
    KEYRING_UNREADABLE = "keyring_unreadable"    # the store could not be read (access, decryption, transport)
    KEYRING_CORRUPT = "keyring_corrupt"          # the record was read but is not a valid keyring
    # the seal
    UNKNOWN_KID = "unknown_kid"                  # the seal names a key this keyring never held
    KEY_EXPIRED = "key_expired"                  # the key was retired more than accept_window before ``at``
    MAC_MISMATCH = "mac_mismatch"                # the MAC does not match this domain + payload under that key
    MALFORMED_SEAL = "malformed_seal"            # the seal is not {kid: 16 hex, mac: 64 hex}
    # the request
    INVALID_DOMAIN = "invalid_domain"
    INVALID_PAYLOAD = "invalid_payload"
    INVALID_TIME = "invalid_time"                # ``at`` / the clock is not a timezone-aware datetime, or went backwards
    INTERNAL_ERROR = "internal_error"
    # rotation / initialisation
    NOT_AUTHORISED = "not_authorised"
    ROTATION_CONFLICT = "rotation_conflict"
    LOCK_UNAVAILABLE = "lock_unavailable"
    WRITE_FAILED = "write_failed"
    CONFIG_INVALID = "config_invalid"


VERIFY_REFUSALS = frozenset({
    Reason.KEYRING_MISSING, Reason.KEYRING_UNREADABLE, Reason.KEYRING_CORRUPT, Reason.UNKNOWN_KID,
    Reason.KEY_EXPIRED, Reason.MAC_MISMATCH, Reason.MALFORMED_SEAL, Reason.INVALID_DOMAIN, Reason.INVALID_PAYLOAD,
    Reason.INVALID_TIME, Reason.INTERNAL_ERROR,
})


class SealingError(Exception):
    """A sealing operation was refused. ``reason`` is a :class:`Reason` code; the message never carries key material."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason


class SealingConfigError(SealingError, ValueError):
    """The keyring was configured below the minimum (e.g. ``accept_window`` < :data:`MIN_ACCEPT_WINDOW`)."""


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
        if not (isinstance(kid, str) and isinstance(mac, str) and _KID_RE.match(kid) and _MAC_RE.match(mac)):
            return None
        return cls(kid, mac)


@dataclass(frozen=True)
class Verdict:
    """The answer of :meth:`SealKeyring.verify`. Truthy only when ``ok``."""

    ok: bool
    reason: str
    kid: Optional[str] = None

    def __bool__(self) -> bool:
        return self.ok


@dataclass(frozen=True)
class KeyInfo:
    """A key's public facts. ``accepted_until`` is ``None`` for the current key; ``material_held`` is ``False`` once a
    retired key's window has passed and its material was erased."""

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


class KeyringStorage(Protocol):
    """Where the keyring record lives. ``load`` returns the stored bytes, ``None`` when the store holds no record,
    and raises :class:`KeyringUnreadable` on any other failure; ``save`` replaces the record atomically or raises."""

    location: str

    def load(self) -> Optional[bytes]: ...

    def save(self, blob: bytes) -> None: ...


class SecretStoreKeyringStorage:
    """The keyring record in a ``runtime_contracts`` SecretStore (``put`` / ``_read``), as one ASCII JSON value at
    ``namespace``/``path``. The kernel reads the store directly (it is the platform side of the boundary); nothing
    read here is returned to a caller.

    A store that is not production grade (the dev ``env`` store keeps nothing across a restart) is refused unless
    ``allow_development_store`` is set."""

    def __init__(self, store: Any, *, namespace: str = DEFAULT_NAMESPACE, path: str = DEFAULT_PATH,
                 allow_development_store: bool = False) -> None:
        if not namespace or not path:
            raise SealingConfigError(Reason.CONFIG_INVALID, "the keyring needs a namespace and a path")
        if not getattr(store, "is_production_grade", False) and not allow_development_store:
            raise SealingConfigError(Reason.CONFIG_INVALID, "the sealing keyring needs a production-grade secret store "
                                     "(encrypted-file, keyring, keepassxc or vault)")
        self._store = store
        self._namespace = namespace
        self._path = path
        self.location = f"{getattr(store, 'provider', type(store).__name__)}:{namespace}/{path}"

    def __repr__(self) -> str:
        return f"SecretStoreKeyringStorage({self.location!r})"

    def _ref(self) -> Any:
        from runtime_contracts.protocol.secrets import SecretRef  # noqa: PLC0415
        return SecretRef(provider=getattr(self._store, "provider", ""), namespace=self._namespace, path=self._path)

    def load(self) -> Optional[bytes]:
        missing = False
        failure = ""
        try:
            raw = self._store._read(self._ref())  # noqa: SLF001 — the platform side of the broker boundary
        except Exception as e:  # noqa: BLE001 — classified below, never echoed
            missing = "not found" in str(e).lower()
            failure = type(e).__name__
            raw = None
        if missing:
            return None
        if failure:
            raise KeyringUnreadable(f"the secret store could not read the keyring ({failure})")
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if not isinstance(raw, (bytes, bytearray)):
            raise KeyringUnreadable("the secret store returned no bytes for the keyring")
        return bytes(raw)

    def save(self, blob: bytes) -> None:
        self._store.put(namespace=self._namespace, path=self._path, value=blob,
                        classifications=("credential", "sealing-keyring"))


# ── the keyring record ────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Key:
    kid: str
    created_at: datetime
    retired_at: Optional[datetime]
    material: Optional[bytes] = field(default=None, repr=False, compare=False)
    rotated_by: Optional[str] = None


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
    if not isinstance(value, str):
        raise _Corrupt("timestamp")
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        t = None
    if t is None or t.tzinfo is None or t.utcoffset() is None:
        raise _Corrupt("timestamp")
    return t


def _material(value: Any) -> bytes:
    if not isinstance(value, str):
        raise _Corrupt("material")
    try:
        raw = base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raw = b""
    if len(raw) != _KEY_BYTES:
        raise _Corrupt("material")
    return raw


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
    if not isinstance(gen, int) or isinstance(gen, bool) or gen < 1:
        raise _Corrupt("generation")
    entries = doc.get("keys")
    if not isinstance(entries, list) or not entries:
        raise _Corrupt("keys")
    keys: List[_Key] = []
    seen = set()
    for e in entries:
        if not isinstance(e, dict):
            raise _Corrupt("key")
        kid = e.get("kid")
        if not isinstance(kid, str) or not _KID_RE.match(kid) or kid in seen:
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
        by = e.get("rotated_by")
        if by is not None and not isinstance(by, str):
            raise _Corrupt("rotated_by")
        keys.append(_Key(kid, created, retired, material, by))
    if sum(1 for k in keys if k.retired_at is None) != 1:
        raise _Corrupt("not exactly one current key")
    return _Ring(gen, tuple(keys))


def _dump(ring: _Ring) -> bytes:
    return json.dumps({
        "format": KEYRING_FORMAT, "v": KEYRING_VERSION, "generation": ring.generation,
        "keys": [{"kid": k.kid, "created_at": k.created_at.isoformat(),
                  "retired_at": None if k.retired_at is None else k.retired_at.isoformat(),
                  "key": None if k.material is None else base64.b64encode(k.material).decode("ascii"),
                  "rotated_by": k.rotated_by} for k in ring.keys],
    }, sort_keys=True, separators=(",", ":")).encode("ascii")


# ── MAC ───────────────────────────────────────────────────────────────────────────────────────────────

def _domain_ok(domain: Any) -> bool:
    return isinstance(domain, str) and bool(_DOMAIN_RE.match(domain))


def _canonical(payload: Any) -> Optional[bytes]:
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return bytes(payload)
    if isinstance(payload, Mapping):
        try:
            return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                              allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            return None
    return None


def _mac(material: bytes, kid: str, domain: str, payload: bytes) -> str:
    dkey = hmac.new(material, _LABEL + b"\x00domain\x00" + domain.encode("ascii"), hashlib.sha256).digest()
    msg = b"\x00".join((_LABEL, b"mac", kid.encode("ascii"), domain.encode("ascii"), payload))
    return hmac.new(dkey, msg, hashlib.sha256).hexdigest()


def _aware(t: Any) -> bool:
    return isinstance(t, datetime) and t.tzinfo is not None and t.utcoffset() is not None


# ── the port ──────────────────────────────────────────────────────────────────────────────────────────

_PROCESS_LOCKS: Dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock(location: str) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        return _PROCESS_LOCKS.setdefault(location, threading.Lock())


Payload = Union[bytes, bytearray, memoryview, Mapping[str, Any]]


class SealKeyring:
    """Seal and verify payloads with platform-held keys. See the module docstring for the guarantees.

    ``storage`` is a :class:`KeyringStorage` (normally :class:`SecretStoreKeyringStorage`); ``clock`` returns the
    platform time as a timezone-aware datetime; ``accept_window`` must be at least :data:`MIN_ACCEPT_WINDOW`;
    ``principal_verifier`` has ``verify(principal) -> bool`` (default: the process's authentication-layer issuer);
    ``lock_path`` names a lock file that serialises rotation across processes sharing the keyring."""

    def __init__(self, storage: KeyringStorage, *, clock: Callable[[], datetime],
                 accept_window: timedelta = DEFAULT_ACCEPT_WINDOW, principal_verifier: Any = None,
                 lock_path: Optional[str] = None, lock_timeout: float = 30.0) -> None:
        if not isinstance(accept_window, timedelta) or accept_window < MIN_ACCEPT_WINDOW:
            raise SealingConfigError(Reason.CONFIG_INVALID,
                                     f"accept_window must be at least {MIN_ACCEPT_WINDOW} (the {DECISION_VALIDITY.days}-day "
                                     f"decision validity plus a {MIN_MARGIN} margin)")
        if not callable(clock):
            raise SealingConfigError(Reason.CONFIG_INVALID, "the keyring needs the platform clock")
        self._storage = storage
        self._clock = clock
        self.accept_window = accept_window
        self._verifier = principal_verifier
        self._lock_path = lock_path
        self._lock_timeout = lock_timeout

    @classmethod
    def from_secret_store(cls, store: Any, *, clock: Callable[[], datetime], namespace: str = DEFAULT_NAMESPACE,
                          path: str = DEFAULT_PATH, allow_development_store: bool = False, **kw: Any) -> "SealKeyring":
        storage = SecretStoreKeyringStorage(store, namespace=namespace, path=path,
                                            allow_development_store=allow_development_store)
        return cls(storage, clock=clock, **kw)

    def __repr__(self) -> str:
        return f"SealKeyring(storage={getattr(self._storage, 'location', '?')!r}, accept_window={self.accept_window})"

    # ── reading ───────────────────────────────────────────────────────────────────────────────────────

    def _load(self) -> _Ring:
        reason = ""
        blob: Optional[bytes] = None
        try:
            blob = self._storage.load()
        except KeyringUnreadable:
            reason = Reason.KEYRING_UNREADABLE
        except Exception:  # noqa: BLE001 — any storage failure is "unreadable", never echoed
            reason = Reason.KEYRING_UNREADABLE
        if reason:
            raise SealingError(reason, "the sealing keyring could not be read; refusing")
        if blob is None:
            raise SealingError(Reason.KEYRING_MISSING, "no sealing keyring is stored; refusing")
        ring: Optional[_Ring] = None
        try:
            ring = _parse(blob)
        except _Corrupt:
            ring = None
        if ring is None:
            raise SealingError(Reason.KEYRING_CORRUPT, "the stored sealing keyring is not valid; refusing")
        return ring

    def _now(self) -> datetime:
        now = self._clock()
        if not _aware(now):
            raise SealingError(Reason.INVALID_TIME, "the platform clock must return a timezone-aware datetime")
        return now

    def _info(self, k: _Key) -> KeyInfo:
        until = None if k.retired_at is None else k.retired_at + self.accept_window
        return KeyInfo(k.kid, k.created_at, k.retired_at, until, k.material is not None, k.rotated_by)

    def _status(self, ring: _Ring) -> KeyringStatus:
        return KeyringStatus(ring.current.kid, ring.generation, self.accept_window,
                             tuple(self._info(k) for k in ring.keys))

    def status(self) -> KeyringStatus:
        """The keyring's public facts (no key material). Raises :class:`SealingError` if it cannot be read."""
        return self._status(self._load())

    # ── sealing ───────────────────────────────────────────────────────────────────────────────────────

    def seal(self, domain: str, payload: Payload) -> Seal:
        """Seal ``payload`` (bytes, or a JSON-able mapping, canonicalised) for ``domain`` with the current key."""
        if not _domain_ok(domain):
            raise SealingError(Reason.INVALID_DOMAIN, "the domain must match [a-z0-9][a-z0-9._:/-]{0,127}")
        body = _canonical(payload)
        if body is None:
            raise SealingError(Reason.INVALID_PAYLOAD, "the payload must be bytes or a JSON-serialisable mapping")
        cur = self._load().current
        if cur.material is None:           # excluded by _parse; checked again so no build flag can drop it
            raise SealingError(Reason.KEYRING_CORRUPT, "the current key holds no material; refusing")
        return Seal(cur.kid, _mac(cur.material, cur.kid, domain, body))

    def verify(self, domain: str, payload: Payload, seal: Any, at: datetime) -> Verdict:
        """Is ``seal`` a seal of ``payload`` for ``domain``, by a key accepted at time ``at``? Never raises."""
        try:
            return self._verify(domain, payload, seal, at)
        except Exception:  # noqa: BLE001 — fail closed
            return Verdict(False, Reason.INTERNAL_ERROR)

    def _verify(self, domain: str, payload: Payload, seal: Any, at: datetime) -> Verdict:
        if not _domain_ok(domain):
            return Verdict(False, Reason.INVALID_DOMAIN)
        body = _canonical(payload)
        if body is None:
            return Verdict(False, Reason.INVALID_PAYLOAD)
        s = Seal.parse(seal)
        if s is None:
            return Verdict(False, Reason.MALFORMED_SEAL)
        if not _aware(at):
            return Verdict(False, Reason.INVALID_TIME, s.kid)
        try:
            ring = self._load()
        except SealingError as e:
            return Verdict(False, e.reason, s.kid)
        key = ring.get(s.kid)
        if key is None:
            return Verdict(False, Reason.UNKNOWN_KID, s.kid)
        if key.retired_at is not None and at > key.retired_at + self.accept_window:
            return Verdict(False, Reason.KEY_EXPIRED, s.kid)
        if key.material is None:
            return Verdict(False, Reason.KEY_EXPIRED, s.kid)
        if not hmac.compare_digest(_mac(key.material, key.kid, domain, body), s.mac):
            return Verdict(False, Reason.MAC_MISMATCH, s.kid)
        return Verdict(True, Reason.OK, s.kid)

    # ── writing ───────────────────────────────────────────────────────────────────────────────────────

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        lock = _process_lock(getattr(self._storage, "location", "") or f"id:{id(self._storage)}")
        if not lock.acquire(timeout=self._lock_timeout):
            raise SealingError(Reason.LOCK_UNAVAILABLE, "another rotation holds the keyring lock")
        try:
            if self._lock_path is None:
                yield
                return
            from ._platform import locks  # noqa: PLC0415
            failed = False
            try:
                cm = locks.file_lock(self._lock_path, timeout=self._lock_timeout, no_follow=True)
                cm.__enter__()
            except (locks.LockTimeout, locks.LockUnavailable, OSError):
                failed = True
            if failed:
                raise SealingError(Reason.LOCK_UNAVAILABLE, "the keyring lock file could not be locked")
            try:
                yield
            finally:
                cm.__exit__(None, None, None)
        finally:
            lock.release()

    def _new_key(self, now: datetime, taken: set, rotated_by: Optional[str]) -> _Key:
        while True:
            material = os.urandom(_KEY_BYTES)
            kid = _kid_for(material)
            if kid not in taken:
                return _Key(kid, now, None, material, rotated_by)

    def _save(self, ring: _Ring) -> None:
        failed = False
        try:
            self._storage.save(_dump(ring))
        except Exception:  # noqa: BLE001 — never echoed
            failed = True
        if failed:
            raise SealingError(Reason.WRITE_FAILED, "the sealing keyring could not be written")
        check = self._load()
        if check.generation != ring.generation or check.current.kid != ring.current.kid:
            raise SealingError(Reason.ROTATION_CONFLICT, "the keyring changed while it was being written")

    def initialise(self) -> KeyringStatus:
        """Kernel bootstrap: create the keyring with one current key if, and only if, the store reports none.
        Idempotent on a valid keyring; refuses (raises) on an unreadable or corrupt one rather than replace it."""
        with self._exclusive():
            try:
                return self._status(self._load())
            except SealingError as e:
                if e.reason != Reason.KEYRING_MISSING:
                    raise
            ring = _Ring(1, (self._new_key(self._now(), set(), "kernel-bootstrap"),))
            self._save(ring)
            return self._status(ring)

    def _authorise(self, principal: Any) -> None:
        verifier = self._verifier
        if verifier is None:
            from .mission.principal import default_issuer  # noqa: PLC0415
            verifier = default_issuer()
        ok = False
        try:
            ok = bool(verifier.verify(principal))
        except Exception:  # noqa: BLE001
            ok = False
        roles = tuple(getattr(principal, "roles", ()) or ())
        if not (ok and getattr(principal, "kind", "") == "user" and "requester" not in roles
                and any(r in ROTATE_ROLES for r in roles)):
            raise SealingError(Reason.NOT_AUTHORISED,
                               "rotating the sealing keyring needs an authenticated admin or operator principal")

    def rotate(self, *, principal: Any, expected_kid: str) -> KeyringStatus:
        """Operator rotation: retire the current key (which must be ``expected_kid``) at the platform clock's now, make a
        new current key, and erase the material of retired keys whose window has passed. Returns the new status."""
        self._authorise(principal)
        with self._exclusive():
            ring = self._load()
            cur = ring.current
            if not isinstance(expected_kid, str) or not hmac.compare_digest(cur.kid, expected_kid):
                raise SealingError(Reason.ROTATION_CONFLICT, "the current key is not the one named for rotation")
            now = self._now()
            if now < max(k.retired_at or k.created_at for k in ring.keys):
                raise SealingError(Reason.INVALID_TIME, "the platform clock is earlier than the keyring's last change")
            kept: List[_Key] = []
            for k in ring.keys:
                if k.retired_at is None:
                    k = replace(k, retired_at=now)
                elif k.material is not None and now > k.retired_at + self.accept_window:
                    k = replace(k, material=None)
                kept.append(k)
            new = self._new_key(now, {k.kid for k in ring.keys}, getattr(principal, "id", None) or None)
            nxt = _Ring(ring.generation + 1, tuple(kept) + (new,))
            self._save(nxt)
            return self._status(nxt)


__all__ = [
    "DECISION_VALIDITY", "MIN_MARGIN", "MIN_ACCEPT_WINDOW", "DEFAULT_ACCEPT_WINDOW", "ROTATE_ROLES",
    "Reason", "VERIFY_REFUSALS", "SealingError", "SealingConfigError", "Seal", "Verdict", "KeyInfo", "KeyringStatus",
    "KeyringStorage", "KeyringUnreadable", "SecretStoreKeyringStorage", "SealKeyring",
]
