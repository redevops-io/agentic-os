"""What the pending reader kept from its last good read (to say "this is what was waiting") cannot cross a session or an authorization boundary.

It is kept per person and per session, with the authorization epoch (what the person's connected agents and grants were). It is dropped when
the session ends, when an agent is connected, revoked or given other grants, and it is never shown to another session, to an agent's token, or
after any of those: then the answer is "I cannot tell right now", not an old list.
"""
from __future__ import annotations

import pytest

from agentic_os.projects.approval_center import Person
from agentic_os.projects.pending import FORBIDDEN, OK, STALE, UNAVAILABLE, PendingDecisions
from tests._desktop_world import BASE, DesktopWorld
from tests.test_pending_decisions_matrix import PROJECT, ask, connect, propose, waiting


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
                                                              "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db")})


def status(w, client=None):
    return (client or w.client).get("/api/approvals").json()["status"]


def break_store(w, monkeypatch):
    def unreadable(*a, **k):
        raise OSError("gone")
    monkeypatch.setattr(w.app.state.governed_writes, "list", unreadable)


def test_a_second_session_never_sees_the_first_sessions_stale_cards(w, monkeypatch):
    propose(w)
    assert status(w)["state"] == OK
    other, _csrf = w.session()
    break_store(w, monkeypatch)
    assert status(w)["state"] == STALE and status(w)["count"] == 1               # the session that read them is told what it saw, as stale
    assert status(w, other)["state"] == UNAVAILABLE and status(w, other)["count"] is None       # another session of the same person is not
    assert other.get("/api/approvals").json()["waiting"] == []


def test_a_stale_list_is_dropped_when_an_agent_is_revoked(w, monkeypatch):
    agent_id, agent = connect(w)
    propose(w, agent)
    assert status(w)["state"] == OK
    assert w.post(f"/api/local-agents/{agent_id}/revoke", {}).status_code == 200
    break_store(w, monkeypatch)
    assert status(w)["state"] == UNAVAILABLE                    # the authorization changed since the read: what it showed is not kept
    assert "cannot tell" in ask(w)["text"] and "waiting at" not in ask(w)["text"]


def test_a_stale_list_is_dropped_when_grants_change(w, monkeypatch):
    propose(w)
    assert status(w)["state"] == OK
    connect(w, ("projects.read",))                              # another agent, with other grants, is connected
    break_store(w, monkeypatch)
    assert status(w)["state"] == UNAVAILABLE


def test_a_stale_list_is_kept_while_nothing_about_authorization_changed(w, monkeypatch):
    propose(w)
    assert status(w)["state"] == OK
    break_store(w, monkeypatch)
    assert status(w)["state"] == STALE and ask(w)["text"].startswith("I cannot confirm right now")


def test_signing_out_drops_what_was_kept_and_the_old_session_reads_nothing(w, monkeypatch):
    propose(w)
    old, old_csrf = w.client, w.csrf
    assert status(w)["state"] == OK
    pending = w.app.state.pending_decisions
    assert pending._last
    assert w.signout().status_code in (200, 204)
    assert pending._last == {}                                  # dropped at the sign-out, before anything asks again
    break_store(w, monkeypatch)
    assert old.get("/api/approvals").status_code == 401         # the person's own authorization is gone: the gate answers, not the reader
    again, _csrf = w.session()
    assert status(w, again)["state"] == UNAVAILABLE             # a new session starts from nothing: unavailable, not the old list


def test_a_revoked_agents_token_is_forbidden_and_never_gets_a_list_stale_or_not(w, monkeypatch):
    agent_id, agent = connect(w, ("projects.read", "missions.read", "apps.use", "apps.install"))
    propose(w, agent)
    assert status(w)["state"] == OK
    assert w.post(f"/api/local-agents/{agent_id}/revoke", {}).status_code == 200
    break_store(w, monkeypatch)
    from fastapi.testclient import TestClient
    c = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    for path in ("/api/approvals", f"/api/projects/{PROJECT}/priorities", f"/api/projects/{PROJECT}/attention", f"/api/projects/{PROJECT}/today"):
        r = c.get(path, headers={"Authorization": "Bearer " + agent.token})
        assert r.status_code in (401, 403) and "approval:" not in r.text and "waiting at" not in r.text, (path, r.status_code)


class Center:
    def __init__(self):
        self.cards, self.fail = [], False

    def listing(self, person, recent=0):
        if self.fail:
            raise OSError("down")
        return {"waiting": list(self.cards), "recent": [], "problems": []}


def test_the_reader_itself_keys_what_it_kept_by_principal_session_and_epoch():
    from agentic_os.projects.approval_center import Card
    center, epoch = Center(), ["e1"]
    center.cards = [Card(source="writes", id="a", title="t", application="x", state="pending", state_words="w", waiting=True)]
    r = PendingDecisions(center, epoch=lambda: epoch[0])
    s1, s2, me, you = object(), object(), Person("local-owner"), Person("someone-else")
    assert r.read(me, session=s1).state == OK
    center.fail = True
    assert r.read(me, session=s1).state == STALE
    assert r.read(me, session=s2).state == UNAVAILABLE           # another session
    assert r.read(you, session=s1).state == UNAVAILABLE          # another principal, even on the same session object
    assert r.read(None, session=s1).state == FORBIDDEN
    epoch[0] = "e2"
    assert r.read(me, session=s1).state == UNAVAILABLE           # the epoch moved
    center.fail = False
    assert r.read(me, session=s1).state == OK
    center.fail = True
    assert r.read(me, session=s1).state == STALE
    r.forget([s1])
    assert r.read(me, session=s1).state == UNAVAILABLE           # the session ended
    assert r._last == {}
