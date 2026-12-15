"""Provider data-use policy: schema, seed registry, deterministic enforcement and the ways around it.

Groups: conformance vectors (shared with context-runtime) · seed registry and drift · loader rules (what review status changes) ·
decide() properties · bypass attempts (tag stripping, derived data, unknown providers, MCP, laundering through another connector) ·
enforcement points (gate, agent gateway export, Sidekick model egress).
"""
from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agentic_os.integrations.business import (
    ConnectorCapabilityStatus, connector_capability, load_connector_capabilities, provider_capabilities)
from agentic_os.integrations.business import data_use as du
from agentic_os.integrations.business.data_use import (
    DataUseRequest, Label, LabelError, LegalReview, PolicyError, PolicyRegistry, Purpose, Tagged, Tri, UntaggedInputError,
    decide, derive, label_for, local_label, merge_labels, synthetic_label)
from agentic_os.integrations.business.data_use_gate import (
    DataUseCheck, DataUseDenied, DataUseEgressPolicy, DataUseGate, LineageStore)
from agentic_os.integrations.business.data_use_registry import (
    default_policy_path, default_registry, effective_connector_status, explain, known_capabilities, load_policy_registry, resolve_policy)

ROOT = Path(__file__).resolve().parent.parent
BUSINESS = ROOT / "agentic_os" / "integrations" / "business"
VECTORS = json.loads((Path(__file__).parent / "data" / "data_use_conformance.json").read_text())
CAUTHORISED = ("customer_authorised_connection", "internal_business_purpose_only")


# ── helpers ───────────────────────────────────────────────────────────────────────────────────────────
def policy_doc(**providers):
    return {"contract_version": du.SCHEMA, "providers": providers}


def dim(value, clause="clause", conf="CONFIRMED", **kw):
    return {"value": value, "clause": clause, "confidence": conf, **kw}


def reviewed(**data_use):
    return {"legal_review": "REVIEWED", "last_reviewed": "2026-12-01", "official_url": "https://example.test/t", "data_use": data_use}


def request_from_spec(reg: PolicyRegistry, spec: dict) -> DataUseRequest:
    """Build a DataUseRequest from a conformance-vector spec. Identical in context-runtime's test."""
    if spec["leaves"] is None:
        label = None
    elif not spec["leaves"]:
        label = local_label()
    else:
        parts = []
        for lf in spec["leaves"]:
            if "synthetic" in lf:
                parts.append(synthetic_label(lf["synthetic"]))
            else:
                parts.append(label_for(reg.resolve(lf["provider"], lf["capability"]), tenant=lf.get("tenant")))
        label = merge_labels(parts, derived=spec.get("derived", False))
        if spec.get("corrupt_seal"):
            label = replace(label, seal="sha256:00")
    return DataUseRequest(
        purpose=Purpose(spec["purpose"]), label=label, point="conformance", destination_kind=spec.get("destination_kind", ""),
        retention_class=spec.get("retention_class", "transient"), scope=spec.get("scope", "single_customer"), tenant=spec.get("tenant"),
        data_form=spec.get("data_form", "content"), conditions=frozenset(spec.get("conditions", ())), channel=spec.get("channel", "direct"),
        untagged=spec.get("untagged", "deny"), produces_derived=spec.get("produces_derived", False))


# ── 1. conformance vectors (the same file runs against context-runtime's copy of the engine) ───────────────
@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_conformance_vector(case):
    reg = PolicyRegistry.from_dict(VECTORS["registry"])
    d = decide(request_from_spec(reg, case["request"]), registry=reg)
    assert (d.allowed, d.code) == (case["allowed"], case["code"]), d.reason


def test_conformance_vectors_cover_every_decision_code_family():
    codes = {c["code"] for c in VECTORS["cases"]}
    for needed in ("ALLOW", "ALLOW_SYNTHETIC_EXEMPT", "ALLOW_NO_PROVIDER_DATA", "ALLOW_UNTAGGED_LOCAL", "DENY_UNTAGGED", "DENY_TAG_INTEGRITY",
                   "DENY_UNKNOWN_PROVIDER_OR_CAPABILITY", "DENY_DIMENSION_UNKNOWN", "DENY_DIMENSION_PROHIBITED", "DENY_CONDITIONS_UNMET",
                   "DENY_RETENTION_LIMIT", "DENY_BAD_REQUEST", "DENY_AGENT_NOT_REGISTERED", "DENY_METERING_NOT_ACKNOWLEDGED"):
        assert needed in codes


# ── 2. seed registry and drift against the connector capability registry ───────────────────────────────────
def test_every_connector_registry_provider_has_a_policy_entry_or_is_listed_unreviewed():
    """Drift guard: a provider added to connector_capabilities.yaml without a data_use entry fails here. Add it to provider_data_use.yaml
    (a reviewed block, or `providers_unreviewed` if its terms have not been read). Nothing is silently permitted in the meantime: an
    unlisted provider resolves to all-UNKNOWN and every gate denies it."""
    audit = load_connector_capabilities()
    reg = default_registry()
    ids = set(audit["providers"]) | set(audit.get("unsupported_priority_providers") or ())
    missing = sorted(p for p in ids if not reg.has_provider(p))
    assert not missing, f"providers with no data-use policy entry: {missing}"


def test_policy_providers_are_known_to_the_connector_registry_or_named_as_planned():
    audit = load_connector_capabilities()
    ids = set(audit["providers"]) | set(audit.get("unsupported_priority_providers") or ())
    planned_ahead_of_an_adapter = {"erpnext", "sap"}        # seeded from the 2026-12-12 research before a connector exists
    stray = set(default_registry().providers()) - ids - planned_ahead_of_an_adapter
    assert not stray, f"policy entries for providers the connector registry has never heard of: {sorted(stray)}"


def test_policy_capability_overrides_name_real_connector_capabilities():
    doc = yaml.safe_load(default_policy_path().read_text())
    known = known_capabilities()
    for provider, node in doc["providers"].items():
        for cap in (node.get("capabilities") or {}):
            assert cap in known.get(provider, set()), f"{provider}.{cap} is not a connector capability"


def test_every_capability_of_every_connector_provider_resolves_to_a_known_policy():
    reg = default_registry()
    for provider in load_connector_capabilities()["providers"]:
        for cap in provider_capabilities(provider):
            pol = reg.resolve(provider, cap.capability)
            assert pol.known and pol.provider == provider and pol.capability == cap.capability


def test_seed_entries_exist_for_the_requested_providers():
    reg = default_registry()
    for p in ("stripe", "quickbooks", "xero", "shopify", "hubspot", "slack", "salesforce", "sap", "microsoft_graph"):
        assert p in reg.providers() and reg.provider_policy(p).known
        assert reg.provider_policy(p).legal_review is LegalReview.UNREVIEWED
    assert reg.canonical_provider("Intuit") == "quickbooks" and reg.canonical_provider("microsoft") == "microsoft_graph"


def test_seed_rules_hold_for_every_entry():
    """UNREVIEWED seeds: never ALLOWED; every definite value cites a clause; CONFIRMED needs the official URL; UNCONFIRMED is never a
    PROHIBITED/ALLOWED claim about a provider's terms we only heard second-hand."""
    reg = default_registry()
    for p in reg.providers():
        pol = reg.provider_policy(p)
        if p in {"gmail", "google_calendar", "polar", "apollo", "klaviyo", "postiz", "ayrshare", "blotato", "whatsapp_business",
                 "whatsapp_waha", "web", "woocommerce", "zendesk", "freshdesk", "intercom", "twilio", "docusign", "google_contacts"}:
            assert all(d.value is Tri.UNKNOWN for _, d in pol.dimensions)
            continue
        assert pol.legal_review is LegalReview.UNREVIEWED and pol.last_reviewed
        for name, d in pol.dimensions:
            assert d.value is not Tri.ALLOWED, f"{p}.{name}"
            if d.value is not Tri.UNKNOWN:
                assert d.clause, f"{p}.{name} has no clause"
            if d.value is Tri.PROHIBITED:
                assert d.confidence.value == "CONFIRMED", f"{p}.{name} PROHIBITED on an UNCONFIRMED claim"
            if d.confidence.value == "CONFIRMED":
                assert pol.official_url, f"{p}.{name} CONFIRMED without an official_url"


def test_seed_values_follow_the_research_clauses():
    r = default_registry()
    assert r.provider_policy("sap").dim("operational_use").value is Tri.PROHIBITED
    assert "2.2.2" in r.provider_policy("sap").dim("operational_use").clause
    for p in ("xero", "shopify", "hubspot", "stripe"):
        assert r.provider_policy(p).dim("model_training_fine_tuning").value is Tri.PROHIBITED, p
    # Intuit's training wording was only seen second-hand: UNKNOWN (a denial), not a PROHIBITED claim
    q = r.provider_policy("quickbooks")
    assert q.dim("model_training_fine_tuning").value is Tri.UNKNOWN and q.dim("model_training_fine_tuning").confidence.value == "UNCONFIRMED"
    assert q.dim("cross_customer_learning").value is Tri.PROHIBITED
    # Slack's restrictions are secondary-source only: nothing is claimed PROHIBITED
    assert all(d.value is not Tri.PROHIBITED for _, d in r.provider_policy("slack").dimensions)
    st = r.provider_policy("stripe").agent_registration
    assert st.required.value == "NO" and st.for_channel("mcp").required.value == "YES" and st.for_channel("mcp").effective_date == "2027-01-11"
    sf = r.provider_policy("salesforce")
    assert sf.agent_registration.required.value == "YES" and sf.agent_registration.status.value == "UNAVAILABLE"
    assert sf.metered_api.mode.value == "PLANNED"
    assert {u.name: (u.amount, u.currency) for u in sf.metered_api.unit_costs} == {"standard_action": ("0.01", "USD"), "advanced_action": ("0.10", "USD")}
    assert {u.name for u in r.provider_policy("xero").metered_api.unit_costs} >= {"egress_overage"}


def test_nothing_seeded_lets_provider_data_reach_an_external_model_a_learning_store_or_a_training_set():
    """The headline guarantee for the seeded registry, checked end to end through the gate for every seeded provider/capability."""
    reg = default_registry()
    g = DataUseGate(reg)
    allconds = ("customer_authorised_connection", "application_purpose_only", "internal_business_purpose_only", "single_customer_scope",
                "destination_no_training", "destination_zero_retention", "written_agreement_with_recipient", "human_approved", "agent_registered",
                "metering_acknowledged", "provider_written_clarification")
    for provider in load_connector_capabilities()["providers"]:
        for cap in provider_capabilities(provider):
            t = g.tag(provider, cap.capability, {"x": 1})
            assert not g.check_model_egress(t, destination_kind="external_model", conditions=allconds).allowed, (provider, cap.capability)
            for kind in ("adaptive", "training", "pooling"):
                assert not g.check_learning(t, kind=kind, conditions=allconds).allowed, (provider, cap.capability, kind)
            assert not g.check_persist(t, retention_class="persistent", conditions=allconds).allowed, (provider, cap.capability)


def test_effective_connector_status_marks_prohibited_operational_use_as_policy_blocked():
    reg = load_policy_registry()
    assert effective_connector_status("sap", "anything") is ConnectorCapabilityStatus.UNKNOWN      # no adapter, no capability: not invented
    # an existing, verified capability keeps its status unless operational use is prohibited
    assert effective_connector_status("stripe", "billing.charge.find") is ConnectorCapabilityStatus.VERIFIED
    doc = policy_doc(stripe=reviewed(operational_use=dim("PROHIBITED")))
    blocked = PolicyRegistry.from_dict(doc, known_capabilities=known_capabilities())
    assert effective_connector_status("stripe", "billing.charge.find", registry=blocked) is ConnectorCapabilityStatus.POLICY_BLOCKED
    assert isinstance(reg, PolicyRegistry)


# ── 3. loader rules: what review status and confidence change ──────────────────────────────────────────────
def load(**providers):
    return PolicyRegistry.from_dict(policy_doc(**providers))


def test_allowed_needs_review_and_a_confirmed_clause():
    unreviewed = {"legal_review": "UNREVIEWED", "official_url": "https://x.test", "data_use": {"operational_use": dim("ALLOWED")}}
    with pytest.raises(PolicyError, match="ALLOWED needs REVIEWED"):
        load(p=unreviewed)
    with pytest.raises(PolicyError, match="CONFIRMED clause"):
        load(p=reviewed(operational_use=dim("ALLOWED", conf="UNCONFIRMED")))
    assert load(p=reviewed(operational_use=dim("ALLOWED"))).provider_policy("p").dim("operational_use").value is Tri.ALLOWED


def test_allowed_training_adaptive_and_cross_customer_need_the_providers_written_clarification():
    for d in ("model_training_fine_tuning", "runtime_adaptive_learning", "cross_customer_learning"):
        with pytest.raises(PolicyError, match="CLARIFIED_IN_WRITING"):
            load(p=reviewed(**{d: dim("ALLOWED")}))
        ok = {**reviewed(), "legal_review": "CLARIFIED_IN_WRITING", "data_use": {d: dim("ALLOWED")}}
        assert load(p=ok).provider_policy("p").dim(d).value is Tri.ALLOWED


def test_restricted_on_a_high_risk_dimension_is_not_honoured_until_reviewed():
    body = {"inference_with_external_models": dim("RESTRICTED", conditions=["destination_no_training"]),
            "operational_use": dim("RESTRICTED", conditions=["customer_authorised_connection"])}
    for review, honoured in (("UNREVIEWED", False), ("REVIEWED", True), ("CLARIFIED_IN_WRITING", True)):
        reg = load(p={"legal_review": review, "last_reviewed": "2026-12-01", "official_url": "https://x.test", "data_use": body})
        d = decide(DataUseRequest(Purpose.MODEL_INFERENCE, label_for(reg.resolve("p", "c")), destination_kind="external_model",
                                  conditions=frozenset({"destination_no_training", "customer_authorised_connection",
                                                        "written_agreement_with_recipient"})), registry=reg)
        # inference alone is not enough (disclosure is UNKNOWN), so look at the per-dimension finding instead
        f = next(x for x in d.findings if x.dimension == "inference_with_external_models")
        assert (f.verdict == "allow") is honoured, review
        assert f.effective == ("RESTRICTED" if honoured else "UNKNOWN")


def test_review_status_never_relaxes_a_prohibition():
    for review in ("UNREVIEWED", "REVIEWED", "CLARIFIED_IN_WRITING"):
        reg = load(p={"legal_review": review, "last_reviewed": "2026-12-01", "official_url": "https://x.test",
                      "data_use": {"operational_use": dim("PROHIBITED")}})
        d = decide(DataUseRequest(Purpose.INVOKE, label_for(reg.resolve("p", "c"))), registry=reg)
        assert not d.allowed and d.code == "DENY_DIMENSION_PROHIBITED"


@pytest.mark.parametrize("node,msg", [
    ({"data_use": {"operational_use": {"value": "RESTRICTED", "clause": "c"}}}, "RESTRICTED must name"),
    ({"data_use": {"operational_use": {"value": "RESTRICTED", "conditions": ["made_up"], "clause": "c"}}}, "unknown condition"),
    ({"data_use": {"operational_use": {"value": "PROHIBITED"}}}, "must cite a clause"),
    ({"data_use": {"operational_use": {"value": "UNKNOWN", "confidence": "CONFIRMED"}}}, "needs the provider's official_url"),
    ({"data_use": {"bogus_dimension": {"value": "UNKNOWN"}}}, "unknown dimension"),
    ({"data_use": {"operational_use": {"value": "MAYBE"}}}, "not one of"),
    ({"data_use": {"operational_use": {"value": "UNKNOWN", "max_retention_class": "session"}}}, "belongs to retention"),
    ({"data_use": {"retention_persistent_copy": {"value": "RESTRICTED", "max_retention_class": "forever", "clause": "c"}}}, "max_retention_class"),
    ({"legal_review": "REVIEWED"}, "requires last_reviewed"),
    ({"last_reviewed": "yesterday"}, "YYYY-MM-DD"),
    ({"surprise": 1}, "unknown keys"),
    ({"legal_review": "APPROVED"}, "not one of"),
])
def test_malformed_policy_fails_at_load_not_at_decision_time(node, msg):
    with pytest.raises(PolicyError, match=msg):
        load(p=node)


def test_allowed_cannot_carry_conditions():
    with pytest.raises(PolicyError, match="cannot carry conditions"):
        load(p=reviewed(operational_use=dim("ALLOWED", conditions=["human_approved"])))


def test_wrong_contract_version_and_dangling_alias_fail_loudly():
    with pytest.raises(PolicyError):
        PolicyRegistry.from_dict({"contract_version": "other/v9", "providers": {}})
    with pytest.raises(PolicyError, match="alias"):
        PolicyRegistry.from_dict({**policy_doc(), "aliases": {"x": "missing"}})


def test_yaml_no_is_a_boolean_trap_the_loader_understands():
    reg = load(p={"agent_registration": yaml.safe_load("required: no\nstatus: NOT_APPLICABLE")})
    assert reg.provider_policy("p").agent_registration.required.value == "NO"


def test_capability_block_can_only_tighten_its_provider_block():
    reg = load(p={**reviewed(operational_use=dim("ALLOWED"), derived_aggregated_data=dim("ALLOWED")),
                  "capabilities": {"c.tight": {"data_use": {"operational_use": dim("PROHIBITED", clause="cap clause")}},
                                   "c.try_loosen": {"data_use": {"operational_use": dim("ALLOWED")}}}})
    assert reg.resolve("p", "c.tight").dim("operational_use").value is Tri.PROHIBITED
    assert reg.resolve("p", "c.try_loosen").dim("operational_use").value is Tri.ALLOWED
    # a capability cannot loosen what the provider block prohibits
    reg2 = load(p={**reviewed(operational_use=dim("PROHIBITED")),
                   "capabilities": {"c": {"data_use": {"operational_use": dim("ALLOWED")}}}})
    assert reg2.resolve("p", "c").dim("operational_use").value is Tri.PROHIBITED
    # and an UNKNOWN provider dimension stays UNKNOWN
    reg3 = load(p={**reviewed(), "capabilities": {"c": {"data_use": {"operational_use": dim("ALLOWED")}}}})
    assert reg3.resolve("p", "c").dim("operational_use").value is Tri.UNKNOWN


def test_capability_loosening_needs_its_own_review():
    base = reviewed(operational_use=dim("PROHIBITED"))
    with pytest.raises(PolicyError, match="loosen requires"):
        load(p={**base, "capabilities": {"c": {"loosen": True, "data_use": {"operational_use": dim("ALLOWED")}}}})
    with pytest.raises(PolicyError, match="loosen requires"):
        load(p={**base, "capabilities": {"c": {"loosen": True, "legal_review": "UNREVIEWED", "data_use": {"operational_use": dim("ALLOWED")}}}})
    ok = load(p={**base, "capabilities": {"c": {"loosen": True, "legal_review": "REVIEWED", "last_reviewed": "2026-12-05",
                                                "data_use": {"operational_use": dim("ALLOWED")}}}})
    assert ok.resolve("p", "c").dim("operational_use").value is Tri.ALLOWED
    assert ok.resolve("p", "other").dim("operational_use").value is Tri.PROHIBITED       # the loosening is that capability's alone


def test_equal_restricted_blocks_merge_their_conditions_and_lowest_retention_limit():
    reg = load(p={**reviewed(operational_use=dim("RESTRICTED", conditions=["human_approved"]),
                             retention_persistent_copy=dim("RESTRICTED", max_retention_class="cache")),
                  "capabilities": {"c": {"data_use": {"operational_use": dim("RESTRICTED", conditions=["application_purpose_only"]),
                                                      "retention_persistent_copy": dim("RESTRICTED", max_retention_class="session")}}}})
    p = reg.resolve("p", "c")
    assert set(p.dim("operational_use").conditions) == {"human_approved", "application_purpose_only"}
    assert p.dim("retention_persistent_copy").max_retention_class == "session"


def test_unknown_capability_resolves_unknown_when_the_connector_registry_is_supplied():
    reg = PolicyRegistry.from_dict(policy_doc(p=reviewed(operational_use=dim("ALLOWED"))), known_capabilities={"p": {"a.read"}})
    assert reg.resolve("p", "a.read").known
    assert not reg.resolve("p", "a.write").known and "capability registry" in reg.resolve("p", "a.write").unknown_reason
    assert not reg.resolve("p", "").known and not reg.resolve("zz", "a.read").known


# ── 4. decide(): determinism and shape ─────────────────────────────────────────────────────────────────────
def test_decide_is_deterministic_and_its_receipt_is_plain_json():
    g = DataUseGate()
    t = g.tag("stripe", "billing.charge.find", {"id": "ch_1", "amount": 100})
    ds = [g.check_model_egress(t, destination_kind="external_model", conditions=CAUTHORISED) for _ in range(3)]
    assert len({d.decision_id for d in ds}) == 1 and len({d.reason for d in ds}) == 1
    r = ds[0].receipt()
    assert json.loads(json.dumps(r)) == r and r["schema"] == "data-use-decision/v1"
    assert "ch_1" not in json.dumps(r) and "100" not in r["reason"]          # no provider content in a receipt


def test_the_engine_module_has_no_clock_randomness_network_filesystem_or_model_imports():
    tree = ast.parse((BUSINESS / "data_use.py").read_text())
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert imported <= {"__future__", "enum", "hashlib", "hmac", "json", "dataclasses", "typing", "re"}, imported
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"time", "datetime", "random", "uuid", "open", "environ", "getenv", "socket", "urlopen", "requests", "input"}, names


def test_every_denial_names_what_was_denied_and_the_clause():
    g = DataUseGate()
    d = g.check_model_egress(g.tag("shopify", "no.such.capability", {}), destination_kind="external_model")
    assert not d.allowed and d.code == "DENY_UNKNOWN_PROVIDER_OR_CAPABILITY" and "capability registry" in d.reason
    d = g.check_learning(g.tag("stripe", "billing.charge.find", {}), kind="training")
    assert not d.allowed and d.clause_ref.startswith("SSA §4.7(e)") and "model_training_fine_tuning" in d.reason
    d = g.check_learning(g.tag("slack", "chat.message.read", {}), kind="training")        # UNKNOWN, no clause to cite: says so
    assert not d.allowed and d.code == "DENY_DIMENSION_UNKNOWN" and d.clause_ref == "no clause recorded (policy UNKNOWN)"


def test_explain_is_one_readable_line():
    d = DataUseGate().check_invoke("nope", "x")
    line = explain(d)
    assert line.startswith("denied [DENY_UNKNOWN_PROVIDER_OR_CAPABILITY]") and "\n" not in line


# ── 5. bypass attempts ───────────────────────────────────────────────────────────────────────────────────
def test_tag_stripping_via_export_is_caught_on_both_sides():
    g = DataUseGate()
    t = g.tag("stripe", "billing.charge.find", {"id": "ch_1"})
    env = g.export(t, destination_kind="customer_system", destination_id="xero", conditions=CAUTHORISED)
    assert env["_data_use"]["leaves"][0]["policy"]["provider"] == "stripe"        # the label travels with the export
    # 1. the receiving side drops the label and passes the bare data on: it is untagged and denied at every gate
    bare = env["data"]
    for call in (lambda: g.check_model_egress(bare, destination_kind="external_model", conditions=CAUTHORISED),
                 lambda: g.check_learning(bare, kind="adaptive"),
                 lambda: g.check_persist(bare, retention_class="persistent"),
                 lambda: g.check_export(bare, destination_kind="third_party_system")):
        d = call()
        assert not d.allowed and d.code == "DENY_UNTAGGED"
    # 2. the receiving side asks for the envelope back without its label
    with pytest.raises(LabelError, match="stripped"):
        g.import_envelope({"data": bare})
    # 3. export of a bare value never produces an envelope
    with pytest.raises(DataUseDenied):
        g.export(bare, destination_kind="customer_system", conditions=CAUTHORISED)


def test_export_refuses_a_bare_value_even_where_untagged_is_otherwise_allowed():
    g = DataUseGate(untagged="allow")
    with pytest.raises(LabelError, match="needs a Tagged value"):
        g.export({"id": "x"}, destination_kind="customer_system")


def test_a_forged_or_edited_label_is_refused_when_a_seal_key_is_configured():
    g = DataUseGate(seal_key=b"k" * 32)
    t = g.tag("stripe", "billing.charge.find", {"id": "ch_1"})
    env = g.export(t, destination_kind="customer_system", destination_id="xero", conditions=CAUTHORISED)
    assert g.import_envelope(env).value == {"id": "ch_1"}
    # edit: pretend the data is synthetic
    forged = json.loads(json.dumps(env))
    forged["_data_use"]["leaves"] = [{"policy": None, "synthetic": True, "generator": "me", "tenant": None, "refs": [], "via": []}]
    with pytest.raises(LabelError, match="integrity"):
        g.import_envelope(forged)
    # edit: relax a dimension in the frozen policy snapshot
    relaxed = json.loads(json.dumps(env))
    relaxed["_data_use"]["leaves"][0]["policy"]["dimensions"]["model_training_fine_tuning"]["value"] = "ALLOWED"
    with pytest.raises(LabelError, match="integrity"):
        g.import_envelope(relaxed)
    # re-seal with the wrong key
    other = DataUseGate(seal_key=b"z" * 32)
    wrong = Label.from_dict(forged["_data_use"]).sealed(b"z" * 32)
    assert not g.check_export(Tagged("x", wrong), destination_kind="customer_system", conditions=CAUTHORISED).allowed
    assert g.check_export(Tagged("x", wrong), destination_kind="customer_system", conditions=CAUTHORISED).code == "DENY_TAG_INTEGRITY"
    assert other.check_export(Tagged("x", wrong), destination_kind="customer_system").code != "DENY_TAG_INTEGRITY"


def test_unkeyed_seal_catches_accidental_edits_only_and_the_limit_is_stated():
    g = DataUseGate()                                              # no key: consistency check, not tamper-proof
    t = g.tag("stripe", "billing.charge.find", {})
    edited = replace(t.label, derived=True)                        # edited without re-sealing
    assert g.check_export(Tagged({}, edited), destination_kind="customer_system", conditions=CAUTHORISED).code == "DENY_TAG_INTEGRITY"
    assert "not tamper-proof" in du.Label.verify.__doc__


def test_synthetic_needs_a_named_generator_and_only_exempts_what_is_entirely_synthetic():
    g = DataUseGate()
    with pytest.raises(LabelError):
        g.synthetic({}, generator="  ")
    s = g.synthetic({"n": 1}, generator="fixture-gen")
    real = g.tag("xero", "x", {})
    assert g.check_learning(s, kind="training").allowed and g.check_learning(s, kind="training").synthetic_exempt
    mixed = g.derive({"n": 2}, s, real, transform="join")
    d = g.check_learning(mixed, kind="training")
    assert not d.allowed and not d.synthetic_exempt
    assert "synthetic_note" in g.check_learning(s, kind="pooling").receipt()
    assert "synthetic_note" not in d.receipt()


def test_derived_data_inherits_the_strictest_restriction_of_every_input():
    reg = PolicyRegistry.from_dict(policy_doc(
        lax=reviewed(operational_use=dim("ALLOWED"), derived_aggregated_data=dim("ALLOWED"), retention_persistent_copy=dim("ALLOWED"),
                     inference_with_external_models=dim("ALLOWED"), external_model_provider_disclosure=dim("ALLOWED")),
        strict=reviewed(operational_use=dim("ALLOWED"), derived_aggregated_data=dim("ALLOWED"), retention_persistent_copy=dim("ALLOWED"),
                        inference_with_external_models=dim("PROHIBITED", clause="no hosted LLMs"),
                        external_model_provider_disclosure=dim("ALLOWED"))))
    g = DataUseGate(reg)
    a, b = g.tag("lax", "c", {"a": 1}), g.tag("strict", "c", {"b": 2})
    assert g.check_model_egress(a, destination_kind="external_model").allowed
    total = g.derive(3, a, b, transform="sum")
    assert total.label.derived and {lf.provider for lf in total.label.leaves} == {"lax", "strict"}
    d = g.check_model_egress(total, destination_kind="external_model")
    assert not d.allowed and "strict" in d.reason and d.clause_ref == "no hosted LLMs"
    # a second, third transformation does not shake it off
    again = g.derive({"mean": 1.5}, g.derive([1, 2], total, transform="sample"), g.local("constant"), transform="mean")
    assert not g.check_model_egress(again, destination_kind="external_model").allowed
    assert again.label.transforms == ("sum", "sample", "mean")


def test_aggregating_across_customers_needs_cross_customer_rights():
    g = DataUseGate(PolicyRegistry.from_dict(policy_doc(p=reviewed(
        operational_use=dim("ALLOWED"), derived_aggregated_data=dim("ALLOWED"), retention_persistent_copy=dim("ALLOWED"),
        cross_customer_learning=dim("UNKNOWN")))))
    a = g.tag("p", "c", 1, tenant="cust-a")
    b = g.tag("p", "c", 2, tenant="cust-b")
    pooled = g.derive(3, a, b, transform="sum")
    assert pooled.label.tenants == frozenset({"cust-a", "cust-b"})
    assert g.check_persist(pooled, retention_class="persistent").allowed                    # persistence on its own is allowed
    d = g.check_export(pooled, destination_kind="customer_system", scope="cross_customer")
    assert not d.allowed and d.denials[0].dimension == "cross_customer_learning"
    # one customer's data on its own passes
    assert g.check_export(a, destination_kind="customer_system").allowed


def test_a_bare_input_to_derive_is_refused_so_a_stripped_tag_cannot_be_laundered_through_a_computation():
    g = DataUseGate()
    t = g.tag("stripe", "billing.charge.find", {"n": 1})
    stripped = t.value
    with pytest.raises(UntaggedInputError):
        g.derive(5, t, stripped, transform="sum")
    with pytest.raises(UntaggedInputError):
        g.derive(5, stripped, transform="copy")
    with pytest.raises(UntaggedInputError):
        du.derive(5, transform="nothing")
    with pytest.raises(LabelError):
        g.derive(5, t, transform=" ")
    # data with genuinely no provider is declared, not defaulted
    assert g.derive(5, t, g.local(2), transform="sum").label.leaves == t.label.leaves


def test_a_collection_with_one_bare_member_is_untagged_unless_the_gate_allows_untagged():
    g = DataUseGate()
    t = g.tag("stripe", "billing.charge.find", {})
    assert g.check_export([t, {"bare": 1}], destination_kind="customer_system", conditions=CAUTHORISED).code == "DENY_UNTAGGED"
    assert g.check_export([t, t], destination_kind="customer_system", conditions=CAUTHORISED).allowed
    lenient = DataUseGate(untagged="allow")
    t2 = lenient.tag("sap", "x", {})
    d = lenient.check_export([t2, {"bare": 1}], destination_kind="customer_system", conditions=CAUTHORISED)
    assert not d.allowed                                    # the tagged member is still judged: leniency never covers it


@pytest.mark.parametrize("provider,capability", [
    ("nope", "billing.charge.find"), ("stripe", "billing.wire.send"), ("stripe", ""), ("", "billing.charge.find"), ("stripe", "Billing.Charge.Find"),
    ("stripe/../sap", "billing.charge.find"), (None, None)])
def test_unknown_provider_or_capability_is_denied_everywhere_and_the_reason_is_recorded(provider, capability):
    g = DataUseGate()
    t = g.tag(provider or "", capability or "", {"x": 1})
    for d in (g.check_model_egress(t, destination_kind="in_boundary_model"), g.check_export(t, destination_kind="customer_system"),
              g.check_persist(t, retention_class="session"), g.check_learning(t, kind="adaptive"), g.check_telemetry(t), g.check_invoke(provider or "", capability or "")):
        assert not d.allowed and d.code == "DENY_UNKNOWN_PROVIDER_OR_CAPABILITY" and d.reason
    assert all(r["allowed"] is False for r in g.receipts) and len(g.receipts) == 6


def test_provider_names_are_normalised_so_a_spelling_cannot_pick_a_laxer_entry_but_nothing_new_appears():
    reg = default_registry()
    assert reg.resolve(" STRIPE ", "billing.charge.find").provider == "stripe"
    assert reg.resolve("Intuit", "x").provider == "quickbooks"
    assert not reg.resolve("stripe-", "billing.charge.find").known and not reg.resolve("str1pe", "billing.charge.find").known


def test_policy_tightened_after_tagging_applies_to_data_already_labelled():
    lax = PolicyRegistry.from_dict(policy_doc(p=reviewed(operational_use=dim("ALLOWED"))))
    strict = PolicyRegistry.from_dict(policy_doc(p=reviewed(operational_use=dim("PROHIBITED", clause="new clause"))))
    t = DataUseGate(lax).tag("p", "c", {})
    assert DataUseGate(lax).check_export(t, destination_kind="customer_system").allowed
    d = DataUseGate(strict).check_export(t, destination_kind="customer_system")
    assert not d.allowed and d.clause_ref == "new clause"
    # and a provider removed from the registry altogether denies what it had labelled
    gone = PolicyRegistry.from_dict(policy_doc())
    assert DataUseGate(gone).check_export(t, destination_kind="customer_system").code == "DENY_UNKNOWN_PROVIDER_OR_CAPABILITY"


def test_a_label_that_claims_to_be_known_cannot_outvote_the_registry_that_does_not_know_it():
    fake_pol = replace(du.unknown_policy("evil", "c"), known=True,
                       dimensions=tuple((k, du.DimensionPolicy(Tri.RESTRICTED, ("human_approved",), None, "x", du.Confidence.CONFIRMED))
                                        for k in du.DIMENSIONS))
    t = Tagged({}, label_for(fake_pol))
    d = DataUseGate().check_export(t, destination_kind="customer_system", conditions=["human_approved"])
    assert not d.allowed and d.code == "DENY_UNKNOWN_PROVIDER_OR_CAPABILITY"


def test_data_taken_round_trip_through_another_connector_keeps_its_restrictions():
    """Stripe data is written into Xero as a customer-system export. Reading that object back from Xero is not a clean slate."""
    lin = LineageStore()
    g = DataUseGate(lineage=lin)
    charge = g.tag("stripe", "billing.charge.find", {"id": "ch_1", "amount": 100})
    g.export(charge, destination_kind="customer_system", destination_id="xero", conditions=CAUTHORISED, object_ref="inv-42")
    back = g.tag("xero", "accounting.invoice.read", {"id": "inv-42"}, object_ref="inv-42")
    assert {lf.provider for lf in back.label.leaves} == {"xero", "stripe"} and back.label.derived
    assert "lineage" in back.label.transforms
    d = g.check_learning(back, kind="training")
    assert not d.allowed and any(f.provider == "stripe" and f.code == "DIMENSION_PROHIBITED" for f in d.findings)
    # control: an invoice with no stripe lineage carries only xero's policy
    clean = g.tag("xero", "accounting.invoice.read", {"id": "inv-99"}, object_ref="inv-99")
    assert {lf.provider for lf in clean.label.leaves} == {"xero"}


def test_lineage_can_be_persisted_as_ids_and_policies_never_content(tmp_path):
    path = tmp_path / "lineage.jsonl"
    g = DataUseGate(lineage=LineageStore(str(path)))
    g.export(g.tag("stripe", "billing.charge.find", {"secret": "4242424242424242"}), destination_kind="customer_system", destination_id="xero",
             conditions=CAUTHORISED, object_ref="inv-1")
    text = path.read_text()
    assert "4242" not in text and json.loads(text.splitlines()[0])["object_ref"] == "inv-1"


def test_mcp_originated_data_is_held_to_the_providers_policy_and_cannot_be_laundered():
    """A fake MCP server returns provider data. The bridge (built later) tags it with provider+capability; here a stand-in does."""
    class FakeMcpServer:
        name = "fake-accounting"

        def call(self, tool, **args):
            return {"tool": tool, "rows": [{"id": 1, "total": 10}]}

    mcp, g = FakeMcpServer(), DataUseGate()
    raw = mcp.call("list_invoices")
    # a tool the bridge cannot resolve to a provider+capability is all-UNKNOWN
    unresolved = g.tag_mcp(mcp.name, "unknown-vendor", "list_invoices", raw)
    assert not g.check_model_egress(unresolved, destination_kind="in_boundary_model").allowed
    # a tool that resolves to a real provider carries that provider's policy, plus the hop
    tagged = g.tag_mcp(mcp.name, "stripe", "billing.charge.find", raw)
    assert tagged.label.leaves[0].via == ("mcp:fake-accounting", "channel:mcp")
    assert not g.check_model_egress(tagged, destination_kind="external_model", conditions=CAUTHORISED).allowed
    assert not g.check_learning(tagged, kind="adaptive").allowed
    # the MCP channel's agent registration requirement is enforced on the call itself
    inv = g.check_invoke("stripe", "billing.charge.find", channel="mcp", conditions=CAUTHORISED)
    assert not inv.allowed and any(f.code == "AGENT_NOT_REGISTERED" for f in inv.findings)
    # untagged MCP output (the bridge forgot to tag, or stripped it) is denied
    assert g.check_export(raw, destination_kind="customer_system").code == "DENY_UNTAGGED"
    # and an MCP result cannot pass through a second MCP server clean: the second hop derives from the first
    second = g.derive({"summary": "2 rows"}, tagged, transform="summarise-via-mcp:other")
    assert not g.check_learning(second, kind="adaptive").allowed and second.label.derived


def test_mcp_data_cannot_reach_an_external_agent_through_the_gateway_without_the_policy_agreeing():
    from agentic_os.agent_gateway.contracts import EgressAction

    permissive = PolicyRegistry.from_dict(policy_doc(
        ok=reviewed(operational_use=dim("ALLOWED"), retention_persistent_copy=dim("ALLOWED"))))
    g = DataUseGate(permissive)
    pol = DataUseEgressPolicy(g, conditions=CAUTHORISED)
    manifest, principal = SimpleNamespace(name="sources.search", provider="ok"), SimpleNamespace(client_id="agent-x")
    tagged = g.tag_mcp("srv", "ok", "c.read", {"id": "ch_1"})
    action, out, rules = pol.decide(tagged, (), principal, manifest)
    assert action is EgressAction.ALLOW and out == {"id": "ch_1"} and rules and rules[0].startswith("data-use:")
    # a stripped value from a capability that names a registered provider is withheld
    action, out, rules = pol.decide({"id": "ch_1"}, (), principal, manifest)
    assert action is EgressAction.DENY and out is None and rules == ("data-use:DENY_UNTAGGED",)
    # the shipped registry: stripe's retention is UNKNOWN, so a copy in an outside agent's hands is denied; SAP is denied outright
    real = DataUseGate()
    rp = DataUseEgressPolicy(real, conditions=CAUTHORISED)
    stripe = real.tag_mcp("srv", "stripe", "billing.charge.find", {"id": "ch_1"})
    assert rp.decide(stripe, (), principal, SimpleNamespace(name="n", provider="stripe"))[0] is EgressAction.DENY
    assert rp.decide(real.tag("sap", "x", {"id": 1}), (), principal, SimpleNamespace(name="n", provider="sap"))[0] is EgressAction.DENY
    # an internal capability (no registered provider) is passed to the inner policy unchanged
    assert pol.decide({"n": 1}, (), principal, SimpleNamespace(name="n", provider="books"))[0] is EgressAction.ALLOW
    # the inner policy still runs after an allow
    inner = SimpleNamespace(decide=lambda o, c, p, m: (EgressAction.REDACT, {"redacted": True}, ("inner",)))
    action, out, rules = DataUseEgressPolicy(g, inner, conditions=CAUTHORISED).decide(tagged, (), principal, manifest)
    assert action is EgressAction.REDACT and out == {"redacted": True} and rules[-1] == "inner"


def test_telemetry_cannot_be_used_to_move_content():
    g = DataUseGate(PolicyRegistry.from_dict(policy_doc(p=reviewed(operational_use=dim("ALLOWED")))))
    t = g.tag("p", "c", {"secret": 1})
    assert g.check_telemetry(t).allowed                                    # counts and latencies about a use are operational
    d = decide(DataUseRequest(Purpose.TELEMETRY, t.label, data_form="content"), registry=g.registry)
    assert not d.allowed and d.code == "DENY_BAD_REQUEST"                  # the same record carrying content is a RETAIN or EXPORT
    strict = DataUseGate()
    assert not strict.check_telemetry(strict.tag("stripe", "billing.charge.find", {})).allowed     # operational use still has its conditions


def test_a_decision_without_a_named_destination_never_defaults_to_allow():
    g = DataUseGate(PolicyRegistry.from_dict(policy_doc(p=reviewed(operational_use=dim("ALLOWED")))))
    t = g.tag("p", "c", 1)
    assert g.check_model_egress(t, destination_kind="").code == "DENY_BAD_REQUEST"
    assert g.check_export(t, destination_kind="").code == "DENY_BAD_REQUEST"
    assert g.check_persist(t, retention_class="").code == "DENY_BAD_REQUEST"


def test_labels_survive_a_json_round_trip_with_their_seal_and_cannot_be_rebuilt_from_a_partial_dict():
    g = DataUseGate(seal_key=b"s" * 16)
    t = g.derive(1, g.tag("stripe", "billing.charge.find", 1), g.synthetic(2, generator="g"), transform="t")
    back = Label.from_dict(json.loads(json.dumps(t.label.to_dict())))
    assert back == t.label and back.verify(b"s" * 16)
    with pytest.raises(LabelError):
        Label.from_dict({"nothing": 1})
    with pytest.raises(LabelError):
        Label.from_dict({"leaves": [{"policy": {"dimensions": {"not_a_dimension": {}}}}]})


# ── 6. enforcement points ────────────────────────────────────────────────────────────────────────────────
def test_gate_records_a_receipt_for_every_decision_and_calls_the_sink():
    seen = []
    g = DataUseGate(sink=seen.append)
    t = g.tag("stripe", "billing.charge.find", {})
    g.check_model_egress(t, destination_kind="external_model", destination_id="bedrock")
    g.check_learning(g.synthetic(1, generator="g"), kind="training")
    assert [r["purpose"] for r in seen] == ["MODEL_INFERENCE", "TRAINING"] and seen == g.receipts
    assert seen[0]["allowed"] is False and seen[0]["reason"] and seen[1]["synthetic_exempt"] is True
    with pytest.raises(DataUseDenied) as e:
        g.require(g.check_learning(t, kind="training"))
    assert e.value.decision.code == "DENY_DIMENSION_PROHIBITED" and "SSA" in e.value.decision.clause_ref


def test_learning_kinds_map_to_distinct_dimensions():
    reg = PolicyRegistry.from_dict(policy_doc(p={
        **reviewed(operational_use=dim("ALLOWED"), derived_aggregated_data=dim("ALLOWED"), retention_persistent_copy=dim("ALLOWED"),
                   runtime_adaptive_learning=dim("PROHIBITED", clause="adaptive no"), model_training_fine_tuning=dim("UNKNOWN"),
                   cross_customer_learning=dim("PROHIBITED", clause="pool no"))}))
    g = DataUseGate(reg)
    t = g.tag("p", "c", 1, tenant="a")
    assert g.check_learning(t, kind="adaptive").denials[0].dimension == "runtime_adaptive_learning"
    assert g.check_learning(t, kind="training").denials[0].dimension == "model_training_fine_tuning"
    assert g.check_learning(t, kind="pooling").denials[0].dimension == "cross_customer_learning"
    # customer-specific optimisation is adaptive learning within one customer: it does not need cross-customer rights
    assert "cross_customer_learning" not in {f.dimension for f in g.check_learning(t, kind="adaptive").findings}
    assert "cross_customer_learning" in {f.dimension for f in g.check_learning(t, kind="adaptive", scope="cross_customer").findings}
    with pytest.raises(ValueError):
        g.check_learning(t, kind="fine-tune")


def test_sidekick_model_egress_asks_the_providers_terms_on_top_of_the_persons_authorization(tmp_path):
    from agentic_os.model_egress import ModelEgress

    g = DataUseGate()
    stripe = g.tag("stripe", "billing.charge.find", {"id": "ch_1"})
    synthetic = g.synthetic({"id": "fx"}, generator="fixture")
    outside = ModelEgress(tmp_path / "out", in_boundary=lambda u: False)
    outside.authorize("https://models.example.test/v1", categories=["app_state"], allow_external=True)
    assert outside.decide(["app_state"]).permitted                                                   # the person said yes
    refused = outside.decide(["app_state"], data_use=DataUseCheck(g, stripe, CAUTHORISED))           # the provider's terms say no
    assert not refused.permitted and "terms" in refused.reason and "inference_with_external_models" in refused.reason
    assert outside.decide(["app_state"], data_use=DataUseCheck(g, synthetic)).permitted             # synthetic is exempt
    assert not outside.decide(["app_state"], data_use=DataUseCheck(g, {"id": "stripped"})).permitted  # a stripped tag is refused
    inside = ModelEgress(tmp_path / "in", in_boundary=lambda u: True)
    inside.authorize("http://127.0.0.1:9/v1", categories=["app_state"])
    assert inside.decide(["app_state"], data_use=DataUseCheck(g, stripe, CAUTHORISED)).permitted    # in-boundary: operational use only
    assert not inside.decide(["app_state"], data_use=DataUseCheck(g, stripe)).permitted             # ...and its condition still has to be met


def test_modelegress_without_data_use_is_unchanged(tmp_path):
    from agentic_os.model_egress import ModelEgress

    e = ModelEgress(tmp_path, in_boundary=lambda u: True)
    assert not e.decide(["app_state"]).permitted
    e.authorize("http://127.0.0.1:9/v1", categories=["app_state"])
    assert e.decide(["app_state"]).permitted


def test_public_package_exports_the_policy_api():
    import agentic_os.integrations.business as b
    for name in ("decide", "derive", "Tagged", "DataUseGate", "DataUseEgressPolicy", "resolve_policy", "data_use_registry", "LineageStore"):
        assert hasattr(b, name) and name in b.__all__
    assert connector_capability("stripe", "billing.charge.find").status is ConnectorCapabilityStatus.VERIFIED   # existing registry untouched


def test_existing_connector_registry_semantics_are_unchanged_by_the_policy_layer():
    assert connector_capability("salesforce", "crm.opportunity.read").status in (ConnectorCapabilityStatus.UNSUPPORTED, ConnectorCapabilityStatus.UNKNOWN)
    assert resolve_policy("salesforce", "crm.opportunity.read").known is False


def test_a_forged_label_cannot_be_laundered_by_merging_it_with_a_genuine_one():
    """Merging re-seals; so every input is verified first, or a bad seal would be washed clean by derive() or a collection."""
    g = DataUseGate(seal_key=b"k" * 32)
    genuine = g.tag("stripe", "billing.charge.find", {"id": 1})
    forged = Tagged({"id": 2}, Label((du.Leaf(policy=None, synthetic=True, generator="me"),)).sealed(b"other-key-000000000000000000000"))
    with pytest.raises(LabelError, match="integrity"):
        g.derive(3, genuine, forged, transform="sum")
    d = g.check_export([genuine, forged], destination_kind="customer_system", conditions=CAUTHORISED)
    assert not d.allowed and d.code == "DENY_TAG_INTEGRITY"
    with pytest.raises(LabelError):
        du.collect([genuine, forged], key=b"k" * 32)


def test_lineage_whose_seal_fails_leaves_the_data_unverifiable_so_every_gate_denies_it():
    lin = LineageStore()
    g = DataUseGate(seal_key=b"k" * 32, lineage=lin)
    lin.record("xero", "inv-1", Label((du.Leaf(policy=None, synthetic=True, generator="x"),)).sealed(None))      # unkeyed seal: wrong
    back = g.tag("xero", "accounting.invoice.read", {}, object_ref="inv-1")
    assert not g.check_export(back, destination_kind="customer_system", conditions=CAUTHORISED).allowed
    assert g.check_export(back, destination_kind="customer_system", conditions=CAUTHORISED).code == "DENY_TAG_INTEGRITY"


@pytest.mark.parametrize("junk", [{"leaves": "garbage"}, {"leaves": [1, 2]}, {"leaves": [{"policy": "x"}]}, {"leaves": None}, "text", 7, []])
def test_a_malformed_label_is_a_label_error_never_a_crash_or_a_pass(junk):
    with pytest.raises(LabelError):
        Label.from_dict(junk)


# The engine is one file kept byte-identical in agentic-os (agentic_os/integrations/business/data_use.py) and context-runtime
# (context_runtime/policy/data_use.py). Change both together and update this pin in both repos' tests.
ENGINE_SHA256 = "c1208edaa9c4f3e7c2fc48044970c87e8c872a0ed2ccf3fa5b838be905864fcb"


def test_the_engine_file_is_the_one_both_repositories_pin():
    import hashlib
    assert hashlib.sha256((BUSINESS / "data_use.py").read_bytes()).hexdigest() == ENGINE_SHA256, "data_use.py changed: update the sibling copy and both pins"


def test_tag_run_labels_every_step_of_a_governed_mission_run_at_the_point_provider_data_enters():
    from agentic_os.integrations.execution import MissionRun, StepRun

    run = MissionRun("h", (StepRun("billing.charge.find", "stripe", 1, True, provider_object_id="ch_1", data={"id": "ch_1"}),
                           StepRun("chat.message.send", "slack", 3, True, data={}, write=True),
                           StepRun("x.y", "mystery", 1, True, data={"a": 1})))
    g = DataUseGate()
    tagged = g.tag_run(run, tenant="cust-a")
    assert [t.label.leaves[0].provider for t in tagged] == ["stripe", "slack", "mystery"]
    assert tagged[0].label.leaves[0].refs == ("ch_1",) and tagged[0].label.leaves[0].tenant == "cust-a"
    assert [g.check_learning(t, kind="adaptive").allowed for t in tagged] == [False, False, False]
    assert g.check_export(tagged[2], destination_kind="customer_system").code == "DENY_UNKNOWN_PROVIDER_OR_CAPABILITY"


def test_a_transient_classed_export_to_a_third_party_is_judged_as_a_persistent_copy():
    """The gateway export policy declares a transient class; a copy handed to an outside party is not transient."""
    from agentic_os.agent_gateway.contracts import EgressAction

    for value, expected in (("PROHIBITED", "DIMENSION_PROHIBITED"), ("UNKNOWN", "DIMENSION_UNKNOWN")):
        reg = PolicyRegistry.from_dict(policy_doc(p=reviewed(operational_use=dim("ALLOWED"), retention_persistent_copy=dim(value, clause="no copies"))))
        g = DataUseGate(reg)
        t = g.tag("p", "c", {"id": 1})
        for kind in ("third_party_system", "local_file", "dataset"):
            d = g.check_export(t, destination_kind=kind, retention_class="transient")
            assert not d.allowed and d.code == "DENY_" + expected, (value, kind)
        assert g.check_export(t, destination_kind="customer_system", retention_class="transient").allowed
        pol = DataUseEgressPolicy(g)
        action, out, rules = pol.decide(t, (), SimpleNamespace(client_id="agent-x"), SimpleNamespace(name="n", provider="p"))
        assert action is EgressAction.DENY and out is None and rules == (f"data-use:DENY_{expected}",)
    # a limit applies too, and a lower declared class can never relax it
    reg = PolicyRegistry.from_dict(policy_doc(p=reviewed(operational_use=dim("ALLOWED"), retention_persistent_copy=dim("RESTRICTED", max_retention_class="session"))))
    g = DataUseGate(reg)
    assert g.check_export(g.tag("p", "c", 1), destination_kind="third_party_system", retention_class="session").code == "DENY_RETENTION_LIMIT"


def test_condition_vocabulary_includes_the_names_policies_rely_on():
    """The closed vocabulary lives in the engine file shared with context-runtime (pinned by hash above); a name a policy uses must be in it."""
    assert {"associated_user_consent", "provider_use_case_approved", "customer_authorised_connection", "metering_acknowledged"} <= du.CONDITIONS
    doc = yaml.safe_load(default_policy_path().read_text(encoding="utf-8"))
    used = {c for node in doc["providers"].values() for d in (node.get("data_use") or {}).values() for c in (d.get("conditions") or ())}
    assert used <= du.CONDITIONS
