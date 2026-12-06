"""Sidekick reads the short ways of asking what waits for the person as a request for the waiting list (0.8.0rc2 qualification D-G3).

"What is waiting for my approval?" worked; "what's waiting?", "what's pending?" and "What is pending my approval?" got the fallback. These are
the reviewer's phrasings and their near relatives, plus questions that mention waiting or pending but are about something else."""
from __future__ import annotations

import pytest

from agentic_os.projects_api import _is_priorities_query


def ask(text: str) -> bool:
    return _is_priorities_query(text.lower())          # the reply lower-cases the message before it classifies it


@pytest.mark.parametrize("question", [
    "what's waiting?", "what's pending?", "What is pending my approval?", "what is waiting?", "What’s waiting?", "whats pending",
    "anything waiting for me?", "Anything pending?", "anything waiting?", "Is anything waiting for my approval?", "is anything pending?",
    "is there anything waiting for me?", "what's still pending?", "what is waiting for my decision?", "what needs my decision?",
    "What is waiting for my approval?", "what's waiting for me?", "what's pending approval?", "anything awaiting my approval?",
    "ok, what's waiting?", "what is pending for review today?", "anything waiting on me?",
])
def test_the_reviewers_phrasings_ask_for_the_waiting_list(question):
    assert ask(question), question


@pytest.mark.parametrize("question", [
    "what is a pending approval?", "what is the waiting list?", "how does the pending list work?", "explain pending approvals",
    "why is the Field survey application pending?", "what is waiting in the onboarding doc?", "anything pending on the Field survey ticket?",
    "how long has it been pending?", "what's the waiting period for a refund?", "is the invoice pending?", "pending", "waiting",
    "what is the roadmap for pending approvals?", "what's waiting at the airport?",
])
def test_other_questions_that_mention_waiting_are_not_the_list(question):
    assert not ask(question), question
