"""The installed app's configuration routes (agentic_os/installation_config.py): one view of the models, the connected apps and the linked suite
services, and the three changes the browser makes besides the model and app screens it already has.

    GET    /api/installation-config                       the view (no key, no secret: an endpoint says only whether a key is kept)
    POST   /api/installation-config/linked                {id, url, label?}: link a suite service at an address
    DELETE /api/installation-config/linked/{service_id}   forget it
    POST   /api/installation-config/suite-env             {path?}: write the suite's generated model environment (and remember where)
    DELETE /api/installation-config/suite-env             stop writing it, and delete the file this app wrote (?drop_path=<path>, repeated: stop tracking these
                                                          copies out of reach, as the person was shown them)
    POST   /api/installation-config/import                {path}: import the suite's connection manifest (workstream A's bootstrap); allow_hosts?: outside hosts allowed for its keys

Behind the desktop gate only, like "Your context": every route needs the person's own session (``require_local_person``) and every change is
``human_only``. An agent never changes the configuration through these routes.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import Body, HTTPException, Query, Request

from agentic_os.app_kit.route_authz import RoutePolicy
from agentic_os.user_context.model import ContextError

from .desktop_api import require_local_person

WHY = "only the person who opened the installed app from its launcher: the session the local gate validated"

#: route -> capability name
ROUTES: Dict[str, str] = {
    "POST /api/installation-config/linked": "installation_config.link",
    "DELETE /api/installation-config/linked/{service_id}": "installation_config.unlink",
    "POST /api/installation-config/suite-env": "installation_config.suite_env",
    "DELETE /api/installation-config/suite-env": "installation_config.suite_env_forget",
    "POST /api/installation-config/import": "installation_config.import_manifest",
}


def policies() -> Dict[str, RoutePolicy]:
    return {route: RoutePolicy(name, "human_only", permission="writes:decide", rationale=WHY) for route, name in ROUTES.items()}


def _err(e: ContextError) -> HTTPException:
    status = 409 if e.code in ("store_unavailable", "credentials_unavailable") else 422
    return HTTPException(status, {"error": e.code, "detail": e.message})


def mount(app: Any, *, config: Any) -> Dict[str, RoutePolicy]:
    """Mount the routes over ``config`` (an :class:`agentic_os.installation_config.InstallationConfig`) and return their policies."""
    app.state.installation_config = config

    @app.get("/api/installation-config")
    def _view(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        return config.status()

    @app.post("/api/installation-config/linked")
    def _link(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        require_local_person(request)
        try:
            row = config.link(body.get("id"), body.get("url"), label=body.get("label") or "", source="person")
        except ContextError as e:
            raise _err(e) from None
        return {"linked": row, **config.status()}

    @app.delete("/api/installation-config/linked/{service_id}")
    def _unlink(service_id: str, request: Request) -> Dict[str, Any]:
        require_local_person(request)
        return {"unlinked": config.unlink(service_id), **config.status()}

    @app.post("/api/installation-config/suite-env")
    def _suite_env(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        require_local_person(request)
        try:
            written = config.write_suite_env((body or {}).get("path") or None)
        except ContextError as e:
            raise _err(e) from None
        return {"written": written, **config.status()}

    @app.delete("/api/installation-config/suite-env")
    def _suite_env_forget(request: Request, drop_pending: bool = False, drop_path: Optional[List[str]] = Query(default=None)) -> Dict[str, Any]:
        require_local_person(request)
        # drop_path: the person's explicit choice to stop tracking these copies that wait for removal, as they were shown (each dropped path
        # is named in the answer; any other waiting copy stays tracked and is named too). drop_pending alone no longer drops anything unseen.
        if drop_pending and not drop_path:
            raise _err(ContextError("drop_paths_required", "Name the copies to stop tracking (drop_path), as they were shown; nothing was changed."))
        try:
            return {"forgotten": config.forget_suite_env(drop_paths=drop_path), **config.status()}
        except ContextError as e:
            raise _err(e) from None

    @app.post("/api/installation-config/import")
    def _import(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        require_local_person(request)
        try:
            imported = config.import_manifest(body.get("path"), allow_hosts=body.get("allow_hosts") or ())
        except ContextError as e:
            raise _err(e) from None
        return {"imported": imported, **config.status()}

    return policies()


__all__ = ["ROUTES", "mount", "policies"]
