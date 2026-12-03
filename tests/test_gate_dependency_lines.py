"""The real-model gate and the amendment closure (functional_gate.py, mirrored in gate_retention.py).

Two things are checked from SAVED inputs, never taken from the report:
* a quoted line the model did not name must be an offered line linked to a named line by an edge that holds in the saved request AND that the runtime's own logic makes from the case's saved documents;
* a case recorded as withheld before the model was asked must be one the same logic withholds, with no call, quoting nothing; and it counts toward no floor.
The reply and request are the product's own (a real /api/sidekick reply and the request body the model was sent).
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from tests._amendments_world import ask_with, close_endpoints, containing
from tests._desktop_world import DesktopWorld
from tests.test_knowledge_dependencies import BASE, LICENCE, Q_CAP, Q_SUPPORT, rider

ACC = Path(__file__).resolve().parents[1] / "packaging" / "acceptance"


def load(name):
    spec = importlib.util.spec_from_file_location("gate_dep_" + name, ACC / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


FG, GR = load("functional_gate"), load("gate_retention")
BOTH = pytest.mark.parametrize("gate", [FG, GR], ids=["functional_gate", "gate_retention"])
RR = FG.recompute_module()


@pytest.fixture
def w(tmp_path, monkeypatch):
    yield DesktopWorld(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _endpoints_stop():
    yield
    close_endpoints()


DATED = dict(BASE, **{"Rider_Alpha.txt": rider("RIDER ALPHA", "1. Section 4.1 is revised so that the operative figure is USD 2000.", "9 March 2021"),
                      "Rider_Beta.txt": rider("RIDER BETA", "1. The change made by the instrument signed on March 9, 2021 is revoked.", "4 June 2021")})
REVOKED = {
    "Cleaning_Agreement.txt": "CLEANING AGREEMENT\nDated 2 March 2020\n\n2.1 The Contractor makes three visits per week.",
    "Amendment_1.txt": "AMENDMENT 1 TO THE CLEANING AGREEMENT\nDated 1 June 2021\n\nClause 2.1 is amended so that there are two visits per week.",
    "Amendment_2.txt": "AMENDMENT 2 TO THE CLEANING AGREEMENT\nDated 1 October 2022\n\nAmendment 1 is revoked in full.",
}
CONDITIONAL = dict(BASE, **{
    "Order_No_2.txt": "ORDER NO. 2 to the Master Terms. Signed 7 November 2022. Effective 45 days after the date of the Consent Notice (A2).\n\n1. Section 4.1 is revised so that the operative figure is USD 5600.",
    "Consent_Notice_A2.txt": "CONSENT NOTICE (A2) relating to the Master Terms.\n\nWe give notice that the condition described in Order No. 2 was satisfied on 29 November 2022."})
CASES = [("licence", LICENCE, Q_SUPPORT, "8.1 Support Term"), ("dated", DATED, Q_CAP, "4.1 Liability Cap"),
         ("instrument", REVOKED, "How many cleaning visits per week does the cleaning agreement require?", "2.1 The Contractor"), ("conditional", CONDITIONAL, Q_CAP, "4.1 Liability Cap")]


def completion(ids):
    return json.dumps({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps({"lines": ids})}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})


def real(w, docs, question, needle):
    reply, c = ask_with(w, docs, question, containing(needle))
    assert reply.get("dependency_added") and reply["model_selected"], (reply.get("dependency_withheld"), reply["text"])
    return reply, c.completions[-1][2], completion(reply["model_selection"]["lines"]), RR.inputs_record(question, {k: v.encode() for k, v in docs.items()})


def verdict(gate, reply, body, resp, inputs):
    return gate.apply_recompute(gate.derive_case(reply, [body], [resp]), reply, inputs, [body])


@BOTH
@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_the_products_own_replies_are_verified_by_the_text_check_and_by_the_recomputation(w, gate, case):
    _n, docs, q, needle = case
    reply, body, resp, inputs = real(w, docs, q, needle)
    got = verdict(gate, reply, body, resp, inputs)
    assert got["choice_problems"] == [] and got["choice_verified"] is True


def tampered(gate, reply, body, resp, inputs, change, recompute=True):
    r = copy.deepcopy(reply)
    change(r)
    return verdict(gate, r, body, resp, inputs) if recompute else gate.derive_case(r, [body], [resp])


def edges(r):
    return [e for a in r["dependency_added"] for e in a["edges"]]


def set_all(key, value, rule=None):
    def change(r):
        for e in edges(r):
            if rule is None or e["rule"] == rule:
                e[key] = value
    return change


@BOTH
@pytest.mark.parametrize("name,change", [
    ("not listed as added", lambda r: r.pop("dependency_added")),
    ("anchor not in the amending line", set_all("anchor_amender", "Section 99.9")),
    ("anchor not in the other line", set_all("anchor_target", "zzz zzz")),
    ("an extra quotation nobody linked", lambda r: r["citations"].append({"n": 40, "passage": "1. Gadgets cost EUR 12 each.", "lines": ["4.1"]})),
    ("linked only to other added lines", lambda r: [a.__setitem__("edges", [e for e in a["edges"] if e["target"] != r["model_selection"]["lines"][0] and e["amender"] != r["model_selection"]["lines"][0]]) for a in r["dependency_added"]]),
])
def test_NEGATIVE_controls_of_the_text_check_alone(w, gate, name, change):
    reply, body, resp, inputs = real(w, LICENCE, Q_SUPPORT, "8.1 Support Term")
    got = tampered(gate, reply, body, resp, inputs, change, recompute=False)
    assert got["choice_verified"] is False, name


@BOTH
def test_NEGATIVE_a_date_edge_without_the_heading_that_carries_the_date_or_with_another_date(w, gate):
    reply, body, resp, inputs = real(w, DATED, Q_CAP, "4.1 Liability Cap")
    assert {e["rule"] for e in edges(reply)} >= {"date", "date_heading", "locator"}
    got = tampered(gate, reply, body, resp, inputs, lambda r: [a.__setitem__("edges", [e for e in a["edges"] if e["rule"] != "date_heading"]) for a in r["dependency_added"]], recompute=False)
    assert got["choice_verified"] is False
    got = tampered(gate, reply, body, resp, inputs, set_all("anchor_amender", "instrument signed on March 10, 2021", "date_heading"), recompute=False)
    assert got["choice_verified"] is False


@BOTH
def test_NEGATIVE_a_supporting_line_claimed_from_a_file_that_is_not_what_the_rule_says(w, gate):
    reply, body, resp, inputs = real(w, CONDITIONAL, Q_CAP, "4.1 Liability Cap")
    assert {e["rule"] for e in edges(reply)} >= {"effect", "condition", "locator"}
    got = gate.derive_case(reply, [body.replace("Consent_Notice_A2.txt", "Order_No_2.txt")], [resp])      # a "condition" line in the amender's own file is not another instrument
    assert got["choice_verified"] is False
    got = tampered(gate, reply, body, resp, inputs, set_all("rule", "effect", "condition"), recompute=False)            # an "effect" line in another file
    assert got["choice_verified"] is False


@BOTH
def test_NEGATIVE_an_edge_the_runtime_does_not_make_is_refused_by_the_recomputation_even_when_its_words_hold(w, gate):
    """Uniqueness cannot be seen in the offer: here the saved documents hold a SECOND line the same words would fit, so the logic makes no edge there; the report cannot make one."""
    reply, body, resp, inputs = real(w, LICENCE, Q_SUPPORT, "8.1 Support Term")
    other = RR.inputs_record(Q_SUPPORT, {k: v.encode() for k, v in dict(LICENCE, **{"older/Licence_Agreement.txt": "LICENCE AGREEMENT made on 2 May 2021.\n\n8.1 Support Term. Support from installation by Fernhill is 6 months."}).items()})
    assert gate.derive_case(reply, [body], [resp])["choice_verified"] is True                         # the words of the offer alone would accept it
    got = verdict(gate, reply, body, resp, other)
    assert got["choice_verified"] is False and any("recomputed" in p or "does not make" in p for p in got["choice_problems"])
    got = verdict(gate, reply, body, resp, None)
    assert got["choice_verified"] is False and "not saved" in got["choice_problems"][-1]


def test_the_two_copies_agree(w):
    for _n, docs, q, needle in CASES[:2]:
        reply, body, resp, inputs = real(w, docs, q, needle)
        assert verdict(FG, reply, body, resp, inputs) == verdict(GR, reply, body, resp, inputs)
        r = copy.deepcopy(reply)
        set_all("anchor_target", "zzz")(r)
        assert verdict(FG, r, body, resp, inputs) == verdict(GR, r, body, resp, inputs)


# ── cases the runtime withheld before asking a model ───────────────────────────────────────────────────────────────────────────────────────
CONFLICT = dict(BASE, **{"Rider_X.txt": rider("RIDER X", "Section 4.1 is revised so that the operative figure is USD 1500."), "Rider_Y.txt": rider("RIDER Y", "Section 4.1 is revised so that the operative figure is USD 1700.")})


def test_a_quotation_that_leaves_out_a_connected_line_is_refused(w):
    reply, body, resp, inputs = real(w, LICENCE, Q_SUPPORT, "8.1 Support Term")
    d = RR.decide(inputs)
    assert RR.completeness_problem(reply, d) == ""
    short = dict(reply, citations=[c for c in reply["citations"] if c.get("selected_by") != "runtime"])
    assert "is not quoted" in RR.completeness_problem(short, d)


def withheld_case(w, docs=CONFLICT, question=Q_CAP):
    reply, c = ask_with(w, docs, question, containing("4.1"))
    assert c.completions == []
    return reply, RR.inputs_record(question, {k: v.encode() for k, v in docs.items()})


def test_a_withheld_case_is_shown_to_be_one_by_recomputing_it_and_by_nothing_less(w):
    reply, inputs = withheld_case(w)
    reason = reply["dependency_withheld"]["reason"]
    assert reason == "dependency_conflict" and RR.withheld_problem(reply, reason, inputs) == ""
    assert "recomputed" in RR.withheld_problem(reply, reason, RR.inputs_record(Q_CAP, {k: v.encode() for k, v in BASE.items()}))        # documents on which nothing is withheld
    assert RR.withheld_problem(reply, "dependency_unresolved", inputs)                                                                  # another reason than the reply gives
    assert RR.withheld_problem(reply, reason, None) == "the case's inputs were not saved"
    assert RR.withheld_problem({**reply, "citations": [{"n": 1, "passage": "p"}]}, reason, inputs)
    assert RR.withheld_problem({**reply, "text": "From your documents: words"}, reason, inputs)
    assert RR.withheld_problem({k: v for k, v in reply.items() if k != "dependency_withheld"}, reason, inputs)


def test_a_withheld_reply_is_its_own_outcome_never_a_fallback_or_a_choice(w):
    reply, _inputs = withheld_case(w)
    got = FG.judge({"id": "x", "domain": "legal", "question": Q_CAP, "expect": {"kind": "answer"}}, reply, "model")
    assert got["outcome"] == "withheld_by_runtime" and got["violations"] == []
    assert FG.judge({"id": "x", "domain": "legal", "question": Q_CAP, "expect": {"kind": "answer"}}, {**reply, "citations": [{"n": 1, "passage": "p", "locator": "f:1"}]}, "model")["violations"]


def test_the_recomputation_uses_the_same_reasons_constants_and_folder_rules_as_the_product():
    from agentic_os import sources, sources_rag
    from agentic_os.knowledge import closure_decision, recompute, search
    assert RR.REASONS == closure_decision.REASONS
    assert recompute.MAX_PASSAGES == search.MAX_PASSAGES and recompute.PASSAGE_MAX == sources_rag.PASSAGE_MAX and recompute.MAX_QUERY_CHARS == search.MAX_QUERY_CHARS
    taken = {e for e, t in sources._EXT_TYPE.items() if t in sources._DEFAULT_CONTENT_TYPES}
    assert set(recompute.EXTENSIONS) == taken and recompute.UNREAD_DOCUMENT_EXTS == sources._UNREAD_DOCUMENT_EXTS


def test_the_recomputation_loads_without_the_application_package():
    import subprocess
    code = ("import sys, importlib.util; spec = importlib.util.spec_from_file_location('rr', sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
            "d = m.decide(m.inputs_record('unit price', {'a.txt': b'unit price is 4 per unit price list'})); assert d.status == 'ok'; "
            "assert not [x for x in sys.modules if x.split('.')[0] in ('agentic_os', 'yaml', 'fastapi')]")
    r = subprocess.run([sys.executable, "-I", "-c", code, str(ACC / "runtime_recompute.py")], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr


# ── the retention check's accounting of a run with a withheld case ───────────────────────────────────────────────────────────────────────────
def retention(tmp_path, w, change=None):
    """The smallest passing evidence tree (test_gate_retention's own), with one case of the pack3 real-model run turned into a case the runtime withheld."""
    from tests import test_gate_retention as t
    reply, inputs = withheld_case(w)
    reason = reply["dependency_withheld"]["reason"]
    ev, manual = t.make_evidence(tmp_path)
    gate = t.gate("realmodel-pack3", "manual_gates")
    folder = manual / gate["dir"]
    doc = t.passing_doc(gate, gate["variant"])
    doc, calls, replies = t.realmodel_parts(gate, doc)
    last = doc["detail"]["model"][-1]
    calls = calls[:-1]
    replies[last["id"]] = reply
    last.update(outcome="withheld_by_runtime", runtime_withheld=reason, runtime_inputs=inputs, model_calls=0, call_ids=[], chooser=[], choice_verified=None, model_text_in_reply=[], withheld_reason=reason,
                reply_digest=t.gr.reply_digest(reply), passages=0)
    n = len(doc["detail"]["model"])
    s = doc["summary"]
    s.update(model_calls=n - 1, model_answered=n - 1, model_calls_record=s["model_calls_record"][:-1], finish={"stop": n - 1}, model_choices_applied=n - 2, model_cases_withheld_by_runtime=1,
             model_coverage={"expected": n, "attempted": n - 1, "completed": n, "choice_applied": n - 2, "fallback_by_product": 1, "unanswered": 0, "withheld_by_runtime": 1, "skipped": 0, "failed_rows": 0})
    if change:
        change(doc, replies)
    t.write_replay_folder(folder, gate, doc, calls, replies)
    doc["summary"]["replay"].update(cases_saved=n, reproduced_cases=n)          # the helper assumes one call a case: here one case made none
    t.write(folder / "functional-gate.json", doc)
    t.RECORDS[str(manual)] = t.post_sign_record_of(manual)
    report = t.run(ev, manual, "qualification")
    return [f for f in report["blocking"] if f["gate"] == "realmodel-pack3"]


def rows(found):
    return sorted({f["check"] for f in found})


def test_a_run_with_a_withheld_case_accounts_for_every_case_and_the_declared_call_floors_are_not_lowered(tmp_path, w):
    found = retention(tmp_path, w)
    # the ONLY rows left are the declared floors that count calls (one case made none): they are reported, never lowered, and nothing else fails
    assert found and all("summary.model_calls" in f["check"] or "summary.model_answered" in f["check"] for f in found), found


def last(doc):
    return doc["detail"]["model"][-1]


@pytest.mark.parametrize("name,change,row", [
    ("the saved documents withhold nothing", lambda d, r: last(d)["runtime_inputs"].update(files=RR.inputs_record("q", {k: v.encode() for k, v in BASE.items()})["files"]), "summary.model_cases_withheld_by_runtime"),
    ("the inputs were not saved", lambda d, r: last(d).pop("runtime_inputs"), "summary.model_cases_withheld_by_runtime"),
    ("a withheld case counted as an applied choice", lambda d, r: d["summary"].update(model_choices_applied=len(d["detail"]["model"]) - 1), "summary.model_choices_applied"),
    ("a withheld case counted as attempted", lambda d, r: d["summary"]["model_coverage"].update(attempted=len(d["detail"]["model"]), withheld_by_runtime=0), "summary.model_coverage"),
    ("a withheld case counted as a fallback", lambda d, r: d["summary"]["model_coverage"].update(fallback_by_product=2), "summary.model_coverage"),
    ("the count of withheld cases misreported", lambda d, r: d["summary"].update(model_cases_withheld_by_runtime=0), "summary.model_cases_withheld_by_runtime"),
])
def test_NEGATIVE_retention_controls_for_withheld_cases(tmp_path, w, name, change, row):
    found = retention(tmp_path, w, change)
    assert any(row in f["check"] for f in found), (name, rows(found))
