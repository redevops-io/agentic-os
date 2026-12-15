"""POST /missions/<id>/resume: a person resumes a mission rebuilt from the log after a restart.

A restart is simulated by a second runtime over the same durable event log (JSONL, DuckDB, and Postgres when
``AGENTIC_OS_TEST_POSTGRES_DSN`` names a throwaway server) and the same authority stores. The rebuilt mission is read-only until a
credential that may approve it resumes it; the grant goes through ``grant_resume``, the owner's authority is read again first, a step
sent with no recorded outcome is parked for reconciliation and never sent again, and a repeat or a race yields one grant."""
from __future__ import annotations

import os
import sys
import threading
from collections import Counter
from contextlib import nullcontext
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from agentic_os.mission.api import CredentialResumeCeiling, build_router                  # noqa: E402
from agentic_os.mission.authority import AuthorityGuard, MemoryEnvelopeStore, MemoryLedger  # noqa: E402
from agentic_os.mission.control_auth import Caller                                       # noqa: E402
from agentic_os.mission.executor import Executor                                         # noqa: E402
from agentic_os.mission.principal import principal_of_caller                             # noqa: E402
from agentic_os.mission.runtime import MissionRuntime, ResumeNotAuthorized, ResumeNotNeeded  # noqa: E402
from agentic_os.mission.store import EventStore                                          # noqa: E402
from agentic_os.mission.types import Budget, MissionState                                # noqa: E402
from tests import test_mission_park_resume as nodes                                      # noqa: E402
from tests.test_execution_authority import CONSENT, GRANTS, NOW, Clock, Recording, envelope  # noqa: E402

DSN = os.environ.get("AGENTIC_OS_TEST_POSTGRES_DSN", "")
ADMIN, ACME, ACME_APPROVER, GLOBEX = "admin-tok-resume", "acme-tok-resume", "acme-appr-resume", "globex-tok-resume"


def hdr(token):
    return {"Authorization": f"Bearer {token}"}


def count(rt, mid, *types):
    return sum(e.type in types for e in rt.store.for_mission(mid))


# ── durable event logs: the restarted process opens the same log ─────────────────────────────────────────────────
class _Opened:
    """Every store a backend opened, closed at teardown (also when the test failed): a Postgres connection left open would make
    later tests that need the event log to themselves refuse."""

    def track(self, store):
        self.__dict__.setdefault("opened", []).append(store)
        return store

    def close_all(self):
        for store in self.__dict__.get("opened", []):
            close = getattr(store, "close", None)
            if close:
                try:
                    close()
                except Exception:  # noqa: BLE001 - already closed by a restart
                    pass


class Jsonl(_Opened):
    def __init__(self, tmp_path):
        self.path = str(tmp_path / "events.jsonl")

    def open(self):
        return self.track(EventStore(self.path))


class Duck(_Opened):
    def __init__(self, tmp_path):
        self.path = str(tmp_path / "events.duckdb")

    def open(self):
        from agentic_os.mission.event_backends import DuckDBEventStore
        return self.track(DuckDBEventStore(self.path))


class Pg(_Opened):
    def __init__(self, tmp_path):
        import uuid

        import psycopg
        self.schema = "t" + uuid.uuid4().hex[:12]
        with psycopg.connect(DSN, autocommit=True) as con:
            con.execute(f"CREATE SCHEMA {self.schema}")
        self.dsn = f"{DSN} options='-c search_path={self.schema}'"

    def open(self):
        from agentic_os.mission.event_backends import PostgresEventStore
        return self.track(PostgresEventStore(self.dsn))

    def drop(self):
        import psycopg

        from agentic_os.mission.event_backends import PostgresEventStore
        with psycopg.connect(DSN, autocommit=True) as con:
            con.execute(f"DROP SCHEMA {self.schema} CASCADE")
            # nothing this test opened may stay connected: later tests (checkpoint adoption) need the event log to themselves
            left = con.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
                               "AND application_name = %s", [PostgresEventStore.APPLICATION]).fetchone()[0]
        assert left == 0, f"{left} event-log connection(s) left open"


class Service:
    """One durable deployment: an event log, an envelope store and a usage ledger that outlive each process."""

    def __init__(self, backend):
        self.backend, self.rec, self.clock = backend, Recording(), Clock()
        self.envelopes, self.ledger = MemoryEnvelopeStore(), MemoryLedger()
        self.envelopes.put(envelope())
        self.stores: list = []

    def boot(self) -> MissionRuntime:
        for s in self.stores:                                  # the previous process is gone
            close = getattr(s, "close", None)
            if close:
                close()
        store = self.backend.open()
        self.stores.append(store)
        guard = AuthorityGuard(self.envelopes, self.ledger, clock=self.clock)
        return MissionRuntime(self.rec.reg, Executor(self.rec), store=store, authority=guard, authority_key=lambda m: "env-1")

    def parked_then_restarted(self):
        """A mission parked at its approval gate; the service restarts and rebuilds it read-only (no service resume configured)."""
        rt = self.boot()
        m = rt.create_mission("Onboard a new customer", policy_refs=GRANTS, template="onboarding", tenant="acme",
                              budget=Budget(usd=100.0))
        rt.run(m.id)
        assert m.state is MissionState.WAITING_HUMAN and rt.repo.pending_human(m.id)["capability"] == CONSENT
        node = rt.repo.pending_human(m.id)["node_id"]
        rt2 = self.boot()
        rt2.rehydrate(m.id)
        assert rt2.is_reconstructed(m.id)
        return rt2, m.id, node


@pytest.fixture(params=[Jsonl, Duck, pytest.param(Pg, marks=pytest.mark.skipif(not DSN, reason="AGENTIC_OS_TEST_POSTGRES_DSN is not set"))],
                ids=["jsonl", "duckdb", "postgres"])
def backend(request, tmp_path):
    b = request.param(tmp_path)
    try:
        yield b
    finally:
        b.close_all()
        if hasattr(b, "drop"):
            b.drop()


@pytest.fixture
def tokens(monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", ADMIN)
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", f"acme={ACME},globex={GLOBEX}")
    monkeypatch.setenv("AGENTIC_OS_APPROVER_TOKENS", f"acme={ACME_APPROVER}")


def client(rt):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(build_router(rt))
    return TestClient(app)


def approver_principal():
    return principal_of_caller(Caller(tenant="acme", role="approver"))


# ── resume, then approve, then the mission completes with no duplicate effect ───────────────────────────────────
def test_restart_resume_approve_completes_with_no_duplicate_effect(backend, tokens):
    svc = Service(backend)
    rt, mid, node = svc.parked_then_restarted()
    before_calls, before_used = list(svc.rec.calls), svc.ledger.used("env-1").get("actions", 0)
    api = client(rt)

    r = api.post(f"/missions/{mid}/approve", json={"node_id": node}, headers=hdr(ACME_APPROVER))
    assert r.status_code == 403 and f"/missions/{mid}/resume" in r.json()["detail"]

    r = api.post(f"/missions/{mid}/resume", json={}, headers=hdr(ACME_APPROVER))
    assert r.status_code == 200, r.text
    rep = r.json()["resume"]
    assert rep["granted_now"] is True and rep["grant"]["principal_id"] == "approver:acme" and rep["grant"]["scope"] == "acme"
    assert rep["state"] == "waiting_human" and rep["waiting_for_approval"] == {"node_id": node, "capability": CONSENT}
    assert node in [s["node_id"] for s in rep["outstanding_steps"]] and rep["completed_steps"]
    assert rep["pending_reconciliation"] == [] and rep["outcome_unknown"] == [] and "approve" in rep["next"]
    assert count(rt, mid, "ReplayAuthorized") == 1 and svc.rec.calls == before_calls        # a grant, nothing dispatched

    again = api.post(f"/missions/{mid}/resume", json={}, headers=hdr(ACME_APPROVER))
    assert again.status_code == 200
    assert {**again.json()["resume"], "granted_now": True} == rep and again.json()["resume"]["granted_now"] is False
    assert count(rt, mid, "ReplayAuthorized") == 1 and svc.rec.calls == before_calls        # a repeat grants and sends nothing

    r = api.post(f"/missions/{mid}/approve", json={"node_id": node}, headers=hdr(ACME_APPROVER))
    assert r.status_code == 200 and r.json()["state"] == "succeeded"
    sent = svc.rec.calls[len(before_calls):]
    assert CONSENT in sent and not set(sent) & set(before_calls)                         # nothing that ran before ran again
    assert all(n == 1 for n in Counter(svc.rec.calls).values())
    assert svc.ledger.used("env-1").get("actions", 0) == before_used + len(sent)         # the ceiling counts on from what was used


def test_a_tenant_credential_resumes_its_own_tenant_s_mission_when_it_has_no_approver(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", ADMIN)
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", f"acme={ACME}")
    monkeypatch.delenv("AGENTIC_OS_APPROVER_TOKENS", raising=False)
    rt, mid, node = Service(Jsonl(tmp_path)).parked_then_restarted()
    api = client(rt)
    r = api.post(f"/missions/{mid}/resume", headers=hdr(ACME))                           # no body: the tenant is the credential's
    assert r.status_code == 200 and r.json()["resume"]["grant"]["principal_id"] == "requester:acme"
    assert api.post(f"/missions/{mid}/approve", json={"node_id": node}, headers=hdr(ACME)).json()["state"] == "succeeded"


# ── who may resume ───────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("headers,body,status", [
    ({}, {}, 401),                                                     # no credential
    (hdr("not-a-token"), {}, 401),                                     # an unknown credential
    (hdr(GLOBEX), {}, 404),                                            # another tenant's credential: no existence leak
    (hdr(ACME), {}, 403),                                              # the requester, where the tenant has its own approver
    (hdr(ACME_APPROVER), {"tenant": "globex"}, 403),                   # a tenant credential naming another tenant
    (hdr(ADMIN), {}, 422),                                             # the admin credential must name the tenant
    (hdr(ADMIN), {"tenant": "globex"}, 403),                           # ... and it must be the mission's
], ids=["missing", "invalid", "other-tenant", "requester", "approver-names-other", "admin-unnamed", "admin-wrong-tenant"])
def test_who_may_resume(tmp_path, tokens, headers, body, status):
    rt, mid, node = Service(Jsonl(tmp_path)).parked_then_restarted()
    api = client(rt)
    assert api.post(f"/missions/{mid}/resume", json=body, headers=headers).status_code == status
    assert count(rt, mid, "ReplayAuthorized") == 0
    assert api.post(f"/missions/{mid}/approve", json={"node_id": node}, headers=hdr(ACME_APPROVER)).status_code == 403


def test_the_admin_credential_naming_the_tenant_resumes(tmp_path, tokens):
    rt, mid, node = Service(Jsonl(tmp_path)).parked_then_restarted()
    r = client(rt).post(f"/missions/{mid}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 200 and r.json()["resume"]["grant"]["principal_id"] == "admin"
    rep = [e.payload for e in rt.store.for_mission(mid) if e.type == "ReplayAuthorized"]
    assert len(rep) == 1 and rep[0]["actor"] == "admin" and rep[0]["scope"] == "acme" and rep[0]["action"] == "resume"


def test_an_unknown_mission_is_404_and_a_live_one_needs_no_resume(tmp_path, tokens):
    svc = Service(Jsonl(tmp_path))
    rt = svc.boot()
    m = rt.create_mission("Onboard a new customer", policy_refs=GRANTS, template="onboarding", tenant="acme", budget=Budget(usd=100.0))
    rt.run(m.id)
    api = client(rt)
    assert api.post("/missions/nope/resume", json={}, headers=hdr(ACME_APPROVER)).status_code == 404
    r = api.post(f"/missions/{m.id}/resume", json={}, headers=hdr(ACME_APPROVER))
    assert r.status_code == 409 and "live in this process" in r.json()["detail"]


# ── the owner's authority is read again before anything new happens ─────────────────────────────────────────────
@pytest.mark.parametrize("how", ["revoked", "tenant_revoked", "expired"])
def test_a_revoked_or_expired_envelope_refuses_the_resume_and_nothing_is_dispatched(tmp_path, tokens, how):
    svc = Service(Jsonl(tmp_path))
    rt, mid, node = svc.parked_then_restarted()
    calls = list(svc.rec.calls)
    if how == "revoked":
        svc.envelopes.revoke("env-1")
    elif how == "tenant_revoked":
        svc.envelopes.revoke_all("acme")
    else:
        svc.clock.t = NOW + 7200
    api = client(rt)
    r = api.post(f"/missions/{mid}/resume", json={}, headers=hdr(ACME_APPROVER))
    assert r.status_code == 403 and ("expired" if how == "expired" else "revoked") in r.json()["detail"]
    refused = [e.payload for e in rt.store.for_mission(mid) if e.type == "ReplayRefused"]
    assert [p["reason"] for p in refused] == ["authority_expired" if how == "expired" else "authority_revoked"]
    assert refused[0]["actor"] == "approver:acme"
    assert count(rt, mid, "ReplayAuthorized", "ApprovalGranted") == 0
    before = count(rt, mid, "NodeDispatched")
    assert api.post(f"/missions/{mid}/approve", json={"node_id": node}, headers=hdr(ACME_APPROVER)).status_code == 403
    assert svc.rec.calls == calls and count(rt, mid, "NodeDispatched") == before and count(rt, mid, "ReplayAuthorized") == 0


def test_revocation_after_the_resume_still_stops_the_approved_step(tmp_path, tokens):
    """The grant is not authority for an effect: the dispatch re-reads the envelope."""
    svc = Service(Jsonl(tmp_path))
    rt, mid, node = svc.parked_then_restarted()
    api = client(rt)
    assert api.post(f"/missions/{mid}/resume", json={}, headers=hdr(ACME_APPROVER)).status_code == 200
    svc.envelopes.revoke("env-1")
    r = api.post(f"/missions/{mid}/approve", json={"node_id": node}, headers=hdr(ACME_APPROVER))
    assert r.status_code == 200 and r.json()["state"] == "failed" and CONSENT not in svc.rec.calls


# ── concurrent resumes: one grant ─────────────────────────────────────────────────────────────────────────────────
class _BarrierLock:
    """The mission's run lock, with both threads held at a barrier immediately before acquiring it: the race is forced, not hoped for."""

    def __init__(self, inner, barrier):
        self.inner, self.barrier, self.local = inner, barrier, threading.local()

    def __enter__(self):
        if not getattr(self.local, "met", False):
            self.local.met = True
            self.barrier.wait(timeout=10)
        return self.inner.__enter__()

    def __exit__(self, *exc):
        return self.inner.__exit__(*exc)


def _race(rt, mid, principals, *, lock_for):
    barrier = threading.Barrier(len(principals))
    real = rt._run_lock
    wrapped = {}
    rt._run_lock = lambda m: wrapped.setdefault(m, lock_for(real(m), barrier))
    out, errors = [], []

    def go(p):
        try:
            out.append(rt.resume_mission(mid, principal=p, ceiling=CredentialResumeCeiling(Caller(tenant="acme", role="approver")),
                                         scope="acme"))
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=go, args=(p,)) for p in principals]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    rt._run_lock = real
    return out, errors


def test_concurrent_resumes_yield_one_grant_and_no_dispatch(tmp_path):
    svc = Service(Jsonl(tmp_path))
    rt, mid, node = svc.parked_then_restarted()
    calls = list(svc.rec.calls)
    out, errors = _race(rt, mid, [approver_principal(), approver_principal()], lock_for=_BarrierLock)
    assert errors == [] and len(out) == 2
    assert sorted(o["granted_now"] for o in out) == [False, True]
    assert count(rt, mid, "ReplayAuthorized") == 1 and svc.rec.calls == calls
    rt.approve(mid, node, "approve", principal=approver_principal())
    assert rt._missions[mid].state is MissionState.SUCCEEDED and all(n == 1 for n in Counter(svc.rec.calls).values())


def test_negative_control_without_the_run_lock_two_grants_are_made(tmp_path):
    """Proves the race test can fail: with the lock removed and both threads held after the repeat check, both grant."""
    svc = Service(Jsonl(tmp_path))
    rt, mid, _node = svc.parked_then_restarted()
    barrier = threading.Barrier(2)
    real_check = rt._check_resume_permission

    def held(*a, **kw):
        real_check(*a, **kw)
        barrier.wait(timeout=10)
    rt._check_resume_permission = held
    out, errors = _race(rt, mid, [approver_principal(), approver_principal()], lock_for=lambda inner, b: nullcontext())
    assert errors == [] and count(rt, mid, "ReplayAuthorized") == 2


# ── a step sent with no recorded outcome is not sent again ──────────────────────────────────────────────────────
def test_a_step_with_an_unknown_outcome_is_parked_for_reconciliation_not_sent_again(tmp_path, monkeypatch, tokens):
    w = nodes.World(tmp_path, monkeypatch)
    rt = w.boot("crash_before_effect")
    m = w.new_mission(rt)
    with pytest.raises(nodes.Crash):
        rt.run(m.id)
    w.provider.calls.clear()
    rt = w.boot()
    rt.rehydrate(m.id)                                                   # the restarted service: read-only, no service resume
    dispatched = count(rt, m.id, "NodeDispatched")
    api = client(rt)
    r = api.post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 200, r.text
    rep = r.json()["resume"]
    assert rep["state"] == "waiting_reconciliation" and [p["capability"] for p in rep["pending_reconciliation"]] == ["op.second"]
    assert "reconcile" in rep["next"] and rep["outcome_unknown"] == []
    assert w.provider.calls == [] and count(rt, m.id, "NodeDispatched") == dispatched     # nothing sent, the first step not rerun
    assert count(rt, m.id, "RedispatchRefused") == 1

    again = api.post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert again.status_code == 200 and again.json()["resume"]["granted_now"] is False and w.provider.calls == []

    r = api.post(f"/missions/{m.id}/reconcile", json=nodes.body(rt, m.id), headers=hdr(ACME_APPROVER))
    assert r.status_code == 200 and r.json()["state"] == "succeeded"
    assert w.provider.calls == ["second", "third"] and w.provider.effects == {"first": 1, "second": 1, "third": 1}


def test_without_an_authority_ledger_a_step_with_an_unknown_outcome_refuses_the_resume(tmp_path, monkeypatch, tokens):
    w = nodes.World(tmp_path, monkeypatch, guard=False)
    rt = w.boot("crash_before_effect")
    m = w.new_mission(rt)
    with pytest.raises(nodes.Crash):
        rt.run(m.id)
    w.provider.calls.clear()
    rt = w.boot()
    rt.rehydrate(m.id)
    r = client(rt).post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 403 and "no recorded outcome" in r.json()["detail"]
    assert w.provider.calls == [] and count(rt, m.id, "ReplayAuthorized") == 0
    assert [e.payload["reason"] for e in rt.store.for_mission(m.id) if e.type == "ReplayRefused"] == ["outcome_unknown_without_ledger"]


@pytest.mark.parametrize("declared", [
    dict(side_effecting=False, undo="op.undo"),
    dict(side_effecting=False, compensation={"supported": True, "capability": "op.undo"}),
    dict(side_effecting=False, irreversible=True),
    dict(side_effecting=False, mission_owned_temporary=True),
])
def test_a_step_declared_not_side_effecting_but_undoable_or_irreversible_is_not_sent_again(tmp_path, monkeypatch, tokens, declared):
    """A step registered side_effecting=False that still declares an undo, compensation support, irreversible or
    mission_owned_temporary says its call changes something: with no ledger and no recorded outcome it is outcome-unknown
    and the resume is refused, as for a side effect, never re-sent."""
    from agentic_os.mission.registry import CapabilityRegistry
    from agentic_os.mission.types import CapabilityManifest, CapabilitySpec

    def registry(idempotency=""):
        reg = CapabilityRegistry()
        reg.register(CapabilityManifest("op", [
            CapabilitySpec("op.first", "op", provides=["done1"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.second", "op", provides=["done2"], **declared),
            CapabilitySpec("op.third", "op", provides=["done3"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.fourth", "op", provides=["done4"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.undo", "op", side_effecting=True)]))
        return reg
    monkeypatch.setattr(nodes, "registry", registry)
    w = nodes.World(tmp_path, monkeypatch, guard=False)
    rt = w.boot("crash_before_effect")
    m = w.new_mission(rt)
    with pytest.raises(nodes.Crash):
        rt.run(m.id)
    w.provider.calls.clear()
    rt = w.boot()
    rt.rehydrate(m.id)
    r = client(rt).post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 403 and "no recorded outcome" in r.json()["detail"]
    assert w.provider.calls == [] and "second" not in w.provider.calls


def test_with_a_ledger_such_a_step_is_parked_for_reconciliation_not_sent_again(tmp_path, monkeypatch, tokens):
    """The same predicate decides the run loop: after a restart, a dispatched step registered side_effecting=False that
    declares an undo is handled as a possible effect (reconciliation), never simply dispatched a second time."""
    from agentic_os.mission.registry import CapabilityRegistry
    from agentic_os.mission.types import CapabilityManifest, CapabilitySpec

    def registry(idempotency=""):
        reg = CapabilityRegistry()
        reg.register(CapabilityManifest("op", [
            CapabilitySpec("op.first", "op", provides=["done1"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.second", "op", provides=["done2"], side_effecting=False, undo="op.undo"),
            CapabilitySpec("op.third", "op", provides=["done3"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.fourth", "op", provides=["done4"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.undo", "op", side_effecting=True)]))
        return reg
    monkeypatch.setattr(nodes, "registry", registry)
    w, mid, rt = nodes.crash_then_restart(tmp_path, monkeypatch, guard=True)
    seen = len(rt.store.for_mission(mid))
    rt.run(mid)
    assert "second" not in w.provider.calls
    assert rt.repo.state(mid) is MissionState.WAITING_RECONCILIATION
    # handled from the log before anything else: never evaluated or authorized for a second dispatch on the way
    trace = [e.type for e in list(rt.store.for_mission(mid))[seen:] if e.payload.get("node_id", "").endswith("_done2")]
    assert trace[:2] == ["RedispatchRefused", "ReconciliationRequired"], trace
    assert "PolicyEvaluated" not in trace and "ScopeAuthorized" not in trace


@pytest.mark.parametrize("declared", [
    dict(side_effecting=False, compensation={"supported": False, "disposition": "PRESERVE", "reversibility": "IRREVERSIBLE"}),
    dict(side_effecting=False, compensation={"supported": False, "reversibility": "IRREVERSIBLE"}),
    dict(side_effecting=False, concurrency_mode="side_effecting"),
    dict(side_effecting=False, concurrency_mode="exclusive"),
])
def test_any_compensation_declaration_or_a_writing_concurrency_mode_is_outcome_unknown(tmp_path, monkeypatch, tokens, declared):
    from agentic_os.mission.registry import CapabilityRegistry
    from agentic_os.mission.types import CapabilityManifest, CapabilitySpec

    def registry(idempotency=""):
        reg = CapabilityRegistry()
        reg.register(CapabilityManifest("op", [
            CapabilitySpec("op.first", "op", provides=["done1"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.second", "op", provides=["done2"], **declared),
            CapabilitySpec("op.third", "op", provides=["done3"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.fourth", "op", provides=["done4"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.undo", "op", side_effecting=True)]))
        return reg
    monkeypatch.setattr(nodes, "registry", registry)
    w = nodes.World(tmp_path, monkeypatch, guard=False)
    rt = w.boot("crash_before_effect")
    m = w.new_mission(rt)
    with pytest.raises(nodes.Crash):
        rt.run(m.id)
    w.provider.calls.clear()
    rt = w.boot()
    rt.rehydrate(m.id)
    r = client(rt).post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 403 and "no recorded outcome" in r.json()["detail"]
    assert w.provider.calls == []


def test_a_rebuilt_mission_with_nothing_pending_is_driven_once(tmp_path, monkeypatch, tokens):
    """Stopped between two steps (no step in flight): the resume continues it; completed steps are not sent again."""
    w = nodes.World(tmp_path, monkeypatch)
    rt = w.boot("ok")
    m = w.new_mission(rt)
    real = rt._execute_wave
    waves = []

    def stop_after_first(*a, **kw):
        if waves:
            raise nodes.Crash()
        waves.append(1)
        return real(*a, **kw)
    rt._execute_wave = stop_after_first
    with pytest.raises(nodes.Crash):
        rt.run(m.id)
    ran = list(w.provider.calls)
    assert ran and "third" not in ran
    rt = w.boot()
    rt.rehydrate(m.id)
    r = client(rt).post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 200 and r.json()["resume"]["state"] == "succeeded" and r.json()["resume"]["outstanding_steps"] == []
    assert w.provider.calls == ran + ["third"] and w.provider.effects == {"first": 1, "second": 1, "third": 1}


# ── the runtime API directly ────────────────────────────────────────────────────────────────────────────────────
def test_runtime_refuses_a_finished_mission_and_a_principal_without_the_permission(tmp_path):
    svc = Service(Jsonl(tmp_path))
    rt, mid, node = svc.parked_then_restarted()
    with pytest.raises(ResumeNotAuthorized):
        rt.resume_mission(mid, principal=approver_principal(), ceiling=CredentialResumeCeiling(Caller(tenant="globex")), scope="acme")
    with pytest.raises(ResumeNotAuthorized):                                 # the scope is the mission's tenant
        rt.resume_mission(mid, principal=approver_principal(), ceiling=CredentialResumeCeiling(Caller()), scope="globex")
    assert count(rt, mid, "ReplayAuthorized") == 0
    rt.resume_mission(mid, principal=approver_principal(), ceiling=CredentialResumeCeiling(Caller()), scope="acme")
    rt.approve(mid, node, "approve")
    with pytest.raises(ResumeNotNeeded):
        rt.resume_mission(mid, principal=approver_principal(), ceiling=CredentialResumeCeiling(Caller()), scope="acme")


def test_the_credential_ceiling_grants_resume_on_its_own_tenant_only():
    acme, admin = CredentialResumeCeiling(Caller(tenant="acme", role="approver")), CredentialResumeCeiling(Caller())
    assert acme.allows(None, "evidence.acme.resume") and not acme.allows(None, "evidence.globex.resume")
    assert admin.allows(None, "evidence.globex.resume")
    for perm in ("evidence.acme.reexecute", "evidence.acme.inspect", "evidence.acme", "evidence", "mission.acme.resume"):
        assert not acme.allows(None, perm) and not admin.allows(None, perm)
