"""POST /missions/<id>/resume, the findings of the independent review of the route: an operator's pause holds, the grant is recorded
with the principal (approve keeps its own authorization), a failed drive can be retried, a repeat re-reads the owner's authority, and
without a ledger only a side-effecting step with no outcome blocks the resume."""
from __future__ import annotations

import sys
import threading
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from agentic_os.mission.control_auth import Caller                     # noqa: E402
from agentic_os.mission.principal import principal_of_caller            # noqa: E402
from agentic_os.mission.types import MissionState                       # noqa: E402
from tests import test_mission_park_resume as nodes                     # noqa: E402
from tests.test_mission_resume_route import (                           # noqa: E402
    ACME_APPROVER, ADMIN, CONSENT, Jsonl, Service, client, count, hdr, tokens)  # noqa: F401


def _stopped_between_steps(tmp_path, monkeypatch, *, guard=True):
    """A step ran; the process died before the next wave (nothing in flight)."""
    w = nodes.World(tmp_path, monkeypatch, guard=guard)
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
    return w, rt, m


# B1: an operator's pause holds across a restart and a resume
def test_a_suspended_mission_is_not_driven_by_the_resume_route(tmp_path, monkeypatch, tokens):
    w, rt, m = _stopped_between_steps(tmp_path, monkeypatch)
    rt.suspend(m.id, reason="operator halted this mission: suspected bad input", principal=principal_of_caller(Caller()))
    ran = list(w.provider.calls)
    rt = w.boot()
    rt.rehydrate(m.id)
    assert rt._missions[m.id].state is MissionState.PAUSED
    r = client(rt).post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 200 and r.json()["resume"]["state"] == "paused" and "stays paused" in r.json()["resume"]["next"]
    assert w.provider.calls == ran and count(rt, m.id, "MissionResumed") == 0 and count(rt, m.id, "ReplayAuthorized") == 1
    # the operator's own control lifts the hold, under the grant the route opened
    out = rt.resume(m.id, principal=principal_of_caller(Caller()))
    assert out.state is MissionState.SUCCEEDED and w.provider.effects == {"first": 1, "second": 1, "third": 1}


# S1: the grant is recorded with the principal that asked; approve keeps its own authorization (decided: no binding on approve)
def test_the_grant_is_recorded_with_its_principal_and_approve_keeps_its_own_rules(tmp_path, tokens):
    svc = Service(Jsonl(tmp_path))
    rt, mid, node = svc.parked_then_restarted()
    api = client(rt)
    r = api.post(f"/missions/{mid}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 200 and r.json()["resume"]["grant"]["principal_id"] == "admin"
    assert [e.payload["actor"] for e in rt.store.for_mission(mid) if e.type == "ReplayAuthorized"] == ["admin"]
    r = api.post(f"/missions/{mid}/approve", json={"node_id": node}, headers=hdr(ACME_APPROVER))
    assert r.status_code == 200 and r.json()["state"] == "succeeded"
    approvals = [e.payload for e in rt.store.for_mission(mid) if e.type == "ApprovalGranted"]
    assert len(approvals) == 1 and (approvals[0].get("principal") or {}).get("id") == "approver:acme"


# S3: a repeat re-reads the owner's authority
def test_repeat_resume_after_revocation_reports_the_refusal(tmp_path, tokens):
    svc = Service(Jsonl(tmp_path))
    rt, mid, node = svc.parked_then_restarted()
    calls = list(svc.rec.calls)
    api = client(rt)
    assert api.post(f"/missions/{mid}/resume", json={}, headers=hdr(ACME_APPROVER)).status_code == 200
    svc.envelopes.revoke("env-1")
    r = api.post(f"/missions/{mid}/resume", json={}, headers=hdr(ACME_APPROVER))
    assert r.status_code == 403 and "revoked" in r.json()["detail"]
    assert count(rt, mid, "ReplayAuthorized") == 1 and count(rt, mid, "ReplayAuthorizationWithdrawn") == 1
    assert api.post(f"/missions/{mid}/approve", json={"node_id": node}, headers=hdr(ACME_APPROVER)).status_code == 403
    assert svc.rec.calls == calls


# S2: a failed drive withdraws the grant, so asking again drives it
def test_a_failed_drive_can_be_retried_by_resuming_again(tmp_path, monkeypatch, tokens):
    w, rt, m = _stopped_between_steps(tmp_path, monkeypatch)
    rt = w.boot()
    rt.rehydrate(m.id)
    real = rt._run_locked
    boom = {"n": 0}

    def flaky(mid):
        if not boom["n"]:
            boom["n"] += 1
            raise RuntimeError("transient store error while driving")
        return real(mid)
    rt._run_locked = flaky
    api = client(rt)
    r = api.post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 500 and "nothing was sent" in r.json()["detail"] and "asked for again" in r.json()["detail"]
    assert count(rt, m.id, "ReplayAuthorized") == 1 and count(rt, m.id, "ReplayAuthorizationWithdrawn") == 1
    r = api.post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 200 and r.json()["resume"]["granted_now"] is True and r.json()["resume"]["state"] == "succeeded"
    assert w.provider.effects == {"first": 1, "second": 1, "third": 1}


def test_a_drive_that_fails_after_sending_names_the_step_and_a_retry_does_not_send_it_again(tmp_path, monkeypatch, tokens):
    w, rt, m = _stopped_between_steps(tmp_path, monkeypatch)
    ran = list(w.provider.calls)
    rt = w.boot()
    rt.rehydrate(m.id)
    real = rt._execute_wave

    def send_then_fail(*a, **kw):
        real(*a, **kw)
        raise RuntimeError("worker lost after the wave")
    rt._execute_wave = send_then_fail
    api = client(rt)
    r = api.post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    third = next(n.id for n in rt._plans[m.id].graph.nodes if n.capability == "op.third")
    assert r.status_code == 500 and f"step(s) {third} were sent before the failure" in r.json()["detail"]
    assert w.provider.calls == ran + ["third"]
    rt._execute_wave = real
    r = api.post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 200 and r.json()["resume"]["state"] == "succeeded"
    assert w.provider.calls == ran + ["third"] and w.provider.effects == {"first": 1, "second": 1, "third": 1}


# N1: without a ledger, a read-only step with no outcome does not block the resume
def test_without_a_ledger_a_read_only_step_with_no_outcome_does_not_block_the_resume(tmp_path, monkeypatch, tokens):
    from agentic_os.mission.registry import CapabilityRegistry
    from agentic_os.mission.types import CapabilityManifest, CapabilitySpec

    def registry(idempotency=""):               # the step in flight reads: registered read-only, no undo, nothing irreversible
        reg = CapabilityRegistry()
        reg.register(CapabilityManifest("op", [
            CapabilitySpec("op.first", "op", provides=["done1"], side_effecting=True, undo="op.undo"),
            CapabilitySpec("op.second", "op", provides=["done2"]),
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
    rt = w.boot()
    rt.rehydrate(m.id)
    r = client(rt).post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 200 and r.json()["resume"]["state"] == "succeeded"


# control: approvals racing after a resume dispatch the gated step once
def test_resume_then_concurrent_approvals_dispatch_once(tmp_path, tokens):
    svc = Service(Jsonl(tmp_path))
    rt, mid, node = svc.parked_then_restarted()
    api = client(rt)
    assert api.post(f"/missions/{mid}/resume", json={}, headers=hdr(ACME_APPROVER)).status_code == 200
    codes = []
    ts = [threading.Thread(target=lambda: codes.append(api.post(f"/missions/{mid}/approve", json={"node_id": node},
                                                                headers=hdr(ACME_APPROVER)).status_code)) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert svc.rec.calls.count(CONSENT) == 1 and codes.count(200) >= 1 and all(n == 1 for n in Counter(svc.rec.calls).values())


# Round 2: a failed drive answers without the exception's text (it can carry connection details); the server log has it
@pytest.mark.parametrize("exc", ["runtime", "authority_integrity"])
def test_a_failed_drive_does_not_echo_the_exception_text(tmp_path, monkeypatch, tokens, caplog, exc):
    from agentic_os.mission.authority import AuthorityIntegrityError
    w, rt, m = _stopped_between_steps(tmp_path, monkeypatch)
    rt = w.boot()
    rt.rehydrate(m.id)
    secret = "postgresql://svc:synthetic-pw-7f3a@db.internal:5432/aos"
    err = RuntimeError(f"connection to {secret} failed") if exc == "runtime" else AuthorityIntegrityError(f"store {secret} damaged")

    def boom(mid):
        raise err
    rt._run_locked = boom
    with caplog.at_level("ERROR"):
        r = client(rt).post(f"/missions/{m.id}/resume", json={"tenant": "acme"}, headers=hdr(ADMIN))
    assert r.status_code == 500 and type(err).__name__ in r.json()["detail"] and "nothing was sent" in r.json()["detail"]
    assert "synthetic-pw-7f3a" not in r.text and "db.internal" not in r.text
    assert any(rec.exc_info and rec.exc_info[1] is err for rec in caplog.records)          # the full exception is in the server log
    assert count(rt, m.id, "ReplayAuthorizationWithdrawn") == 1


def test_the_withdrawal_is_shown_as_a_replay_event():
    from agentic_os.drilldown.fold import category_of
    assert category_of("ReplayAuthorizationWithdrawn") == category_of("ReplayRefused") == "replay"
