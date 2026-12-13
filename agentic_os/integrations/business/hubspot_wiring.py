"""Glue between agentic-os's HubSpot policy and the ``redevops-connectors`` OAuth client. Optional: needs the connectors release that has
``providers.hubspot_auth`` (the policy, store and lifecycle modules do not import it).

``build_access`` is the one place a ``HubSpotAccess`` is made for a person: it takes the connection a completed connect produced, builds the adapter bound to
THAT connection's token (and no other), records the agent acting for the person, and ties in the principal-scoped store and the disconnect lifecycle.
``lifecycle_hooks`` adapts a connectors ``HubSpotOAuthClient`` to the callables ``DisconnectLifecycle`` takes.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, Dict, Optional

from .hubspot_authz import (EffectivePrincipal, HubSpotAccess, HubSpotConnectionRecord, Workload)
from .hubspot_lifecycle import DisconnectTarget


def build_access(client: Any, connection: Any, workload: Workload, principal: EffectivePrincipal, *, transport: Any, resolver: Any,
                 store: Any = None, lifecycle: Any = None, record_scope: str = "unknown", adapter_kwargs: Optional[Dict[str, Any]] = None) -> HubSpotAccess:
    """``client``: a ``HubSpotOAuthClient``; ``connection``: its ``HubSpotConnection`` (from ``complete``). The adapter is bound to that connection's token."""
    from redevops_connectors.providers.hubspot import HubSpotAdapter  # noqa: PLC0415
    from redevops_connectors.providers.hubspot_auth import HubSpotAuth  # noqa: PLC0415
    auth = HubSpotAuth.oauth(client, connection, agent=principal.agent)
    adapter = HubSpotAdapter(transport=transport, resolver=resolver, auth=auth, **(adapter_kwargs or {}))
    return HubSpotAccess(HubSpotConnectionRecord.from_connector(connection, record_scope=record_scope), workload, principal, adapter, store=store, lifecycle=lifecycle)


def service_key_access(resolver: Any, ref: str, workload: Workload, principal: EffectivePrincipal, *, transport: Any, connection_id: str = "", tenant: str = "",
                       hub_id: str = "", store: Any = None, lifecycle: Any = None, adapter_kwargs: Optional[Dict[str, Any]] = None) -> HubSpotAccess:
    """A service-key access. Policy admits it only for TECHNICAL_TESTING (an attested test account) and UNATTENDED_NON_AI."""
    from redevops_connectors.providers.hubspot import HubSpotAdapter  # noqa: PLC0415
    from redevops_connectors.providers.hubspot_auth import HubSpotAuth  # noqa: PLC0415
    tenant = tenant or principal.tenant                  # a key used by a person of a tenant is that tenant's connection (the policy compares tenants strictly)
    auth = HubSpotAuth.service_key(resolver, ref, principal=principal.id, tenant=tenant, hub_id=hub_id, agent=principal.agent)
    rec = HubSpotConnectionRecord(connection_id=connection_id or auth.identity.connection_id, principal=principal.id, tenant=tenant, authorization_mode="SERVICE_KEY",
                                  credential_ref=ref, hub_id=hub_id)
    return HubSpotAccess(rec, workload, principal, HubSpotAdapter(transport=transport, resolver=resolver, auth=auth, **(adapter_kwargs or {})),
                         store=store, lifecycle=lifecycle)


def lifecycle_hooks(client: Any, resolver: Any = None) -> Dict[str, Callable]:
    """The ``revoke`` / ``delete_credential`` / ``credential_absent`` callables of ``DisconnectLifecycle`` for a connectors ``HubSpotOAuthClient``.
    ``resolver``: the secret store a SERVICE_KEY connection's key reference lives in (the OAuth client does not manage it). Deleting the reference removes
    it from this platform only: the key itself stays valid at HubSpot until its owner deletes it there, and the deletion receipt says so."""
    from redevops_connectors.providers.hubspot_auth import HubSpotAuthError  # noqa: PLC0415

    def revoke(t: DisconnectTarget) -> Any:
        try:
            return client.revoke(t.credential_ref, t.principal, t.tenant)
        except HubSpotAuthError as e:
            if e.code == "connection_unknown":          # the credential is already gone (a crash after it was deleted): there is no token left to revoke
                return SimpleNamespace(state="token_unavailable", http_status=0, residual_access_until=0.0)
            raise

    def delete_credential(t: DisconnectTarget) -> bool:
        if t.mode == "SERVICE_KEY":
            deleter = getattr(resolver, "delete", None)
            if not callable(deleter):
                raise RuntimeError("no secret store was given that can delete a service-key reference")
            deleter(t.credential_ref)
            return True
        try:
            return bool(client.delete_credential(t.credential_ref, t.principal, t.tenant))
        except HubSpotAuthError as e:
            if e.code == "connection_unknown":
                return True
            raise

    def absent(t: DisconnectTarget) -> bool:
        if t.mode == "SERVICE_KEY":
            try:
                resolver.resolve(t.credential_ref)
            except Exception:  # noqa: BLE001 - not resolvable is what "absent" means
                return True
            return False
        return not client.credential_present(t.credential_ref)

    return {"revoke": revoke, "delete_credential": delete_credential, "credential_absent": absent}
