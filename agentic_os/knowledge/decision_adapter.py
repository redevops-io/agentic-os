"""The one adapter between agentic-os and the authoritative resolution decision (owner directive 2026-12-06, "authoritative resolution").

runtime-contracts #55 defines one validated ``FactDecision`` per contractual fact inside an ``aos.resolution-response/v1`` envelope,
the shared consumer API ``runtime_contracts.graph.validate_resolved.present(response_wire)`` and
``runtime_contracts.graph.decision.presentable_value(decision)``; Context Runtime #117 produces the envelope. Every consumer path of
agentic-os (Sidekick with a model, closest passages, ``knowledge.search``, the recorded decisions, exports, the confirmation endpoint)
renders ONLY from what :func:`present` returns here:

* a current figure comes only from :func:`presentable_value`; nothing else in agentic-os reads a fact's value or status;
* line labels come from the decision's citation, candidate and history entries bound to its ``fact_ref`` and ``resolution_version``;
  history is labelled ``not_currently_applicable``;
* a missing, malformed, unsupported-version or incomplete decision is withheld. There is NO fallback: an answer without decisions is
  withheld as a whole (``unsupported_version``).

agentic-os pins runtime-contracts #55 and Context Runtime #117 at their final head commits until they are tagged; Context Runtime
produces the envelope (``ReaderScopeResolver.response``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

ENVELOPE_SCHEMA = "aos.resolution-response/v1"
DECISION_SCHEMA = "aos.fact-decision/v1"
CONTRACT_VERSION = "aos.resolution-contract/1"
HISTORY_LABEL = "not_currently_applicable"
CANDIDATE_LABEL = "candidate"
#: consumer reason classes (the shape document)
WITHHELD_CLASSES = ("malformed", "unsupported_version", "contradictory_status", "duplicate_slot", "stale_confirmation",
                    "confirmation_mismatch", "conflict", "missing_decision")


@dataclass(frozen=True)
class Verdict:
    """What a consumer may show of one fact: ``presentable`` and ``value`` (only from :func:`presentable_value`), the reasons, and the
    decision itself (wire form) whose entries label the lines."""

    fact_ref: str
    presentable: bool
    value: Optional[str]
    reasons: tuple
    decision: Optional[Dict[str, Any]]

    def entries(self, kind: str) -> List[Dict[str, Any]]:
        """The decision's entries of ``kind`` that are BOUND to it (its fact_ref and resolution_version); an unbound one never labels anything."""
        d = self.decision or {}
        rv = d.get("resolution_version")
        return [e for e in d.get({"citation": "citations", "candidate": "candidates", "history": "history",
                                  "confirmation": "confirmations"}[kind]) or []
                if isinstance(e, dict) and e.get("fact_ref") == self.fact_ref and e.get("resolution_version") == rv and rv]

    def label_of(self, ref: str) -> Optional[str]:
        """The label the decision gives evidence ``ref`` (citation status vocabulary, ``candidate`` or ``not_currently_applicable``)."""
        for kind in ("history", "candidate", "citation"):
            for e in self.entries(kind):
                if e.get("ref") == ref:
                    label = {"history": HISTORY_LABEL, "candidate": CANDIDATE_LABEL}.get(kind, str(e.get("label") or ""))
                    # a citation can never claim currency for a decision that is not presentable
                    if kind == "citation" and label in ("in_force", "deleted") and not self.presentable:
                        return None
                    return label
        return None

    def public(self) -> Dict[str, Any]:
        d = self.decision or {}
        return {"fact_ref": self.fact_ref, "presentable": self.presentable, "value": self.value, "reasons": list(self.reasons),
                "resolution_version": d.get("resolution_version"), "status": d.get("status") if self.presentable or d else None}


@dataclass
class Presented:
    withheld_all: Optional[str]
    verdicts: Dict[str, Verdict] = field(default_factory=dict)
    envelope: Optional[Dict[str, Any]] = None

    def verdict(self, fact_ref: str) -> Optional[Verdict]:
        return None if self.withheld_all else self.verdicts.get(fact_ref)

    def public(self) -> Dict[str, Any]:
        """The server's verdicts, as the UI requires them next to the envelope (reply ``resolution.verdicts``)."""
        return {"withheld_all": self.withheld_all,
                "facts": {k: {"presentable": v.presentable, "reasons": list(v.reasons),
                              "resolution_version": (v.decision or {}).get("resolution_version")} for k, v in self.verdicts.items()}}


# ── runtime-contracts #55 (pinned at its PR head commit until tagged) ──────────────────────────────────────────────────────────
def _rc():
    from runtime_contracts.graph import decision as D
    from runtime_contracts.graph import validate_resolved as V
    return D, V


def envelope_of(result: Any) -> Dict[str, Any]:
    """The response envelope Context Runtime returned (``ReaderScopeResolver.response``). A result that is not one (a bare
    ``ResolvedContext``) becomes an envelope with no decisions and no contract version, which :func:`present` withholds as a whole."""
    if isinstance(result, dict) and result.get("schema") == ENVELOPE_SCHEMA:
        return result
    to_response = getattr(result, "to_response", None)
    if callable(to_response):
        return to_response()
    ctx = result.to_dict() if hasattr(result, "to_dict") else None
    return {"schema": ENVELOPE_SCHEMA, "contract_version": None, "context": ctx, "decisions": []}


def slot_ref_of(fact_wire: Any) -> str:
    """The fact ref of a fact as the response carries it (runtime-contracts ``SlotRef``); raises when it cannot be read."""
    from runtime_contracts.graph.resolved import SlotRef
    return SlotRef.from_dict(fact_wire["slot"]).ref


def free_text_problem(text: Any) -> str:
    """runtime-contracts' strict free-text rule (what a screen shows as it is states no figure): why not, or "". Without it, nothing is."""
    try:
        from runtime_contracts.graph.resolved import free_text_problem as rule
    except ImportError:
        return "the shared free-text rule is not available"
    return rule(text)


def present(envelope: Any, verifier_version: Optional[str] = None, confirmation_verifier: Any = None) -> Presented:
    """The shared consumer verdicts of one response: runtime-contracts ``validate_resolved.present``, and a current figure only from
    ``decision.presentable_value``. Any error withholds the whole response; nothing is rendered past it."""
    if isinstance(envelope, dict) and set(envelope) - {"schema", "contract_version", "context", "decisions"}:
        return Presented("malformed", {}, envelope)            # nothing travels beside the envelope's own members
    from .facts import has_digit
    if verifier_version is not None and (not verifier_version or has_digit(verifier_version)):
        return Presented("unsupported_version", {}, envelope if isinstance(envelope, dict) else None)   # versions are digit-free
    try:
        D, V = _rc()
    except ImportError:                                        # a runtime-contracts without the resolution contract: no fallback
        return Presented("unsupported_version", {}, envelope if isinstance(envelope, dict) else None)
    import inspect
    try:
        params = inspect.signature(V.present).parameters
        kw: Dict[str, Any] = {}
        if "verifier_version" in params:
            kw["verifier_version"] = verifier_version          # #55 after N1-N8: the approved verifier is required
        if "confirmation_verifier" in params:                  # #55 fourth review: a figure resting on a person's confirmation needs
            kw["confirmation_verifier"] = confirmation_verifier  # the approvals check (None: such a figure is withheld)
        p = V.present(envelope, **kw)
    except Exception:                                          # noqa: BLE001
        return Presented("malformed", {}, envelope if isinstance(envelope, dict) else None)
    if p.withheld_all is not None:
        return Presented(str(p.withheld_all), {}, envelope if isinstance(envelope, dict) else None)
    from runtime_contracts.graph.resolved import ResolvedFact, SlotRef
    facts = {}
    for fw in (envelope.get("context") or {}).get("facts") or []:
        try:
            facts[SlotRef.from_dict(fw["slot"]).ref] = ResolvedFact.from_dict(fw)
        except Exception:                                      # noqa: BLE001 - present() already withheld it
            continue
    verdicts = {}
    for ref, fv in p.facts.items():
        decision = fv.decision
        fact = facts.get(ref)
        try:
            if not (fv.presentable and decision is not None and fact is not None):
                v = None
            elif "verifier_version" in inspect.signature(D.presentable_value).parameters:   # #55 after f13ee4fb
                docs = [d.get("source_version") for d in ((envelope.get("context") or {}).get("analysis") or []) if isinstance(d, dict)]
                pkw: Dict[str, Any] = {"verifier_version": verifier_version, "context_documents": docs}
                if "confirmation_verifier" in inspect.signature(D.presentable_value).parameters:
                    pkw["confirmation_verifier"] = confirmation_verifier   # a person's record counts only once the approvals check holds
                v = D.presentable_value(decision, fact, **pkw) if verifier_version else None
            else:
                v = D.presentable_value(decision, fact)
        except Exception:                                      # noqa: BLE001 - the check refused it: withhold
            v = None
        value = (getattr(v, "raw", "") or str(v)) if v is not None else None
        reasons = tuple(fv.reasons)
        dw = decision.to_dict() if decision is not None else None
        if v is not None and not _raw_states_value(v):          # what would be displayed (raw) must state the value itself
            v, value, reasons = None, None, ("contradictory_status",) + reasons
        raw_d = [x for x in (envelope.get("decisions") or []) if isinstance(x, dict) and x.get("fact_ref") == ref]
        if v is not None and (len(raw_d) != 1 or not _entries_cover(raw_d[0], fact, envelope)):   # the decision as SENT, not as re-read    # every line label must come from a bound entry, for all evidence
            v, value, reasons = None, None, ("contradictory_status",) + reasons
        # the versions a decision was resolved under are digit-free (runtime-contracts' strict free text); one with a digit is not presented
        ins = (dw or {}).get("inputs") or {}
        if value is not None and any(has_digit(ins.get(k)) for k in ("extractor_version", "linker_version", "verifier_version")):
            value, reasons = None, ("unsupported_version",) + reasons
        # the approved verifier (configuration): a decision resolved under another verifier is not presented
        if value is not None and verifier_version is not None and ((dw or {}).get("inputs") or {}).get("verifier_version") != verifier_version:
            value, reasons = None, ("stale_confirmation" if (dw or {}).get("confirmations") else "unsupported_version",) + reasons
        verdicts[str(ref)] = Verdict(str(ref), value is not None, value, reasons, dw)
    return Presented(None, verdicts, envelope)


def _entries_cover(dw: Optional[Dict[str, Any]], fact: Any, envelope: Dict[str, Any]) -> bool:
    """A decision agentic-os may present as current labels its fact's evidence exactly: every entry is bound to it (its fact_ref and
    resolution_version; an unbound entry means the response was assembled from parts that do not belong together), its bound citations
    are exactly the fact's evidence, a deleted figure is "none" and only then, and every document it was resolved from is sorted and
    analysed in the context."""
    if not dw or fact is None:
        return False
    fr, rv = dw.get("fact_ref"), dw.get("resolution_version")
    entries = [e for k in ("citations", "candidates", "history", "confirmations") for e in dw.get(k) or []]
    if any(not isinstance(e, dict) or e.get("fact_ref") != fr or e.get("resolution_version") != rv for e in entries):
        return False                                             # an entry of another fact or resolution: assembled from parts
    bound = [e for e in dw.get("citations") or [] if isinstance(e, dict)]
    if {e.get("ref") for e in bound} != {e.ref for e in fact.evidence}:   # the citations label all of the fact's evidence
        return False
    by_ref = {e.ref: e for e in fact.evidence}
    for step in getattr(fact, "chain", ()) or ():                # a change applied to the value is a verified one
        ev = by_ref.get(step.change)
        if ev is None or ev.verification.value not in ("verified_rule", "verified_human"):
            return False
        # what a step applies is a change, never a heading, recital or listing (a relabelled item would hide what changed the value)
        if getattr(ev.kind, "value", ev.kind) != "change" or getattr(ev.role, "value", ev.role) == "membership":
            return False
    vkind = ((dw.get("value") or {}) if isinstance(dw.get("value"), dict) else {}).get("kind")
    relative = {st.change for st in getattr(fact, "chain", ()) or () if getattr(getattr(st, "op", None), "value", getattr(st, "op", None)) == "relative"}
    kinds = {getattr(getattr(e.value, "kind", None), "value", None) for e in fact.evidence
             if getattr(e, "value", None) is not None and e.ref not in relative}   # a relative change states a rate, not the value
    if vkind not in (None, "none") and kinds - {None, "none", vkind}:   # a value of another kind than the statements of its slot
        return False
    kind = ((dw.get("value") or {}) if isinstance(dw.get("value"), dict) else {}).get("kind")
    if (dw.get("status") == "deleted") != (kind == "none"):
        return False
    docs = list((dw.get("inputs") or {}).get("documents") or [])
    analysed = [d.get("source_version") for d in ((envelope.get("context") or {}).get("analysis") or []) if isinstance(d, dict)]
    if docs != sorted(docs) or len(set(analysed)) != len(analysed) or not set(docs) <= set(analysed):
        return False
    return True


def _raw_states_value(v: Any) -> bool:
    """The figure agentic-os displays is the value's ``raw`` text: it must parse (runtime-contracts' strict parsers) to the very value,
    or a response could carry one value and display another."""
    from runtime_contracts.graph import typed_value as T
    kind = getattr(getattr(v, "kind", None), "value", "")
    raw = getattr(v, "raw", "") or ""
    parsers = {"money": "parse_money", "duration": "parse_duration", "percent": "parse_percent"}
    if kind in parsers and hasattr(T, parsers[kind]):
        try:
            return getattr(T, parsers[kind])(raw).value_key() == v.value_key()
        except Exception:                                      # noqa: BLE001
            return False
    if kind == "none":
        for name in parsers.values():
            try:
                getattr(T, name)(raw)
                return False                                   # a figure displayed for "no value"
            except Exception:                                  # noqa: BLE001
                continue
        return True
    return kind in ("date", "count", "rate") and bool(raw)


def entry_bound(entry: Dict[str, Any], verdict: Optional[Verdict]) -> bool:
    """runtime-contracts ``entry_is_bound``: an entry names its decision's fact ref and resolution version."""
    if verdict is None or verdict.decision is None:
        return False
    d = verdict.decision
    return isinstance(entry, dict) and entry.get("fact_ref") == d.get("fact_ref") and entry.get("resolution_version") == d.get("resolution_version")
