"""``boundary.inspection`` is ``live`` only when a read succeeded.

Found by an independent retest of the published desktop 0.1.8: ``PROJECTS_INSPECTION_TARGET=http://127.0.0.1:9`` (a closed port) answered ``boundary.inspection: "live"``, zero findings, and
the UI drew "Inspection: live", the chip "live infra · read-only" and "Findings 0 total", because ``live`` meant "a target is set". It now means that the read answered: every read, and the
deployment reporting its core connected. A named target that was not reached is ``unreachable (<target> was not reached)``; one that answered only in part is ``partial (...)``; neither gives a count.
The project health follows the same rule: an inspection that did not complete is never a passing check.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agentic_os.agent_gateway.external.sample_projections import SAMPLE_SNAPSHOT, deployment_inspection_view
from tests._desktop_world import DesktopWorld

CLEAN = {"/health": {"status": "ok", "core": "crowdsec", "connected": True}, "/api/activity": {"connected": True, "has_threat": False, "kpis": [{"label": "Threats blocked", "value": "0"}]},
         "/api/backups/status": {"total": 2, "ok": 2, "never": [], "no_offsite": [], "unencrypted": []}, "/api/network/review": {"peers": 2, "connected": 2, "risks": []}}


class Stub:
    """A deployment that answers the four read endpoints with ``payloads``; a path in ``fail`` answers 500."""

    def __init__(self, payloads, fail=()):
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path in outer.fail or self.path not in outer.payloads:
                    self.send_response(500)
                    self.end_headers()
                    return
                body = json.dumps(outer.payloads[self.path]).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.payloads, self.fail = payloads, set(fail)
        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.delenv("PROJECTS_INSPECTION_TARGET", raising=False)
    monkeypatch.delenv("PROJECTS_STATUS_DIR", raising=False)
    monkeypatch.delenv("MISSION_PLANE_URL", raising=False)
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


@pytest.fixture
def stub():
    made = []

    def make(payloads, fail=()):
        made.append(Stub(payloads, fail))
        return made[-1]
    yield make
    for s in made:
        s.stop()


def inspect(w):
    r = w.get("/api/projects/main/deployment-inspection")
    assert r.status_code == 200
    return r.json()


def health(w):
    return w.get("/api/projects").json()[0]


def settle_health(w, tries=60):
    """The first read of the health starts the inspection in the background (a page never waits on a deployment); wait for it."""
    for _ in range(tries):
        h = health(w)
        if "has not completed yet" not in h["health_detail"]:
            return h
        time.sleep(0.2)
    return h


def never_a_result(view):
    assert view["connected"] is False and view["finding_count"] is None and view["findings"] == [] and view["proposed_actions"] == [] and view["governed_action"] is None
    assert view["kpis"] == []


# ── (a) no target ────────────────────────────────────────────────────────────────────────────────────────────
def test_no_target_is_unavailable_and_gives_no_count(w):
    v = inspect(w)
    assert v["boundary"]["inspection"] == "unavailable" and v["target"] == ""
    never_a_result(v)
    assert health(w)["health"] == "unknown"


# ── (b) a target that was named and not reached ──────────────────────────────────────────────────────────────
def test_a_closed_port_is_unreachable_never_live_and_gives_no_count(w, monkeypatch):
    monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", "http://127.0.0.1:9")
    v = inspect(w)
    assert v["boundary"]["inspection"] == "unreachable (http://127.0.0.1:9 was not reached)" and v["reason"] == "http://127.0.0.1:9 was not reached"
    assert v["boundary"]["inspection"] != "live" and v["target"] == "http://127.0.0.1:9"
    never_a_result(v)
    assert v["boundary"]["remediation"] == "none: this app only reads the deployment" and v["governed_action"] is None


def test_an_unreachable_inspection_is_not_a_passing_check_for_the_project_health(w, monkeypatch, tmp_path):
    monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", "http://127.0.0.1:9")
    d = tmp_path / "status"
    d.mkdir()
    (d / "backup.json").write_text(json.dumps({"name": "Backup", "state": "ok", "detail": "ok", "observed_at": time.time()}))
    monkeypatch.setenv("PROJECTS_STATUS_DIR", str(d))                            # a check that passed, beside an inspection that did not complete
    h = settle_health(w)
    assert h["health"] == "unknown" and "inspection did not complete" in h["health_detail"] and "was not reached" in h["health_detail"]


# ── (c) a reachable target that answers ──────────────────────────────────────────────────────────────────────
def test_a_deployment_that_answers_every_read_is_live_and_its_findings_are_listed(w, monkeypatch, stub):
    s = stub(SAMPLE_SNAPSHOT)
    monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", s.url)
    v = inspect(w)
    assert v["boundary"]["inspection"] == "live" and v["connected"] is True
    assert v["finding_count"] == len(v["findings"]) > 0 and v["findings_by_severity"]
    h = settle_health(w)
    assert h["health"] == "degraded" and "critical or high" in h["health_detail"]         # it found high findings: a check ran and it is not healthy


def test_a_deployment_that_answers_every_read_with_nothing_wrong_is_a_passing_check(w, monkeypatch, stub):
    s = stub(CLEAN)
    monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", s.url)
    v = inspect(w)
    assert v["boundary"]["inspection"] == "live" and v["connected"] is True and v["finding_count"] == 0 and v["findings"] == []
    h = settle_health(w)
    assert h["health"] == "ok" and "Deployment inspection" in h["health_detail"]


# ── (d) a reachable target that errors in the middle of the read ─────────────────────────────────────────────
def test_a_deployment_that_errors_mid_read_is_partial_never_live_clean(w, monkeypatch, stub):
    s = stub(CLEAN, fail=["/api/network/review"])
    monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", s.url)
    v = inspect(w)
    assert v["boundary"]["inspection"] == "partial (3 of 4 reads answered)" and v["connected"] is False and v["reason"] == "3 of 4 reads answered"
    assert v["boundary"]["inspection"] != "live"
    h = settle_health(w)
    assert h["health"] == "unknown" and "did not complete" in h["health_detail"]


def test_a_deployment_that_reports_its_core_disconnected_is_partial_with_its_finding(w, monkeypatch, stub):
    down = {**CLEAN, "/health": {"status": "ok", "core": "crowdsec", "connected": False}}
    s = stub(down)
    monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", s.url)
    v = inspect(w)
    assert v["boundary"]["inspection"].startswith("partial (") and "not connected" in v["reason"] and v["connected"] is False
    assert [f["kind"] for f in v["findings"]] == ["core_disconnected"]


# ── (e) every consumer follows the same rule ─────────────────────────────────────────────────────────────────
def test_the_infrastructure_dashboard_does_not_count_findings_of_an_inspection_that_did_not_complete(w, monkeypatch):
    monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", "http://127.0.0.1:9")
    d = w.get("/api/dashboards/infrastructure").json()
    src = next(s for s in d["sources"] if s["id"] == "deployment")
    assert src["state"] == "unavailable" and "did not complete" in src["detail"] and "was not reached" in src["detail"]
    findings = next(m for p in d["panels"] for m in p.get("metrics", []) if m["id"] == "findings")
    assert findings["value"] is None and findings["unknown"] == "source_unavailable" and "0 deployment finding" not in d["summary"] and "did not give a result" in d["summary"]


def test_the_overview_and_the_view_function_agree(w, monkeypatch):
    monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", "http://127.0.0.1:9")
    v = deployment_inspection_view("http://127.0.0.1:9")
    assert v["boundary"]["inspection"].startswith("unreachable")
    assert w.get("/api/projects/main/overview").json()["project"]["health"] in ("unknown",)


def test_the_hosted_demos_sample_inspection_is_unchanged():
    v = deployment_inspection_view("")
    assert v["boundary"]["inspection"].startswith("sample (") and v["finding_count"] == len(v["findings"]) > 0 and v["connected"] is True
