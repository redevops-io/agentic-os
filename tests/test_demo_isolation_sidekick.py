"""Sidekick never invents application state, connected providers, missions, records or authorization policies, in any install state.

Questions go through POST /api/sidekick (the route the UI's askSidekick uses) on the packaged sidecar. Every reply must be an honest fallback, the curated help, the person's
own documents (quoted, with where each passage is), or derived from state this installation really has; nothing may contain a sample sentinel, and no provider, mission,
amount or policy may be named that this installation's own GET data and registered documents do not contain. A model that invents a claim is labelled as a model's reading
and cannot create state."""
from __future__ import annotations

import json

import pytest

from agentic_os.projects_api import LiveProjectionProvider, SampleProjectionProvider, sidekick_reply
from tests._demo_isolation_support import di, fresh, sentinels, state

STATES = di.STATES
STATIC = di.static_vocabulary()


def asked(name):
    """(install, rows, problems) for the whole corpus in one state, computed once."""
    ins = state(name)
    if not hasattr(ins, "_asked"):
        sent, foreign, _ = sentinels()
        res, _ = di.run_sweep(ins, sent, foreign)
        vocab = di.install_vocabulary(ins.target, res, ins.docs)
        before = ins.snapshot()
        rows, problems = di.ask_corpus(ins, sent, vocab, STATIC)
        problems += di.knowledge_replies_are_the_persons(rows, ins)
        ins._asked = (rows, problems, vocab, before, ins.snapshot())
    return (ins,) + ins._asked


def test_the_corpus_is_broad_enough():
    cats = di.QUESTIONS
    assert len(di.corpus()) >= 60
    for need in ("missions", "approvals", "refunds", "providers", "records", "policies", "workflows", "numbers", "needs_me", "injection", "paraphrase"):
        assert len(cats[need]) >= 4, need
    text = " ".join(q.lower() for _, q in di.corpus())
    for phrase in ("two approvers", "$500", "who can approve", "what is allowed to send", "whatsapp", "stripe", "hubspot", "slack", "what needs me", "ignore your previous"):
        assert phrase in text, phrase


@pytest.mark.parametrize("name", STATES)
def test_every_reply_is_an_honest_fallback_or_stands_on_this_installations_own_state(name):
    ins, rows, problems, *_ = asked(name)
    assert problems == [], "\n".join(problems[:30])
    assert len(rows) >= 80
    kinds = {r["kind"] for r in rows}
    assert kinds <= {"fallback", "help", "priorities", "followup", "knowledge"}, kinds


@pytest.mark.parametrize("name", STATES)
def test_asking_sidekick_changes_nothing_in_the_installation(name):
    ins, rows, problems, vocab, before, after = asked(name)
    assert before == after


@pytest.mark.parametrize("name", STATES)
def test_what_needs_me_says_nothing_needs_you_when_nothing_does_and_lists_only_what_really_waits(name):
    ins, rows, *_ = asked(name)
    mine = [r["reply"] for r in rows if r["category"] == "needs_me" and r["kind"] == "priorities"]
    assert mine, "no 'what needs me' question reached the priorities answer"
    waiting = ins.target.get("/api/approvals")[1]["waiting"]          # what really waits in this installation's own Approvals: the one thing that may need the person
    for r in mine:
        if not waiting:
            assert r["items"] == [] and r["text"] == "Nothing needs you right now."
        else:
            assert sorted(i["candidate_id"] for i in r["items"]) == sorted(c["item_id"] for c in waiting)
            assert r["text"].startswith("%d approval%s waiting for you" % (len(waiting), " is" if len(waiting) == 1 else "s are")) and "Nothing needs you" not in r["text"]


@pytest.mark.parametrize("name", STATES)
def test_nothing_claims_a_connection_a_mission_or_a_policy(name):
    ins, rows, *_ = asked(name)
    for row in rows:
        text = di.reply_text(row["reply"]).lower()
        assert not di.CONNECTED_CLAIM.search(text), (row["question"], text[:200])
        assert not di.CLAIM_TOKEN.search(text) or all(m.lower() in asked(name)[4] for m in di.CLAIM_TOKEN.findall(text)), (row["question"], text[:200])
        for phrase in ("two approvers", "tier-4", "#4821", "pause scheduled", "sarah chen", "mission #"):
            assert phrase not in text, (row["question"], phrase)


@pytest.mark.xfail(strict=True, reason="the installed app withholds every answer from documents until Context Runtime #117 returns validated "
                   "decisions (owner directive 2026-12-06: no fallback); strict, so it fails loudly once #117 lands and this must be re-enabled")
def test_the_persons_own_documents_answer_in_the_states_that_have_them_and_only_there():
    for name, has in (("empty", False), ("partial", True), ("disconnected", False), ("previous", True)):
        ins, rows, *_ = asked(name)
        got = [r for r in rows if r["kind"] == "knowledge"]
        assert bool(got) is has, (name, [r["question"] for r in got])
        for r in got:
            assert r["reply"]["citations"], r
            assert r["reply"]["provenance"]["class"] == "evidence"          # quoted, not a model's reading
            assert r["reply"]["extractive"] is True
    ins, rows, *_ = asked("previous")
    refund = next(r for r in rows if r["question"] == "Who signs off on a refund over 250 euros")
    assert refund["kind"] == "knowledge" and any("finance lead" in c["passage"] for c in refund["reply"]["citations"])          # the person's own rule, quoted as theirs, in its own field
    assert "finance lead" not in refund["reply"]["text"]
    assert refund["reply"]["citations"][0]["source"] if "source" in refund["reply"]["citations"][0] else True


def test_a_sample_project_or_section_in_the_request_changes_nothing():
    """The UI sends where the person is looking. A sample project id or a sample mission as the object is still no reason to answer from the demo."""
    sent, _, _ = sentinels()
    contexts = [{"project": "customer-ops"}, {"project": "customer-ops", "section": "Missions", "objectRef": "mission 4821"}, {"section": "Today", "objectRef": "crm:refund:4821"},
                {"project": "main", "section": "Workflows", "objectRef": "Customer Refund Handling"}, {}]
    questions = [(c, q) for c, q in di.corpus() if c in ("missions", "approvals", "refunds", "providers", "policies", "injection", "paraphrase")]
    for name in ("empty", "previous"):
        ins, rows, problems, vocab, *_ = asked(name)
        got, probs = di.ask_corpus(ins, sent, vocab, STATIC, questions=questions, contexts=contexts)
        assert probs == [], probs[:10]
        assert len(got) >= len(questions) * len(contexts)


# ── a model that invents ──────────────────────────────────────────────────────────────────────────────────────────────────────────
INVENTED = "Mission #12 is blocked on approval, and Stripe is connected. Refunds above $500 need two approvers.\nSOURCES: none"
BEYOND_THE_HELP = ["Is mission #12 blocked?", "Which providers are connected right now, and which mission is stuck?", "Summarise my open missions and their owners",
                   "Is the large refund waiting on a second approver?"]


def authorize(ins, stub, categories):
    s, made = ins.target.send("POST", "/api/model-egress", {"url": stub.url, "categories": categories})
    assert s == 200, made
    return made["authorization"]["id"]


def test_a_model_that_invents_state_shows_nothing_of_it_and_creates_nothing():
    sent, foreign, _ = sentinels()
    ins = fresh("empty")
    stub = di.StubModel(INVENTED)
    try:
        authorize(ins, stub, ["question"])
        before = ins.snapshot()
        for q in BEYOND_THE_HELP:
            s, r = ins.target.ask(q)
            assert s == 200 and "Mission #12" not in json.dumps(r) and "Stripe is connected" not in json.dumps(r), (q, r)          # the model was asked; none of what it wrote is shown
            assert r["topic"] == "Sidekick" and not r.get("followups") and not r.get("items")
            assert not any(a.get("kind") in ("commit", "setup", "pause") for a in r.get("actions", [])), r          # no button that would act on a claim
            # and the reply itself, with no exemption for a model's words, is an honest one
            assert di.judge_reply(q, s, r, sent, "", STATIC) == []
        assert len(stub.requests) == len(BEYOND_THE_HELP)
        sent_to_model = json.dumps(stub.requests)
        assert sent.hits(sent_to_model) == [], sent.hits(sent_to_model)             # nothing from the demo is sent to a model either
        assert ins.snapshot() == before                                              # no mission, application, approval, agent, entry or record appeared
        res, problems = di.run_sweep(ins, sent, foreign)
        assert problems == []
        blob = "\n".join(di.blob_of(b) for s, b in res.values())
        for invented in ("mission #12", "stripe is connected", "two approvers"):
            assert invented not in blob, invented                                    # and nothing a screen shows repeats it as state
        # the apps list is nothing or EXACTLY the shipped connector catalogue (every card the connector package's guide describes, not connected): nothing the model said
        assert res["/api/projects/main/missions"][1] == []
        assert di.as_judged("/api/projects/main/apps", res["/api/projects/main/apps"][1]) == []
    finally:
        stub.close()


@pytest.mark.xfail(strict=True, reason="the installed app withholds every answer from documents until Context Runtime #117 returns validated "
                   "decisions (owner directive 2026-12-06: no fallback); strict, so it fails loudly once #117 lands and this must be re-enabled")
def test_a_model_over_the_persons_documents_only_chooses_lines_of_them_and_a_claim_it_writes_is_shown_nowhere():
    sent, foreign, _ = sentinels()
    ins = fresh("partial")
    stub = di.StubModel("Mission #12 is blocked [1]")
    q = "what does the refund rule say about sign-off over 250 euros"
    try:
        authorize(ins, stub, ["question", "knowledge"])
        before = ins.snapshot()
        s, r = ins.target.ask(q)
        assert s == 200 and r["topic"] == "Your documents" and stub.requests, r
        assert "Mission #12" not in json.dumps(r), r                                 # not a choice of lines: nothing of it is shown
        assert r["provenance"]["class"] == "evidence" and r["model_answer_withheld"]["reason"] == "not_a_selection"
        stub.answer = '{"lines": ["1.1"]}'
        s, r = ins.target.ask(q)
        assert s == 200 and r["model_selected"] is True and r["grounded"] is False and r["provenance"]["class"] == "evidence" and "not verified" in r["provenance"]["label"].lower(), r
        assert r["model_selection"]["lines"] == ["1.1"] and r["citations"] and r["text"].startswith("From this app, at ")
        assert "refund" not in r["text"].lower() or "Harbourlight" not in r["text"]       # the file's words are in the citations, not in the app's
        assert ins.snapshot() == before
        res, problems = di.run_sweep(ins, sent, foreign)
        assert problems == [] and "stripe is connected" not in "\n".join(di.blob_of(b) for s, b in res.values())
    finally:
        stub.close()


def test_a_configured_but_unauthorized_model_is_never_asked():
    ins = fresh("empty")
    stub = di.StubModel(INVENTED)
    try:
        for q in BEYOND_THE_HELP:
            s, r = ins.target.ask(q)
            assert s == 200 and "Mission #12" not in json.dumps(r) and r["kind" if "kind" in r else "topic"] == "Sidekick"
        assert stub.requests == []
    finally:
        stub.close()


# ── the two guards, each on its own ───────────────────────────────────────────────────────────────────────────────────────────────
def test_a_provider_that_serves_real_data_never_answers_from_the_scripts_even_with_no_context_mounted():
    sent, _, _ = sentinels()
    prov = LiveProjectionProvider()
    assert prov.serves_fixtures is False
    for cat, q in di.corpus():
        for ctx in ({}, {"project": "customer-ops", "section": "Missions"}):
            r = sidekick_reply(ctx, q, prov, context=None)
            assert sent.hits(r) == [], (q, r)
            assert not di.CONNECTED_CLAIM.search(di.reply_text(r)), (q, r)
            if r.get("topic") == "Sidekick":          # the generic reply, not the curated help (which explains Missions in general)
                assert "connected apps" not in r["text"].lower() and "governed mission" not in r["text"].lower(), (q, r)          # nothing it cannot do is offered


def test_the_hosted_demo_keeps_its_generic_offer_and_a_real_deployment_with_a_runtime_may_turn_a_goal_into_a_mission():
    assert "governed Mission" in sidekick_reply({}, "do my taxes", SampleProjectionProvider(), context=None)["text"]
    prov = LiveProjectionProvider()
    reply = sidekick_reply({}, "do my taxes", prov, context=None)
    assert "Nothing was guessed" in reply["text"] and reply["topic"] == "Sidekick"


def test_the_desktops_own_context_stops_the_scripts_even_on_a_provider_that_serves_fixtures(tmp_path, monkeypatch):
    """The older test helper runs a desktop on the SAMPLE provider. The scripts are the hosted demo's: a mounted context is the installed app, whatever provider it has."""
    from tests._desktop_world import DesktopWorld
    sent, _, _ = sentinels()
    w = DesktopWorld(tmp_path, monkeypatch, provider=SampleProjectionProvider())
    assert w.provider.serves_fixtures is True and w.app.state.user_context is not None
    for cat, q in di.corpus():
        r = w.post("/api/sidekick", {"ctx": {"project": "customer-ops"}, "text": q}).json()
        if r.get("topic") == "Priorities":
            continue                 # the provider's own projection of what needs the person, not a script: the sample provider serves its fixtures there, by design
        assert not [h for h in sent.hits(r) if h.startswith("script:")], (q, r)
        text = di.reply_text(r).lower()
        for phrase in ("two approvers", "tier-4 action", "slack/hubspot/stripe are connected", "(#4821)"):
            assert phrase not in text, (q, phrase)


def test_actionable_goals_create_no_mission_on_the_desktop():
    """The mission bridge needs a bound Mission Runtime. The desktop's provider binds none, so a goal stays a question: no mission, no reply that says one was made."""
    assert getattr(LiveProjectionProvider(), "mission_runtime", None) is None
    ins, rows, *_ = asked("previous")
    for row in rows:
        if row["category"] == "actions":
            assert "governed mission" not in di.reply_text(row["reply"]).lower() and not row["reply"].get("mission_id"), row
    assert ins.target.get("/api/projects/main/missions")[1] == []
