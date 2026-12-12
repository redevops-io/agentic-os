"""Six data-use purposes, each evaluated separately, over the provider data-use engine (PUBLIC, deterministic).

The engine (:mod:`.data_use`) answers questions about *kinds of use* (retain, adaptive learning, training, pooling...). Work that
learns from outcomes needs a finer split, because provider terms that permit one of these may be silent on, or forbid, another:

    operational_verification   check, within the run and for the same customer, that an operation did what it was asked to
    audit_retention            keep a record of what happened beyond the run (the existing retention rules decide)
    quality_evaluation         collect outcomes in shadow and score them, without changing behaviour
    offline_selector_research  use retained outcomes and derived metrics offline to compare selection policies
    adaptive_policy_update     change runtime behaviour (routing, selection, confidence) from outcomes
    model_training             change model weights

Each purpose is a conjunction:

* every engine question it maps to must be allowed (``_ENGINE_ASKS``), asked with the same request fields the gate's own checks use;
  where it is not settled which engine question a purpose is (counsel question D-1: is shadow logging for offline evaluation
  "adaptive learning" or "derived data"?), BOTH are asked, so the stricter reading always applies; and
* every provider-terms question it needs must be answered in the provider's favour in ``provider_purpose_terms.yaml``
  (``_TERMS``). A terms answer is honoured only if it is ALLOWED, or RESTRICTED with every named condition attested; cites a clause
  with CONFIRMED confidence; and the provider's resolved policy has legal_review CLARIFIED_IN_WRITING. Anything else (including a
  provider or question that is not in the file) is UNKNOWN, and UNKNOWN is a denial.

Consequences, which ``tests/test_data_use_purposes.py`` checks over every registered provider and capability:

* ``adaptive_policy_update``, ``model_training``, ``quality_evaluation`` and ``offline_selector_research`` each include the engine's
  ADAPTIVE_LEARNING question, so wherever the engine denies adaptive learning they are denied too; ``model_training`` also includes
  TRAINING. No new purpose can be allowed where its engine counterpart is denied.
* No research or learning purpose is allowed for provider data today: no provider-terms answer in the file grants anything.
* Synthetic data stays exempt (the engine records the exemption); local data with no provider is not provider data.

This module adds no state, no clock, no I/O at decision time and no model; it does not modify :mod:`.data_use` (which is kept
byte-identical with a sibling copy). It contains no adaptive-intelligence logic: it only decides whether a use is permitted.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .data_use import (
    CONDITIONS, RETENTION_ORDER, Confidence, DataUseDecision, DataUseRequest, Label, LegalReview, PolicyError, PolicyRegistry, Purpose,
    Tri, _DENIAL_ORDER, _digest, decide)

TERMS_SCHEMA = "provider-purpose-terms/v1"
RECEIPT_SCHEMA = "data-use-purpose-decision/v1"


class DataPurpose(str, enum.Enum):
    OPERATIONAL_VERIFICATION = "operational_verification"
    AUDIT_RETENTION = "audit_retention"
    QUALITY_EVALUATION = "quality_evaluation"
    OFFLINE_SELECTOR_RESEARCH = "offline_selector_research"
    ADAPTIVE_POLICY_UPDATE = "adaptive_policy_update"
    MODEL_TRAINING = "model_training"


#: Provider-terms questions (closed set). Each is asked of every provider; see docs/PROVIDER_DATA_USE_POLICY.md.
TERMS_QUESTIONS: Tuple[str, ...] = (
    "shadow_outcome_collection",    # record what happened after a decision, without acting on it
    "offline_evaluation",           # score recorded outcomes against the decisions, outside the live path
    "derived_metric_retention",     # keep derived numerical metrics (rates, costs, scores) beyond the run
    "derived_metric_use",           # use those metrics to compare or choose between policies
    "adaptive_policy_update",       # change runtime behaviour from outcomes
    "model_training",               # change model weights
)

#: Engine questions per purpose. All must be allowed. ``retained`` marks asks made at the caller's retention class (else transient).
_ENGINE_ASKS: Mapping[DataPurpose, Tuple[Tuple[Purpose, bool, bool], ...]] = {
    #                                    (engine purpose, retained, produces_derived)
    DataPurpose.OPERATIONAL_VERIFICATION: ((Purpose.RETAIN, False, False),),
    DataPurpose.AUDIT_RETENTION: ((Purpose.RETAIN, True, False),),
    DataPurpose.QUALITY_EVALUATION: ((Purpose.RETAIN, True, True), (Purpose.ADAPTIVE_LEARNING, True, True)),
    DataPurpose.OFFLINE_SELECTOR_RESEARCH: ((Purpose.RETAIN, True, True), (Purpose.ADAPTIVE_LEARNING, True, True)),
    DataPurpose.ADAPTIVE_POLICY_UPDATE: ((Purpose.ADAPTIVE_LEARNING, True, True),),
    DataPurpose.MODEL_TRAINING: ((Purpose.TRAINING, True, True), (Purpose.ADAPTIVE_LEARNING, True, True)),
}

#: Provider-terms questions per purpose. ``derived_metric_retention`` is asked only when the use retains anything.
_TERMS: Mapping[DataPurpose, Tuple[str, ...]] = {
    DataPurpose.OPERATIONAL_VERIFICATION: (),
    DataPurpose.AUDIT_RETENTION: (),
    DataPurpose.QUALITY_EVALUATION: ("shadow_outcome_collection", "offline_evaluation", "derived_metric_retention"),
    DataPurpose.OFFLINE_SELECTOR_RESEARCH: ("shadow_outcome_collection", "offline_evaluation", "derived_metric_retention",
                                            "derived_metric_use"),
    DataPurpose.ADAPTIVE_POLICY_UPDATE: ("shadow_outcome_collection", "derived_metric_retention", "derived_metric_use",
                                         "adaptive_policy_update"),
    DataPurpose.MODEL_TRAINING: ("derived_metric_retention", "derived_metric_use", "model_training"),
}

#: The lowest retention class each purpose is judged at. Offline research and learning keep data by definition.
_MIN_RETENTION: Mapping[DataPurpose, str] = {
    DataPurpose.OPERATIONAL_VERIFICATION: "transient",
    DataPurpose.AUDIT_RETENTION: "session",
    DataPurpose.QUALITY_EVALUATION: "transient",
    DataPurpose.OFFLINE_SELECTOR_RESEARCH: "persistent",
    DataPurpose.ADAPTIVE_POLICY_UPDATE: "persistent",
    DataPurpose.MODEL_TRAINING: "persistent",
}

_DEFAULT_RETENTION: Mapping[DataPurpose, str] = {
    DataPurpose.OPERATIONAL_VERIFICATION: "transient",
    DataPurpose.AUDIT_RETENTION: "persistent",
    DataPurpose.QUALITY_EVALUATION: "persistent",
    DataPurpose.OFFLINE_SELECTOR_RESEARCH: "persistent",
    DataPurpose.ADAPTIVE_POLICY_UPDATE: "persistent",
    DataPurpose.MODEL_TRAINING: "persistent",
}


# ── provider-terms answers ─────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class TermsAnswer:
    value: Tri = Tri.UNKNOWN
    conditions: Tuple[str, ...] = ()
    clause: str = ""
    confidence: Confidence = Confidence.UNCONFIRMED
    question: str = ""            # the id of the drafted question to the provider
    note: str = ""

    def to_dict(self) -> dict:
        return {"value": self.value.value, "conditions": list(self.conditions), "clause": self.clause,
                "confidence": self.confidence.value, "question": self.question, "note": self.note}

    @classmethod
    def from_dict(cls, d: Optional[Mapping[str, Any]], *, where: str) -> "TermsAnswer":
        d = d or {}
        extra = set(d) - {"value", "conditions", "clause", "confidence", "question", "note"}
        if extra:
            raise PolicyError(f"{where}: unknown keys {sorted(extra)}")
        try:
            value = Tri(str(d.get("value", "UNKNOWN")).strip().upper())
            conf = Confidence(str(d.get("confidence", "UNCONFIRMED")).strip().upper())
        except ValueError as e:
            raise PolicyError(f"{where}: {e}") from None
        conds = tuple(sorted({str(c) for c in (d.get("conditions") or ())}))
        bad = [c for c in conds if c not in CONDITIONS]
        if bad:
            raise PolicyError(f"{where}: unknown condition(s) {bad}; the vocabulary is closed")
        a = cls(value, conds, str(d.get("clause") or ""), conf, str(d.get("question") or ""), str(d.get("note") or ""))
        if a.value in (Tri.ALLOWED, Tri.RESTRICTED, Tri.PROHIBITED) and not a.clause:
            raise PolicyError(f"{where}: {a.value.value} must cite a clause")
        if a.value in (Tri.ALLOWED, Tri.RESTRICTED) and a.confidence is not Confidence.CONFIRMED:
            raise PolicyError(f"{where}: {a.value.value} needs a CONFIRMED clause (read on an official provider page)")
        if a.value is Tri.ALLOWED and a.conditions:
            raise PolicyError(f"{where}: ALLOWED cannot carry conditions (use RESTRICTED)")
        if a.value is Tri.RESTRICTED and not a.conditions:
            raise PolicyError(f"{where}: RESTRICTED must name at least one condition")
        return a


UNKNOWN_ANSWER = TermsAnswer()


class PurposeTerms:
    """Provider id -> {question: TermsAnswer}. Anything not listed is UNKNOWN."""

    def __init__(self, answers: Mapping[str, Mapping[str, TermsAnswer]]):
        self._a = {str(p).strip().lower(): dict(q) for p, q in answers.items()}

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> "PurposeTerms":
        if (doc or {}).get("contract_version") != TERMS_SCHEMA:
            raise PolicyError(f"contract_version must be {TERMS_SCHEMA!r}")
        out: Dict[str, Dict[str, TermsAnswer]] = {}
        for p, node in (doc.get("providers") or {}).items():
            node = node or {}
            extra = set(node) - set(TERMS_QUESTIONS) - {"notes"}
            if extra:
                raise PolicyError(f"{p}: unknown questions {sorted(extra)}")
            out[str(p).strip().lower()] = {q: TermsAnswer.from_dict(node[q], where=f"{p}.{q}") for q in TERMS_QUESTIONS if q in node}
        return cls(out)

    @classmethod
    def empty(cls) -> "PurposeTerms":
        return cls({})

    def providers(self) -> Tuple[str, ...]:
        return tuple(sorted(self._a))

    def answer(self, provider: str, question: str) -> TermsAnswer:
        return self._a.get(str(provider).strip().lower(), {}).get(question, UNKNOWN_ANSWER)

    def to_dict(self) -> dict:
        return {"contract_version": TERMS_SCHEMA,
                "providers": {p: {q: a.to_dict() for q, a in sorted(qs.items())} for p, qs in sorted(self._a.items())}}

    @property
    def digest(self) -> str:
        return _digest(self.to_dict())


def default_terms_path() -> Path:
    return Path(__file__).resolve().parent / "provider_purpose_terms.yaml"


def load_purpose_terms(path: Optional[Path] = None) -> PurposeTerms:
    import yaml  # noqa: PLC0415  (a base dependency; fail loudly rather than return an empty, permissive set)
    return PurposeTerms.from_dict(yaml.safe_load((path or default_terms_path()).read_text()) or {})


_CACHE: Dict[str, PurposeTerms] = {}


def default_terms() -> PurposeTerms:
    key = str(default_terms_path())
    if key not in _CACHE:
        _CACHE[key] = load_purpose_terms()
    return _CACHE[key]


# ── the decision ────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class TermsFinding:
    provider: str
    capability: str
    question: str
    recorded: str
    verdict: str          # allow | deny
    code: str
    clause: str
    detail: str

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass(frozen=True)
class PurposeDecision:
    allowed: bool
    code: str
    reason: str
    clause_ref: str
    purpose: str
    point: str
    engine: Tuple[DataUseDecision, ...]
    terms: Tuple[TermsFinding, ...]
    decision_id: str
    synthetic_exempt: bool = False
    terms_digest: str = ""

    @property
    def denials(self) -> Tuple[Any, ...]:
        return tuple(f for d in self.engine for f in d.denials) + tuple(f for f in self.terms if f.verdict == "deny")

    def receipt(self) -> dict:
        """JSON-able, content-free: identifiers, verdicts and clauses only. Each engine receipt is nested whole."""
        return {"schema": RECEIPT_SCHEMA, "decision_id": self.decision_id, "allowed": self.allowed, "code": self.code,
                "reason": self.reason, "clause_ref": self.clause_ref, "purpose": self.purpose, "point": self.point,
                "synthetic_exempt": self.synthetic_exempt, "terms_digest": self.terms_digest,
                "engine": [d.receipt() for d in self.engine], "terms": [t.to_dict() for t in self.terms]}


def _cross(label: Optional[Label], scope: str, tenant: Optional[str]) -> bool:
    tenants = label.tenants if label is not None else frozenset()
    return scope == "cross_customer" or len(tenants) > 1 or (tenant is not None and any(t != tenant for t in tenants))


def _terms_findings(purpose: DataPurpose, label: Label, retained: bool, conditions: frozenset, terms: PurposeTerms,
                    registry: Optional[PolicyRegistry]) -> List[TermsFinding]:
    out: List[TermsFinding] = []
    questions = [q for q in _TERMS[purpose] if retained or q != "derived_metric_retention"]
    for lf in label.leaves:
        if lf.synthetic or lf.policy is None:
            continue
        pol = lf.policy
        provider, cap = pol.provider, pol.capability
        review = pol.legal_review
        if registry is not None:                       # today's registry, as the engine does: the lower review applies
            cur = registry.resolve(provider, cap)
            provider = registry.canonical_provider(provider)
            review = min((review, cur.legal_review), key=lambda r: list(LegalReview).index(r))
        for q in questions:
            a = terms.answer(provider, q)
            base = dict(provider=provider, capability=cap, question=q, recorded=a.value.value, clause=a.clause)
            if a.value is Tri.PROHIBITED:
                out.append(TermsFinding(**base, verdict="deny", code="TERMS_PROHIBITED", detail=f"{q} is PROHIBITED by the provider's terms"))
            elif a.value is Tri.UNKNOWN:
                out.append(TermsFinding(**base, verdict="deny", code="TERMS_UNKNOWN",
                                        detail=f"{q} is UNKNOWN: not answered by cited provider terms" + (f" (question {a.question})" if a.question else "")))
            elif review is not LegalReview.CLARIFIED_IN_WRITING or a.confidence is not Confidence.CONFIRMED:
                out.append(TermsFinding(**base, verdict="deny", code="TERMS_NOT_CLARIFIED",
                                        detail=f"{q} needs the provider's written clarification and a CONFIRMED clause "
                                               f"(is {review.value}/{a.confidence.value})"))
            elif a.value is Tri.RESTRICTED and set(a.conditions) - set(conditions):
                missing = sorted(set(a.conditions) - set(conditions))
                out.append(TermsFinding(**base, verdict="deny", code="TERMS_CONDITIONS_UNMET", detail=f"{q}: unmet condition(s): {', '.join(missing)}"))
            else:
                out.append(TermsFinding(**base, verdict="allow", code="TERMS_" + a.value.value, detail=""))
    return out


def evaluate(purpose: Any, label: Optional[Label], *, registry: Optional[PolicyRegistry] = None, terms: Optional[PurposeTerms] = None,
             point: str = "", retention_class: Optional[str] = None, scope: str = "single_customer", tenant: Optional[str] = None,
             conditions: Iterable[str] = (), destination_id: str = "", channel: str = "direct", untagged: str = "deny",
             seal_key: Optional[bytes] = None) -> PurposeDecision:
    """Allow or deny one use of (possibly provider-derived) data for one of the six purposes. Pure and deterministic.

    ``terms`` defaults to the shipped ``provider_purpose_terms.yaml``; pass :meth:`PurposeTerms.empty` for all-UNKNOWN."""
    p = DataPurpose(purpose.value if isinstance(purpose, DataPurpose) else str(purpose))
    terms = terms if terms is not None else default_terms()
    conds = frozenset(conditions)
    point = point or f"purpose:{p.value}"
    held = retention_class or _DEFAULT_RETENTION[p]

    def fail(code: str, reason: str) -> PurposeDecision:
        did = _digest({"purpose": p.value, "point": point, "code": code, "reason": reason})[:24]
        return PurposeDecision(False, code, reason, "", p.value, point, (), (), did, terms_digest=terms.digest)

    if held not in RETENTION_ORDER:
        return fail("DENY_BAD_REQUEST", f"unknown retention class {held!r}")
    if RETENTION_ORDER[held] < RETENTION_ORDER[_MIN_RETENTION[p]]:
        if p is DataPurpose.AUDIT_RETENTION:
            return fail("DENY_BAD_REQUEST", "audit retention keeps a record beyond the run: retention_class must be session or longer")
        held = _MIN_RETENTION[p]                       # a lower declared class can never relax a purpose that keeps data
    if p is DataPurpose.OPERATIONAL_VERIFICATION and held != "transient":
        return fail("DENY_BAD_REQUEST", "operational verification is transient; keeping the data is audit_retention")
    cross = _cross(label, scope, tenant)
    if p is DataPurpose.OPERATIONAL_VERIFICATION and cross:
        return fail("DENY_BAD_REQUEST", "operational verification is single-customer by definition")

    asks = list(_ENGINE_ASKS[p])
    if cross:
        asks.append((Purpose.CROSS_CUSTOMER_POOL, True, True))
    decisions: List[DataUseDecision] = []
    for eng, retained, derived in asks:
        req = DataUseRequest(purpose=eng, label=label, point=f"{point}:{eng.value.lower()}", destination_id=destination_id,
                             retention_class=held if retained else "transient",
                             scope="cross_customer" if cross else "single_customer", tenant=tenant, conditions=conds,
                             channel=channel, untagged=untagged, produces_derived=derived,
                             destination_kind="dataset" if eng in (Purpose.ADAPTIVE_LEARNING, Purpose.TRAINING, Purpose.CROSS_CUSTOMER_POOL) else "")
        decisions.append(decide(req, registry=registry, seal_key=seal_key))

    findings: List[TermsFinding] = []
    if label is not None and all(d.allowed or d.code not in ("DENY_UNTAGGED", "DENY_TAG_INTEGRITY") for d in decisions):
        findings = _terms_findings(p, label, RETENTION_ORDER[held] > 0, conds, terms, registry)

    synthetic = bool(decisions) and all(d.synthetic_exempt for d in decisions)
    eng_denied = [d for d in decisions if not d.allowed]
    terms_denied = [f for f in findings if f.verdict == "deny"]
    body = {"purpose": p.value, "point": point, "engine": [d.decision_id for d in decisions],
            "terms": [f.to_dict() for f in findings], "terms_digest": terms.digest}
    if eng_denied:
        first = sorted(eng_denied, key=lambda d: _DENIAL_ORDER.get(d.code[len("DENY_"):], 9))[0]   # the most telling denial heads it
        code, reason, clause = first.code, f"[engine {first.purpose}] {first.reason}", first.clause_ref
    elif terms_denied:
        order = {"TERMS_PROHIBITED": 0, "TERMS_UNKNOWN": 1, "TERMS_NOT_CLARIFIED": 2, "TERMS_CONDITIONS_UNMET": 3}
        f = sorted(terms_denied, key=lambda x: order.get(x.code, 9))[0]
        code, reason, clause = "DENY_" + f.code, f"{f.provider}/{f.capability or '*'}: {f.detail}", f.clause or "no clause recorded (UNKNOWN)"
    else:
        code = "ALLOW_SYNTHETIC_EXEMPT" if synthetic else ("ALLOW_NO_PROVIDER_DATA" if decisions and all(
            d.code in ("ALLOW_NO_PROVIDER_DATA", "ALLOW_UNTAGGED_LOCAL") for d in decisions) else "ALLOW")
        reason, clause = f"every engine question and provider-terms answer for {p.value} allows this use", next(
            (d.clause_ref for d in decisions if d.clause_ref), "")
    allowed = not eng_denied and not terms_denied
    did = _digest({**body, "allowed": allowed, "code": code})[:24]
    return PurposeDecision(allowed, code, reason, clause, p.value, point, tuple(decisions), tuple(findings), did,
                           synthetic_exempt=synthetic and allowed, terms_digest=terms.digest)


def engine_questions(purpose: Any) -> Tuple[str, ...]:
    """The engine purposes a purpose is held to (single-customer; a cross-customer use adds CROSS_CUSTOMER_POOL)."""
    return tuple(e.value for e, _, _ in _ENGINE_ASKS[DataPurpose(purpose.value if isinstance(purpose, DataPurpose) else str(purpose))])


def terms_questions(purpose: Any) -> Tuple[str, ...]:
    return _TERMS[DataPurpose(purpose.value if isinstance(purpose, DataPurpose) else str(purpose))]


__all__: Sequence[str] = (
    "DataPurpose", "TERMS_QUESTIONS", "TERMS_SCHEMA", "RECEIPT_SCHEMA", "TermsAnswer", "PurposeTerms", "TermsFinding", "PurposeDecision",
    "evaluate", "default_terms", "load_purpose_terms", "default_terms_path", "engine_questions", "terms_questions")
