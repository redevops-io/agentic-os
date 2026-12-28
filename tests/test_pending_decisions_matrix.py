"""What waits for the person, as every surface says it: one reader, one answer, through the real app.

Found by an independent retest of the desktop 0.1.8 prerelease: with one agent proposal waiting (``/api/approvals``: 1), Sidekick answered
"Nothing needs you right now." and Today's headline said the same. The approval list read the approval center; Sidekick, Today and the Attention
view read producers that never looked at it. They now all read agentic_os/projects/pending.py, which answers ok (with the cards, or none),
unavailable, stale or forbidden, and "nothing needs you" is said only for ok with none.

The world is the real one: the local-capability gate, the real routes, the live provider the packaged app runs, a real governed-writes store on
disk, and a real agent proposing through the gateway. The only thing replaced is the store's read, to make it fail.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from agentic_os.projects.approval_center import ApprovalCenter, Card, Person
from agentic_os.projects.pending import FORBIDDEN, OK, STALE, UNAVAILABLE, NotAnswered, PendingDecisions
from tests._desktop_world import Agent, DesktopWorld

PROJECT = "main"
NOTHING = "Nothing needs you right now"
CANNOT = "I cannot tell right now"


def definition(app_id="field-notes", name="Field notes"):
    return {"schema": "aos.app-definition/v1", "id": app_id, "name": name, "version": 1, "summary": "Notes from visits.",
            "capabilities": [], "state": {"collections": [{"name": "notes", "max_records": 50, "fields": [
                {"name": "text", "type": "text", "required": True}]}]},
            "views": [{"id": "main", "title": "Notes", "blocks": [{"type": "records", "collection": "notes", "columns": ["text"]}]}]}


@pytest.fixture
def w(tmp_path, monkeypatch):
    # the installed app's stores for an agent's authority (what the packaged profile sets), so an agent can be given the permission to propose
    return DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
                                                              "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db")})


def connect(w, grants=("apps.use", "apps.install")):
    n = len(w.get("/api/local-agents").json()["agents"])                  # two agents cannot share a name: "notes agent", "notes agent 2", ...
    made = w.post("/api/local-agents", {"name": "notes agent" + (f" {n + 1}" if n else ""), "grants": list(grants), "days": 30})     # only the app's own screen gives these
    assert made.status_code == 200, made.text
    return made.json()["agent"]["id"], Agent(w, None, Path(made.json()["token_file"]).read_text().strip())


_n = [0]


def propose(w, agent=None, **kw) -> Dict[str, Any]:
    _n[0] += 1
    if agent is None:
        _, agent = connect(w)
    kw.setdefault("app_id", f"app-{_n[0]}")
    kw.setdefault("name", f"App {_n[0]}")
    out = agent.invoke("apps.request_install", definition=definition(**kw), idempotency_key=f"matrix-{_n[0]:06d}")
    assert out["status"] == "ok", out
    return out["output"]


def ask(w, text="what needs me today?") -> Dict[str, Any]:
    r = w.post("/api/sidekick", {"ctx": {"project": PROJECT}, "text": text})
    assert r.status_code == 200, r.text
    return r.json()


class Seen:
    """Every surface that says what waits, read at one moment."""

    def __init__(self, w):
        approvals = w.get("/api/approvals").json()
        self.badge = len(approvals["waiting"])                     # the Approvals menu badge is this list's length
        self.status = approvals["status"]
        self.sidekick = ask(w)
        feed = w.get(f"/api/projects/{PROJECT}/today").json()
        self.headline, self.feed_count = feed["headline"], feed["counts"]["needs_action"]
        self.priorities = w.get(f"/api/projects/{PROJECT}/priorities").json()
        self.attention = w.get(f"/api/projects/{PROJECT}/attention").json()
        self.notifications = w.get(f"/api/projects/{PROJECT}/today/notifications").json()
        self.ids = sorted(c["item_id"] for c in approvals["waiting"])
        dash = w.get("/api/dashboards/portfolio").json()                    # the Portfolio dashboard's "Waiting for a person"
        self.portfolio_summary = dash["summary"]
        self.portfolio = next(m for p in dash["panels"] if p["id"] == "summary" for m in p["metrics"] if m["id"] == "needs_you")
        self.portfolio_rows = len(w.get("/api/dashboards/portfolio/drill", params={"key": self.portfolio["drill"]}).json()["records"]) if self.portfolio.get("drill") else 0

    @property
    def attention_cards(self) -> List[dict]:
        return [a for a in self.attention if a["kind"] == "approval"]

    def agree(self, n: int) -> None:
        """All of them say ``n``, name the same cards, and none of them says 'nothing' unless n is 0 and the reader answered."""
        assert self.status["state"] == OK and self.status["count"] == n and self.badge == n, (n, self.status, self.badge)
        assert len(self.priorities["surfaced"]) == n and self.priorities["pending"]["count"] == n
        assert sorted(i["candidate_id"] for i in self.priorities["surfaced"]) == self.ids
        assert sorted(a["id"] for a in self.attention_cards) == self.ids
        assert self.feed_count == n and self.notifications["count"] == n
        assert self.portfolio["value"] == n and not self.portfolio["unknown"] and (f"{n} item{'' if n == 1 else 's'} waiting for a person" if n else "nothing is waiting for a person") in self.portfolio_summary, (self.portfolio, self.portfolio_summary)
        assert self.portfolio_rows == n
        dismissals = self.status["dismissals"]
        if n == 0:
            assert self.headline == f"{NOTHING}." and self.sidekick["text"].startswith(NOTHING)
            assert self.notifications["summary"] == "Nothing needs you" and self.sidekick["items"] == []
        else:
            assert self.headline == f"{n} thing{'s' if n != 1 else ''} need{'s' if n == 1 else ''} your decision."
            decidable = n - dismissals
            assert self.sidekick["text"].startswith(
                (f"{decidable} approval{' is' if decidable == 1 else 's are'} waiting for you." if decidable else "")
                + (" " if decidable and dismissals else "") + (f"{dismissals} item{' needs' if dismissals == 1 else 's need'} dismissal." if dismissals else "")), self.sidekick["text"]
            assert NOTHING not in self.sidekick["text"] and len(self.sidekick["items"]) == n
            assert {"label": "Open Approvals", "kind": "navigate", "ref": "approvals"} in self.sidekick["actions"]


def waiting(w) -> List[dict]:
    return w.get("/api/approvals").json()["waiting"]


def decide(w, card, decision):
    r = w.post(f"/api/approvals/{card['source']}/{card['id']}/decision", {"decision": decision, "digest": card["digest"]})
    assert r.status_code == 200, r.text
    return r.json()


# ── how many wait ─────────────────────────────────────────────────────────────────────────────────────────────
def test_nothing_waiting(w):
    Seen(w).agree(0)


def test_one_waiting_is_what_the_retest_found_missing(w):
    propose(w, name="Field notes")
    s = Seen(w)
    s.agree(1)
    assert "Field notes" in s.sidekick["text"] and s.priorities["surfaced"][0]["source_app"] == "Approvals"


def test_several_waiting_are_all_counted_and_named(w):
    agent = connect(w)[1]
    for _ in range(3):
        propose(w, agent)
    s = Seen(w)
    s.agree(3)
    assert len(set(s.ids)) == 3


def test_more_than_the_sentence_lists_are_still_all_counted(w):
    agent = connect(w)[1]
    for _ in range(7):
        propose(w, agent, name="Same title")                       # even when their titles are the same, none merges into another
    s = Seen(w)
    s.agree(7)
    assert "2 more in Approvals" in s.sidekick["text"]


# ── how a proposal stops waiting ──────────────────────────────────────────────────────────────────────────────
def test_a_proposal_that_is_approved_stops_waiting_everywhere(w):
    propose(w)
    Seen(w).agree(1)
    decide(w, waiting(w)[0], "approve")
    Seen(w).agree(0)


def test_a_proposal_that_is_rejected_stops_waiting_everywhere(w):
    agent = connect(w)[1]
    propose(w, agent)
    propose(w, agent)
    Seen(w).agree(2)
    decide(w, waiting(w)[0], "reject")
    Seen(w).agree(1)
    decide(w, waiting(w)[0], "reject")
    Seen(w).agree(0)


def test_a_proposal_nobody_decided_in_time_expires_and_stops_waiting_everywhere(w):
    propose(w)
    Seen(w).agree(1)
    store = w.app.state.governed_writes
    later = time.time() + store.ttl_s + 60
    store.clock = lambda: later
    Seen(w).agree(0)


def test_a_proposal_of_a_revoked_agent_waits_until_the_person_clears_it_and_every_surface_says_so(w):
    agent_id, agent = connect(w)
    propose(w, agent)
    assert w.post(f"/api/local-agents/{agent_id}/revoke", {}).status_code == 200
    s = Seen(w)
    s.agree(1)                                          # it cannot be approved any more, but it is still the person's to dismiss
    assert waiting(w)[0]["decisions"] == ["reject"] and waiting(w)[0]["requires_dismissal"] is True
    assert "1 item needs dismissal" in s.sidekick["text"] and "approval is waiting" not in s.sidekick["text"]
    decide(w, waiting(w)[0], "reject")
    Seen(w).agree(0)


def test_a_new_proposal_and_a_decision_show_at_once_without_a_restart(w):
    agent = connect(w)[1]
    Seen(w).agree(0)
    propose(w, agent)
    Seen(w).agree(1)
    propose(w, agent)
    Seen(w).agree(2)
    decide(w, waiting(w)[1], "reject")
    Seen(w).agree(1)


# ── restart ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_what_waits_survives_a_restart_and_what_was_decided_does_not_come_back(w):
    agent = connect(w)[1]
    propose(w, agent)
    propose(w, agent)
    propose(w, agent)
    decide(w, waiting(w)[0], "reject")
    before = Seen(w)
    before.agree(2)
    w.restart()
    after = Seen(w)
    after.agree(2)
    assert after.ids == before.ids
    for c in waiting(w):
        decide(w, c, "reject")
    w.restart()
    Seen(w).agree(0)


# ── what cannot be read is not "nothing" ──────────────────────────────────────────────────────────────────────
def break_store(w, monkeypatch):
    def unreadable(*a, **k):
        raise OSError("disk went away")
    monkeypatch.setattr(w.app.state.governed_writes, "list", unreadable)


def test_an_unreadable_store_with_nothing_known_is_unavailable_never_nothing(w, monkeypatch):
    break_store(w, monkeypatch)
    s = Seen(w)
    assert s.status["state"] == UNAVAILABLE and s.status["reason"] and s.badge == 0
    assert CANNOT in s.sidekick["text"] and NOTHING not in s.sidekick["text"] and "Nothing needs you" not in s.sidekick["text"]
    assert s.headline.startswith(CANNOT) and "Nothing" not in s.headline
    assert s.priorities["pending"]["state"] == UNAVAILABLE and s.priorities["surfaced"] == []
    assert [a["kind"] for a in s.attention] == ["unavailable"] and CANNOT in s.attention[0]["title"]
    assert s.feed_count == 0 and s.notifications["summary"].startswith(CANNOT) and "Nothing needs you" not in s.notifications["summary"]
    assert s.portfolio["value"] is None and s.portfolio["unknown"] == "source_unavailable" and "cannot tell" in s.portfolio_summary and "0 item(s)" not in s.portfolio_summary
    assert "disk went away" not in str((s.sidekick, s.status, s.headline, s.attention, s.portfolio_summary))          # the reason is stated, the internals are not


def test_an_unreadable_store_after_a_good_read_is_stale_with_when_and_never_nothing(w, monkeypatch):
    propose(w)
    Seen(w).agree(1)
    break_store(w, monkeypatch)
    s = Seen(w)
    assert s.status["state"] == STALE and s.status["count"] == 1 and s.status["as_of"] and s.badge == 1
    assert "cannot confirm" in s.sidekick["text"] and "waiting at" in s.sidekick["text"] and NOTHING not in s.sidekick["text"]
    assert "out of date" in s.headline and s.feed_count == 1
    assert s.portfolio["value"] == 1 and s.portfolio_summary.count("1 item waiting for a person") == 1              # the last known number, from a source that says it is stale
    dash = w.get("/api/dashboards/portfolio").json()
    assert [x["state"] for x in dash["sources"] if x["id"] == "approvals"] == ["stale"]
    assert any(a["kind"] == "unavailable" for a in s.attention) and len(s.attention_cards) == 1


def test_it_recovers_when_the_store_does(w, monkeypatch):
    propose(w)
    with monkeypatch.context() as m:
        break_store(w, m)
        assert Seen(w).status["state"] != OK
    Seen(w).agree(1)


def test_a_connected_application_that_does_not_answer_is_not_an_empty_one(tmp_path):
    class Spec:
        id, kind, display_name = "sentinel", "security", "Edge Sentinel"

    class Hub:
        up = False

        def specs(self):
            return [Spec()]

        def ready(self, _id):
            return self.up

    hub = Hub()
    source = PendingDecisions(ApprovalCenter(writes=None, hub=hub))
    person = Person("local-owner")
    down = source.read(person)
    assert down.state == UNAVAILABLE and "Edge Sentinel is unavailable" in down.reason and not down.nothing
    assert down.cannot_tell().startswith(CANNOT)
    hub.up = True
    hub.sentinel = lambda _id: type("S", (), {"actions": staticmethod(lambda **k: {"items": []})})()
    hub.qa = hub.sentinel
    hub.with_mode = lambda _id, a: a
    assert source.read(person).nothing                                 # only a product that answered, with nothing, is "nothing"


# ── whose they are ────────────────────────────────────────────────────────────────────────────────────────────
def test_a_caller_who_is_not_the_person_is_told_it_cannot_see_them_and_none_is_counted_for_it():
    class Never:
        def listing(self, *a, **k):
            raise AssertionError("the center must not be asked for someone who is not the person")

    seen = PendingDecisions(Never()).read(None)
    assert seen.state == FORBIDDEN and not seen.nothing and seen.cannot_tell().startswith(CANNOT)
    with pytest.raises(NotAnswered):
        seen.cards


def test_an_agent_cannot_read_the_persons_pending_list_by_any_route_it_has(w):
    agent_id, agent = connect(w, ("projects.read", "missions.read", "apps.use", "apps.install"))
    propose(w, agent)
    Seen(w).agree(1)
    # the screen's own routes need the session
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    for token in ("Bearer " + agent.token, None):
        c = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
        for path in ("/api/approvals", f"/api/projects/{PROJECT}/priorities", f"/api/projects/{PROJECT}/attention", f"/api/projects/{PROJECT}/today"):
            r = c.get(path, headers={"Authorization": token} if token else {})
            assert r.status_code in (401, 403), (path, r.status_code, r.text[:200])
            assert "approval:" not in r.text and "Field" not in r.text
    # the gateway's pending list is the deployment's attention rows: the person's approvals are not among them for an agent
    out = agent.invoke("missions.list_pending_approvals")
    assert "approval:" not in str(out) and "writes/" not in str(out), out


def test_a_second_session_of_the_same_person_sees_the_same_count(w):
    propose(w)
    other, _csrf = w.session()
    assert len(other.get("/api/approvals").json()["waiting"]) == 1
    assert other.post("/api/sidekick", json={"ctx": {"project": PROJECT}, "text": "what needs me?"},
                      headers={"X-Agentic-CSRF": _csrf}).json()["text"].startswith("1 approval is waiting")
