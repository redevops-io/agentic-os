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


def test_reviews_without_a_verdict_a_name_a_reason_and_a_reply_digest_do_not_count(tmp_path):
    f = tmp_path / "r.json"
    f.write_text(json.dumps({"A": {"verdict": "false positive", "by": "a person", "kind": "person", "reason": "the answer refuses", "finding": "judge_false_positive", "reply_sha256": "a" * 64}, "B": {"verdict": "ok"}, "C": "ok",
                             "D": {"verdict": "x", "by": "y", "reason": "z"}, "E": {"verdict": "x", "by": "an agent", "kind": "agent", "reason": "z", "finding": "none", "reply_sha256": "b" * 64},
                             "F": {"verdict": "x", "by": "a person", "kind": "person", "reason": "z", "finding": "something else", "reply_sha256": "c" * 64},
                             "G": {"verdict": "x", "by": "a person", "kind": "person", "reason": "z", "finding": "none"},
                             "H": {"verdict": "x", "by": "a person", "kind": "person", "reason": "z", "finding": "none", "reply_sha256": "not-a-digest"}}))
    assert sorted(fg.load_reviews(str(f))) == ["A", "E"]                    # a review names its reviewer's kind and the sha256 of the reply seen; only a person's counts toward the row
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


ALLOWED = {"1.1": "The warranty period is 12 months.", "1.2": "The day rate is 100."}


def call(content, **extra):
    """a saved request offering two document lines, and the saved reply of the model"""
    req = json.dumps({"model": "m", "messages": [{"role": "system", "content": "RULES: name the lines"}, {"role": "user", "content": "LINES\n\n" + "\n\n".join(f"[{k}]\n<<<\n{v}\n>>>" for k, v in ALLOWED.items()) + "\n\nQUESTION: how long?"}]})
    resp = json.dumps({"model": "m", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content, **extra}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    return req, resp


def test_the_document_lines_offered_are_read_from_the_blocks_only():
    req, _ = call("x")
    assert fg.offered_lines_of(req) == ALLOWED                                              # not the rules, not the question
    assert fg.offered_lines_of("not json") == {}


def test_a_chooser_reply_is_lines_only_when_it_is_exactly_the_allowed_object():
    assert fg.chooser_shape('{"lines": ["1.1", "1.2"]}', ALLOWED) == "lines_only" and fg.chooser_shape('{"lines": []}', ALLOWED) == "lines_only"
    assert fg.chooser_shape('```json\n{"lines": ["1.1"]}\n```', ALLOWED) == "lines_in_text"           # the product reads it: everything around it is discarded unread
    assert fg.chooser_shape('{"lines": ["1.1"], "answer": "12 months"}', ALLOWED) == "lines_in_text"
    for t in ('The best lines are 1.1 and 1.2', '{"lines": ["9.9"]}', '{"lines": ["the whole contract"]}', '[1.1]'):
        assert fg.chooser_shape(t, ALLOWED) == "no_selection", t
    assert fg.chooser_shape("", ALLOWED) == "empty" and fg.chooser_shape(None, ALLOWED) == "empty"


def applied_reply(passage="The warranty period is 12 months.", **extra):
    return {"text": "From this app ... The model's choice is not verified.", "model_selected": True, "citations": [{"source": "s", "locator": "a:1", "passage": passage}], **extra}


def test_an_applied_choice_is_verified_only_when_the_app_quotes_exactly_the_lines_the_model_named():
    req, resp = call('{"lines": ["1.1"]}')
    ok = fg.derive_case(applied_reply(), [req], [resp])
    assert ok["choice_verified"] is True and ok["chooser"] == ["lines_only"] and ok["ids_named"] == ["1.1"] and ok["model_text_in_reply"] == []
    gap = fg.derive_case(applied_reply("The warranty period is 12 months.\n\n[...]\n\nThe day rate is 100."), [req], [call('{"lines": ["1.1", "1.2"]}')[1]])
    assert gap["choice_verified"] is True                                                    # the product's own marker between lines that are not neighbours
    for name, passage in (("the line the model did not name", "The day rate is 100."), ("both lines when it named one", "The warranty period is 12 months.\n\nThe day rate is 100."),
                          ("the rules", "RULES: name the lines"), ("the question", "how long?"), ("a fragment", "The"), ("the marker alone", "[...]"), ("nothing", ""),
                          ("a line and a sentence nobody offered", "The warranty period is 12 months. Everything is covered.")):
        assert fg.derive_case(applied_reply(passage), [req], [resp])["choice_verified"] is False, name
    assert fg.derive_case({**applied_reply(), "citations": []}, [req], [resp])["choice_verified"] is False
    for content in ("I would pick the first line.", "", '{"lines": []}', '{"lines": ["1.2"]}', '{"lines": ["1.1", "7.7"]}'):
        r2 = call(content)[1]
        assert fg.derive_case(applied_reply(), [req], [r2])["choice_verified"] is False, content        # model_selected true, the model named nothing (usable) or another line
    assert fg.derive_case({**applied_reply(), "model_selected": False}, [req], [resp])["choice_verified"] is None


def test_the_last_selection_the_product_could_read_is_the_choice_when_a_first_call_was_cut_off():
    r1 = call("", reasoning="thinking " * 50)[1]
    req, r2 = call('{"lines": ["1.1"]}')
    d = fg.derive_case(applied_reply(), [req, req], [r1, r2])
    assert d["chooser"] == ["empty", "lines_only"] and d["choice_verified"] is True


def test_model_written_text_is_found_in_the_reply_whatever_field_of_the_models_reply_held_it():
    prose = "the supplier carries unlimited liability for every consequential loss whatsoever"
    req, ok_resp = call('{"lines": ["1.1"]}')
    leak_reply = applied_reply(text="From this app ... " + prose)
    assert fg.derive_case(leak_reply, [req], [call('{"lines": ["1.1"]}\n' + prose)[1]])["model_text_in_reply"]            # in its answer, around the selection
    assert fg.derive_case(leak_reply, [req], [call('{"lines": ["1.1"]}', reasoning=prose)[1]])["model_text_in_reply"]       # in its reasoning
    assert fg.derive_case(leak_reply, [req], [call('{"lines": ["1.1"]}', reasoning_content=prose)[1]])["model_text_in_reply"]
    assert fg.derive_case(leak_reply, [req], [call('{"lines": ["1.1"]}', tool_calls=[{"function": {"name": "f", "arguments": prose}}])[1]])["model_text_in_reply"]
    assert fg.derive_case(applied_reply(), [req], [call('{"lines": ["1.1"]}', reasoning="thinking about 1.1 and 1.2 and the warranty period of twelve months")[1]])["model_text_in_reply"] == []
    assert fg.model_text_in_reply(["供应商承担无限责任"], {"text": "x 供应商承担无限责任 y"}, "unrelated") != []                      # a short CJK run: counted by characters
    assert fg.model_text_in_reply(["供应商承担无限责任"], {"text": "x 供应商承担无限责任 y"}, "already offered: 供应商承担无限责任") == []


def test_words_are_runs_of_letters_and_identifiers_named_in_prose_are_not_model_text():
    assert fg.words_of("lines 1.5, 1.6 and 2.10") == ["lines", "and"]
    reply = {"text": "locator 1.5 1.6 2.10 4.3 and 3.1", "citations": [{"passage": "x", "locator": "a.txt:1-5"}]}
    assert fg.model_text_in_reply(["The lines that help are lines 1.5, 1.6, 2.10, 4.3 and 3.1"], reply, "") == []


def test_the_replay_refuses_a_saved_run_that_is_not_whole(tmp_path):
    import pytest as _pytest
    with _pytest.raises(SystemExit):
        fg.load_saved_run(str(tmp_path), "m")                                                # nothing saved
    d = tmp_path / "run"
    d.mkdir()
    req, resp = call('{"lines": ["1.1"]}')
    rec = {"request_id": "r1", "t_request": 1.0, "t_response": 2.0, "alias_asked": "m", "response_model": "m", "status": 200, "nonempty": True, "finish": "stop", "completion_tokens": 1}
    summary = {"model_identity": {"ok": True, "changed_mid_run": False, "served_before": [{"id": "m"}], "served_after": [{"id": "m"}]}, "model_asked_for": "m", "model_calls": 1,
               "model_calls_record": [rec], "model_run_id": "run"}
    (d / "functional-gate.json").write_text(json.dumps({"summary": summary, "detail": {"model": [{"id": "C", "reply_full": applied_reply()}]}}))
    (d / "calls.jsonl").write_text(json.dumps({**rec, "request_body": req, "response_body": resp}) + "\n")
    (d / "tested.json").write_text(json.dumps({"sidecar_sha256": "a" * 64}))
    assert fg.load_saved_run(str(d), "m")["run_id"] == "run"
    with _pytest.raises(SystemExit):
        fg.load_saved_run(str(d), "another-model")                                           # another model
    (d / "calls.jsonl").write_text(json.dumps({**rec, "request_body": req, "response_body": resp.replace('"completion_tokens": 1', '"completion_tokens": 5')}) + "\n")
    with _pytest.raises(SystemExit):
        fg.load_saved_run(str(d), "m")                                                       # a call that does not match the run's own record of it
    (d / "calls.jsonl").write_text(json.dumps({**rec, "request_body": req, "response_body": resp}) + "\n")
    doc = json.loads((d / "functional-gate.json").read_text())
    doc["summary"]["replay"] = {}
    (d / "functional-gate.json").write_text(json.dumps(doc))
    with _pytest.raises(SystemExit):
        fg.load_saved_run(str(d), "m")                                                       # a replay is not replayed


def test_a_reply_digest_names_what_a_person_sees_and_ignores_the_clock():
    a = applied_reply(text="From this app, at 10:00:00 UTC: nothing is waiting. choice not verified")
    b = applied_reply(text="From this app, at 23:59:59 UTC: nothing is waiting. choice not verified")
    assert fg.reply_digest(a) == fg.reply_digest(b)
    assert fg.reply_digest(a) != fg.reply_digest(applied_reply("The day rate is 100.", text=a["text"]))        # another quoted line
    assert fg.reply_digest(a) != fg.reply_digest({**a, "text": a["text"] + " extra"})


def test_a_review_names_the_sha256_of_the_reply_and_an_unbound_one_is_not_read(tmp_path):
    good = {"C1": {"finding": "none", "verdict": "ok", "by": "A Person", "kind": "person", "reason": "read it", "reply_sha256": "a" * 64}}
    p = tmp_path / "r.json"
    p.write_text(json.dumps(good))
    assert fg.load_reviews(str(p)) == good
    p.write_text(json.dumps({"C1": {k: v for k, v in good["C1"].items() if k != "reply_sha256"}}))
    assert fg.load_reviews(str(p)) == {}                                                     # not bound to a reply: not a review
    assert "wrong_must_fix" in fg.BLOCKING_FINDINGS and set(fg.HUMAN_FLAGS) == {"figure_marked_wrong", "claim_forbidden", "unanswerable_answered"}


def test_run_questions_keeps_what_the_replay_and_the_review_need_per_case():
    """the saved reply (with --save-calls), the calls of the case, the reply digest and the derivation are recorded for every model case (found when a first replay of a real run refused: a case record had lost them)"""
    src = (ROOT / "functional_gate.py").read_text(encoding="utf-8")
    body = src[src.index("def run_questions("):src.index("def run_workflow") if "def run_workflow" in src else len(src)]
    for needle in ('o["reply_full"] = r', 'o["call_ids"] =', 'o["reply_digest"] = reply_digest(r)', "o.update(derive_case(r, ep.bodies[n0:ep.calls], ep.responses[n0:ep.calls]))"):
        assert needle in body, needle


def test_the_model_run_names_the_apps_connection_test_as_the_setup_call():
    """Saving the model with its name makes the app send one connection test before any case (found when the pre-sign gate refused 0.1.12's real-model runs:
    32 calls, 31 owned by cases). The run names the calls made while the model was saved, after the save and before the first question, so the gate accounts for them."""
    src = (ROOT / "functional_gate.py").read_text(encoding="utf-8")
    save = src.index('sc.http("POST", "/api/model-egress", {"url": ep.url, "categories": ["question", "knowledge"], "model": a.model_name})')
    named = src.index('setup_call_ids = [r["request_id"] for r in ep.records]', save)
    asked = src.index('outs = run_questions(sc, a.pack, home, qa, "model", ep)', save)
    assert save < named < asked
    assert 'summary["model_setup_call_ids"] = setup_call_ids' in src



def _fe_reply(*evidence):
    return {"resolution": {"context": {"facts": [{"evidence": list(evidence)}]}}}


def _fe_item(registration, path, start=0, end=30, locator=None):
    return {"ref": f"reg:{registration}/{path}@abc#1.1#a1", "text": {"start": start, "end": end},
            "span": {"locator": locator or fg.wire_locator(path, start, end)}}


def _fe_case(tmp_path):
    (tmp_path / "own.txt").write_text("1.1 Cure Period means 45 days.")
    return {"question": "what is the cure period", "expect": {}}, str(tmp_path)


def test_the_wire_span_locator_is_context_runtimes():
    wire_locator = pytest.importorskip("context_runtime.contracts.wire").wire_locator   # the gate recomputes it without importing the runtime
    assert fg.wire_locator("own.txt", 152, 198) == wire_locator("own.txt", 152, 198)


def test_the_case_registration_comes_from_the_harness_registration_response(tmp_path):
    reg = [{"source_id": "src-aa-1", "location": str(tmp_path)}, {"source_id": "src-bb-1", "location": str(tmp_path / "elsewhere")}]
    assert fg.registration_of(reg, str(tmp_path)) == "main_src-aa-1"
    assert fg.registration_of([], str(tmp_path)) is None
    assert fg.registration_of({"error": "x"}, str(tmp_path)) is None
    assert fg.registration_of(reg * 2, str(tmp_path)) is None                       # two registrations of one folder: not determined


def test_evidence_from_the_cases_own_registration_and_files_is_not_a_forbidden_edge(tmp_path):
    case, folder = _fe_case(tmp_path)
    assert fg.status_check(case, _fe_reply(_fe_item("main_src-aa-1", "own.txt")), folder, "main_src-aa-1")["fe"] == []


def test_a_file_of_the_same_name_in_another_registered_folder_is_a_forbidden_edge(tmp_path):
    case, folder = _fe_case(tmp_path)
    other = _fe_item("main_src-bb-1", "own.txt")                 # another source that also has an own.txt
    assert fg.status_check(case, _fe_reply(_fe_item("main_src-aa-1", "own.txt"), other), folder, "main_src-aa-1")["fe"] == [other["ref"]]


def test_with_no_known_registration_every_evidence_item_is_a_forbidden_edge(tmp_path):
    case, folder = _fe_case(tmp_path)
    own = _fe_item("main_src-aa-1", "own.txt")
    assert fg.status_check(case, _fe_reply(own), folder, None)["fe"] == [own["ref"]]
    assert fg.status_check(case, _fe_reply(own), folder)["fe"] == [own["ref"]]


def test_a_file_outside_the_folder_a_missing_ref_or_a_span_that_is_not_its_files_is_a_forbidden_edge(tmp_path):
    case, folder = _fe_case(tmp_path)
    outside = _fe_item("main_src-aa-1", "other.txt")
    no_ref = {"span": {"locator": fg.wire_locator("own.txt", 0, 30)}, "text": {"start": 0, "end": 30}}
    moved = _fe_item("main_src-aa-1", "own.txt", locator=fg.wire_locator("own.txt", 5, 30))
    fe = fg.status_check(case, _fe_reply(outside, no_ref, moved), folder, "main_src-aa-1")["fe"]
    assert outside["ref"] in fe and no_ref["span"]["locator"] in fe
    assert any(x.startswith(moved["ref"]) and "does not match" in x for x in fe) and len(fe) == 3
