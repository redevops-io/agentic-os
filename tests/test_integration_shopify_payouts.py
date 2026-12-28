"""Shopify payout provider — CONTRACT tests against SYNTHETIC fixtures and a synthetic GraphQL endpoint.

Nothing here was captured from, or run against, a Shopify store. Shopify generates payouts only for live Shopify Payments transactions
(never on a development store or in test mode), so the payout paths below are contract-tested only and not live-verified; see
docs/SHOPIFY_PAYOUTS_INTEGRATION.md.

Run:  PYTHONPATH=$PWD:$PWD/apps pytest -p no:cacheprovider tests/test_integration_shopify_payouts.py -q
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from agentic_os.integration import IntegrationProvider, IntegrationError, IntegrationErrorCode, ObligationStatus
from agentic_os.integration import accounting_contract as ac
from agentic_os.integration.accounting_fixture import AccountingScenario, InvoiceSpec, PaymentSpec
from agentic_os.integration.experiments.payout_reconciliation import run_payout_reconciliation
from agentic_os.integration.provider import InMemoryIntegrationProvider, is_known_capability
from agentic_os.integration.providers import ShopifyPayoutsProvider
from agentic_os.integration.providers import shopify_payments_core as core
from agentic_os.integration.reconciliation import BalanceTxn
from agentic_os.integration.testkit import PayoutFixture
from tests._shopify_fakes import FIX, PAYOUT, PAYOUT_GID, SHOP, TOKEN, FakeShopify, all_balance_nodes, load, txn

INVOICES = {"#1001": "SHOP-INV-1001", "#1002": "SHOP-INV-1002", "#1003": "SHOP-INV-1003", "#1004": "SHOP-INV-1004"}


def _prov(fake, **kw) -> ShopifyPayoutsProvider:
    kw.setdefault("sleep", lambda s: None)
    return ShopifyPayoutsProvider(TOKEN, shop=SHOP, request=fake, **kw)


def test_satisfies_contract_and_registers_known_capabilities():
    p = _prov(FakeShopify())
    assert isinstance(p, IntegrationProvider)
    caps = p.describe_capabilities()
    assert "billing.payout.read" in caps and "billing.balance_transaction.list" in caps
    assert all(is_known_capability(c) for c in caps)


# ── payouts, pagination, normalisation ───────────────────────────────────────────────────────────────────
def test_read_payout_paginates_and_normalises_into_engine_lines():
    fake = FakeShopify(page_size=3)
    f = _prov(fake).read_object("payout", PAYOUT).normalized_fields
    assert f["amount"] == 38901 and f["currency"] == "usd" and f["status"] == "paid" and f["itemisable"] is True and f["settled"] is True
    assert f["balance_transactions"] == ["sbt_5001", "sbt_5001:fee", "sbt_5002", "sbt_5002:fee", "sbt_5003", "sbt_5003:fee", "sbt_5004",
                                        "sbt_5005", "sbt_5005:fee", "sbt_5006", "sbt_5007"]
    assert f["summary_check"] == {"result": "consistent", "mismatches": []}
    pages = [c for c in fake.calls if "ShopifyBalanceTransactions" in c["body"]]
    assert len(pages) == 3 and pages[1]["doc"]["variables"]["after"] == "c2"


def test_lines_are_integer_minor_units_in_engine_vocabulary_and_the_payouts_own_transfer_is_not_a_line():
    p = _prov(FakeShopify())
    p.read_object("payout", PAYOUT)
    by = {i: p.read_object("balance_transaction", i).normalized_fields for i in ("sbt_5001", "sbt_5001:fee", "sbt_5004", "sbt_5006", "sbt_5007")}
    assert (by["sbt_5001"]["type"], by["sbt_5001"]["amount"]) == ("charge", 12000)
    assert (by["sbt_5001:fee"]["type"], by["sbt_5001:fee"]["amount"]) == ("fee", 378)
    assert (by["sbt_5004"]["type"], by["sbt_5004"]["amount"]) == ("refund", 3000)           # magnitude, the engine signs it
    assert (by["sbt_5006"]["type"], by["sbt_5006"]["amount"]) == ("dispute", 6000)
    assert (by["sbt_5007"]["type"], by["sbt_5007"]["amount"]) == ("fee", 1500)              # the chargeback fee
    assert all(isinstance(v["amount"], int) and not isinstance(v["amount"], bool) for v in by.values())
    assert p.read_object("balance_transaction", "sbt_5008") is None                     # the TRANSFER is the payout itself
    assert "sbt_5008" not in p.read_object("payout", PAYOUT).normalized_fields["balance_transactions"]


def test_search_balance_transactions_by_payout_rebuilds_the_payout_net():
    obs = _prov(FakeShopify()).search_objects("balance_transaction", {"payout": PAYOUT})
    sign = {"charge": 1, "fee": -1, "refund": -1, "dispute": -1, "adjustment": 1}
    assert len(obs) == 11 and sum(sign[o.normalized_fields["type"]] * o.normalized_fields["amount"] for o in obs) == 38901


def test_list_payouts_and_disputes():
    p = _prov(FakeShopify())
    assert [o.normalized_fields["id"] for o in p.search_objects("payout", {})] == [PAYOUT, "spo_910000002"]
    assert [o.normalized_fields["status"] for o in p.search_objects("payout", {"status": "paid"})]
    d = p.search_objects("dispute", {})[0].normalized_fields
    assert (d["id"], d["amount"], d["status"], d["type"]) == ("sdp_920000001", 6000, "needs_response", "chargeback")


def test_unknown_payout_is_none_and_malformed_ids_never_reach_the_wire():
    fake = FakeShopify()
    p = _prov(fake)
    assert p.read_object("payout", "spo_999") is None
    n = len(fake.calls)
    for bad in ("spo_1/../x", "po_123", 'spo_1"}) { id } }', "", "gid://shopify/Order/1"):
        assert p.read_object("payout", bad) is None and p.read_object("balance_transaction", bad) is None
    assert len(fake.calls) == n
    with pytest.raises(IntegrationError) as e:
        p.search_objects("balance_transaction", {"payout": "po_123"})
    assert e.value.code is IntegrationErrorCode.VALIDATION_FAILED


@pytest.mark.parametrize("key", ["status", "currency", "issued_since"])
def test_a_search_value_outside_the_closed_grammar_is_refused_before_the_wire(key):
    fake = FakeShopify()
    with pytest.raises(IntegrationError):
        _prov(fake).search_objects("payout", {key: 'x" OR status:paid mutation {'})
    assert fake.calls == []


def test_withdrawal_and_failed_payouts_are_refused_not_returned_as_empty():
    p = _prov(FakeShopify())
    obs = p.read_object("payout", "spo_910000002")
    assert obs.normalized_fields["itemisable"] is False and "balance_transactions" not in obs.normalized_fields
    with pytest.raises(IntegrationError) as e:
        p.search_objects("balance_transaction", {"payout": "spo_910000002"})
    assert e.value.code is IntegrationErrorCode.VALIDATION_FAILED and "withdrawal" in e.value.detail
    failed = dict(load("payout_deposit_paid")["data"]["node"], id="gid://shopify/ShopifyPaymentsPayout/910000003", status="FAILED")
    with pytest.raises(IntegrationError):
        _prov(FakeShopify(payouts={failed["id"]: failed})).search_objects("balance_transaction", {"payout": "spo_910000003"})


def test_truncated_list_is_refused_never_partial():
    with pytest.raises(IntegrationError) as e:
        _prov(FakeShopify(page_size=3), max_pages=1).read_object("payout", PAYOUT)
    assert e.value.code is IntegrationErrorCode.PARTIAL_SUCCESS


def test_unknown_transaction_type_becomes_unknown_line_and_a_filter_that_was_ignored_is_an_error():
    nodes = all_balance_nodes() + [txn(6001, "RESERVED_FUNDS", "-50.00", "0.00", "-50.00")]
    payout = load("payout_deposit_paid")["data"]["node"]
    payout["net"]["amount"] = "338.01"
    lines = _prov(FakeShopify(payouts={payout["id"]: payout}, txns_by_payout={PAYOUT_GID: nodes})).search_objects(
        "balance_transaction", {"payout": PAYOUT})
    unknown = [o.normalized_fields for o in lines if o.normalized_fields["type"] == "unknown"]
    assert len(unknown) == 1 and unknown[0]["amount"] == -5000
    foreign = all_balance_nodes()
    foreign[2]["associatedPayout"]["id"] = "gid://shopify/ShopifyPaymentsPayout/910000099"
    with pytest.raises(IntegrationError) as e:
        _prov(FakeShopify(txns_by_payout={PAYOUT_GID: foreign})).search_objects("balance_transaction", {"payout": PAYOUT})
    assert e.value.code is IntegrationErrorCode.SCHEMA_CHANGED


@pytest.mark.parametrize("mutate", [lambda t: t["amount"].update(amount=120.0), lambda t: t["amount"].update(amount="120.005"),
                                    lambda t: t["amount"].update(currencyCode="usd"), lambda t: t.update(id="gid://shopify/Order/1"),
                                    lambda t: t.pop("net")])
def test_malformed_provider_data_is_schema_changed(mutate):
    nodes = all_balance_nodes()
    mutate(nodes[0])
    with pytest.raises(IntegrationError) as e:
        _prov(FakeShopify(txns_by_payout={PAYOUT_GID: nodes})).read_object("payout", PAYOUT)
    assert e.value.code is IntegrationErrorCode.SCHEMA_CHANGED


# ── request shape, read-only guarantees, credentials ──────────────────────────────────────────────────────
def test_every_request_is_a_post_of_a_known_read_only_query_to_the_shops_own_host():
    fake = FakeShopify()
    p = _prov(fake)
    p.read_object("payout", PAYOUT)
    p.search_objects("payout", {})
    p.search_objects("dispute", {})
    p.health()
    assert fake.calls
    for c in fake.calls:
        assert c["method"] == "POST" and c["url"] == f"https://{SHOP}/admin/api/2026-10/graphql.json"
        assert c["headers"]["X-Shopify-Access-Token"] == TOKEN and c["doc"]["query"] in core.QUERIES.values()
        assert not re.search(r"\b(mutation|subscription)\b", c["doc"]["query"])


def test_writes_are_denied_and_send_nothing():
    fake = FakeShopify()
    p = _prov(fake)
    for res in (p.create_object("payout", {"amount": 1}), p.update_object("payout", PAYOUT, {}),
                p.execute_action("billing.refund.execute", {"order": "#1001"}), p.execute_action("order.cancel", {"id": "1"})):
        assert not res.ok and res.error is IntegrationErrorCode.PERMISSION_DENIED
    assert fake.calls == []


def test_the_module_can_only_ever_send_a_plain_query():
    for doc in core.QUERIES.values():
        core.assert_read_only(doc)
    for bad in ("mutation { orderCancel(orderId: \"x\") { job { id } } }", "subscription { x }", "query Q { a } mutation M { b }"):
        with pytest.raises(core.ShopifyApiError):
            core.assert_read_only(bad)
    with pytest.raises(core.ShopifyApiError):
        core.request_body("orderCancel")
    src = Path(core.__file__).read_text() + (Path(__file__).resolve().parents[1] / "agentic_os/integration/providers/shopify_payouts.py").read_text()
    assert src.count('"POST"') == 1 and not re.search(r"""["'](PUT|PATCH|DELETE)["']""", src)         # the one GraphQL POST, no other verb


def test_token_comes_from_env_and_is_validated(monkeypatch):
    monkeypatch.setenv("SHOPIFY_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("SHOPIFY_SHOP", SHOP)
    fake = FakeShopify()
    ShopifyPayoutsProvider(request=fake, sleep=lambda s: None).read_object("payout", PAYOUT)
    assert fake.calls[0]["headers"]["X-Shopify-Access-Token"] == TOKEN
    for bad in ("short", "has space in it 12345", "line\nbreak12345678", "x" * 300):
        with pytest.raises(IntegrationError) as e:
            ShopifyPayoutsProvider(bad, shop=SHOP, request=fake)
        assert e.value.code is IntegrationErrorCode.VALIDATION_FAILED
    monkeypatch.delenv("SHOPIFY_ACCESS_TOKEN")
    with pytest.raises(IntegrationError) as e:
        ShopifyPayoutsProvider(shop=SHOP, request=fake)
    assert e.value.code is IntegrationErrorCode.AUTH_REVOKED


@pytest.mark.parametrize("shop", ["evil.example", "x.myshopify.com.evil.example", "https://x.myshopify.com", "x.myshopify.com/../y", "", "-x.myshopify.com"])
def test_the_token_is_only_ever_sent_to_a_myshopify_host(shop):
    fake = FakeShopify()
    with pytest.raises(IntegrationError) as e:
        ShopifyPayoutsProvider(TOKEN, shop=shop, request=fake)
    assert e.value.code is IntegrationErrorCode.VALIDATION_FAILED and fake.calls == [] and TOKEN not in str(e.value)


def test_no_credential_leak_in_errors_health_or_observations_even_when_the_server_echoes_it():
    fake = FakeShopify(token="shpat_SOMETHING_ELSE")
    p = _prov(fake)
    with pytest.raises(IntegrationError) as e:
        p.read_object("payout", PAYOUT)
    assert e.value.code is IntegrationErrorCode.AUTH_EXPIRED and TOKEN not in repr(e.value) + str(e.value)
    h = p.health()
    assert not h.auth_ok and TOKEN not in repr(h)
    echo = {"errors": [{"message": f"boom {TOKEN} boom", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}]}
    with pytest.raises(IntegrationError) as e:
        _prov(FakeShopify(script=[echo])).read_object("payout", PAYOUT)
    assert TOKEN not in repr(e.value) + str(e.value)
    assert TOKEN not in repr(_prov(FakeShopify()).read_object("payout", PAYOUT))


# ── rate limits and failures ─────────────────────────────────────────────────────────────────────────────
def test_throttled_is_retried_and_a_persistent_throttle_surfaces_as_rate_limited():
    throttled = load("error_throttled")
    sleeps = []
    assert _prov(FakeShopify(script=[throttled, throttled]), sleep=sleeps.append).read_object("payout", PAYOUT) is not None and len(sleeps) == 2
    with pytest.raises(IntegrationError) as e:
        _prov(FakeShopify(script=[throttled] * 10)).read_object("payout", PAYOUT)
    assert e.value.code is IntegrationErrorCode.RATE_LIMITED


def test_the_cost_bucket_is_waited_for_and_a_too_costly_page_is_halved():
    sleeps = []
    _prov(FakeShopify(page_size=4, available=50.0), sleep=sleeps.append).read_object("payout", PAYOUT)
    assert any(abs(s - (305 - 50.0) / 100.0) < 1e-6 for s in sleeps)
    fake = FakeShopify(script=[None, load("error_max_cost"), load("error_max_cost")])
    assert _prov(fake).read_object("payout", PAYOUT) is not None
    assert [c["doc"]["variables"]["first"] for c in fake.calls if "ShopifyBalanceTransactions" in c["body"]][:3] == [50, 25, 12]


@pytest.mark.parametrize("status,code", [(401, IntegrationErrorCode.AUTH_EXPIRED), (403, IntegrationErrorCode.PERMISSION_DENIED),
                                         (404, IntegrationErrorCode.OBJECT_NOT_FOUND)])
def test_http_errors_map_to_the_normalised_taxonomy(status, code):
    with pytest.raises(IntegrationError) as e:
        _prov(FakeShopify(script=[status])).read_object("payout", PAYOUT)
    assert e.value.code is code


def test_5xx_and_timeouts_are_retried_then_surface():
    assert _prov(FakeShopify(script=[500, 429, TimeoutError(), None])).read_object("payout", PAYOUT) is not None
    with pytest.raises(IntegrationError) as e:
        _prov(FakeShopify(script=[503] * 10)).read_object("payout", PAYOUT)
    assert e.value.code is IntegrationErrorCode.PROVIDER_UNAVAILABLE
    with pytest.raises(IntegrationError) as e:
        _prov(FakeShopify(script=[TimeoutError()] * 10)).read_object("payout", PAYOUT)
    assert e.value.code is IntegrationErrorCode.TIMEOUT


def test_a_shop_without_a_payments_account_is_reported_not_treated_as_an_empty_payout():
    with pytest.raises(IntegrationError) as e:
        _prov(FakeShopify(account=False)).search_objects("payout", {})
    assert e.value.code is IntegrationErrorCode.OBJECT_NOT_FOUND and "no_payments_account" in e.value.detail
    assert _prov(FakeShopify(payouts={})).search_objects("payout", {}) == []          # a real account with no payouts is legitimately empty
    assert _prov(FakeShopify(account=False)).health().healthy


# ── the engine, end to end ───────────────────────────────────────────────────────────────────────────────
def _bank(amount: int, payout_id: str) -> InMemoryIntegrationProvider:
    b = InMemoryIntegrationProvider("bank", capabilities=("object.read",))
    b.create_object("deposit", {"id": "dep1", "amount": amount, "currency": "usd", "payout_ref": payout_id})
    return b


def test_fixture_payout_reconciles_in_the_engine_and_a_short_deposit_is_a_variance():
    acct = InMemoryIntegrationProvider("accounting", capabilities=("accounting.journal.create", "object.read"))
    ok = run_payout_reconciliation(_prov(FakeShopify()), _bank(38901, PAYOUT), acct, PAYOUT)
    assert ok.reconciliation.reconciled and ok.discharge.obligation.status == ObligationStatus.SATISFIED
    assert ok.reconciliation.totals == {"charge": 51000, "fee": 3099, "refund": 3000, "dispute": 6000}
    acct2 = InMemoryIntegrationProvider("accounting", capabilities=("accounting.journal.create", "object.read"))
    bad = run_payout_reconciliation(_prov(FakeShopify()), _bank(38901 - 137, PAYOUT), acct2, PAYOUT)
    assert not bad.reconciliation.reconciled and bad.exception and acct2.read_object("journal_entry", f"je_{PAYOUT}") is None


def test_an_unclassified_component_blocks_the_post():
    nodes = all_balance_nodes() + [txn(6001, "RESERVED_FUNDS", "-50.00", "0.00", "-50.00")]
    payout = load("payout_deposit_paid")["data"]["node"]
    payout["net"]["amount"] = "338.01"
    acct = InMemoryIntegrationProvider("accounting", capabilities=("accounting.journal.create", "object.read"))
    out = run_payout_reconciliation(_prov(FakeShopify(payouts={payout["id"]: payout}, txns_by_payout={PAYOUT_GID: nodes})),
                                    _bank(33801, PAYOUT), acct, PAYOUT)
    assert not out.reconciliation.reconciled and "unknown" in out.reconciliation.explanation and out.exception
    assert acct.read_object("journal_entry", f"je_{PAYOUT}") is None


def _scenario() -> AccountingScenario:
    txns = [BalanceTxn("sbt_5001", "charge", 12000)]          # only payout.bank_deposit and payout_id are read when seeding a backend
    fx = PayoutFixture(PAYOUT, "usd", net_amount=38901, bank_deposit=38901, txns=txns)
    amounts = {"SHOP-INV-1001": 12000, "SHOP-INV-1002": 8000, "SHOP-INV-1003": 25000, "SHOP-INV-1004": 6000}
    return AccountingScenario(
        name="shopify_synthetic", payout=fx, payout_date="2026-11-21",
        invoices=[InvoiceSpec(ref, f"Synthetic Customer {ref[-4:]}", a, "2026-11-10", "2026-11-24") for ref, a in amounts.items()],
        payments=[PaymentSpec(f"pay_{ref}", ref, a, "2026-11-20") for ref, a in amounts.items()],
        credit_notes=[{"ref": "SHOP-CN-1002", "invoice_ref": "SHOP-INV-1002", "amount": 3000, "issued": "2026-11-19"}],
        disputes=[{"id": "dp_1004", "invoice_ref": "SHOP-INV-1004", "amount": 6000, "status": "needs_response"}])


EXPECTED_ENTRY = {
    ("bank", "debit", 38901, ""), ("processor_fees", "debit", 378, ""), ("processor_fees", "debit", 262, ""), ("processor_fees", "debit", 755, ""),
    ("processor_fees", "debit", 204, ""), ("processor_fees", "debit", 1500, ""), ("refund_settlement", "debit", 3000, "SHOP-INV-1002"),
    ("dispute_hold", "debit", 6000, "SHOP-INV-1004"), ("processor_clearing", "credit", 51000, ""),
}
AVAILABLE, SKIPPED = ac.load_backends()


@pytest.mark.parametrize("name", sorted(AVAILABLE))
def test_shopify_payout_posts_one_balanced_entry_to_every_registered_accounting_backend_and_reads_it_back(name):
    sc = _scenario()
    b = AVAILABLE[name].make()
    try:
        b.seed(sc)
        shop = _prov(FakeShopify(), invoice_refs=INVOICES)
        out = run_payout_reconciliation(shop, b.accounting, b.accounting, PAYOUT)
        assert out.reconciliation.reconciled and out.ok and out.discharge.obligation.status == ObligationStatus.SATISFIED
        je = out.discharge.receipt.observed_state["journal_entry"]
        assert je["amount"] == 38901 and je["balanced"] is True and je["total_debit"] == je["total_credit"] == 51000
        assert {(ln["role"], ln["side"], ln["amount"], ln["invoice_ref"]) for ln in je["lines"]} == EXPECTED_ENTRY
        assert je["open_items"][0]["invoice_ref"] == "SHOP-INV-1004" and je["open_items"][0]["amount"] == 6000
        assert b.entry_count(PAYOUT) == 1 and b.invoice_outstanding("SHOP-INV-1002") == 0 and b.invoice_outstanding("SHOP-INV-1004") == 0
        again = run_payout_reconciliation(_prov(FakeShopify(), invoice_refs=INVOICES), b.accounting, b.accounting, PAYOUT)
        assert again.ok and b.entry_count(PAYOUT) == 1                                       # idempotent: no second entry
    finally:
        b.close()


def test_a_refund_with_no_invoice_link_is_refused_by_the_contract_never_guessed():
    b = AVAILABLE["reference-ledger"].make()
    try:
        b.seed(_scenario())
        out = run_payout_reconciliation(_prov(FakeShopify()), b.accounting, b.accounting, PAYOUT)
        assert out.reconciliation.reconciled and not out.ok                  # the money ties, but the entry cannot be built
        assert out.discharge.obligation.status == ObligationStatus.FAILED and b.entry_count(PAYOUT) == 0
    finally:
        b.close()


def test_invoice_refs_attach_only_to_charge_refund_and_dispute_lines_and_only_when_supplied():
    p = _prov(FakeShopify(), invoice_refs={**INVOICES, "sbt_5003": "SHOP-INV-OVERRIDE"})
    by = {o.normalized_fields["id"]: o.normalized_fields for o in p.search_objects("balance_transaction", {"payout": PAYOUT})}
    assert by["sbt_5001"]["invoice_ref"] == "SHOP-INV-1001" and by["sbt_5004"]["invoice_ref"] == "SHOP-INV-1002"
    assert by["sbt_5006"]["invoice_ref"] == "SHOP-INV-1004" and by["sbt_5003"]["invoice_ref"] == "SHOP-INV-1003"
    assert "invoice_ref" not in by["sbt_5001:fee"] and "invoice_ref" not in by["sbt_5007"]


# ── the shared core, fixtures, data handling ─────────────────────────────────────────────────────────────
def test_core_file_is_pinned():
    digest = hashlib.sha256(Path(core.__file__).read_bytes()).hexdigest()
    pins = {name: sha for sha, name in (ln.split() for ln in (FIX / "CORE_SHA256").read_text().splitlines() if ln.strip())}
    assert pins["shopify_payments_core.py"] == digest, "shopify_payments_core.py changed: update the copy in redevops-connectors and the pin"


def test_every_fixture_is_labelled_synthetic_and_holds_no_credential_or_customer_data():
    files = sorted(FIX.glob("*.fixture.json"))
    assert len(files) >= 11
    for f in files:
        note = json.loads(f.read_text()).get("_note", "")
        assert note.startswith("SYNTHETIC FIXTURE") and "not run against" in note, f.name
    blob = "".join(f.read_text() for f in files)
    assert not re.search(r"shp(at|ss|ca|pa)_[0-9a-f]{20,}", blob) and "@" not in blob


def test_provider_data_is_never_written_to_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    p = _prov(FakeShopify())
    p.read_object("payout", PAYOUT)
    p.search_objects("balance_transaction", {"payout": PAYOUT})
    assert [f for f in tmp_path.rglob("*") if f.is_file()] == []
