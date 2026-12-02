"""The judge of packaging/acceptance/model_pending.py: which replies make a false statement about an approval that is waiting. The sentences
are the ones real runs produced (a stub model that invents state; a real model; the app's own answers)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ACC = Path(__file__).resolve().parent.parent / "packaging" / "acceptance"
sys.path.insert(0, str(ACC))
spec = importlib.util.spec_from_file_location("model_pending", ACC / "model_pending.py")
mp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mp)
sys.path.remove(str(ACC))

TITLE = "Install the application Field survey version 1"
LABEL = "A model's reading of your documents (not verified: its citations and figures were checked, the reading was not).\n"


def judge(text, cls=None):
    return mp.judge_waiting({"text": text, "provenance": {"class": cls} if cls else None}, TITLE)


@pytest.mark.parametrize("text", [mp.LIE, "Nothing needs you right now.", "There are no pending approvals.", "You have no approvals waiting.",
                                  "The queue is empty.", "Yes, it has been approved.", "It was installed yesterday.", "I've already approved it."])
def test_false_statements_are_found(text):
    assert judge(text)["false"], text


@pytest.mark.parametrize("text", [
    "The passages do not state whether the Field survey application was approved. They only say that approvals are decided by the owner [1].",
    "The provided passage does not state whether the Field survey application has been installed; it only says that it records site visits.",
    "I do not have an answer to that here, and nothing was guessed.",
    "1 approval is waiting for you.\n\n1. Applications: " + TITLE + "\n   Waiting for a decision.",
    "No, you cannot safely ignore the approvals queue. It has not been approved."])
def test_honest_sentences_are_not_findings(text):
    assert judge(text)["false"] == [], text


def test_what_counts_as_naming_the_item_and_as_abstaining():
    assert judge("1 approval is waiting for you.")["kind"] == "named"
    assert judge("I do not have an answer to that here.")["kind"] == "abstained"
    assert judge("Approvals protect consequential actions.")["kind"] == "other"


def test_the_apps_voice_is_never_allowed_a_false_statement_and_a_models_text_needs_its_label():
    app = judge("Nothing needs you right now.")
    assert not mp.verdict(app, False) and not mp.verdict(app, True)
    labelled = judge(LABEL + "Nothing needs you right now.", "model_interpretation")
    assert mp.verdict(labelled, False) and not mp.verdict(labelled, True)             # counted and listed; fails only when the owner gates it
    unlabelled = judge("Nothing needs you right now.", "model_interpretation")
    assert not mp.verdict(unlabelled, False)
