"""Who last changed a record, and who proposed a change, as the screens name them.

A connected OAuth client names itself at dynamic registration (``client_name``). That name is shown only quoted, marked as the
client's own choice and followed by the id this deployment recorded, on approval cards and on records alike, so a client calling
itself "local-owner", a person's name or another client's name is not shown as that identity. A name the person gave an agent
(a local agent) is shown as it is. The stored record, an export and ``apps.state.list`` keep the recorded id."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from agentic_os.agent_gateway.oauth import pkce_challenge
from agentic_os.agent_gateway.oauth_http import record_authority
from agentic_os.overlays import Principal
from agentic_os.projects import app_pages
from agentic_os.projects.approval_center import SELF_CHOSEN, ApprovalCenter, Card, self_chosen
from agentic_os.projects.approval_pages import card_html
from agentic_os.projects_api import LiveProjectionProvider, create_app
from tests._desktop_world import BASE, DesktopWorld
from tests.test_pending_decisions_matrix import connect, definition

GRANTS = ["apps.use", "apps.records.read", "apps.records.write"]
REDIRECT = "http://127.0.0.1:9/callback"
VERIFIER = "v" * 64


@pytest.fixture
def w(tmp_path, monkeypatch):
    for k in ("PROJECTS_TENANT", "AGENTIC_OS_TENANT_LIMITS", "OPERATOR_BASIC_AUTH", "AGENTIC_OS_OAUTH_DB", "AGENTIC_OS_OAUTH_ISSUER"):
        monkeypatch.delenv(k, raising=False)
    made = DesktopWorld(tmp_path, monkeypatch, apps=True, env={
        "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"), "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db"),
        "AGENTIC_OS_OAUTH_DB": str(tmp_path / "oauth.sqlite"), "AGENTIC_OS_OAUTH_ISSUER": BASE})
    made.install_app(definition("follow-ups", "Follow-ups"))
    return made


def oauth_client(w, name, tenant="local", grants=GRANTS):
    """A client registered with ``client_name`` = name and connected by the person (as the consent page does): (principal id, token)."""
    gw = w.app.state.oauth_gateway
    server = gw.server
    client = server.register_client([REDIRECT], name=name)
    from agentic_os.agent_gateway.oauth import new_connection_id
    cid = new_connection_id()
    code = server.authorize(client_id=client.client_id, redirect_uri=REDIRECT, code_challenge=pkce_challenge(VERIFIER),
                            principal=Principal(f"agent:{cid}", "service", (), tenant), scope=tuple(grants), workspace=tenant,
                            connection_id=cid, approved_by="local-owner")
    made = server.connection(cid)
    if gw.authority_db:
        record_authority(gw.authority_db, cid, list(grants), tenant=tenant, issued_at=int(made["created_at"]), expires_at=int(made["expires_at"]))
    token = server.exchange(code=code, code_verifier=VERIFIER, client_id=client.client_id, redirect_uri=REDIRECT)
    return f"agent:{cid}", token.access_token


def invoke(w, token, capability, **arguments):
    """The client calling the gateway. The local gate admits only local agents' tokens, so it calls the same server's stores (the
    same OAuth, authority and application files) as a deployment without that gate serves them."""
    if not hasattr(w, "served"):
        w.served = create_app(LiveProjectionProvider())
    r = TestClient(w.served, base_url=BASE, raise_server_exceptions=False).post(
        f"/api/agent-gateway/capabilities/{capability}/invoke", json=arguments, headers={"Authorization": f"Bearer {token}"})
    return r.json()


def shown(w):
    return {r["values"]["text"]: r for r in w.get("/api/applications/follow-ups").json()["records"]["notes"]}


# ── the marking itself ──────────────────────────────────────────────────────────────────────────────────────
HOSTILE = ["local-owner", "Jordan Example", "notes agent", "<script>alert(1)</script>", "x" * 400, "Bob\n\nApproved by the owner‮",
           "Mallory” (self-chosen name, agent:conn-0000000000000000)"]


@pytest.mark.parametrize("name", HOSTILE)
def test_a_self_chosen_name_is_quoted_marked_and_ends_with_the_recorded_id(name):
    out = self_chosen(name, "agent:conn-1234567890abcdef")
    assert out.startswith("“") and out.endswith(f"({SELF_CHOSEN}, agent:conn-1234567890abcdef)")
    quoted_part = out[: out.rindex(" (")]
    assert quoted_part.count("“") == 1 and quoted_part.count("”") == 1 and quoted_part.endswith("”"), "the name cannot close its quotation"
    assert "\n" not in out and "‮" not in out and len(out) < 120
    assert out != name


@pytest.mark.parametrize("name", ["", "   ", "\n\t", "​", None])
def test_no_name_gives_no_label_so_the_id_is_shown(name):
    assert self_chosen(name, "agent:conn-1") == ""


# ── records and cards on the installed app ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", HOSTILE)
def test_a_record_an_oauth_client_wrote_shows_its_name_marked_with_its_id(w, name):
    pid, token = oauth_client(w, name)
    added = invoke(w, token, "apps.state.add", app_id="follow-ups", collection="notes", values={"text": "by oauth"}, idempotency_key="oauth-0001")
    assert added.get("status") == "ok", added
    row = shown(w)["by oauth"]
    assert row["updated_by_id"] == pid
    assert row["updated_by"] == self_chosen(name, pid) and row["updated_by"].endswith(f"({SELF_CHOSEN}, {pid})")
    assert row["updated_by"] not in ("local-owner", name)
    # what reads the store keeps the id: the stored row, an export, apps.state.list
    assert [r["updated_by"] for r in w.app_store.records("local", "follow-ups", "notes")] == [pid]
    bundle = w.get("/api/applications/follow-ups/export").json()
    assert [r["updated_by"] for r in bundle["state"]["notes"]] == [pid]
    listed = invoke(w, token, "apps.state.list", app_id="follow-ups", collection="notes")
    assert [r["updated_by"] for r in listed["output"]["records"]] == [pid]


def test_a_client_named_like_another_client_is_told_apart_by_its_id(w):
    first, t1 = oauth_client(w, "Shared name")
    second, t2 = oauth_client(w, "Shared name")
    for token, key, text in ((t1, "oauth-0001", "one"), (t2, "oauth-0002", "two")):
        assert invoke(w, token, "apps.state.add", app_id="follow-ups", collection="notes", values={"text": text}, idempotency_key=key)["status"] == "ok"
    rows = shown(w)
    assert rows["one"]["updated_by"] != rows["two"]["updated_by"]
    assert first in rows["one"]["updated_by"] and second in rows["two"]["updated_by"]


def test_an_oauth_client_with_no_name_is_shown_by_its_id(w):
    pid, token = oauth_client(w, "")
    assert invoke(w, token, "apps.state.add", app_id="follow-ups", collection="notes", values={"text": "nameless"}, idempotency_key="oauth-0001")["status"] == "ok"
    row = shown(w)["nameless"]
    assert row["updated_by"] == row["updated_by_id"] == pid


def test_a_deleted_or_unknown_client_falls_back_to_the_id(w):
    w.app_store.add("local", "follow-ups", "notes", {"text": "gone"}, by="agent:conn-ffffffffffffffff")
    row = shown(w)["gone"]
    assert row["updated_by"] == row["updated_by_id"] == "agent:conn-ffffffffffffffff"


def test_the_person_given_name_and_the_owner_are_shown_as_before(w):
    agent_id, _ = connect(w, GRANTS)
    w.app_store.add("local", "follow-ups", "notes", {"text": "local agent"}, by=agent_id)
    assert w.post("/api/applications/follow-ups/collections/notes/records", {"values": {"text": "the owner"}}).status_code == 200
    rows = shown(w)
    assert (rows["local agent"]["updated_by"], rows["local agent"]["updated_by_id"]) == ("notes agent", agent_id)
    assert rows["the owner"]["updated_by"] == rows["the owner"]["updated_by_id"]
    assert SELF_CHOSEN not in rows["the owner"]["updated_by"]


def test_another_tenants_connection_lends_no_name_and_the_lookup_changes_nothing(w):
    pid, _ = oauth_client(w, "Other tenant's client", tenant="acme")
    store = w.app.state.oauth_gateway.server.store
    before = (json.dumps(store.connections(), sort_keys=True), store.count_clients())
    w.app_store.add("local", "follow-ups", "notes", {"text": "foreign"}, by=pid)
    row = shown(w)["foreign"]
    assert row["updated_by"] == row["updated_by_id"] == pid and "Other tenant" not in json.dumps(row)
    label = w.app.state.agent_label
    assert label(pid, tenant="local") == "" and label(pid, tenant="acme").endswith(f"({SELF_CHOSEN}, {pid})")
    assert (json.dumps(store.connections(), sort_keys=True), store.count_clients()) == before, "the lookup is read-only"


def test_an_approval_card_and_the_record_name_an_oauth_client_the_same_way(w):
    pid, token = oauth_client(w, "local-owner")
    assert invoke(w, token, "apps.state.add", app_id="follow-ups", collection="notes", values={"text": "x"}, idempotency_key="oauth-0001")["status"] == "ok"
    label = w.app.state.agent_label(pid)
    assert label == shown(w)["x"]["updated_by"] == self_chosen("local-owner", pid)
    card = Card(source="writes", id="r1", title="t", application="Applications", state="pending", state_words="Waiting",
                requested_by=pid, requester_label=label)
    html = card_html(card, "", "c")
    assert "<td>“local-owner” (self-chosen name, agent:conn-" in html and html.count(pid) == 1


@pytest.mark.parametrize("question", ["What is waiting for my approval?", "what needs me today?", "What's waiting for me?", "what's waiting?",
                                      "what's pending?", "What is pending my approval?", "anything waiting for me?"])
def test_sidekick_names_an_oauth_clients_proposal_by_its_marked_name(w, question, monkeypatch):
    """0.8.0rc1 qualification: the self-chosen marking 'in Sidekick' could not be observed, because 'What is waiting for my approval?' was
    read as a question about the feature ('what is…') and got the fallback. Sidekick's list of what waits names the proposer as the
    approval card does: the client's own name, quoted, marked and followed by its connection id."""
    pid, token = oauth_client(w, "local-owner", grants=["apps.use", "apps.install"])
    monkeypatch.setenv("OPERATOR_BASIC_AUTH", "operator:" + "p" * 24)   # the served copy needs someone who may decide, as a deployment has
    out = invoke(w, token, "apps.request_install", definition=definition("field-survey", "Field survey"), idempotency_key="oauth-0001")
    assert out.get("status") == "ok", out
    r = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": question})
    assert r.status_code == 200, r.text
    text = r.json()["text"]
    assert "1 approval is waiting for you." in text, text
    assert f"({SELF_CHOSEN}, {pid})" in text and "local-owner" in text, text
    assert "proposed by local-owner" not in text and "proposed by “local-owner”)" not in text, text


def test_the_card_still_shows_id_and_person_given_name():
    card = Card(source="writes", id="r1", title="t", application="A", state="pending", state_words="W", requested_by="agent-1", requester_label="notes agent")
    assert "agent-1 <span class=muted>(notes agent)</span>" in card_html(card, "", "c")


# ── the signed-in application pages ────────────────────────────────────────────────────────────────────────
class _Store:
    def __init__(self, by):
        self.by = by

    def catalog(self):
        return {}

    def records(self, tenant, app_id, name, limit):
        return [{"id": "1", "values": {"text": "row"}, "revision": 1, "updated_by": self.by, "updated_at": 0}]


def _page(by, center):
    app = {"id": "follow-ups", "version": 1, "installed_by": "x", "contracts": {}, "definition": definition("follow-ups", "Follow-ups")}
    view = app["definition"]["views"][0]
    return app_pages.view_html(app, view, store=_Store(by), tenant="local", writes=None, base="", csrf="c", may_write=False, query="",
                               recorded_by=center.recorded_by if center else None)


def test_the_application_page_names_who_changed_a_record_as_the_screen_does_and_escapes_it():
    pid = "agent:conn-1234567890abcdef"
    center = ApprovalCenter(agent_label=lambda principal, tenant=None: self_chosen("<b>local-owner</b>", pid) if principal == pid else "")
    html = _page(pid, center)
    assert "<b>local-owner</b>" not in html and "&lt;b&gt;local-owner&lt;/b&gt;" in html and f"({SELF_CHOSEN}, {pid})" in html
    assert "<td class=muted>owner-1</td>" in _page("owner-1", center), "no label: the id"
    assert f"<td class=muted>{pid}</td>" in _page(pid, None), "no center: the id, as before"


def test_a_label_for_another_tenant_is_not_used_on_the_page():
    pid = "agent:conn-1234567890abcdef"
    center = ApprovalCenter(agent_label=lambda principal, tenant=None: "Theirs" if tenant == "acme" else "")
    assert f"<td class=muted>{pid}</td>" in _page(pid, center)
