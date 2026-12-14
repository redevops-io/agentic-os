"""Grants for test fixtures (tests only; nothing in the product enumerates grants this way).

A mission has no default grant and ``"*"`` is refused (``agentic_os/mission/grants.py``). A test whose subject is not
grants still has to name the permissions its mission runs under. ``registry_grants`` names exactly the permissions the
capabilities registered in the fixture's registry require at the moment it is called: a capability registered later is
not covered, and the list is checked like any other caller's grants. Tests of the grant rule itself name literal grants.
"""
from __future__ import annotations

from agentic_os.mission.grants import known_permissions


def registry_grants(runtime_or_registry) -> list[str]:
    registry = getattr(runtime_or_registry, "registry", runtime_or_registry)
    return sorted(known_permissions(registry))
