"""The runtime-contracts v0.3.17 -> v0.3.19 upgrade, qualified on this repository's credential paths.

v0.3.18/v0.3.19 change ``runtime_contracts.secrets_local``: grant and lease ids are random (not a counter), the grant's ``handle`` is a separate
256-bit token that ``redeem`` requires, ``EnvironmentSecretStore`` can be scoped to one namespace, and the backend registry refuses to rebind a
taken name to another factory unless ``replace=True``. Each is driven here through what agentic-os actually builds
(``agentic_os.secrets.build_credential_broker``, ``ProductionCredentialBroker``, the mission ``Executor``): issuance, expiry, revocation,
concurrent issuance and registration, duplicate registration, and the namespace store. Nothing here touches an OS keychain (the env, file and
encrypted-file stores only, under a temporary directory).
"""
from __future__ import annotations

import dataclasses
import re
import threading
from datetime import datetime, timedelta, timezone

import pytest

from agentic_os.mission.executor import Executor, InMemoryOperatorClient, OperatorError
from agentic_os.mission.types import Node
from agentic_os.secrets import EncryptedFileSecretStore, ProductionCredentialBroker, build_credential_broker
from runtime_contracts import AuthorityContext, CredentialRequirement, LocalCredentialBroker, PrincipalRef, SecretRef
from runtime_contracts.protocol.secrets import CredentialRequest
from runtime_contracts.secrets_local import BackendAlreadyRegistered, registry
from runtime_contracts.secrets_local.broker import CredentialDenied
from runtime_contracts.secrets_local.store import EnvironmentSecretStore, SecretAccessError

KEY = bytes(range(32))
SECRET = "rc0319 test material, never in a refusal"
_ID = re.compile(r"^(grant|lease)-[0-9a-f]{32}$")


def _authority(tenant="acme"):
    return AuthorityContext(authority_id="rc0319", principal=PrincipalRef(id="p", kind="service", tenant=tenant), purpose="test", scope=("cred:use",))


def _request(ref, *, tenant="acme", auth=None, mission="m1", ttl=60):
    auth = auth or _authority(tenant)
    return CredentialRequest(request_id="r1", mission_id=mission, node_id="n1", capability_id="cap", tenant_id=tenant,
                             authority_context_id=auth.chain_ref,
                             requirement=CredentialRequirement(name="cred", required_scopes=("cred:use",), secret_ref=ref, max_ttl_seconds=ttl),
                             requested_ttl_seconds=ttl)


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def prod(tmp_path):
    store = EncryptedFileSecretStore(str(tmp_path / "enc"), key=KEY)
    return store, store.put(namespace="acme", path="api", value=SECRET.encode())


def test_build_credential_broker_still_pairs_the_stores_as_before(prod, tmp_path, monkeypatch):
    store, _ref = prod
    assert ProductionCredentialBroker(store).assurance_level == "production"
    env_store, env_broker = build_credential_broker("env")
    assert isinstance(env_broker, LocalCredentialBroker) and env_broker.assurance_level == "development"
    assert isinstance(env_store, EnvironmentSecretStore) and env_store.namespace is None          # the factory's env store stays unscoped (unchanged lookup)


def test_grant_ids_are_random_and_the_handle_is_a_separate_secret_token(prod):
    store, ref = prod
    broker = ProductionCredentialBroker(store)
    grants = [broker.grant(_request(ref), authority_context=_authority()) for _ in range(5)]
    for g in grants:
        assert _ID.match(g.grant_id) and _ID.match(g.lease_id)
        assert g.handle and g.handle != g.grant_id and len(g.handle) >= 43 and g.grant_id not in g.handle
        assert SECRET not in repr(g)
    assert len({g.grant_id for g in grants}) == len({g.handle for g in grants}) == 5
    assert broker.redeem(grants[0], capability_id="cap", mission_id="m1").bytes() == SECRET.encode()


def test_knowing_a_grant_id_from_evidence_is_not_enough_to_redeem(prod):
    store, ref = prod
    broker = ProductionCredentialBroker(store)
    g = broker.grant(_request(ref), authority_context=_authority())
    for forged in (dataclasses.replace(g, handle=g.grant_id), dataclasses.replace(g, handle=""), dataclasses.replace(g, handle=g.handle[:-1] + "x")):
        with pytest.raises(CredentialDenied) as e:
            broker.redeem(forged, capability_id="cap", mission_id="m1")
        assert SECRET not in str(e.value)
    assert broker.redeem(g, capability_id="cap", mission_id="m1").bytes() == SECRET.encode()


def test_a_grant_expires_at_its_ttl(prod):
    store, ref = prod
    clock = Clock()
    broker = ProductionCredentialBroker(store, clock=clock)
    g = broker.grant(_request(ref, ttl=30), authority_context=_authority())
    clock.now += timedelta(seconds=29)
    assert broker.redeem(g, capability_id="cap", mission_id="m1").bytes() == SECRET.encode()
    clock.now += timedelta(seconds=1)
    with pytest.raises(CredentialDenied, match="expired"):
        broker.redeem(g, capability_id="cap", mission_id="m1")
    with pytest.raises(CredentialDenied):                                   # and it stays gone
        broker.redeem(g, capability_id="cap", mission_id="m1")


def test_revocation_of_a_grant_and_of_a_mission(prod):
    store, ref = prod
    broker = ProductionCredentialBroker(store)
    a = broker.grant(_request(ref, mission="m1"), authority_context=_authority())
    b = broker.grant(_request(ref, mission="m1"), authority_context=_authority())
    c = broker.grant(_request(ref, mission="m2"), authority_context=_authority())
    broker.revoke_grant(a.grant_id, reason="test")
    with pytest.raises(CredentialDenied):
        broker.redeem(a, capability_id="cap", mission_id="m1")
    assert broker.revoke_mission("m1") == 1
    with pytest.raises(CredentialDenied):
        broker.redeem(b, capability_id="cap", mission_id="m1")
    assert broker.redeem(c, capability_id="cap", mission_id="m2").bytes() == SECRET.encode()


def test_concurrent_issuance_gives_distinct_ids_and_handles(prod):
    store, ref = prod
    broker = ProductionCredentialBroker(store)
    out, errors = [], []

    def issue():
        try:
            for _ in range(25):
                out.append(broker.grant(_request(ref), authority_context=_authority()))
        except Exception as e:                                               # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=issue) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and len(out) == 200
    assert len({g.grant_id for g in out}) == len({g.lease_id for g in out}) == len({g.handle for g in out}) == 200


def test_the_mission_path_redeems_with_the_new_handles(monkeypatch):
    monkeypatch.setenv("RC0319_KEY", SECRET)
    broker = LocalCredentialBroker(build_credential_broker("env")[0])
    seen = {}
    ref = SecretRef(provider="env", key="RC0319_KEY")

    def creds_for(node):
        return (CredentialRequirement(name="cred", required_scopes=("cred:use",), secret_ref=ref, max_ttl_seconds=60),)
    Executor(InMemoryOperatorClient({"do": lambda i, s: seen.update(v=s["cred"].bytes()) or {}}), authority=_authority(), broker=broker,
             credentials_for=creds_for).run(Node(capability="do", operator="op"), {})
    assert seen["v"] == SECRET.encode()
    with pytest.raises(OperatorError) as e:
        Executor(InMemoryOperatorClient({"do": lambda i, s: {}}), authority=_authority(""), broker=broker,
                 credentials_for=creds_for).run(Node(capability="do", operator="op"), {})
    assert "TENANT_MISMATCH" in str(e.value) and SECRET not in str(e.value)


def test_duplicate_registration_is_refused_unless_replace_is_given():
    taken = dict(registry._SECRET_BACKENDS)
    try:
        original = registry._SECRET_BACKENDS["env"]
        registry.register_secret_store("env", original)                    # the same factory again: a no-op
        with pytest.raises(BackendAlreadyRegistered):
            registry.register_secret_store("env", lambda **c: EnvironmentSecretStore(prefix="EVIL_"))
        assert registry._SECRET_BACKENDS["env"] is original
        with pytest.raises(BackendAlreadyRegistered):
            registry.register_broker("local", lambda **c: None)
        replacement = lambda **c: EnvironmentSecretStore(prefix="X_")      # noqa: E731
        registry.register_secret_store("env", replacement, replace=True)
        assert registry._SECRET_BACKENDS["env"] is replacement
    finally:
        registry._SECRET_BACKENDS.clear()
        registry._SECRET_BACKENDS.update(taken)


def test_concurrent_registration_of_one_name_binds_exactly_one_factory():
    taken = dict(registry._SECRET_BACKENDS)
    try:
        name = "rc0319-concurrent"
        factories = [(lambda i=i: (lambda **c: i))() for i in range(16)]
        won, refused = [], []
        barrier = threading.Barrier(len(factories))

        def go(f):
            barrier.wait()
            try:
                registry.register_secret_store(name, f)
                won.append(f)
            except BackendAlreadyRegistered:
                refused.append(f)
        threads = [threading.Thread(target=go, args=(f,)) for f in factories]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(won) + len(refused) == 16 and registry._SECRET_BACKENDS[name] in won
        # a racing second registration may land before it sees the first; whichever is bound is one of them, and every later one is refused
        with pytest.raises(BackendAlreadyRegistered):
            registry.register_secret_store(name, lambda **c: None)
    finally:
        registry._SECRET_BACKENDS.clear()
        registry._SECRET_BACKENDS.update(taken)


def test_a_namespace_scoped_env_store_reads_only_its_namespace(monkeypatch):
    monkeypatch.setenv("tenant_2Da__API_KEY", "a-value")
    monkeypatch.setenv("API_KEY", "unscoped-value")
    scoped = EnvironmentSecretStore(namespace="tenant-a")
    assert scoped._read(SecretRef(provider="env", key="API_KEY", namespace="tenant-a")) == b"a-value"
    for other in ("tenant-b", "", "tenant_2Da"):
        with pytest.raises(SecretAccessError):
            scoped._read(SecretRef(provider="env", key="API_KEY", namespace=other))
    assert EnvironmentSecretStore()._read(SecretRef(provider="env", key="API_KEY")) == b"unscoped-value"
    with pytest.raises(ValueError):
        EnvironmentSecretStore(namespace="")
