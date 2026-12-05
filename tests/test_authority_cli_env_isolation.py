"""R3-1: the authority CLI reads the pilot operators' capability names without touching process-wide state.

``known_capabilities()`` (and so ``put_envelope``) used to hide the profile and store variables by rewriting ``os.environ`` and to mute
logging with ``logging.disable`` while it built the operators. Both are shared by every thread of the process, so another thread could
see a test profile and no authority store in the meantime. These tests force that interleaving with events (no sleeps) and check that
nothing shared changes, that no store is opened, and that the names are still the registry's names.
"""
from __future__ import annotations

import logging
import os
import threading

import pytest

from agentic_os.mission import authority_cli, pilots

WAIT_S = 10.0          # an upper bound on a handshake that never happens, not a synchronisation delay
HIDDEN = ("AGENTIC_OS_PROFILE", "AGENTIC_OS_REQUIRE_AUTHORITY", "AGENTIC_OS_AUTHORITY_DB", "AGENTIC_OS_REPLAY_DB",
          "AGENTIC_OS_REQUIRE_DURABLE_REPLAY")


def _environ_bytes() -> dict:
    return dict(os.environb) if os.supports_bytes_environ else {k.encode(): v.encode() for k, v in os.environ.items()}


def _shared_state() -> tuple:
    return dict(os.environ), logging.root.manager.disable


@pytest.fixture
def production(tmp_path, monkeypatch, no_test_policy):
    for var in ("AGENTIC_OS_APPROVAL_SECRET", "AGENTIC_OS_REQUIRE_AUTHORITY"):
        monkeypatch.delenv(var, raising=False)
    env = {"AGENTIC_OS_PROFILE": "production", "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
           "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db"), "AGENTIC_OS_REQUIRE_DURABLE_REPLAY": "1"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return env


def _run_with_forced_interleaving(monkeypatch, work):
    """Run ``work`` in a worker thread. The first time the worker reaches a pilot capability declaration (the point where the
    capability names are being read), it stops until this thread has taken a snapshot of the shared state, then carries on while this
    thread keeps reading the shared state until the worker ends. Returns (snapshot at the hook, every later reading, worker result)."""
    reached, observed, done = threading.Event(), threading.Event(), threading.Event()
    real = pilots.capability

    def hooked(*a, **kw):
        if not reached.is_set():
            reached.set()
            assert observed.wait(WAIT_S), "the observer never took its snapshot"
        return real(*a, **kw)

    monkeypatch.setattr(pilots, "capability", hooked)
    out: dict = {}

    def worker():
        try:
            out["result"] = work()
        except BaseException as e:  # noqa: BLE001 - re-raised in the test thread
            out["error"] = e
        finally:
            done.set()

    t = threading.Thread(target=worker)
    t.start()
    assert reached.wait(WAIT_S), "the worker never read the pilot capabilities"
    at_hook = _shared_state()
    observed.set()
    later = []
    while not done.is_set():
        later.append(_shared_state())
    later.append(_shared_state())
    t.join(WAIT_S)
    assert not t.is_alive()
    if "error" in out:
        raise out["error"]
    return at_hook, later, out.get("result")


def test_another_thread_never_sees_known_capabilities_change_the_environment_or_logging(production, monkeypatch):
    before = _shared_state()
    at_hook, later, known = _run_with_forced_interleaving(monkeypatch, authority_cli.known_capabilities)
    assert "billing.create_subscription" in known
    assert at_hook == before, "a second thread saw the environment or the logging level changed mid-call"
    assert all(s == before for s in later)
    env, disable = at_hook
    assert env["AGENTIC_OS_PROFILE"] == "production" and env["AGENTIC_OS_AUTHORITY_DB"] == production["AGENTIC_OS_AUTHORITY_DB"]
    assert disable == before[1]


def test_another_thread_never_sees_put_envelope_change_the_environment_or_logging(production, monkeypatch, tmp_path):
    before = _shared_state()
    at_hook, later, out = _run_with_forced_interleaving(monkeypatch, lambda: authority_cli.put_envelope(
        None, tenant="acme", principal_id="admin", grants=["billing.*"], usd=1.0, max_actions=5, days=1.0))
    assert out["version"] == 1
    assert at_hook == before and all(s == before for s in later)


def test_put_envelope_still_refuses_match_all_patterns(production, monkeypatch):
    with pytest.raises(authority_cli.EnvelopeRefused, match="--all-capabilities"):
        authority_cli.put_envelope(None, tenant="acme", principal_id="admin", grants=["*"], usd=1.0, max_actions=5, days=1.0)
    # a prefixed pattern that covers every known capability is match-all too
    monkeypatch.setattr(authority_cli, "known_capabilities", lambda: ["billing.a", "billing.b"])
    with pytest.raises(authority_cli.EnvelopeRefused, match="every one of the 2"):
        authority_cli.put_envelope(None, tenant="acme", principal_id="admin", grants=["billing.*"], usd=1.0, max_actions=5, days=1.0)
    assert authority_cli.put_envelope(None, tenant="acme", principal_id="admin", grants=["*"], usd=1.0, max_actions=5, days=1.0,
                                      all_capabilities=True)["version"] == 1


def test_the_textual_rule_applies_when_the_names_cannot_be_read(production, monkeypatch):
    def broken(*a, **kw):
        raise RuntimeError("no manifests")

    monkeypatch.setattr(pilots, "capability", broken)
    assert authority_cli.known_capabilities() == []
    with pytest.raises(authority_cli.EnvelopeRefused, match="--all-capabilities"):
        authority_cli.put_envelope(None, tenant="acme", principal_id="admin", grants=["?*"], usd=1.0, max_actions=5, days=1.0)


def test_known_capabilities_leaves_the_environment_byte_identical_and_opens_no_store(production, tmp_path):
    env_before, files_before, disable_before = _environ_bytes(), sorted(tmp_path.iterdir()), logging.root.manager.disable
    assert authority_cli.known_capabilities()
    assert _environ_bytes() == env_before
    assert logging.root.manager.disable == disable_before
    assert sorted(tmp_path.iterdir()) == files_before == []


def test_the_names_are_exactly_the_pilot_registry_names(monkeypatch):
    for k in HIDDEN:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "test")
    assert authority_cli.known_capabilities() == sorted(s.name for s in pilots.build_pilot_registry().all())
