"""The control plane's mission service under AGENTIC_OS_PROFILE=production.

The runtime image (``uvicorn agentic_os.control_plane:app``) mounted ``/missions`` through ``build_pilot_runtime``, which never gave the
runtime an authority guard: in production the runtime refused to start whatever was configured, ``/missions`` answered 404, and the log said
to set ``AGENTIC_OS_AUTHORITY_DB`` when it was set. Here the service is built with the durable guard from ``authority_from_env`` (the
Fleet's and the gateway's wiring), a mission created over HTTP carries the authenticated principal its envelope is keyed by, and a
missing durable store is refused with the names of exactly the variables that are missing. Development is unchanged.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentic_os.mission.authority import AuthorityEnvelope, AutonomyBudget, Grant, authority_from_env
from agentic_os.mission.profile import ProfileError, assert_authority
from agentic_os.mission.service import build_pilot_runtime, mount
from tests._service_resume import TEST_SERVICE

ADMIN, REQUESTER = "adm-synthetic-token", "req-synthetic-token"
H = {"Authorization": f"Bearer {REQUESTER}"}
KEY = "acme:requester:acme"                    # <tenant>:<principal id> of the acme tenant token
GRANTS = ["billing:write", "support:write", "books:write", "compliance:write", "crm:read"]
STORE_VARS = ("AGENTIC_OS_AUTHORITY_DB", "AGENTIC_OS_REPLAY_DB", "MISSION_EVENT_BACKEND")
REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def stores(tmp_path, monkeypatch, no_test_policy):
    for var in ("AGENTIC_OS_APPROVAL_SECRET", "MISSION_EVENT_LOG", "MISSION_EVENT_DSN", "AGENTIC_OS_REQUIRE_AUTHORITY",
                "AGENTIC_OS_APPROVER_TOKENS"):
        monkeypatch.delenv(var, raising=False)
    env = {"AGENTIC_OS_PROFILE": "production", "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
           "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db"), "MISSION_EVENT_BACKEND": "jsonl",
           "MISSION_EVENT_PATH": str(tmp_path / "missions.jsonl"), "AGENTIC_OS_CONTROL_TOKEN": ADMIN,
           "AGENTIC_OS_TENANT_TOKENS": f"acme={REQUESTER}",
           "AGENTIC_OS_TENANT_LIMITS": json.dumps({"acme": {"policy_refs": GRANTS}})}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return env


def put_envelope(key: str = KEY) -> None:
    now = time.time()
    authority_from_env().envelopes.put(AuthorityEnvelope(
        tenant="acme", principal="owner", mission_id=key, issued_at=now - 10, expires_at=now + 3600,
        grants=(Grant("*"),), budget=AutonomyBudget(usd=100, max_actions=100)))


def service(**kw):
    app = FastAPI()
    rt = mount(app, **kw)
    return rt, TestClient(app)


def dispatches(rt, mid) -> dict:
    out: dict = {}
    for e in rt.store.for_mission(mid):
        if e.type == "NodeDispatched":
            out[e.payload["node_id"]] = out.get(e.payload["node_id"], 0) + 1
    return out


def create(client) -> dict:
    r = client.post("/missions", json={"goal": "onboard a customer", "template": "onboarding"}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def test_production_serves_missions_and_dispatches_each_step_once(stores):
    put_envelope()
    rt, client = service()
    assert rt.authority is not None and rt.authority.durable and rt.test_policy is None
    m = create(client)
    assert m["state"] == "waiting_human" and m["pending_human"]["capability"] == "compliance.file_consent"
    assert [x["id"] for x in client.get("/missions", headers=H).json()["missions"]] == [m["id"]]

    r = client.post(f"/missions/{m['id']}/approve", json={"node_id": m["pending_human"]["node_id"]}, headers=H)
    assert r.status_code == 200 and r.json()["state"] == "succeeded", r.text
    sent = dispatches(rt, m["id"])
    assert sent and set(sent.values()) == {1}
    types = [e.type for e in rt.store.for_mission(m["id"])]
    assert "ScopeAuthorized" in types and "TestPolicyAuthorized" not in types        # the owner's envelope authorized it
    used = rt.authority.ledger.used(KEY)["actions"]
    assert used == len(sent)

    again = client.post(f"/missions/{m['id']}/approve", json={"node_id": m["pending_human"]["node_id"]}, headers=H)
    assert again.status_code in (403, 404, 409)
    assert dispatches(rt, m["id"]) == sent and rt.authority.ledger.used(KEY)["actions"] == used


def test_production_without_an_envelope_dispatches_nothing(stores):
    rt, client = service()
    m = create(client)
    types = [e.type for e in rt.store.for_mission(m["id"])]
    assert m["state"] == "failed" and "AuthorityDeclined" in types and not dispatches(rt, m["id"])


@pytest.mark.parametrize("missing", [("AGENTIC_OS_AUTHORITY_DB",), ("AGENTIC_OS_REPLAY_DB",), ("MISSION_EVENT_BACKEND",), STORE_VARS],
                         ids=["authority", "replay", "event-log", "all"])
def test_production_without_a_durable_store_names_exactly_what_is_missing(stores, monkeypatch, missing):
    for var in missing:
        monkeypatch.delenv(var)
    with pytest.raises(ProfileError) as e:
        build_pilot_runtime()
    msg = str(e.value)
    for var in STORE_VARS:
        assert (var in msg) == (var in missing), msg
    if "MISSION_EVENT_BACKEND" in missing:
        assert "MISSION_EVENT_PATH" in msg


def test_the_refusal_says_whether_the_variable_or_the_wiring_is_missing(stores, monkeypatch):
    with pytest.raises(ProfileError) as wired_badly:
        assert_authority(None, where="X")
    assert "AGENTIC_OS_AUTHORITY_DB is set but no authority guard was passed" in str(wired_badly.value)
    monkeypatch.delenv("AGENTIC_OS_AUTHORITY_DB")
    with pytest.raises(ProfileError) as unset:
        assert_authority(None, where="X")
    assert "AGENTIC_OS_AUTHORITY_DB is not set" in str(unset.value)


def test_the_replay_refusal_names_the_production_profile(stores, monkeypatch):
    from agentic_os.mission.approval import ReplayProtectionNotDurable, default_replay_guard
    monkeypatch.delenv("AGENTIC_OS_REPLAY_DB")
    monkeypatch.delenv("AGENTIC_OS_REQUIRE_DURABLE_REPLAY", raising=False)
    with pytest.raises(ReplayProtectionNotDurable) as e:
        default_replay_guard()
    assert "AGENTIC_OS_PROFILE=production" in str(e.value) and "AGENTIC_OS_REQUIRE_DURABLE_REPLAY is set" not in str(e.value)


def test_a_restart_over_the_same_stores_keeps_missions_and_never_dispatches_twice(stores):
    put_envelope()
    rt, client = service()
    done = create(client)
    client.post(f"/missions/{done['id']}/approve", json={"node_id": done["pending_human"]["node_id"]}, headers=H)
    parked = create(client)
    sent_done, sent_parked = dispatches(rt, done["id"]), dispatches(rt, parked["id"])
    used = rt.authority.ledger.used(KEY)["actions"]

    # a restart without a resume authority: the parked mission is restored read-only, nothing is sent again
    rt2, client2 = service()
    assert client2.get(f"/missions/{parked['id']}", headers=H).json()["state"] == "waiting_human"
    node = parked["pending_human"]["node_id"]
    assert client2.post(f"/missions/{parked['id']}/approve", json={"node_id": node}, headers=H).status_code == 403
    assert dispatches(rt2, parked["id"]) == sent_parked and rt2.authority.ledger.used(KEY)["actions"] == used

    # a restart of a service that may resume: the approval is honoured once, the steps sent before the restart are not sent again
    rt3, client3 = service(service_resume=TEST_SERVICE)
    r = client3.post(f"/missions/{parked['id']}/approve", json={"node_id": node}, headers=H)
    assert r.status_code == 200 and r.json()["state"] == "succeeded", r.text
    after = dispatches(rt3, parked["id"])
    assert set(after.values()) == {1} and all(after[n] == 1 for n in sent_parked)
    assert dispatches(rt3, done["id"]) == sent_done
    assert rt3.authority.ledger.used(KEY)["actions"] == used + len(after) - len(sent_parked)

    # and the restarted service runs new missions
    fresh = create(client3)
    assert fresh["state"] == "waiting_human" and set(dispatches(rt3, fresh["id"]).values()) == {1}


def test_development_is_unchanged(stores, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "development")
    rt, client = service()
    assert rt.authority is None and rt.test_policy is not None and rt.test_policy.name == "pilot-operators"
    m = create(client)
    created = next(e for e in rt.store.for_mission(m["id"]) if e.type == "MissionCreated")
    assert created.payload["principal"] is None and m["state"] == "waiting_human"


def _control_plane(tmp_path, env: dict) -> subprocess.CompletedProcess:
    code = ("import logging; logging.basicConfig(level=logging.ERROR)\n"
            "import agentic_os.control_plane as cp\n"
            "from fastapi.testclient import TestClient\n"
            "rt = cp.mission_runtime\n"
            f"code = TestClient(cp.app).get('/missions', headers={{'Authorization': 'Bearer {ADMIN}'}}).status_code\n"
            "print('MOUNTED', rt is not None and bool(getattr(rt.authority, 'durable', False)), code)\n")
    keep = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "SYSTEMROOT") if k in os.environ}
    base = {"PERMISSIONS_KEY": base64.b64encode(os.urandom(32)).decode(), "PERMISSIONS_DIR": str(tmp_path / "perm"),
            "AGENTIC_OS_HOME": str(tmp_path / "home"), "AGENTIC_OS_CONFIG": str(tmp_path / "absent.yaml")}
    return subprocess.run([sys.executable, "-c", code], cwd=str(REPO), env={**keep, **base, **env}, capture_output=True, text=True,
                          timeout=300)


def test_the_control_plane_mounts_missions_in_production(tmp_path, stores):
    p = _control_plane(tmp_path, stores)
    assert "MOUNTED True 200" in p.stdout, p.stdout + p.stderr
    assert "mission service is NOT available" not in p.stderr


def test_the_control_plane_log_names_the_missing_variable(tmp_path, stores):
    env = {k: v for k, v in stores.items() if k != "AGENTIC_OS_REPLAY_DB"}
    p = _control_plane(tmp_path, env)
    assert "MOUNTED False 404" in p.stdout, p.stdout + p.stderr
    line = next(x for x in p.stderr.splitlines() if "mission service is NOT available" in x)
    assert "AGENTIC_OS_REPLAY_DB" in line and "AGENTIC_OS_AUTHORITY_DB" not in line, line
