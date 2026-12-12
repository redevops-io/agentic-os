"""The six-purpose split of the data-use policy (data_use_purposes.py) and the guarantee that it weakens nothing.

Groups: the shipped terms file · loader rules · per-purpose decisions for every registered provider · the regression enumeration
(every old engine decision against every new purpose that covers it, and a committed baseline of what the old engine allowed) ·
the gate and governed-MCP mapping · a constructed provider that does answer in writing (the only way anything is granted).
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest
import yaml

from agentic_os.integrations.business import data_use as du
from agentic_os.integrations.business.data_use import (
    CONDITIONS, DataUseRequest, PolicyError, PolicyRegistry, Purpose, decide, derive, label_for, local_label, merge_labels,
    synthetic_label)
from agentic_os.integrations.business.data_use_gate import DataUseGate
from agentic_os.integrations.business.data_use_purposes import (
    TERMS_QUESTIONS, DataPurpose, PurposeTerms, default_terms, default_terms_path, engine_questions, evaluate, terms_questions)
from agentic_os.integrations.business.data_use_registry import default_policy_path, default_registry

BASELINE = Path(__file__).parent / "data" / "data_use_purpose_baseline.json"
ALL_CONDS = frozenset(CONDITIONS)
RESEARCH_OR_LEARNING = (DataPurpose.QUALITY_EVALUATION, DataPurpose.OFFLINE_SELECTOR_RESEARCH, DataPurpose.ADAPTIVE_POLICY_UPDATE,
                        DataPurpose.MODEL_TRAINING)
#: every new purpose that covers an old engine purpose: if the old decision denies, each of these must deny too
COVERS = {
    Purpose.ADAPTIVE_LEARNING: RESEARCH_OR_LEARNING,
    Purpose.TRAINING: (DataPurpose.MODEL_TRAINING,),
    Purpose.CROSS_CUSTOMER_POOL: tuple(DataPurpose)[1:],      # any purpose asked cross-customer (operational verification refuses it)
    Purpose.RETAIN: tuple(DataPurpose),                        # every purpose asks the retention question at its class
}


def registry_doc() -> dict:
    return yaml.safe_load(default_policy_path().read_text())


def subjects(reg: PolicyRegistry):
    """(provider, capability) for every registered provider, each of its known capabilities, the provider-level policy and an unknown
    capability; plus an unregistered provider."""
    for p in reg.providers():
        for cap in ("", "no.such.capability") + reg.capabilities_of(p):
            yield p, cap
    yield "no_such_provider", "x.y"


_LABELS: dict = {}


def labels_for(reg, provider, capability, *, tenants=("t1",)):
    key = (id(reg), provider, capability, tenants)
    if key not in _LABELS:
        _LABELS[key] = _labels_for(reg, provider, capability, tenants=tenants)
    return _LABELS[key]


def _labels_for(reg, provider, capability, *, tenants=("t1",)):
    pol = reg.resolve(provider, capability)
    plain = [label_for(pol, tenant=t) for t in tenants]
    one = merge_labels(plain) if len(plain) > 1 else plain[0]
    return {"plain": one, "derived": merge_labels([one], derived=True, transform="t")}


# ── the shipped terms file ───────────────────────────────────────────────────────────────────────────────
def test_the_terms_file_answers_nothing_in_anyones_favour():
    terms = default_terms()
    for p in terms.providers():
        for q in TERMS_QUESTIONS:
            assert terms.answer(p, q).value is du.Tri.UNKNOWN, f"{p}.{q}: only UNKNOWN is recorded until a provider answers in writing"


def test_every_provider_with_reviewed_terms_has_a_drafted_question_for_every_purpose_question():
    reviewed = set((registry_doc().get("providers") or {}))
    terms = default_terms()
    assert reviewed <= set(terms.providers()), f"no purpose-terms entry for {sorted(reviewed - set(terms.providers()))}"
    for p in reviewed:
        for q in TERMS_QUESTIONS:
            assert terms.answer(p, q).question, f"{p}.{q} names no drafted question"


def test_each_purpose_is_held_to_at_least_the_engine_question_it_used_to_be():
    for p in RESEARCH_OR_LEARNING:
        assert "ADAPTIVE_LEARNING" in engine_questions(p)
    assert "TRAINING" in engine_questions(DataPurpose.MODEL_TRAINING)
    assert engine_questions(DataPurpose.AUDIT_RETENTION) == ("RETAIN",)
    assert {"shadow_outcome_collection", "offline_evaluation"} <= set(terms_questions(DataPurpose.QUALITY_EVALUATION))
    assert {"shadow_outcome_collection", "offline_evaluation", "derived_metric_use"} <= set(terms_questions(DataPurpose.OFFLINE_SELECTOR_RESEARCH))
    assert "adaptive_policy_update" in terms_questions(DataPurpose.ADAPTIVE_POLICY_UPDATE)
    assert "model_training" in terms_questions(DataPurpose.MODEL_TRAINING)


# ── loader rules ─────────────────────────────────────────────────────────────────────────────────────────
def terms_doc(**answers):
    return {"contract_version": "provider-purpose-terms/v1", "providers": {"acme": answers}}


@pytest.mark.parametrize("answer,msg", [
    ({"value": "ALLOWED", "confidence": "CONFIRMED"}, "must cite a clause"),
    ({"value": "ALLOWED", "clause": "c"}, "CONFIRMED"),
    ({"value": "RESTRICTED", "clause": "c", "confidence": "CONFIRMED"}, "at least one condition"),
    ({"value": "ALLOWED", "clause": "c", "confidence": "CONFIRMED", "conditions": ["human_approved"]}, "cannot carry conditions"),
    ({"value": "RESTRICTED", "clause": "c", "confidence": "CONFIRMED", "conditions": ["made_up"]}, "vocabulary is closed"),
    ({"value": "PROHIBITED"}, "must cite a clause"),
    ({"value": "MAYBE"}, "MAYBE"),
    ({"value": "UNKNOWN", "extra": 1}, "unknown keys"),
])
def test_the_loader_refuses_an_answer_that_asserts_more_than_it_cites(answer, msg):
    with pytest.raises(PolicyError, match=msg):
        PurposeTerms.from_dict(terms_doc(offline_evaluation=answer))


def test_the_loader_refuses_an_unknown_question_and_a_wrong_contract():
    with pytest.raises(PolicyError, match="unknown questions"):
        PurposeTerms.from_dict(terms_doc(everything={"value": "UNKNOWN"}))
    with pytest.raises(PolicyError, match="contract_version"):
        PurposeTerms.from_dict({"contract_version": "v0", "providers": {}})
    assert yaml.safe_load(default_terms_path().read_text())["contract_version"] == "provider-purpose-terms/v1"


# ── per-purpose decisions for every registered provider ──────────────────────────────────────────────────
#: the decision for every provider in the registry, per purpose, single customer, every condition attested (the most permissive
#: request there is). Operational verification and audit retention follow the existing operational/retention rules exactly; the
#: four research and learning purposes are denied for every provider.
def test_per_purpose_decision_for_every_provider_and_capability():
    reg, terms = default_registry(), default_terms()
    for provider, cap in subjects(reg):
        lab = labels_for(reg, provider, cap)["plain"]
        for p in DataPurpose:
            d = evaluate(p, lab, registry=reg, terms=terms, conditions=ALL_CONDS, tenant="t1")
            if p is DataPurpose.OPERATIONAL_VERIFICATION:
                old = decide(DataUseRequest(Purpose.RETAIN, lab, retention_class="transient", conditions=ALL_CONDS, tenant="t1"), registry=reg)
                assert d.allowed == old.allowed, (provider, cap, p, d.code, old.code)
            elif p is DataPurpose.AUDIT_RETENTION:
                old = decide(DataUseRequest(Purpose.RETAIN, lab, retention_class="persistent", conditions=ALL_CONDS, tenant="t1"), registry=reg)
                assert d.allowed == old.allowed, (provider, cap, p, d.code, old.code)
            else:
                assert not d.allowed, (provider, cap, p, d.code)


U, P, R = "DENY_DIMENSION_UNKNOWN", "DENY_DIMENSION_PROHIBITED", "DENY_RETENTION_LIMIT"
#: provider -> (a read capability, {purpose: code}), every condition attested, single customer. The code names the most telling reason.
EXPECTED = {
    "stripe": ("billing.balance_transaction.list", dict(operational_verification="ALLOW", audit_retention=U, quality_evaluation=U,
                                                         offline_selector_research=U, adaptive_policy_update=U, model_training=P)),
    "quickbooks": ("accounting.account.read", dict(operational_verification="ALLOW", audit_retention=U, quality_evaluation=U,
                                                   offline_selector_research=U, adaptive_policy_update=U, model_training=U)),
    "xero": ("accounting.account.read", dict(operational_verification="ALLOW", audit_retention=U, quality_evaluation=U,
                                             offline_selector_research=U, adaptive_policy_update=U, model_training=P)),
    "hubspot": ("commerce.invoice.read", dict(operational_verification="ALLOW", audit_retention=R, quality_evaluation=P,
                                              offline_selector_research=P, adaptive_policy_update=P, model_training=P)),
    "microsoft_graph": ("sheet.read", dict(operational_verification="ALLOW", audit_retention=R, quality_evaluation=U,
                                           offline_selector_research=U, adaptive_policy_update=U, model_training=U)),
    "business_central": ("accounting.ledger.read", dict(operational_verification="ALLOW", audit_retention=R, quality_evaluation=U,
                                                        offline_selector_research=U, adaptive_policy_update=U, model_training=U)),
    "erpnext": ("accounting.ledger.read", dict(operational_verification="ALLOW", audit_retention=U, quality_evaluation=U,
                                               offline_selector_research=U, adaptive_policy_update=U, model_training=U)),
    "sap": ("", {p.value: "DENY_UNKNOWN_PROVIDER_OR_CAPABILITY" for p in DataPurpose}),
}


@pytest.mark.parametrize("provider", sorted(EXPECTED))
def test_per_purpose_codes_for_the_main_providers(provider):
    reg = default_registry()
    cap, want = EXPECTED[provider]
    lab = labels_for(reg, provider, cap)["plain"]
    got = {p.value: evaluate(p, lab, registry=reg, conditions=ALL_CONDS, tenant="t1").code for p in DataPurpose}
    assert got == want, provider


def test_unknown_terms_deny_even_where_every_engine_question_would_allow():
    # a provider whose engine dimensions allow adaptive learning (clarified in writing), with no purpose-terms answer: still denied
    reg, _ = clarified_registry()
    lab = labels_for(reg, "acme", "x")["plain"]
    for p in (DataPurpose.QUALITY_EVALUATION, DataPurpose.OFFLINE_SELECTOR_RESEARCH, DataPurpose.ADAPTIVE_POLICY_UPDATE):
        d = evaluate(p, lab, registry=reg, terms=PurposeTerms.empty(), tenant="t1")
        assert not d.allowed and d.code == "DENY_TERMS_UNKNOWN" and all(e.allowed for e in d.engine), (p, d.code)
    assert evaluate(DataPurpose.AUDIT_RETENTION, lab, registry=reg, terms=PurposeTerms.empty(), tenant="t1").allowed


# ── the regression enumeration ───────────────────────────────────────────────────────────────────────────
def old_engine_cases(reg):
    """Every old engine decision this split could touch: (provider, capability) x old purpose x label kind x retention x scope x
    conditions (none, or all: RESTRICTED needs a subset of what is attested, so all is the most permissive)."""
    for (provider, cap), purpose, kind, retention, scope, conds in itertools.product(
            list(subjects(reg)), (Purpose.RETAIN, Purpose.ADAPTIVE_LEARNING, Purpose.TRAINING, Purpose.CROSS_CUSTOMER_POOL),
            ("plain", "derived"), ("transient", "session", "persistent"), ("single_customer", "cross_customer"),
            (frozenset(), ALL_CONDS)):
        yield provider, cap, purpose, kind, retention, scope, conds


def case_key(provider, cap, purpose, kind, retention, scope, conds):
    return "|".join([provider, cap, purpose.value if hasattr(purpose, "value") else purpose, kind, retention, scope,
                     "all" if conds else "none"])


def old_decision(reg, provider, cap, purpose, kind, retention, scope, conds):
    lab = labels_for(reg, provider, cap)[kind]
    learning = purpose in (Purpose.ADAPTIVE_LEARNING, Purpose.TRAINING, Purpose.CROSS_CUSTOMER_POOL)
    return decide(DataUseRequest(purpose, lab, retention_class=retention, scope=scope, conditions=conds, tenant="t1",
                                 destination_kind="dataset" if learning else "", produces_derived=learning), registry=reg)


def test_no_new_purpose_is_allowed_where_the_old_decision_it_covers_was_denied():
    reg, terms = default_registry(), default_terms()
    checked = 0
    for provider, cap, purpose, kind, retention, scope, conds in old_engine_cases(reg):
        old = old_decision(reg, provider, cap, purpose, kind, retention, scope, conds)
        if old.allowed:
            continue
        lab = labels_for(reg, provider, cap)[kind]
        for new in COVERS[purpose]:
            d = evaluate(new, lab, registry=reg, terms=terms, retention_class=retention, scope=scope, conditions=conds, tenant="t1")
            if purpose is Purpose.RETAIN and new is DataPurpose.AUDIT_RETENTION and retention == "transient":
                assert not d.allowed       # audit retention refuses to be transient
                continue
            if purpose is Purpose.RETAIN and new is DataPurpose.OPERATIONAL_VERIFICATION and retention != "transient":
                continue                   # verification is transient-only; a longer RETAIN is audit retention
            if purpose is Purpose.CROSS_CUSTOMER_POOL and scope != "cross_customer":
                continue                   # the pool question is asked only of cross-customer uses (single-customer: CROSS is not in play)
            assert not d.allowed, f"{case_key(provider, cap, purpose, kind, retention, scope, conds)} -> {new.value}: {d.code}"
            checked += 1
    assert checked > 5000


def test_the_four_research_and_learning_purposes_are_denied_for_every_real_provider_case():
    reg, terms = default_registry(), default_terms()
    for provider, cap in subjects(reg):
        labs = labels_for(reg, provider, cap)
        for p, kind, retention, scope, conds in itertools.product(RESEARCH_OR_LEARNING, labs, ("transient", "persistent"),
                                                                   ("single_customer", "cross_customer"), (frozenset(), ALL_CONDS)):
            d = evaluate(p, labs[kind], registry=reg, terms=terms, retention_class=retention, scope=scope, conditions=conds, tenant="t1")
            assert not d.allowed, (provider, cap, p, kind, retention, scope, d.code)


def current_allowed(reg):
    old = sorted(case_key(*c) for c in old_engine_cases(reg) if old_decision(reg, *c).allowed)
    new = []
    for (provider, cap), p, kind, retention, scope, conds in itertools.product(
            list(subjects(reg)), DataPurpose, ("plain", "derived"), ("transient", "session", "persistent"),
            ("single_customer", "cross_customer"), (frozenset(), ALL_CONDS)):
        lab = labels_for(reg, provider, cap)[kind]
        if evaluate(p, lab, registry=reg, retention_class=retention, scope=scope, conditions=conds, tenant="t1").allowed:
            new.append(case_key(provider, cap, p, kind, retention, scope, conds))
    return {"old_engine_allowed": old, "purpose_allowed": sorted(new)}


def test_nothing_is_allowed_that_the_committed_baseline_did_not_allow():
    """The baseline records every case the engine allowed before the split (and every purpose case allowed by it). A case that was
    denied then must stay denied: anything that appears here and not in the baseline is a loosening and needs counsel's sign-off."""
    base = json.loads(BASELINE.read_text())
    now = current_allowed(default_registry())
    for k in ("old_engine_allowed", "purpose_allowed"):
        grown = sorted(set(now[k]) - set(base[k]))
        assert not grown, f"{k}: previously denied, now allowed: {grown[:10]}"
    assert not any(c.split("|")[2] in {p.value for p in RESEARCH_OR_LEARNING} for c in base["purpose_allowed"])


# ── synthetic, local and untagged data ───────────────────────────────────────────────────────────────────
def test_synthetic_data_is_exempt_and_recorded_local_data_is_not_provider_data_untagged_is_denied():
    reg = default_registry()
    syn, loc = synthetic_label("demo-tenant-generator"), local_label()
    for p in DataPurpose:
        d = evaluate(p, syn, registry=reg)
        assert d.allowed and d.code == "ALLOW_SYNTHETIC_EXEMPT" and d.synthetic_exempt and d.receipt()["engine"]
        assert evaluate(p, loc, registry=reg).code == "ALLOW_NO_PROVIDER_DATA"
        assert evaluate(p, None, registry=reg).code == "DENY_UNTAGGED"


def test_synthetic_mixed_with_provider_data_is_held_to_the_provider_data():
    reg = default_registry()
    mixed = merge_labels([synthetic_label("gen"), label_for(reg.resolve("hubspot", ""), tenant="t1")], derived=True, transform="join")
    assert not evaluate(DataPurpose.QUALITY_EVALUATION, mixed, registry=reg, conditions=ALL_CONDS, tenant="t1").allowed


def test_research_purposes_are_judged_as_persistent_whatever_class_is_declared():
    reg, _ = clarified_registry(retention="session")
    lab = labels_for(reg, "acme", "x")["plain"]
    d = evaluate(DataPurpose.OFFLINE_SELECTOR_RESEARCH, lab, registry=reg, terms=clarified_terms(), retention_class="transient", tenant="t1")
    assert not d.allowed and d.code == "DENY_RETENTION_LIMIT"


def test_operational_verification_is_transient_and_single_customer_only():
    reg = default_registry()
    lab = labels_for(reg, "stripe", "")["plain"]
    assert evaluate(DataPurpose.OPERATIONAL_VERIFICATION, lab, registry=reg, retention_class="persistent").code == "DENY_BAD_REQUEST"
    assert evaluate(DataPurpose.OPERATIONAL_VERIFICATION, lab, registry=reg, scope="cross_customer").code == "DENY_BAD_REQUEST"
    assert evaluate(DataPurpose.AUDIT_RETENTION, lab, registry=reg, retention_class="transient").code == "DENY_BAD_REQUEST"


# ── a provider that answers in writing: the only way a research purpose is granted ───────────────────────
def clarified_registry(review="CLARIFIED_IN_WRITING", retention=None):
    a = {"value": "ALLOWED", "clause": "c", "confidence": "CONFIRMED"}
    keep = dict(a) if retention is None else {"value": "RESTRICTED", "clause": "c", "confidence": "CONFIRMED", "max_retention_class": retention}
    doc = {"contract_version": du.SCHEMA, "providers": {"acme": {
        "legal_review": review, "last_reviewed": "2026-12-01", "official_url": "https://example.test/t",
        "data_use": {"operational_use": a, "retention_persistent_copy": keep, "derived_aggregated_data": a,
                     "runtime_adaptive_learning": a if review == "CLARIFIED_IN_WRITING" else {"value": "UNKNOWN"},
                     "model_training_fine_tuning": {"value": "PROHIBITED", "clause": "c", "confidence": "CONFIRMED"}},
        "agent_registration": {"required": "NO", "status": "NOT_APPLICABLE"}, "metered_api": {"mode": "NONE"}}}}
    return PolicyRegistry.from_dict(doc), doc


def clarified_terms(**override):
    a = {"value": "ALLOWED", "clause": "written answer", "confidence": "CONFIRMED", "question": "PQ-ACME-1"}
    return PurposeTerms.from_dict(terms_doc(**{**{q: dict(a) for q in TERMS_QUESTIONS}, **override}))


def test_written_answers_on_both_sides_are_needed_and_training_stays_with_its_own_dimension():
    reg, _ = clarified_registry()
    lab = labels_for(reg, "acme", "x")["plain"]
    terms = clarified_terms()
    for p in (DataPurpose.QUALITY_EVALUATION, DataPurpose.OFFLINE_SELECTOR_RESEARCH, DataPurpose.ADAPTIVE_POLICY_UPDATE):
        assert evaluate(p, lab, registry=reg, terms=terms, tenant="t1").allowed, p
    mt = evaluate(DataPurpose.MODEL_TRAINING, lab, registry=reg, terms=terms, tenant="t1")
    assert not mt.allowed and mt.code == "DENY_DIMENSION_PROHIBITED"
    # one question unanswered, or answered RESTRICTED without its condition attested: denied
    t2 = clarified_terms(offline_evaluation={"value": "UNKNOWN", "question": "PQ-ACME-2"})
    assert evaluate(DataPurpose.QUALITY_EVALUATION, lab, registry=reg, terms=t2, tenant="t1").code == "DENY_TERMS_UNKNOWN"
    t3 = clarified_terms(shadow_outcome_collection={"value": "RESTRICTED", "clause": "c", "confidence": "CONFIRMED", "conditions": ["human_approved"]})
    assert evaluate(DataPurpose.QUALITY_EVALUATION, lab, registry=reg, terms=t3, tenant="t1").code == "DENY_TERMS_CONDITIONS_UNMET"
    assert evaluate(DataPurpose.QUALITY_EVALUATION, lab, registry=reg, terms=t3, tenant="t1", conditions={"human_approved"}).allowed
    # cross-customer adds the pooling question, which acme does not answer
    two = labels_for(reg, "acme", "x", tenants=("t1", "t2"))["plain"]
    assert evaluate(DataPurpose.QUALITY_EVALUATION, two, registry=reg, terms=terms, tenant="t1").code == "DENY_DIMENSION_UNKNOWN"


def test_terms_answers_need_the_providers_written_clarification_not_only_counsel_review():
    reg, _ = clarified_registry(review="REVIEWED")
    lab = labels_for(reg, "acme", "x")["plain"]
    d = evaluate(DataPurpose.QUALITY_EVALUATION, lab, registry=reg, terms=clarified_terms(), tenant="t1")
    assert not d.allowed      # the engine's runtime_adaptive_learning is UNKNOWN here, and the terms need CLARIFIED_IN_WRITING
    reg2, doc = clarified_registry()
    lab2 = labels_for(reg2, "acme", "x")["plain"]
    doc["providers"]["acme"]["legal_review"] = "REVIEWED"
    doc["providers"]["acme"]["data_use"]["runtime_adaptive_learning"] = {"value": "UNKNOWN"}
    today = PolicyRegistry.from_dict(doc)      # the label was tagged when clarified; today's registry is only REVIEWED
    d2 = evaluate(DataPurpose.QUALITY_EVALUATION, lab2, registry=today, terms=clarified_terms(), tenant="t1")
    assert not d2.allowed


def test_the_decision_is_deterministic_and_its_receipt_is_content_free():
    reg = default_registry()
    pol = reg.resolve("stripe", "")
    tagged = du.Tagged({"amount": 1234, "customer": "cus_secret"}, label_for(pol, tenant="t1"))
    a = evaluate(DataPurpose.QUALITY_EVALUATION, tagged.label, registry=reg, tenant="t1")
    b = evaluate(DataPurpose.QUALITY_EVALUATION, tagged.label, registry=reg, tenant="t1")
    assert a.decision_id == b.decision_id and a.receipt() == b.receipt()
    text = json.dumps(a.receipt())
    assert "cus_secret" not in text and a.receipt()["schema"] == "data-use-purpose-decision/v1"


# ── the gate and the governed-MCP mapping ────────────────────────────────────────────────────────────────
def test_gate_check_purpose_records_one_receipt_and_is_never_weaker_than_check_learning():
    sink = []
    g = DataUseGate(sink=sink.append, tenant="t1")
    for provider in ("stripe", "quickbooks", "hubspot", "xero", "shopify", "microsoft_graph", "business_central", "erpnext"):
        t = g.tag(provider, "", {"x": 1})
        old = g.check_learning(t, kind="adaptive", conditions=ALL_CONDS)
        assert not old.allowed
        for p in RESEARCH_OR_LEARNING:
            assert not g.check_purpose(t, p, conditions=ALL_CONDS).allowed
    assert sink[-1]["schema"] == "data-use-purpose-decision/v1" and g.receipts[-1] == sink[-1]
    syn = g.synthetic({"x": 1}, generator="demo")
    assert g.check_purpose(syn, "quality_evaluation").allowed


def test_governed_mcp_never_permits_a_learning_use_the_engine_or_the_purpose_layer_denies():
    from agentic_os.governed_mcp.policy import DataUse
    from agentic_os.governed_mcp.registry_policy import RegistryPolicyResolver
    reg = default_registry()
    r = RegistryPolicyResolver(DataUseGate(reg), conditions=ALL_CONDS)
    new_uses = {DataUse.QUALITY_EVALUATION, DataUse.OFFLINE_SELECTOR_RESEARCH, DataUse.ADAPTIVE_POLICY_UPDATE, DataUse.MODEL_TRAINING,
                DataUse.RUNTIME_ADAPTIVE_LEARNING}
    for provider, cap in subjects(reg):
        pol = r.resolve(provider, cap)
        if pol is None:
            continue
        assert not (pol.permitted & new_uses), (provider, cap, sorted(u.value for u in pol.permitted & new_uses))
        if DataUse.OPERATIONAL_VERIFICATION in pol.permitted:
            assert DataUse.OPERATIONAL in pol.permitted
        if DataUse.AUDIT_RETENTION in pol.permitted:
            assert DataUse.PERSISTENT_COPY in pol.permitted


def test_governed_mcp_grants_a_research_use_only_with_written_answers():
    from agentic_os.governed_mcp.policy import DataUse
    from agentic_os.governed_mcp.registry_policy import RegistryPolicyResolver
    reg, _ = clarified_registry()
    granted = RegistryPolicyResolver(DataUseGate(reg, purpose_terms=clarified_terms())).resolve("acme", "x")
    silent = RegistryPolicyResolver(DataUseGate(reg, purpose_terms=PurposeTerms.empty())).resolve("acme", "x")
    assert DataUse.QUALITY_EVALUATION in granted.permitted and DataUse.QUALITY_EVALUATION not in silent.permitted
    assert DataUse.RUNTIME_ADAPTIVE_LEARNING not in silent.permitted     # the engine alone would allow it; the purpose layer does not
    assert DataUse.MODEL_TRAINING not in granted.permitted


if __name__ == "__main__":       # regenerate the baseline (review the diff: it may only shrink)
    BASELINE.write_text(json.dumps(current_allowed(default_registry()), indent=1, sort_keys=True) + "\n")
