"""Shopify: the capability rows are honest (contract-tested is not live-verified) and the provider data-use policy is declared.

Nothing here contacts Shopify. The statements about what a development store can and cannot do are documented in
docs/SHOPIFY_PAYOUTS_INTEGRATION.md with their sources; a test cannot verify them, only that the registry does not claim the opposite.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agentic_os.integrations.business import (
    ConnectorCapabilityStatus, connector_capability, load_connector_capabilities, provider_capabilities)
from agentic_os.integrations.business.data_use import Tri
from agentic_os.integrations.business.data_use_gate import DataUseGate
from agentic_os.integrations.business.data_use_registry import default_registry, effective_connector_status, resolve_policy

CAPS = ("billing.payout.read", "billing.balance_transaction.list", "billing.dispute.read")
ROOT = Path(__file__).resolve().parent.parent
ALL_CONDITIONS = ("customer_authorised_connection", "application_purpose_only", "internal_business_purpose_only", "single_customer_scope",
                  "destination_no_training", "destination_zero_retention", "written_agreement_with_recipient", "human_approved",
                  "agent_registered", "metering_acknowledged", "provider_written_clarification")


def test_shopify_is_a_registered_provider_not_an_unsupported_priority_one():
    audit = load_connector_capabilities()
    assert "shopify" in audit["providers"] and "shopify" not in (audit.get("unsupported_priority_providers") or [])
    assert {c.capability for c in provider_capabilities("shopify")} == set(CAPS)
    assert audit["providers"]["shopify"]["auth"] == "oauth"


def test_every_shopify_row_is_a_tier_one_read_contract_verified_and_explicitly_not_live_verified():
    rows = provider_capabilities("shopify")
    assert rows
    for c in rows:
        assert c.write is False and c.tier == 1 and c.human_required is False
        assert c.status is ConnectorCapabilityStatus.VERIFIED and c.verification == "contract"
        assert c.live_verification == "NOT_VERIFIED", f"{c.capability}: a live claim needs the runbook and a recorded run"
    # nobody but HubSpot (whose claims name their evidence file: test_integration_business) has claimed a live status
    assert all(c.live_verification == "NOT_VERIFIED" for p in load_connector_capabilities()["providers"] if p != "hubspot" for c in provider_capabilities(p))


def test_the_registry_never_claims_a_live_status_for_a_capability_a_development_store_cannot_exercise():
    text = (ROOT / "agentic_os" / "integrations" / "business" / "connector_capabilities.yaml").read_text()
    block = text[text.index("  shopify:\n"):text.index("  polar:\n")]
    assert "verification: live" not in block and "VERIFIED_READ" not in block and "VERIFIED_WRITE" not in block
    assert "NOT live-verified" in block and "development store" in block


def test_no_shopify_capability_is_blocked_or_unknown_and_unlisted_ones_fail_closed():
    for cap in CAPS:
        assert connector_capability("shopify", cap).status is ConnectorCapabilityStatus.VERIFIED
        assert effective_connector_status("shopify", cap) is ConnectorCapabilityStatus.VERIFIED
    for cap in ("billing.refund.execute", "order.cancel", "order.refund", "orders.read", "customer.read"):
        assert connector_capability("shopify", cap).status is ConnectorCapabilityStatus.UNKNOWN
        assert not effective_connector_status("shopify", cap).usable


def test_the_registry_matches_the_connector_adapter_when_a_connectors_build_with_shopify_is_installed():
    rc = pytest.importorskip("redevops_connectors")
    providers = pytest.importorskip("redevops_connectors.providers")
    if not hasattr(providers, "ShopifyAdapter"):
        pytest.skip("the installed redevops-connectors does not ship the Shopify adapter yet (pinned release predates it)")
    adapter = providers.ShopifyAdapter(transport=rc.FakeTransport(), resolver=rc.InMemorySecretResolver())
    advertised = {(c.name, c.write, c.tier) for c in adapter.capabilities()}
    assert advertised == {(c.capability, c.write, c.tier) for c in provider_capabilities("shopify")}


# ── data-use policy ─────────────────────────────────────────────────────────────────────────────────────
def test_shopify_policy_is_declared_unreviewed_with_the_ai_ml_restriction_prohibited_and_cites_the_terms():
    reg = default_registry()
    pol = reg.provider_policy("shopify")
    assert pol.known and pol.legal_review.value == "UNREVIEWED" and pol.official_url == "https://www.shopify.com/legal/api-terms"
    assert pol.dim("model_training_fine_tuning").value is Tri.PROHIBITED and "9.15" in pol.dim("model_training_fine_tuning").clause
    assert "improve" in pol.dim("model_training_fine_tuning").clause and "derived" in pol.dim("model_training_fine_tuning").clause
    assert pol.dim("cross_customer_learning").value is Tri.PROHIBITED
    # what the terms do not settle stays denied, with the open question named
    for d in ("inference_with_external_models", "external_model_provider_disclosure", "runtime_adaptive_learning", "derived_aggregated_data"):
        assert pol.dim(d).value is Tri.UNKNOWN and pol.dim(d).clause, d
    assert pol.dim("retention_persistent_copy").value is Tri.RESTRICTED


@pytest.mark.parametrize("cap", CAPS)
def test_shopify_data_cannot_reach_a_model_a_learning_store_or_a_persistent_copy(cap):
    g = DataUseGate(default_registry())
    t = g.tag("shopify", cap, {"payout": 38901})
    assert not g.check_model_egress(t, destination_kind="external_model", conditions=ALL_CONDITIONS).allowed
    for kind in ("adaptive", "training", "pooling"):
        assert not g.check_learning(t, kind=kind, conditions=ALL_CONDITIONS).allowed, kind
    for klass in ("session", "cache", "persistent"):
        assert not g.check_persist(t, retention_class=klass, conditions=ALL_CONDITIONS).allowed, klass
    assert g.check_persist(t, retention_class="transient",
                           conditions=("customer_authorised_connection", "application_purpose_only")).allowed
    # invoking is denied until counsel settles whether Shopify wants agent registration: no requirement was found, and "not found" is UNKNOWN
    d = g.check_invoke("shopify", cap, conditions=("customer_authorised_connection", "application_purpose_only"))
    assert not d.allowed and d.code == "DENY_AGENT_REGISTRATION_UNKNOWN"


def test_a_capability_block_only_tightens_retention_to_transient():
    reg = default_registry()
    base = reg.provider_policy("shopify").dim("retention_persistent_copy")
    for cap in CAPS:
        d = resolve_policy("shopify", cap).dim("retention_persistent_copy")
        assert d.value is Tri.RESTRICTED and d.max_retention_class == "transient" and base.max_retention_class == "session"


def test_synthetic_fixtures_are_exempt_and_the_receipt_says_so_but_mixing_in_real_shopify_data_removes_the_exemption():
    g = DataUseGate(default_registry())
    fixture = g.synthetic({"payout": "spo_910000001"}, generator="tests/fixtures/shopify (hand-written)")
    d = g.check_learning(fixture, kind="training")
    assert d.allowed and d.synthetic_exempt
    real = g.tag("shopify", "billing.payout.read", {"payout": 1})
    mixed = g.derive({"n": 1}, fixture, real, transform="join")
    assert not g.check_learning(mixed, kind="training").allowed


def test_the_policy_file_names_only_real_connector_capabilities_for_shopify():
    doc = yaml.safe_load((ROOT / "agentic_os" / "integrations" / "business" / "provider_data_use.yaml").read_text())
    assert set(doc["providers"]["shopify"]["capabilities"]) == set(CAPS)


# ── the existing connect/live infrastructure is reused, not forked ─────────────────────────────────────────────
def test_shopify_is_an_oauth_provider_in_the_connect_plan_and_its_token_env_is_the_live_resolvers():
    from agentic_os.integrations.connect_plan import PROVIDER_AUTH
    from agentic_os.integrations.live import PROVIDER_TOKEN_ENV, EnvSecretResolver
    assert PROVIDER_AUTH["shopify"] == "oauth" and PROVIDER_TOKEN_ENV["shopify"] == "SHOPIFY_ACCESS_TOKEN"
    r = EnvSecretResolver(env={"SHOPIFY_ACCESS_TOKEN": "shpat_SYNTHETIC_ACCESS_TOKEN_0001"})
    assert r.resolve("shopify:token") == {"access_token": "shpat_SYNTHETIC_ACCESS_TOKEN_0001"}
    with pytest.raises(KeyError):
        EnvSecretResolver(env={}).resolve("shopify:token")


def test_the_live_adapter_factory_offers_shopify_only_when_the_installed_connectors_ship_it():
    rc = pytest.importorskip("redevops_connectors")
    from agentic_os.integrations.live import EnvSecretResolver, default_adapter_factory
    builders = default_adapter_factory(EnvSecretResolver(env={}), transport=rc.FakeTransport())
    has_adapter = hasattr(pytest.importorskip("redevops_connectors.providers"), "ShopifyAdapter")
    assert ("shopify" in builders) is has_adapter
    assert "slack" in builders and "stripe" in builders                      # nothing else changed
    if has_adapter:
        a = builders["shopify"]()
        assert a.provider == "shopify" and all(c.write is False for c in a.capabilities())
