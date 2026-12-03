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
from tests._amendments_world import ask_with, close_endpoints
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
    yield DesktopWorld(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _endpoints_stop():
    yield
    close_endpoints()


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


REVOKED = {
    "Cleaning_Agreement.txt": "CLEANING AGREEMENT\nDated 2 March 2026\n\n2.1 The Contractor makes three visits per week.",
    "Amendment_1.txt": "AMENDMENT 1 TO THE CLEANING AGREEMENT\nDated 1 June 2026\n\nClause 2.1 is amended so that there are two visits per week.",
    "Amendment_2.txt": "AMENDMENT 2 TO THE CLEANING AGREEMENT\nDated 1 October 2026\n\nAmendment 1 is revoked in full with effect from the date of this Amendment.",
}
SEATS = {"Seats_Summary.md": "# Seats summary\n\n- Seats: you may have 25 named users on the licence.\n- Support: email.",
         "Addendum_A.md": "# Addendum A (signed 2 February 2026)\n\nWe are adding people. The number of seats is now 40. This replaces the 25 in the seats summary."}


@BOTH
def test_an_instrument_edge_and_its_heading_are_verified_and_the_negative_controls_hold(w, gate):
    reply, body, resp = real(w, REVOKED, "How many cleaning visits per week does the cleaning agreement require?", ["2.1 The Contractor"])
    rules = {e["rule"] for a in reply["dependency_added"] for e in a["edges"]}
    assert {"instrument", "instrument_heading", "locator"} <= rules
    assert gate.derive_case(reply, [body], [resp])["choice_verified"] is True
    no_heading = tamper(reply, body, resp, gate, lambda r: [a.__setitem__("edges", [e for e in a["edges"] if e["rule"] != "instrument_heading"]) for a in r["dependency_added"]])
    assert no_heading["choice_verified"] is False                                               # the edge to the amending lines needs the heading edge that names the instrument
    def retitle(r):
        for a in r["dependency_added"]:
            for e in a["edges"]:
                if e["rule"].startswith("instrument"):
                    e["anchor_amender"] = "Amendment 3"
    assert tamper(reply, body, resp, gate, retitle)["choice_verified"] is False                 # an instrument the amending line does not name


@BOTH
def test_a_figure_edge_is_verified_only_while_the_figure_is_in_both_lines(w, gate):
    reply, body, resp = real(w, SEATS, "How many named users does the licence allow?", ["Seats: you may have"])
    assert reply.get("dependency_added") and gate.derive_case(reply, [body], [resp])["choice_verified"] is True

    def change(r):
        for a in r["dependency_added"]:
            for e in a["edges"]:
                e["anchor_target"] = "999"
    assert tamper(reply, body, resp, gate, change)["choice_verified"] is False


@BOTH
@pytest.mark.parametrize("matched", ["the", "Gadgets", "EUR 12", "agreement", "cost"])
def test_NEGATIVE_a_fabricated_link_between_an_amending_line_and_an_unrelated_line_is_refused(w, gate, matched):
    """The attack the words-in-both-lines rule must stop: an extra line is claimed to be what an amender changes, by words that happen to be in that line but that the amender never wrote (or by words every line has)."""
    reply, body, resp = real(w, LICENCE, Q_SUPPORT, ["8.1 Support Term"])
    offered = gate.offered_lines_of(body)
    gadget = next(i for i, text in offered.items() if "Gadgets" in text) if any("Gadgets" in x for x in offered.values()) else None
    extra_line = gadget or "4.9"
    if gadget is None:
        body = body.replace("QUESTION:", "PASSAGE 4 (Reseller_Price_List.txt:3)\\n[4.9]\\n<<<\\n1. The Gadgets cost EUR 12 each under the agreement.\\n>>>\\n\\nQUESTION:")
        offered = gate.offered_lines_of(body)
    amender = next(i for i, text in offered.items() if "Section 8.1 is revised" in text)
    r = copy.deepcopy(reply)
    r["dependency_added"].append({"line": extra_line, "file": "Reseller_Price_List.txt", "locator": "x", "edges": [{"amender": amender, "target": extra_line, "rule": "subject_value", "anchor_amender": "Section 8.1", "anchor_target": matched}]})
    r["citations"].append({"n": 4, "passage": offered[extra_line], "lines": [extra_line]})
    got = gate.derive_case(r, [body], [resp])
    assert got["choice_verified"] is False and any("not linked" in p for p in got["choice_problems"]), got


def test_what_counts_as_something_the_amending_line_says():
    for gate in (FG, GR):
        assert gate.says_too("The Notice Period is varied from 90 days to 60 days.", "90 days")
        assert gate.says_too("We review each month.", "monthly") and gate.says_too("The monthly service charge is amended.", "month")          # one word, the same beginning
        assert not gate.says_too("The service charge is amended.", "month")
        assert gate.says_too("This replaces the 25 in the summary.", "25") and not gate.says_too("This replaces the 250 in the summary.", "25")
        assert not gate.says_too("The fee is revised.", "the") and not gate.says_too("The agreement is revised.", "agreement") and not gate.says_too("The fee is revised.", "Gadgets")
