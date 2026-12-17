"""Extension points of the delegation plane: what the public kernel deliberately does not provide.

The public kernel serves delegation WITHIN one retailer (tenant): ceilings, grants, narrowing, revocation, and the per-call checks. Three
things are extension points, provided (if at all) by an edition that registers them at deployment time; the kernel never imports one:

* ``cross_tenant_isolation``: one deployment serving several retailers, isolated from each other. The provider implements
  :class:`CrossTenantIsolation`; the kernel asks it, for every pair of retailers in one store, whether they are isolated, and acts only
  on an answer of exactly ``True``;
* ``multi_retailer_admin``: administering ceilings and grants across retailers. The provider implements :class:`MultiRetailerAdmin`;
  the kernel asks it whether the person setting a second retailer's ceiling may administer that retailer;
* ``directory_identity``: people's identity and roles from a directory. The provider implements :class:`DirectoryIdentity`
  (``role_of(principal_id, tenant) -> role``).

Registration is closed for good once the process has a delegation service (``DelegationService`` seals the registry when it is
created) or when the deployment calls :func:`seal`: a provider cannot be added, replaced or removed after that, so nothing reached
during a call (a capability handler, a tool) can unlock anything. A provider must implement its point's method with the stated
arguments; presence alone authorises nothing, the kernel calls the method each time.

Where an extension point would be needed and none is registered, the kernel refuses with :class:`MissingCapability` (code
``missing_capability``) and changes nothing; it never falls back to something weaker. A deployment that only needs the basic grant
registers nothing.

This registry is a guard against code paths, not against code: any code running in the process can still change the process itself
(the same in-process limit as the rest of the gateway).
"""
from __future__ import annotations

import inspect
import threading
from typing import Any, Dict, Iterable, Optional, Protocol, runtime_checkable

from .delegation_ports import MissingCapability, PortRefused

CROSS_TENANT_ISOLATION = "cross_tenant_isolation"
MULTI_RETAILER_ADMIN = "multi_retailer_admin"
DIRECTORY_IDENTITY = "directory_identity"
EXTENSION_POINTS = (CROSS_TENANT_ISOLATION, MULTI_RETAILER_ADMIN, DIRECTORY_IDENTITY)


@runtime_checkable
class CrossTenantIsolation(Protocol):
    def isolates(self, tenant: str, other: str) -> bool:
        """Exactly ``True`` when ``tenant`` and ``other`` are isolated from each other in this deployment."""


@runtime_checkable
class MultiRetailerAdmin(Protocol):
    def may_administer(self, tenant: str, principal_id: str) -> bool:
        """Exactly ``True`` when ``principal_id`` (a verified person) may administer ``tenant``'s delegations."""


@runtime_checkable
class DirectoryIdentity(Protocol):
    def role_of(self, principal_id: str, tenant: str) -> str:
        """The role the directory holds for the person at the tenant, or ""."""


#: extension point -> (the method the kernel calls, how many positional arguments it passes)
METHODS = {CROSS_TENANT_ISOLATION: ("isolates", 2), MULTI_RETAILER_ADMIN: ("may_administer", 2), DIRECTORY_IDENTITY: ("role_of", 2)}


class RegistrationClosed(RuntimeError):
    """The registry is sealed (a delegation service exists, or :func:`seal` was called) or the point already has its provider."""


class ExtensionRefused(PortRefused):
    """A registered provider answered no. ``code`` is ``extension_refused``; ``capability`` names the extension point."""

    def __init__(self, capability: str) -> None:
        super().__init__("extension_refused")
        self.capability = capability
        self.args = (f"extension_refused: the {capability} provider did not allow this; refused, nothing changed",)


_lock = threading.Lock()
_providers: Dict[str, Any] = {}
_sealed = False

__all__ = ["CROSS_TENANT_ISOLATION", "DIRECTORY_IDENTITY", "EXTENSION_POINTS", "METHODS", "MULTI_RETAILER_ADMIN", "CrossTenantIsolation",
           "DirectoryIdentity", "ExtensionRefused", "MissingCapability", "MultiRetailerAdmin", "RegistrationClosed", "admit_retailers",
           "provider", "register", "require", "seal", "sealed"]


def _check(name: str, impl: Any) -> None:
    method, arity = METHODS[name]
    if impl is None or isinstance(impl, type):
        raise TypeError(f"{name} is provided by an instance implementing {method}(), not {impl!r}")
    fn = getattr(impl, method, None)
    if not callable(fn):
        raise TypeError(f"{name} is provided by an object with a {method}() method")
    try:
        inspect.signature(fn).bind(*(["x"] * arity))
    except (TypeError, ValueError):
        raise TypeError(f"{name}: {method}() must take exactly {arity} positional arguments") from None


def register(name: str, impl: Any) -> None:
    """An edition provides an extension point, at deployment time, once. Refused after :func:`seal` (or once a delegation service
    exists), for a point that already has a provider, for an unknown point, and for an object without the point's method."""
    if name not in EXTENSION_POINTS:
        raise ValueError(f"no such extension point: {name!r}")
    _check(name, impl)
    with _lock:
        if _sealed:
            raise RegistrationClosed("extension points are registered at deployment time, before the delegation service starts")
        if name in _providers:
            raise RegistrationClosed(f"{name} already has a provider; it is not replaced")
        _providers[name] = impl


def seal() -> None:
    """Close registration for the life of the process."""
    global _sealed
    with _lock:
        _sealed = True


def sealed() -> bool:
    with _lock:
        return _sealed


def provider(name: str) -> Optional[Any]:
    with _lock:
        return _providers.get(name)


def require(name: str) -> Any:
    """The registered provider, or :class:`MissingCapability`."""
    impl = provider(name)
    if impl is None:
        raise MissingCapability(name)
    return impl


def admit_retailers(tenant: str, others: Iterable[str], *, administered_by: str = "") -> None:
    """``tenant`` shares a store with ``others``: allowed only with both extension points registered, the isolation provider answering
    exactly ``True`` for every pair, and (when a person is setting it up: ``administered_by``) the admin provider answering exactly
    ``True`` for that person and tenant. Raises :class:`MissingCapability` or :class:`ExtensionRefused`; returns None when allowed."""
    others = sorted(set(others) - {tenant})
    if not others:
        return
    admin = require(MULTI_RETAILER_ADMIN)
    isolation = require(CROSS_TENANT_ISOLATION)
    for other in others:
        try:
            ok = isolation.isolates(tenant, other)
        except Exception:  # noqa: BLE001 - a provider that fails allows nothing
            ok = False
        if ok is not True:
            raise ExtensionRefused(CROSS_TENANT_ISOLATION)
    if administered_by:
        try:
            ok = admin.may_administer(tenant, administered_by)
        except Exception:  # noqa: BLE001
            ok = False
        if ok is not True:
            raise ExtensionRefused(MULTI_RETAILER_ADMIN)


def _reset_for_tests() -> None:
    """Test isolation only: forget every provider and reopen registration. Never called by the kernel."""
    global _sealed
    with _lock:
        _providers.clear()
        _sealed = False
