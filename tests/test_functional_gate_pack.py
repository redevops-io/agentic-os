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
