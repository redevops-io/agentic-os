"""agentic-os runner of the shared fact-resolution conformance pack (runtime-contracts golden/conformance, vendored in
``tests/fact_conformance``).

Every agentic-os surface that can show a contract figure renders the same pack answers through the ONE entry point,
``agentic_os.knowledge.facts.from_response(response, verifier_version=...)``, and each must show a figure as current for exactly
the facts the pack marks presentable, with exactly that figure:

* ``sidekick``, ``closest_passages``, ``knowledge_search`` (connected agents): ``facts_render.render`` records;
* ``records`` and ``exports``: the same records (what the records API and exports carry), taken from the rendered reply.

The confirmation backend (owner directive: confirmations are issued and signed by agentic-os's approvals layer) is a fixture here:
:func:`confirmation_backend` signs, with a test key, exactly the confirmations the pack's VALID base responses carry, as if a person had
confirmed them in this app. A mutated response whose confirmation was forged, re-bound over altered evidence or replayed onto other
documents carries a binding that was never signed here, or one that does not recompute from its evidence, and must be withheld.
Context Runtime's source verifier (P5) is stood in by :func:`source_verifier`: it attests only evidence identical to the base
responses' evidence.

API:

* ``SURFACES``: surface name -> ``show(response, options) -> view`` (the runner's view form).
* ``run_surface(name, **kw) -> runner.Report``: the whole pack through one surface.
* ``stale_submissions() -> list[dict]``: ``{"case", "response", "fact_ref", "current", "stale"}``.
"""
from __future__ import annotations

import importlib.util
import tempfile
import uuid
from typing import Any, Callable, Dict, List

from tests.fact_conformance import runner


def has_decisions() -> bool:
    return importlib.util.find_spec("runtime_contracts.graph.decision") is not None


def _base_evidence() -> Dict[str, Any]:
    out = {}
    for base in runner.load(runner.FIXTURES)["bases"].values():
        for f in (base.get("context") or {}).get("facts") or []:
            for e in f.get("evidence") or []:
                out[e["ref"]] = e
    return out


def source_verifier(ev: Any) -> bool:
    """Stand-in for Context Runtime's source verifier: the evidence is exactly one the valid base responses carry."""
    want = _BASE_EVIDENCE.get(ev.ref) if _BASE_EVIDENCE is not None else None
    if want is None:
        return False
    return (want.get("source_version") == ev.source_version and want.get("content_hash") == ev.content_hash
            and (want.get("span") or {}).get("quote_hash") == ev.span.quote_hash and (want.get("span") or {}).get("locator") == ev.span.locator)


_BASE_EVIDENCE = None
_BACKEND = None
_PACK_REFS: Dict[str, Dict[str, Any]] = {}


def confirmation_backend():
    """The app's own backend with a test signing key, holding a signed record for every confirmation of the valid base responses."""
    global _BACKEND
    if _BACKEND is not None:
        return _BACKEND
    from agentic_os.evidence_query.audit import MemoryAuditSink, new_receipt
    from agentic_os.knowledge.confirmations import LocalConfirmationBackend
    b = LocalConfirmationBackend(tempfile.mkdtemp(prefix="fact-conformance-") + "/fact-decisions.jsonl", audit=MemoryAuditSink())
    b._secret = lambda: b"fact-conformance-test-approval-key"
    b.authorised = lambda person, tenant, family, at: True      # the pack's persons stand for people allowed to decide here
    b.approval_record = lambda approval_ref: _PACK_REFS.get(approval_ref)
    for base in runner.load(runner.FIXTURES)["bases"].values():
        decisions = {d.get("fact_ref"): d for d in base.get("decisions") or []}
        for f in (base.get("context") or {}).get("facts") or []:
            ref = f"{f['slot']['family']}#slot:{f['slot']['key']}"
            d = decisions.get(ref) or {}
            inputs = d.get("inputs") or {}
            for e in f.get("evidence") or []:
                conf = e.get("confirmation")
                if not conf:
                    continue
                receipt = new_receipt("knowledge.fact_decision", conf["person"], "local", action="confirm", binding=conf["binding"])
                b.audit.append(receipt)
                # the pack's approval reference stands for the one this app issued for that receipt
                _PACK_REFS[conf.get("approval_ref") or receipt["receipt_id"]] = receipt
                rec = {"schema": "agentic-os.fact-decision-record/v1", "id": "fc-" + uuid.uuid4().hex, "slot_ref": ref, "fact_ref": ref,
                       "candidate_ref": e["ref"], "decision": "confirm", "person": conf["person"], "at": conf["at"],
                       "binding": conf["binding"], "documents": sorted(conf.get("documents") or inputs.get("documents") or []),
                       "verifier_version": conf.get("verifier_version") or inputs.get("verifier_version"), "resolution_version": d.get("resolution_version"),
                       "tenant": b.tenant, "family": ref.split("#", 1)[0], "approval_ref": conf.get("approval_ref") or receipt["receipt_id"]}
                rec["approval_token"] = b._sign(rec)
                b._sink().append(rec)
    _BACKEND = b
    return b


def _resolution(response: Any, options: Dict[str, Any]):
    """The Resolution agentic-os renders for an envelope: facts.from_response, the one entry point (fails closed: None)."""
    global _BASE_EVIDENCE
    from agentic_os.knowledge import facts, facts_render
    if _BASE_EVIDENCE is None:
        _BASE_EVIDENCE = _base_evidence()
    facts_render.CONFIRMATIONS = confirmation_backend()
    facts_render.SOURCE_VERIFIER = source_verifier
    try:
        return facts.from_response(response, **options)
    except Exception:  # noqa: BLE001 - agentic-os fails closed: nothing shown
        return None


def _render(response: Any, options: Dict[str, Any]):
    from agentic_os.knowledge import facts_render
    res = _resolution(response, options)
    return None if res is None else facts_render.render(res, [], None, {}, "")


def _render_view(response: Any, options: Dict[str, Any]) -> Dict[str, Any]:
    out = _render(response, options)
    if out is None:
        return {"current": {}}
    current = {r["slot_ref"]: r.get("value_wire") or r.get("value") for r in out.facts
               if r.get("may_present_value_as_current") and r.get("value") not in (None, "")}
    withheld = {r["slot_ref"]: list(r.get("reasons") or []) for r in out.facts if r["slot_ref"] not in current}
    return {"current": current, "withheld": withheld}


def _record_view(response: Any, options: Dict[str, Any]) -> Dict[str, Any]:
    """What the records API and exports carry: the reply's fact records (``contract_facts.facts``), unchanged."""
    out = _render(response, options)
    if out is None:
        return {"current": {}}
    summary = out.summary()
    current = {r["fact_ref"]: r.get("value_wire") or r.get("value") for r in summary["facts"]
               if r.get("may_present_value_as_current") and r.get("value") not in (None, "")}
    return {"current": current}


SURFACES: Dict[str, Callable[[Any, Dict[str, Any]], Dict[str, Any]]] = {
    "sidekick": _render_view,              # Sidekick with a model renders through the same render() (the model chooses lines only)
    "closest_passages": _render_view,
    "knowledge_search": _render_view,      # connected agents
    "records": _record_view,
    "exports": _record_view,
}


def run_surface(name: str, **kw: Any) -> runner.Report:
    return runner.run(SURFACES[name], **kw)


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
                            "stale": stale, "options": case.options})
    return out


__all__ = ["SURFACES", "confirmation_backend", "has_decisions", "run_surface", "source_verifier", "stale_submissions"]
