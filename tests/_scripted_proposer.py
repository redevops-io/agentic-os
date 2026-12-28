"""A scripted local-model proposer for tests: Context Runtime's own ``LocalModelProposer`` over a fake chat endpoint that answers
each sentence with the readings a test gives (the pattern of Context Runtime's own confirmation tests). It makes Context Runtime
produce real, confirmable model proposals: ``verified_model`` candidates and their cards (``context_runtime.contracts.confirm``)."""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List


class Scripted:
    """A fake chat endpoint: ``answer(sentence, terms)`` gives the readings of one sentence (a list of dicts)."""

    def __init__(self, answer: Callable[[str, Dict[str, str]], List[Dict[str, Any]]]) -> None:
        self.answer = answer
        self.requests: List[Any] = []

    def __call__(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.requests.append(payload)
        data = json.loads(re.search(r"<data>\n(.*)\n</data>", payload["messages"][1]["content"], re.S).group(1))
        terms = {t["name"].casefold(): t["id"] for t in data["TERMS"]}
        readings = []
        for s in data["SENTENCES"]:
            for r in self.answer(s["text"], terms):
                readings.append({"sentence": s["id"], "term": "none", "operation": "none", "value": "", "direction": "",
                                 "effective_date": "", "confidence": "high", **r})
        return {"choices": [{"message": {"content": json.dumps({"readings": readings})}, "finish_reason": "stop"}],
                "model": "scripted", "system_fingerprint": "test"}


def set_value(term: str, value: str) -> Callable[[str, Dict[str, str]], List[Dict[str, Any]]]:
    """Readings that set ``term`` to ``value`` in every sentence that states the value."""
    def answer(sentence: str, terms: Dict[str, str]) -> List[Dict[str, Any]]:
        if value in sentence and term in terms:
            return [{"term": terms[term], "operation": "set", "value": value, "confidence": "high"}]
        return [{}]
    return answer


def proposer(answer: Callable[[str, Dict[str, str]], List[Dict[str, Any]]], **kw: Any) -> Any:
    from context_runtime.contracts.relations import LocalModelProposer
    import inspect
    kw.setdefault("artifact_digest", "test-artifact")
    if "test_transport" in inspect.signature(LocalModelProposer).parameters:
        kw.setdefault("test_transport", True)          # Context Runtime refuses an unidentified endpoint unless a test says so
    return LocalModelProposer(Scripted(answer), "scripted", model_root="scripted-model", **kw)
