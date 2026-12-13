"""The read-only Stripe account check, against the synthetic GET-only Stripe stand-in. Fixture-tested; the live run is in the docs run log."""
from __future__ import annotations

from agentic_os.integration import stripe_sandbox_actual as sbx
from agentic_os.integration import stripe_sandbox_readcheck as rc

KEY = "sk_test_FIXTURE_NOT_A_REAL_KEY"


def test_readcheck_matches_the_seeded_scenario_after_the_livemode_proof_and_prints_no_key():
    req = sbx.fixture_stripe_request()
    out: list = []
    code = rc.run({"STRIPE_API_KEY": KEY, "STRIPE_ALLOW_TEST_SECRET_KEY": "1"}, request=req, out=out.append)
    text = "\n".join(out)
    assert code == 0 and "RESULT: the account matches" in text and "DIFF" not in text
    assert "livemode=false proof passed" in text and "expected payout (unverified)" in text
    assert KEY not in text and "sk_test_FIXTURE" not in text
    assert req.calls[0][1].endswith("/v1/balance") and all(m == "GET" for m, _ in req.calls)


def test_readcheck_refuses_a_full_key_without_the_opt_in_and_when_balance_is_live():
    out: list = []
    assert rc.run({"STRIPE_API_KEY": KEY}, request=sbx.fixture_stripe_request(), out=out.append) == 2
    out = []
    assert rc.run({"STRIPE_API_KEY": KEY, "STRIPE_ALLOW_TEST_SECRET_KEY": "1"}, request=sbx.fixture_stripe_request(livemode=True),
                  out=out.append) == 2 and "livemode=false" in "\n".join(out)


def test_readcheck_flags_a_difference():
    payout, txns = sbx.raw_stripe_payload()
    txns = [t for t in txns if t.get("reporting_category") != "refund"]
    req = sbx.fixture_stripe_request(payout, txns)
    out: list = []
    assert rc.run({"STRIPE_API_KEY": KEY, "STRIPE_ALLOW_TEST_SECRET_KEY": "1"}, request=req, out=out.append) == 1
    assert "DIFF" in "\n".join(out)
