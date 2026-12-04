"""The applications of the person at a server behind the local gate (the one-time link), and of the agents they connect.

What those agents do is recorded under the tenant ``local``. The same person is the deployment's own tenant everywhere else
(``PROJECTS_TENANT``, else ``default``: their notes, their dashboards, the agents issued a token on the command line), and
that is where a server that ran before the gate existed keeps its applications. ``OwnerApps`` is the application store with
those two read as one for ``local``, so nothing installed for this person is missing from their screen or from an agent they
connect. It is used only behind the gate, which admits nobody else.

Every other tenant is passed on unchanged: ``local`` never reads or changes an application of a tenant that is not the
deployment's own, and no other tenant reads what is kept under ``local``.

Both may hold an application with the same id. The one installed first keeps the plain id; the other is listed as
``<id>.<its tenant>`` (an application's own id has no dot), so neither hides the other.
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

OWNER = "local"


def deployment_tenant() -> str:
    return os.environ.get("PROJECTS_TENANT", "").strip() or "default"


class OwnerApps:
    def __init__(self, store: Any, tenant: Optional[str] = None) -> None:
        self._store = store
        self._tenants = tuple(dict.fromkeys((OWNER, tenant or deployment_tenant())))

    def __getattr__(self, name: str) -> Any:                  # what is not about one tenant's application: the catalog, the clock
        return getattr(self._store, name)

    def _by_age(self, app_id: str) -> List[str]:
        """The person's tenants that have this application, the one that had it first in front."""
        have = [(self._store.first_installed(t, app_id), t) for t in self._tenants]
        return [t for at, t in sorted((h for h in have if h[0] is not None), key=lambda h: h[0])]

    def _at(self, tenant: str, app_id: str) -> Tuple[str, str]:
        """Where an application is kept: (tenant, its own id there)."""
        if tenant != OWNER:
            return tenant, app_id
        plain, dot, named = app_id.partition(".")
        if dot:
            return (named, plain) if named in self._tenants else (OWNER, app_id)
        return next(iter(self._by_age(app_id)), OWNER), app_id

    def current(self, tenant: str, app_id: str) -> Optional[Dict[str, Any]]:
        at, plain = self._at(tenant, app_id)
        found = self._store.current(at, plain)
        if found is None or plain == app_id:
            return found
        return {**found, "id": app_id, "definition": {**found["definition"], "name": f"{found['definition']['name']} ({at})"}}

    def installed(self, tenant: str) -> List[Dict[str, Any]]:
        if tenant != OWNER:
            return self._store.installed(tenant)
        ids = sorted({a["id"] for t in self._tenants for a in self._store.installed(t)})
        names = [n for i in ids for n in (i, *(f"{i}.{t}" for t in self._by_age(i)[1:]))]
        return [a for a in (self.current(OWNER, n) for n in names) if a is not None]

    def install(self, tenant: str, definition: Any, *, by: str) -> Dict[str, Any]:
        return self._store.install(self._at(tenant, definition["id"])[0], definition, by=by)   # a newer version replaces the one there is

    def import_bundle(self, tenant: str, bundle: Any, *, by: str) -> Dict[str, Any]:
        return self._store.import_bundle(self._at(tenant, bundle["definition"]["id"])[0], bundle, by=by)

    def collection(self, tenant: str, app_id: str, name: str) -> Dict[str, Any]:
        return self._store.collection(*self._at(tenant, app_id), name)

    def records(self, tenant: str, app_id: str, name: str, limit: int = 100) -> List[Dict[str, Any]]:
        return self._store.records(*self._at(tenant, app_id), name, limit)

    def counts(self, tenant: str, app_id: str) -> Dict[str, int]:
        return self._store.counts(*self._at(tenant, app_id))

    def export_bundle(self, tenant: str, app_id: str, *, by: str) -> Dict[str, Any]:
        return self._store.export_bundle(*self._at(tenant, app_id), by=by)

    def add(self, tenant: str, app_id: str, name: str, values: Any, *, by: str, record_id: str = "") -> Dict[str, Any]:
        return self._store.add(*self._at(tenant, app_id), name, values, by=by, record_id=record_id)

    def update(self, tenant: str, app_id: str, name: str, record_id: str, values: Any, *, revision: int, by: str) -> Dict[str, Any]:
        return self._store.update(*self._at(tenant, app_id), name, record_id, values, revision=revision, by=by)


__all__ = ["OwnerApps", "OWNER", "deployment_tenant"]
