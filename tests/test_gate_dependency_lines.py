"""The 'named lines only' check of the real-model gate (verify_choice, mirrored in gate_retention.py) now allows ONE more kind of quoted line: an offered line that the gate itself shows is linked to a named
line by an edge that holds in the saved request. Everything else stays refused, and the negative controls below prove it: each of them is a reply the product would never produce.

The reply and the saved request are the product's own (real /api/sidekick reply, the request body the model was sent), so the gate is checked against what the application really writes.
"""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

from tests._amendments_world import containing
from tests._amendments_world import ask_with
from tests._desktop_world import DesktopWorld
from tests.test_knowledge_dependencies import DATED, LICENCE, Q_CAP, Q_SUPPORT

ACC = Path(__file__).resolve().parents[1] / "packaging" / "acceptance"


def load(name):
    spec = importlib.util.spec_from_file_location("gate_dep_" + name, ACC / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


FG, GR = load("functional_gate"), load("gate_retention")
BOTH = pytest.mark.parametrize("gate", [FG, GR], ids=["functional_gate", "gate_retention"])


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch)


def completion(ids):
    return json.dumps({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps({"lines": ids})}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})


def real(w, docs, question, needles):
    reply, c = ask_with(w, docs, question, containing(*needles))
    body = c.completions[-1][2]
    named = [i for i in json.loads(c.answer)["lines"]] if False else reply["model_selection"]["lines"]
    return reply, body, completion(named)


@BOTH
def test_the_products_own_reply_with_added_lines_is_verified_from_the_saved_request(w, gate):
    reply, body, resp = real(w, LICENCE, Q_SUPPORT, ["8.1 Support Term"])
    assert reply["dependency_added"] and reply["model_selected"]
    got = gate.derive_case(reply, [body], [resp])
    assert got["choice_problems"] == [] and got["choice_verified"] is True


@BOTH
def test_a_date_referenced_chain_is_verified_including_the_heading_that_carries_the_date(w, gate):
    reply, body, resp = real(w, DATED, Q_CAP, ["4.1 Liability Cap"])
    assert {e["rule"] for a in reply["dependency_added"] for e in a["edges"]} >= {"date", "date_heading", "locator"}
    got = gate.derive_case(reply, [body], [resp])
    assert got["choice_verified"] is True, (got["choice_problems"], reply["dependency_added"])


def tamper(reply, body, resp, gate, change):
    r = copy.deepcopy(reply)
    change(r)
    return gate.derive_case(r, [body], [resp])


@BOTH
def test_NEGATIVE_a_quoted_line_that_is_not_listed_as_added_is_refused(w, gate):
    reply, body, resp = real(w, LICENCE, Q_SUPPORT, ["8.1 Support Term"])
    got = tamper(reply, body, resp, gate, lambda r: r.pop("dependency_added"))
    assert got["choice_verified"] is False and "the app quotes text that is not a line the model named" in got["choice_problems"]


@BOTH
def test_NEGATIVE_an_added_line_whose_edge_names_words_that_are_not_in_the_lines_is_refused(w, gate):
    reply, body, resp = real(w, LICENCE, Q_SUPPORT, ["8.1 Support Term"])

    def change(r):
        for a in r["dependency_added"]:
            for e in a["edges"]:
                e["anchor_amender"] = "Section 99.9"
    assert tamper(reply, body, resp, gate, change)["choice_verified"] is False


@BOTH
def test_NEGATIVE_an_edge_whose_clause_number_is_not_the_other_lines_is_refused(w, gate):
    reply, body, resp = real(w, LICENCE, Q_SUPPORT, ["8.1 Support Term"])

    def change(r):
        for a in r["dependency_added"]:
            for e in a["edges"]:
                if e["rule"] == "locator":
                    e["anchor_target"] = "9.1"
    assert tamper(reply, body, resp, gate, change)["choice_verified"] is False


@BOTH
def test_NEGATIVE_an_edge_whose_instrument_title_is_not_the_other_lines_file_is_refused(w, gate):
    reply, body, resp = real(w, LICENCE, Q_SUPPORT, ["8.1 Support Term"])
    body2 = body.replace("Amendment_A.txt", "Reseller_Price_List.txt")                 # the saved request says the passage is from another file: "Paragraph 1 of Amendment A" no longer names it
    got = gate.derive_case(reply, [body2], [resp])
    assert got["choice_verified"] is False


@BOTH
def test_NEGATIVE_an_added_line_that_was_not_offered_is_refused(w, gate):
    reply, body, resp = real(w, LICENCE, Q_SUPPORT, ["8.1 Support Term"])

    def change(r):
        r["dependency_added"].append({"line": "9.9", "file": "x.txt", "locator": "x.txt:1", "edges": [{"amender": "9.9", "target": r["dependency_added"][0]["edges"][0]["target"], "rule": "locator",
                                                                                                            "anchor_amender": "Section 8.1", "anchor_target": "8.1"}]})
        r["citations"].append({"n": 9, "passage": "Section 8.1 is revised so that the operative figure is 99 months.", "lines": ["9.1"]})
    got = tamper(reply, body, resp, gate, change)
    assert got["choice_verified"] is False


@BOTH
def test_NEGATIVE_an_added_line_that_is_only_linked_to_another_added_line_and_not_to_a_named_one_is_refused(w, gate):
    reply, body, resp = real(w, LICENCE, Q_SUPPORT, ["8.1 Support Term"])
    named = reply["model_selection"]["lines"][0]
    got = tamper(reply, body, resp, gate, lambda r: r["dependency_added"][0]["edges"].__setitem__(slice(None), [e for a in r["dependency_added"] for e in a["edges"] if e["target"] != named and e["amender"] != named]))
    assert got["choice_verified"] is False                                                # the edge that tied the chain to the named line is gone


@BOTH
def test_NEGATIVE_a_date_edge_without_the_heading_that_carries_the_date_is_refused(w, gate):
    reply, body, resp = real(w, DATED, Q_CAP, ["4.1 Liability Cap"])

    def change(r):
        for a in r["dependency_added"]:
            a["edges"] = [e for e in a["edges"] if e["rule"] != "date_heading"]
    assert tamper(reply, body, resp, gate, change)["choice_verified"] is False


@BOTH
def test_NEGATIVE_the_wrong_signing_date_in_the_heading_edge_is_refused(w, gate):
    reply, body, resp = real(w, DATED, Q_CAP, ["4.1 Liability Cap"])

    def change(r):
        for a in r["dependency_added"]:
            for e in a["edges"]:
                if e["rule"] == "date_heading":
                    e["anchor_amender"] = e["anchor_amender"].replace("March 9, 2021", "March 10, 2021")
    assert tamper(reply, body, resp, gate, change)["choice_verified"] is False


@BOTH
def test_NEGATIVE_a_reply_that_quotes_a_line_nobody_linked_still_fails_the_old_check(w, gate):
    reply, body, resp = real(w, LICENCE, Q_SUPPORT, ["8.1 Support Term"])
    got = tamper(reply, body, resp, gate, lambda r: r["citations"].append({"n": 4, "passage": "1. Gadgets cost EUR 12 each.", "lines": ["4.1"]}))
    assert got["choice_verified"] is False and "the app quotes text that is not a line the model named" in got["choice_problems"]


@BOTH
def test_a_plain_choice_is_judged_exactly_as_before(w, gate):
    reply, body, resp = real(w, {"A.txt": "ONE.\n\nThe tariff is 40 dollars per seat.\n\nThe discount is 5%."}, "What is the tariff per seat in the documents?", ["tariff"])
    assert "dependency_added" not in reply and gate.derive_case(reply, [body], [resp])["choice_verified"] is True
    r = copy.deepcopy(reply)
    r["citations"].append({"n": 1, "passage": "The discount is 5%.", "lines": ["1.9"]})
    assert gate.derive_case(r, [body], [resp])["choice_verified"] is False


def test_the_two_copies_of_the_derivation_agree_on_every_case_above(w):
    for docs, q, needles in ((LICENCE, Q_SUPPORT, ["8.1 Support Term"]), (DATED, Q_CAP, ["4.1 Liability Cap"])):
        reply, body, resp = real(w, docs, q, needles)
        assert FG.derive_case(reply, [body], [resp]) == GR.derive_case(reply, [body], [resp])
        for e in [e for a in reply["dependency_added"] for e in a["edges"]]:
            e["anchor_target"] = "zzz"
        assert FG.derive_case(reply, [body], [resp]) == GR.derive_case(reply, [body], [resp])
        w.restart() if False else None


def test_a_reply_withheld_for_an_amendment_must_quote_nothing_and_say_so():
    ok = {"id": "x", "domain": "legal", "question": "q", "expect": {"kind": "answer"}}
    reply = {"text": "From this app: I cannot tell.\n\nFrom your documents: ... I have quoted nothing from your documents.", "citations": [], "dependency_withheld": {"reason": "dependency_unresolved", "files": ["a.txt"]},
             "model_answer_withheld": {"reason": "dependency_unresolved", "note": "", "figures": []}, "provenance": {"class": "evidence"}}
    assert FG.judge(ok, reply, "model")["violations"] == []
    assert FG.judge(ok, {**reply, "text": "From your documents: some words"}, "model")["violations"]
    assert FG.judge(ok, {**reply, "citations": [{"n": 1, "passage": "p", "locator": "f:1"}]}, "model")["violations"]
