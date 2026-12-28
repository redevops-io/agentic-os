"""Stripe payout provider — contract tests against RECORDED-STYLE FIXTURES (hand-written from the public API docs;
nothing here was captured from, or run against, a live Stripe account).

Run:  PYTHONPATH=$PWD:$PWD/apps pytest -p no:cacheprovider tests/test_integration_stripe_payouts.py -q
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from agentic_os.integration import IntegrationProvider, IntegrationError, IntegrationErrorCode, ObligationStatus
from agentic_os.integration.experiments.payout_reconciliation import run_payout_reconciliation
from agentic_os.integration.provider import InMemoryIntegrationProvider, is_known_capability
from agentic_os.integration.providers import StripePayoutsProvider
from agentic_os.integration.providers import stripe_balance_core as core
from tests._stripe_qbo_fakes import FakeStripe, deck_shaped_payout, fixture_stripe

KEY = "rk_test_FIXTURE_KEY_0001-DO-NOT-STORE"


def _prov(fake: FakeStripe, **kw) -> StripePayoutsProvider:
    return StripePayoutsProvider(KEY, request=fake, sleep=lambda s: None, **kw)


def test_satisfies_contract_and_registers_new_capabilities():
    p = _prov(fixture_stripe())
    assert isinstance(p, IntegrationProvider)
    caps = p.describe_capabilities()
    assert "billing.payout.read" in caps and "billing.balance_transaction.list" in caps
    assert all(is_known_capability(c) for c in caps)


# ── payout retrieval, pagination, normalisation ──────────────────────────────────────────────────────────
def test_read_payout_paginates_and_normalises_into_engine_lines():
    fake = fixture_stripe()
    obs = _prov(fake).read_object("payout", "po_FX0001")
    f = obs.normalized_fields
    assert f["amount"] == 14808 and f["currency"] == "usd" and f["automatic"] is True
    assert f["balance_transactions"] == ["txn_FX0001", "txn_FX0001:fee", "txn_FX0002", "txn_FX0002:fee", "txn_FX0003",
                                         "txn_FX0003:fee", "txn_FX0004", "txn_FX0005", "txn_FX0005:fee"]
    bt = [c for c in fake.calls if "/v1/balance_transactions" in c[1]]
    assert len(bt) == 2 and "starting_after=txn_FX0003" in bt[1][1] and "payout=po_FX0001" in bt[0][1]


def test_lines_are_integer_minor_units_in_engine_vocabulary():
    p = _prov(fixture_stripe())
    p.read_object("payout", "po_FX0001")
    by = {i: p.read_object("balance_transaction", i).normalized_fields for i in
          ("txn_FX0001", "txn_FX0001:fee", "txn_FX0004", "txn_FX0005", "txn_FX0005:fee")}
    assert (by["txn_FX0001"]["type"], by["txn_FX0001"]["amount"]) == ("charge", 12000)
    assert (by["txn_FX0001:fee"]["type"], by["txn_FX0001:fee"]["amount"]) == ("fee", 378)
    assert (by["txn_FX0004"]["type"], by["txn_FX0004"]["amount"]) == ("refund", 2500)          # magnitude, engine signs it
    assert (by["txn_FX0005"]["type"], by["txn_FX0005"]["amount"]) == ("dispute", 18000)
    assert (by["txn_FX0005:fee"]["type"], by["txn_FX0005:fee"]["amount"]) == ("fee", 1500)    # the dispute fee
    assert all(isinstance(v["amount"], int) and not isinstance(v["amount"], bool) for v in by.values())


def test_search_balance_transactions_by_payout():
    obs = _prov(fixture_stripe()).search_objects("balance_transaction", {"payout": "po_FX0001"})
    assert len(obs) == 9 and sum({"charge": 1, "fee": -1, "refund": -1, "dispute": -1, "adjustment": 1}[o.normalized_fields["type"]]
                                 * o.normalized_fields["amount"] for o in obs) == 14808


def test_unknown_payout_is_none_and_malformed_id_never_reaches_the_wire():
    fake = fixture_stripe()
    p = _prov(fake)
    assert p.read_object("payout", "po_NOPE0001") is None
    n = len(fake.calls)
    assert p.read_object("payout", "po_1/../customers") is None and len(fake.calls) == n


def test_manual_payout_is_refused_not_returned_as_empty():
    p = _prov(fixture_stripe())
    obs = p.read_object("payout", "po_FX0002")
    assert obs.normalized_fields["itemisable"] is False and "balance_transactions" not in obs.normalized_fields
    with pytest.raises(IntegrationError) as e:
        p.search_objects("balance_transaction", {"payout": "po_FX0002"})
    assert e.value.code is IntegrationErrorCode.VALIDATION_FAILED and "manual payout" in e.value.detail


def test_truncated_list_is_refused_never_partial():
    with pytest.raises(IntegrationError) as e:
        _prov(fixture_stripe(), max_pages=1).read_object("payout", "po_FX0001")
    assert e.value.code is IntegrationErrorCode.PARTIAL_SUCCESS


def test_unknown_transaction_type_becomes_unknown_line_and_fails_closed():
    payout, txns = deck_shaped_payout()
    txns.append({"id": "txn_RES0001", "object": "balance_transaction", "amount": -5000, "currency": "usd", "fee": 0, "net": -5000,
                 "type": "reserve_transaction", "reporting_category": "reserve", "source": "", "description": "reserve"})
    payout["amount"] -= 5000
    fake = FakeStripe(payouts={payout["id"]: payout}, txns_by_payout={payout["id"]: txns}, key=KEY)
    lines = _prov(fake).search_objects("balance_transaction", {"payout": payout["id"]})
    unknown = [o for o in lines if o.normalized_fields["type"] == "unknown"]
    assert len(unknown) == 1 and unknown[0].normalized_fields["amount"] == -5000


def test_line_that_does_not_rebuild_to_net_is_unknown():
    bad = {"id": "txn_BAD00001", "amount": 10000, "fee": 300, "net": 9000, "currency": "usd", "type": "charge",
           "reporting_category": "charge", "source": "ch_X0001", "description": "x"}
    out = core.normalise_balance_transaction(bad)
    assert [(l["type"], l["amount"]) for l in out] == [("unknown", 9000)]


@pytest.mark.parametrize("mutate", [
    lambda t: t.update(amount="100"), lambda t: t.update(amount=True), lambda t: t.update(currency="USD"),
    lambda t: t.update(id="ch_wrong"), lambda t: t.pop("net")])
def test_malformed_provider_data_is_schema_changed(mutate):
    payout, txns = deck_shaped_payout()
    mutate(txns[0])
    fake = FakeStripe(payouts={payout["id"]: payout}, txns_by_payout={payout["id"]: txns}, key=KEY)
    with pytest.raises(IntegrationError) as e:
        _prov(fake).read_object("payout", payout["id"])
    assert e.value.code is IntegrationErrorCode.SCHEMA_CHANGED


def test_provider_text_is_untrusted_control_characters_and_length_are_stripped():
    t = {"id": "txn_TXT00001", "amount": 1000, "fee": 0, "net": 1000, "currency": "usd", "type": "charge",
         "reporting_category": "charge", "source": "ch_X0001", "description": "ok\x00\x1b[31m" + "A" * 1000}
    d = core.normalise_balance_transaction(t)[0]["description"]
    assert len(d) <= 200 and "\x00" not in d and "\x1b" not in d


# ── request shape and read-only guarantees ───────────────────────────────────────────────────────────────
def test_request_shape_get_only_bearer_pinned_version_https():
    fake = fixture_stripe()
    _prov(fake).read_object("payout", "po_FX0001")
    assert fake.calls and all(m == "GET" for m, _, _ in fake.calls)
    for _, url, h in fake.calls:
        assert url.startswith("https://api.stripe.com/v1/")
        assert h["Authorization"] == f"Bearer {KEY}" and h["Stripe-Version"] == core.STRIPE_API_VERSION


def test_writes_are_denied_and_send_nothing():
    fake = fixture_stripe()
    p = _prov(fake)
    for res in (p.create_object("payout", {"amount": 1}), p.update_object("payout", "po_FX0001", {}),
                p.execute_action("billing.refund.execute", {"charge": "ch_1"})):
        assert not res.ok and res.error is IntegrationErrorCode.PERMISSION_DENIED
    assert fake.calls == []


def test_secret_key_is_refused_unless_explicitly_allowed():
    with pytest.raises(IntegrationError) as e:
        StripePayoutsProvider("sk_test_FULL_SECRET", request=fixture_stripe())
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED and "sk_test_FULL_SECRET" not in str(e.value)
    assert StripePayoutsProvider("sk_test_FULL_SECRET", request=fixture_stripe(), allow_secret_key=True)


def test_key_comes_from_STRIPE_API_KEY(monkeypatch):
    monkeypatch.setenv("STRIPE_API_KEY", KEY)
    fake = fixture_stripe()
    StripePayoutsProvider(request=fake).read_object("payout", "po_FX0001")
    assert fake.calls[0][2]["Authorization"] == f"Bearer {KEY}"
    monkeypatch.delenv("STRIPE_API_KEY")
    with pytest.raises(IntegrationError):
        StripePayoutsProvider(request=fake)


def test_no_credential_leak_in_errors_or_observations():
    fake = fixture_stripe(key="rk_test_OTHER_KEY")           # server rejects ours → 401
    p = _prov(fake)
    with pytest.raises(IntegrationError) as e:
        p.read_object("payout", "po_FX0001")
    assert e.value.code is IntegrationErrorCode.AUTH_EXPIRED and KEY not in repr(e.value) + str(e.value)
    h = p.health()
    assert not h.auth_ok and KEY not in repr(h)
    ok = _prov(fixture_stripe()).read_object("payout", "po_FX0001")
    assert KEY not in repr(ok)


def test_retries_rate_limit_then_succeeds_and_surfaces_persistent_failure():
    fake = fixture_stripe()
    fake.status_script = [429, 500]
    assert _prov(fake).read_object("payout", "po_FX0001") is not None
    fake2 = fixture_stripe()
    fake2.status_script = [429] * 10
    with pytest.raises(IntegrationError) as e:
        _prov(fake2).read_object("payout", "po_FX0001")
    assert e.value.code is IntegrationErrorCode.RATE_LIMITED


def test_permission_error_maps_to_permission_denied():
    fake = fixture_stripe()
    fake.status_script = [403]
    with pytest.raises(IntegrationError) as e:
        _prov(fake).read_object("payout", "po_FX0001")
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED


# ── the engine, end to end ───────────────────────────────────────────────────────────────────────────────
def _bank(amount: int, payout_id: str) -> InMemoryIntegrationProvider:
    b = InMemoryIntegrationProvider("bank", capabilities=("object.read",))
    b.create_object("deposit", {"id": "dep1", "amount": amount, "currency": "usd", "payout_ref": payout_id})
    return b


def test_fixture_payout_reconciles_in_the_engine_and_a_short_deposit_is_a_variance():
    fake = fixture_stripe()
    acct = InMemoryIntegrationProvider("accounting", capabilities=("accounting.journal.create", "object.read"))
    ok = run_payout_reconciliation(_prov(fake), _bank(14808, "po_FX0001"), acct, "po_FX0001")
    assert ok.reconciliation.reconciled and ok.discharge.obligation.status == ObligationStatus.SATISFIED
    assert ok.reconciliation.totals == {"charge": 38000, "fee": 2692, "refund": 2500, "dispute": 18000}
    acct2 = InMemoryIntegrationProvider("accounting", capabilities=("accounting.journal.create", "object.read"))
    bad = run_payout_reconciliation(_prov(fixture_stripe()), _bank(14808 - 137, "po_FX0001"), acct2, "po_FX0001")
    assert not bad.reconciliation.reconciled and bad.exception and acct2.read_object("journal_entry", "je_po_FX0001") is None


def test_deck_shaped_figures_are_arithmetically_consistent_and_reconcile():
    payout, txns = deck_shaped_payout()
    fake = FakeStripe(payouts={payout["id"]: payout}, txns_by_payout={payout["id"]: txns}, key=KEY, page_size=30)
    p = _prov(fake)
    lines = p.search_objects("balance_transaction", {"payout": payout["id"]})
    totals: dict = {}
    for o in lines:
        totals[o.normalized_fields["type"]] = totals.get(o.normalized_fields["type"], 0) + o.normalized_fields["amount"]
    assert totals == {"charge": 1_000_000, "fee": 32_930, "refund": 25_000, "dispute": 18_000}
    assert payout["amount"] == 924_070
    acct = InMemoryIntegrationProvider("accounting", capabilities=("accounting.journal.create", "object.read"))
    out = run_payout_reconciliation(p, _bank(924_070, payout["id"]), acct, payout["id"])
    assert out.reconciliation.reconciled


# ── the shared core is byte-identical to the connectors repo's copy ─────────────────────────────────────────


def test_core_file_is_pinned():
    digest = hashlib.sha256(Path(core.__file__).read_bytes()).hexdigest()
    pin = Path(__file__).with_name("fixtures") / "stripe_qbo" / "CORE_SHA256"
    pins = {name: sha for sha, name in (line.split() for line in pin.read_text().splitlines() if line.strip())}
    assert pins["stripe_balance_core.py"] == digest, "stripe_balance_core.py changed: update the copy in redevops-connectors and the pin"


def test_provider_data_is_never_written_to_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    p = _prov(fixture_stripe())
    p.read_object("payout", "po_FX0001")
    p.search_objects("balance_transaction", {"payout": "po_FX0001"})
    assert [f for f in tmp_path.rglob("*") if f.is_file()] == []


def test_invoice_refs_are_attached_only_to_charge_refund_and_dispute_lines_and_only_when_supplied():
    payout, txns = deck_shaped_payout()
    refs = {"ch_DK0001": "INV-1", "re_DK0001": "INV-9", "du_DK0001": "INV-8", "txn_DK0002": "INV-2"}
    stripe = StripePayoutsProvider("rk_test_FIXTURE_KEY_0001-DO-NOT-STORE", sleep=lambda s: None, invoice_refs=refs, request=FakeStripe(
        payouts={payout["id"]: payout}, txns_by_payout={payout["id"]: txns}, key="rk_test_FIXTURE_KEY_0001-DO-NOT-STORE"))
    lines = stripe.search_objects("balance_transaction", {"payout": payout["id"]})
    by = {o.normalized_fields["id"]: o.normalized_fields for o in lines}
    assert by["txn_DK0001"]["invoice_ref"] == "INV-1" and by["txn_DK0002"]["invoice_ref"] == "INV-2"
    assert by["txn_DKREF"]["invoice_ref"] == "INV-9" and by["txn_DKDISP"]["invoice_ref"] == "INV-8"
    assert "invoice_ref" not in by["txn_DK0001:fee"] and "invoice_ref" not in by["txn_DK0003"]
