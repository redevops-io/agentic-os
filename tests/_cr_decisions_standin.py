"""A TEST stand-in for Context Runtime #117: the response envelope (``aos.resolution-response/v1``) built from Context Runtime 0.6.0's
resolved context with runtime-contracts #55's own producer functions (``decision.decide``, ``validate_resolved.response``).

It exists only so the consumer tests exercise the decision path on real Context Runtime facts before #117 is released. Production has no
such producer (``decision_adapter.PRODUCER`` is None) and withholds every answer. Each fact gets an analysis that lists every document of
its evidence; ``reasons_for`` lets a test make one incomplete.
"""
from __future__ import annotations

import dataclasses
from typing import Any, Callable, Dict, Optional

from runtime_contracts.graph import decision as D
from runtime_contracts.graph import resolved as RV
from runtime_contracts.graph import validate_resolved as V
from runtime_contracts.graph.analysis import DocumentAnalysis, FactAnalysis

VERIFIER = "context-runtime qa.qg.qa"   # Context Runtime 0.6.0, spelled digit-free (agentic_os.knowledge.facts.verifier_version)
AT = "2099-01-01T00:00:00Z"                                 # the analysis time: after any confirmation a test makes


def producer(reasons_for: Optional[Callable[[Any], tuple]] = None, mutate: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
             verifier: str = VERIFIER):
    def make(ctx: Any) -> Dict[str, Any]:
        facts, docs = [], {}
        for f in ctx.facts:
            ds = {}
            for e in f.evidence:
                ds[(e.source_id, e.source_version)] = DocumentAnalysis(e.source_id, e.source_version)
            reasons = tuple(reasons_for(f)) if reasons_for else ()
            if not reasons and f.status.value == "incomplete":
                reasons = ("not_processed",)                    # Context Runtime read a document of the family in part
            if reasons:
                first = sorted(ds)[0]
                ds[first] = DocumentAnalysis(first[0], first[1], reasons=reasons)
            a = FactAnalysis(tuple(ds.values()), (), verifier, AT)
            for k, v in ds.items():
                docs.setdefault(k, DocumentAnalysis(k[0], k[1]))
            facts.append(dataclasses.replace(f, analysis=a))
        for p in ctx.passages:                                  # the context's analysis covers every document it cites
            docs.setdefault((p.source_id, p.source_version), DocumentAnalysis(p.source_id, p.source_version))
        ctx2 = dataclasses.replace(ctx, facts=tuple(facts), analysis=tuple(docs.values()))
        decisions = []
        for f in ctx2.facts:
            sources = sorted({e.source_version for e in f.evidence} | {x.source_version for x in f.analysis.documents})
            inputs = D.ResolutionInputs(tuple(sources), VERIFIER, VERIFIER, verifier,
                                        tuple(sorted({e.confirmation.binding for e in f.evidence if e.confirmation is not None})))
            decisions.append(D.decide(f, inputs))
        env = V.response(ctx2, decisions)
        return mutate(env) if mutate else env
    return make
