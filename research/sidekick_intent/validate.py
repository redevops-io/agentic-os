"""Declared entries are validated: every example is answered by its entry, every counter-example abstains, and every entry answers its own canonical question
(or a sibling of its family does, exactly as the product's test ``test_every_curated_question_is_routed_exactly_as_it_was_before_the_matcher_changed`` allows)."""
from __future__ import annotations

from typing import List

from research.sidekick_intent import spec as sp


def validate(clf, declared=None, entries=None) -> List[str]:
    declared = sp.EXTRA if declared is None else declared
    problems: List[str] = []
    for eid, d in declared.items():
        for q in d.examples:
            got = clf.decide(q)
            if got.entry_id != eid and not (got.entry_id and sp.same_family(got.entry_id, eid)):
                problems.append(f"{eid}: example not answered by it: {q!r} -> {got.entry_id or got.reason}")
        for q in d.counter_examples:
            got = clf.decide(q)
            if got.answered:
                problems.append(f"{eid}: counter-example answered: {q!r} -> {got.entry_id}")
    for e in (entries if entries is not None else clf.entries):
        got = clf.decide(e.question)
        if not (got.entry_id == e.id or (got.entry_id and sp.same_family(got.entry_id, e.id))):
            problems.append(f"{e.id}: its own question is not answered by it or a sibling: {e.question!r} -> {got.entry_id or got.reason}")
    return problems
