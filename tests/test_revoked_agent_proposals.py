"""A proposal whose agent was disconnected cannot be approved or run by anyone. It can only be dismissed, and every surface says so.

The refusal is the server's: the approval center will not offer approve, the governed-writes service refuses it when asked directly, nothing is
executed, the attempt leaves an audit row, and rejecting still works. The payload, Sidekick and Today say "dismissal", not "approval".
"""
from __future__ import annotations

import pytest

from agentic_os.governed_writes.service import WriteError
from tests._desktop_world import DesktopWorld
from tests.test_pending_decisions_matrix import PROJECT, Seen, ask, connect, propose, waiting


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
                                                              "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db")})


def revoked_proposal(w, app_id="revoked-app"):
    agent_id, agent = connect(w)
    made = propose(w, agent, app_id=app_id, name="Revoked app")
    assert w.post(f"/api/local-agents/{agent_id}/revoke", {}).status_code == 200
    return made["request_id"]


def installed(w):
    return [a["app_id"] for a in w.get("/api/applications").json()["applications"]]


def test_the_payload_marks_it_reject_only_with_a_plain_reason_and_the_existing_fields_are_unchanged(w):
    rid = revoked_proposal(w)
    card = waiting(w)[0]
    assert card["id"] == rid and card["decisions"] == ["reject"] and card["requires_dismissal"] is True
    assert card["dismissal_reason"] == "this agent was disconnected; you can only dismiss this"
    for field in ("source", "id", "title", "application", "state", "state_words", "digest", "blocked", "waiting", "ref", "changes"):
        assert field in card
    assert card["waiting"] is True and "revoked" in card["blocked"]
    status = w.get("/api/approvals").json()["status"]
    assert status["count"] == 1 and status["dismissals"] == 1


def test_an_approval_of_it_is_refused_with_a_typed_reason_nothing_runs_and_the_attempt_leaves_a_row(w):
    rid = revoked_proposal(w)
    card = waiting(w)[0]
    r = w.post(f"/api/approvals/writes/{rid}/decision", {"decision": "approve", "digest": card["digest"]})
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["error"] == "refused" and detail["code"] == "requires_dismissal" and "revoked" in detail["detail"]
    assert installed(w) == []                                            # nothing was executed
    assert w.get(f"/api/approvals/writes/{rid}").json()["state"] == "pending"        # and it still waits to be dismissed
    rows = w.app.state.governed_writes.refusals(rid)
    assert len(rows) == 1 and rows[0]["decision"] == "approve" and "disconnected" in rows[0]["reason"] and rows[0]["approver"]


def test_the_service_itself_refuses_an_approval_whatever_asked(w):
    rid = revoked_proposal(w)
    store = w.app.state.governed_writes
    digest = waiting(w)[0]["digest"]
    with pytest.raises(WriteError) as e:
        store.decide(rid, approve=True, digest=digest, approver="local-owner", tenant=None, principal=None)     # not through the screen's route at all
    assert e.value.code == "denied" and "revoked" in e.value.detail
    assert installed(w) == [] and store.get(rid)["state"] == "pending"


def test_rejecting_it_works_and_it_stops_waiting_everywhere(w):
    rid = revoked_proposal(w)
    Seen(w).agree(1)
    r = w.post(f"/api/approvals/writes/{rid}/decision", {"decision": "reject", "digest": waiting(w)[0]["digest"]})
    assert r.status_code == 200 and r.json()["state"] == "rejected"
    Seen(w).agree(0)
    assert installed(w) == []


def test_every_surface_counts_it_once_and_calls_it_dismissal(w):
    agent_id, agent = connect(w)
    propose(w, agent, app_id="live-one", name="Live one")                        # one that can still be decided
    gone_id, gone = connect(w)
    propose(w, gone, app_id="gone-one", name="Gone one")
    assert w.post(f"/api/local-agents/{gone_id}/revoke", {}).status_code == 200
    s = Seen(w)
    s.agree(2)
    assert s.sidekick["text"].startswith("1 approval is waiting for you. 1 item needs dismissal.")
    rows = {i["candidate_id"]: i for i in s.priorities["surfaced"]}
    assert sorted(i["requires_dismissal"] for i in rows.values()) == [False, True]
    assert sorted(a["requires_dismissal"] for a in s.attention_cards) == [False, True]
    assert "Open Approvals and dismiss" in [i["proposed_action"] for i in rows.values()]
    assert s.feed_count == 2 and s.status["dismissals"] == 1


def test_an_expired_authority_is_dismissal_too(w):
    import time
    made = w.post("/api/local-agents", {"name": "brief", "grants": ["apps.use", "apps.install"], "days": 4 / 86400}).json()
    from pathlib import Path
    from tests._desktop_world import Agent
    agent = Agent(w, None, Path(made["token_file"]).read_text().strip())
    propose(w, agent)
    time.sleep(5)
    card = waiting(w)[0]
    assert card["requires_dismissal"] is True and card["decisions"] == ["reject"] and "expired" in card["dismissal_reason"]
