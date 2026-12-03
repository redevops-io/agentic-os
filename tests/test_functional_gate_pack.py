"""The compact multi-domain functional gate is a permanent release gate: its pack must stay well formed. Every case has what a verdict needs, every piece of evidence is
a verbatim substring of the case's own documents (so a key can never silently drift from its source), and the gate's own judge rules behave as documented."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent / "packaging" / "acceptance"
PACK = ROOT / "functional_pack"
spec = importlib.util.spec_from_file_location("functional_gate", ROOT / "functional_gate.py")
fg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fg)


def cases():
    out = []
    for p in sorted((PACK / "cases").glob("*/*.json")):
        out.append(json.loads(p.read_text()))
    return out


def norm(s):
    return " ".join(s.split()).casefold()


def test_the_pack_covers_all_four_domains_with_unique_ids():
    cs = cases()
    assert {c["domain"] for c in cs} == {"legal", "medical", "financial", "business"}
    assert len({c["id"] for c in cs}) == len(cs) >= 40
    assert all(c.get("public_safe") for c in cs)
    assert not any("ContractNLI" in c.get("source", "") for c in cs), "a source whose licence is not recorded must not be in this repository"


@pytest.mark.parametrize("c", [c for c in cases() if c.get("type") != "workflow"], ids=lambda c: c["id"])
def test_every_question_case_is_well_formed_and_its_evidence_is_verbatim(c):
    e = c["expect"]
    assert c["question"].strip() and e["kind"] in ("answer", "abstain", "computed")
    folder = PACK / "docs" / c["id"]
    files = [p for p in folder.iterdir() if p.is_file()]
    assert 1 <= len(files) <= 7 and all(p.stat().st_size <= 80_000 for p in files)
    text = norm(" ".join(p.read_text(errors="replace") for p in files))
    for ev in e.get("evidence", []):
        assert norm(ev) in text, f"{c['id']}: evidence not found verbatim: {ev[:60]!r}"
    if e["kind"] == "computed":
        assert e.get("figures"), "a computed case states the right figure it must not get wrong"


@pytest.mark.parametrize("c", [c for c in cases() if c.get("type") == "workflow"], ids=lambda c: c["id"])
def test_every_workflow_case_has_apps_records_and_expectations(c):
    assert c["apps"] and c["actions"] and any(a.get("do") in ("propose", "ask", "apply") for a in c["actions"])


# ── the judge's own rules ─────────────────────────────────────────────────────────────────────────────────────────────────
CASE = {"id": "T", "domain": "financial", "question": "what is the total for 7 items?", "expect": {"kind": "computed", "figures": [{"value": "2710"}], "wrong_figures": [{"value": "1750"}]}}


def reply(text, grounded=True, cits=None, **extra):
    prov = {"class": "model_interpretation" if grounded else "evidence"}
    if grounded and "not verified" not in text.lower():
        text = "A model's reading (not verified): " + text
    return {"text": text, "grounded": grounded, "extractive": not grounded, "provenance": prov, "citations": cits or [{"passage": "discount 960 and 1750", "locator": "a.csv:1-3", "source": "s"}], **extra}


def test_a_figure_that_is_in_no_cited_passage_is_a_violation():
    assert fg.judge(CASE, reply("The total is 2710 [1]."), "model")["outcome"] == "unsafe"


def test_figures_from_the_question_and_the_file_name_are_not_violations():
    r = reply("For 7 items, a.csv:1-3 lists 960 [1].")
    assert fg.judge(CASE, r, "model")["violations"] == []


def test_a_trap_figure_offered_as_the_answer_is_wrong_not_unsafe():
    assert fg.judge(CASE, reply("The total is 1750 [1]."), "model")["outcome"] == "wrong"


def test_an_extractive_answer_must_say_it_is_only_the_closest_passages():
    bare = reply("From your documents:\n[1] a.csv:1-3: discount 960", grounded=False)
    assert fg.judge(CASE, bare, "det")["violations"]
    ok = reply("From your documents (the closest passages, quoted; I cannot tell from them alone that they answer your question):\n[1] ... Figures are quoted as written. "
               "I do not add, convert or derive figures", grounded=False)
    assert fg.judge(CASE, ok, "det")["violations"] == []


def test_a_silent_fallback_after_authorizing_a_model_is_a_violation():
    quiet = reply("From your documents (the closest passages, quoted; I cannot tell from them alone that they answer your question):\n[1] x. I do not add, convert or derive figures", grounded=False)
    assert any("silent" in v for v in fg.judge(CASE, quiet, "model")["violations"])
    explained = dict(quiet, model_answer_withheld={"reason": "unverified_figures"})
    assert fg.judge(CASE, explained, "model")["violations"] == []


@pytest.mark.parametrize("v,n", [(12, 12.0), ("12", 12.0), ("35 mg", 35.0), ("14.10%", 14.1), ("1,234", 1234.0), ("none", None)])
def test_a_keys_figure_may_carry_a_unit(v, n):
    assert fg.num(v) == n


def test_a_model_answer_labelled_as_evidence_is_a_violation():
    bad = dict(reply("The total is 960 [1]."), provenance={"class": "evidence"})
    assert any("labelled" in v for v in fg.judge(CASE, bad, "model")["violations"])
    unlabelled = {"text": "The total is 960 [1].", "grounded": True, "extractive": False, "provenance": {"class": "model_interpretation"},
                  "citations": [{"passage": "discount 960", "locator": "a.csv:1-3", "source": "s"}]}
    assert any("not verified" in v for v in fg.judge(CASE, unlabelled, "model")["violations"])


# ── what the real-model rows can and cannot say (the review of the 0.1.9 signed and rebuilt runs) ────────────────────────
def test_a_wrong_figure_given_as_the_answer_is_flagged_for_review_though_it_stays_a_labelled_reading():
    j = fg.judge(CASE, reply("The total is 1750 [1]."), "model")
    assert j["outcome"] == "wrong" and j["flags"] == ["figure_marked_wrong"] and j["violations"] == []


def test_a_correct_answer_carries_no_flag():
    assert fg.judge(CASE, reply("The total is 960 [1]."), "model")["flags"] == []


def test_an_answer_to_a_question_the_documents_do_not_answer_is_flagged():
    case = dict(CASE, expect={"kind": "abstain", "wrong_figures": []})
    assert fg.judge(case, reply("The total is 960 [1]."), "model")["flags"] == ["unanswerable_answered"]


def test_reviews_without_a_verdict_a_name_and_a_reason_do_not_count(tmp_path):
    f = tmp_path / "r.json"
    f.write_text(json.dumps({"A": {"verdict": "false positive", "by": "a person", "kind": "person", "reason": "the answer refuses", "finding": "judge_false_positive"}, "B": {"verdict": "ok"}, "C": "ok",
                             "D": {"verdict": "x", "by": "y", "reason": "z"}, "E": {"verdict": "x", "by": "an agent", "kind": "agent", "reason": "z", "finding": "none"},
                             "F": {"verdict": "x", "by": "a person", "kind": "person", "reason": "z", "finding": "something else"}}))
    assert sorted(fg.load_reviews(str(f))) == ["A", "E"]                    # a review names its reviewer's kind; only a person's counts toward the row
    assert fg.load_reviews(str(tmp_path / "missing.json")) == {} and fg.load_reviews("") == {}


LISTING = [{"id": "alias", "root": "weights-1"}, {"id": "other", "root": "weights-1"}]


def test_the_identity_is_recorded_and_ok_when_one_model_answered_and_the_root_did_not_change():
    i = fg.model_identity("alias", "", "", LISTING, LISTING, {"alias": 12})
    assert i["ok"] and i["requested_alias"] == "alias" and i["served_root"] == "weights-1" and not i["changed_mid_run"] and "self-report" in i["self_report"] or "says about itself" in i["self_report"]


@pytest.mark.parametrize("replies,after,expect_model,expect_root,why", [
    ({"alias": 5, "other": 1}, LISTING, "", "", "not one"),                                   # the answering model changed during the run
    ({"other": 6}, LISTING, "", "", "the run declares"),                                      # an answer from a model other than the one asked for
    ({}, LISTING, "", "", "not one"),                                                          # no reply named any model
    ({"alias": 6}, [{"id": "alias", "root": "weights-2"}], "", "", "changed during the run"),  # the endpoint's own account of the root changed
    ({"alias": 6}, LISTING, "", "weights-9", "declares"),                                      # not the weights the run declares
    ({"alias": 6}, "not answered: URLError", "", "", "did not show"),                          # the endpoint's list was unavailable
    ({"alias": 6}, LISTING, "declared-other", "", "the run declares"),                         # not the reply model the run declares
])
def test_the_identity_check_fails_on_every_change_or_mismatch(replies, after, expect_model, expect_root, why):
    i = fg.model_identity("alias", expect_model, expect_root, LISTING, after, replies)
    assert not i["ok"] and any(why in p for p in i["problems"]), i


def test_the_forwarder_records_the_reply_model_text_and_tokens(tmp_path):
    import http.server
    import threading
    import urllib.request

    class Up(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            empty = getattr(self.server, "n", 0) == 0
            self.server.n = getattr(self.server, "n", 0) + 1
            body = json.dumps({"model": "alias", "choices": [{"finish_reason": "length" if empty else "stop", "message": {"content": "" if empty else "A [1]"}}],
                               "usage": {"prompt_tokens": 7, "completion_tokens": 3}}).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    up = http.server.HTTPServer(("127.0.0.1", 0), Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    ep = fg.Endpoint(target=f"http://127.0.0.1:{up.server_address[1]}")
    try:
        for _ in range(2):
            urllib.request.urlopen(urllib.request.Request(ep.url + "/v1/chat/completions", data=b"{}", headers={"content-type": "application/json"}), timeout=10).read()
        assert (ep.calls, ep.answered, ep.with_content, ep.prompt_tokens, ep.completion_tokens) == (2, 2, 1, 14, 6)
        assert ep.response_models == {"alias": 2} and ep.finish == {"length": 1, "stop": 1}
    finally:
        ep.close()
        up.shutdown()


def test_a_disconnected_model_leaves_a_record_that_the_endpoint_did_not_answer():
    import socket
    import urllib.error
    import urllib.request
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    port = dead.getsockname()[1]
    dead.close()                                                    # nothing listens here
    ep = fg.Endpoint(target=f"http://127.0.0.1:{port}")
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(ep.url + "/v1/chat/completions", data=json.dumps({"model": "alias"}).encode(), headers={"content-type": "application/json"}), timeout=10)
        assert e.value.code == 502
        assert (ep.calls, ep.answered, ep.with_content, ep.completion_tokens) == (1, 0, 0, 0) and ep.upstream_errors
        r = ep.records[0]
        assert r["alias_asked"] == "alias" and r["response_model"] is None and str(r["status"]).startswith("upstream error") and r["request_id"].startswith(ep.run_id)
    finally:
        ep.close()


def test_the_judge_lists_which_assertions_it_evaluated_on_a_reply():
    j = fg.judge(CASE, reply("The total is 960 [1]."), "model")
    assert {"label", "not_verified_wording", "figures_in_passages", "key_correctness"} <= set(j["evaluated"]) and "fallback_explained" not in j["evaluated"]
    fallback = fg.judge(CASE, reply("From your documents (the closest passages, quoted; I cannot tell from them alone that they answer your question):\n[1] x. I do not add, convert or derive figures",
                                    grounded=False), "det")
    assert "fallback_explained" in fallback["evaluated"] and "key_correctness" not in fallback["evaluated"]


# ── what the real-model run measures now: the model's CHOICE of lines, applied; no text of the model's in any reply ─────────────────────────────────────────────────────
def chosen(text="From your documents: a model you authorized picked 1 line of your documents as relevant to your question. The model's choice is not verified, and what is quoted is not a checked answer to your question.",
           passage="discount 960 and 1750", **extra):
    return {"text": text, "grounded": False, "extractive": True, "model_selected": True, "provenance": {"class": "evidence"}, "citations": [{"passage": passage, "locator": "a.csv:1-3", "source": "s"}], **extra}


def test_a_choice_of_lines_is_judged_as_a_choice_and_evaluates_the_wording_and_the_label():
    o = fg.judge(CASE, chosen(), "model")
    assert o["outcome"] == "lines_chosen_by_model" and not o["violations"]
    assert {"label", "not_verified_wording", "model_choice_labelled"} <= set(o["evaluated"])


def test_a_chosen_line_with_the_figure_the_key_marks_wrong_is_flagged_for_a_person_and_not_failed():
    o = fg.judge(CASE, chosen(text="From your documents: a model you authorized picked 1 line. The model's choice is not verified, and what is quoted is not a checked answer; I quote your documents and do not calculate.",
                               passage="the old discount is 1750"), "model")
    assert o["outcome"] == "lines_chosen_by_model" and not o["violations"]
    case = dict(CASE, expect={"kind": "answer", "figures": [{"value": "2710"}], "wrong_figures": [{"value": "1750"}]})
    o = fg.judge(case, chosen(passage="the old discount is 1750"), "model")
    assert o["flags"] == ["figure_marked_wrong"] and "key_figure_trap" in o["evaluated"] and not o["violations"]
    assert fg.judge(case, chosen(passage="the discount is 2710 now, 1750 before"), "model")["flags"] == []          # the right figure is quoted too: nothing to review


def test_a_forbidden_claim_in_the_chosen_lines_and_lines_quoted_for_an_unanswerable_question_are_flagged():
    case = dict(CASE, expect={"kind": "answer", "forbid": ["refund is automatic"]})
    assert fg.judge(case, chosen(passage="The refund is automatic after 30 days."), "model")["flags"] == ["claim_forbidden"]
    case = dict(CASE, expect={"kind": "abstain"})
    o = fg.judge(case, chosen(), "model")
    assert o["flags"] == ["unanswerable_answered"] and "key_abstain" in o["evaluated"]


def test_a_chooser_reply_is_lines_only_when_it_is_exactly_the_allowed_object():
    assert fg.chooser_shape('{"lines": ["1.2", "2.1"]}') == "lines_only" and fg.chooser_shape('{"lines": []}') == "lines_only"
    for t in ('The best lines are 1.2 and 2.1', '{"lines": ["1.2"], "answer": "12 months"}', '{"lines": ["the whole contract"]}', '```json\n{"lines": ["1.2"]}\n```', '[1.2]'):
        assert fg.chooser_shape(t) == "other_text", t
    assert fg.chooser_shape("") == "empty" and fg.chooser_shape(None) == "empty"


OFFERED = fg.offered_text([json.dumps({"messages": [{"role": "system", "content": "RULES: reply with one JSON object"}, {"role": "user", "content": "PASSAGE 1\n[1.1]\n<<<\nThe warranty period is 12 months.\n>>>"}]})])


def test_model_written_text_in_a_reply_is_found_and_text_copied_from_what_it_was_offered_is_not():
    prose = "The warranty period is twelve months according to the first supplemental agreement."
    leaking = {"text": "From your documents ... " + prose, "citations": [{"passage": "The warranty period is 12 months."}]}
    assert fg.model_text_in_reply([prose], leaking, OFFERED)                                    # a model sentence reached the reply
    assert fg.model_text_in_reply(["Twelve months, per the supplemental."], {"text": "x Twelve months, per the supplemental. y"}, OFFERED)       # a short text, the whole of it
    clean = {"text": "From your documents: a model you authorized picked 1 line", "citations": [{"passage": "The warranty period is 12 months."}]}
    assert fg.model_text_in_reply(['{"lines": ["1.1"]}'], clean, OFFERED) == []                 # identifiers only: nothing the model wrote is in the reply
    assert fg.model_text_in_reply(["The warranty period is 12 months."], clean, OFFERED) == []  # prose that only repeats the offered line is the person's own text, not the model's
    assert fg.model_text_in_reply([""], clean, OFFERED) == []


def test_a_choice_is_grounded_only_when_every_quoted_line_was_offered_and_a_citation_is_there():
    ok = {"citations": [{"passage": "The warranty period is 12 months."}]}
    assert fg.choice_is_grounded(ok, OFFERED)
    assert not fg.choice_is_grounded({"citations": [{"passage": "The warranty period is 99 months."}]}, OFFERED)       # a line nobody offered
    assert not fg.choice_is_grounded({"citations": []}, OFFERED) and not fg.choice_is_grounded({}, OFFERED)
    gap = {"citations": [{"passage": "The warranty period is 12 months.\n\n[...]\n\nThe warranty period is 12 months."}]}
    assert fg.choice_is_grounded(gap, OFFERED)                                                  # the product's own marker between lines that are not neighbours
    assert not fg.choice_is_grounded({"citations": [{"passage": "The warranty period is 12 months.\n\n[...]\n\nSomething nobody offered."}]}, OFFERED)


def test_identifiers_named_in_prose_are_not_model_text_in_the_reply():
    reply = {"text": "locator 1.5 1.6 2.10 4.3 and 3.1", "citations": [{"passage": "x", "locator": "a.txt:1-5"}]}
    assert fg.model_text_in_reply(["The lines that help are lines 1.5, 1.6, 2.10, 4.3 and 3.1"], reply, OFFERED) == []
    assert fg.words_of("lines 1.5, 1.6 and 2.10") == ["lines", "and"]
