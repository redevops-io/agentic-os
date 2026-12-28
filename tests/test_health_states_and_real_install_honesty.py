"""What a real installation says about its health, about an inspection and about what waits.

* health is one of four explicit states (``health_check``), and "checked" carries the result; nothing is ``ok`` without a check that ran;
* an inspection of a named deployment shows no remediation that nothing performed (no approval, receipt or verification from a stand-in), and is bounded;
* the Today feed and the notifications say whether their count is an answer, so that no badge or tray reads "cannot tell" as zero.

The explicit demo (the sample provider) keeps its labelled demonstration."""
from __future__ import annotations

import json
import time

import pytest

from agentic_os.agent_gateway.external import sample_projections as sp
from agentic_os.governed_writes.service import GovernedWrites
from tests._demo_isolation_support import di
from tests._desktop_world import DesktopWorld


@pytest.fixture
def w(tmp_path, monkeypatch):
    for name in ("PROJECTS_INSPECTION_TARGET", "PROJECTS_STATUS_DIR", "MISSION_PLANE_URL"):
        monkeypatch.delenv(name, raising=False)
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def project(w):
    return w.get("/api/projects").json()[0]


def until_checked(w, limit=15.0):
    end = time.time() + limit
    while True:
        p = project(w)
        if p["health_check"]["state"] != "checking" or time.time() > end:
            return p
        time.sleep(0.1)


def test_nothing_checked_says_unchecked(w):
    p = project(w)
    assert p["health"] == "unknown" and p["health_check"]["state"] == "unchecked" and p["health_check"]["result"] is None


def test_a_running_first_check_says_checking_then_carries_its_result(w, monkeypatch):
    stub = di.StubDeployment(delay=0.4)
    try:
        monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", stub.url)
        first = project(w)
        assert first["health_check"]["state"] == "checking" and first["health"] != "ok", first
        done = until_checked(w)
        assert done["health_check"] == {"state": "checked", "result": "degraded", "detail": "the deployment inspection reports a critical or high finding"}, done
    finally:
        stub.close()


def test_a_check_that_cannot_complete_says_unavailable_never_ok(w, monkeypatch):
    monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", "http://127.0.0.1:9")
    project(w)
    p = until_checked(w)
    assert p["health"] == "unknown" and p["health_check"]["state"] == "unavailable", p


def test_a_check_that_ran_and_passed_is_checked_ok(w, monkeypatch, tmp_path):
    d = tmp_path / "status"
    d.mkdir()
    (d / "backup.json").write_text(json.dumps({"name": "Backup", "state": "ok", "detail": "ok", "observed_at": time.time()}))
    monkeypatch.setenv("PROJECTS_STATUS_DIR", str(d))
    p = project(w)
    assert p["health"] == "ok" and p["health_check"]["state"] == "checked" and p["health_check"]["result"] == "ok"


@pytest.mark.parametrize("target", ["unreachable", "answering"])
def test_a_real_installation_shows_no_remediation_nothing_performed(w, monkeypatch, target):
    stub = di.StubDeployment() if target == "answering" else None
    try:
        monkeypatch.setenv("PROJECTS_INSPECTION_TARGET", stub.url if stub else "http://127.0.0.1:9")
        view = w.get("/api/projects/main/deployment-inspection").json()
        assert view["governed_action"] is None and view["proposed_actions"] == []
        assert view["boundary"]["remediation"] == sp.READ_ONLY_BOUNDARY
        assert di.pretend_wording("/api/projects/main/deployment-inspection", view) == []
        if stub:
            assert view["connected"] is True and view["finding_count"] == 1          # what was really read is still shown
    finally:
        if stub:
            stub.close()


def test_the_explicit_demo_keeps_its_labelled_demonstration():
    view = sp.deployment_inspection_view("")
    assert view["boundary"]["remediation"].startswith("simulated") and view["governed_action"] is not None and view["proposed_actions"]


def test_one_inspection_is_bounded_in_all_not_per_read(monkeypatch):
    monkeypatch.setattr(sp, "INSPECTION_LIMIT_S", 1.5)
    stub = di.StubDeployment(delay=5.0)
    try:
        t0 = time.monotonic()
        view = sp.deployment_inspection_view(stub.url, demonstrate_remediation=False)
        assert time.monotonic() - t0 < 4.0, "four slow reads must not add up"
        assert view["connected"] is False and view["finding_count"] is None
    finally:
        stub.close()
    assert sp.INSPECTION_LIMIT_S < 15, "the screen gives up after 15 seconds: the inspection must end first"


def test_the_feed_and_notifications_say_whether_their_count_is_an_answer(w, monkeypatch):
    def read():
        return w.get("/api/projects/main/today").json(), w.get("/api/projects/main/today/notifications").json()

    feed, note = read()
    assert note["count_known"] is True and note["count"] == 0 and feed["pending"]["state"] == "ok"

    def broken(self, *a, **k):
        raise OSError("disk went away")

    monkeypatch.setattr(GovernedWrites, "list", broken)
    feed, note = read()
    assert note["count_known"] is False and note["pending_state"]["state"] == "unavailable" and note["pending_state"]["count"] is None, note
    assert isinstance(note["pending"], list)                                    # the list of notifications keeps its name
    assert "nothing needs you" not in note["summary"].lower() and feed["pending"]["state"] == "unavailable"
