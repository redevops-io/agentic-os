"""Regression tests for the defects a real-data qualification found in the user-context release (each one was invisible to the earlier installed-app and
browser tests). One section per finding; the ids (F-n) are those of the qualification report. Generic behaviour only: nothing here names a domain."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from agentic_os.knowledge import answer
from agentic_os.knowledge.search import Passage
from agentic_os.model_egress import ModelEgress, normalize_base
from agentic_os.sidekick.followup import money
from agentic_os.sidekick_assistant import OpenAICompatModel
from tests._desktop_world import DesktopWorld
from tests.test_model_egress import Capture
from tests.test_user_context_followup import DEALS, INVOICES, ONBOARDING, RULE, add_deal, entry, propose


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = DesktopWorld(tmp_path, monkeypatch, apps=True)
    for d in (DEALS, ONBOARDING, INVOICES):
        world.install_app(d)
    return world


def ask(w, text):
    return w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": text}).json()


def P(n, text, locator="f.csv:1-5", chunks=0):
    return Passage(n, "s", "f.csv", locator, text, chunks)


# ── F-1 / F-6: no scripted demo reply on the desktop; an honest fallback ─────────────────────────────────────────────
@pytest.mark.parametrize("question", ["Which change orders affected building K005? Join them.", "which active mission is blocked?", "why does a refund need approval",
                                      "connect whatever you need to handle refund requests from whatsapp"])
def test_the_desktop_never_answers_with_a_scripted_demo_reply(w, question):
    t = ask(w, question)["text"]
    assert not any(x in t for x in ("Stripe", "#4821", "tier-4", "WhatsApp →")) and ("Nothing was guessed" in t or "do not have an answer" in t or "cannot" in t or "credential" in t.lower() or t)


def test_with_no_folder_registered_the_reply_says_so_not_something_unrelated(w, tmp_path):
    d = w.folder("notes", {"a.md": "The pelican manifest is signed.\n"})
    w.register(d)
    w.restart()                                           # access is not remembered; the place is
    t = ask(w, "what does the pelican manifest say?")["text"]
    assert "No folder is registered" in t and "Stripe" not in t


# ── F-2: extractive answers say what they cannot tell ─────────────────────────────────────────────────────────────────
def test_extractive_answers_say_they_are_the_closest_passages_not_a_checked_answer():
    t = answer.extractive_text([P(1, "row one"), P(2, "row two")], "what do the codes mean?")
    assert "closest passages" in t and "cannot tell" in t


def test_an_identifier_no_passage_mentions_is_named():
    t = answer.extractive_text([P(1, "project IS323M01 has 50 documents")], "what amount was approved for change order 00007 on IS125Q05?")
    assert "None of these passages mentions" in t and "00007" in t and "is125q05" in t


def test_a_question_for_a_computed_figure_is_told_that_nothing_is_calculated():
    t = answer.extractive_text([P(1, "2831.0"), P(2, "3000.0")], "what is the total paid across all years?")
    assert "do not calculate" in t


def test_how_much_of_a_file_was_read_is_stated():
    t = answer.extractive_text([P(1, "x", "big.csv:1-5", 16), P(2, "y", "big.csv:83-87", 16)], "q")
    assert "2 of its 16 sections" in t


# ── F-10: figures a model computed are not accepted, and a citation does not make them so ─────────────────────────
PASS = [P(1, "amount_decimal 2831.0 paid; 3000.0 paid; 11,408.0 paid; 20211.0 paid"), P(2, "dose 50 mg twice daily; effective 2020-01-31")]


@pytest.mark.parametrize("text,bad", [
    ("The four paid amounts are 2,831, 3,000, 11,408 and 20,211 [1]. The total is 37,450 [1].", ["37,450"]),                      # a sum of four rows
    ("The dose is 5 mg [2].", ["5 mg"]),                                                                                        # 5 is not 50
    ("The dose is 50 g [2].", ["50 g"]),                                                                                        # right number, wrong unit
    ("The amount is $11,408 [1].", []),                                                                                         # the same figure, written differently
    ("Effective 2020-01-31 [2]; the dose is 50 mg [2].", []),
    ("The spread is 9,166,080 [1].", ["9,166,080"]),                                                                            # computed
])
def test_figures_are_checked_against_the_passages(text, bad):
    assert answer.unverified_figures(text, PASS) == bad or [b.replace(" ", "") for b in answer.unverified_figures(text, PASS)] == [b.replace(" ", "") for b in bad]


class Model:
    def __init__(self, out):
        self.out = out
        self.last_call = {}

    def complete(self, system, user):
        return self.out


def test_a_cited_answer_with_a_computed_total_is_withheld_with_the_figure_named():
    g = answer.grounded_answer(Model("Total paid is 37,450 [1]."), "total?", PASS)
    assert g.text is None and g.reason == "unverified_figures" and g.unverified == ["37,450"] and "37,450" in g.note


def test_a_cited_answer_whose_figures_are_all_in_the_passages_is_accepted():
    assert answer.grounded_answer(Model("The first amount is 2,831 [1]."), "q", PASS).text


def test_a_reply_without_a_citation_or_with_a_missing_one_is_refused():
    assert answer.grounded_answer(Model("Fine."), "q", PASS).reason == "no_citation"
    assert answer.grounded_answer(Model("Fine [9]."), "q", PASS).reason == "bad_citation"


def test_end_to_end_a_model_total_never_reaches_the_person(w, tmp_path):
    c = Capture(answer="The total is 37,450 [1].")
    try:
        d = w.folder("pay", {"rows.csv": "contract,amount\nC1,2831.0\nC1,3000.0\n"})
        w.register(d)
        w.post("/api/model-egress", {"url": c.url, "categories": ["question", "knowledge"]})
        r = ask(w, "what is the total paid on contract C1?")
        assert r["extractive"] is True and "37,450" not in r["text"].split("\n")[0] and r["model_answer_withheld"]["reason"] == "unverified_figures"
        assert "37,450" in r["model_answer_withheld"]["figures"] and "do not calculate" in r["text"]
    finally:
        c.close()


# ── F-11 / F-13: an address with /v1, and a model call that fails says why ────────────────────────────────────────
@pytest.mark.parametrize("raw,base", [("http://h:8000/v1", "http://h:8000"), ("http://h:8000/v1/", "http://h:8000"), ("http://h:8000/v1/chat/completions", "http://h:8000"),
                                      ("http://h:8000", "http://h:8000"), ("http://h:8000/proxy/v1", "http://h:8000/proxy")])
def test_an_address_is_stored_without_the_path_the_client_adds(raw, base):
    assert normalize_base(raw) == base and OpenAICompatModel(raw).base_url == base


def test_authorizing_an_address_with_v1_stores_and_matches_the_configured_one(tmp_path):
    e = ModelEgress(tmp_path, environ={"SIDEKICK_MODEL_BASE_URL": "http://127.0.0.1:9/v1"})
    a = e.authorize("http://127.0.0.1:9/v1", categories=["question"])
    assert a.url == "http://127.0.0.1:9" and e.environment()[0]["state"] == "authorized"


def test_a_failed_model_call_records_why():
    c = Capture(status=500)
    try:
        m = OpenAICompatModel(c.url, "m")
        assert m.complete("s", "u") == "" and m.last_call["reason"] == "http_500"
    finally:
        c.close()
    m2 = OpenAICompatModel("http://127.0.0.1:9", "m", timeout=1)
    assert m2.complete("s", "u") == "" and m2.last_call["reason"] == "unreachable"


def test_a_model_that_spends_its_budget_thinking_is_reported_as_such(monkeypatch):
    import io
    import urllib.request

    class R(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass
    body = json.dumps({"choices": [{"finish_reason": "length", "message": {"content": None, "reasoning": "thinking..."}}],
                       "usage": {"prompt_tokens": 900, "completion_tokens": 1024}}).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: R(body))
    from agentic_os import sidekick_assistant as sa
    sa._NO_THINKING.clear()
    m = OpenAICompatModel("http://h:1", "m")
    assert m.complete("s", "u") == "" and m.last_call["reason"] == "length" and m.last_call["completion_tokens"] == 2048 and m.last_call["calls"] == 2    # it was asked once more, with thinking off
    assert "output budget" in answer.failure_words(m.last_call)


def test_the_answer_says_the_model_did_not_answer(w):
    c = Capture(status=500)
    try:
        w.register(w.folder("n", {"a.md": "The enterprise discount ceiling is 17 percent.\n"}))
        w.post("/api/model-egress", {"url": c.url, "categories": ["question", "knowledge"]})
        r = ask(w, "enterprise discount ceiling")
        assert r["extractive"] is True and "answered with an error (http_500" not in r["text"] and "error (500)" in r["text"]
    finally:
        c.close()


# ── F-12: which authorized address serves the question ─────────────────────────────────────────────────────────────────
def test_the_configured_address_serves_the_question_whatever_the_ids(tmp_path):
    for i in range(25):                                    # ids are random: any ordering must give the same answer
        d = tmp_path / f"e{i}"
        t = [100.0]

        def clock():
            t[0] += 1
            return t[0]
        e = ModelEgress(d, clock=clock, in_boundary=lambda u: True, environ={"SIDEKICK_MODEL_BASE_URL": "http://127.0.0.1:2"})
        e.authorize("http://127.0.0.1:2", categories=["question"])
        e.authorize("http://127.0.0.1:1/v1", categories=["question"])          # authorized LATER, and not the configured one
        assert e.decide({"question"}).authorization.url == "http://127.0.0.1:2"


def test_without_a_configured_address_the_most_recently_authorized_serves(tmp_path):
    t = [0.0]

    def clock():
        t[0] += 1
        return t[0]
    e = ModelEgress(tmp_path, clock=clock, in_boundary=lambda u: True, environ={})
    e.authorize("http://127.0.0.1:1", categories=["question"])
    e.authorize("http://127.0.0.1:2", categories=["question"])
    assert e.decide({"question"}).authorization.url == "http://127.0.0.1:2"


def test_the_screen_is_told_which_address_is_in_use(w):
    c1, c2 = Capture(), Capture()
    try:
        w.post("/api/model-egress", {"url": c1.url, "categories": ["question"]})
        w.post("/api/model-egress", {"url": c2.url, "categories": ["question"]})
        v = w.get("/api/model-egress").json()
        assert v["serving"] and sum(e["in_use"] for e in v["endpoints"]) == 1 and sum(e["serves_questions"] for e in v["endpoints"]) == 1
    finally:
        c1.close()
        c2.close()


# ── F-7: a limit is never passed because a value is missing ────────────────────────────────────────────────────────────
def test_an_approval_limit_applies_to_a_record_whose_amount_is_missing(w):
    rid = w.app_store.add("local", "deals", "deals", {"customer": "NoAmount", "status": "won"}, by="t")["id"]
    entry(w, kind="rule", key="followup.approval_over", value=50000)
    entry(w, kind="rule", key="followup.skip_below", value=1000)
    entry(w, kind="convention", key="followup.rules", value=RULE)
    p = propose(w)["proposals"][0]
    assert p["skipped"] is None and all(s["needs_acknowledgement"] for s in p["steps"])
    assert any("not known" in x and "50,000" in x for x in p["steps"][0]["why"]) and any("minimum of 1,000" in x for x in p["steps"][0]["why"])


def test_a_missing_amount_with_no_limit_set_changes_nothing(w):
    w.app_store.add("local", "deals", "deals", {"customer": "NoAmount", "status": "won"}, by="t")
    entry(w, kind="convention", key="followup.rules", value=RULE)
    assert not any(s["needs_acknowledgement"] for s in propose(w)["proposals"][0]["steps"])


# ── F-8: nothing is dropped without a word ─────────────────────────────────────────────────────────────────────────────
def test_more_matches_than_the_list_holds_are_counted_and_said(w):
    for i in range(23):
        add_deal(w, f"C{i:02d}", 1000 + i)
    entry(w, kind="convention", key="followup.rules", value=RULE)
    out = propose(w)
    assert out["total"] == 23 and out["shown"] == 20 and out["truncated"] is True and any("23 follow-ups match" in n and "20 are listed" in n for n in out["notes"])
    assert "not dropped by your rules" in " ".join(out["notes"])


def test_a_short_list_is_not_marked_truncated(w):
    add_deal(w, "A", 10)
    entry(w, kind="convention", key="followup.rules", value=RULE)
    out = propose(w)
    assert out["total"] == out["shown"] == 1 and out["truncated"] is False


# ── F-14: amounts as a person writes them ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("v,s", [(7601834.0, "7,601,834"), (2964713, "2,964,713"), (3000000.0, "3,000,000"), (12.5, "12.50"), (0, "0")])
def test_amounts_are_written_with_separators(v, s):
    assert money(v) == s


def test_the_skipped_and_acknowledgement_messages_use_them(w):
    add_deal(w, "Small", 2964713)
    add_deal(w, "Big", 7601834)
    entry(w, kind="rule", key="followup.skip_below", value=3000000)
    entry(w, kind="rule", key="followup.approval_over", value=5000000)
    entry(w, kind="convention", key="followup.rules", value=RULE)
    ps = {p["source"]["summary"].split(";")[0]: p for p in propose(w)["proposals"]}
    assert "2,964,713 is below the 3,000,000" in ps["customer: Small"]["skipped"]["why"]
    assert "7,601,834 is above the 5,000,000" in ps["customer: Big"]["steps"][0]["why"][0]


# ── F-4 / F-3: terms and scope ──────────────────────────────────────────────────────────────────────────────────────────
def test_a_term_for_one_application_is_refused_with_the_reason(w):
    r = w.post("/api/context/entries", {"kind": "term", "level": "app", "ref": "deals", "key": "a win", "value": "won deal"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_scope" and "everywhere or to one workflow" in json.dumps(r.json())


def test_a_term_everywhere_or_for_one_workflow_is_accepted_and_read(w):
    for level, ref in (("global", ""), ("workflow", "operations.record_followup")):
        assert w.post("/api/context/entries", {"kind": "term", "level": level, "ref": ref, "key": f"chase {level}", "value": "follow ups"}).status_code == 200
    add_deal(w, "A", 10)
    entry(w, kind="convention", key="followup.rules", value=RULE)
    assert ask(w, "show my chase workflow")["followups"]["proposals"]


def test_the_declarations_say_what_cannot_be_expressed(w):
    d = w.get("/api/context/declarations").json()
    assert d["unsupported"][0]["what"] == "project" and "trigger names that project" in d["unsupported"][0]["words"]


# ── F-5: provenance says what shaped the result ──────────────────────────────────────────────────────────────────────────
def test_each_applied_entry_carries_a_label_in_plain_words(w):
    add_deal(w, "A", 10)
    entry(w, kind="preference", key="followup.owner", value="Sam")
    entry(w, kind="convention", key="followup.rules", value=RULE)
    applied = {a["key"]: a for a in propose(w)["context"]["applied"]}
    assert applied["followup.owner"]["label"].startswith("Who new follow-up records are assigned to") and applied["followup.rules"]["label"] == "When a deal is won"


# ── F-16 (found by the multi-domain gate): a number inside a templated sentence reads as a number ─────────────────────────────
@pytest.mark.parametrize("v,s", [(-550.0, "-550"), (1000.0, "1000"), (12.5, "12.5"), (7601834, "7601834"), (1e7, "10000000"), (0.1 + 0.2, "0.30000000000000004")])
def test_numbers_inside_a_template_read_plainly(v, s):
    from agentic_os.sidekick import followup
    assert followup._render("profit {x}", {"x": v}, {}) == f"profit {s}"


# ── F-13: a model that thinks before it answers ───────────────────────────────────────────────────────────────────────────────
def _thinking_server(answer_when_off="The ceiling is 17 percent [1]."):
    import http.server
    import threading
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
            seen.append(body)
            off = (body.get("chat_template_kwargs") or {}).get("enable_thinking") is False
            msg = {"content": answer_when_off if off else None, "reasoning": "thinking"}
            raw = json.dumps({"choices": [{"finish_reason": "stop" if off else "length", "message": msg}], "usage": {"prompt_tokens": 50, "completion_tokens": 20 if off else 1024}}).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def test_a_model_that_exhausts_its_budget_thinking_is_asked_once_more_with_thinking_off_and_remembered():
    from agentic_os import sidekick_assistant as sa
    sa._NO_THINKING.clear()
    srv, seen = _thinking_server()
    try:
        m = OpenAICompatModel(f"http://127.0.0.1:{srv.server_address[1]}", "m")
        assert m.complete("s", "u").startswith("The ceiling") and m.last_call["retried_without_thinking"] and m.last_call["calls"] == 2
        assert "chat_template_kwargs" not in seen[0] and seen[1]["chat_template_kwargs"] == {"enable_thinking": False} and seen[1]["max_tokens"] == seen[0]["max_tokens"] == 1024
        assert m.last_call["completion_tokens"] == 1044                                  # both calls are counted
        n = len(seen)
        assert m.complete("s", "u").startswith("The ceiling") and len(seen) == n + 1 and "chat_template_kwargs" in seen[-1]      # remembered: one call, not two
    finally:
        srv.shutdown()
        sa._NO_THINKING.clear()


def test_a_server_that_rejects_the_field_leaves_the_first_result_and_says_why():
    from agentic_os import sidekick_assistant as sa
    sa._NO_THINKING.clear()
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
            if "chat_template_kwargs" in body:
                raw, code = b'{"error":"unrecognized request argument"}', 400
            else:
                raw, code = json.dumps({"choices": [{"finish_reason": "length", "message": {"content": None}}], "usage": {}}).encode(), 200
            self.send_response(code)
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        m = OpenAICompatModel(f"http://127.0.0.1:{srv.server_address[1]}", "m")
        assert m.complete("s", "u") == "" and m.last_call["reason"] == "length" and not m.last_call.get("retried_without_thinking") and not sa._NO_THINKING
    finally:
        srv.shutdown()


def test_figures_in_quoted_passages_are_said_to_be_quoted_not_derived_even_without_a_keyword():
    t = answer.extractive_text([P(1, "fee 13600 per month"), P(2, "cap is a multiple of the fee")], "what is the liability cap?")
    assert "do not add, convert or derive" in t
    assert "derive" not in answer.extractive_text([P(1, "no digits here")], "what is it?")


def test_a_figure_the_person_typed_or_that_names_a_file_is_not_a_claim_about_the_documents():
    ps = [P(1, "the schedule lists codes 97161 and 97530", "rates_2024.csv:1-9")]
    assert answer.unverified_figures("Code 97760 is not listed [1].", ps) == ["97760"]
    assert answer.unverified_figures("Code 97760 is not listed [1].", ps, "is code 97760 in the schedule?") == []
    assert answer.unverified_figures("See rates_2024.csv [1].", ps, "rates_2024.csv:1-9") == []
    assert answer.unverified_figures("The total is 37450 [1].", ps, "is code 97760 in the schedule? rates_2024.csv") == ["37450"]


# ── F-7 refined: "not applicable" is not "missing" ─────────────────────────────────────────────────────────────────────────────
def test_a_list_with_no_amount_field_is_not_held_to_an_amount_limit_and_says_so(w):
    w.install_app({"schema": "aos.app-definition/v1", "id": "tickets", "name": "Tickets", "version": 1, "summary": "t", "capabilities": [],
                   "state": {"collections": [{"name": "t", "max_records": 10, "fields": [{"name": "subject", "type": "text", "required": True}, {"name": "state", "type": "text"}]}]},
                   "views": [{"id": "main", "title": "T", "blocks": [{"type": "records", "collection": "t", "columns": ["subject"]}]}]})
    w.app_store.add("local", "tickets", "t", {"subject": "S1", "state": "open"}, by="t")
    entry(w, kind="rule", key="followup.approval_over", value=100)
    entry(w, kind="convention", key="followup.rules", value={"id": "tk", "title": "Tickets", "when": {"app": "tickets", "collection": "t", "field": "state", "equals": "open"},
                                                            "then": [{"app": "onboarding", "collection": "tasks", "values": {"title": "Look at {subject}"}}]})
    out = propose(w)
    assert out["proposals"][0]["steps"][0]["needs_acknowledgement"] is False and any("do not apply to t in tickets" in n for n in out["notes"])


def test_the_reply_names_what_shaped_the_follow_ups_in_plain_words(w):
    add_deal(w, "Big", 7601834)
    entry(w, kind="rule", key="followup.approval_over", value=5000000)
    entry(w, kind="preference", key="followup.owner", value="Sam")
    entry(w, kind="convention", key="followup.rules", value=RULE)
    t = ask(w, "what follow ups do i owe?")["text"]
    assert "5,000,000" in t and "Who new follow-up records are assigned to: Sam" in t and "followup." not in t and "e+0" not in t


# ── F-17 (found by the second discovery pass): the person's documents come before the built-in explainers ─────────────────────────
def test_a_question_about_the_persons_own_contract_is_not_answered_with_the_apps_licence_text(w):
    w.register(w.folder("c", {"msa.txt": "The licence fee is 500 per month, payable by the customer on the first business day.\n"}))
    r = ask(w, "what licence fee is payable by the customer?")
    assert r["topic"] == "Your documents" and r["citations"] and "500 per month" in r["text"] and "AGPL" not in r["text"]


def test_the_explainers_still_answer_when_no_passage_matches(w):
    w.register(w.folder("c", {"msa.txt": "The fee is 500 per month.\n"}))
    r = ask(w, "how are my credentials handled?")
    assert "citations" not in r or not r["citations"]
    assert "credential" in r["text"].lower()


DOC = ("The vendor token budget is 40 tokens per request. The cloud region is eu-west. The privacy contact is legal@example.org. "
       "The supplier must follow up on the signed record within 5 days.\n")


@pytest.mark.parametrize("q,expect", [("what is the vendor token budget per request?", "40 tokens"), ("which cloud region is used?", "eu-west"),
                                      ("who is the privacy contact?", "legal@example.org"), ("when must the supplier follow up on the signed record?", "5 days")])
def test_questions_that_share_words_with_the_apps_own_intents_are_answered_from_the_persons_documents(w, q, expect):
    w.register(w.folder("c", {"contract.txt": DOC}))
    r = ask(w, q)
    assert r["topic"] == "Your documents" and r["citations"] and expect in r["text"]


def test_the_loose_follow_up_wording_means_the_workflow_only_for_someone_who_defined_one(w):
    add_deal(w, "A", 10)
    r = ask(w, "when must the supplier follow up on the signed record?")
    assert r.get("followups") is None and "have not defined a follow-up workflow" not in r["text"]
    entry(w, kind="convention", key="followup.rules", value=RULE)
    assert ask(w, "what follow ups do I owe?")["followups"]["proposals"]
    assert ask(w, "which deal record needs a follow up?")["followups"] is not None


# ── the three kinds of result are never presented as one another ───────────────────────────────────────────────────────────────
def test_quoted_passages_are_labelled_as_evidence(w):
    w.register(w.folder("c", {"p.md": "The enterprise discount ceiling is 17 percent.\n"}))
    r = ask(w, "enterprise discount ceiling")
    assert r["provenance"]["class"] == "evidence" and "Quoted from your documents" == r["provenance"]["label"]
    assert "that the passages answer your question" in r["provenance"]["not_checked"]


def test_a_models_answer_is_labelled_unverified_in_data_and_in_words(w):
    c = Capture(answer="The ceiling is 17 percent [1].")
    try:
        w.register(w.folder("c", {"p.md": "The enterprise discount ceiling is 17 percent.\n"}))
        w.post("/api/model-egress", {"url": c.url, "categories": ["question", "knowledge"]})
        r = ask(w, "enterprise discount ceiling")
        assert r["grounded"] is True and r["provenance"]["class"] == "model_interpretation" and "Not verified" in r["provenance"]["label"]
        assert r["provenance"]["not_checked"] == ["whether the reading is right"]
        assert r["text"].startswith("A model's reading of your documents (not verified")
    finally:
        c.close()


def test_a_withheld_model_answer_leaves_the_evidence_label(w):
    c = Capture(answer="The total is 987,654 [1].")
    try:
        w.register(w.folder("c", {"p.md": "The rows total is listed here: 1 and 2 and 3.\n"}))
        w.post("/api/model-egress", {"url": c.url, "categories": ["question", "knowledge"]})
        r = ask(w, "rows total")
        assert r["provenance"]["class"] == "evidence" and not r["grounded"]
    finally:
        c.close()


def test_follow_ups_are_labelled_as_worked_out_by_the_app(w):
    add_deal(w, "A", 10)
    entry(w, kind="convention", key="followup.rules", value=RULE)
    r = ask(w, "what follow ups do i owe?")
    assert r["provenance"]["class"] == "deterministic" and r["provenance"]["not_checked"] == []
