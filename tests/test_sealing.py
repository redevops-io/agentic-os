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
    EncryptedFileSecretStore, SecretNotFound, SecretWriteConflict, VaultSecretStore, WindowsSafeFileSecretStore,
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
    absence with the typed ``SecretNotFound``."""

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
            raise SecretNotFound("secret not found") from None

    def put(self, *, namespace, path, value, classifications=(), metadata=None):
        if self.fail_write is not None:
            raise self.fail_write
        self.backing[(namespace, path)] = bytes(value)
        return SecretRef(provider=self.provider, namespace=namespace, path=path, version="1")


class FakeVault:
    """A KV v2 transport: 404 for an absent path, versions, ``options.cas`` (400 on a mismatch), like Vault/OpenBao."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.posts: list = []
        self.fail_get: Exception | None = None
        self.before_post = None

    def __call__(self, method, url, headers, body):
        if method == "GET":
            if self.fail_get is not None:
                raise self.fail_get
            if url not in self.data:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            version, value = self.data[url]
            return {"data": {"data": {"value": value}, "metadata": {"version": version}}}
        doc = json.loads(body)
        self.posts.append(doc)
        if self.before_post is not None:
            hook, self.before_post = self.before_post, None
            hook(url)
        current = self.data.get(url, (0, None))[0]
        cas = (doc.get("options") or {}).get("cas")
        if cas is not None and cas != current:
            raise urllib.error.HTTPError(url, 400, "check-and-set parameter did not match the current version", {}, None)
        self.data[url] = (current + 1, doc["data"]["value"])
        return {"data": {"version": current + 1}}


ISSUER = PrincipalIssuer("test-auth", key=b"k" * 32)


def operator(roles=("admin",), kind="user", issuer=ISSUER, pid="op-1", tenant="*", method="control-token"):
    return issuer.issue(Principal(id=pid, kind=kind, roles=tuple(roles), tenant=tenant), method=method)


def make(store=None, clock=None, **kw):
    store = store if store is not None else FakeStore()
    clock = clock or Clock()
    kw.setdefault("single_process", True)
    kr = SealKeyring.from_secret_store(store, clock=clock, principal_verifier=ISSUER, **kw)
    return kr, store, clock


def ready(**kw):
    kr, store, clock = make(**kw)
    kr.initialise()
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
    kr1.initialise()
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
    kr.initialise()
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

_CHILD = textwrap.dedent(r'''
    import json, os, sys, time
    from datetime import datetime, timezone
    from agentic_os.mission.principal import PrincipalIssuer
    from agentic_os.overlays import Principal
    from agentic_os.sealing import SealKeyring, SealingError, SecretStoreKeyringStorage
    from agentic_os.secrets.stores import EncryptedFileSecretStore, WindowsSafeFileSecretStore

    role, root, mode, expected, gate, backend, wlock = sys.argv[1:8]
    if backend == "encrypted":
        store, extra = EncryptedFileSecretStore(root, key=b"m" * 32), {}
    else:
        store, extra = WindowsSafeFileSecretStore(root), {"allow_development_store": True, "write_lock_path": wlock}

    class Gate(SecretStoreKeyringStorage):
        def save(self, blob):                       # both writers have read the same record before either writes
            open(os.path.join(gate, role), "w").close()
            deadline = time.time() + 30
            while len(os.listdir(gate)) < 2 and time.time() < deadline:
                time.sleep(0.005)
            super().save(blob)

    clock = lambda: datetime(2026, 1, 2, tzinfo=timezone.utc)
    iss = PrincipalIssuer("t", key=b"k" * 32)
    kr = SealKeyring(Gate(store, **extra), clock=clock, principal_verifier=iss)
    out = {}
    try:
        if mode == "rotate":
            p = iss.issue(Principal(id="op-" + role, kind="user", roles=("admin",), tenant="*"), method="control-token")
            out["kid"] = kr.rotate(principal=p, expected_kid=expected).current_kid
        else:
            out["kid"] = kr.initialise().current_kid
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
        return SealKeyring.from_secret_store(WindowsSafeFileSecretStore(store_root), clock=Clock(T0),
                                             allow_development_store=True, write_lock_path=wlock)

    expected = keyring(str(root)).initialise().current_kid if mode == "rotate" else "-"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "LANG": "C.UTF-8",
           "AGENTIC_OS_STATE_DIR": str(tmp_path / "state")}
    procs = {r: subprocess.Popen([sys.executable, str(script), r, str(root), mode, expected, str(gate), backend, wlock],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=str(tmp_path))
             for r in ("A", "B")}
    res = {}
    for r, p in procs.items():
        o, e = p.communicate(timeout=120)
        assert p.returncode == 0, e.decode()[-3000:]
        res[r] = json.loads(o.decode().strip().splitlines()[-1])
    return res, keyring(str(root))


@pytest.mark.parametrize("backend", ["encrypted", "dev-file-host-lock"])
def test_two_processes_rotating_at_once_have_exactly_one_winner(tmp_path, backend):
    res, final = _race(tmp_path, "rotate", backend)
    st = final.status()
    winners = [r for r in res.values() if "kid" in r]
    losers = [r for r in res.values() if "error" in r]
    assert len(winners) == 1 and len(losers) == 1, res
    assert losers[0]["error"] == Reason.ROTATION_CONFLICT
    assert st.generation == 2 and st.current_kid == winners[0]["kid"]
    at = datetime(2026, 1, 3, tzinfo=timezone.utc)
    for role, r in res.items():                               # the loser's instance seals with the winner's key
        assert final.verify(D_RETAIL, {"refund": role}, r["seal"], at).ok is True, res


@pytest.mark.parametrize("backend", ["encrypted", "dev-file-host-lock"])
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
            kr.initialise()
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
                raise SecretNotFound("secret not found")
            return super()._read(ref)

    kr2, _, _ = make(store=Blink(store.backing), clock=clock)
    st = kr2.initialise()                                     # read said "absent"; the create-only write found a record
    assert st.current_kid == s.kid and store.backing == before
    assert kr2.verify(D_RETAIL, PAYLOAD, s, clock.t).ok is True


def test_a_transient_absence_on_the_encrypted_store_never_overwrites(tmp_path):
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    kr = SealKeyring.from_secret_store(store, clock=Clock())
    s = kr.initialise() and kr.seal(D_RETAIL, PAYLOAD)
    target = tmp_path / sealing.DEFAULT_NAMESPACE / (sealing.DEFAULT_PATH + ".enc")
    before = target.read_bytes()

    class Blink(EncryptedFileSecretStore):
        blinks = 1

        def _read(self, ref):
            if self.blinks:
                self.blinks -= 1
                raise SecretNotFound("secret not found")
            return super()._read(ref)

    kr2 = SealKeyring.from_secret_store(Blink(str(tmp_path), key=b"m" * 32), clock=Clock())
    assert kr2.initialise().current_kid == s.kid and target.read_bytes() == before


def test_the_upstream_dev_store_absence_error_is_recognised_only_exactly():
    class Legacy(FakeStore):
        def _read(self, ref):
            if KEY not in self.backing:
                raise SecretAccessError("secret not found")           # runtime_contracts FileSecretStore, exactly
            return super()._read(ref)

    kr, store, _ = make(store=Legacy())
    assert kr.initialise().generation == 1

    class Near(FakeStore):
        def _read(self, ref):
            raise SecretAccessError("secret not found ")

    with pytest.raises(SealingError) as e:
        make(store=Near())[0].initialise()
    assert e.value.reason == Reason.KEYRING_UNREADABLE


def test_encrypted_store_reports_absence_by_type(tmp_path):
    store = EncryptedFileSecretStore(str(tmp_path), key=b"m" * 32)
    ref = SecretRef(provider="encrypted-file", namespace="ns", path="p")
    with pytest.raises(SecretNotFound):
        store._read(ref)
    store.put(namespace="ns", path="p", value=b"v")
    os.chmod(tmp_path / "ns", 0)
    try:
        with pytest.raises(SecretAccessError) as e:
            store._read(ref)
        assert not isinstance(e.value, SecretNotFound)
    finally:
        os.chmod(tmp_path / "ns", 0o700)
    value, token = store.read_versioned(ref)
    assert value == b"v"
    with pytest.raises(SecretWriteConflict):
        store.put_if(namespace="ns", path="p", value=b"w", expected=None)          # create-only over an existing one
    with pytest.raises(SecretWriteConflict):
        store.put_if(namespace="ns", path="p", value=b"w", expected="0" * 64)
    store.put_if(namespace="ns", path="p", value=b"w", expected=token)
    with pytest.raises(SecretWriteConflict):
        store.put_if(namespace="ns", path="p", value=b"x", expected=token)        # the token moved on
    store.put_if(namespace="ns", path="q", value=b"new", expected=None)
    assert store._read(SecretRef(provider="encrypted-file", namespace="ns", path="q")) == b"new"


# ── Vault / OpenBao ───────────────────────────────────────────────────────────────────────────────────

def _vault():
    t = FakeVault()
    return VaultSecretStore(addr="http://vault.example.invalid:8200", token="t", transport=t), t


def test_vault_404_is_absent_and_the_keyring_bootstraps_with_cas_zero():
    store, t = _vault()
    with pytest.raises(SecretNotFound):
        store._read(SecretRef(provider="vault", namespace=sealing.DEFAULT_NAMESPACE, path=sealing.DEFAULT_PATH))
    kr = SealKeyring.from_secret_store(store, clock=Clock())
    assert kr._storage.native_conditional_write is True
    st = kr.initialise()
    assert st.generation == 1 and [p["options"]["cas"] for p in t.posts] == [0]
    s = kr.seal(D_RETAIL, PAYLOAD)
    assert kr.verify(D_RETAIL, PAYLOAD, s, T0).ok is True
    kr.initialise()
    assert len(t.posts) == 1                                  # idempotent: no second write


def test_vault_rotation_is_check_and_set_on_the_version_read():
    store, t = _vault()
    kr = SealKeyring.from_secret_store(store, clock=Clock(), principal_verifier=ISSUER)
    kr.initialise()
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
    kr.initialise()
    cur = kr.status().current_kid
    writes = len(t.posts)

    def other_writer(url):
        version, value = t.data[url]
        t.data[url] = (version + 1, value)

    original = store.read_versioned

    def read_then_race(ref):
        got = original(ref)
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
        kr.initialise()
    assert e.value.reason == Reason.KEYRING_UNREADABLE and t.posts == []
    with pytest.raises(SecretAccessError) as e2:
        store._read(SecretRef(provider="vault", namespace="n", path="p"))
    assert not isinstance(e2.value, SecretNotFound)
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
        kr.initialise()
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
        kr.initialise()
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
        kr.initialise()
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
            kr.initialise()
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
    st = kr.initialise()
    raw = dict(store.backing)
    assert kr.initialise() == st and store.backing == raw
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
        SealKeyring.from_secret_store(Dev(), clock=Clock())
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
            kr.initialise()
    assert e.value.reason == Reason.LOCK_UNAVAILABLE
    assert kr.initialise().generation == 1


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
