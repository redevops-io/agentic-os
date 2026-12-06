"""Two local agents with one name (owner decision 2026-12-06, "Refuse duplicate names").

Every screen names a local agent by the name the person gave it, so two agents with one name could not be told apart anywhere. Now:

* connecting an agent under a name another active agent already has is refused, on every path that names one (the app's screen,
  ``connect_agent``, the ``agent connect`` command). Names are compared as a screen shows them: on one line (``quoting.one_line``), after
  Unicode NFKC, ignoring case;
* a store written before the rule may still hold two agents with one name. Both keep working, nothing stored is rewritten, and every screen
  (cards, records, the Agents list, Sidekick) shows each of them with its id appended;
* a name a connected OAuth client chose for itself is quoted, marked and carries its connection id, so it never reads as a name the
  person gave a local agent; a local agent cannot be named with that marking either."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from agentic_os.local_agents import LocalAgentError, LocalAgentStore, cli, connect_agent, name_key
from agentic_os.projects.approval_center import SELF_CHOSEN, Card, self_chosen
from agentic_os.projects.approval_pages import card_html
from agentic_os.quoting import quoted
from tests._desktop_world import Agent
from tests.test_agent_attribution import GRANTS, invoke, oauth_client, shown
from tests.test_agent_attribution import w  # noqa: F401 - the fixture: an installed app with an application and OAuth
from tests.test_pending_decisions_matrix import ask, definition

ACT = ["apps.use", "apps.install", "apps.records.read", "apps.records.write"]


# ── the store ──────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("twin", ["notes agent", "Notes Agent", "NOTES AGENT", "  notes   agent  ", "notes\tagent", "notes agent",
                                  "ｎｏｔｅｓ ａｇｅｎｔ", "notes​ agent", "notes agent​", "‮notes agent", "notes　agent"])
def test_a_second_agent_with_a_name_that_reads_the_same_is_refused(tmp_path, twin):
    store = LocalAgentStore(tmp_path / "agents")
    first, _ = store.connect("notes agent")
    with pytest.raises(LocalAgentError) as e:
        store.connect(twin)
    assert "notes agent" in str(e.value) and first.id in str(e.value) and "another name" in str(e.value)
    assert [r.id for r in store.list()] == [first.id], "nothing was added"
    assert sorted(p.name for p in (tmp_path / "agents" / "tokens").iterdir()) == [f"{first.id}.token"], "no token file was written"


@pytest.mark.parametrize("other", ["notes agent 2", "notes agents", "note agent", "notes-agent", "Gemini CLI"])
def test_distinct_names_are_allowed(tmp_path, other):
    store = LocalAgentStore(tmp_path / "agents")
    store.connect("notes agent")
    rec, _ = store.connect(other)
    assert store.labels() == {r.id: r.name for r in store.list()}, "distinct names are shown as they are"
    assert rec.name == " ".join(other.split())


def test_the_name_of_a_disconnected_agent_can_be_given_again_and_both_are_then_shown_with_their_ids(tmp_path):
    store = LocalAgentStore(tmp_path / "agents")
    old, _ = store.connect("notes agent")
    with pytest.raises(LocalAgentError):
        store.connect("notes agent")
    assert store.revoke(old.id)
    new, _ = store.connect("notes agent")             # connecting again is how an agent is renewed
    # what the disconnected one did stays on the screens, so the two are told apart there
    assert store.labels() == {old.id: f"notes agent ({old.id})", new.id: f"notes agent ({new.id})"}


def test_a_name_without_visible_characters_is_refused(tmp_path):
    store = LocalAgentStore(tmp_path / "agents")
    for blank in ("", "   ", "​", "‮‍"):
        with pytest.raises(LocalAgentError, match="recognise"):
            store.connect(blank)


def test_name_key_matches_what_a_screen_shows():
    assert name_key("  Notes​\tAgent ") == name_key("notes agent") == "notes agent"
    assert name_key("ﬁeld agent") == name_key("field agent")             # NFKC ligature
    assert name_key("Straße") == name_key("STRASSE")                       # case folding, not lower()
    assert name_key("notes agent") != name_key("notes agent 2")


def test_a_local_agent_cannot_be_named_with_the_marking_of_a_self_chosen_name(tmp_path):
    store = LocalAgentStore(tmp_path / "agents")
    for name in (self_chosen("Claude", "agent:conn-1234567890abcdef"), f"Claude ({SELF_CHOSEN.upper()}, agent:conn-1)"):
        with pytest.raises(LocalAgentError, match=SELF_CHOSEN):
            store.connect(name)
    assert store.list() == []


# ── the paths that name an agent ───────────────────────────────────────────────────────────────────────────
def test_the_apps_screen_refuses_a_duplicate_with_the_reason(w):  # noqa: F811
    first = w.post("/api/local-agents", {"name": "notes agent", "grants": GRANTS, "days": 30})
    assert first.status_code == 200, first.text
    again = w.post("/api/local-agents", {"name": " Notes  AGENT ", "grants": GRANTS, "days": 30})
    assert again.status_code == 422, again.text
    detail = again.json()["detail"]["detail"]
    assert "already called 'notes agent'" in detail and first.json()["agent"]["id"] in detail
    assert [a["name"] for a in w.get("/api/local-agents").json()["agents"]] == ["notes agent"]


def _env(tmp_path):
    return {"AGENTIC_OS_LOCAL_AGENTS_DIR": str(tmp_path / "agents"), "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db")}


def test_connect_agent_and_the_command_line_refuse_a_duplicate(tmp_path):
    env = _env(tmp_path)
    made = connect_agent("Gemini CLI", env=env)
    with pytest.raises(LocalAgentError, match="already called"):
        connect_agent("gemini  cli", env=env)
    out = io.StringIO()
    assert cli(["connect", "--name", "GEMINI CLI"], env=env, out=out) == 1
    assert "already called 'Gemini CLI'" in json.loads(out.getvalue())["error"]
    out = io.StringIO()
    assert cli(["list"], env=env, out=out) == 0
    listed = json.loads(out.getvalue())["agents"]
    assert [(a["id"], a["name"], a["label"]) for a in listed] == [(made["agent"]["id"], "Gemini CLI", "Gemini CLI")]


def test_no_route_or_command_renames_an_agent():
    """The only ways to name a local agent are connecting one (the screen, connect_agent, ``agent connect``): there is no rename. Should one
    be added it must go through ``LocalAgentStore._refuse_taken`` (this pins that there is nothing else to cover today)."""
    from agentic_os.projects import desktop_api
    src = Path(desktop_api.__file__).read_text(encoding="utf-8")
    assert "rename" not in src.lower() and '@app.patch("/api/local-agents' not in src
    out = io.StringIO()
    assert cli(["rename", "x", "y"], env={}, out=out) != 0


# ── a store from before the rule ───────────────────────────────────────────────────────────────────────────
def _twins(w, names=("notes agent", "Notes  Agent")):
    """Two agents the way a store written before this change could hold them: connected under distinct names, then given names that read
    the same directly in the file (as the old code accepted). Returns [(id, Agent)]."""
    made = []
    for i, _ in enumerate(names):
        r = w.post("/api/local-agents", {"name": f"placeholder {i}", "grants": ACT, "days": 30})
        assert r.status_code == 200, r.text
        made.append((r.json()["agent"]["id"], Agent(w, None, Path(r.json()["token_file"]).read_text().strip())))
    f = w.agents_dir / "agents.json"
    doc = json.loads(f.read_text(encoding="utf-8"))
    for a, name in zip(doc["agents"], names):
        a["name"] = name
    f.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    return made


def test_an_existing_duplicate_keeps_working_and_is_shown_with_ids_everywhere_without_rewriting_the_store(w):  # noqa: F811
    (a, agent_a), (b, agent_b) = _twins(w)
    names = lambda: [(x["id"], x["name"]) for x in json.loads((w.agents_dir / "agents.json").read_text(encoding="utf-8"))["agents"]]  # noqa: E731
    stored = names()
    want = {a: f"notes agent ({a})", b: f"Notes  Agent ({b})"}

    # both still work: each writes a record and proposes an install with its own token
    for i, (ident, agent) in enumerate(((a, agent_a), (b, agent_b))):
        out = agent.invoke("apps.state.add", app_id="follow-ups", collection="notes", values={"text": f"by {ident}"}, idempotency_key=f"dup-rec-{i:04d}")
        assert out.get("status") == "ok", out
        out = agent.invoke("apps.request_install", definition=definition(f"twin-{i}", "Twin log"), idempotency_key=f"dup-req-{i:04d}")
        assert out.get("status") == "ok", out

    # records: who last changed each, as the screen shows it, while the record keeps the id
    rows = shown(w)
    for ident in (a, b):
        assert (rows[f"by {ident}"]["updated_by"], rows[f"by {ident}"]["updated_by_id"]) == (want[ident], ident)
    assert sorted(r["updated_by"] for r in w.app_store.records("local", "follow-ups", "notes")) == sorted([a, b])

    # approval cards (Today, Attention, Approvals and the dashboards read these)
    cards = {c["requested_by"]: c for c in w.get("/api/approvals").json()["waiting"] if c["title"].endswith("Twin log version 1")}
    assert {k: c["requester_label"] for k, c in cards.items()} == want
    # the server-rendered page shows the label once, id included
    for ident, c in cards.items():
        html = card_html(Card(source="writes", id="r", title="t", application="A", state="pending", state_words="W", requested_by=ident,
                              requester_label=c["requester_label"]), "", "c")
        assert f"<td>{want[ident]}" in html.replace("&#x27;", "'") and html.count(ident) == 1

    # the Agents list: the stored name and the label a screen shows
    listed = {x["id"]: x for x in w.get("/api/local-agents").json()["agents"]}
    assert {k: (x["name"], x["label"]) for k, x in listed.items()} == {a: ("notes agent", want[a]), b: ("Notes  Agent", want[b])}

    # Sidekick's list of what waits names each proposer by its label
    text = ask(w)["text"]
    assert f"proposed by {quoted(want[a], 140)}" in text and f"proposed by {quoted(want[b], 140)}" in text, text     # one line, as Sidekick quotes

    # no stored name was rewritten (the store records when each agent was last used, as before), and a third agent with that name is refused
    assert names() == stored == [(a, "notes agent"), (b, "Notes  Agent")]
    again = w.post("/api/local-agents", {"name": "NOTES AGENT", "grants": GRANTS, "days": 30})
    assert again.status_code == 422, again.text
    # a name that reads as one of the twins' labels would pass for that twin on a screen: refused as well
    mimic = w.post("/api/local-agents", {"name": f"notes agent ({a})", "grants": GRANTS, "days": 30})
    assert mimic.status_code == 422 and a in mimic.json()["detail"]["detail"], mimic.text


def test_an_existing_duplicate_store_opens_after_an_upgrade_with_ids_on_the_labels(tmp_path):
    """The file as the previous version wrote it (same schema, no new field): it loads, verifies both tokens and labels both."""
    old = LocalAgentStore(tmp_path / "agents")
    r1, p1 = old.connect("placeholder one")
    r2, p2 = old.connect("placeholder two")
    f = tmp_path / "agents" / "agents.json"
    doc = json.loads(f.read_text(encoding="utf-8"))
    doc["agents"][0]["name"], doc["agents"][1]["name"] = "Gemini CLI", "gemini cli"
    f.write_text(json.dumps(doc), encoding="utf-8")
    store = LocalAgentStore(tmp_path / "agents")
    assert store.verify(p1.read_text().strip(), touch=False).id == r1.id
    assert store.verify(p2.read_text().strip(), touch=False).id == r2.id
    assert store.labels() == {r1.id: f"Gemini CLI ({r1.id})", r2.id: f"gemini cli ({r2.id})"}
    assert store.label_of(r1.id) == f"Gemini CLI ({r1.id})" and store.label_of("agent-unknown") == ""
    assert [r.name for r in store.list()] == ["Gemini CLI", "gemini cli"]
    # disconnecting one leaves the other labelled with its id: what the first did is still on the screens
    assert store.revoke(r1.id)
    assert store.label_of(r2.id) == f"gemini cli ({r2.id})"


# ── a name an OAuth client chose for itself ────────────────────────────────────────────────────────────────
def test_an_oauth_client_named_like_a_local_agent_is_never_shown_as_that_agent(w):  # noqa: F811
    r = w.post("/api/local-agents", {"name": "notes agent", "grants": ACT, "days": 30})
    local_id = r.json()["agent"]["id"]
    local = Agent(w, None, Path(r.json()["token_file"]).read_text().strip())
    pid, token = oauth_client(w, "notes agent")
    assert local.invoke("apps.state.add", app_id="follow-ups", collection="notes", values={"text": "local"}, idempotency_key="mix-0001")["status"] == "ok"
    assert invoke(w, token, "apps.state.add", app_id="follow-ups", collection="notes", values={"text": "oauth"}, idempotency_key="mix-0002")["status"] == "ok"
    rows = shown(w)
    assert rows["local"]["updated_by"] == "notes agent"
    assert rows["oauth"]["updated_by"] == self_chosen("notes agent", pid) == f"“notes agent” ({SELF_CHOSEN}, {pid})"
    assert name_key(rows["oauth"]["updated_by"]) != name_key(rows["local"]["updated_by"])
    # the OAuth client's name is not a local agent's name, so it does not make the person's agent show its id
    assert w.app.state.agent_label(local_id) == "notes agent"
