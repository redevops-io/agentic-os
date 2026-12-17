"""Extension points of the delegation plane: what the public kernel deliberately does not provide.

The public kernel serves delegation WITHIN one retailer (tenant): ceilings, grants, narrowing, revocation, and the per-call checks. Three
things are extension points, provided (if at all) by an edition that registers them at start-up; the kernel never imports one:

* ``cross_tenant_isolation``: one deployment serving several retailers, isolated from each other;
* ``multi_retailer_admin``: administering ceilings and grants across retailers;
* ``directory_identity``: people's identity and roles from a directory (a role registry: ``(principal_id, tenant) -> role``).

Where one would be needed and none is registered, the kernel refuses with :class:`MissingCapability` (code ``missing_capability``) and
changes nothing; it never falls back to something weaker. A deployment that only needs the basic grant registers nothing.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, Optional

from .delegation_ports import MissingCapability

CROSS_TENANT_ISOLATION = "cross_tenant_isolation"
MULTI_RETAILER_ADMIN = "multi_retailer_admin"
DIRECTORY_IDENTITY = "directory_identity"
EXTENSION_POINTS = (CROSS_TENANT_ISOLATION, MULTI_RETAILER_ADMIN, DIRECTORY_IDENTITY)

_lock = threading.Lock()
_providers: Dict[str, Any] = {}

__all__ = ["CROSS_TENANT_ISOLATION", "EXTENSION_POINTS", "MULTI_RETAILER_ADMIN", "MissingCapability", "DIRECTORY_IDENTITY", "provider", "register",
           "require", "unregister"]


def register(name: str, impl: Any) -> None:
    """An edition provides an extension point (at start-up). Only the names above exist."""
    if name not in EXTENSION_POINTS:
        raise ValueError(f"no such extension point: {name!r}")
    if impl is None:
        raise ValueError("an extension point is provided by an object, not None")
    with _lock:
        _providers[name] = impl


def unregister(name: str) -> None:
    with _lock:
        _providers.pop(name, None)


def provider(name: str) -> Optional[Any]:
    with _lock:
        return _providers.get(name)


def require(name: str) -> Any:
    """The registered provider, or :class:`MissingCapability`."""
    impl = provider(name)
    if impl is None:
        raise MissingCapability(name)
    return impl
