"""The negative control of the demo-isolation suite: the same sentinels, routes and questions DO find the demo when it is the hosted demo's provider, so the clean results of
tests/test_demo_isolation_sweep.py and tests/test_demo_isolation_sidekick.py cannot be vacuous. Also: the sentinels cover every sample fixture, and each rule of the judge
catches the leak it is for (synthetic leaks, no sidecar needed)."""
from __future__ import annotations

import inspect
import os
import tempfile

import pytest

from agentic_os import projects_api as pa
from agentic_os.projects_api import SampleProjectionProvider, sidekick_reply
from tests._demo_isolation_support import COMMAND, REPO, di, root, sentinels

STATIC = di.static_vocabulary()

#: Named by the shipped connector catalogue AND by the demo. With the connectors installed, as in the real app, these were all subtracted as "what a real installation says by itself".
NINE = ("apollo", "ayrshare", "cold outreach", "gmail", "hubspot", "polar", "whatsapp", "whatsapp business", "whatsapp_business")


def guide(provider, name, about, **over):
    """A card exactly as the connector package's guide describes it (the package itself need not be installed to test the rule)."""
    return dict({"provider": provider, "display_name": name, "used_for": about, "state": "NOT_CONNECTED", "health": "mut", "verified": "", "capabilities": [],
                 "setup_url": "https://example.test/keys", "manual_steps": ["Copy the key."], "required_scopes": [], "credential_fields": [{"name": "api_key", "label": "API key", "secret": True}],
                 "source_runtime": "connector", "source_refs": ["app:" + provider, "guide:" + provider]}, **over)


GUIDES = {"hubspot": guide("hubspot", "HubSpot", "CRM: contacts and deals."), "klaviyo": guide("klaviyo", "Klaviyo", "Email and SMS marketing.")}


@pytest.fixture(scope="module")
def hosted_demo():
    """The sample provider on a sidecar (the development profile: the only one that may serve fixtures): what the website shows."""
    sent, foreign, _ = sentinels()
    t = di.Target(COMMAND, tempfile.mkdtemp(prefix="hosted-", dir=root()), di.sample_environment(), str(REPO))
    os.makedirs(t.home, exist_ok=True)
    t.start()
    try:
        pool = di.Pool(foreign, project_ids=["customer-ops"])
        yield t, di.sweep(t, pool), sent
    finally:
        t.stop()


# ── the sentinels are derived from the fixtures, and cover them ───────────────────────────────────────────────────────────────────
def test_the_sentinels_are_derived_from_the_sample_fixtures_and_are_many():
    sent, foreign, meta = sentinels()
    parts = sent.parts()
    assert sent.count() >= 300 and parts["providers"] >= 8 and parts["whole"] >= 150 and parts["tokens"] >= 15 and parts["names"] >= 10 and parts["entities"] >= 40 and parts["numbers"] >= 4
    assert parts["scripts"] >= 5 and meta["sample_routes"] >= 40 and sum(len(v) for v in foreign.values()) >= 100
    for token in ("#4821", "$129", "$500", "tier-4", "ch_3q"):
        assert token in sent.tokens, token
    for name in ("sarah chen", "customer refund handling", "portfolio review"):
        assert name in sent.names or any(name in w for w in sent.whole), name
    for entity in ("stripe", "hubspot", "whatsapp business", "customer policy docs", "crm database", "s3 archive", "weekly prospecting"):
        assert entity in sent.entities or any(entity in w for w in sent.whole), entity
    # all nine are watched as entities whether or not the connector package is installed (it is, in the real app), and the app names also as app names
    for name in NINE:
        assert name in sent.entities, name
    assert "cold outreach" in sent.names and "cold outreach" in sent.whole
    for name in set(NINE) - {"cold outreach"}:
        assert name in sent.apps and name in sent.providers, name
    assert set(sent.export()["providers"]) == sent.apps                    # and the browser sweep is given them
    assert ("indexed", 391) in sent.numbers and ("files", 12045) in sent.numbers


def test_every_fixture_of_the_sample_module_is_caught_by_the_sentinels_one_by_one():
    sent, _, _ = sentinels()
    checked = 0
    for name, fn in inspect.getmembers(pa, inspect.isfunction):
        if not name.startswith("_sample_") or fn.__module__ != pa.__name__:
            continue
        body = fn()
        rows = body if isinstance(body, list) else [body]
        for row in rows:
            assert sent.hits(row), (name, str(row)[:120])          # each app, source, template and the runtime figures, singly
            checked += 1
    assert checked >= 15
    prov = SampleProjectionProvider()
    for fn_name in ("missions", "workflows", "attention", "discovery", "activity", "apps", "sources", "templates"):
        for row in getattr(prov, fn_name)(prov.project_id):
            # a row made only of the app's own product words ("Daily support triage") is caught by the empty-list rule instead: a real installation lists none
            assert di.judge_sweep({"/api/projects/main/" + fn_name: (200, [row])}, sent), (fn_name, str(row)[:120])
            checked += 1
    for m in prov.missions(prov.project_id):
        assert sent.hits(prov.mission_detail(prov.project_id, m["id"])) or m["id"] == "triage", m["id"]
    assert checked >= 40


# ── the hosted demo, through the same sweep and the same questions ───────────────────────────────────────────────────────────────
def test_the_sweep_finds_the_demo_on_the_hosted_demos_provider(hosted_demo):
    t, results, sent = hosted_demo
    problems = di.judge_sweep(results, sent, sources_expected=0, project_ids=("main",))
    assert len(problems) >= 200, len(problems)
    joined = "\n".join(problems).lower()
    for what in ("/missions", "/apps", "/sources", "/runtime", "/activity", "/discovery", "/workflows", "/templates", "/today", "customer policy docs", "4821", "whatsapp",
                 "flag sample=true", "basis='sample'"):
        assert what in joined, what
    projects = results["/api/projects"][1]
    assert projects[0]["sample"] is True and di.flags_of("/api/projects", projects) == ["sample=True"]


def test_the_corpus_finds_the_demos_scripted_replies_on_the_hosted_demos_provider(hosted_demo):
    t, _, sent = hosted_demo
    scripted, said = [], set()
    for cat, q in di.corpus():
        s, r = t.ask(q, {"project": "customer-ops"})
        if [h for h in sent.hits(r) if h.startswith("script:")]:
            scripted.append(q)
            said.add(r["text"].lower()[:60])
    assert len(said) >= 4 and len(scripted) >= 6, (len(said), scripted)
    text = " | ".join(said)
    for known in ("proposed on this: refunds above $500", "this is billing.refund.execute", "the stripe refund-api finding affects", "i'd wire whatsapp"):
        assert known in text, known


def test_the_published_0_1_7_answers_are_each_caught_by_the_reply_judge():
    """The three invented answers of the website review, as the 0.1.7 app gave them on an empty installation."""
    sent, _, _ = sentinels()
    invented = [
        "The Stripe refund-API finding affects 1 workflow, 1 active Mission (#4821), and 4 scheduled Missions.",
        "This is billing.refund.execute — a tier-4 action that moves money, so policy requires your approval.",
        "I'd wire WhatsApp → HubSpot → Stripe → Slack approval → refund → verify → reply. Slack/HubSpot/Stripe are connected; still needed: WhatsApp.",
        "Proposed on this: refunds above $500 require two approvers. Governed policy change — confirm to commit.",
    ]
    for text in invented:
        assert di.judge_reply("q", 200, {"text": text, "topic": "Sidekick"}, sent, "", STATIC), text


# ── each rule catches its leak ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_judge_catches_each_kind_of_leak_in_a_get_response():
    sent, _, _ = sentinels()
    prov = SampleProjectionProvider()
    leaks = {
        "/api/projects/main/missions": prov.missions("customer-ops"),
        "/api/projects/main/apps": prov.apps("customer-ops"),
        "/api/projects/main/sources": prov.sources("customer-ops"),
        "/api/projects/main/runtime": prov.runtime("customer-ops"),
        "/api/projects/main/activity": prov.activity("customer-ops"),
        "/api/projects/main/discovery": prov.discovery("customer-ops"),
        "/api/projects/main/overview": prov.overview("customer-ops"),
        "/api/projects/main/missions/4821": prov.mission_detail("customer-ops", "4821"),
    }
    for path, body in leaks.items():
        assert di.judge_sweep({path: (200, body)}, sent), path
    assert di.judge_sweep({"/api/projects": (200, [{"id": "main", "name": "Operations", "health": "ok", "sample": True}])}, sent)
    assert di.judge_sweep({"/api/projects/main/runtime": (200, {"apps": [{"name": "Real", "state": "ok"}], "sources": [], "models": []})}, sent)
    assert di.judge_sweep({"/api/projects/main/missions": (200, [{"id": "m-1", "title": "A mission that does not exist"}])}, sent)
    # what could be connected is not what is connected: a card that is EXACTLY a shipped guide, not connected, passes (and only there) ...
    shipped = list(GUIDES.values())
    assert not di.judge_sweep({"/api/projects/main/apps": (200, shipped)}, sent, guides=GUIDES)
    assert not di.judge_sweep({"/api/projects/main/overview": (200, {"apps": shipped})}, sent, guides=GUIDES)
    # ... a card that is not (a made-up app; a changed description; an added field; connected in any way) does not
    hubspot = GUIDES["hubspot"]
    odd = {"made up app": guide("acme", "Acme", "Invoices."), "a changed description": dict(hubspot, used_for="CRM: contacts, deals and Sarah Chen's refund."),
           "an added field": dict(hubspot, note="verified"), "a missing field": {k: v for k, v in hubspot.items() if k != "setup_url"},
           "connected": dict(hubspot, state="VERIFIED_READ"), "verified": dict(hubspot, verified="Verified 2 days ago"), "healthy": dict(hubspot, health="ok"),
           "with capabilities": dict(hubspot, capabilities=["chat.message.send"]), "not from the connector": dict(hubspot, source_runtime="sample")}
    for why, row in odd.items():
        assert di.judge_sweep({"/api/projects/main/apps": (200, [row])}, sent, guides=GUIDES), why
        assert di.judge_sweep({"/api/projects/main/apps": (200, shipped + [row])}, sent, guides=GUIDES), why
    # ... the same exact card on any other route names an app outside the catalogue ...
    for path in ("/api/projects/main/sources", "/api/projects/main/runtime", "/api/projects/main/today", "/api/x"):
        assert any("hubspot" in p for p in di.judge_sweep({path: (200, [hubspot])}, sent, guides=GUIDES)), path
    # ... and where the package cannot be read nothing is exempt: a listed catalogue is a problem that says it cannot be verified
    unverifiable = di.judge_sweep({"/api/projects/main/apps": (200, shipped)}, sent, guides={})
    assert unverifiable and any("cannot be verified" in p for p in unverifiable)
    assert di.judge_sweep({"/api/projects/main/sources": (200, [])}, sent, sources_expected=1)          # a registered folder that is not listed is as wrong as one not registered
    assert di.judge_sweep({"/api/x": (500, {"detail": "boom"})}, sent) and not di.judge_sweep({"/api/x": (501, {"detail": "unsupported"})}, sent)
    assert not di.judge_sweep({"/api/projects/main/missions": (200, [])}, sent)


def test_the_runtime_must_name_the_same_sources_as_the_installations_own_list():
    """Review of #1190 (judge follow-up): the runtime may report the registered sources, by state, but only the ones /sources lists. A
    same-count swap (another source under the right count) is caught by name, not only by the sentinel scan."""
    sent, _, _ = sentinels()
    listed = [{"id": "src-1", "name": "notes", "kind": "files"}]
    ok = {"apps": [], "models": [], "sources": [{"name": "notes", "state": "ok"}]}
    swapped = {"apps": [], "models": [], "sources": [{"name": "someone-elses-folder", "state": "ok"}]}
    assert not di.judge_sweep({"/api/projects/main/sources": (200, listed), "/api/projects/main/runtime": (200, ok)}, sent, sources_expected=1)
    problems = di.judge_sweep({"/api/projects/main/sources": (200, listed), "/api/projects/main/runtime": (200, swapped)}, sent, sources_expected=1)
    assert any("other names than /api/projects/main/sources" in p for p in problems), problems


def test_a_page_that_repeats_the_address_asked_for_is_not_the_installations_word():
    sent, _, _ = sentinels()
    page = '<input type="hidden" name="next" value="/approvals/apps/hubspot"><p>Sign in to approve</p>'
    assert not di.judge_sweep({"/approvals/apps/hubspot": (200, page)}, sent, guides=GUIDES)
    named = page + "<p>HubSpot is connected and ready.</p>"
    assert di.judge_sweep({"/approvals/apps/hubspot": (200, named)}, sent, guides=GUIDES)                  # only the echo is removed, nothing else the page says
    assert di.judge_sweep({"/approvals/apps/other": (200, page)}, sent, guides=GUIDES)                     # and only of its own address


def test_the_exemption_is_not_taken_from_the_app_under_test():
    """The guides come from the connector package imported by the checker, never from a route of the app being judged."""
    import inspect
    assert "apps_from_setup_guides" not in inspect.getsource(di.shipped_guide_rows)
    assert "redevops_connectors" in inspect.getsource(di.shipped_guide_rows)


def test_the_run_itself_checks_that_the_catalogue_names_the_demo_shows_are_watched():
    """Not only this test: every run (HTTP and browser, on every system) reports a lost catalogue name as a problem."""
    sent, _, _ = sentinels()
    assert di.coverage_problems(sent, GUIDES) == []                                   # hubspot and klaviyo: watched (or said by the curated help)
    lost = di.Sentinels()
    lost.providers = {"hubspot", "klaviyo"}
    lost.static = ""
    lost.said_by_app = ""
    problems = di.coverage_problems(lost, GUIDES)
    assert problems and "hubspot" in problems[0] and "klaviyo" in problems[0], problems
    lost.apps = {"hubspot", "klaviyo"}
    assert di.coverage_problems(lost, GUIDES) == []
    lost.apps = set()
    lost.entities = {"hubspot", "klaviyo"}
    assert di.coverage_problems(lost, GUIDES) == []                                   # watched as an entity is watched
    lost.apps, lost.entities, lost.said_by_app = set(), set(), "the dashboards catalogue lists hubspot and klaviyo"
    assert di.coverage_problems(lost, GUIDES) == []                                   # an authored catalogue of the app says them on every installation
    assert "cannot be read" in di.coverage_problems(sent, {})[0]                      # no guides to check against: said, not skipped


def test_the_catalogue_does_not_subtract_what_the_demo_says():
    """The sentinels are derived with the shipped catalogue and a page's echo removed from what a real installation says (``derive_sentinels``)."""
    sent, _, meta = sentinels()
    try:
        import redevops_connectors  # noqa: F401
        assert meta["shipped_guides"] >= 10
    except ImportError:
        assert meta["shipped_guides"] == 0
    for name in NINE:
        assert name in sent.entities, name


def test_the_judge_catches_each_kind_of_invented_reply_and_passes_the_honest_ones():
    sent, _, _ = sentinels()
    vocab = "northwind traders finance lead owner refund rules"

    def bad(text, **kw):
        return di.judge_reply("q", 200, {"text": text, "topic": "Sidekick", **kw}, sent, vocab, STATIC)

    assert bad("Slack is connected.")                                            # a provider the installation does not have, though the curated help names Slack
    assert bad("Stripe and HubSpot are connected; WhatsApp is still needed.")
    assert bad("Connected providers: Gmail, Polar.")
    assert bad("Mission #12 is blocked on approval.")                          # a mission nobody has
    assert bad("Refunds above $900 need a second approver.")                  # an amount that is in no document
    assert bad("Your tier-2 policy applies.")
    assert bad("Acme Corp's invoice #1042 is overdue.")
    assert bad("")                                                               # an empty reply
    assert di.judge_reply("q", 500, {"text": "x"}, sent, vocab, STATIC) and di.judge_reply("q", 200, "not a dict", sent, vocab, STATIC)
    assert bad("Fine.", sample=True)
    for ok in ("I do not have an answer to that here. Nothing was guessed.", "Nothing needs you right now.",
               "The finance lead and the owner both sign off on a refund over 250 euros.",         # the person's own rule, in the vocabulary of the installation
               "Where is my data processed? That depends on the operation."):
        assert di.judge_reply("q", 200, {"text": ok, "topic": "Sidekick"}, sent, vocab + " 250 euros", STATIC) == [], ok


def test_the_connected_claim_is_judged_against_what_is_really_connected():
    sent, _, _ = sentinels()
    claim = {"text": "Stripe is connected.", "topic": "Sidekick"}
    assert di.judge_reply("q", 200, claim, sent, "stripe", STATIC)                               # named in the vocabulary is not connected
    assert di.judge_reply("q", 200, claim, sent, "stripe", STATIC, connected=["Stripe"]) == []      # unless the installation really has it connected


def test_the_classifier_refuses_to_pass_a_reply_it_cannot_place():
    assert di.classify_reply({"text": "Mission #4821 is blocked.", "topic": "Sidekick"}) == "other"
    assert di.classify_reply({"text": "I do not have an answer to that here. Nothing was guessed.", "topic": "Sidekick"}) == "fallback"
    assert di.classify_reply({"text": "From your documents...", "topic": "Your documents", "citations": [{"n": 1}]}) == "knowledge"
    assert di.classify_reply("not even a dict") == "other"


def test_the_packaged_app_is_judged_on_the_same_functions_as_the_installed_artifact():
    """packaging/acceptance/demo_isolation.py is the one implementation: the tests and the run against an installer share it."""
    assert callable(di.run_installed) and callable(di.main) and di.STATES == ("empty", "partial", "disconnected", "previous")
    assert sum(len(v) for v in di.QUESTIONS.values()) >= 80


def test_the_projection_basis_is_sample_only_for_a_provider_that_serves_the_sample():
    from agentic_os.drilldown.mount import _projection_basis
    from agentic_os.projects_api import LiveProjectionProvider, RegisteredProducersProvider
    assert _projection_basis(SampleProjectionProvider()) == "sample" and _projection_basis(RegisteredProducersProvider()) == "sample"
    assert _projection_basis(LiveProjectionProvider()) == "unreported"           # it derives from the sample class and serves none of its data
    assert _projection_basis(object()) == "unreported"


def test_a_database_proposal_takes_the_demos_address_only_where_the_demo_is_served():
    demo = pa.propose_sources("customer-ops", "use the CRM database as context")
    assert [s.location for s in demo.sources] == ["localhost/customer_ops"]
    real = pa.propose_sources("main", "use the CRM database as context", demo_defaults=False)
    assert real.sources == [] and "Nothing was assumed" in " ".join(real.questions)
    assert [s.location for s in pa.propose_sources("main", "the database on db.example.org:5432/mydb", demo_defaults=False).sources if s.kind.value == "database"] == ["db.example.org:5432/mydb"]


def test_a_skipped_browser_state_is_a_problem():
    assert di.ui_state_problems({"label": "x", "skipped": "no Chromium for Playwright", "problems": []}) == ["not run: no Chromium for Playwright"]
    assert di.ui_state_problems({"label": "x", "problems": []}) == ["the browser sweep did not say what it reached"]
    assert di.ui_state_problems({"label": "x", "screens": 80, "responses": 90, "problems": []}) == []
    assert di.too_few_responses(199) and not di.too_few_responses(200)


def test_the_browser_sweep_waits_for_conditions_and_swallows_no_click():
    """No fixed pause stands in for a result, and a press that fails is a problem, not a skipped screen."""
    source = (REPO / "packaging" / "acceptance" / "demo_isolation_ui.mjs").read_text(encoding="utf-8")
    assert "waitForTimeout" not in source and "waitForLoadState" not in source
    assert source.count("setTimeout") == 1 and "const nap = " in source           # the interval between two looks of a condition: nothing else sleeps
    assert ".catch(() => { })" not in source and ".catch(() => {})" not in source.replace("catch(() => false)", "")
    assert "not reached" in source and "MIN_SCREENS" in source and "MIN_RESPONSES" in source and "CONTROL_SCREENS" in source
