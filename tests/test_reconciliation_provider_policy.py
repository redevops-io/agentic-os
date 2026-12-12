"""The reconciliation-demo providers (Stripe payouts, QuickBooks Online, ERPNext, Excel; on the integration branch also Xero, Shopify, Business Central and HubSpot) declare every capability they
actually expose in the shared provider data-use policy registry, and no capability is looser than its provider.

An undeclared capability resolves to the all-UNKNOWN policy and every gate denies it, so a gap here means the demo's own
provider would be refused at runtime. Policy values themselves are not asserted (they are UNREVIEWED seeds owned by the
provider-policy work); only that each capability RESOLVES under the schema and can only tighten its provider.
"""
from __future__ import annotations

import pytest

from agentic_os.integration.providers.erpnext_accounting import ErpnextAccountingProvider
from agentic_os.integration.providers.excel_workbook import CAPABILITY_DECLARATIONS
from agentic_os.integrations.business.data_use import DIMENSIONS, Tri, stricter
from agentic_os.integrations.business.data_use_registry import default_registry, known_capabilities, resolve_policy


def _declared():
    # The generic ``object.read`` / ``object.create`` of the IntegrationProvider protocol are not provider capabilities: a
    # gate is invoked with the NAMED capability (billing.payout.read, accounting.journal.create, ...), so they are omitted.
    stripe_caps = ("billing.payout.read", "billing.balance_transaction.list")
    qbo_caps = ("accounting.ledger.read", "accounting.journal.create", "billing.invoice.read", "billing.payment.read")
    return {
        "stripe": set(stripe_caps) | known_capabilities().get("stripe", set()),
        "quickbooks": set(qbo_caps) | known_capabilities().get("quickbooks", set()),
        "erpnext": set(ErpnextAccountingProvider._caps) - {"object.read"},
        "excel": set(CAPABILITY_DECLARATIONS),
        # integration/all-2026-12-12: the providers merged after the original four. Contract ids come from the providers' own
        # describe_capabilities (generic object.* omitted); registry rows come from connector_capabilities.yaml.
        **{name: (set(cls.describe_capabilities(cls.__new__(cls))) - {"object.read", "object.create"})
               | known_capabilities().get(name, set())
           for name, cls in _merged_providers().items()},
        "hubspot": known_capabilities().get("hubspot", set()),
    }


def _merged_providers():
    from agentic_os.integration.providers.business_central import BusinessCentralIntegrationProvider
    from agentic_os.integration.providers.shopify_payouts import ShopifyPayoutsProvider
    from agentic_os.integration.providers.xero import XeroIntegrationProvider
    return {"xero": XeroIntegrationProvider, "shopify": ShopifyPayoutsProvider, "business_central": BusinessCentralIntegrationProvider}


def _provider_caps():
    return [(p, c) for p, caps in sorted(_declared().items()) for c in sorted(caps)]


def test_the_capability_lists_used_here_are_the_providers_own():
    from agentic_os.integration.providers.quickbooks import QuickBooksIntegrationProvider as Q
    from agentic_os.integration.providers.stripe_payouts import StripePayoutsProvider as S
    import inspect
    assert "billing.payout.read" in inspect.getsource(S.describe_capabilities)
    assert "accounting.journal.create" in inspect.getsource(Q.describe_capabilities)


@pytest.mark.parametrize("provider,capability", _provider_caps())
def test_every_exposed_capability_resolves_under_the_shared_schema(provider, capability):
    pol = resolve_policy(provider, capability)
    assert pol.known, f"{provider}/{capability} is not declared: {pol.unknown_reason}"
    assert pol.capability == capability


@pytest.mark.parametrize("provider,capability", _provider_caps())
def test_a_capability_block_only_tightens_its_provider_and_never_allows_training(provider, capability):
    reg = default_registry()
    base, cap = reg.provider_policy(provider), resolve_policy(provider, capability)
    for d in DIMENSIONS:
        merged, got = stricter(base.dim(d), cap.dim(d)), cap.dim(d)
        # strictness is the value, the condition set and the retention limit; the clause is provenance text that stricter() concatenates
        # (so a capability block that cites its own clause would never compare equal as a whole), and confidence follows the clauses
        assert (merged.value, merged.conditions, merged.max_retention_class) == (got.value, got.conditions, got.max_retention_class), \
            f"{provider}/{capability}.{d} is looser than the provider"
    for d in ("model_training_fine_tuning", "cross_customer_learning", "runtime_adaptive_learning"):
        assert cap.dim(d).value is not Tri.ALLOWED


def test_an_undeclared_capability_is_still_denied():
    assert not resolve_policy("quickbooks", "accounting.invoice.delete").known
    assert not resolve_policy("stripe", "billing.transfer.create").known
