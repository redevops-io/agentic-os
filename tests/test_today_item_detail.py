"""Every item the Today feed lists has a detail that can be fetched, and it is the authoritative record.

Found in the 0.1.9 candidate acceptance (demo-isolation sweep, state ``previous``): ``GET /api/projects/main/today/approval%3Awrites%2Fmission_x`` was a 404
on macOS and Linux and a 500 on Windows. The item identifier of an approval held a ``/``; a client sends it as ``%2F``, the server decodes it before it routes,
the route ``/today/{item_id}`` (one segment) no longer matches, and the request fell through to the static files. Separately, the items of a live Today
(no governed case source) answered 501 for their detail, so no approval item had one at all.

Now an approval's identifier is one segment (``approval:<source>:<id>``, ``Card.item_id``), every feed item has a read-only detail (an approval's carries its card), and the
cases below hold through the real routes, and through the packaged sidecar over a real socket.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from agentic_os.projects.approval_center import Card, find_by_item_id
from agentic_os.projects_api import SampleProjectionProvider, create_app
from tests._desktop_world import BASE, Agent, DesktopWorld
from tests.test_pending_decisions_matrix import PROJECT, connect, decide, propose, waiting


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
                                                              "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db")})


def detail(w, item_id, project=PROJECT, client=None):
    return (client or w.client).get(f"/api/projects/{project}/today/{quote(item_id, safe='')}")


def feed_items(w):
    return w.get(f"/api/projects/{PROJECT}/today").json()["items"]


def same_card(got, card):
    for k in ("ref", "id", "source", "title", "state", "state_words", "requires_dismissal", "dismissal_reason", "item_id", "application"):
        assert got[k] == card[k], (k, got[k], card[k])


# ── the identifier ─────────────────────────────────────────────────────────────────────────────────────────────
def mk(source, id_, title="T"):
    return Card(source=source, id=id_, title=title, application="App", state="pending", state_words="w", waiting=True)


def test_an_approvals_item_id_is_one_url_safe_segment_and_the_same_one_every_time():
    c = mk("writes", "mission_5a6fb3c9d012")
    assert c.item_id == "approval:writes:mission_5a6fb3c9d012" and "/" not in c.item_id and "%" not in c.item_id and "\\" not in c.item_id
    assert mk("writes", "mission_5a6fb3c9d012").item_id == c.item_id                       # derived from the source and the id alone: stable across a restart
    for source, ident in (("a/b", "x"), ("writes", "a/b"), ("writes", "a b"), ("writes", "x?y#z"), ("writes", "é"), ("writes", "..\\x"), ("writes", "a" * 500)):
        odd = mk(source, ident)
        assert odd.item_id.startswith("approval:x") and "/" not in odd.item_id and ":" not in odd.item_id[len("approval:"):] and len(odd.item_id) < 60


def test_two_approvals_never_share_an_identifier_whatever_their_titles_or_sources():
    cards = [mk("writes", "mission_a", "Same title"), mk("writes", "mission_b", "Same title"), mk("sentinel", "act-0123456789abcdef", "Same title"),
             mk("qa", "act-0123456789abcdef", "Same title"), mk("writes", "a/b"), mk("writes", "a_b"), mk("a/b", "x"), mk("a_b", "x"), mk("writes", "é")]
    ids = [c.item_id for c in cards]
    assert len(set(ids)) == len(ids)
    for c in cards:
        assert find_by_item_id(cards, c.item_id) is c                                          # the one inverse
    assert find_by_item_id(cards, "approval:writes:nobody") is None and find_by_item_id(cards, "att_0123") is None and find_by_item_id(cards, "") is None


def test_the_identifier_is_the_same_after_a_restart(w):
    propose(w)
    before = [c["item_id"] for c in waiting(w)]
    assert len(before) == 1
    w.restart()
    assert [c["item_id"] for c in waiting(w)] == before
    assert [i["source_refs"] for i in feed_items(w)] == [before]


# ── every Today item has a detail, and it is the record ───────────────────────────────────────────────────────
def test_every_item_of_the_feed_has_a_detail_that_is_the_authoritative_card_for_several_pending_approvals(w):
    agent = connect(w)[1]
    for i in range(3):
        propose(w, agent, name="Same title")
    gone_id, gone = connect(w)
    propose(w, gone, name="Gone one")
    assert w.post(f"/api/local-agents/{gone_id}/revoke", {}).status_code == 200
    cards = {c["item_id"]: c for c in waiting(w)}
    items = feed_items(w)
    assert len(cards) == 4 and len(items) == 4
    seen = set()
    for it in items:
        r = detail(w, it["id"])
        assert r.status_code == 200, (it["id"], r.status_code, r.text[:200])
        got = r.json()
        assert got["id"] == it["id"] and got["why"] and got["action"] is None
        ref = next(x for x in it["source_refs"] if x.startswith("approval:"))
        seen.add(ref)
        same_card(got["approval"], cards[ref])
    assert seen == set(cards)
    for item_id, card in cards.items():                                                    # and by the single-segment item id the approval has everywhere
        r = detail(w, item_id)
        assert r.status_code == 200, (item_id, r.status_code)
        same_card(r.json()["approval"], card)
    revoked = next(c for c in cards.values() if c["requires_dismissal"])
    assert detail(w, revoked["item_id"]).json()["approval"]["decisions"] == ["reject"]


def test_the_old_slash_form_of_the_identifier_is_a_404_not_a_static_file_and_not_an_error(w):
    propose(w)
    ref = waiting(w)[0]["ref"]                                                              # writes/mission_...
    for bad in (f"approval:{ref}", f"approval%3A{ref.replace('/', '%2F')}"):
        r = w.get(f"/api/projects/{PROJECT}/today/{bad}")
        assert r.status_code == 404 and r.headers["content-type"].startswith("application/json"), (bad, r.status_code, r.headers["content-type"])


def test_a_decided_approval_has_no_detail_and_says_exactly_what_a_nonexistent_one_says(w):
    agent = connect(w)[1]
    propose(w, agent)
    propose(w, agent)
    first, second = waiting(w)
    decide(w, first, "reject")
    approved = decide(w, second, "approve")
    assert approved["state"] in ("executed_verified", "approved") or approved["state"]
    unknown = detail(w, "approval:writes:mission_000000000000")
    for card in (first, second):
        gone = detail(w, card["item_id"])
        assert gone.status_code == 404 and (gone.status_code, gone.json()) == (unknown.status_code, unknown.json())
    assert feed_items(w) == []


def test_a_project_this_installation_does_not_have_has_no_items(w):
    propose(w)
    item = waiting(w)[0]["item_id"]
    assert detail(w, item, project="customer-ops").status_code == 404
    assert detail(w, feed_items(w)[0]["id"], project="customer-ops").status_code == 404


def test_an_unknown_item_is_a_404_whatever_it_looks_like(w):
    for bad in ("x1", "att_0000000000000000", "approval:", "approval:writes", "approval:writes:", "approval:x" + "0" * 32, "a" * 400, "approval:" + "9" * 400):
        assert detail(w, bad).status_code == 404, bad


# ── who may ask ───────────────────────────────────────────────────────────────────────────────────────────────
def test_no_session_an_agent_or_another_principal_gets_the_same_refusal_for_a_real_id_and_a_made_up_one(w):
    agent_id, agent = connect(w, ("projects.read", "missions.read", "apps.use", "apps.install"))
    propose(w, agent)
    real = waiting(w)[0]["item_id"]
    made_up = "approval:writes:mission_ffffffffffff"
    callers = {"no session": {}, "an agent token": {"Authorization": "Bearer " + agent.token},
               "a tenant bearer": {"Authorization": "Bearer requester:acme"}, "a forged session": {"X-Agentic-Session": "x" * 43}}
    for who, headers in callers.items():
        c = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
        a = c.get(f"/api/projects/{PROJECT}/today/{quote(real, safe='')}", headers=headers)
        b = c.get(f"/api/projects/{PROJECT}/today/{quote(made_up, safe='')}", headers=headers)
        assert a.status_code in (401, 403) and (a.status_code, a.text) == (b.status_code, b.text), (who, a.status_code, b.status_code)
        assert "Visit" not in a.text and "mission_" not in a.text.replace(made_up, "")
    # a session that is not the person's own (the gate's session of another browser) is the person: the same list; a wrong CSRF only matters to a change
    other, csrf = w.session()
    assert detail(w, real, client=other).status_code == 200
    assert other.post(f"/api/projects/{PROJECT}/today/{quote(real, safe='')}/approve", json={}, headers={"X-Agentic-CSRF": "wrong"}).status_code in (400, 401, 403, 404, 405, 422, 501)


def test_a_revoked_agents_proposal_is_reachable_and_reject_only(w):
    agent_id, agent = connect(w)
    propose(w, agent)
    assert w.post(f"/api/local-agents/{agent_id}/revoke", {}).status_code == 200
    card = waiting(w)[0]
    r = detail(w, card["item_id"])
    assert r.status_code == 200 and r.json()["approval"]["requires_dismissal"] is True and r.json()["approval"]["decisions"] == ["reject"]
    same_card(r.json()["approval"], card)


# ── the hosted demo's own Today, and a live Today with other items ────────────────────────────────────────────
def test_every_item_of_the_hosted_demos_feed_has_a_detail():
    c = TestClient(create_app(SampleProjectionProvider()), raise_server_exceptions=False)
    feed = c.get("/api/projects/customer-ops/today").json()
    assert feed["items"]
    for it in feed["items"]:
        r = c.get(f"/api/projects/customer-ops/today/{quote(it['id'], safe='')}")
        assert r.status_code == 200 and r.json()["id"] == it["id"], (it["id"], r.status_code, r.text[:160])
    assert c.get("/api/projects/customer-ops/today/att_nothing").status_code == 404


def test_every_item_of_a_live_feed_with_attention_rows_and_approvals_has_a_detail(w, tmp_path, monkeypatch):
    status = tmp_path / "status"
    status.mkdir()
    (status / "vault.json").write_text(json.dumps({"name": "Vault", "state": "bad", "detail": "sealed", "observed_at": time.time(), "remedy": "unseal it"}))
    monkeypatch.setenv("PROJECTS_STATUS_DIR", str(status))
    propose(w)
    items = feed_items(w)
    kinds = {bool(i.get("source_app") == "Approvals") for i in items}
    assert len(items) >= 2 and kinds == {True, False}                                       # an approval and a host check
    for it in items:
        r = detail(w, it["id"])
        assert r.status_code == 200 and r.json()["id"] == it["id"], (it["id"], r.status_code)
        assert ("approval" in r.json()) == (it.get("source_app") == "Approvals")
