"""The ``stripe_test_mode_same_key_replay`` gate against Stripe in TEST MODE (tests/live/stripe_replay_gate.py). Opt-in: it runs only with
REDEVOPS_ALLOW_LIVE_TESTS=1 and a Stripe test-mode key in $STRIPE_TEST_API_KEY; the report goes to $STRIPE_GATE_OUT_DIR (default: the
test's temporary directory). Without the opt-in the key is hidden from the session (tests/conftest.py) and this test is skipped.

Only the key is handed to the gate, never the environment, and only the exit code takes part in the assertion, so a failing run prints
neither the key nor any other variable. Never run this with ``-l`` / ``--showlocals``: that prints local variables of failing frames.
The two-step run procedure in the gate's module docstring (no uv in the process that holds the key) is the recommended way to run it."""
from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.live

KEY = "STRIPE_TEST_API_KEY"


def test_stripe_test_mode_same_key_replay(tmp_path):
    if not os.environ.get(KEY):
        pytest.skip("needs a Stripe test-mode key in $STRIPE_TEST_API_KEY")
    pytest.importorskip("redevops_connectors.providers.stripe_refund_pins",
                        reason="needs a redevops-connectors release containing the Stripe refund hardening (#32)")
    from tests.live.stripe_replay_gate import run_gate
    out_root = os.environ.get("STRIPE_GATE_OUT_DIR") or str(tmp_path)
    code = run_gate({KEY: os.environ[KEY]}, out_root=out_root)
    assert code == 0, f"the gate exited {code}: see its report and console output"
