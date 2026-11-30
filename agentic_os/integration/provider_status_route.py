"""The provider onboarding and status routes (data only; the screen is somebody else's).

    GET   /api/integrations/providers                              what each known provider needs of an account (before any connection exists)
    GET   /api/integrations/bindings                               the status of every connection of the tenant
    GET   /api/integrations/bindings/{binding_id}/status           one connection: credentials present, check, scopes, approvals, setup needed
    POST  /api/integrations/bindings/{binding_id}/check            run the provider's connectivity check once and record the result
    POST  /api/integrations/bindings/{binding_id}/attestations     the owner records where a provider approval stands {item, state, evidence_ref}

Every route needs the control token (``AGENTIC_OS_CONTROL_TOKEN``, ``Authorization: Bearer``), reads included: the answers say which accounts
exist and what is missing. Opt-in: nothing is mounted unless ``AGENTIC_OS_INTEGRATIONS_STATUS=1``. The tenant is the ``tenant`` query parameter
(Community has one tenant boundary per call; resolving a tenant from a credential or a webhook is Enterprise). A credential value is never
in an answer, a log line or a stored row.

Configuration: ``AGENTIC_OS_BINDINGS_DB`` (the binding store), ``AGENTIC_OS_INTEGRATION_STATUS_DB`` (the status store); credentials are read by
reference from the process environment (a binding's ``credential_ref`` names an environment variable) unless a secret store is passed in.
Connectivity checks are the ones the deployment registers; with none registered the answer says so.
"""
# No `from __future__ import annotations` here: FastAPI resolves the handlers' annotations (Request, Header) from the enclosing scope.
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from .provider_status import APPROVAL_STATES, ProviderStatusService

ENV_ENABLE = "AGENTIC_OS_INTEGRATIONS_STATUS"
ENV_BINDINGS_DB = "AGENTIC_OS_BINDINGS_DB"
ENV_STATUS_DB = "AGENTIC_OS_INTEGRATION_STATUS_DB"
ENV_STATE_DIR = "AGENTIC_OS_STATE_DIR"
DEFAULT_TENANT = "default"


@dataclass(frozen=True)
class Reply:
    status: int
    body: Any


def handle(service: ProviderStatusService, method: str, path: str, query: Optional[Mapping[str, str]] = None, body: Optional[Mapping[str, Any]] = None,
           *, actor: str = "control-token") -> Reply:
    """The routes as a pure function of the request; the HTTP layer authenticates and moves bytes."""
    q = query or {}
    tenant = q.get("tenant") or DEFAULT_TENANT
    parts = [p for p in path.strip("/").split("/") if p]
    if parts[:2] != ["api", "integrations"]:
        return Reply(404, {"error": "not found"})
    rest = parts[2:]
    m = method.upper()
    try:
        if rest == ["providers"] and m == "GET":
            return Reply(200, {"providers": service.catalog()})
        if rest == ["bindings"] and m == "GET":
            return Reply(200, {"tenant": tenant, "bindings": service.statuses(tenant)})
        if len(rest) == 3 and rest[0] == "bindings":
            bid, action = rest[1], rest[2]
            if action == "status" and m == "GET":
                return Reply(200, service.status(tenant, bid))
            if action == "check" and m == "POST":
                return Reply(200, service.check(tenant, bid, actor=actor))
            if action == "attestations" and m == "POST":
                b = body or {}
                item, state = str(b.get("item", "")), str(b.get("state", ""))
                if state not in APPROVAL_STATES:
                    return Reply(400, {"error": f"state must be one of {list(APPROVAL_STATES)}"})
                service.attest(tenant, bid, item, state, actor=actor, evidence_ref=str(b.get("evidence_ref", "")))
                return Reply(200, service.status(tenant, bid))
            return Reply(405, {"error": "method not allowed"})
    except KeyError:
        return Reply(404, {"error": "no such binding"})
    except ValueError as e:
        return Reply(400, {"error": str(e)[:200]})
    return Reply(404, {"error": "not found"})


def mount(app: Any, service: ProviderStatusService) -> None:
    from fastapi import Header, Request
    from fastapi.responses import JSONResponse
    from agentic_os.mission.control_auth import require_control_token

    async def _do(request: Request, authorization: Optional[str], path: str) -> JSONResponse:
        require_control_token(authorization)
        body = None
        if request.method == "POST":
            try:
                body = await request.json() if int(request.headers.get("content-length", "0") or 0) else {}
            except Exception:  # noqa: BLE001
                return JSONResponse({"error": "malformed json"}, status_code=400)
        r = handle(service, request.method, path, dict(request.query_params), body)
        return JSONResponse(r.body, status_code=r.status)

    @app.get("/api/integrations/providers")
    async def _providers(request: Request, authorization: Optional[str] = Header(default=None)):
        return await _do(request, authorization, "/api/integrations/providers")

    @app.get("/api/integrations/bindings")
    async def _bindings(request: Request, authorization: Optional[str] = Header(default=None)):
        return await _do(request, authorization, "/api/integrations/bindings")

    @app.get("/api/integrations/bindings/{binding_id}/status")
    async def _status(binding_id: str, request: Request, authorization: Optional[str] = Header(default=None)):
        return await _do(request, authorization, f"/api/integrations/bindings/{binding_id}/status")

    @app.post("/api/integrations/bindings/{binding_id}/check")
    async def _check(binding_id: str, request: Request, authorization: Optional[str] = Header(default=None)):
        return await _do(request, authorization, f"/api/integrations/bindings/{binding_id}/check")

    @app.post("/api/integrations/bindings/{binding_id}/attestations")
    async def _attest(binding_id: str, request: Request, authorization: Optional[str] = Header(default=None)):
        return await _do(request, authorization, f"/api/integrations/bindings/{binding_id}/attestations")


def _state_path(env: Mapping[str, str], name: str) -> str:
    return os.path.join(env.get(ENV_STATE_DIR) or os.path.join(os.path.expanduser("~"), ".agentic-os"), name)


def install_from_env(app: Any, env: Optional[Mapping[str, str]] = None, *, probes: Optional[Mapping[str, Callable]] = None, secrets: Any = None,
                     clock: Optional[Callable[[], float]] = None) -> Optional[ProviderStatusService]:
    """Opt-in wiring: ``None`` and nothing mounted unless ``AGENTIC_OS_INTEGRATIONS_STATUS=1``. Fails closed (no route) when a store cannot open."""
    env = os.environ if env is None else env
    if env.get(ENV_ENABLE) != "1":
        return None
    import sqlite3
    try:
        from .bindings import BindingStore
        from .provider_status import EnvSecretStore
        kw: Dict[str, Any] = {"clock": clock} if clock else {}
        bindings = BindingStore(env.get(ENV_BINDINGS_DB) or _state_path(env, "bindings.db"), **kw)
        service = ProviderStatusService(env.get(ENV_STATUS_DB) or _state_path(env, "integration_status.db"), bindings, secrets or EnvSecretStore(env),
                                        probes=probes, **kw)
    except (sqlite3.Error, OSError, ValueError, ImportError):
        return None
    mount(app, service)
    return service
