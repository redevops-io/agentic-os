"""A connected agent reads a registered source only if the PERSON authorized that source for THAT agent, in the session that registered it.

Owner requirement (binding): the default for every agent is no source, even with ``knowledge.read`` (the grant alone reads nothing; ``sources.read`` names
only the authorized sources). The authorization is a property of the registration (``DesktopSourceAuthority.set_agent_sources``), so it ends with it: Remove,
sign-out, expiry, restart, revoking the agent or its ``knowledge.read`` grant. Nothing is persisted; ids are session-scoped. Only the person's own session
(with the CSRF header) can change it; an agent token cannot.
"""
from __future__ import annotations

import json

import pytest

from agentic_os.local_agents import LocalAgentStore
from tests._desktop_world import DesktopWorld

Q = "enterprise discount ceiling"
FIGURE = "17 percent"


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def folder(w, name="my-notes", text="# Pricing\n\nThe enterprise discount ceiling is 17 percent.\n"):
    return w.folder(name, {"pricing.md": text})


def reads(agent, q=Q) -> bool:
    return FIGURE in json.dumps(agent.invoke("knowledge.search", query=q).get("output"))


def sid_of(w, client=None):
    return [s["source_id"] for s in w.listing(client)]


def put(w, agent, ids, client=None, csrf=None):
    return w.put(f"/api/local-agents/{agent.record.id}/sources", {"source_ids": list(ids)}, client, csrf)


def get(w, agent, client=None):
    return w.get(f"/api/local-agents/{agent.record.id}/sources", client)


def reader(w):
    return w.connect_agent(["projects.read", "sources.read", "knowledge.read"])


# ── the default ───────────────────────────────────────────────────────────────────────────────────────────
def test_the_default_is_no_source_and_the_grant_alone_reads_nothing(w):
    w.register(folder(w))
    a = reader(w)
    out = a.invoke("knowledge.search", query=Q)
    assert out["status"] == "ok" and out["output"]["passages"] == [] and "no source is authorized" in out["note"] and FIGURE not in json.dumps(out)
    assert "my-notes" not in json.dumps(a.invoke("sources.search", query="notes")["output"])          # sources.read names nothing the person did not authorize
    listed = get(w, a).json()["sources"]
    assert len(listed) == 1 and listed[0]["allowed"] is False and set(listed[0]) == {"source_id", "name", "kind", "allowed"}


def test_authorizing_a_source_for_one_agent_does_not_authorize_another(w):
    w.register(folder(w))
    a, b = reader(w), reader(w)
    assert put(w, a, sid_of(w)).status_code == 200
    assert reads(a) and not reads(b)
    assert [s["allowed"] for s in get(w, a).json()["sources"]] == [True] and [s["allowed"] for s in get(w, b).json()["sources"]] == [False]
    assert put(w, b, sid_of(w)).status_code == 200
    assert reads(a) and reads(b)
    assert put(w, a, []).status_code == 200                        # withdrawing for a leaves b alone
    assert not reads(a) and reads(b)


def test_the_set_is_per_source_and_a_replacement_not_an_addition(w):
    w.register(folder(w, "one", "The enterprise discount ceiling is 17 percent.\n"))
    w.register(folder(w, "two", "The enterprise discount ceiling is 23 percent.\n"))
    a = reader(w)
    by_name = {s["name"].split(" ")[0]: s["source_id"] for s in w.listing()}
    assert put(w, a, [by_name["one"]]).status_code == 200
    out = json.dumps(a.invoke("knowledge.search", query=Q)["output"])
    assert "17 percent" in out and "23 percent" not in out
    assert "one" in json.dumps(a.invoke("sources.search", query="")["output"]) and "two" not in json.dumps(a.invoke("sources.search", query="")["output"])
    assert put(w, a, [by_name["two"]]).status_code == 200            # replaces
    out = json.dumps(a.invoke("knowledge.search", query=Q)["output"])
    assert "23 percent" in out and "17 percent" not in out


def test_sources_read_lists_only_the_authorized_names(w):
    w.register(folder(w, "alpha-notes"))
    w.register(folder(w, "beta-notes"))
    a = w.connect_agent(["projects.read", "sources.read"])         # no knowledge.read: names only
    ids = {s["name"].split(" ")[0]: s["source_id"] for s in w.listing()}
    assert "notes" not in json.dumps(a.invoke("sources.search", query="notes")["output"])
    put(w, a, [ids["beta-notes"]])
    shown = json.dumps(a.invoke("sources.search", query="notes")["output"])
    assert "beta-notes" in shown and "alpha-notes" not in shown
    assert a.invoke("knowledge.search", query=Q)["status"] != "ok"        # names are not content: the grant is still required


# ── another session ───────────────────────────────────────────────────────────────────────────────────────
def test_a_second_session_cannot_see_or_authorize_the_first_sessions_source(w):
    w.register(folder(w))
    a = reader(w)
    mine = sid_of(w)
    c2, csrf2 = w.session()
    assert get(w, a, c2).json()["sources"] == []                    # not listed
    r = put(w, a, mine, c2, csrf2)
    assert r.status_code == 422 and not reads(a)                    # refused: the id is not a registration of THAT session
    assert put(w, a, mine).status_code == 200 and reads(a)
    assert put(w, a, [], c2, csrf2).status_code == 200              # an empty set from session two changes nothing of session one's
    assert reads(a)


def test_an_id_that_was_never_registered_or_is_gone_is_refused_and_changes_nothing(w):
    w.register(folder(w))
    a = reader(w)
    ids = sid_of(w)
    assert put(w, a, ids).status_code == 200
    for bad in (["src-nothing"], ids + ["src-nothing"], [""], "x", [1]):
        assert w.put(f"/api/local-agents/{a.record.id}/sources", {"source_ids": bad}).status_code in (422,)
    assert reads(a)                                                 # the refused requests changed nothing
    assert w.put(f"/api/local-agents/{a.record.id}/sources", {"source_ids": ids, "extra": 1}).status_code == 422
    w.remove(ids[0])
    assert put(w, a, ids).status_code == 422                        # a removed source's id is no longer one


def test_an_unknown_or_revoked_agent_has_no_sources_route(w):
    w.register(folder(w))
    a = reader(w)
    assert w.get("/api/local-agents/agent-000000000000/sources").status_code == 404
    assert w.put("/api/local-agents/agent-000000000000/sources", {"source_ids": sid_of(w)}).status_code == 404
    assert w.post(f"/api/local-agents/{a.record.id}/revoke").status_code == 200
    assert get(w, a).status_code == 404 and put(w, a, sid_of(w)).status_code == 404


# ── what ends it ──────────────────────────────────────────────────────────────────────────────────────────
def test_removal_ends_it_and_a_new_registration_is_a_new_choice(w):
    d = folder(w)
    w.register(d)
    a = reader(w)
    put(w, a, sid_of(w))
    assert reads(a)
    w.remove(sid_of(w)[0])
    assert not reads(a) and "no source is authorized" in a.invoke("knowledge.search", query=Q)["note"]
    w.register(d)                                                   # the same folder again: the same id, but not the same authorization
    assert sid_of(w) and not reads(a) and get(w, a).json()["sources"][0]["allowed"] is False
    put(w, a, sid_of(w))
    assert reads(a)


def test_registering_a_folder_again_does_not_carry_the_authorization_over(w):
    d = folder(w)
    w.register(d)
    a = reader(w)
    put(w, a, sid_of(w))
    w.register(d)                                                   # replaces the registration in place
    assert not reads(a)


def test_sign_out_ends_it_and_the_next_session_starts_with_nothing(w):
    d = folder(w)
    w.register(d)
    a = reader(w)
    put(w, a, sid_of(w))
    assert reads(a)
    w.signout()
    assert not reads(a)
    c2, csrf2 = w.session()
    w.register(d, c2, csrf2)
    assert not reads(a) and get(w, a, c2).json()["sources"][0]["allowed"] is False


def test_expiry_ends_it(w):
    w.register(folder(w))
    a = reader(w)
    put(w, a, sid_of(w))
    assert reads(a)
    w.authority._stop_sweeper()
    w.authority._registrations[0].session.expires = (0.0, 0.0)
    assert not reads(a)


def test_a_restart_ends_it_and_nothing_is_stored(w, tmp_path):
    d = folder(w)
    w.register(d)
    a = reader(w)
    put(w, a, sid_of(w))
    assert reads(a)
    w.restart()
    assert not reads(a) and w.listing() == []
    w.register(d)
    assert not reads(a) and get(w, a).json()["sources"][0]["allowed"] is False
    for p in tmp_path.rglob("*"):                                    # no file holds an allowlist of source ids or of an agent's sources
        if p.is_file() and p.suffix in (".json", ".jsonl", ".db", ".sqlite", ".txt") and "audit" not in p.parts:
            assert a.record.id + '"' not in p.read_text(errors="replace") or p.name == "agents.json", p


def test_revoking_the_agent_ends_it_and_the_authorization_does_not_outlive_the_agent(w):
    w.register(folder(w))
    a = reader(w)
    put(w, a, sid_of(w))
    assert reads(a)
    assert w.post(f"/api/local-agents/{a.record.id}/revoke").status_code == 200
    assert a.invoke("knowledge.search", query=Q).get("status") != "ok"
    assert all(a.record.id not in r.agents for r in w.authority._registrations)


def test_revoking_the_agents_grant_ends_it_even_if_it_is_given_back(w, monkeypatch):
    w.register(folder(w))
    a = reader(w)
    put(w, a, sid_of(w))
    assert reads(a)
    store = LocalAgentStore(w.agents_dir)
    records = store._load()
    for r in records:
        if r.id == a.record.id:
            r.grants = ("projects.read", "sources.read")           # knowledge.read withdrawn
    store._save(records)
    assert a.invoke("knowledge.search", query=Q).get("status") != "ok"
    for r in records:
        if r.id == a.record.id:
            r.grants = ("projects.read", "sources.read", "knowledge.read")
    store._save(records)                                            # the grant comes back: the authorization did not
    assert not reads(a)


# ── who may change it ─────────────────────────────────────────────────────────────────────────────────────
def test_an_agent_cannot_call_the_authorization_routes(w):
    from fastapi.testclient import TestClient

    from tests._desktop_world import BASE
    w.register(folder(w))
    a = reader(w)
    other = reader(w)
    c = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    h = {"Authorization": f"Bearer {a.token}"}
    for method, path, body in (("GET", f"/api/local-agents/{a.record.id}/sources", None), ("PUT", f"/api/local-agents/{a.record.id}/sources", {"source_ids": sid_of(w)}),
                               ("PUT", f"/api/local-agents/{other.record.id}/sources", {"source_ids": sid_of(w)})):
        r = c.request(method, path, json=body, headers=h)
        assert r.status_code in (401, 403, 404), (method, path, r.status_code)
    assert not reads(a) and not reads(other)
    # nor the person's own session without the CSRF header, nor a request with no session at all
    assert w.client.put(f"/api/local-agents/{a.record.id}/sources", json={"source_ids": sid_of(w)}).status_code in (401, 403)
    assert c.put(f"/api/local-agents/{a.record.id}/sources", json={"source_ids": sid_of(w)}).status_code in (401, 403)
    assert not reads(a)


def test_the_routes_are_human_only_in_the_policy_table(w):
    from fastapi import FastAPI

    from agentic_os.projects import desktop_api
    policies = desktop_api.mount(FastAPI(), center=None, agents=LocalAgentStore(w.agents_dir), app_store=None, grantable=dict)
    p = policies["PUT /api/local-agents/{agent_id}/sources"]
    assert p.access == "human_only" and p.capability == "desktop.authorize_agent_sources" and p.permission == "writes:decide"


# ── audit ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_every_change_is_recorded_in_the_hash_chained_log_without_document_text(w):
    secret = "zebra-calendar-4471"
    w.register(folder(w, text=f"The enterprise discount ceiling is 17 percent. Code word {secret}.\n"))
    a = reader(w)
    put(w, a, sid_of(w))
    put(w, a, [])
    put(w, a, sid_of(w))
    w.post(f"/api/local-agents/{a.record.id}/revoke")
    lines = [json.loads(x) for x in w.audit_path.read_text().splitlines() if x.strip()]
    actions = [(r["action"], r.get("reason")) for r in lines if r.get("agent_id") == a.record.id]
    assert actions == [("agent_authorize", "user_request"), ("agent_withdraw", "user_request"), ("agent_authorize", "user_request"), ("agent_withdraw", "agent_revoked")]
    text = w.audit_path.read_text()
    assert secret not in text and "17 percent" not in text and "ceiling" not in text.replace("discount ceiling", "")
    assert w.authority.audit.verify()["ok"] is True


def test_a_grant_that_cannot_be_recorded_is_not_given(w, monkeypatch):
    w.register(folder(w))
    a = reader(w)
    from agentic_os import desktop_sources as ds

    def boom(self, receipt):
        raise ds.AuditUnavailable("OSError")
    monkeypatch.setattr(ds.SourceAuditLog, "append", boom)
    r = put(w, a, sid_of(w))
    assert r.status_code == 503 and not reads(a)
    assert get(w, a).json()["sources"][0]["allowed"] is False
