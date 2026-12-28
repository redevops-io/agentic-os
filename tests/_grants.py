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


def path_registry():
    """A small mission registry for doubles of the runtime used by the gateway, inbound and Sidekick paths
    (``agentic_os/mission/path_grants.py``): one read-only capability (``ops:read``) and one side-effecting one (``ops:write``)."""
    from agentic_os.mission.registry import CapabilityRegistry   # noqa: PLC0415
    from agentic_os.mission.types import CapabilityManifest, CapabilitySpec   # noqa: PLC0415
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("ops", [
        CapabilitySpec("ops.read", "ops", provides=["ops_report"], permissions=["ops:read"]),
        CapabilitySpec("ops.write", "ops", provides=["ops_change"], permissions=["ops:write"], side_effecting=True),
    ]))
    return reg
