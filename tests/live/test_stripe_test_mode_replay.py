"""The ``stripe_test_mode_same_key_replay`` gate against Stripe in TEST MODE (tests/live/stripe_replay_gate.py). Opt-in: it runs only with
REDEVOPS_ALLOW_LIVE_TESTS=1 and a Stripe test-mode key in $STRIPE_TEST_API_KEY; the report goes to $STRIPE_GATE_OUT_DIR (default: the
test's temporary directory). Without the opt-in the key is hidden from the session (tests/conftest.py) and this test is skipped."""
from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.live


def test_stripe_test_mode_same_key_replay(tmp_path):
    if not os.environ.get("STRIPE_TEST_API_KEY"):
        pytest.skip("needs a Stripe test-mode key in $STRIPE_TEST_API_KEY")
    pytest.importorskip("redevops_connectors.providers.stripe_refund_pins",
                        reason="needs a redevops-connectors release containing the Stripe refund hardening (#32)")
    from tests.live.stripe_replay_gate import run_gate
    assert run_gate(os.environ, out_root=os.environ.get("STRIPE_GATE_OUT_DIR") or str(tmp_path)) == 0
