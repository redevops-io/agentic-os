"""agentic-os runner of the shared fact-resolution conformance pack (runtime-contracts golden/conformance, vendored in
``tests/fact_conformance``).

Every agentic-os surface that can show a contract figure renders the same pack answers, and each must show a figure as current
for exactly the facts the pack marks presentable, with exactly that figure:

* ``sidekick``, ``closest_passages``, ``knowledge_search`` (connected agents): ``facts_render.render`` records;
* ``records`` and ``exports``: ``facts_render.fact_record`` per fact (what the records API and exports carry);
* the confirmation endpoint's stale check: :func:`stale_submissions` yields, per pack answer, a submission bound to the current
  resolution version and one bound to an older one. The endpoint must refuse the older one.

API (P3a wires the envelope entry point and the endpoint):

* ``SURFACES``: surface name -> ``show(response, options) -> view`` (the runner's view form).
* ``run_surface(name, **kw) -> runner.Report``: the whole pack through one surface.
* ``stale_submissions() -> list[dict]``: ``{"case", "response", "fact_ref", "current", "stale"}``.

Entry point: ``agentic_os.knowledge.facts.from_response(response, verifier_version=...)`` when it exists (P3a: the envelope,
decisions included), returning a ``Resolution``. Until then the runner falls back to the ``ResolvedContext`` path agentic-os
uses today, which ignores the decisions; the pack shows where that differs.
"""
from __future__ import annotations

import importlib.util
from typing import Any, Callable, Dict, List

from tests.fact_conformance import runner


def has_decisions() -> bool:
    return importlib.util.find_spec("runtime_contracts.graph.decision") is not None


def _resolution(response: Any, options: Dict[str, Any]):
    """The Resolution agentic-os renders for an envelope, or None (everything withheld)."""
    from agentic_os.knowledge import facts
    entry = getattr(facts, "from_response", None)
    try:
        if entry is not None:
            from tests.fact_conformance.check import _options
            return entry(response, **_options({"options": options}))   # the approvals-check token becomes a callable
        from runtime_contracts.graph.resolved import ResolvedContext
        ctx = ResolvedContext.from_dict(response["context"])
        facts.validate_context(ctx)
        return facts.Resolution(ctx, {}, {})
    except Exception:  # noqa: BLE001 - agentic-os fails closed: nothing shown
        return None


def _value_of(rec: Dict[str, Any]) -> Any:
    return rec.get("value")


def _render_view(response: Any, options: Dict[str, Any]) -> Dict[str, Any]:
    """What render() presents: its fact records (Sidekick, closest passages, connected agents, records and exports all show these).
    A case that names an approvals check (``confirmation_verifier``) stands in for the approvals layer; Context Runtime's source
    verifier is stood in for the same way (the pack's wire cases carry synthetic document hashes, so no stored text re-grounds
    them here; the source cases exercise the real verifier in context-runtime)."""
    from agentic_os.knowledge import facts_render
    stand_in = "confirmation_verifier" in options and getattr(facts_render, "SOURCE_VERIFIER", None) is None
    if stand_in:
        facts_render.SOURCE_VERIFIER = lambda ev: True
    try:
        res = _resolution(response, options)
        if res is None:
            return {"current": {}}
        out = facts_render.render(res, [], None, {}, "")
    finally:
        if stand_in:
            facts_render.SOURCE_VERIFIER = None
    current = {r["slot_ref"]: _value_of(r) for r in out.facts
               if r.get("may_present_value_as_current") and r.get("value") not in (None, "")}
    withheld = {r["slot_ref"]: [x for x in (r.get("withheld_reason"), r.get("status")) if x] for r in out.facts
                if r["slot_ref"] not in current}
    return {"current": current, "withheld": withheld}


#: Cases where agentic-os is deliberately stricter than the shared rule (accepted by the coordinator, 2026-12-07): it refuses
#: any unbound entry, so a harmless unbound duplicate withholds the figure. Safe over-withholds, not failures.
KNOWN_OVER_WITHHOLDS = frozenset({"cite.unbound_duplicate_harmless", "cite.unbound_duplicate_old_version"})

SURFACES: Dict[str, Callable[[Any, Dict[str, Any]], Dict[str, Any]]] = {
    "sidekick": _render_view,              # Sidekick with a model renders through the same render() (the model chooses lines only)
    "closest_passages": _render_view,
    "knowledge_search": _render_view,      # connected agents
    "records": _render_view,               # render()'s fact records are the records and the export rows
    "exports": _render_view,
}


def run_surface(name: str, **kw: Any) -> runner.Report:
    """The pack through one surface; a known over-withhold (KNOWN_OVER_WITHHOLDS) that only withholds is not counted."""
    report = runner.run(SURFACES[name], **kw)
    for cid in KNOWN_OVER_WITHHOLDS:
        if cid in report.results and all("presentable but not shown" in p for p in report.results[cid]):
            report.results[cid] = []
    return report


def stale_submissions() -> List[Dict[str, Any]]:
    """For every pack answer with a decision whose figure a person could act on: the current resolution version and an older
    one (one hex digit changed). The confirmation endpoint accepts a decision only on the current one."""
    out = []
    for case in runner.cases(runner.load(runner.FIXTURES), categories=("positive",)):
        for d in case.response.get("decisions", []):
            rv = d.get("resolution_version", "")
            if len(rv) == 64:
                stale = ("0" if rv[0] != "0" else "1") + rv[1:]
                out.append({"case": case.id, "response": case.response, "fact_ref": d["fact_ref"], "current": rv,
                            "stale": stale})
    return out


__all__ = ["KNOWN_OVER_WITHHOLDS", "SURFACES", "has_decisions", "run_surface", "stale_submissions"]
