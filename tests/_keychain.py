"""The suite never touches the OS keychain of the machine it runs on.

`agentic-os secrets` mirrors generated secrets into the OS keychain through the ``keyring`` package, and on macOS that is the
login Keychain reached through the ``security`` service. A test that starts the broker in a subprocess with a temporary HOME
then made macOS show "Keychain Not Found" dialogs to the person at the machine. Every test process, and every environment a
test builds for a subprocess, therefore carries these settings: ``REDEVOPS_SECRETS_NO_KEYRING=1`` (the broker's own switch)
and ``PYTHON_KEYRING_BACKEND`` naming keyring's null backend (for any other code that imports ``keyring``).

Set ``AGENTIC_OS_TEST_REAL_KEYCHAIN=1`` to run against the real keychain on purpose.
"""
from __future__ import annotations

import os

OPT_IN = "AGENTIC_OS_TEST_REAL_KEYCHAIN"


def real_keychain_allowed() -> bool:
    return os.environ.get(OPT_IN) == "1"


def no_keychain_env() -> dict:
    """The variables that keep a process (and what it starts) away from the OS keychain; empty with the explicit opt-in."""
    if real_keychain_allowed():
        return {}
    return {"REDEVOPS_SECRETS_NO_KEYRING": "1", "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
