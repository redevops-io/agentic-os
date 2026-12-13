"""The pre-payout combined workflow, with synthetic Stripe and QuickBooks stand-ins for the two LIVE reads: the checks, labels and the
'nothing written' measurement. Fixture-tested here; the real run is recorded in the docs run log."""
from __future__ import annotations

import pytest

from agentic_os.integration import stripe_sandbox_actual as sbx
from agentic_os.integration.experiments import prepayout_workflow as pw
from agentic_os.integration.providers import quickbooks_core as qc
from agentic_os.integration.providers.quickbooks_fake import FakeQuickBooks, parity_accounts, parity_store_views


def _world(tmp_path, scenario=None, stripe_req=None):
    from tests.test_stripe_qbo_live_wiring import ACCOUNTS
    fq = FakeQuickBooks()
    parity_store_views(fq, parity_accounts())["seed"](scenario or sbx.broken_sandbox_scenario("deposit_missing"))
    env = {"QUICKBOOKS_REALM_ID": fq.realm, "QUICKBOOKS_ENVIRONMENT": "sandbox", "INTUIT_CLIENT_ID": fq.client_id,
           "INTUIT_CLIENT_SECRET": fq.client_secret, "QUICKBOOKS_REFRESH_TOKEN": "FIXTURE-REFRESH-TOKEN-0",
           "QUICKBOOKS_TOKEN_STORE_PATH": str(tmp_path / "t" / "qbo.json"), "STRIPE_API_KEY": "sk_test_FIXTURE_NOT_A_REAL_KEY",
           "STRIPE_ALLOW_TEST_SECRET_KEY": "1", "QUICKBOOKS_CONFIG_PATH": "/nonexistent/redevops-test-config.json", **ACCOUNTS}
    s_req = stripe_req or sbx.fixture_stripe_request(listed_payouts=False)

    def request(method, url, headers, body):
        if "stripe.com" in url:
            return s_req(method, url, headers, body)
        return fq.token(url, headers, body) if url == qc.TOKEN_URL else fq(method, url, headers, body)
    return fq, env, request, s_req


def test_prepayout_workflow_passes_and_writes_nothing_to_the_live_side(tmp_path):
    fq, env, request, s_req = _world(tmp_path)
    out: list = []
    rep = pw.run(env, request=request, out=out.append, workbook_dir=str(tmp_path / "wb"), excel=False)
    failed = [(s.label, s.name, s.detail) for s in rep.steps if not s.ok]
    assert not failed, failed
    assert fq.posts == [] or all("journal" not in str(p).lower() for p in fq.posts), "the live-side fake received no journal entry write"
    assert rep.qbo_writes == 0 and rep.stripe_non_get == 0 and rep.net_minor == sbx.EXPECTED_NET
    text = "\n".join(out)
    assert sbx.PAYOUT_LABEL_UNVERIFIED in text and "[LIVE]" in text and "[HYBRID]" in text
    assert "sk_test_FIXTURE" not in text and "verified payout" not in text.replace("no payout was verified", "")


def test_prepayout_workflow_stops_when_stripe_does_not_match_the_seeded_scenario(tmp_path):
    payout, txns = sbx.raw_stripe_payload()
    txns = [t for t in txns if t.get("reporting_category") != "refund"]
    fq, env, request, _ = _world(tmp_path, stripe_req=sbx.fixture_stripe_request(payout, txns, listed_payouts=False))
    rep = pw.run(env, request=request, out=lambda s: None, excel=False)
    assert not rep.ok and any(s.name.startswith("Stripe balance transactions equal") and not s.ok for s in rep.steps)


def test_prepayout_workflow_refuses_a_live_stripe_account(tmp_path):
    fq, env, request, _ = _world(tmp_path, stripe_req=sbx.fixture_stripe_request(livemode=True, listed_payouts=False))
    rep = pw.run(env, request=request, out=lambda s: None, excel=False)
    assert not rep.ok and rep.steps[0].label == "LIVE" and "livemode=false" in rep.steps[0].detail


def test_invoice_links_are_derived_only_from_unambiguous_amounts():
    lines = [{"type": "charge", "amount": 420000, "source": "ch_1"}, {"type": "charge", "amount": 207000, "source": "ch_2"},
             {"type": "refund", "amount": 25000, "source": "re_1"}, {"type": "dispute", "amount": 18000, "source": "du_1"}]
    assert pw.derive_invoice_refs(lines) == {"ch_1": "SYN-INV-A", "ch_2": "SYN-INV-C", "re_1": "SYN-INV-B", "du_1": "SYN-INV-C"}
