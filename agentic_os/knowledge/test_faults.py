"""Fault injection for the installed-app harness ONLY: makes the facts of every answer fail as ``timeout`` or ``not_processed``.

It works only in a sidecar built as a fault-injection TEST build: ``packaging/build-sidecar.sh`` with ``REDEVOPS_TEST_FAULT_BUILD=1`` writes
the module ``agentic_os/knowledge/_test_build.py`` (``ENABLED = True``) into the frozen build. The repository has no such module, and a
production build never writes it, so :func:`build_enabled` is False there whatever the environment holds: there is no runtime switch,
and the route that sets a fault (``POST /api/test/fact-faults``) is not mounted at all. ``tests/test_fact_freshness_and_faults.py`` pins
both.
"""
from __future__ import annotations

import threading
from typing import Iterable, Optional, Set

KNOWN = ("timeout", "not_processed")
_FAULTS: Set[str] = set()
_LOCK = threading.Lock()


def build_enabled() -> bool:
    try:
        from . import _test_build                              # present only in a fault-injection test build
    except ImportError:
        return False
    return getattr(_test_build, "ENABLED", False) is True


def set_faults(names: Iterable[str]) -> Set[str]:
    if not build_enabled():
        raise PermissionError("fault injection exists only in a test build")
    wanted = {n for n in names if n in KNOWN}
    with _LOCK:
        _FAULTS.clear()
        _FAULTS.update(wanted)
        return set(_FAULTS)


def active() -> Optional[str]:
    """The fault to raise now, or None. Always None outside a test build."""
    if not build_enabled():
        return None
    with _LOCK:
        return next((n for n in KNOWN if n in _FAULTS), None)
