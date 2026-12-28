"""A Projects server keeps showing its person what is theirs, and shows nobody anything else.

Behind the local gate (the one-time link) the person and the agents they connect act under the tenant ``local``; what the same server kept before it had
the gate is under the deployment's own tenant. Both are theirs. Every other tenant's applications, records and proposals stay that tenant's."""
from __future__ import annotations

import json
import os
import shutil

import pytest

from agentic_os.agent_gateway import agent_tokens as AT
from agentic_os.app_definitions import AppStore, DefinitionError
from agentic_os.projects.owner_apps import OwnerApps
from agentic_os.projects_api import LiveProjectionProvider
from agentic_os.user_context import store as ucs
from tests._desktop_world import DesktopWorld
from tests.test_app_definitions import APPROVER, CRM, INSTALL, world  # noqa: F401  (a hosted server with the tenants acme and globex)
from tests.test_pending_decisions_matrix import PROJECT, connect, definition, propose

AGENT = ("apps.use", "apps.records.read", "apps.records.write", "apps.install")


@pytest.fixture
def w(tmp_path, monkeypatch):
    for k in ("PROJECTS_TENANT", "AGENTIC_OS_TENANT_LIMITS", "OPERATOR_BASIC_AUTH"):
        monkeypatch.delenv(k, raising=False)
    made = DesktopWorld(tmp_path, monkeypatch, apps=True, env={
        "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"), "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db"),
        "AGENT_GATEWAY_AGENTS_FILE": str(tmp_path / "agents.json"), "AGENTIC_OS_DASHBOARDS_DIR": str(tmp_path / "dashboards")})
    before = AppStore(tmp_path / "writes")                     # as a server without the gate left it
    for tenant, app in (("default", "follow-ups"), ("acme", "secret")):
        before.install(tenant, definition(app, app), by="operator")
        before.add(tenant, app, "notes", {"text": f"kept by {tenant}"}, by="agent:old")
    made.before = before
    return made


def apps(w):
    return [a["app_id"] for a in w.get("/api/applications").json()["applications"]]


def texts(w, app):
    return [r["values"]["text"] for r in w.get(f"/api/applications/{app}").json()["records"]["notes"]]


# ── applications kept from before the gate ───────────────────────────────────────────────────────────────────
def test_the_applications_a_server_already_had_are_shown_with_their_records_and_can_be_used(w):
    assert apps(w) == ["follow-ups"] and texts(w, "follow-ups") == ["kept by default"]
    assert w.post("/api/applications/follow-ups/collections/notes/records", {"values": {"text": "new"}}).status_code == 200
    assert sorted(texts(w, "follow-ups")) == ["kept by default", "new"]
    assert w.get("/api/applications/follow-ups/export").json()["from_tenant"] == "default"
    assert [a["id"] for a in w.get("/api/context/declarations").json()["applications"]] == ["follow-ups"]


def test_another_tenants_application_is_not_there_for_the_person_or_for_their_agent(w):
    _, agent = connect(w, AGENT)
    for path in ("/api/applications/secret", "/api/applications/secret.acme", "/api/applications/secret/export", "/api/applications/secret.acme/export"):
        assert w.get(path).status_code == 404, path
    for app in ("secret", "secret.acme"):
        assert w.post(f"/api/applications/{app}/collections/notes/records", {"values": {"text": "x"}}).status_code == 404
        assert agent.invoke("apps.state.list", app_id=app, collection="notes").get("status") != "ok"
        assert agent.invoke("apps.state.add", app_id=app, collection="notes", values={"text": "x"}, idempotency_key="other-0001").get("status") != "ok"
    assert [a["app_id"] for a in agent.invoke("apps.list")["output"]["applications"]] == ["follow-ups"]
    assert [r["values"]["text"] for r in w.before.records("acme", "secret", "notes")] == ["kept by acme"]


def test_the_persons_other_tenant_does_not_read_what_is_kept_under_local(w):
    shared = OwnerApps(w.before)
    shared.install("local", definition("mine", "Mine"), by="x")
    assert [a["id"] for a in shared.installed("default")] == ["follow-ups"] and shared.current("default", "mine") is None
    assert [a["id"] for a in shared.installed("acme")] == ["secret"] and shared.current("acme", "follow-ups") is None
    with pytest.raises(DefinitionError):
        shared.records("acme", "follow-ups", "notes")


def test_only_the_tenant_the_operator_names_is_the_deployments_own(w, monkeypatch):
    monkeypatch.setenv("PROJECTS_TENANT", "acme")
    w.restart()
    assert apps(w) == ["secret"] and w.get("/api/applications/follow-ups").status_code == 404


def test_an_install_that_was_waiting_is_shown_once_it_is_approved(w):
    # what an agent with a command-line token asked for before the gate: it waits under that token's tenant
    agent = AT.issue(os.environ["AGENT_GATEWAY_AGENTS_FILE"], "old", ["apps.install"], days=1, tenant="default", authority_db=os.environ["AGENTIC_OS_AUTHORITY_DB"])
    assert agent
    w.app.state.governed_writes.request(tenant="default", requester="agent:old", action=INSTALL, inputs={"definition": definition("site-visits", "Site visits")},
                                        idempotency_key="waiting-0001")
    (card,) = w.get("/api/approvals").json()["waiting"]
    done = w.post(f"/api/approvals/writes/{card['id']}/decision", {"decision": "approve", "digest": card["digest"]})
    assert done.status_code == 200 and done.json()["state"] == "executed_verified", done.text
    assert apps(w) == ["follow-ups", "site-visits"]


def test_an_agent_the_person_connects_updates_the_application_there_is_instead_of_making_a_second_one(w):
    _, agent = connect(w, AGENT)
    out = agent.invoke(INSTALL, definition={**definition("follow-ups", "Follow-ups"), "version": 2}, idempotency_key="update-0001")
    (card,) = w.get("/api/approvals").json()["waiting"]
    assert out["status"] == "ok" and "replacing version 1" in json.dumps(card["changes"])
    assert w.post(f"/api/approvals/writes/{card['id']}/decision", {"decision": "approve", "digest": card["digest"]}).json()["state"] == "executed_verified"
    assert apps(w) == ["follow-ups"] and texts(w, "follow-ups") == ["kept by default"]
    assert w.before.current("default", "follow-ups")["version"] == 2 and w.before.current("local", "follow-ups") is None


def decide(w, card):
    return w.post(f"/api/approvals/writes/{card['id']}/decision", {"decision": "approve", "digest": card["digest"]})


@pytest.fixture
def twice(w, monkeypatch):
    """0.4, then 0.7.0rc1, then this version. rc1 did not show the person the older copy, so they had the application installed again (under ``local``);
    their agent kept a record in it and left version 2 waiting. rc1 is the same app without ``OwnerApps``."""
    import agentic_os.projects.owner_apps as oa
    with monkeypatch.context() as rc1:
        rc1.setattr(oa, "OwnerApps", lambda store: store)
        w.restart()
        _, agent = connect(w, AGENT)
        assert agent.invoke(INSTALL, definition=definition("follow-ups", "Follow-ups"), idempotency_key="again-0001")["status"] == "ok"
        assert decide(w, w.get("/api/approvals").json()["waiting"][0]).json()["state"] == "executed_verified"
        w.kept = agent.invoke("apps.state.add", app_id="follow-ups", collection="notes", values={"text": "kept on rc1"}, idempotency_key="record-0001")["output"]["id"]
        assert agent.invoke(INSTALL, definition={**definition("follow-ups", "Follow-ups"), "version": 2}, idempotency_key="again-0002")["status"] == "ok"
    w.restart()
    w.agent, agent.world = agent, w
    return w


def test_an_agent_its_retries_and_its_waiting_proposal_stay_with_the_copy_they_belong_to(twice):
    w, notes = twice, {"app_id": "follow-ups", "collection": "notes"}
    assert [r["id"] for r in w.agent.invoke("apps.state.list", **notes)["output"]["records"]] == [w.kept]
    again = w.agent.invoke("apps.state.add", **notes, values={"text": "kept on rc1"}, idempotency_key="record-0001")
    assert again["output"]["id"] == w.kept and again["output"]["replayed"] is True
    assert w.agent.invoke("apps.state.update", **notes, record_id=w.kept, revision=1, values={"text": "changed"}, idempotency_key="record-0002")["status"] == "ok"
    (card,) = w.get("/api/approvals").json()["waiting"]
    assert decide(w, card).json()["state"] == "executed_verified"
    assert w.before.current("local", "follow-ups")["version"] == 2 and w.before.current("default", "follow-ups")["version"] == 1
    assert [r["values"]["text"] for r in w.before.records("default", "follow-ups", "notes")] == ["kept by default"]


def test_the_same_application_kept_twice_is_shown_twice_and_neither_hides_the_other(twice):
    w = twice
    assert apps(w) == ["follow-ups", "follow-ups.default"]
    assert [a["app_id"] for a in w.agent.invoke("apps.list")["output"]["applications"]] == ["follow-ups"]
    assert texts(w, "follow-ups") == ["kept on rc1"] and texts(w, "follow-ups.default") == ["kept by default"]
    assert w.post("/api/applications/follow-ups.default/collections/notes/records", {"values": {"text": "new"}}).status_code == 200
    assert len(w.before.records("default", "follow-ups", "notes")) == 2 and len(w.before.records("local", "follow-ups", "notes")) == 1


def test_a_proposal_reviewed_against_no_copy_is_not_installed_over_the_one_there_is(w, monkeypatch):
    """Left waiting on rc1, which told the person that nothing was installed."""
    import agentic_os.projects.owner_apps as oa
    with monkeypatch.context() as rc1:
        rc1.setattr(oa, "OwnerApps", lambda store: store)
        w.restart()
        _, agent = connect(w, AGENT)
        assert agent.invoke(INSTALL, definition={**definition("follow-ups", "Another"), "version": 2}, idempotency_key="again-0001")["status"] == "ok"
    w.restart()
    done = decide(w, w.get("/api/approvals").json()["waiting"][0]).json()
    assert done["state"] == "failed" and "already installed here" in json.dumps(done["outcome"])
    assert w.before.current("default", "follow-ups")["version"] == 1 and w.before.current("local", "follow-ups") is None


@pytest.mark.parametrize("first", ["local", "default"])
def test_a_proposal_left_by_0_4_and_the_agents_for_the_same_new_application_install_one_copy_in_either_order(w, first):
    import agentic_os.agent_gateway.agent_tokens as tokens
    writes = w.app.state.governed_writes
    tokens.issue(os.environ["AGENT_GATEWAY_AGENTS_FILE"], "bot-default", ["apps.install"], days=1, tenant="default",
                 authority_db=os.environ["AGENTIC_OS_AUTHORITY_DB"])
    writes.request(tenant="default", requester="agent:bot-default", action=INSTALL, inputs={"definition": definition("later", "Later")},
                   idempotency_key="old-00000001")
    _, agent = connect(w, AGENT)
    assert agent.invoke(INSTALL, definition=definition("later", "Later"), idempotency_key="new-00000001")["status"] == "ok"
    waiting = {c["requested_by"]: c for c in w.get("/api/approvals").json()["waiting"]}
    old = waiting.pop("agent:bot-default")
    (mine,) = waiting.values()
    one, two = (mine, old) if first == "local" else (old, mine)
    assert decide(w, one).json()["state"] == "executed_verified"
    refused = decide(w, two).json()
    assert refused["state"] == "failed" and "already installed here" in json.dumps(refused["outcome"]), refused
    assert [w.before.current(t, "later") is not None for t in ("local", "default")] == [first == "local", first == "default"]
    assert apps(w).count("later") == 1 and not any(a.startswith("later.") for a in apps(w))


def test_an_agent_of_the_deployments_tenant_is_refused_when_it_proposes_a_second_copy_and_a_local_update_still_works(w):
    from agentic_os.governed_writes.service import WriteError
    import agentic_os.agent_gateway.agent_tokens as tokens
    writes = w.app.state.governed_writes
    _, agent = connect(w, AGENT)
    assert agent.invoke(INSTALL, definition=definition("later", "Later"), idempotency_key="new-00000001")["status"] == "ok"
    (mine,) = w.get("/api/approvals").json()["waiting"]
    assert decide(w, mine).json()["state"] == "executed_verified"
    tokens.issue(os.environ["AGENT_GATEWAY_AGENTS_FILE"], "bot-default", ["apps.install"], days=1, tenant="default",
                 authority_db=os.environ["AGENTIC_OS_AUTHORITY_DB"])
    for version in (1, 2):                                       # as new, and "again as an update": refused when it is proposed
        with pytest.raises(WriteError) as refused:
            writes.request(tenant="default", requester="agent:bot-default", action=INSTALL,
                           inputs={"definition": {**definition("later", "Later"), "version": version}}, idempotency_key=f"cli-0000000{version}")
        assert refused.value.code == "refused" and "kept under the tenant local" in refused.value.detail
        assert "Agents screen" in refused.value.detail
    assert w.get("/api/approvals").json()["waiting"] == [], "nothing is left for a person to approve"
    assert agent.invoke(INSTALL, definition={**definition("later", "Later"), "version": 2}, idempotency_key="new-00000002")["status"] == "ok"
    (update,) = w.get("/api/approvals").json()["waiting"]
    assert decide(w, update).json()["state"] == "executed_verified"
    assert w.before.current("local", "later")["version"] == 2 and w.before.current("default", "later") is None


def test_the_person_neither_sees_nor_decides_nor_preauthorizes_for_another_tenant(w):
    import agentic_os.agent_gateway.agent_tokens as tokens
    writes = w.app.state.governed_writes
    for tenant in ("default", "acme"):
        tokens.issue(os.environ["AGENT_GATEWAY_AGENTS_FILE"], f"bot-{tenant}", ["apps.install"], days=1, tenant=tenant, authority_db=os.environ["AGENTIC_OS_AUTHORITY_DB"])
    os.environ["OPERATOR_BASIC_AUTH"] = "operator:synthetic-password"                        # someone else who can decide for acme, else nothing may wait
    try:
        asked = {t: writes.request(tenant=t, requester=f"agent:bot-{t}", action=INSTALL, inputs={"definition": definition(f"new-{t}", f"New {t}")},
                                   idempotency_key="waiting-0001") for t in ("default", "acme")}
    finally:
        del os.environ["OPERATOR_BASIC_AUTH"]
    theirs = writes.get(asked["acme"]["request_id"])
    said = json.dumps([w.get(p).json() for p in ("/api/approvals", "/api/writes", "/api/writes/preauthorizations", f"/api/projects/{PROJECT}/today",
                                                 f"/api/projects/{PROJECT}/attention", f"/api/projects/{PROJECT}/priorities")])
    assert "New default" in said and "New acme" not in said and "acme" not in said
    rid, digest = theirs["request_id"], writes.get(asked["acme"]["request_id"], for_approver=True)["digest"]
    assert w.get(f"/api/approvals/writes/{rid}").status_code == 404 and w.get(f"/api/writes/{rid}").status_code == 404
    assert w.post(f"/api/approvals/writes/{rid}/decision", {"decision": "approve", "digest": digest}).status_code == 404
    assert w.post(f"/api/writes/{rid}/decision", {"approved": True, "digest": digest}).status_code == 404
    refused = w.post("/api/writes/preauthorizations", {"tenant": "acme", "agent": "agent:bot-acme", "actions": [INSTALL], "max_uses": 1, "minutes": 5,
                                                       "reason": "x"})
    assert refused.status_code == 403 and "of your own tenant" in refused.text            # for this reason, not because the grant itself is not allowed
    assert writes.get(rid)["state"] == "pending" and w.before.current("acme", "new-acme") is None
    mine = writes.get(asked["default"]["request_id"], for_approver=True)
    assert w.post(f"/api/writes/{mine['request_id']}/decision", {"approved": True, "digest": mine["digest"]}).json()["state"] == "executed_verified"


def test_the_views_the_operator_saved_are_kept_and_another_persons_are_not_shown(w):
    store = w.provider.dashboards_service.store
    for owner, name in (("user:operator", "Monday"), ("user:approver:acme", "Theirs")):
        store.save_view(owner, name=name, dashboard="portfolio", filters={}, layout={})
    (view,) = w.get("/api/dashboards/views").json()["views"]
    assert view["name"] == "Monday"
    assert w.put("/api/dashboards/views", {"id": view["id"], "name": "Tuesday", "dashboard": "portfolio"}).status_code == 200
    theirs = store.views("user:approver:acme")[0]["id"]
    assert w.put("/api/dashboards/views", {"id": theirs, "name": "Mine now", "dashboard": "portfolio"}).status_code == 404
    assert w.delete(f"/api/dashboards/views/{theirs}").status_code == 404 and w.delete(f"/api/dashboards/views/{view['id']}").status_code == 200


def test_approvals_and_today_say_the_name_the_person_gave_the_agent(w):
    propose(w)
    (card,) = w.get("/api/approvals").json()["waiting"]
    assert card["requested_by"].startswith("agent-") and card["requester_label"] == "notes agent"
    assert "notes agent" in w.get(f"/api/projects/{PROJECT}/priorities").json()["summary"]


def test_an_applications_records_say_the_name_the_person_gave_the_agent_and_keep_its_id(w):
    agent_id, _ = connect(w, AGENT)
    w.before.add("default", "follow-ups", "notes", {"text": "by the named agent"}, by=agent_id)
    assert w.post("/api/applications/follow-ups/collections/notes/records", {"values": {"text": "by the person"}}).status_code == 200
    shown = {r["values"]["text"]: r for r in w.get("/api/applications/follow-ups").json()["records"]["notes"]}
    named = shown["by the named agent"]
    assert agent_id.startswith("agent-") and (named["updated_by"], named["updated_by_id"]) == ("notes agent", agent_id)
    old = shown["kept by default"]
    assert old["updated_by"] == old["updated_by_id"] == "agent:old", "no name known: the id"
    person = shown["by the person"]
    assert person["updated_by"] == person["updated_by_id"], "a person's write is shown as recorded"
    kept = {r["values"]["text"]: r["updated_by"] for r in w.before.records("default", "follow-ups", "notes")}
    assert kept["by the named agent"] == agent_id, "the stored record keeps the id"


# ── what waits, on a hosted server (no local gate) ───────────────────────────────────────────────────────────
@pytest.fixture
def hosted(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr("tests.test_app_definitions.SampleProjectionProvider", LiveProjectionProvider)
    monkeypatch.delenv("PROJECTS_TENANT", raising=False)
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", "C" * 40)                                  # someone who can decide for globex too
    h = world()
    h.ok(INSTALL, definition=CRM)                                                            # waits for a person of acme
    assert h.call(INSTALL, as_=h.agent(tenant="globex"), definition={**CRM, "name": "Globex desk"})["status"] == "ok"
    return h


def surfaces(client, **headers):
    get = lambda p: client.get(f"/api/projects/main/{p}", headers=headers).json()  # noqa: E731
    return get("today"), get("priorities"), json.dumps([get("today"), get("priorities"), get("attention"), get("today/notifications")])


def test_a_signed_in_person_is_told_what_waits_for_them_and_not_what_waits_for_another_tenant(hosted):
    for client, headers in ((hosted.client, APPROVER), (hosted.signed_in(), {})):            # by credential, and signed in on the approval pages
        today, priorities, said = surfaces(client, **headers)
        assert priorities["pending"]["state"] == "ok" and priorities["pending"]["count"] == 1
        assert "Collections desk" in said and "Globex" not in said and "cannot tell" not in today["headline"] and today["counts"]["needs_action"] == 1
        assert today["headline"] != "Nothing needs you right now."


def test_nothing_is_said_to_wait_or_not_to_wait_for_a_caller_the_server_cannot_name(hosted):
    agent = hosted.who
    for headers in ({}, {"Authorization": "Bearer wrong"}, agent, {"Cookie": "aos_approver=wrong"}):
        today, priorities, said = surfaces(hosted.client, **headers)
        assert priorities["pending"]["state"] == "unsupported" and priorities["pending"]["count"] is None
        assert "Collections desk" not in said and "Globex" not in said and "Nothing needs you" not in said and "cannot tell" in today["headline"]


def test_a_call_of_an_agent_is_not_the_declared_single_owner(hosted, monkeypatch):
    from agentic_os.products import principal
    from agentic_os.projects_api import _pending_for_signed_in_person
    state = hosted.client.app.state
    view = _pending_for_signed_in_person(state.approval_pages, object(), state.governed_writes)
    monkeypatch.setattr(principal, "current_principal", lambda owner="": "local-owner")      # no credential is needed where a single owner is declared
    answers = {}
    for path in ("/api/projects/main/today", "/api/agent-gateway/mcp-server/", "/projects/api/agent-gateway/mcp"):
        token = principal._SCOPE.set({"type": "http", "path": path, "headers": []})
        try:
            answers[path] = view().state
        finally:
            principal._SCOPE.reset(token)
    assert list(answers.values()) == ["ok", "unsupported", "unsupported"] and view().state == "unsupported"      # nor is work outside a request


def test_a_hosted_server_says_nothing_waits_only_when_it_has_looked(hosted, monkeypatch):
    for asked in hosted.client.get("/api/writes", headers=APPROVER).json()["requests"]:
        hosted.decide(asked, approved=False)
    assert surfaces(hosted.client, **APPROVER)[1]["pending"]["count"] == 0
    monkeypatch.setattr(hosted.client.app.state.governed_writes, "list", lambda **kw: 1 / 0)
    _, priorities, said = surfaces(hosted.client, **APPROVER)
    assert priorities["pending"]["state"] == "unavailable" and "Nothing needs you" not in said


def test_an_approval_a_product_holds_is_one_thing_that_waits(monkeypatch, tmp_path):
    """The combined install: Projects without the local gate, and Edge Sentinel with one action that waits."""
    from fastapi.testclient import TestClient

    from agentic_os.projects_api import create_app
    from tests._products_fakes import ACT, FakeSentinel, write_registry
    for k in ("AGENTIC_OS_PROFILE", "AGENTIC_OS_WRITES_DIR", "AGENTIC_OS_APPROVER_TOKENS", "AGENTIC_OS_TENANT_TOKENS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", "C" * 40)
    fake = FakeSentinel()
    try:
        monkeypatch.setenv("AGENTIC_OS_PRODUCTS", write_registry(tmp_path, fake.serve()))
        c = TestClient(create_app(LiveProjectionProvider()), raise_server_exceptions=False)
        today, priorities, _ = surfaces(c, Authorization="Bearer " + "C" * 40)
        assert priorities["pending"]["count"] == 1 and today["counts"]["needs_action"] == 1 and len(today["items"]) == 1
        assert len(c.get("/api/projects/main/attention", headers={"Authorization": "Bearer " + "C" * 40}).json()) == 1
        fake.actions[ACT]["state"] = "REJECTED"
        c.app.state.products_hub.invalidate("edge-sentinel")
        assert "cannot tell" in surfaces(c, Authorization="Bearer wrong")[0]["headline"]      # nothing is listed, and nobody looked for this caller
    finally:
        fake.close()


def test_a_hosted_server_answers_that_it_is_not_the_installed_app(hosted):
    r = hosted.client.get("/api/desktop")
    assert r.status_code == 200 and "approvals" not in r.json()                              # what the UI takes for "not the installed app"


# ── "Your context" in a container ────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    env = {"XDG_DATA_HOME": str(tmp_path / "home" / "data"), "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "state" / "authority.db")}
    return env, {**env, "AGENTIC_OS_CONTAINER": "1"}


@pytest.mark.skipif(os.name == "nt", reason="the container image is Linux")
def test_in_a_container_the_context_is_kept_with_the_other_state_and_what_was_in_the_home_folder_is_moved_there(box, tmp_path, caplog):
    from agentic_os.model_egress import ModelEgress
    plain, container = box
    old = ucs.from_env(plain)
    assert str(old.dir).startswith(str(tmp_path / "home"))                                   # not a container: where it always was
    old.add({"kind": "term", "key": "PO", "value": "purchase order", "level": "global"})
    ModelEgress(old.dir).authorize("http://127.0.0.1:9", categories=["question"])
    new = ucs.from_env(container)
    assert new.dir == tmp_path / "state" / "context" and [e.key for e in new.list()] == ["PO"] and len(ModelEgress(new.dir).list()) == 1
    assert not list(old.dir.glob("*.json*l")) and not old.path.exists() and (new.path.stat().st_mode & 0o777) == 0o600
    new.clear()
    old.add({"kind": "term", "key": "late", "value": "x", "level": "global"})                # never over what is there: both are kept, and it is said
    assert ucs.from_env(container).list() == [] and [e.key for e in old.list()] == ["late"]
    assert str(old.path) in caplog.text and str(new.path) in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="the container image is Linux")
def test_a_folder_the_operator_names_and_state_that_cannot_be_written_are_respected(box, tmp_path):
    plain, container = box
    ucs.from_env(plain).add({"kind": "term", "key": "PO", "value": "purchase order", "level": "global"})
    assert ucs.from_env({**container, "AGENTIC_OS_USER_CONTEXT_DIR": str(tmp_path / "named")}).dir == tmp_path / "named"
    (tmp_path / "state").write_text("a file, so no folder can be made in it")
    assert [e.key for e in ucs.from_env(container).list()] == ["PO"]


def test_the_image_says_it_is_a_container_and_the_sign_in_page_then_names_the_servers_own_link(monkeypatch):
    from pathlib import Path

    from agentic_os.local_capability_ui import shim_source
    assert "ENV AGENTIC_OS_CONTAINER=1" in (Path(__file__).resolve().parents[1] / "Dockerfile.projects").read_text()
    monkeypatch.delenv("AGENTIC_OS_CONTAINER", raising=False)
    assert b"var IN_CONTAINER = false;" in shim_source()
    monkeypatch.setenv("AGENTIC_OS_CONTAINER", "1")
    assert b"var IN_CONTAINER = true;" in shim_source() and b"var IN_CONTAINER = false;" not in shim_source()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_sign_in_page_of_a_container_does_not_send_anyone_to_an_app_window(monkeypatch, tmp_path):
    from agentic_os.local_capability_ui import shim_source
    from tests import test_local_capability as lc
    monkeypatch.setenv("AGENTIC_OS_CONTAINER", "1")
    (tmp_path / "agentic_os").mkdir()
    (tmp_path / "agentic_os" / "local_capability_shim.js").write_bytes(shim_source())
    monkeypatch.setattr(lc, "ROOT", tmp_path)
    for mode in ("none", "neterr", "e500"):
        shown = " ".join(t for s in lc._run_shim(tmp_path, mode)["snaps"] for t in s["texts"])
        assert "R0-prime" not in shown and "Start & open" not in shown and "server" in shown, (mode, shown)
