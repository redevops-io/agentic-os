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

REVIEW = {"Authorization": "Bearer review-synthetic-token"}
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
           "AGENTIC_OS_APPROVER_TOKENS": "acme=review-synthetic-token",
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

    r = client.post(f"/missions/{m['id']}/approve", json={"node_id": m["pending_human"]["node_id"]}, headers=REVIEW)
    assert r.status_code == 200 and r.json()["state"] == "succeeded", r.text
    sent = dispatches(rt, m["id"])
    assert sent and set(sent.values()) == {1}
    types = [e.type for e in rt.store.for_mission(m["id"])]
    assert "ScopeAuthorized" in types and "TestPolicyAuthorized" not in types        # the owner's envelope authorized it
    used = rt.authority.ledger.used(KEY)["actions"]
    assert used == len(sent)

    again = client.post(f"/missions/{m['id']}/approve", json={"node_id": m["pending_human"]["node_id"]}, headers=REVIEW)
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


@pytest.mark.parametrize("env,named", [
    ({"MISSION_EVENT_BACKEND": "duckdb", "MISSION_EVENT_PATH": None}, "MISSION_EVENT_PATH is not set"),
    ({"MISSION_EVENT_BACKEND": "duckdb", "MISSION_EVENT_PATH": ":memory:"}, "MISSION_EVENT_PATH is ':memory:'"),
    ({"MISSION_EVENT_BACKEND": "jsonl", "MISSION_EVENT_PATH": None}, "MISSION_EVENT_PATH is not set"),
    ({"MISSION_EVENT_BACKEND": "jsonl", "MISSION_EVENT_PATH": ":memory:"}, "MISSION_EVENT_PATH is ':memory:'"),
    ({"MISSION_EVENT_BACKEND": "postgres", "MISSION_EVENT_PATH": None}, "MISSION_EVENT_DSN is not set"),
    ({"MISSION_EVENT_BACKEND": "memory"}, "MISSION_EVENT_BACKEND='memory' is not a durable event log"),
    ({"MISSION_EVENT_BACKEND": None, "MISSION_EVENT_PATH": None, "MISSION_EVENT_LOG": ":memory:"}, "MISSION_EVENT_LOG is ':memory:'"),
], ids=["duckdb-no-path", "duckdb-memory", "jsonl-no-path", "jsonl-memory", "postgres-no-dsn", "memory", "legacy-memory"])
def test_production_refuses_an_event_log_without_its_durable_location(stores, monkeypatch, env, named):
    for k, v in env.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    with pytest.raises(ProfileError) as e:
        build_pilot_runtime()
    assert named in str(e.value) and "AGENTIC_OS_AUTHORITY_DB" not in str(e.value) and "AGENTIC_OS_REPLAY_DB" not in str(e.value)


def test_production_duckdb_with_a_file_is_durable(stores, monkeypatch, tmp_path):
    monkeypatch.setenv("MISSION_EVENT_BACKEND", "duckdb")
    monkeypatch.setenv("MISSION_EVENT_PATH", str(tmp_path / "missions.duckdb"))
    rt = build_pilot_runtime()
    assert type(rt.store).__name__ == "DuckDBEventStore" and (tmp_path / "missions.duckdb").exists()


def test_production_legacy_event_log_gets_the_startup_checks(stores, monkeypatch, tmp_path):
    from agentic_os.mission.service import EventLogUnavailable
    monkeypatch.delenv("MISSION_EVENT_BACKEND")
    monkeypatch.delenv("MISSION_EVENT_PATH")
    monkeypatch.setenv("MISSION_EVENT_LOG", str(tmp_path / "absent" / "legacy.jsonl"))
    with pytest.raises(EventLogUnavailable) as e:
        build_pilot_runtime()
    assert "does not exist" in str(e.value)
    monkeypatch.setenv("MISSION_EVENT_LOG", str(tmp_path / "legacy.jsonl"))
    rt = build_pilot_runtime()
    assert rt.store.check_anchor().ok            # a new legacy log is anchored before its first record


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
    client.post(f"/missions/{done['id']}/approve", json={"node_id": done["pending_human"]["node_id"]}, headers=REVIEW)
    parked = create(client)
    sent_done, sent_parked = dispatches(rt, done["id"]), dispatches(rt, parked["id"])
    used = rt.authority.ledger.used(KEY)["actions"]

    # a restart without a resume authority: the parked mission is restored read-only, nothing is sent again
    rt2, client2 = service()
    assert client2.get(f"/missions/{parked['id']}", headers=H).json()["state"] == "waiting_human"
    node = parked["pending_human"]["node_id"]
    assert client2.post(f"/missions/{parked['id']}/approve", json={"node_id": node}, headers=REVIEW).status_code == 403
    assert dispatches(rt2, parked["id"]) == sent_parked and rt2.authority.ledger.used(KEY)["actions"] == used
    # what the docs tell an operator to check before redoing any work: the steps that already ran are in the mission's events
    events = client2.get(f"/missions/{parked['id']}/events", headers=H).json()["timeline"]
    assert {e["payload"]["node_id"] for e in events if e["type"] == "NodeSucceeded"} == set(sent_parked)

    # a restart of a service that may resume: the approval is honoured once, the steps sent before the restart are not sent again
    rt3, client3 = service(service_resume=TEST_SERVICE)
    r = client3.post(f"/missions/{parked['id']}/approve", json={"node_id": node}, headers=REVIEW)
    assert r.status_code == 200 and r.json()["state"] == "succeeded", r.text
    after = dispatches(rt3, parked["id"])
    assert set(after.values()) == {1} and all(after[n] == 1 for n in sent_parked)
    assert dispatches(rt3, done["id"]) == sent_done
    assert rt3.authority.ledger.used(KEY)["actions"] == used + len(after) - len(sent_parked)

    # and the restarted service runs new missions
    fresh = create(client3)
    assert fresh["state"] == "waiting_human" and set(dispatches(rt3, fresh["id"]).values()) == {1}


def test_development_retains_requester_identity(stores, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "development")
    rt, client = service()
    assert rt.authority is None and rt.test_policy is not None and rt.test_policy.name == "pilot-operators"
    m = create(client)
    created = next(e for e in rt.store.for_mission(m["id"]) if e.type == "MissionCreated")
    assert created.payload["principal"] == "requester:acme" and m["state"] == "waiting_human"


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


# ── the operator's command for the owner's envelope (agentic-os authority) ────────────────────────────────────────
def cli(*argv: str) -> "tuple[int, str, str]":
    import contextlib
    import io
    from agentic_os.cli import main
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(["authority", *argv])
    return code, out.getvalue(), err.getvalue()


ONBOARDING = ("--grant", "billing.create_subscription", "--grant", "support.send_onboarding", "--grant", "books.record_revenue",
              "--grant", "compliance.file_consent")


def test_an_envelope_issued_with_the_cli_runs_a_mission_once(stores):
    code, out, err = cli("put-envelope", "--tenant", "acme", "--principal-id", "requester:acme", *ONBOARDING,
                         "--usd", "5", "--max-actions", "20", "--days", "7")
    assert code == 0, err
    stored = json.loads(out)
    assert stored["key"] == KEY and stored["max_actions"] == 20 and not stored["revoked"]
    assert sorted(g["capability"] for g in stored["grants"]) == sorted(ONBOARDING[1::2])
    assert 7 * 86400 - 5 < stored["expires_at"] - stored["issued_at"] <= 7 * 86400

    rt, client = service()
    m = create(client)
    r = client.post(f"/missions/{m['id']}/approve", json={"node_id": m["pending_human"]["node_id"]}, headers=REVIEW)
    assert r.json()["state"] == "succeeded" and set(dispatches(rt, m["id"]).values()) == {1}

    code, out, _ = cli("list", "--json")
    assert code == 0 and [r["key"] for r in json.loads(out)] == [KEY]
    assert cli("revoke", "--tenant", "acme", "--principal-id", "requester:acme")[0] == 0
    after = create(client)
    assert after["state"] == "failed" and not dispatches(rt, after["id"])       # revoked: nothing runs
    code, _, err = cli("put-envelope", "--tenant", "acme", "--principal-id", "requester:acme", *ONBOARDING,
                       "--usd", "5", "--max-actions", "20", "--days", "7")
    assert code == 2 and "revoked" in err                                        # a revocation is permanent for the key


@pytest.mark.parametrize("limit", [("--usd", "0.005", "--max-actions", "100"), ("--usd", "50", "--max-actions", "3")],
                         ids=["usd", "actions"])
def test_a_step_held_by_the_envelope_ceiling_is_explained_and_its_approval_refused(stores, limit):
    """0.8.0rc1 qualification (governance black box): approving a step held by the owner's usd or action ceiling answered 200,
    ran nothing and asked the same question again, forever. The ceiling holds; the prompt and the refusal say so."""
    assert cli("put-envelope", "--tenant", "acme", "--principal-id", "requester:acme", *ONBOARDING, *limit, "--days", "1")[0] == 0
    rt, client = service()
    m = create(client)
    assert m["state"] == "waiting_human"
    prompt = m["pending_human"]["prompt"]
    assert prompt.startswith("Held: ") and "ceiling" in prompt and "put-envelope --replace" in prompt and "Reject" in prompt
    node = m["pending_human"]["node_id"]
    before = dispatches(rt, m["id"])
    for _ in range(2):
        r = client.post(f"/missions/{m['id']}/approve", json={"node_id": node}, headers=REVIEW)
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert "ceiling" in detail and "agentic-os authority put-envelope --replace" in detail and "Reject the step" in detail
    assert dispatches(rt, m["id"]) == before
    assert "ApprovalGranted" not in [e.type for e in rt.store.for_mission(m["id"])]
    # replacing the envelope with room is the way through; the approval then runs the step
    code, _, err = cli("put-envelope", "--tenant", "acme", "--principal-id", "requester:acme", *ONBOARDING, "--usd", "50",
                       "--max-actions", "100", "--days", "1", "--replace")
    assert code == 0, err
    m2 = client.get(f"/missions/{m['id']}", headers=H).json()
    r = client.post(f"/missions/{m['id']}/approve", json={"node_id": m2["pending_human"]["node_id"]}, headers=REVIEW)
    assert r.status_code == 200, r.text


def test_a_narrow_envelope_does_not_cover_what_it_does_not_name(stores):
    assert cli("put-envelope", "--tenant", "acme", "--principal-id", "requester:acme", "--grant", "compliance.file_consent",
               "--usd", "5", "--max-actions", "20", "--days", "1")[0] == 0
    rt, client = service()
    m = create(client)
    assert m["state"] == "failed" and not dispatches(rt, m["id"])


def test_the_admin_token_uses_the_tenant_admin_envelope(stores):
    assert cli("put-envelope", "--tenant", "acme", "--principal-id", "admin", *ONBOARDING, "--usd", "5", "--max-actions", "20",
               "--days", "1")[0] == 0
    rt, client = service()
    A = {"Authorization": f"Bearer {ADMIN}"}
    r = client.post("/missions", json={"goal": "onboard", "template": "onboarding", "tenant": "acme",
                                       "policy_refs": GRANTS}, headers=A).json()
    assert r["state"] == "waiting_human"
    done = client.post(f"/missions/{r['id']}/approve", json={"node_id": r["pending_human"]["node_id"]}, headers=REVIEW).json()
    assert done["state"] == "succeeded"
    keyless = client.post("/missions", json={"goal": "onboard", "template": "onboarding", "policy_refs": GRANTS}, headers=A).json()
    assert keyless["state"] == "failed"                  # an admin mission without a tenant has no envelope key


@pytest.mark.parametrize("argv,why", [
    (("--grant", "billing.*", "--usd", "1", "--max-actions", "1"), "--days"),                       # no lifetime
    (("--grant", "billing.*", "--usd", "1", "--days", "1"), "--max-actions"),                        # no action ceiling
    (("--grant", "billing.*", "--max-actions", "1", "--days", "1"), "--usd"),                        # no spend ceiling
], ids=["no-days", "no-max-actions", "no-usd"])
def test_the_cli_needs_every_limit_stated(stores, argv, why):
    with pytest.raises(SystemExit):                                                                  # argparse: a required option
        cli("put-envelope", "--tenant", "acme", "--principal-id", "requester:acme", *argv)


@pytest.mark.parametrize("argv,why", [
    (("--principal-id", "requester:acme", "--usd", "1", "--max-actions", "1", "--days", "1"), "at least one capability"),
    (("--principal-id", "requester:acme", "--grant", "*", "--usd", "1", "--max-actions", "1", "--days", "1"), "--all-capabilities"),
    (("--principal-id", "requester:other", "--grant", "billing.*", "--usd", "1", "--max-actions", "1", "--days", "1"),
     "belongs to tenant"),
    (("--principal-id", "approver:acme", "--grant", "billing.*", "--usd", "1", "--max-actions", "1", "--days", "1"),
     "approver"),
    (("--principal-id", "someone", "--grant", "billing.*", "--usd", "1", "--max-actions", "1", "--days", "1"), "--principal-id"),
    (("--principal-id", "admin", "--grant", "billing.*", "--usd", "1", "--max-actions", "1", "--days", "400"), "at most"),
    (("--principal-id", "admin", "--grant", "billing.*", "--usd", "1", "--max-actions", "1", "--days", "0"), "--days"),
    (("--principal-id", "admin", "--grant", "billing.*", "--usd", "1", "--max-actions", "0", "--days", "1"), "--max-actions"),
    (("--principal-id", "admin", "--grant", "billing.*", "--usd", "-1", "--max-actions", "1", "--days", "1"), "--usd"),
    (("--principal-id", "admin", "--grant", "billing.*", "--usd", "nan", "--max-actions", "1", "--days", "1"), "--usd"),
    (("--principal-id", "admin", "--grant", "billing.*", "--max-tier", "9", "--usd", "1", "--max-actions", "1", "--days", "1"),
     "--max-tier"),
], ids=["no-grant", "wildcard", "other-tenant", "approver", "unknown-principal", "too-long", "no-lifetime", "no-actions",
        "negative-usd", "nan-usd", "tier"])
def test_the_cli_refuses_an_envelope_wider_or_vaguer_than_stated(stores, argv, why):
    code, out, err = cli("put-envelope", "--tenant", "acme", *argv)
    assert code == 2 and why in err and not out
    assert json.loads(cli("list", "--json")[1] or "[]") == []


def test_the_cli_wildcard_needs_the_explicit_flag_and_the_store(stores, monkeypatch):
    assert cli("put-envelope", "--tenant", "acme", "--principal-id", "admin", "--grant", "*", "--all-capabilities",
               "--usd", "1", "--max-actions", "1", "--days", "1")[0] == 0
    monkeypatch.delenv("AGENTIC_OS_AUTHORITY_DB")
    code, _, err = cli("list")
    assert code == 2 and "AGENTIC_OS_AUTHORITY_DB" in err


# ── POST /actions/authorize, now mounted in production ─────────────────────────────────────────────────────────────
def test_actions_authorize_reads_its_body(stores):
    rt, client = service()
    no_envelope = client.post("/actions/authorize", headers=H, json={"operator": "agentic-billing",
                                                                     "capability": "billing.create_subscription", "inputs": {}})
    assert no_envelope.status_code == 403 and no_envelope.json()["detail"]["rule"] == "no_authority", no_envelope.text
    mandatory = client.post("/actions/authorize", headers=H, json={"operator": "agentic-compliance",
                                                                   "capability": "compliance.file_consent"})
    assert mandatory.status_code == 409 and mandatory.json()["detail"]["rule"] == "mandatory_approval", mandatory.text
    other = client.post("/actions/authorize", headers=H, json={"operator": "agentic-billing", "tenant": "globex",
                                                               "capability": "billing.create_subscription"})
    assert other.status_code == 403
    assert client.post("/actions/authorize", headers=H, json={"capability": "x"}).status_code == 422     # a missing field is still 422


# ── round 2: match-all patterns, replacing, what is stored, event-log paths ────────────────────────────────────────
LIMITS = ("--usd", "1", "--max-actions", "5", "--days", "1")


@pytest.mark.parametrize("pattern", ["*.*", "[a-z]*", "[!_]*", "*[!.]*", "?*", "*"])
def test_a_pattern_without_a_literal_prefix_needs_all_capabilities(stores, pattern):
    from agentic_os.mission.authority import SqliteEnvelopeStore
    code, out, err = cli("put-envelope", "--tenant", "acme", "--principal-id", "admin", "--grant", pattern, *LIMITS)
    assert code == 2 and "--all-capabilities" in err and not out
    assert SqliteEnvelopeStore(stores["AGENTIC_OS_AUTHORITY_DB"]).get("acme:admin") is None
    assert cli("put-envelope", "--tenant", "acme", "--principal-id", "admin", "--grant", pattern, "--all-capabilities", *LIMITS)[0] == 0


def test_a_prefixed_pattern_is_not_match_all_but_one_covering_every_known_capability_is():
    from agentic_os.mission.authority_cli import known_capabilities, match_all_reason
    known = known_capabilities()
    assert "billing.create_subscription" in known and len(known) > 3
    assert match_all_reason("billing.*", known) == "" and match_all_reason("billing.create_subscription", known) == ""
    assert "every one of the 2" in match_all_reason("billing.*", ["billing.a", "billing.b"])


def test_the_registry_lookup_leaves_the_environment_and_the_stores_alone(stores, tmp_path):
    from agentic_os.mission.authority_cli import known_capabilities
    before = dict(os.environ)
    assert known_capabilities()
    assert dict(os.environ) == before
    assert not (tmp_path / "replay.db").exists() and not (tmp_path / "authority.db").exists()


def test_put_envelope_refuses_an_existing_key_unless_replace(stores):
    from agentic_os.mission.authority import SqliteEnvelopeStore
    store = lambda: SqliteEnvelopeStore(stores["AGENTIC_OS_AUTHORITY_DB"])        # noqa: E731
    assert cli("put-envelope", "--tenant", "acme", "--principal-id", "admin", "--grant", "billing.*", *LIMITS)[0] == 0
    first = store().get("acme:admin").digest()
    code, out, err = cli("put-envelope", "--tenant", "acme", "--principal-id", "admin", "--grant", "billing.*", "--max-tier", "3",
                         "--usd", "1000", "--max-actions", "500", "--days", "366")
    assert code == 2 and "already has an envelope (version 1)" in err and "--replace" in err and not out
    assert store().get("acme:admin").digest() == first and len(store().versions("acme:admin")) == 1
    code, out, err = cli("put-envelope", "--tenant", "acme", "--principal-id", "admin", "--grant", "billing.*", "--usd", "2",
                         "--max-actions", "5", "--days", "1", "--replace")
    assert code == 0 and f"replaces version 1 of acme:admin (digest {first})" in err
    got = json.loads(out)
    assert got["replaces_version"] == 1 and got["replaces_digest"] == first and got["version"] == 2 and got["usd"] == 2


@pytest.mark.parametrize("tier", ["0", "2"])
def test_the_stored_envelope_is_exactly_what_was_stated(stores, tier):
    from agentic_os.mission.authority import SqliteEnvelopeStore
    store = SqliteEnvelopeStore(stores["AGENTIC_OS_AUTHORITY_DB"])
    assert store.revoke_all("acme") == 1                         # an earlier tenant-wide revocation: the new envelope must be after it
    assert cli("put-envelope", "--tenant", "acme", "--principal-id", "requester:acme", *ONBOARDING, "--max-tier", tier,
               "--usd", "5", "--max-actions", "20", "--days", "7")[0] == 0
    env = store.get(KEY)
    assert [g.max_tier for g in env.grants] == [int(tier)] * 4
    assert all(not g.resources and not g.covers_dynamic_risk for g in env.grants)
    assert env.may_delegate is False and env.budget.max_children == 0 and env.budget.max_depth == 0
    assert env.budget.max_parallel == 1 and env.budget.tokens == 0 and env.budget.usd == 5 and env.budget.max_actions == 20
    assert env.revocation_epoch == store.epoch("acme") == 1
    if tier == "2":                                              # current for the tenant: the mission runs after the old revocation
        rt, client = service()
        m = create(client)
        r = client.post(f"/missions/{m['id']}/approve", json={"node_id": m["pending_human"]["node_id"]}, headers=REVIEW)
        assert r.json()["state"] == "succeeded"


@pytest.mark.parametrize("env,named", [
    ({"MISSION_EVENT_BACKEND": "jsonl", "MISSION_EVENT_PATH": "missions.jsonl"}, "MISSION_EVENT_PATH is not an absolute path"),
    ({"MISSION_EVENT_BACKEND": "duckdb", "MISSION_EVENT_PATH": "data/missions.duckdb"}, "MISSION_EVENT_PATH is not an absolute path"),
    ({"MISSION_EVENT_BACKEND": None, "MISSION_EVENT_PATH": None, "MISSION_EVENT_LOG": "legacy.jsonl"}, "MISSION_EVENT_LOG is not an absolute path"),
    ({"MISSION_EVENT_BACKEND": "jsonl", "MISSION_EVENT_PATH": "   "}, "MISSION_EVENT_PATH is not set"),
], ids=["jsonl-relative", "duckdb-relative", "legacy-relative", "jsonl-blank"])
def test_production_needs_an_absolute_event_log_path(stores, monkeypatch, env, named):
    for k, v in env.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    with pytest.raises(ProfileError) as e:
        build_pilot_runtime()
    assert named in str(e.value)


def test_production_strips_the_event_log_paths(stores, monkeypatch, tmp_path):
    monkeypatch.setenv("MISSION_EVENT_PATH", "   ")                               # blank: the jsonl log falls back to MISSION_EVENT_LOG
    monkeypatch.setenv("MISSION_EVENT_LOG", f"  {tmp_path / 'legacy.jsonl'}  ")
    build_pilot_runtime().create_mission("x", tenant="acme")
    assert (tmp_path / "legacy.jsonl").exists() and not list(Path.cwd().glob(" *"))
    monkeypatch.setenv("MISSION_EVENT_PATH", f" {tmp_path / 'padded.jsonl'} ")
    build_pilot_runtime().create_mission("x", tenant="acme")
    assert (tmp_path / "padded.jsonl").exists()
