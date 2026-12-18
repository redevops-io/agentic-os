"""The Workflows routes of Projects (desktop sidecar and hosted): list the templates, see the records one can run on, preview the plan,
launch it, follow it, stop it.

Every route needs an identified PERSON (``person(request)``: on the installed app the session its local gate validated; on a hosted
deployment the signed-in principal). Launching and stopping are ``human_only``: no agent credential reaches them, so an agent can never
start a workflow and so never gives itself the authority a run carries. The approvals a run waits for are ordinary governed-write
requests, decided on the Approvals screen (``/api/writes`` / the desktop's approvals), never here.
"""
from __future__ import annotations

from typing import Any, Callable, Dict

from fastapi import Body, HTTPException, Request

from agentic_os.app_kit.route_authz import RoutePolicy

from .runner import WorkflowError, WorkflowRunner

WHY = "starting or stopping a workflow gives or ends the authority it proposes changes with: only a person decides that"
_STATUS = {"not_found": 404, "invalid": 422, "conflict": 409, "unavailable": 503, "refused": 403, "blocked": 409, "duplicate": 409}
#: route -> capability name (all human_only)
ROUTES: Dict[str, str] = {
    "POST /api/workflows/templates/{template_id}/preview": "workflows.preview",
    "POST /api/workflows/runs": "workflows.launch",
    "POST /api/workflows/runs/{run_id}/cancel": "workflows.cancel",
}


def policies() -> Dict[str, RoutePolicy]:
    return {route: RoutePolicy(name, "human_only", permission="writes:decide", rationale=WHY) for route, name in ROUTES.items()}


def _http(e: WorkflowError) -> HTTPException:
    return HTTPException(_STATUS.get(e.code, 400), {"error": e.code, "detail": e.detail})


def mount(app: Any, runner: WorkflowRunner, person: Callable[[Request], str]) -> Dict[str, RoutePolicy]:
    app.state.workflow_runner = runner

    def who(request: Request) -> str:
        name = person(request)
        if not name:
            raise HTTPException(401, {"error": "principal_required", "detail": "Sign in to use workflows."})
        return name

    def guarded(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except WorkflowError as e:
            raise _http(e) from None

    @app.get("/api/workflows/templates")
    def _templates(request: Request) -> Dict[str, Any]:
        who(request)
        return {"templates": runner.templates()}

    @app.get("/api/workflows/templates/{template_id}/candidates")
    def _candidates(template_id: str, request: Request, sample: bool = False) -> Dict[str, Any]:
        who(request)
        return {"candidates": guarded(lambda: runner.candidates(template_id, sample=sample)), "sample": sample}

    @app.post("/api/workflows/templates/{template_id}/preview")
    def _preview(template_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        name = who(request)
        subject = body.get("subject_id")
        if set(body) - {"subject_id"} or not isinstance(subject, str) or not 0 < len(subject) <= 200:
            raise HTTPException(422, {"error": "invalid", "detail": "body: {subject_id}"})
        return guarded(lambda: runner.preview(template_id, subject, person=name))

    @app.post("/api/workflows/runs")
    def _launch(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        name = who(request)
        t, subject, digest, sample = body.get("template_id"), body.get("subject_id"), body.get("digest"), body.get("sample", False)
        if (set(body) - {"template_id", "subject_id", "digest", "sample"} or not isinstance(t, str) or not isinstance(subject, str)
                or not isinstance(digest, str) or len(digest) != 64 or not isinstance(sample, bool)):
            raise HTTPException(422, {"error": "invalid", "detail": "body: {template_id, subject_id, digest (from the preview)[, sample]}"})
        return guarded(lambda: runner.launch(t, subject, person=name, digest=digest, sample=sample))

    @app.get("/api/workflows/runs")
    def _runs(request: Request, limit: int = 30) -> Dict[str, Any]:
        who(request)
        return {"runs": guarded(lambda: runner.runs(limit=limit))}

    @app.get("/api/workflows/runs/{run_id}")
    def _run(run_id: str, request: Request) -> Dict[str, Any]:
        who(request)
        return guarded(lambda: runner.run(run_id))

    @app.post("/api/workflows/runs/{run_id}/cancel")
    def _cancel(run_id: str, request: Request) -> Dict[str, Any]:
        name = who(request)
        return guarded(lambda: runner.cancel(run_id, person=name))

    return policies()


def install(app: Any, writes: Any, *, desktop: bool, person: Callable[[Request], str], tenant: str,
            approvals_link: Callable[[str], str]) -> Dict[str, RoutePolicy]:
    """What Projects calls once its governed writes exist: the runner on the same writes, connections and context the rest of the app
    uses (the apps a person connected, read when a run needs them), and the routes. Templates register their context keys with
    Sidekick's capability registry so the person sees and sets them under Your context."""
    import os  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    from .connections import Connections  # noqa: PLC0415
    from .templates import register as register_templates  # noqa: PLC0415
    context_store = None
    try:
        from agentic_os.user_context import store as _ucs  # noqa: PLC0415
        context_store = _ucs.from_env()
    except Exception:  # noqa: BLE001 - no context store: every template runs on its defaults
        context_store = None
    try:
        register_templates()
    except Exception:  # noqa: BLE001 - Your context then lists no workflow keys; the templates still read their defaults
        pass
    connections = Connections.from_app_connections(writes.writers, lambda: getattr(app.state, "app_connections", None))
    runner = WorkflowRunner(writes, connections, Path(os.environ.get("AGENTIC_OS_WRITES_DIR", "").strip() or ".") / "workflows",
                            tenant=tenant, context_store=context_store, approvals_path=approvals_link)
    return mount(app, runner, person)


__all__ = ["mount", "install", "policies", "ROUTES"]
