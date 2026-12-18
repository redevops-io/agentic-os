"""SealKeyring: platform-held, rotating sealing keys (agentic_os.sealing).

Fakes only: an in-memory SecretStore, a Vault KV v2 fake transport, and the AES-GCM EncryptedFileSecretStore / the dev file
store over a temp dir with an injected master key. Nothing here reads the environment, the OS keychain or a real secret.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import textwrap
import threading
import traceback
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest
from runtime_contracts.protocol.secrets import SecretRef
from runtime_contracts.secrets_local.store import SecretAccessError

from agentic_os import sealing
from agentic_os.mission.principal import AuthenticatedPrincipal, PrincipalIssuer
from agentic_os.overlays import Principal
from agentic_os.sealing import (
    DECISION_VALIDITY, DEFAULT_ACCEPT_WINDOW, MIN_ACCEPT_WINDOW, Reason, Seal, SealingConfigError, SealingError,
    SealKeyring, SecretStoreKeyringStorage, Verdict,
)
from agentic_os.secrets.stores import (
    EncryptedFileSecretStore, SecretNotFoundError, SecretWriteConflictError, VaultSecretStore, WindowsSafeFileSecretStore,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
D_RETAIL = "retail.decision-record"
D_DEAL = "deal-closing.record"
PAYLOAD = {"plan": "pl-1", "amount_minor": 1250, "currency": "EUR"}
KEY = (sealing.DEFAULT_NAMESPACE, sealing.DEFAULT_PATH)


class Clock:
    def __init__(self, t: datetime = T0) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def step(self, **kw) -> datetime:
        self.t = self.t + timedelta(**kw)
        return self.t


class FakeStore:
    """An in-memory SecretStore; ``backing`` is shared between instances to model one store across restarts. It reports
    absence with the typed ``SecretNotFoundError``."""

    provider = "fake"
    is_production_grade = True

    def __init__(self, backing: dict | None = None) -> None:
        self.backing = {} if backing is None else backing
        self.fail_read: Exception | None = None
        self.fail_write: Exception | None = None

    def _read(self, ref: SecretRef) -> bytes:
        if self.fail_read is not None:
            raise self.fail_read
        try:
            return self.backing[(ref.namespace, ref.path)]
        except KeyError:
            raise SecretNotFoundError("secret not found") from None

    def put(self, *, namespace, path, value, classifications=(), metadata=None):
        if self.fail_write is not None:
            raise self.fail_write
        self.backing[(namespace, path)] = bytes(value)
        return SecretRef(provider=self.provider, namespace=namespace, path=path, version="1")


class FakeVault:
    """A Vault/OpenBao transport. KV v2 (default): 404 for an absent path, versions, ``options.cas`` (400 on a mismatch;
    ``cas=0`` refused once any version exists, even a deleted one), soft delete (data 404, metadata kept), and the mount
    preflight ``sys/internal/ui/mounts``. ``kv=1`` models a KV v1 mount: no versions, ``options`` ignored, an empty write
    response. ``preflight=False`` models a server or policy that does not answer the preflight."""

    def __init__(self, kv: int = 2, preflight: bool = True) -> None:
        self.kv, self.preflight = kv, preflight
        self.data: dict = {}             # data url -> (version, value)
        self.deleted: set = set()        # data urls whose current version is soft-deleted
        self.posts: list = []
        self.gets: list = []
        self.fail_get: Exception | None = None
        self.fail_post: Exception | None = None
        self.before_post = None

    def __call__(self, method, url, headers, body):
        if method == "GET":
            self.gets.append(url)
            if self.fail_get is not None:
                raise self.fail_get
            if "/v1/sys/internal/ui/mounts/" in url:
                if not self.preflight:
                    raise urllib.error.HTTPError(url, 403, "permission denied", {}, None)
                return {"data": {"type": "kv", "path": "secret/",
                                 "options": {"version": "2"} if self.kv == 2 else None}}
            if self.kv == 2 and "/metadata/" in url:
                durl = url.replace("/metadata/", "/data/", 1)
                if durl not in self.data:
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                v = self.data[durl][0]
                gone = "2026-01-01T00:00:00Z" if durl in self.deleted else ""
                return {"data": {"current_version": v, "versions": {str(v): {"deletion_time": gone,
                                                                              "destroyed": False}}}}
            if url not in self.data or url in self.deleted:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            version, value = self.data[url]
            if self.kv == 1:
                return {"data": {"data": {"value": value}}}
            return {"data": {"data": {"value": value}, "metadata": {"version": version}}}
        doc = json.loads(body)
        self.posts.append(doc)
        if self.before_post is not None:
            hook, self.before_post = self.before_post, None
            hook(url)
        if self.fail_post is not None:
            raise self.fail_post
        current = self.data.get(url, (0, None))[0]
        if self.kv == 1:
            self.data[url] = (1, doc["data"]["value"])
            return {}
        cas = (doc.get("options") or {}).get("cas")
        if cas is not None and cas != current:
            raise urllib.error.HTTPError(url, 400, "check-and-set parameter did not match the current version", {}, None)
        self.data[url] = (current + 1, doc["data"]["value"])
        self.deleted.discard(url)
        return {"data": {"version": current + 1}}


ISSUER = PrincipalIssuer("test-auth", key=b"k" * 32)


def operator(roles=("admin",), kind="user", issuer=ISSUER, pid="op-1", tenant="*", method="control-token"):
    return issuer.issue(Principal(id=pid, kind=kind, roles=tuple(roles), tenant=tenant), method=method)


def make(store=None, clock=None, **kw):
    store = store if store is not None else FakeStore()
    clock = clock or Clock()
    kw.setdefault("single_process", True)
    kw.setdefault("principal_verifier", ISSUER)
    kr = SealKeyring.from_secret_store(store, clock=clock, **kw)
    return kr, store, clock


def ready(**kw):
    kr, store, clock = make(**kw)
    kr.initialise(create_if_missing=True)
    return kr, store, clock


def blob(store) -> dict:
    return json.loads(store.backing[KEY])


def put_blob(store, doc) -> None:
    store.backing[KEY] = doc if isinstance(doc, bytes) else json.dumps(doc).encode()


def rotate(kr):
    return kr.rotate(principal=operator(), expected_kid=kr.status().current_kid)


# ── restart ───────────────────────────────────────────────────────────────────────────────────────────

def test_seal_verifies_after_restart_on_the_encrypted_file_store(tmp_path):
    master = b"m" * 32
    clock = Clock()
    kr1 = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(tmp_path), key=master), clock=clock)
    assert kr1._storage.native_conditional_write is True
    kr1.initialise(create_if_missing=True)
    s = kr1.seal(D_RETAIL, PAYLOAD)
    del kr1
    kr2 = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(tmp_path), key=master), clock=clock)
    assert kr2.verify(D_RETAIL, PAYLOAD, s.as_dict(), clock.step(days=29)).ok is True
    raw = (tmp_path / sealing.DEFAULT_NAMESPACE / (sealing.DEFAULT_PATH + ".enc")).read_bytes()
    assert s.kid.encode() not in raw                     # ciphertext at rest
    kr3 = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(tmp_path), key=b"x" * 32), clock=clock)
    assert kr3.verify(D_RETAIL, PAYLOAD, s, clock.t).reason == Reason.KEYRING_UNREADABLE


def test_seal_verifies_after_restart_on_a_shared_store():
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    kr2, _, _ = make(store=FakeStore(store.backing), clock=clock)
    v = kr2.verify(D_RETAIL, PAYLOAD, s, clock.t)
    assert v.ok is True and v.reason == Reason.OK and v.kid == s.kid and bool(v) is True


def test_mapping_payload_is_canonical_and_survives_a_json_round_trip():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, {"b": 2, "a": [1, {"z": None, "y": True}], "c": 1.5})
    stored = json.loads(json.dumps({"c": 1.5, "a": [1, {"y": True, "z": None}], "b": 2}))
    assert kr.verify(D_RETAIL, stored, s, clock.t).ok is True
    sb = kr.seal(D_RETAIL, b"raw bytes")
    assert kr.verify(D_RETAIL, bytearray(b"raw bytes"), sb, clock.t).ok is True
    assert kr.verify(D_RETAIL, memoryview(b"raw bytes"), sb, clock.t).ok is True
    assert kr.verify(D_RETAIL, b"raw byteS", sb, clock.t).reason == Reason.MAC_MISMATCH


def test_bytes_and_mapping_payloads_never_share_a_seal():
    kr, _, clock = ready()
    as_bytes = kr.seal(D_RETAIL, b'{"amount_minor":1250}')
    as_map = kr.seal(D_RETAIL, {"amount_minor": 1250})
    assert as_bytes.mac != as_map.mac
    assert kr.verify(D_RETAIL, {"amount_minor": 1250}, as_bytes, clock.t).reason == Reason.MAC_MISMATCH
    assert kr.verify(D_RETAIL, b'{"amount_minor":1250}', as_map, clock.t).reason == Reason.MAC_MISMATCH


# ── rotation and the window ───────────────────────────────────────────────────────────────────────────

def test_old_seal_verifies_inside_the_window_and_is_refused_after_it():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    old = s.kid
    clock.step(days=2)
    st = rotate(kr)
    retired_at = clock.t
    assert st.current_kid != old
    info = {k.kid: k for k in st.keys}[old]
    assert info.retired_at == retired_at and info.accepted_until == retired_at + DEFAULT_ACCEPT_WINDOW
    assert kr.seal(D_RETAIL, PAYLOAD).kid == st.current_kid
    assert kr.verify(D_RETAIL, PAYLOAD, s, retired_at + DECISION_VALIDITY).ok is True
    assert kr.verify(D_RETAIL, PAYLOAD, s, retired_at + DEFAULT_ACCEPT_WINDOW).ok is True          # inclusive
    late = kr.verify(D_RETAIL, PAYLOAD, s, retired_at + DEFAULT_ACCEPT_WINDOW + timedelta(microseconds=1))
    assert late.ok is False and late.reason == Reason.KEY_EXPIRED


def test_expiry_also_follows_the_platform_clock_so_a_backdated_at_is_refused():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    clock.step(days=1)
    rotate(kr)
    retired_at = clock.t
    clock.t = retired_at + DEFAULT_ACCEPT_WINDOW
    assert kr.verify(D_RETAIL, PAYLOAD, s, retired_at).ok is True
    clock.step(microseconds=1)
    assert kr.verify(D_RETAIL, PAYLOAD, s, retired_at).reason == Reason.KEY_EXPIRED
    clock.step(days=365)
    assert kr.verify(D_RETAIL, PAYLOAD, s, retired_at).reason == Reason.KEY_EXPIRED


def test_a_verification_time_before_the_key_existed_is_refused():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    assert kr.verify(D_RETAIL, PAYLOAD, s, T0).ok is True
    v = kr.verify(D_RETAIL, PAYLOAD, s, T0 - timedelta(microseconds=1))
    assert v.reason == Reason.KEY_NOT_YET_VALID
    assert kr.verify(D_RETAIL, PAYLOAD, s, T0 - timedelta(days=400)).reason == Reason.KEY_NOT_YET_VALID


def test_seal_refuses_a_clock_behind_the_current_key():
    kr, _, clock = ready()
    clock.step(microseconds=-1)
    with pytest.raises(SealingError) as e:
        kr.seal(D_RETAIL, PAYLOAD)
    assert e.value.reason == Reason.INVALID_TIME


def test_two_rotations_inside_thirty_days_keep_the_oldest_in_window_seal():
    kr, _, clock = ready()
    s0 = kr.seal(D_RETAIL, PAYLOAD)
    approved_until = clock.t + DECISION_VALIDITY
    clock.step(days=1)
    rotate(kr)
    s1 = kr.seal(D_RETAIL, PAYLOAD)
    clock.step(days=9)
    st = rotate(kr)
    assert len(st.keys) == 3 and sum(k.retired_at is None for k in st.keys) == 1
    for at in (clock.t, approved_until):
        assert kr.verify(D_RETAIL, PAYLOAD, s0, at).ok is True
        assert kr.verify(D_RETAIL, PAYLOAD, s1, at).ok is True
    clock.step(days=1)
    rotate(kr)
    clock.step(days=1)
    rotate(kr)
    assert kr.verify(D_RETAIL, PAYLOAD, s0, approved_until).ok is True


def test_rotation_erases_material_only_after_the_window():
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    first = s.kid
    clock.step(days=1)
    rotate(kr)
    retired_at = clock.t
    clock.t = retired_at + DEFAULT_ACCEPT_WINDOW
    st = rotate(kr)
    assert {k.kid: k for k in st.keys}[first].material_held is True
    clock.step(microseconds=1)
    st = rotate(kr)
    info = {k.kid: k for k in st.keys}[first]
    assert info.material_held is False and info.retired_at == retired_at
    assert [k["key"] for k in blob(store)["keys"] if k["kid"] == first] == [None]
    assert kr.verify(D_RETAIL, PAYLOAD, s, retired_at).reason == Reason.KEY_EXPIRED


def test_erased_material_is_key_expired_even_if_a_clock_reads_inside_the_window():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    clock.step(days=1)
    rotate(kr)
    retired_at = clock.t
    clock.t = retired_at + DEFAULT_ACCEPT_WINDOW + timedelta(seconds=1)
    rotate(kr)                                                # erases the first key's material
    other_host = make(store=FakeStore(kr._storage._store.backing), clock=Clock(retired_at))[0]   # a clock that lags
    assert other_host.verify(D_RETAIL, PAYLOAD, s, retired_at).reason == Reason.KEY_EXPIRED


def test_the_storage_write_is_serialised_inside_one_process():
    """Two threads writing generation 2 directly through one single-process storage: exactly one write lands."""
    import time as _time

    class Slow(FakeStore):
        def put(self, **kw):
            _time.sleep(0.05)
            super().put(**kw)

    kr, store, clock = ready()
    slow = Slow(store.backing)
    storage = SecretStoreKeyringStorage(slow, single_process=True)
    ring = kr._load()
    k = ring.current
    blobs = [sealing._dump(sealing._Ring(2, (sealing._Key(k.kid, k.created_at, clock.t, k.material),
                                              kr._new_key(clock.t, {k.kid}, "op-" + n)))) for n in "ab"]
    outcomes = []
    barrier = threading.Barrier(2)

    def go(b):
        barrier.wait()
        try:
            storage.save(b)
            outcomes.append("ok")
        except sealing.KeyringConflict:
            outcomes.append("conflict")

    threads = [threading.Thread(target=go, args=(b,)) for b in blobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["conflict", "ok"]


def test_rotation_status_is_the_stored_record_in_utc():
    from zoneinfo import ZoneInfo
    berlin = ZoneInfo("Europe/Berlin")
    kr, _, clock = ready(clock=Clock(datetime(2026, 3, 1, 12, tzinfo=berlin)))
    clock.t = datetime(2026, 3, 2, 12, tzinfo=berlin)              # retirement in winter time; the window crosses DST
    st = rotate(kr)
    assert st == kr.status()
    retired = [k for k in st.keys if k.retired_at is not None][0]
    assert retired.retired_at.utcoffset() == timedelta(0)
    assert retired.accepted_until == retired.retired_at + DEFAULT_ACCEPT_WINDOW


def test_rotation_needs_the_current_kid():
    kr, _, _ = ready()
    cur = kr.status().current_kid
    for bad in ("0" * 16, "é" * 16, "ü", cur.upper(), cur + "\n", "", None, 7, cur.encode()):
        with pytest.raises(SealingError) as e:
            kr.rotate(principal=operator(), expected_kid=bad)
        assert e.value.reason == Reason.ROTATION_CONFLICT, bad
    assert kr.status().current_kid == cur


def test_rotation_needs_an_authorised_platform_operator():
    kr, _, _ = ready()
    cur = kr.status().current_kid
    forged = PrincipalIssuer("test-auth", key=b"z" * 32)

    class Sub(AuthenticatedPrincipal):
        pass

    good = operator()
    subclassed = Sub(id=good.id, kind=good.kind, roles=good.roles, tenant=good.tenant, method=good.method,
                     issuer=good.issuer, issued_at=good.issued_at, proof=good.proof)
    for p in (None, Principal("op-1", "user", ("admin",), "*"), operator(roles=("approver",)),
              operator(roles=("admin", "requester")), operator(kind="service"), operator(issuer=forged),
              operator(roles=("admin:tenant-a",)), operator(tenant="tenant-a"), operator(method="unverified"),
              operator(pid=1234), operator(pid="x" * 257), subclassed, "admin", {"id": "op-1"}):
        with pytest.raises(SealingError) as e:
            kr.rotate(principal=p, expected_kid=cur)
        assert e.value.reason == Reason.NOT_AUTHORISED, p
    assert kr.status().current_kid == cur
    for p in (operator(roles=("operator",)), operator(method="projects-sign-in"), operator(method="owner-token")):
        cur = kr.rotate(principal=p, expected_kid=cur).current_kid


@pytest.mark.parametrize("first,later", [(("viewer",), ("admin",)), (("admin",), ("viewer",))])
def test_a_principal_whose_fields_change_between_reads_cannot_rotate(first, later):
    """Either order: the signed value read for the proof and an unsigned value read for the decision never mix."""
    kr, _, _ = ready()
    viewer = operator(roles=("viewer",))

    class Shifty(tuple):
        reads = 0

        def __iter__(self):
            Shifty.reads += 1
            return iter(first if Shifty.reads == 1 else later)

    object.__setattr__(viewer, "roles", Shifty(("viewer",)))
    with pytest.raises(SealingError) as e:
        kr.rotate(principal=viewer, expected_kid=kr.status().current_kid)
    assert e.value.reason == Reason.NOT_AUTHORISED


def test_a_non_str_principal_id_never_bricks_the_keyring():
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    weird = ISSUER.issue(Principal(id=1234, kind="user", roles=("admin",), tenant="*"), method="control-token")
    assert ISSUER.verify(weird)
    clock.step(days=1)
    with pytest.raises(SealingError) as e:
        kr.rotate(principal=weird, expected_kid=kr.status().current_kid)
    assert e.value.reason == Reason.NOT_AUTHORISED
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t).ok is True


def test_a_record_that_would_not_read_back_is_never_written():
    kr, store, _ = ready()
    before = dict(store.backing)
    ring = kr._load()
    bad = sealing._Ring(ring.generation + 1, (sealing._Key(ring.current.kid, ring.current.created_at, None,
                                                            ring.current.material, rotated_by=5),))
    with pytest.raises(SealingError) as e:
        kr._save(bad)
    assert e.value.reason == Reason.WRITE_FAILED and store.backing == before


def test_default_verifier_is_the_process_issuer():
    kr = SealKeyring.from_secret_store(FakeStore(), clock=Clock(), single_process=True)
    kr.initialise(create_if_missing=True)
    with pytest.raises(SealingError) as e:
        kr.rotate(principal=operator(), expected_kid=kr.status().current_kid)
    assert e.value.reason == Reason.NOT_AUTHORISED


def test_concurrent_rotations_in_one_process_leave_exactly_one_current_key():
    kr, store, clock = ready()
    cur = kr.status().current_kid
    instances = [make(store=FakeStore(store.backing), clock=clock)[0] for _ in range(8)]
    barrier = threading.Barrier(len(instances))
    results = []

    def go(k):
        barrier.wait()
        try:
            results.append(k.rotate(principal=operator(), expected_kid=cur).current_kid)
        except SealingError as e:
            results.append(e.reason)

    threads = [threading.Thread(target=go, args=(k,)) for k in instances]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [r for r in results if r != Reason.ROTATION_CONFLICT]
    assert len(winners) == 1 and results.count(Reason.ROTATION_CONFLICT) == 7
    st = kr.status()
    assert st.current_kid == winners[0] and st.generation == 2
    assert sum(k.retired_at is None for k in st.keys) == 1


def test_rotation_refuses_a_clock_that_went_backwards():
    kr, _, clock = ready()
    clock.step(days=-1)
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.INVALID_TIME


def test_cross_process_lock_file_is_honoured(tmp_path):
    from agentic_os._platform import locks
    lock = str(tmp_path / "keyring.lock")
    kr, _, _ = ready(lock_path=lock, lock_timeout=0.2)
    cur = kr.status().current_kid
    with locks.file_lock(lock):
        with pytest.raises(SealingError) as e:
            kr.rotate(principal=operator(), expected_kid=cur)
    assert e.value.reason == Reason.LOCK_UNAVAILABLE
    assert kr.rotate(principal=operator(), expected_kid=cur).current_kid != cur


def test_a_lost_write_is_reported_as_a_conflict():
    kr, store, clock = ready()
    stale = dict(store.backing)

    class Racing(FakeStore):
        def put(self, **kw):
            super().put(**kw)
            self.backing.update(stale)

    kr2, _, _ = make(store=Racing(store.backing), clock=clock)
    with pytest.raises(SealingError) as e:
        rotate(kr2)
    assert e.value.reason == Reason.ROTATION_CONFLICT


def test_a_write_over_a_newer_generation_is_refused_and_writes_nothing():
    kr, store, clock = ready()
    stale_view = kr._load()                                  # this writer read generation 1 ...
    rotate(make(store=FakeStore(store.backing), clock=clock)[0])   # ... another writer made generation 2
    after = dict(store.backing)
    k = stale_view.current
    competing = sealing._Ring(2, (sealing._Key(k.kid, k.created_at, clock.t, k.material),
                                  kr._new_key(clock.t, {k.kid}, "op-1")))
    with pytest.raises(SealingError) as e:
        kr._save(competing)
    assert e.value.reason == Reason.ROTATION_CONFLICT and store.backing == after


def test_write_failure_is_refused_without_echo():
    kr, store, _ = ready()
    store.fail_write = OSError("disk full at /secret/place")
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.WRITE_FAILED and "/secret/place" not in str(e.value)


# ── two real processes racing (no lock_path: the conditional write alone decides) ─────────────────────

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_CHILD = textwrap.dedent(r'''
    import json, os, sys, time
    sys.path.insert(0, os.environ["SEAL_TEST_REPO"])          # this checkout, never an installed or other copy
    import agentic_os
    assert os.path.dirname(os.path.dirname(os.path.abspath(agentic_os.__file__))) == os.environ["SEAL_TEST_REPO"]
    from datetime import datetime, timezone
    from agentic_os.mission.principal import PrincipalIssuer
    from agentic_os.overlays import Principal
    from agentic_os.sealing import SealKeyring, SealingError, SecretStoreKeyringStorage
    from agentic_os.secrets.stores import EncryptedFileSecretStore, WindowsSafeFileSecretStore

    role, root, mode, expected, gate, backend, wlock = sys.argv[1:8]
    if backend == "encrypted":
        store, extra = EncryptedFileSecretStore(root, key=b"m" * 32), {}
    elif backend == "dev-file-host-lock":
        store, extra = WindowsSafeFileSecretStore(root), {"allow_development_store": True, "write_lock_path": wlock}
    else:                                           # no lock path given: the lock is derived from the store
        store, extra = WindowsSafeFileSecretStore(root), {"allow_development_store": True}

    def wait_for_both(seconds):
        open(os.path.join(gate, role), "w").close()
        deadline = time.time() + seconds
        while len(os.listdir(gate)) < 2 and time.time() < deadline:
            time.sleep(0.005)

    class Gate(SecretStoreKeyringStorage):
        armed = False

        def save(self, blob):
            if backend == "dev-file-derived-lock":  # pause INSIDE the locked load-compare-put: a shared lock keeps
                self.armed = True                   # the other writer out, so it never reaches the gate
                return super().save(blob)
            wait_for_both(30)                       # both writers have read the same record before either writes
            return super().save(blob)

        def load(self):
            blob = super().load()
            if self.armed:
                self.armed = False
                wait_for_both(3)
            return blob

    clock = lambda: datetime(2026, 1, 2, tzinfo=timezone.utc)
    iss = PrincipalIssuer("t", key=b"k" * 32)
    storage = Gate(store, **extra)
    kr = SealKeyring(storage, clock=clock, principal_verifier=iss)
    out = {"lock": storage._write_lock_path}
    try:
        if mode == "rotate":
            p = iss.issue(Principal(id="op-" + role, kind="user", roles=("admin",), tenant="*"), method="control-token")
            out["kid"] = kr.rotate(principal=p, expected_kid=expected).current_kid
        else:
            out["kid"] = kr.initialise(create_if_missing=True).current_kid
    except SealingError as e:
        out["error"] = e.reason
    out["seal"] = kr.seal("retail.decision-record", {"refund": role}).as_dict()
    print(json.dumps(out))
''')


def _race(tmp_path, mode, backend):
    script = tmp_path / "child.py"
    script.write_text(_CHILD)
    root, gate = tmp_path / "store", tmp_path / "gate"
    root.mkdir()
    gate.mkdir()
    wlock = str(tmp_path / "write.lock")

    def keyring(store_root):
        if backend == "encrypted":
            return SealKeyring.from_secret_store(EncryptedFileSecretStore(store_root, key=b"m" * 32), clock=Clock(T0))
        if backend == "dev-file-host-lock":
            return SealKeyring.from_secret_store(WindowsSafeFileSecretStore(store_root), clock=Clock(T0),
                                                 allow_development_store=True, write_lock_path=wlock)
        return SealKeyring(SecretStoreKeyringStorage(WindowsSafeFileSecretStore(store_root),
                                                     allow_development_store=True), clock=Clock(T0))

    expected = keyring(str(root)).initialise(create_if_missing=True).current_kid if mode == "rotate" else "-"

    def env(r):                                   # each process its own HOME and state dir: the lock must not care
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path / ("home-" + r)),
                "LANG": "C.UTF-8", "AGENTIC_OS_STATE_DIR": str(tmp_path / ("state-" + r)), "SEAL_TEST_REPO": _REPO}
    procs = {r: subprocess.Popen([sys.executable, str(script), r, str(root), mode, expected, str(gate), backend, wlock],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env(r), cwd=str(tmp_path))
             for r in ("A", "B")}
    res = {}
    for r, p in procs.items():
        o, e = p.communicate(timeout=120)
        assert p.returncode == 0, e.decode()[-3000:]
        res[r] = json.loads(o.decode().strip().splitlines()[-1])
    return res, keyring(str(root))


@pytest.mark.parametrize("backend", ["encrypted", "dev-file-host-lock", "dev-file-derived-lock"])
def test_two_processes_rotating_at_once_have_exactly_one_winner(tmp_path, backend):
    res, final = _race(tmp_path, "rotate", backend)
    if backend == "dev-file-derived-lock":        # different HOME and state dirs, one lock file inside the store
        assert res["A"]["lock"] == res["B"]["lock"] and res["A"]["lock"].startswith(str(tmp_path / "store")), res
    st = final.status()
    winners = [r for r in res.values() if "kid" in r]
    losers = [r for r in res.values() if "error" in r]
    assert len(winners) == 1 and len(losers) == 1, res
    assert losers[0]["error"] == Reason.ROTATION_CONFLICT
    assert st.generation == 2 and st.current_kid == winners[0]["kid"]
    at = datetime(2026, 1, 3, tzinfo=timezone.utc)
    for role, r in res.items():                               # the loser's instance seals with the winner's key
        assert final.verify(D_RETAIL, {"refund": role}, r["seal"], at).ok is True, res


@pytest.mark.parametrize("backend", ["encrypted", "dev-file-host-lock", "dev-file-derived-lock"])
def test_two_processes_bootstrapping_at_once_share_one_keyring(tmp_path, backend):
    res, final = _race(tmp_path, "initialise", backend)
    st = final.status()
    assert st.generation == 1 and len(st.keys) == 1
    assert {r["kid"] for r in res.values()} == {st.current_kid}, res      # the loser adopted the winner's keyring
    at = datetime(2026, 1, 3, tzinfo=timezone.utc)
    for role, r in res.items():
        assert final.verify(D_RETAIL, {"refund": role}, r["seal"], at).ok is True, res


# ── what "missing" means: a typed signal, never error text ───────────────────────────────────────────

def test_an_error_mentioning_not_found_is_unreadable_and_never_overwrites():
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    before = dict(store.backing)
    for text in ("backend: entry not found (proxy 404 during failover)", "decryption failed: KMS key not found",
                 "Secret Not Found"):
        store.fail_read = SecretAccessError(text)
        assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t).reason == Reason.KEYRING_UNREADABLE
        with pytest.raises(SealingError) as e:
            kr.initialise(create_if_missing=True)
        assert e.value.reason == Reason.KEYRING_UNREADABLE and store.backing == before
    store.fail_read = None
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t).ok is True


def test_a_transient_absence_before_bootstrap_adopts_the_existing_keyring():
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    before = dict(store.backing)

    class Blink(FakeStore):
        blinks = 1

        def _read(self, ref):
            if self.blinks:
                self.blinks -= 1
                raise SecretNotFoundError("secret not found")
            return super()._read(ref)

    kr2, _, _ = make(store=Blink(store.backing), clock=clock)
    st = kr2.initialise(create_if_missing=True)                                     # read said "absent"; the create-only write found a record
    assert st.current_kid == s.kid and store.backing == before
    assert kr2.verify(D_RETAIL, PAYLOAD, s, clock.t).ok is True


def test_a_transient_absence_on_the_encrypted_store_never_overwrites(tmp_path):
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    kr = SealKeyring.from_secret_store(store, clock=Clock())
    s = kr.initialise(create_if_missing=True) and kr.seal(D_RETAIL, PAYLOAD)
    target = tmp_path / sealing.DEFAULT_NAMESPACE / (sealing.DEFAULT_PATH + ".enc")
    before = target.read_bytes()

    class Blink(EncryptedFileSecretStore):
        blinks = 1

        def read_versioned(self, ref):
            if self.blinks:
                self.blinks -= 1
                raise SecretNotFoundError("secret not found")
            return super().read_versioned(ref)

    kr2 = SealKeyring.from_secret_store(Blink(str(tmp_path), key=b"m" * 32), clock=Clock())
    assert kr2.initialise(create_if_missing=True).current_kid == s.kid and target.read_bytes() == before


def test_the_upstream_dev_store_absence_error_is_recognised_only_exactly():
    class Legacy(FakeStore):
        def _read(self, ref):
            if KEY not in self.backing:
                raise SecretAccessError("secret not found")           # runtime_contracts FileSecretStore, exactly
            return super()._read(ref)

    kr, store, _ = make(store=Legacy())
    assert kr.initialise(create_if_missing=True).generation == 1

    class Near(FakeStore):
        def _read(self, ref):
            raise SecretAccessError("secret not found ")

    with pytest.raises(SealingError) as e:
        make(store=Near())[0].initialise(create_if_missing=True)
    assert e.value.reason == Reason.KEYRING_UNREADABLE


def test_encrypted_store_reports_absence_by_type(tmp_path):
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    ref = SecretRef(provider="encrypted-file", namespace="ns", path="p")
    with pytest.raises(SecretNotFoundError):
        store._read(ref)
    store.put(namespace="ns", path="p", value=b"v")
    os.chmod(tmp_path / "ns", 0)
    try:
        with pytest.raises(SecretAccessError) as e:
            store._read(ref)
        assert not isinstance(e.value, SecretNotFoundError)
    finally:
        os.chmod(tmp_path / "ns", 0o700)
    value, token = store.read_versioned(ref)
    assert value == b"v"
    with pytest.raises(SecretWriteConflictError):
        store.put_if(namespace="ns", path="p", value=b"w", expected=None)          # create-only over an existing one
    with pytest.raises(SecretWriteConflictError):
        store.put_if(namespace="ns", path="p", value=b"w", expected="0" * 64)
    store.put_if(namespace="ns", path="p", value=b"w", expected=token)
    with pytest.raises(SecretWriteConflictError):
        store.put_if(namespace="ns", path="p", value=b"x", expected=token)        # the token moved on
    store.put_if(namespace="ns", path="q", value=b"new", expected=None)
    assert store._read(SecretRef(provider="encrypted-file", namespace="ns", path="q")) == b"new"


# ── Vault / OpenBao ───────────────────────────────────────────────────────────────────────────────────

def _vault():
    t = FakeVault()
    return VaultSecretStore(addr="http://vault.example.invalid:8200", token="t", transport=t), t


def test_vault_404_is_absent_and_the_keyring_bootstraps_with_cas_zero():
    store, t = _vault()
    with pytest.raises(SecretNotFoundError):
        store._read(SecretRef(provider="vault", namespace=sealing.DEFAULT_NAMESPACE, path=sealing.DEFAULT_PATH))
    kr = SealKeyring.from_secret_store(store, clock=Clock())
    assert kr._storage.native_conditional_write is True
    st = kr.initialise(create_if_missing=True)
    assert st.generation == 1 and [p["options"]["cas"] for p in t.posts] == [0]
    s = kr.seal(D_RETAIL, PAYLOAD)
    assert kr.verify(D_RETAIL, PAYLOAD, s, T0).ok is True
    kr.initialise(create_if_missing=True)
    assert len(t.posts) == 1                                  # idempotent: no second write


def test_vault_rotation_is_check_and_set_on_the_version_read():
    store, t = _vault()
    kr = SealKeyring.from_secret_store(store, clock=Clock(), principal_verifier=ISSUER)
    kr.initialise(create_if_missing=True)
    rotate(kr)
    assert [p["options"]["cas"] for p in t.posts] == [0, 1]

    def other_writer(url):
        version, value = t.data[url]
        t.data[url] = (version + 1, value)
    t.before_post = other_writer
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.ROTATION_CONFLICT and t.posts[-1]["options"]["cas"] == 2
    assert kr.status().generation == 2


def test_vault_write_is_anchored_to_the_version_that_was_checked():
    """Another writer lands between our read and our write: the check-and-set must use the version we checked, not a
    fresh one, or that writer's record would be overwritten."""
    store, t = _vault()
    kr = SealKeyring.from_secret_store(store, clock=Clock(), principal_verifier=ISSUER)
    kr.initialise(create_if_missing=True)
    cur = kr.status().current_kid
    writes = len(t.posts)

    def other_writer(url):
        version, value = t.data[url]
        t.data[url] = (version + 1, value)

    original = store.read_versioned
    calls = []

    def read_then_race(ref):                       # the 1st read loads the keyring, the 2nd is the write's check
        got = original(ref)
        calls.append(1)
        if len(calls) == 2:
            other_writer(store._data_url(ref.namespace, ref.path))
            store.read_versioned = original
        return got

    store.read_versioned = read_then_race
    with pytest.raises(SealingError) as e:
        kr.rotate(principal=operator(), expected_kid=cur)
    assert e.value.reason == Reason.ROTATION_CONFLICT
    assert len(t.posts) == writes + 1 and kr.status().current_kid == cur


@pytest.mark.parametrize("err", [urllib.error.HTTPError("u", 500, "boom", {}, None),
                                 urllib.error.HTTPError("u", 403, "denied", {}, None), urllib.error.URLError("down"),
                                 TimeoutError()])
def test_vault_errors_other_than_404_are_unreadable_and_never_bootstrap(err):
    store, t = _vault()
    t.fail_get = err
    kr = SealKeyring.from_secret_store(store, clock=Clock())
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.KEYRING_UNREADABLE and t.posts == []
    with pytest.raises(SecretAccessError) as e2:
        store._read(SecretRef(provider="vault", namespace="n", path="p"))
    assert not isinstance(e2.value, SecretNotFoundError)
    seal = {"kid": "0" * 16, "mac": "0" * 64}
    assert kr.verify(D_RETAIL, PAYLOAD, seal, T0).reason == Reason.KEYRING_UNREADABLE


# ── domain separation and seal shape ──────────────────────────────────────────────────────────────────

def test_domain_separation_both_ways():
    kr, _, clock = ready()
    r = kr.seal(D_RETAIL, PAYLOAD)
    d = kr.seal(D_DEAL, PAYLOAD)
    assert r.kid == d.kid and r.mac != d.mac
    assert kr.verify(D_DEAL, PAYLOAD, r, clock.t).reason == Reason.MAC_MISMATCH
    assert kr.verify(D_RETAIL, PAYLOAD, d, clock.t).reason == Reason.MAC_MISMATCH
    assert kr.verify(D_RETAIL, PAYLOAD, r, clock.t).ok is True and kr.verify(D_DEAL, PAYLOAD, d, clock.t).ok is True


@pytest.mark.parametrize("domain", ["", "Retail", "a\x00b", "x" * 129, "-lead", None, 7, D_RETAIL + "\n",
                                    "\n" + D_RETAIL, D_RETAIL + " "])
def test_invalid_domains_are_refused(domain):
    kr, _, clock = ready()
    with pytest.raises(SealingError) as e:
        kr.seal(domain, PAYLOAD)
    assert e.value.reason == Reason.INVALID_DOMAIN
    assert kr.verify(domain, PAYLOAD, kr.seal(D_RETAIL, PAYLOAD), clock.t).reason == Reason.INVALID_DOMAIN


def test_a_str_subclass_domain_is_used_by_its_value_only():
    kr, _, clock = ready()

    class Two(str):
        def encode(self, *a, **k):
            return b"other.domain"

        def __eq__(self, other):
            return True

        __hash__ = str.__hash__

    s = kr.seal(Two(D_RETAIL), PAYLOAD)
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t).ok is True
    assert kr.verify("other.domain", PAYLOAD, s, clock.t).reason == Reason.MAC_MISMATCH


@pytest.mark.parametrize("payload", ["a string", 12, None, (1, 2), {"x": float("nan")}, {"x": float("inf")},
                                     {"x": object()}, {1: "approve"}, {True: 5}, {None: 5}, {1.5: 5},
                                     {"lines": (1, 2)}, {"s": {1, 2}}, {"b": b"x"}, {"t": ()}, {"n": [1, (2,)]}])
def test_payloads_that_are_not_json_stable_are_refused(payload):
    kr, _, clock = ready()
    with pytest.raises(SealingError) as e:
        kr.seal(D_RETAIL, payload)
    assert e.value.reason == Reason.INVALID_PAYLOAD
    assert kr.verify(D_RETAIL, payload, kr.seal(D_RETAIL, PAYLOAD), clock.t).reason == Reason.INVALID_PAYLOAD


def test_payload_depth_and_duplicate_keys_are_bounded():
    kr, _, _ = ready()
    deep: dict = {}
    node = deep
    for _ in range(sealing._MAX_DEPTH + 2):
        node["n"] = {}
        node = node["n"]
    with pytest.raises(SealingError) as e:
        kr.seal(D_RETAIL, deep)
    assert e.value.reason == Reason.INVALID_PAYLOAD

    class K(str):                                   # a key the dict keeps apart from "a" but whose value is "a"
        def __hash__(self):
            return 1

        def __eq__(self, other):
            return self is other

    assert len({"a": 1, K("a"): 2}) == 2
    with pytest.raises(SealingError) as e:
        kr.seal(D_RETAIL, {"a": 1, K("a"): 2})
    assert e.value.reason == Reason.INVALID_PAYLOAD


def test_unknown_kid_and_foreign_keyring():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    v = kr.verify(D_RETAIL, PAYLOAD, Seal("f" * 16, s.mac), clock.t)
    assert v.reason == Reason.UNKNOWN_KID and v.kid == "f" * 16
    other, _, _ = ready()
    assert kr.verify(D_RETAIL, PAYLOAD, other.seal(D_RETAIL, PAYLOAD), clock.t).reason == Reason.UNKNOWN_KID


@pytest.mark.parametrize("bad", [None, "kid:mac", {}, {"kid": "A" * 16, "mac": "0" * 64},
                                 {"kid": "0" * 15, "mac": "0" * 64}, {"kid": "0" * 16, "mac": "0" * 63},
                                 {"kid": "0" * 16, "mac": "G" * 64}, {"kid": 1, "mac": "0" * 64},
                                 {"kid": "0" * 16 + "\n", "mac": "0" * 64}, {"kid": "0" * 16, "mac": "0" * 64 + "\n"}])
def test_malformed_seals_are_refused(bad):
    kr, _, clock = ready()
    assert kr.verify(D_RETAIL, PAYLOAD, bad, clock.t).reason == Reason.MALFORMED_SEAL


def test_a_seal_with_a_trailing_newline_is_malformed_not_unknown():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    assert kr.verify(D_RETAIL, PAYLOAD, {"kid": s.kid + "\n", "mac": s.mac}, clock.t).reason == Reason.MALFORMED_SEAL


def test_every_mac_position_is_compared():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    for i in range(64):
        c = "0" if s.mac[i] != "0" else "1"
        flipped = Seal(s.kid, s.mac[:i] + c + s.mac[i + 1:])
        v = kr.verify(D_RETAIL, PAYLOAD, flipped, clock.t)
        assert v.ok is False and v.reason == Reason.MAC_MISMATCH, i
    assert kr.verify(D_RETAIL, dict(PAYLOAD, amount_minor=1251), s, clock.t).reason == Reason.MAC_MISMATCH


def test_verdict_ok_is_a_real_bool():
    with pytest.raises(TypeError):
        Verdict("yes", Reason.OK)
    with pytest.raises(TypeError):
        Verdict(1, Reason.OK)
    assert bool(Verdict(False, Reason.MAC_MISMATCH)) is False


@pytest.mark.parametrize("at", [None, "2026-01-01T00:00:00+00:00", datetime(2026, 1, 1), 0])
def test_verification_time_must_be_aware(at):
    kr, _, _ = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    assert kr.verify(D_RETAIL, PAYLOAD, s, at).reason == Reason.INVALID_TIME


def test_a_datetime_subclass_is_refused_as_verification_time():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    rotate(kr)

    class Never(datetime):
        def __gt__(self, other):
            return False

    late = Never(2030, 1, 1, tzinfo=timezone.utc)
    assert kr.verify(D_RETAIL, PAYLOAD, s, late).reason == Reason.INVALID_TIME


def test_naive_or_failing_platform_clock_is_a_typed_refusal():
    kr, _, _ = make(clock=lambda: datetime(2026, 1, 1))
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.INVALID_TIME
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)

    def broken():
        raise RuntimeError("ntp down")

    kr._clock = broken
    for call in (lambda: kr.seal(D_RETAIL, PAYLOAD), lambda: rotate(kr)):
        with pytest.raises(SealingError) as e:
            call()
        assert e.value.reason == Reason.CLOCK_UNAVAILABLE
    store.backing.clear()
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.CLOCK_UNAVAILABLE and store.backing == {}
    assert kr.verify(D_RETAIL, PAYLOAD, s, T0).reason == Reason.CLOCK_UNAVAILABLE


# ── fail closed ───────────────────────────────────────────────────────────────────────────────────────

def _several(kr):
    return [(d, p, kr.seal(d, p)) for d in (D_RETAIL, D_DEAL) for p in (PAYLOAD, {"n": 1}, b"x")]


def test_missing_keyring_refuses_every_seal_and_verify():
    kr, store, clock = ready()
    sealed = _several(kr)
    store.backing.clear()
    for d, p, s in sealed:
        assert kr.verify(d, p, s, clock.t).reason == Reason.KEYRING_MISSING
    with pytest.raises(SealingError) as e:
        kr.seal(D_RETAIL, PAYLOAD)
    assert e.value.reason == Reason.KEYRING_MISSING
    with pytest.raises(SealingError) as e:
        kr.rotate(principal=operator(), expected_kid="0" * 16)
    assert e.value.reason == Reason.KEYRING_MISSING


def test_seal_before_initialise_is_refused_and_nothing_is_created():
    kr, store, _ = make()
    with pytest.raises(SealingError) as e:
        kr.seal(D_RETAIL, PAYLOAD)
    assert e.value.reason == Reason.KEYRING_MISSING and store.backing == {}


def test_unreadable_keyring_refuses_every_verify_and_is_never_replaced():
    kr, store, clock = ready()
    sealed = _several(kr)
    before = dict(store.backing)
    store.fail_read = SecretAccessError("vault read failed: URLError")
    for d, p, s in sealed:
        assert kr.verify(d, p, s, clock.t).reason == Reason.KEYRING_UNREADABLE
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.KEYRING_UNREADABLE and store.backing == before
    store.fail_read = RuntimeError("anything else")
    assert kr.verify(*sealed[0][:3], clock.t).reason == Reason.KEYRING_UNREADABLE


def _corruptions(doc):
    k0 = doc["keys"][0]
    other = base64.b64encode(b"o" * 32).decode()
    yield b"\xff\xfe not json"
    yield b"[]"
    yield b"{" * 5000
    yield dict(doc, format="something-else")
    yield dict(doc, v=2)
    yield dict(doc, generation=0)
    yield dict(doc, generation=True)
    yield dict(doc, keys=[])
    yield dict(doc, keys=[dict(k0, key=other)])
    yield dict(doc, keys=[dict(k0, key=base64.b64encode(b"s" * 16).decode())])
    yield dict(doc, keys=[dict(k0, key="not base64!")])
    yield dict(doc, keys=[dict(k0, key=None)])
    yield dict(doc, keys=[dict(k0, created_at="2026-01-01T00:00:00")])
    yield dict(doc, keys=[dict(k0, created_at="yesterday")])
    yield dict(doc, keys=[dict(k0, kid="ZZ")])
    yield dict(doc, keys=[dict(k0, kid=k0["kid"] + "\n")])
    yield dict(doc, keys=[k0, k0])
    yield dict(doc, keys=[dict(k0, retired_at="2026-01-01T00:00:00+00:00")])
    yield dict(doc, keys=[dict(k0, rotated_by=5)])
    yield dict(doc, keys=[dict(k0, rotated_by="")])


def test_corrupt_keyring_refuses_every_verify_and_is_never_replaced():
    kr, store, clock = ready()
    clock.step(days=1)
    rotate(kr)
    sealed = _several(kr)
    doc = blob(store)
    two_current = dict(doc, keys=[dict(k, retired_at=None) for k in doc["keys"]])
    retired_before_created = dict(doc, keys=[dict(doc["keys"][0], retired_at="2025-01-01T00:00:00+00:00"),
                                             doc["keys"][1]])
    single = dict(doc, keys=[k for k in doc["keys"] if k["retired_at"] is None])
    retired = [k for k in doc["keys"] if k["retired_at"] is not None]
    duplicate_retired = dict(doc, keys=doc["keys"] + retired)
    short = b"s" * 16
    short_key = dict(single, keys=[dict(single["keys"][0], kid=sealing._kid_for(short),
                                        key=base64.b64encode(short).decode())])
    cases = list(_corruptions(single)) + [two_current, retired_before_created, duplicate_retired, short_key]
    for bad in cases:
        put_blob(store, bad)
        for d, p, s in sealed:
            assert kr.verify(d, p, s, clock.t).reason == Reason.KEYRING_CORRUPT, bad
        with pytest.raises(SealingError) as e:
            kr.seal(D_RETAIL, PAYLOAD)
        assert e.value.reason == Reason.KEYRING_CORRUPT and e.value.__context__ is None
        with pytest.raises(SealingError):
            kr.initialise(create_if_missing=True)
        assert store.backing[KEY] == (bad if isinstance(bad, bytes) else json.dumps(bad).encode())


def test_verify_never_raises():
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)

    class Boom:
        location = "boom"

        def load(self):
            raise MemoryError("boom")

        def save(self, blob):
            raise AssertionError

    kr._storage = Boom()
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t).reason == Reason.KEYRING_UNREADABLE


def test_initialise_is_idempotent():
    kr, store, _ = make()
    st = kr.initialise(create_if_missing=True)
    raw = dict(store.backing)
    assert kr.initialise(create_if_missing=True) == st and store.backing == raw
    assert st.generation == 1 and st.keys[0].rotated_by == "kernel-bootstrap"


# ── configuration ─────────────────────────────────────────────────────────────────────────────────────

def test_accept_window_below_the_minimum_is_refused():
    assert MIN_ACCEPT_WINDOW > DECISION_VALIDITY and DEFAULT_ACCEPT_WINDOW >= MIN_ACCEPT_WINDOW
    for w in (DECISION_VALIDITY, MIN_ACCEPT_WINDOW - timedelta(seconds=1), timedelta(0), 40):
        with pytest.raises(SealingConfigError) as e:
            make(accept_window=w)
        assert e.value.reason == Reason.CONFIG_INVALID
    kr, _, _ = make(accept_window=MIN_ACCEPT_WINDOW)
    assert kr.accept_window == MIN_ACCEPT_WINDOW


def test_custom_window_is_applied():
    w = timedelta(days=45)
    kr, _, clock = ready(accept_window=w)
    s = kr.seal(D_RETAIL, PAYLOAD)
    rotate(kr)
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t + w).ok is True
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t + w + timedelta(seconds=1)).reason == Reason.KEY_EXPIRED


def test_an_unrepresentable_window_is_a_typed_refusal():
    kr, _, clock = ready(accept_window=timedelta.max)
    s = kr.seal(D_RETAIL, PAYLOAD)
    clock.step(days=1)
    st = rotate(kr)
    assert [k.accepted_until for k in st.keys if k.retired_at] == [datetime.max.replace(tzinfo=timezone.utc)]
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t).reason == Reason.CONFIG_INVALID
    clock.step(days=1)
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.CONFIG_INVALID


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), "x", True, 10 ** 6])
def test_lock_timeout_is_validated(bad):
    with pytest.raises(SealingConfigError):
        make(lock_timeout=bad)


def test_lock_timeout_none_means_the_default():
    kr, _, _ = ready(lock_timeout=None)
    rotate(kr)
    assert kr._lock_timeout == sealing.DEFAULT_LOCK_TIMEOUT


def test_development_store_is_refused_unless_allowed():
    class Dev(FakeStore):
        is_production_grade = False

    with pytest.raises(SealingConfigError):
        SealKeyring.from_secret_store(Dev(), clock=Clock(), single_process=True)
    SealKeyring.from_secret_store(Dev(), clock=Clock(), allow_development_store=True, single_process=True)
    with pytest.raises(SealingConfigError):
        SecretStoreKeyringStorage(FakeStore(), namespace="", single_process=True)
    with pytest.raises(SealingConfigError):
        SealKeyring(SecretStoreKeyringStorage(FakeStore(), single_process=True), clock=None)


def test_a_store_without_conditional_write_gets_a_host_lock_unless_single_process(tmp_path):
    storage = SecretStoreKeyringStorage(FakeStore(), write_lock_path=str(tmp_path / "w.lock"), lock_timeout=0.2)
    assert storage.native_conditional_write is False and storage._write_lock_path == str(tmp_path / "w.lock")
    assert SecretStoreKeyringStorage(FakeStore(), single_process=True)._write_lock_path is None
    from agentic_os._platform import locks
    kr = SealKeyring(storage, clock=Clock(), lock_timeout=0.2)
    with locks.file_lock(str(tmp_path / "w.lock")):
        with pytest.raises(SealingError) as e:
            kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.LOCK_UNAVAILABLE
    assert kr.initialise(create_if_missing=True).generation == 1


# ── the construction, pinned ──────────────────────────────────────────────────────────────────────────

KAT_KID = "eb8edd84fa70bad0"
KAT_MAC_BYTES = "967e59dcd37af5b1cda715da77ed21c597341d782884562df48d497af76414a1"
KAT_MAC_JSON = "020aa14c23903b4f33776bf03acad9ce7530e523f3555d5f76713e3154ab4df9"


def test_known_answer_vector_pins_the_seal_construction():
    """The seal format must not drift across releases, or seals stored before an upgrade stop verifying after it. The
    per-domain key and the MAC input both bind the domain; the MAC input also binds the payload kind."""
    import hashlib
    import hmac as _h
    material = bytes(range(32))
    kid = sealing._kid_for(material)
    assert kid == _h.new(material, b"agentic-os/seal/v1\x00kid", hashlib.sha256).hexdigest()[:16] == KAT_KID
    dkey = _h.new(material, b"agentic-os/seal/v1\x00domain\x00" + D_RETAIL.encode(), hashlib.sha256).digest()
    for kind, body, want in ((b"bytes", b"payload", KAT_MAC_BYTES), (b"json", b'{"a":1}', KAT_MAC_JSON)):
        msg = b"\x00".join((b"agentic-os/seal/v1", b"mac", kid.encode(), D_RETAIL.encode(), kind, body))
        assert _h.new(dkey, msg, hashlib.sha256).hexdigest() == want
        assert sealing._mac(material, kid, D_RETAIL, kind, body) == want


# ── no key material anywhere ──────────────────────────────────────────────────────────────────────────

def _material_forms(store):
    out = []
    for k in blob(store)["keys"]:
        if k["key"]:
            raw = base64.b64decode(k["key"])
            out += [k["key"], raw.hex(), repr(raw), str(list(raw))]
    return out


def _everything_about(exc: BaseException) -> str:
    """str, repr and args along the whole cause/context chain, plus the traceback with every frame's locals."""
    parts, seen, todo = [], set(), [exc]
    while todo:
        e = todo.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        parts += [str(e), repr(e), repr(e.args)]
        todo += [e.__cause__, e.__context__]
    parts.append("".join(traceback.TracebackException.from_exception(exc, capture_locals=True).format()))
    return "\n".join(parts)


def _refusal(fn):
    try:
        fn()
    except SealingError as e:
        return e.reason, _everything_about(e)
    return None


def test_no_key_material_in_errors_reprs_status_or_frame_locals():
    kr, store, clock = ready()
    clock.step(days=1)
    rotate(kr)
    forms = _material_forms(store)
    assert len(forms) == 8
    seen = [repr(kr), repr(kr._storage), repr(kr.status()), str(kr.status()), repr(kr.seal(D_RETAIL, PAYLOAD)),
            repr(kr.verify(D_RETAIL, PAYLOAD, kr.seal(D_RETAIL, PAYLOAD), clock.t)), repr(kr._load()),
            repr(kr._load().current)]
    good = dict(store.backing)
    reasons = set()

    def capture(fn):
        got = _refusal(fn)            # formatted in a frame that holds no reference to what was collected so far
        if got:
            reasons.add(got[0])
            seen.append(got[1])

    capture(lambda: kr.rotate(principal=operator(), expected_kid="0" * 16))
    capture(lambda: kr.rotate(principal=None, expected_kid=kr.status().current_kid))
    capture(lambda: kr.seal("BAD", PAYLOAD))
    capture(lambda: kr.seal(D_RETAIL, "str"))
    doc = blob(store)
    for bad in [json.dumps(doc).encode()[:-3], json.dumps(dict(doc, v=9)).encode(),
                json.dumps(dict(doc, keys=[dict(k, retired_at=None) for k in doc["keys"]])).encode(),
                json.dumps(dict(doc, generation=0)).encode()]:
        store.backing[KEY] = bad
        capture(lambda: kr.seal(D_RETAIL, PAYLOAD))
        capture(kr.initialise)
        capture(kr.status)
        capture(lambda: rotate(kr))
    store.backing.update(good)
    store.fail_read = SecretAccessError("decrypt failed for " + forms[0])
    capture(lambda: kr.seal(D_RETAIL, PAYLOAD))
    store.fail_read = None
    store.fail_write = OSError(forms[1])
    capture(lambda: rotate(kr))
    store.fail_write = None
    stale = dict(store.backing)

    class Racing(FakeStore):
        def put(self, **kw):
            super().put(**kw)
            self.backing.update(stale)

    capture(lambda: rotate(make(store=Racing(store.backing), clock=clock)[0]))
    text = "\n".join(seen)
    assert {Reason.KEYRING_CORRUPT, Reason.KEYRING_UNREADABLE, Reason.WRITE_FAILED, Reason.ROTATION_CONFLICT,
            Reason.NOT_AUTHORISED, Reason.INVALID_DOMAIN, Reason.INVALID_PAYLOAD} <= reasons
    for f in forms:
        assert f not in text


def test_a_sealing_key_cannot_be_pickled():
    import pickle
    kr, _, _ = ready()
    with pytest.raises(TypeError):
        pickle.dumps(kr._load().current)


# ── round 3: creation is explicit, the store root is never created, absence is typed ──────────────────

def test_a_normal_boot_never_creates_a_keyring():
    kr, store, _ = make()
    for call in (kr.initialise, lambda: kr.initialise(create_if_missing=False)):
        with pytest.raises(SealingError) as e:
            call()
        assert e.value.reason == Reason.KEYRING_MISSING and "create_if_missing" in str(e.value)
    assert store.backing == {}
    for bad in (1, "yes", None):
        with pytest.raises(SealingError) as e:
            kr.initialise(create_if_missing=bad)
        assert e.value.reason == Reason.CONFIG_INVALID and store.backing == {}
    st = kr.initialise(create_if_missing=True)
    assert st.generation == 1 and kr.initialise() == st           # an existing keyring needs no flag


def test_a_missing_or_mistyped_root_never_gets_a_keyring(tmp_path):
    real = tmp_path / "secrets"
    real.mkdir()
    a = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(real), key=b"m" * 32), clock=Clock())
    s = a.initialise(create_if_missing=True) and a.seal(D_RETAIL, PAYLOAD)
    for wrong in (tmp_path / "not-mounted" / "secrets", tmp_path / "secrtes"):   # an unmounted volume, a typo
        b = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(wrong), key=b"m" * 32), clock=Clock())
        with pytest.raises(SealingError) as e:
            b.initialise()                                        # a normal boot: missing, nothing created
        assert e.value.reason == Reason.KEYRING_MISSING
        with pytest.raises(SealingError) as e:
            b.initialise(create_if_missing=True)                  # even when asked to create: the root must exist
        assert e.value.reason == Reason.CONFIG_INVALID and not wrong.exists()
        assert b.verify(D_RETAIL, PAYLOAD, s, T0).reason == Reason.KEYRING_MISSING
    assert a.verify(D_RETAIL, PAYLOAD, s, T0).ok is True


def test_put_if_refuses_a_missing_root_and_makes_the_namespace_private(tmp_path):
    from agentic_os.secrets.stores import SecretStoreConfigError
    gone = tmp_path / "gone"
    store = EncryptedFileSecretStore(str(gone), key=b"m" * 32)
    with pytest.raises(SecretStoreConfigError):
        store.put_if(namespace="ns", path="p", value=b"v", expected=None)
    assert not gone.exists()
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    store.put_if(namespace="ns", path="p", value=b"v", expected=None)
    assert (tmp_path / "ns").stat().st_mode & 0o077 == 0
    for bad in (0, -1, "30", float("nan")):
        with pytest.raises(SecretAccessError):
            store.put_if(namespace="ns", path="q", value=b"v", expected=None, timeout=bad)


def test_a_dev_file_store_with_a_missing_root_is_refused_before_any_write(tmp_path):
    gone = tmp_path / "gone"
    kr = SealKeyring(SecretStoreKeyringStorage(WindowsSafeFileSecretStore(str(gone)), allow_development_store=True),
                     clock=Clock())
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.CONFIG_INVALID and not gone.exists()


def test_vault_absent_on_a_fresh_path_is_missing_without_the_flag():
    store, t = _vault()
    kr = SealKeyring.from_secret_store(store, clock=Clock())
    with pytest.raises(SealingError) as e:
        kr.initialise()
    assert e.value.reason == Reason.KEYRING_MISSING and t.posts == []
    assert kr.verify(D_RETAIL, PAYLOAD, {"kid": "0" * 16, "mac": "0" * 64}, T0).reason == Reason.KEYRING_MISSING


def test_a_store_without_a_reliable_absence_signal_never_creates_a_keyring():
    class NoSignal(FakeStore):
        reliable_absence = False

    kr, store, _ = make(store=NoSignal())
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.CONFIG_INVALID and store.backing == {}


def test_keepassxc_absence_is_never_decided_by_error_text(tmp_path):
    from agentic_os.secrets.keepassxc import KeePassXCSecretStore
    for err in ("Error while reading the database: key file /keys/k.keyx not found",
                "Error: Could not find entry with path agentic-os-sealing/keyring", "Error: not found"):
        store = KeePassXCSecretStore("/db/v.kdbx", key_file="/keys/k.keyx", runner=lambda a, s, err=err: (1, "", err))
        with pytest.raises(SecretAccessError) as e:
            store._read(SecretRef(provider="keepassxc", namespace=sealing.DEFAULT_NAMESPACE, path=sealing.DEFAULT_PATH))
        assert not isinstance(e.value, SecretNotFoundError)
        assert store.reliable_absence is False
        kr = SealKeyring.from_secret_store(store, clock=Clock(), write_lock_path=str(tmp_path / "kp.lock"))
        with pytest.raises(SealingError) as e2:
            kr.initialise(create_if_missing=True)
        assert e2.value.reason == Reason.KEYRING_UNREADABLE
    assert not (tmp_path / "kp.lock").exists()                    # nothing was written, so no lock was taken


# ── round 3: the host lock never depends on the caller's environment ──────────────────────────────────

def test_a_store_without_conditional_write_needs_an_explicit_shared_lock(tmp_path, monkeypatch):
    with pytest.raises(SealingConfigError):
        SealKeyring.from_secret_store(FakeStore(), clock=Clock())
    with pytest.raises(SealingConfigError):
        SealKeyring.from_secret_store(WindowsSafeFileSecretStore(str(tmp_path)), clock=Clock(),
                                      allow_development_store=True)
    for bad in ("relative.lock", "", 5, b"/abs.lock"):
        with pytest.raises(SealingConfigError):
            SealKeyring.from_secret_store(FakeStore(), clock=Clock(), write_lock_path=bad)
        with pytest.raises(SealingConfigError):
            make(lock_path=bad)
    with pytest.raises(SealingConfigError):
        SecretStoreKeyringStorage(FakeStore())                    # no directory of its own, no lock path
    locks = set()
    for home in ("a", "b"):                                       # the derived lock ignores HOME and the state dir
        monkeypatch.setenv("HOME", str(tmp_path / ("home-" + home)))
        monkeypatch.setenv("AGENTIC_OS_STATE_DIR", str(tmp_path / ("state-" + home)))
        st = SecretStoreKeyringStorage(WindowsSafeFileSecretStore(str(tmp_path / "store")), allow_development_store=True)
        locks.add(st._write_lock_path)
    (lock,) = locks
    assert lock.startswith(str(tmp_path / "store") + os.sep) and not os.path.exists(lock)


@pytest.mark.parametrize("bad", [5, "", "a\x00b", "x" * 257, None])
def test_an_invalid_namespace_or_path_is_config_invalid(bad):
    for kw in ({"namespace": bad}, {"path": bad}):
        with pytest.raises(SealingConfigError) as e:
            SecretStoreKeyringStorage(FakeStore(), single_process=True, **kw)
        assert e.value.reason == Reason.CONFIG_INVALID


def test_a_verify_only_process_builds_with_a_read_only_home_and_writes_fail_typed(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root ignores modes")
    ro = tmp_path / "ro"
    ro.mkdir()
    kr0, store, clock = ready()
    s = kr0.seal(D_RETAIL, PAYLOAD)
    os.chmod(ro, 0o500)
    try:
        kr = SealKeyring.from_secret_store(FakeStore(store.backing), clock=clock, principal_verifier=ISSUER,
                                           write_lock_path=str(ro / "sealing" / "keyring.lock"))
        assert not (ro / "sealing").exists()                       # construction creates nothing
        assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t).ok is True
        clock.step(days=1)
        with pytest.raises(SealingError) as e:
            rotate(kr)
        assert e.value.reason == Reason.CONFIG_INVALID            # persistent: retrying would never succeed
    finally:
        os.chmod(ro, 0o700)


def test_contention_on_the_emulated_write_lock_is_lock_unavailable(tmp_path):
    kr, _, clock = make(single_process=False, write_lock_path=str(tmp_path / "w.lock"), lock_timeout=0.2)
    kr.initialise(create_if_missing=True)
    clock.step(days=1)
    held = sealing._process_lock("write:" + kr._storage.location)
    held.acquire()
    try:
        with pytest.raises(SealingError) as e:
            rotate(kr)
    finally:
        held.release()
    assert e.value.reason == Reason.LOCK_UNAVAILABLE
    from agentic_os._platform import locks
    with locks.file_lock(str(tmp_path / "w.lock")):
        with pytest.raises(SealingError) as e:
            rotate(kr)
    assert e.value.reason == Reason.LOCK_UNAVAILABLE
    assert rotate(kr).generation == 2


def test_the_dev_file_store_replaces_atomically(tmp_path):
    store = WindowsSafeFileSecretStore(str(tmp_path))
    store.put(namespace="ns", path="p", value=b"one")
    target = tmp_path / "ns" / "p"
    before = os.stat(target).st_ino
    store.put(namespace="ns", path="p", value=b"two")
    assert os.stat(target).st_ino != before                      # a new file replaced it; nothing was truncated
    assert store._read(SecretRef(provider="file", namespace="ns", path="p")) == b"two"
    assert target.stat().st_mode & 0o077 == 0 and (tmp_path / "ns").stat().st_mode & 0o077 == 0
    assert [p.name for p in (tmp_path / "ns").iterdir()] == ["p"]  # no temp file left behind


# ── round 3: Vault ────────────────────────────────────────────────────────────────────────────────────

def test_vault_put_if_needs_an_int_version_in_the_write_response():
    from agentic_os.secrets.stores import SecretStoreConfigError
    for resp in ({}, {"data": {}}, {"data": {"version": "1"}}, {"data": {"version": True}}, {"data": {"version": 0}},
                 None, []):
        store = VaultSecretStore(addr="http://v.example.invalid", token="t", transport=lambda *a, r=resp: r)
        with pytest.raises(SecretStoreConfigError):
            store.put_if(namespace="n", path="p", value=b"x", expected=None)
    store, t = _vault()
    from agentic_os.secrets.stores import SecretUsageError
    for bad in ("０", "３", "01", "-1", "0", " 1", "1 ", 1, "1" * 19):   # only an ASCII positive int
        with pytest.raises(SecretUsageError):
            store.put_if(namespace="n", path="p", value=b"x", expected=bad)
    assert t.posts == []


@pytest.mark.parametrize("preflight", [True, False])
def test_a_vault_kv1_mount_is_refused_and_no_seal_is_ever_made(preflight):
    t = FakeVault(kv=1, preflight=preflight)
    store = VaultSecretStore(addr="http://vault.example.invalid:8200", token="t", transport=t)
    kr = SealKeyring.from_secret_store(store, clock=Clock())
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.CONFIG_INVALID
    assert len(t.posts) == (0 if preflight else 1)               # without the preflight the write response decides
    for call in (kr.initialise, lambda: kr.initialise(create_if_missing=True), lambda: kr.seal(D_RETAIL, PAYLOAD)):
        with pytest.raises(SealingError) as e:
            call()
        assert e.value.reason == Reason.CONFIG_INVALID
    assert kr.verify(D_RETAIL, PAYLOAD, {"kid": "0" * 16, "mac": "0" * 64}, T0).reason == Reason.CONFIG_INVALID
    assert len(t.posts) == (0 if preflight else 1)


@pytest.mark.parametrize("err", [urllib.error.HTTPError("u", 403, "denied", {}, None),
                                 urllib.error.HTTPError("u", 500, "boom", {}, None), urllib.error.URLError("down")])
def test_a_vault_write_error_is_write_failed_never_a_conflict(err):
    store, t = _vault()
    kr = SealKeyring.from_secret_store(store, clock=Clock(), principal_verifier=ISSUER)
    kr.initialise(create_if_missing=True)
    kr._clock.t += timedelta(days=1)
    t.fail_post = err
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.WRITE_FAILED and kr.status().generation == 1

    def other_writer(url):                                        # even when the version also moved meanwhile
        version, value = t.data[url]
        t.data[url] = (version + 1, value)
    t.before_post = other_writer
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.WRITE_FAILED


def test_a_vault_400_that_is_not_a_version_mismatch_is_write_failed():
    store, t = _vault()
    kr = SealKeyring.from_secret_store(store, clock=Clock(), principal_verifier=ISSUER)
    kr.initialise(create_if_missing=True)
    kr._clock.t += timedelta(days=1)
    t.fail_post = urllib.error.HTTPError("u", 400, "check-and-set parameter did not match", {}, None)   # text lies
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.WRITE_FAILED                   # the re-read shows the version still matches
    t.fail_post = None

    def other_writer(url):
        version, value = t.data[url]
        t.data[url] = (version + 1, value)
    t.before_post = other_writer
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.ROTATION_CONFLICT


def test_a_deleted_vault_keyring_is_reported_and_never_recreated():
    store, t = _vault()
    kr = SealKeyring.from_secret_store(store, clock=Clock())
    kr.initialise(create_if_missing=True)
    s = kr.seal(D_RETAIL, PAYLOAD)
    url = next(iter(t.data))
    t.deleted.add(url)                                             # `vault kv delete`: data 404, metadata kept
    writes = len(t.posts)
    for call in (kr.initialise, lambda: kr.initialise(create_if_missing=True), kr.status):
        with pytest.raises(SealingError) as e:
            call()
        assert e.value.reason == Reason.KEYRING_MISSING and "DELETED" in str(e.value) and "undelete" in str(e.value)
    assert len(t.posts) == writes and kr.verify(D_RETAIL, PAYLOAD, s, T0).reason == Reason.KEYRING_MISSING
    t.deleted.discard(url)                                         # `vault kv undelete`
    assert kr.verify(D_RETAIL, PAYLOAD, s, T0).ok is True


def test_a_vault_create_over_a_deleted_version_is_typed_deleted():
    from agentic_os.secrets.stores import SecretDeletedError
    store, t = _vault()
    store.put_if(namespace="n", path="p", value=b"v", expected=None)
    t.deleted.add(store._url("data", "n", "p"))
    with pytest.raises(SecretDeletedError):
        store.put_if(namespace="n", path="p", value=b"w", expected=None)
    with pytest.raises(SecretDeletedError):
        store.read_versioned(SecretRef(provider="vault", namespace="n", path="p"))


# ── round 3: what a write that landed reports ─────────────────────────────────────────────────────────

def test_a_rotation_that_landed_and_was_then_superseded_reports_success():
    kr, store, clock = ready()
    first = kr.status().current_kid
    clock.step(days=1)
    other, _, _ = make(store=FakeStore(store.backing), clock=clock)
    other._storage.location = "another-process:" + other._storage.location
    orig = kr._storage.save

    def save_then_superseded(blob):
        orig(blob)
        rotate(other)
    kr._storage.save = save_then_superseded
    st = kr.rotate(principal=operator(), expected_kid=first)      # it was written: not a conflict
    assert st.generation == 3 and len(st.keys) == 3
    ours = [k for k in st.keys if k.kid not in (first, st.current_kid)]
    assert len(ours) == 1 and ours[0].retired_at is not None and ours[0].rotated_by == "op-1"


def test_a_write_that_did_not_land_is_a_conflict():
    kr, store, _ = ready()
    stale = dict(store.backing)

    class Lost(FakeStore):
        def put(self, **kw):
            super().put(**kw)
            self.backing.update(stale)                            # someone restored the old record

    kr2, _, _ = make(store=Lost(store.backing), clock=kr._clock)
    with pytest.raises(SealingError) as e:
        rotate(kr2)
    assert e.value.reason == Reason.ROTATION_CONFLICT


# ── round 3: fail closed on internal errors, pinned limits ───────────────────────────────────────────

def test_an_internal_error_in_verify_is_refused(monkeypatch):
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)

    def boom(*a, **k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(sealing, "_mac", boom)
    v = kr.verify(D_RETAIL, PAYLOAD, s, clock.t)
    assert v.ok is False and v.reason == Reason.INTERNAL_ERROR and bool(v) is False
    with pytest.raises(SealingError) as e:
        kr.seal(D_RETAIL, PAYLOAD)
    assert e.value.reason == Reason.INTERNAL_ERROR
    assert e.value.__cause__ is None and e.value.__context__ is None


def _nested(n, kind):
    v: object = 1
    for _ in range(n):
        v = {"a": v} if kind == "map" else [v]
    return v if kind == "map" else {"a": v}


@pytest.mark.parametrize("kind", ["map", "list"])
def test_nesting_is_accepted_to_exactly_64_levels(kind):
    kr, _, clock = ready()
    ok = _nested(sealing._MAX_DEPTH if kind == "map" else sealing._MAX_DEPTH - 1, kind)
    assert kr.verify(D_RETAIL, ok, kr.seal(D_RETAIL, ok), clock.t).ok is True
    too_deep = _nested(sealing._MAX_DEPTH + 1 if kind == "map" else sealing._MAX_DEPTH, kind)
    with pytest.raises(SealingError) as e:
        kr.seal(D_RETAIL, too_deep)
    assert e.value.reason == Reason.INVALID_PAYLOAD
    assert sealing._MAX_DEPTH == 64


@pytest.mark.parametrize("answer", [1, "yes", [True], object(), None, False])
def test_a_verifier_answer_that_is_not_exactly_true_refuses(answer):
    class Verifier:
        def verify(self, p):
            return answer

    kr, _, clock = ready(principal_verifier=Verifier())
    clock.step(days=1)
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.NOT_AUTHORISED


def test_the_legacy_absence_match_is_exact():
    class Sub(SecretAccessError):
        pass
    assert sealing._is_absent(SecretAccessError("secret not found"))
    assert sealing._is_absent(SecretNotFoundError("anything"))
    for e in (Sub("secret not found"), SecretAccessError("secret not found: x"), SecretAccessError("KMS key not found"),
              KeyError("secret not found"), FileNotFoundError()):
        assert not sealing._is_absent(e), e


@pytest.mark.parametrize("field,value", [("rotated_by", 5), ("rotated_by", ""), ("rotated_by", "x" * 257),
                                         ("rotated_by", ["op"]), ("key", "padding-missing"), ("key", "newline"),
                                         ("key", "leading-space")])
def test_record_fields_are_parsed_strictly(field, value):
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    doc = blob(store)
    if field == "key":
        good = doc["keys"][0]["key"]
        value = {"padding-missing": good.rstrip("="), "newline": good[:8] + "\n" + good[8:],
                 "leading-space": " " + good}[value]
    doc["keys"][0][field] = value
    put_blob(store, doc)
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t).reason == Reason.KEYRING_CORRUPT


def test_the_public_seal_path_matches_the_known_answer_vector():
    material = bytes(range(32))
    ring = sealing._Ring(1, (sealing._Key(KAT_KID, T0, None, material, "kernel-bootstrap"),))
    kr, store, clock = make()
    put_blob(store, sealing._dump(ring))
    assert kr.seal(D_RETAIL, {"a": 1}) == Seal(KAT_KID, KAT_MAC_JSON)
    assert kr.seal(D_RETAIL, b"payload") == Seal(KAT_KID, KAT_MAC_BYTES)
    assert kr.verify(D_RETAIL, {"a": 1}, {"kid": KAT_KID, "mac": KAT_MAC_JSON}, clock.t).ok is True


# ── round 3: put_if's lock ────────────────────────────────────────────────────────────────────────────

def test_put_if_waits_for_its_lock_and_refuses_when_it_cannot_take_it(tmp_path):
    from agentic_os._platform import locks
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    ref = SecretRef(provider="encrypted-file", namespace="ns", path="p")
    store.put_if(namespace="ns", path="p", value=b"1", expected=None)
    _, token = store.read_versioned(ref)
    lock = str(tmp_path / "ns" / "p.enc.lock")
    from agentic_os.secrets.stores import SecretLockUnavailableError
    with locks.file_lock(lock):
        with pytest.raises(SecretLockUnavailableError) as e:
            store.put_if(namespace="ns", path="p", value=b"2", expected=token, timeout=0.2)
        assert not isinstance(e.value, SecretWriteConflictError)
    assert store.read_versioned(ref)[0] == b"1"
    os.unlink(lock)
    (tmp_path / "ns" / "victim").write_text("x")
    os.symlink(tmp_path / "ns" / "victim", lock)                  # a planted symlink is never followed
    from agentic_os.secrets.stores import SecretStoreConfigError
    with pytest.raises(SecretStoreConfigError):
        store.put_if(namespace="ns", path="p", value=b"2", expected=token, timeout=0.2)
    assert (tmp_path / "ns" / "victim").read_text() == "x" and store.read_versioned(ref)[0] == b"1"


def test_the_keyring_passes_its_lock_timeout_to_put_if(tmp_path):
    import time as _time
    from agentic_os._platform import locks
    kr = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32), clock=Clock(),
                                       principal_verifier=ISSUER, lock_timeout=0.2)
    kr.initialise(create_if_missing=True)
    kr._clock.t += timedelta(days=1)
    lock = str(tmp_path / sealing.DEFAULT_NAMESPACE / (sealing.DEFAULT_PATH + ".enc.lock"))
    with locks.file_lock(lock):
        t0 = _time.monotonic()
        with pytest.raises(SealingError) as e:
            rotate(kr)
        assert _time.monotonic() - t0 < 5
    assert e.value.reason == Reason.LOCK_UNAVAILABLE and kr.status().generation == 1


# ── round 3: what an error path exposes ──────────────────────────────────────────────────────────────

def _material_in_frames(exc, materials):
    """Kernel frames reachable from ``exc``'s traceback and its cause/context chain, walked through tuples, lists and
    dataclass fields (what an attribute-walking reporter would record)."""
    hits = []

    def walk(v, depth, where):
        if depth > 4:
            return
        if isinstance(v, (bytes, bytearray)) and any(m in bytes(v) for m in materials):
            hits.append(where)
        elif isinstance(v, str) and any(m.hex() in v or base64.b64encode(m).decode() in v for m in materials):
            hits.append(where)
        elif isinstance(v, (tuple, list)):
            for i, x in enumerate(v):
                walk(x, depth + 1, f"{where}[{i}]")
        elif hasattr(v, "__dataclass_fields__"):
            for f in v.__dataclass_fields__:
                walk(getattr(v, f, None), depth + 1, f"{where}.{f}")
    seen, todo = set(), [exc]
    while todo:
        e = todo.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        todo += [e.__cause__, e.__context__]
        for frame, _ in traceback.walk_tb(e.__traceback__):
            if "agentic_os" in frame.f_code.co_filename:
                for k, v in frame.f_locals.items():
                    walk(v, 0, f"{frame.f_code.co_name}:{k}")
    return hits


def _raised(fn):
    try:
        fn()
    except SealingError as e:
        return e
    raise AssertionError("did not raise")


def test_error_paths_reach_no_key_material_through_frames_or_chains():
    kr, store, clock = ready()
    materials = [k.material for k in kr._load().keys]
    clock.step(days=1)
    errors = []
    store.fail_write = OSError("disk full")
    errors.append(_raised(lambda: rotate(kr)))                                    # write_failed
    store.fail_write = None
    errors.append(_raised(lambda: kr.rotate(principal=operator(), expected_kid="0" * 16)))    # rotation_conflict
    clock.t = T0 - timedelta(days=1)
    errors.append(_raised(lambda: kr.seal(D_RETAIL, PAYLOAD)))                    # invalid_time in seal
    errors.append(_raised(lambda: rotate(kr)))                                    # invalid_time in rotate
    assert [e.reason for e in errors] == [Reason.WRITE_FAILED, Reason.ROTATION_CONFLICT, Reason.INVALID_TIME,
                                          Reason.INVALID_TIME]
    for e in errors:
        assert e.__cause__ is None and e.__context__ is None
        names = [f.f_code.co_name for f, _ in traceback.walk_tb(e.__traceback__)]
        assert names[-1] == "_guard" and not {"_rotate", "_seal", "_save", "_load"} & set(names), names
        assert not _material_in_frames(e, materials)


def test_a_native_write_over_a_newer_generation_is_refused_and_writes_nothing(tmp_path):
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    kr = SealKeyring.from_secret_store(store, clock=Clock(), principal_verifier=ISSUER)
    kr.initialise(create_if_missing=True)
    stale_view = kr._load()                                   # this writer read generation 1 ...
    kr._clock.t += timedelta(days=1)
    rotate(kr)
    rotate(kr)                                                # ... the record is now generation 3
    target = tmp_path / sealing.DEFAULT_NAMESPACE / (sealing.DEFAULT_PATH + ".enc")
    before = target.read_bytes()
    k = stale_view.current
    competing = sealing._Ring(2, (sealing._Key(k.kid, k.created_at, kr._clock.t, k.material),
                                  kr._new_key(kr._clock.t, {k.kid}, "op-1")))
    with pytest.raises(SealingError) as e:
        kr._save(competing)
    assert e.value.reason == Reason.ROTATION_CONFLICT and target.read_bytes() == before



_HOLDER = textwrap.dedent(r'''
    import os, sys, time
    sys.path.insert(0, os.environ["SEAL_TEST_REPO"])
    from agentic_os._platform import locks
    lock, ready = sys.argv[1:3]
    with locks.file_lock(lock):
        open(ready, "w").close()
        time.sleep(60)                                  # killed by the test once it has seen the refusal
''')


def test_contention_on_the_encrypted_store_lock_is_lock_unavailable(tmp_path):
    """Two holders of the native ``.enc.lock``: another process holds it, so the keyring's write is lock_unavailable
    (hold and retry), never write_failed, and nothing is written. Once the holder is gone the same rotation succeeds."""
    import time as _time
    root = tmp_path / "store"
    root.mkdir()
    kr = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(root), key=b"m" * 32), clock=Clock(),
                                       principal_verifier=ISSUER, lock_timeout=0.3)
    kr.initialise(create_if_missing=True)
    kr._clock.t += timedelta(days=1)
    lock = str(root / sealing.DEFAULT_NAMESPACE / (sealing.DEFAULT_PATH + ".enc.lock"))
    script, ready = tmp_path / "holder.py", tmp_path / "ready"
    script.write_text(_HOLDER)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "LANG": "C.UTF-8",
           "SEAL_TEST_REPO": _REPO}
    holder = subprocess.Popen([sys.executable, str(script), lock, str(ready)], env=env, cwd=str(tmp_path))
    try:
        deadline = _time.time() + 30
        while not ready.exists() and _time.time() < deadline:
            _time.sleep(0.01)
        assert ready.exists()
        with pytest.raises(SealingError) as e:
            rotate(kr)
        assert e.value.reason == Reason.LOCK_UNAVAILABLE and kr.status().generation == 1
    finally:
        holder.kill()
        holder.wait(timeout=30)
    assert rotate(kr).generation == 2


def test_a_rotation_landing_while_sealing_is_not_a_clock_error():
    """The keyring is read before the clock: a rotation by another writer that lands just before the read makes a key
    created before the clock reading this seal then takes, so the seal succeeds with the new key."""
    class Ticking:
        def __init__(self):
            self.t = T0

        def __call__(self):
            self.t += timedelta(seconds=1)
            return self.t

    clock = Ticking()
    kr, store, _ = ready(clock=clock)
    other, _, _ = make(store=FakeStore(store.backing), clock=clock)
    other._storage.location = "another-process:" + other._storage.location
    orig = kr._storage.load
    fired = []

    def load_after_a_rotation():
        if not fired:
            fired.append(1)
            other.rotate(principal=operator(), expected_kid=other.status().current_kid)
        return orig()
    kr._storage.load = load_after_a_rotation
    s = kr.seal(D_RETAIL, PAYLOAD)
    assert fired and s.kid == kr.status().current_kid and kr.verify(D_RETAIL, PAYLOAD, s, clock()).ok is True



# ── follow-ups: a lock that can never be taken is a configuration problem, not contention ─────────────

def _enc_keyring(root, **kw):
    kr = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(root), key=b"m" * 32), clock=Clock(),
                                       principal_verifier=ISSUER, lock_timeout=0.3, **kw)
    kr.initialise(create_if_missing=True)
    kr._clock.t += timedelta(days=1)
    return kr


def _native_lock(root):
    return root / sealing.DEFAULT_NAMESPACE / (sealing.DEFAULT_PATH + ".enc.lock")


def _no_root():
    if os.geteuid() == 0:
        pytest.skip("root ignores modes")


def test_a_symlinked_native_lock_is_config_invalid_not_retry(tmp_path):
    kr = _enc_keyring(tmp_path)
    lock = _native_lock(tmp_path)
    if lock.exists():
        lock.unlink()
    victim = tmp_path / "victim"
    victim.write_text("x")
    os.symlink(victim, lock)
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.CONFIG_INVALID and "lock" in str(e.value)
    assert victim.read_text() == "x" and kr.status().generation == 1


def test_a_read_only_namespace_directory_is_config_invalid_not_retry(tmp_path):
    _no_root()
    kr = _enc_keyring(tmp_path)
    lock = _native_lock(tmp_path)
    if lock.exists():
        lock.unlink()
    ns = tmp_path / sealing.DEFAULT_NAMESPACE
    os.chmod(ns, 0o500)
    try:
        with pytest.raises(SealingError) as e:
            rotate(kr)
        assert e.value.reason == Reason.CONFIG_INVALID
    finally:
        os.chmod(ns, 0o700)
    assert kr.status().generation == 1


def test_an_unopenable_native_lock_file_is_config_invalid_not_retry(tmp_path):
    _no_root()
    kr = _enc_keyring(tmp_path)
    lock = _native_lock(tmp_path)
    lock.touch()
    os.chmod(lock, 0)                                            # EACCES on open
    try:
        with pytest.raises(SealingError) as e:
            rotate(kr)
        assert e.value.reason == Reason.CONFIG_INVALID
    finally:
        os.chmod(lock, 0o600)
    assert rotate(kr).generation == 2


def test_put_if_lock_errors_are_typed_by_cause(tmp_path):
    from agentic_os._platform import locks
    from agentic_os.secrets.stores import SecretLockUnavailableError, SecretStoreConfigError
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    store.put_if(namespace="ns", path="p", value=b"1", expected=None)
    _, token = store.read_versioned(SecretRef(provider="encrypted-file", namespace="ns", path="p"))
    lock = tmp_path / "ns" / "p.enc.lock"
    with locks.file_lock(str(lock)):                             # contention: retry later is safe
        with pytest.raises(SecretLockUnavailableError):
            store.put_if(namespace="ns", path="p", value=b"2", expected=token, timeout=0.2)
    lock.unlink()
    os.symlink(tmp_path / "elsewhere", lock)                     # persistent: never "retry later"
    with pytest.raises(SecretStoreConfigError) as e:
        store.put_if(namespace="ns", path="p", value=b"2", expected=token, timeout=0.2)
    assert not isinstance(e.value, SecretLockUnavailableError)
    assert store.read_versioned(SecretRef(provider="encrypted-file", namespace="ns", path="p"))[0] == b"1"


@pytest.mark.parametrize("raised,typed,reason", [
    ("unavailable", "SecretStoreConfigError", Reason.CONFIG_INVALID),       # no file lock on this platform: persistent
    ("eio", "SecretAccessError", Reason.WRITE_FAILED),                      # any other OSError: a failure, not "busy"
])
def test_other_lock_failures_are_typed_by_cause(tmp_path, monkeypatch, raised, typed, reason):
    import errno as _errno
    from agentic_os._platform import locks
    from agentic_os.secrets import stores
    exc = locks.LockUnavailable("no lock") if raised == "unavailable" else OSError(_errno.EIO, "I/O error")
    store = EncryptedFileSecretStore(str(tmp_path / "enc"), key=b"m" * 32)
    (tmp_path / "enc").mkdir()
    kr = SealKeyring.from_secret_store(store, clock=Clock(), lock_timeout=0.2)
    kr2, fake, _ = make(single_process=False, write_lock_path=str(tmp_path / "w.lock"), lock_timeout=0.2)

    def broken(*a, **kw):
        raise exc
    monkeypatch.setattr(locks, "file_lock", broken)
    with pytest.raises(SecretAccessError) as e:
        store.put_if(namespace="ns", path="p", value=b"1", expected=None, timeout=0.2)
    assert type(e.value).__name__ == typed and not isinstance(e.value, stores.SecretLockUnavailableError)
    for k in (kr, kr2):
        with pytest.raises(SealingError) as e:
            k.initialise(create_if_missing=True)
        assert e.value.reason == reason
    assert fake.backing == {} and not (tmp_path / "enc" / sealing.DEFAULT_NAMESPACE /
                                       (sealing.DEFAULT_PATH + ".enc")).exists()


def test_a_namespace_directory_that_cannot_be_created_is_a_config_error(tmp_path):
    _no_root()
    from agentic_os.secrets.stores import SecretStoreConfigError
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    os.chmod(tmp_path, 0o500)
    try:
        with pytest.raises(SecretStoreConfigError):
            store.put_if(namespace="ns", path="p", value=b"1", expected=None, timeout=0.2)
    finally:
        os.chmod(tmp_path, 0o700)
    assert not (tmp_path / "ns").exists()


def test_an_emulated_lock_that_cannot_be_used_is_config_invalid(tmp_path):
    _no_root()
    victim = tmp_path / "victim"
    victim.write_text("x")
    link = tmp_path / "w.lock"
    os.symlink(victim, link)
    kr, _, clock = make(single_process=False, write_lock_path=str(link), lock_timeout=0.2)
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.CONFIG_INVALID and victim.read_text() == "x"
    ro = tmp_path / "ro"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        kr2, store2, _ = make(single_process=False, write_lock_path=str(ro / "sub" / "w.lock"), lock_timeout=0.2)
        with pytest.raises(SealingError) as e:
            kr2.initialise(create_if_missing=True)
        assert e.value.reason == Reason.CONFIG_INVALID and store2.backing == {}
        kr3, store3, _ = make(single_process=False, write_lock_path=str(ro / "w.lock"), lock_timeout=0.2)
        with pytest.raises(SealingError) as e:
            kr3.initialise(create_if_missing=True)
        assert e.value.reason == Reason.CONFIG_INVALID and store3.backing == {}
    finally:
        os.chmod(ro, 0o700)


def test_initialise_waits_for_another_process_holding_the_native_lock(tmp_path):
    """A second process holds the native ``.enc.lock`` while the keyring is first created: initialise is
    lock_unavailable (hold and retry), nothing is created, and the same call succeeds once the holder is gone."""
    import time as _time
    root = tmp_path / "store"
    (root / sealing.DEFAULT_NAMESPACE).mkdir(parents=True)
    kr = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(root), key=b"m" * 32), clock=Clock(),
                                       lock_timeout=0.3)
    script, ready_file = tmp_path / "holder.py", tmp_path / "ready"
    script.write_text(_HOLDER)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "LANG": "C.UTF-8",
           "SEAL_TEST_REPO": _REPO}
    holder = subprocess.Popen([sys.executable, str(script), str(_native_lock(root)), str(ready_file)], env=env,
                              cwd=str(tmp_path))
    try:
        deadline = _time.time() + 30
        while not ready_file.exists() and _time.time() < deadline:
            _time.sleep(0.01)
        assert ready_file.exists()
        with pytest.raises(SealingError) as e:
            kr.initialise(create_if_missing=True)
        assert e.value.reason == Reason.LOCK_UNAVAILABLE
        assert not (root / sealing.DEFAULT_NAMESPACE / (sealing.DEFAULT_PATH + ".enc")).exists()
    finally:
        holder.kill()
        holder.wait(timeout=30)
    assert kr.initialise(create_if_missing=True).generation == 1


def test_lock_unavailable_is_never_absence_or_conflict():
    from agentic_os.secrets.stores import (SecretDeletedError, SecretLockUnavailableError, SecretStoreConfigError,
                                           SecretUsageError)
    e = SecretLockUnavailableError("busy")
    assert isinstance(e, SecretAccessError)
    for other in (SecretNotFoundError, SecretWriteConflictError, SecretDeletedError, SecretStoreConfigError,
                  SecretUsageError):
        assert not isinstance(e, other) and not issubclass(other, SecretLockUnavailableError)
    assert SecretLockUnavailableError.__mro__[1] is SecretAccessError
    assert sealing._is_absent(e) is False


# ── follow-ups: crash leftovers, misuse, non-atomic dev stores ────────────────────────────────────────

def test_a_stale_temp_file_from_a_crash_is_removed_only_when_it_is_old_and_ours(tmp_path):
    import time as _time
    kr = _enc_keyring(tmp_path)
    ns = tmp_path / sealing.DEFAULT_NAMESPACE
    base = sealing.DEFAULT_PATH + ".enc"
    old = _time.time() - 3600
    stale = ns / (base + ".a1b2c3d4.tmp")                       # what a SIGKILL during atomic_write leaves
    fresh = ns / (base + ".e5f6g7h8.tmp")                       # a writer may be using it right now
    recent = ns / (base + ".i9j0k1l2.tmp")                      # older than the lock timeout, younger than the floor
    others = [ns / (base + ".tmp"), ns / ("other.enc.a1b2c3d4.tmp"), ns / (base + ".a1b2c3d4.tmp.keep"),
              ns / (base + ".a1-b2.tmp"), ns / (base + ".a1-b2c3d.tmp"), ns / (base + ".abc.tmp"),
              ns / (base + ".Q1W2E3R4.tmp")]
    for p in [stale, fresh, recent] + others:
        p.write_bytes(b"partial")
        os.chmod(p, 0o600)
    for p in [stale] + others:
        os.utime(p, (old, old))
    os.utime(recent, (_time.time() - 30, _time.time() - 30))
    link = ns / (base + ".deadbeef.tmp")                         # a symlink with the pattern is never followed or removed
    os.symlink(tmp_path / "keepme", link)
    (tmp_path / "keepme").write_text("x")
    os.utime(tmp_path / "keepme", (old, old))
    os.utime(link, (old, old), follow_symlinks=False)
    rotate(kr)
    assert not stale.exists()
    assert fresh.exists() and recent.exists() and all(p.exists() for p in others) and os.path.islink(link)
    assert (tmp_path / "keepme").read_text() == "x"


def test_a_malformed_vault_expected_token_is_misuse_not_a_conflict():
    from agentic_os.secrets.stores import SecretUsageError
    store, t = _vault()
    for bad in ("０", "01", "-1", "0", " 1", "1" * 19, 1, b"1"):
        with pytest.raises(SecretUsageError) as e:
            store.put_if(namespace="n", path="p", value=b"x", expected=bad)
        assert not isinstance(e.value, SecretWriteConflictError) and isinstance(e.value, ValueError)
    for bad in (0, -1, "30", float("nan"), float("inf")):
        with pytest.raises(SecretUsageError):
            store.put_if(namespace="n", path="p", value=b"x", expected=None, timeout=bad)
    assert t.posts == []


def test_a_non_atomic_dev_store_is_refused_for_sealing(tmp_path):
    from runtime_contracts.secrets_local.store import FileSecretStore
    for build in (lambda: SealKeyring.from_secret_store(FileSecretStore(str(tmp_path)), clock=Clock(),
                                                        allow_development_store=True, single_process=True),
                  lambda: SecretStoreKeyringStorage(FileSecretStore(str(tmp_path)), allow_development_store=True,
                                                    single_process=True)):
        with pytest.raises(SealingConfigError) as e:
            build()
        assert e.value.reason == Reason.CONFIG_INVALID and "atomic" in str(e.value)
    SealKeyring.from_secret_store(WindowsSafeFileSecretStore(str(tmp_path)), clock=Clock(),
                                  allow_development_store=True, single_process=True)


# ── follow-ups: the low mutant gaps from the retail review ────────────────────────────────────────────

@pytest.mark.parametrize("raised,reason", [(sealing.KeyringDeleted("x"), Reason.KEYRING_MISSING),
                                           (sealing.KeyringMisconfigured("x"), Reason.CONFIG_INVALID)])
def test_a_store_problem_found_at_write_time_keeps_its_reason(raised, reason):
    kr, store, clock = ready()
    clock.step(days=1)

    def save(blob):
        raise raised
    kr._storage.save = save
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == reason and kr.status().generation == 1


def test_save_refuses_a_blob_that_is_not_a_keyring_record():
    kr, store, _ = ready()
    before = dict(store.backing)
    for blob in (b"not json", b"{}", json.dumps({"generation": 0}).encode(), json.dumps({"generation": True}).encode(),
                 json.dumps({"generation": -3}).encode()):
        with pytest.raises(sealing.KeyringConflict):
            kr._storage.save(blob)
    assert store.backing == before
    assert sealing._generation_of(json.dumps({"generation": 0}).encode()) == -1


def test_a_vault_keyring_removed_between_read_and_write_is_a_conflict():
    store, t = _vault()
    kr = SealKeyring.from_secret_store(store, clock=Clock(), principal_verifier=ISSUER)
    kr.initialise(create_if_missing=True)
    kr._clock.t += timedelta(days=1)

    def remove(url):
        t.data.pop(url)                                          # `vault kv metadata delete` between read and write
    t.before_post = remove
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.ROTATION_CONFLICT


def test_an_unexplained_vault_400_on_create_is_write_failed():
    store, t = _vault()
    kr = SealKeyring.from_secret_store(store, clock=Clock())
    t.fail_post = urllib.error.HTTPError("u", 400, "check-and-set parameter did not match", {}, None)
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.WRITE_FAILED and t.data == {}


# ── review of the follow-ups: each cause pinned on its own ───────────────────────────────────────────

_CONFIG_ERRNOS = ["ELOOP", "EMLINK", "EACCES", "EPERM", "EROFS", "ENOTDIR", "EISDIR", "ENAMETOOLONG", "ENOENT"]
_TRANSIENT_ERRNOS = [n for n in ("EIO", "ENOSPC", "EMFILE", "ENFILE", "ENOLCK", "ESTALE", "ETIMEDOUT", "EBUSY", "EAGAIN",
                                 "EINTR") if hasattr(__import__("errno"), n)]


@pytest.mark.parametrize("name", _CONFIG_ERRNOS)
def test_each_lock_error_that_never_passes_is_a_config_error(name):
    import errno as _errno
    from agentic_os.secrets import stores
    e = stores.lock_failure(OSError(getattr(_errno, name), "x"))
    assert type(e) is stores.SecretStoreConfigError and name in str(e)
    assert sealing._lock_error(OSError(getattr(_errno, name), "x"), "the keyring lock file").reason == \
        Reason.CONFIG_INVALID


@pytest.mark.parametrize("name", _TRANSIENT_ERRNOS)
def test_any_other_lock_open_error_is_a_plain_failure_not_busy_and_not_config(name):
    import errno as _errno
    from agentic_os.secrets import stores
    e = stores.lock_failure(OSError(getattr(_errno, name), "x"))
    assert type(e) is SecretAccessError
    assert sealing._lock_error(OSError(getattr(_errno, name), "x"), "the keyring lock file").reason == \
        Reason.WRITE_FAILED


@pytest.mark.parametrize("winerror,busy", [(5, True), (32, True), (33, True), (2, False), (None, False)])
def test_a_windows_sharing_or_lock_violation_is_contention_not_config(monkeypatch, winerror, busy):
    import errno as _errno
    from agentic_os._platform import files
    from agentic_os.secrets import stores
    monkeypatch.setattr(files, "_WINDOWS", True)
    e = PermissionError(_errno.EACCES, "x")
    if winerror is not None:
        e.winerror = winerror
    typed = stores.lock_failure(e)
    assert type(typed) is (stores.SecretLockUnavailableError if busy else stores.SecretStoreConfigError)
    assert sealing._lock_error(e, "the keyring lock file").reason == \
        (Reason.LOCK_UNAVAILABLE if busy else Reason.CONFIG_INVALID)


def test_a_lock_path_whose_directory_is_missing_is_config_invalid(tmp_path):
    kr, store, _ = make(lock_path=str(tmp_path / "missing" / "keyring.lock"), lock_timeout=0.2)
    with pytest.raises(SealingError) as e:
        kr.initialise(create_if_missing=True)
    assert e.value.reason == Reason.CONFIG_INVALID and store.backing == {}
    assert not (tmp_path / "missing").exists()                  # lock_path's directory is never created


def test_a_read_only_namespace_directory_is_config_invalid_with_the_lock_file_present(tmp_path):
    """The usual production case: the lock file exists after the first write, so taking the lock works and the write
    itself cannot create its temp file. Still config_invalid, and nothing is written."""
    _no_root()
    kr = _enc_keyring(tmp_path)
    lock = _native_lock(tmp_path)
    assert lock.exists()
    ns = tmp_path / sealing.DEFAULT_NAMESPACE
    target = ns / (sealing.DEFAULT_PATH + ".enc")
    before = target.read_bytes()
    os.chmod(ns, 0o500)
    try:
        with pytest.raises(SealingError) as e:
            rotate(kr)
        assert e.value.reason == Reason.CONFIG_INVALID
        from agentic_os.secrets.stores import SecretStoreConfigError
        store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
        _, token = store.read_versioned(SecretRef(provider="encrypted-file", namespace=sealing.DEFAULT_NAMESPACE,
                                                  path=sealing.DEFAULT_PATH))
        with pytest.raises(SecretStoreConfigError):
            store.put_if(namespace=sealing.DEFAULT_NAMESPACE, path=sealing.DEFAULT_PATH, value=b"x", expected=token,
                         timeout=0.2)
    finally:
        os.chmod(ns, 0o700)
    assert target.read_bytes() == before and kr.status().generation == 1
    assert rotate(kr).generation == 2


def test_any_other_error_writing_the_secret_stays_a_plain_failure(tmp_path, monkeypatch):
    import errno as _errno
    from agentic_os._platform import files
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)

    def full(path, data):
        raise OSError(_errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(files, "atomic_write", full)
    with pytest.raises(OSError) as e:
        store.put_if(namespace="ns", path="p", value=b"1", expected=None, timeout=0.2)
    assert not isinstance(e.value, SecretAccessError)
    monkeypatch.setattr(files, "_WINDOWS", True)

    def shared(path, data):
        err = PermissionError(_errno.EACCES, "x")
        err.winerror = 32
        raise err
    monkeypatch.setattr(files, "atomic_write", shared)
    with pytest.raises(PermissionError):
        store.put_if(namespace="ns", path="p", value=b"1", expected=None, timeout=0.2)


def _old_temp(ns, name, age):
    import time as _time
    p = ns / name
    p.write_bytes(b"partial")
    os.chmod(p, 0o600)
    os.utime(p, (_time.time() - age, _time.time() - age))
    return p


def test_a_failure_cleaning_up_temps_never_fails_the_write(tmp_path, monkeypatch):
    from agentic_os.secrets import stores
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    ref = SecretRef(provider="encrypted-file", namespace="ns", path="p")
    store.put_if(namespace="ns", path="p", value=b"1", expected=None)
    stale = _old_temp(tmp_path / "ns", "p.enc.a1b2c3d4.tmp", 3600)
    real_scandir, real_unlink = os.scandir, os.unlink

    def no_scandir(path):
        raise PermissionError(13, "denied")
    monkeypatch.setattr(stores.os, "scandir", no_scandir)
    store.put_if(namespace="ns", path="p", value=b"2", expected=store.read_versioned(ref)[1])
    assert store.read_versioned(ref)[0] == b"2" and stale.exists()
    monkeypatch.setattr(stores.os, "scandir", real_scandir)

    def no_unlink(path, *a, **kw):
        if str(path).endswith(".tmp"):
            raise PermissionError(13, "denied")
        return real_unlink(path, *a, **kw)
    monkeypatch.setattr(stores.os, "unlink", no_unlink)
    store.put_if(namespace="ns", path="p", value=b"3", expected=store.read_versioned(ref)[1])
    assert store.read_versioned(ref)[0] == b"3" and stale.exists()


def test_temp_cleanup_runs_while_the_lock_is_held(tmp_path, monkeypatch):
    from agentic_os._platform import locks
    from agentic_os.secrets import stores
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    store.put_if(namespace="ns", path="p", value=b"1", expected=None)
    lock = str(tmp_path / "ns" / "p.enc.lock")
    seen = []
    real = stores._remove_stale_temps

    def probe(target, older_than):
        try:
            with locks.file_lock(lock, timeout=0):           # a second open file description: held means it conflicts
                seen.append("free")
        except locks.LockTimeout:
            seen.append("held")
        real(target, older_than)
    monkeypatch.setattr(stores, "_remove_stale_temps", probe)
    store.put_if(namespace="ns", path="p", value=b"2",
                 expected=store.read_versioned(SecretRef(provider="encrypted-file", namespace="ns", path="p"))[1])
    assert seen == ["held"]


def test_temp_cleanup_waits_longer_than_a_long_lock_timeout(tmp_path):
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    store.put_if(namespace="ns", path="p", value=b"1", expected=None)
    ns = tmp_path / "ns"
    younger = _old_temp(ns, "p.enc.k1m2n3p4.tmp", 90)            # past the 60 s floor, within a 120 s lock timeout
    older = _old_temp(ns, "p.enc.q5r6s7t8.tmp", 150)
    underscore = _old_temp(ns, "p.enc.a1_b2c3d.tmp", 3600)       # mkstemp's alphabet includes "_"
    ref = SecretRef(provider="encrypted-file", namespace="ns", path="p")
    store.put_if(namespace="ns", path="p", value=b"2", expected=store.read_versioned(ref)[1], timeout=120)
    assert younger.exists() and not older.exists() and not underscore.exists()

