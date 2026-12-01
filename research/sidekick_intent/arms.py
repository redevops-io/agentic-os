"""The arms under comparison, behind one call: ``arm.decide(text) -> Decision``."""
from __future__ import annotations

from research.sidekick_intent.decision import Decision


class LexicalArm:
    """The current router, called as the product calls it (``answer_stack_question``)."""
    name = "A lexical (current)"

    def decide(self, text: str) -> Decision:
        from agentic_os.stack_knowledge import answer_stack_question
        e = answer_stack_question(text)
        return Decision(e.id, 1.0, "answered", via="legacy") if e is not None else Decision(None, 0.0, "no_intent", via="legacy")


class IntentArm:
    """B: the deterministic intent+slot classifier."""
    name = "B intent+slot"

    def __init__(self, strict_spelling: bool = False, name: str = ""):
        from research.sidekick_intent.classifier import IntentClassifier
        self.clf = IntentClassifier(strict_spelling=strict_spelling)
        self.name = name or self.name

    def decide(self, text: str) -> Decision:
        return self.clf.decide(text)


class VetoArm:
    """D: the current lexical router, with the model asked to confirm its answer (the model can only take an answer back)."""

    def __init__(self, client):
        self.lex, self.client = LexicalArm(), client
        self.name = "D lexical + model veto"
        from agentic_os import stack_knowledge as sk
        self.by_id = {e.id: e for e in sk.STACK_KNOWLEDGE}
        self.called, self.lat_ms, self.cache = 0, [], {}

    def decide(self, text: str) -> Decision:
        from research.sidekick_intent import arbiter
        d = self.lex.decide(text)
        if not d.answered:
            return d
        if text in self.cache:
            return self.cache[text]
        e = self.by_id[d.entry_id]
        self.called += 1
        reply, info = self.client.complete(arbiter.SYSTEM, f"MENU:\n- {e.id}: {e.question}\n\nQUESTION: <q>{text[:600]}</q>")
        self.lat_ms.append(info.get("ms", 0))
        got = arbiter.parse(reply, {e.id}) if reply else None
        out = d if (got and got[0] == e.id and got[1]) else Decision(None, 0.0, "model_declined", via="legacy")
        if not reply:
            out = d          # the model is unavailable: the current behaviour
        self.cache[text] = out
        return out
