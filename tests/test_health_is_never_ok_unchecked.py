"""A health that no check backs is never "ok".

The UI draws a green "Healthy" for ``project.health == "ok"`` and an ellipsis for anything else. The live provider inherited the sample provider's literal ``"health": "ok"``,
so an empty installation with nothing connected said Healthy. Now ``project.health`` of a real installation comes from the checks that really ran: the runtime units
(the Mission Plane when one is configured, each host check an operator's timer reported), with an unreadable approval store lowering it. ok = at least one check ran and none failed,
degraded = a check warns or the approvals cannot be read, error = a check failed, unknown = no check has run. The hosted demo's sample provider keeps its scripted "ok".
"""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from agentic_os.projects_api import LiveProjectionProvider, SampleProjectionProvider, create_app
from tests._demo_isolation_support import di
from tests._desktop_world import DesktopWorld

SUCCESS = {"ok", "healthy", "clean", "verified", "passed", "connected", "live", "ready", "success", "verified_read", "mission_ready"}
CLAIM_KEYS = {"health", "state", "status", "verified"}


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.delenv("PROJECTS_STATUS_DIR", raising=False)
    monkeypatch.delenv("MISSION_PLANE_URL", raising=False)
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def claims(node, path=""):
    """Every success-valued claim under a status-bearing key of a response."""
    out = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k in CLAIM_KEYS and isinstance(v, str) and v.strip().lower() in SUCCESS:
                out.append(f"{path}.{k}={v!r}")
            elif k == "health" and isinstance(v, dict):
                out += [f"{path}.health.{kk}={vv!r}" for kk, vv in v.items() if kk == "state" and str(vv).lower() in SUCCESS]
            else:
                out += claims(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out += claims(v, f"{path}[{i}]")
    return out


def status_dir(tmp_path, monkeypatch, **checks):
    d = tmp_path / "status"
    d.mkdir(exist_ok=True)
    for name, (state, age) in checks.items():
        (d / f"{name}.json").write_text(json.dumps({"name": name.title(), "state": state, "detail": f"{state} detail", "observed_at": time.time() - age}))
    monkeypatch.setenv("PROJECTS_STATUS_DIR", str(d))


def health(w):
    return w.get("/api/projects").json()[0]["health"]


# ── an empty installation ────────────────────────────────────────────────────────────────────────────────────
def test_an_empty_installation_does_not_claim_health(w):
    one = w.get("/api/projects").json()
    assert one == [{"id": "main", "name": "Operations", "health": "unknown", "health_detail": "no health check has run on this installation",
                    "health_check": {"state": "unchecked", "result": None, "detail": "no health check has run on this installation"}, "sample": False}]
    over = w.get("/api/projects/main/overview").json()
    assert over["project"]["health"] == "unknown"


@pytest.mark.parametrize("path", ["/api/projects", "/api/projects/main/overview", "/api/projects/main/runtime", "/api/projects/main/sources", "/api/projects/main/apps",
                                  "/api/projects/main/deployment-inspection", "/api/projects/main/social-intelligence", "/api/projects/main/discovery", "/api/projects/main/attention",
                                  "/api/projects/main/missions", "/api/projects/main/workflows", "/api/projects/main/templates", "/api/projects/main/activity",
                                  "/api/applications", "/api/app-directory", "/api/local-agents", "/api/model-egress", "/api/desktop"])
def test_no_status_of_an_empty_installation_says_ok_healthy_clean_verified_or_connected(w, path):
    r = w.get(path)
    assert r.status_code == 200
    assert claims(r.json()) == [], path


def test_the_infrastructure_dashboard_does_not_say_zero_down_when_no_component_reported(w):
    d = w.get("/api/dashboards/infrastructure").json()
    down = next(m for p in d["panels"] for m in p.get("metrics", []) if m["id"] == "down")
    assert down["value"] is None and down["unknown"] == "no_data" and down["tone"] != "ok"
    avail = next(m for p in d["panels"] for m in p.get("metrics", []) if m["id"] == "available")
    assert avail["value"] is None and avail["tone"] != "ok"


# ── a check that ran ─────────────────────────────────────────────────────────────────────────────────────────
def test_one_check_that_ran_and_passed_is_ok(w, tmp_path, monkeypatch):
    status_dir(tmp_path, monkeypatch, backup=("ok", 5))
    p = w.get("/api/projects").json()[0]
    assert p["health"] == "ok" and "1 check(s) ran and passed" in p["health_detail"] and "Backup" in p["health_detail"]
    assert w.get("/api/projects/main/overview").json()["project"]["health"] == "ok"


def test_a_check_that_warns_is_degraded_and_one_that_failed_is_error(w, tmp_path, monkeypatch):
    status_dir(tmp_path, monkeypatch, backup=("ok", 5), cert=("warn", 5))
    assert health(w) == "degraded"
    status_dir(tmp_path, monkeypatch, backup=("ok", 5), cert=("warn", 5), vault=("bad", 5))
    p = w.get("/api/projects").json()[0]
    assert p["health"] == "error" and "Vault" in p["health_detail"]


def test_a_check_that_has_gone_quiet_is_not_a_pass(w, tmp_path, monkeypatch):
    status_dir(tmp_path, monkeypatch, backup=("ok", 7200))                      # last reported two hours ago: silence is not health
    assert health(w) == "error"


def test_an_unreachable_mission_plane_is_a_failed_check(w, monkeypatch):
    monkeypatch.setenv("MISSION_PLANE_URL", "http://127.0.0.1:9")
    p = w.get("/api/projects").json()[0]
    assert p["health"] == "error" and "Mission Plane" in p["health_detail"]


def test_an_unreadable_approval_store_lowers_health_and_reading_an_empty_one_never_raises_it(w, tmp_path, monkeypatch):
    assert health(w) == "unknown"                                               # the approvals read fine and are empty: that is not evidence of health
    status_dir(tmp_path, monkeypatch, backup=("ok", 5))

    def unreadable(*a, **k):
        raise OSError("gone")
    monkeypatch.setattr(w.app.state.governed_writes, "list", unreadable)
    p = w.get("/api/projects").json()[0]
    assert p["health"] == "degraded" and "approvals cannot be read" in p["health_detail"]


def test_a_live_provider_with_no_approval_reader_and_no_check_is_unknown():
    c = TestClient(create_app(LiveProjectionProvider()), raise_server_exceptions=False)
    assert c.get("/api/projects").json()[0]["health"] == "unknown"


# ── the hosted demo ──────────────────────────────────────────────────────────────────────────────────────────
def test_the_hosted_demos_sample_provider_keeps_its_scripted_ok():
    assert SampleProjectionProvider().projects() == [{"id": "customer-ops", "name": "Customer Ops", "health": "ok", "sample": True}] or \
        SampleProjectionProvider().projects()[0]["health"] == "ok"
    c = TestClient(create_app(SampleProjectionProvider()), raise_server_exceptions=False)
    assert c.get("/api/projects").json()[0]["health"] == "ok" and c.get("/api/projects/customer-ops/overview").json()["project"]["health"] == "ok"
    assert claims(c.get("/api/projects").json()) and claims(c.get("/api/projects/customer-ops/overview").json())          # the scan does see a success claim when there is one


# ── the demo-isolation rule ──────────────────────────────────────────────────────────────────────────────────
def proj(h, **extra):
    return {"/api/projects": (200, [{"id": "main", "name": "O", "health": h, "sample": False}]), **extra}


def runtime(*states):
    return {"/api/projects/main/runtime": (200, {"runtimes": [{"name": f"u{i}", "state": s} for i, s in enumerate(states)]})}


def test_the_sweep_rule_flags_ok_without_a_check_and_accepts_the_honest_cases():
    assert di.health_problems(proj("ok", **runtime()))                                  # ok with no unit at all
    assert di.health_problems(proj("ok", **runtime("warn", "ok")))
    assert di.health_problems(proj("ok", **runtime("bad")))
    assert di.health_problems(proj("healthy"))                                          # not one of the typed values
    assert di.health_problems(proj("unknown", **runtime("ok", "ok")))                   # every check passed yet unknown
    assert not di.health_problems(proj("ok", **runtime("ok", "ok")))
    assert not di.health_problems(proj("unknown", **runtime()))
    assert not di.health_problems(proj("error", **runtime("bad")))
    assert not di.health_problems(proj("degraded", **runtime("ok", "warn")))
    bad_app = {"/api/projects/main/apps": (200, [{"provider": "slack", "state": "NOT_CONNECTED", "health": "ok", "verified": ""}])}
    assert di.health_problems(proj("unknown", **bad_app))
    ok_app = {"/api/projects/main/apps": (200, [{"provider": "slack", "state": "NOT_CONNECTED", "health": "mut", "verified": ""}])}
    assert not di.health_problems(proj("unknown", **ok_app))
