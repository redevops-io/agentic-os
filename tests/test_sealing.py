"""SealKeyring: platform-held, rotating sealing keys (agentic_os.sealing).

Fakes only: an in-memory SecretStore and the AES-GCM EncryptedFileSecretStore over a temp dir with an injected master
key. Nothing here reads the environment, the OS keychain or a real secret.
"""
from __future__ import annotations

import base64
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
from runtime_contracts.protocol.secrets import SecretRef
from runtime_contracts.secrets_local.store import SecretAccessError

from agentic_os import sealing
from agentic_os.mission.principal import PrincipalIssuer
from agentic_os.overlays import Principal
from agentic_os.sealing import (
    DECISION_VALIDITY, DEFAULT_ACCEPT_WINDOW, MIN_ACCEPT_WINDOW, Reason, Seal, SealingConfigError, SealingError,
    SealKeyring, SecretStoreKeyringStorage,
)
from agentic_os.secrets.stores import EncryptedFileSecretStore

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
D_RETAIL = "retail.decision-record"
D_DEAL = "deal-closing.record"
PAYLOAD = {"plan": "pl-1", "amount_minor": 1250, "currency": "EUR"}


class Clock:
    def __init__(self, t: datetime = T0) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def step(self, **kw) -> datetime:
        self.t = self.t + timedelta(**kw)
        return self.t


class FakeStore:
    """An in-memory SecretStore; ``backing`` is shared between instances to model one store across restarts."""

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
            raise SecretAccessError("secret not found") from None

    def put(self, *, namespace, path, value, classifications=(), metadata=None):
        if self.fail_write is not None:
            raise self.fail_write
        self.backing[(namespace, path)] = bytes(value)
        return SecretRef(provider=self.provider, namespace=namespace, path=path, version="1")


ISSUER = PrincipalIssuer("test-auth", key=b"k" * 32)


def operator(roles=("admin",), kind="user", issuer=ISSUER):
    return issuer.issue(Principal(id="op-1", kind=kind, roles=tuple(roles), tenant="*"), method="control-token")


def make(store=None, clock=None, **kw):
    store = store if store is not None else FakeStore()
    clock = clock or Clock()
    kr = SealKeyring.from_secret_store(store, clock=clock, principal_verifier=ISSUER, **kw)
    return kr, store, clock


def ready(**kw):
    kr, store, clock = make(**kw)
    kr.initialise()
    return kr, store, clock


def blob(store) -> dict:
    return json.loads(store.backing[(sealing.DEFAULT_NAMESPACE, sealing.DEFAULT_PATH)])


def put_blob(store, doc) -> None:
    raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    store.backing[(sealing.DEFAULT_NAMESPACE, sealing.DEFAULT_PATH)] = raw


def rotate(kr):
    return kr.rotate(principal=operator(), expected_kid=kr.status().current_kid)


# ── restart ───────────────────────────────────────────────────────────────────────────────────────────

def test_seal_verifies_after_restart_on_the_encrypted_file_store(tmp_path):
    master = b"m" * 32
    clock = Clock()
    kr1 = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(tmp_path), key=master), clock=clock)
    kr1.initialise()
    s = kr1.seal(D_RETAIL, PAYLOAD)
    del kr1
    kr2 = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(tmp_path), key=master), clock=clock)
    assert kr2.verify(D_RETAIL, PAYLOAD, s.as_dict(), clock.step(days=29)).ok
    # the record at rest is ciphertext: the kid is not even visible
    raw = (tmp_path / sealing.DEFAULT_NAMESPACE / (sealing.DEFAULT_PATH + ".enc")).read_bytes()
    assert s.kid.encode() not in raw
    # a restart with the wrong master key cannot read it: every verify is refused
    kr3 = SealKeyring.from_secret_store(EncryptedFileSecretStore(str(tmp_path), key=b"x" * 32), clock=clock)
    assert kr3.verify(D_RETAIL, PAYLOAD, s, clock.t).reason == Reason.KEYRING_UNREADABLE


def test_seal_verifies_after_restart_on_a_shared_store():
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    kr2, _, _ = make(store=FakeStore(store.backing), clock=clock)
    v = kr2.verify(D_RETAIL, PAYLOAD, s, clock.t)
    assert v.ok and v.reason == Reason.OK and v.kid == s.kid and bool(v)


def test_mapping_payload_is_canonical_and_bytes_payloads_work():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, {"b": 2, "a": 1})
    assert kr.verify(D_RETAIL, {"a": 1, "b": 2}, s, clock.t).ok
    sb = kr.seal(D_RETAIL, b"raw bytes")
    assert kr.verify(D_RETAIL, bytearray(b"raw bytes"), sb, clock.t).ok
    assert kr.verify(D_RETAIL, b"raw byteS", sb, clock.t).reason == Reason.MAC_MISMATCH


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
    # new seals use the new key; the old seal still verifies
    assert kr.seal(D_RETAIL, PAYLOAD).kid == st.current_kid
    assert kr.verify(D_RETAIL, PAYLOAD, s, retired_at + DECISION_VALIDITY).ok
    assert kr.verify(D_RETAIL, PAYLOAD, s, retired_at + DEFAULT_ACCEPT_WINDOW).ok          # boundary: inclusive
    late = kr.verify(D_RETAIL, PAYLOAD, s, retired_at + DEFAULT_ACCEPT_WINDOW + timedelta(microseconds=1))
    assert not late and late.reason == Reason.KEY_EXPIRED


def test_two_rotations_inside_thirty_days_keep_the_oldest_in_window_seal():
    kr, _, clock = ready()
    s0 = kr.seal(D_RETAIL, PAYLOAD)                 # day 0, approved plan valid to day 30
    approved_until = clock.t + DECISION_VALIDITY
    clock.step(days=1)
    rotate(kr)
    s1 = kr.seal(D_RETAIL, PAYLOAD)
    clock.step(days=9)
    st = rotate(kr)                                   # second rotation on day 10: the day-0 key is still kept
    assert len(st.keys) == 3 and sum(k.retired_at is None for k in st.keys) == 1
    for at in (clock.t, approved_until):
        assert kr.verify(D_RETAIL, PAYLOAD, s0, at).ok
        assert kr.verify(D_RETAIL, PAYLOAD, s1, at).ok
    # and a third and fourth rotation the same week still keep it
    clock.step(days=1)
    rotate(kr)
    clock.step(days=1)
    rotate(kr)
    assert kr.verify(D_RETAIL, PAYLOAD, s0, approved_until).ok


def test_rotation_erases_material_only_after_the_window():
    kr, store, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    first = s.kid
    clock.step(days=1)
    rotate(kr)
    retired_at = clock.t
    clock.t = retired_at + DEFAULT_ACCEPT_WINDOW                  # exactly at the end: still held
    st = rotate(kr)
    assert {k.kid: k for k in st.keys}[first].material_held
    clock.step(microseconds=1)
    st = rotate(kr)
    info = {k.kid: k for k in st.keys}[first]
    assert not info.material_held and info.retired_at == retired_at
    assert [k["key"] for k in blob(store)["keys"] if k["kid"] == first] == [None]
    v = kr.verify(D_RETAIL, PAYLOAD, s, retired_at)                # even an in-window `at`: no material, refused
    assert v.reason == Reason.KEY_EXPIRED


def test_rotation_needs_the_current_kid_and_an_authorised_operator():
    kr, _, clock = ready()
    cur = kr.status().current_kid
    with pytest.raises(SealingError) as e:
        kr.rotate(principal=operator(), expected_kid="0" * 16)
    assert e.value.reason == Reason.ROTATION_CONFLICT
    forged = PrincipalIssuer("test-auth", key=b"z" * 32)
    for p in (None, Principal("op-1", "user", ("admin",)), operator(roles=("approver",)),
              operator(roles=("admin", "requester")), operator(kind="service"), operator(issuer=forged)):
        with pytest.raises(SealingError) as e:
            kr.rotate(principal=p, expected_kid=cur)
        assert e.value.reason == Reason.NOT_AUTHORISED
    assert kr.status().current_kid == cur
    assert kr.rotate(principal=operator(roles=("operator",)), expected_kid=cur).current_kid != cur


def test_default_verifier_is_the_process_issuer():
    kr = SealKeyring.from_secret_store(FakeStore(), clock=Clock())
    kr.initialise()
    with pytest.raises(SealingError) as e:
        kr.rotate(principal=operator(), expected_kid=kr.status().current_kid)   # issued by another issuer
    assert e.value.reason == Reason.NOT_AUTHORISED


def test_concurrent_rotations_leave_exactly_one_current_key():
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
    stale = dict(store.backing)                       # another writer puts generation 1 back right after our write

    class Racing(FakeStore):
        def put(self, **kw):
            super().put(**kw)
            self.backing.update(stale)

    kr2, _, _ = make(store=Racing(store.backing), clock=clock)
    with pytest.raises(SealingError) as e:
        rotate(kr2)
    assert e.value.reason == Reason.ROTATION_CONFLICT


def test_write_failure_is_refused_without_echo():
    kr, store, _ = ready()
    store.fail_write = OSError("disk full at /secret/place")
    with pytest.raises(SealingError) as e:
        rotate(kr)
    assert e.value.reason == Reason.WRITE_FAILED and "/secret/place" not in str(e.value)


# ── domain separation and seal shape ──────────────────────────────────────────────────────────────────

def test_domain_separation_both_ways():
    kr, _, clock = ready()
    r = kr.seal(D_RETAIL, PAYLOAD)
    d = kr.seal(D_DEAL, PAYLOAD)
    assert r.kid == d.kid and r.mac != d.mac
    assert kr.verify(D_DEAL, PAYLOAD, r, clock.t).reason == Reason.MAC_MISMATCH
    assert kr.verify(D_RETAIL, PAYLOAD, d, clock.t).reason == Reason.MAC_MISMATCH
    assert kr.verify(D_RETAIL, PAYLOAD, r, clock.t).ok and kr.verify(D_DEAL, PAYLOAD, d, clock.t).ok


@pytest.mark.parametrize("domain", ["", "Retail", "a\x00b", "x" * 129, "-lead", None, 7])
def test_invalid_domains_are_refused(domain):
    kr, _, clock = ready()
    with pytest.raises(SealingError) as e:
        kr.seal(domain, PAYLOAD)
    assert e.value.reason == Reason.INVALID_DOMAIN
    good = kr.seal(D_RETAIL, PAYLOAD)
    assert kr.verify(domain, PAYLOAD, good, clock.t).reason == Reason.INVALID_DOMAIN


@pytest.mark.parametrize("payload", ["a string", 12, None, {"x": float("nan")}, {"x": object()}])
def test_invalid_payloads_are_refused(payload):
    kr, _, clock = ready()
    with pytest.raises(SealingError) as e:
        kr.seal(D_RETAIL, payload)
    assert e.value.reason == Reason.INVALID_PAYLOAD
    assert kr.verify(D_RETAIL, payload, kr.seal(D_RETAIL, PAYLOAD), clock.t).reason == Reason.INVALID_PAYLOAD


def test_unknown_kid_and_foreign_keyring():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    v = kr.verify(D_RETAIL, PAYLOAD, Seal("f" * 16, s.mac), clock.t)
    assert v.reason == Reason.UNKNOWN_KID and v.kid == "f" * 16
    other, _, _ = ready()
    assert kr.verify(D_RETAIL, PAYLOAD, other.seal(D_RETAIL, PAYLOAD), clock.t).reason == Reason.UNKNOWN_KID


@pytest.mark.parametrize("bad", [None, "kid:mac", {}, {"kid": "A" * 16, "mac": "0" * 64},
                                 {"kid": "0" * 15, "mac": "0" * 64}, {"kid": "0" * 16, "mac": "0" * 63},
                                 {"kid": "0" * 16, "mac": "G" * 64}, {"kid": 1, "mac": "0" * 64}])
def test_malformed_seals_are_refused(bad):
    kr, _, clock = ready()
    assert kr.verify(D_RETAIL, PAYLOAD, bad, clock.t).reason == Reason.MALFORMED_SEAL


def test_tampered_mac_is_refused():
    kr, _, clock = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    flipped = Seal(s.kid, ("0" if s.mac[0] != "0" else "1") + s.mac[1:])
    assert kr.verify(D_RETAIL, PAYLOAD, flipped, clock.t).reason == Reason.MAC_MISMATCH
    assert kr.verify(D_RETAIL, dict(PAYLOAD, amount_minor=1251), s, clock.t).reason == Reason.MAC_MISMATCH


@pytest.mark.parametrize("at", [None, "2026-01-01T00:00:00+00:00", datetime(2026, 1, 1), 0])
def test_verification_time_must_be_aware(at):
    kr, _, _ = ready()
    s = kr.seal(D_RETAIL, PAYLOAD)
    assert kr.verify(D_RETAIL, PAYLOAD, s, at).reason == Reason.INVALID_TIME


def test_naive_platform_clock_is_refused():
    kr, _, _ = make(clock=lambda: datetime(2026, 1, 1))
    with pytest.raises(SealingError) as e:
        kr.initialise()
    assert e.value.reason == Reason.INVALID_TIME


def test_known_answer_vector_pins_the_seal_construction():
    """The seal format must not drift across releases, or seals stored before an upgrade stop verifying after it.
    Both the per-domain key and the MAC input bind the domain."""
    import hashlib
    import hmac as _h
    material = bytes(range(32))
    kid = sealing._kid_for(material)
    assert kid == _h.new(material, b"agentic-os/seal/v1\x00kid", hashlib.sha256).hexdigest()[:16]
    dkey = _h.new(material, b"agentic-os/seal/v1\x00domain\x00" + D_RETAIL.encode(), hashlib.sha256).digest()
    msg = b"\x00".join((b"agentic-os/seal/v1", b"mac", kid.encode(), D_RETAIL.encode(), b"payload"))
    want = _h.new(dkey, msg, hashlib.sha256).hexdigest()
    assert sealing._mac(material, kid, D_RETAIL, b"payload") == want
    assert (kid, want) == (KAT_KID, KAT_MAC)


KAT_KID = "eb8edd84fa70bad0"
KAT_MAC = "2a8dd7763b494b835e0e67422a1134115e9df0b989ae7abb800482801f249333"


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
        rotate_kid = "0" * 16
        kr.rotate(principal=operator(), expected_kid=rotate_kid)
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
    yield dict(doc, keys=[dict(k0, key=other)])                               # kid does not name the key
    yield dict(doc, keys=[dict(k0, key=base64.b64encode(b"s" * 16).decode())])  # short material
    yield dict(doc, keys=[dict(k0, key="not base64!")])
    yield dict(doc, keys=[dict(k0, key=None)])                                # current key without material
    yield dict(doc, keys=[dict(k0, created_at="2026-01-01T00:00:00")])        # naive date
    yield dict(doc, keys=[dict(k0, created_at="yesterday")])
    yield dict(doc, keys=[dict(k0, kid="ZZ")])
    yield dict(doc, keys=[k0, k0])                                            # duplicate kid
    yield dict(doc, keys=[dict(k0, retired_at="2026-01-01T00:00:00+00:00")])  # no current key
    yield dict(doc, keys=[dict(k0, rotated_by=5)])


def test_corrupt_keyring_refuses_every_verify_and_is_never_replaced():
    kr, store, clock = ready()
    clock.step(days=1)
    rotate(kr)                                         # two keys: one retired, one current
    sealed = _several(kr)
    doc = blob(store)
    two_current = dict(doc, keys=[dict(k, retired_at=None) for k in doc["keys"]])
    retired_before_created = dict(doc, keys=[dict(doc["keys"][0], retired_at="2025-01-01T00:00:00+00:00"),
                                             doc["keys"][1]])
    single = dict(doc, keys=[k for k in doc["keys"] if k["retired_at"] is None])
    retired = [k for k in doc["keys"] if k["retired_at"] is not None]
    duplicate_retired = dict(doc, keys=doc["keys"] + retired)
    short = b"s" * 16                                  # short material whose kid is derived correctly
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
        stored = store.backing[(sealing.DEFAULT_NAMESPACE, sealing.DEFAULT_PATH)]
        assert stored == (bad if isinstance(bad, bytes) else json.dumps(bad).encode())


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
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t + w).ok
    assert kr.verify(D_RETAIL, PAYLOAD, s, clock.t + w + timedelta(seconds=1)).reason == Reason.KEY_EXPIRED


def test_development_store_is_refused_unless_allowed():
    class Dev(FakeStore):
        is_production_grade = False

    with pytest.raises(SealingConfigError):
        SealKeyring.from_secret_store(Dev(), clock=Clock())
    SealKeyring.from_secret_store(Dev(), clock=Clock(), allow_development_store=True)
    with pytest.raises(SealingConfigError):
        SecretStoreKeyringStorage(FakeStore(), namespace="")
    with pytest.raises(SealingConfigError):
        SealKeyring(SecretStoreKeyringStorage(FakeStore()), clock=None)


# ── no key material anywhere ──────────────────────────────────────────────────────────────────────────

def _material_forms(store):
    out = []
    for k in blob(store)["keys"]:
        if k["key"]:
            raw = base64.b64decode(k["key"])
            out += [k["key"], raw.hex(), repr(raw), str(list(raw))]
    return out


def test_no_key_material_in_errors_reprs_or_status():
    kr, store, clock = ready()
    clock.step(days=1)
    rotate(kr)
    forms = _material_forms(store)
    assert len(forms) == 8
    seen = [repr(kr), repr(kr._storage), repr(kr.status()), str(kr.status()), repr(kr.seal(D_RETAIL, PAYLOAD)),
            repr(kr.verify(D_RETAIL, PAYLOAD, kr.seal(D_RETAIL, PAYLOAD), clock.t)), repr(kr._load()),
            repr(kr._load().current)]
    good = dict(store.backing)

    def capture(fn):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            chain = e
            while chain is not None:
                seen.extend([str(chain), repr(chain), repr(chain.args)])
                chain = chain.__cause__ or chain.__context__

    capture(lambda: kr.rotate(principal=operator(), expected_kid="0" * 16))
    capture(lambda: kr.rotate(principal=None, expected_kid=kr.status().current_kid))
    capture(lambda: kr.seal("BAD", PAYLOAD))
    capture(lambda: kr.seal(D_RETAIL, "str"))
    doc = blob(store)
    for bad in [json.dumps(doc).encode()[:-3], json.dumps(dict(doc, v=9)).encode(),
                json.dumps(dict(doc, keys=[dict(k, retired_at=None) for k in doc["keys"]])).encode()]:
        store.backing[(sealing.DEFAULT_NAMESPACE, sealing.DEFAULT_PATH)] = bad
        capture(lambda: kr.seal(D_RETAIL, PAYLOAD))
        capture(kr.initialise)
        capture(kr.status)
    store.backing.update(good)
    store.fail_read = SecretAccessError("decrypt failed for " + forms[0])     # even a store that echoes a value
    capture(lambda: kr.seal(D_RETAIL, PAYLOAD))
    store.fail_read = None
    store.fail_write = OSError(forms[1])
    capture(lambda: rotate(kr))
    text = "\n".join(seen)
    assert "keyring_corrupt" in text and "keyring_unreadable" in text and "write_failed" in text
    for f in forms:
        assert f not in text
