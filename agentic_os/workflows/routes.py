"""The Workflows routes of Projects (desktop sidecar and hosted): list the templates, see the records one can run on, preview the plan,
launch it, follow it, stop it.

Who may use them, checked on EVERY route, reads included:

* **The route policy** (``policies()``): each route is ``human_only`` with ``writes:decide``. The route layer judges writes before the
  handler; the reads (which that layer does not judge) are judged here with the same ``route_authz.authenticate`` and ``decide``, so an
  agent credential, an unverified one or nobody gets nothing from a workflow route.
* **The person and their tenant** (``person(request)``: on the installed app the session its local gate validated; on a hosted deployment the
  principal Projects names from a credential the server validated). A run is about the applications of ONE tenant: the installed app's
  person, or a hosted deployment's own tenant. Only that tenant's people reach its runs: the deployment's own credentials (operator,
  admin, a declared single owner) and the tenant's approver. A requester credential never does (launching gives a run authority, and a
  requester decides nothing), and another tenant's approver is refused as if the runs did not exist.
* **Financial data** (an overdue invoice, a payment) is shown only where the tenant holds the financial-data grant, as the gateway's own
  readers require (``authorization.tenant_holds_financial``); e-mail addresses in the list of records one can run on are masked as there.

Launching, stopping and following are POSTs: reading a run never changes it (``refresh`` follows it). The approvals a run waits for are
ordinary governed-write requests, decided on the Approvals screen (``/api/writes`` / the desktop's approvals), never here.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from fastapi import Body, HTTPException, Request

from agentic_os.app_kit.route_authz import RoutePolicy

from .runner import WorkflowError, WorkflowRunner

WHY = "starting, following or stopping a workflow gives, uses or ends the authority it proposes changes with: only a person decides that"
WHY_READ = ("a workflow's records, plans and runs hold the tenant's customers, invoices and payments: only that tenant's people who decide "
            "its changes see them")
_STATUS = {"not_found": 404, "invalid": 422, "conflict": 409, "unavailable": 503, "refused": 403, "blocked": 409, "duplicate": 409}
#: route -> capability name (all human_only, writes:decide)
ROUTES: Dict[str, str] = {
    "GET /api/workflows/templates": "workflows.read",
    "GET /api/workflows/templates/{template_id}/candidates": "workflows.read",
    "GET /api/workflows/runs": "workflows.read",
    "GET /api/workflows/runs/{run_id}": "workflows.read",
    "POST /api/workflows/templates/{template_id}/preview": "workflows.preview",
    "POST /api/workflows/runs": "workflows.launch",
    "POST /api/workflows/runs/{run_id}/refresh": "workflows.follow",
    "POST /api/workflows/runs/{run_id}/cancel": "workflows.cancel",
}
#: the templates that show financial data, and the applications whose financial data they read
FINANCIAL: Dict[str, tuple] = {"invoice_recovery": ("erpnext", "lago"), "payment_correction": ("erpnext",),
                                "support_escalation": ("erpnext",)}            # its sales orders, and a draft purchase order


def policies() -> Dict[str, RoutePolicy]:
    return {route: RoutePolicy(name, "human_only", permission="writes:decide", rationale=WHY_READ if route.startswith("GET ") else WHY)
            for route, name in ROUTES.items()}


def _http(e: WorkflowError) -> HTTPException:
    return HTTPException(_STATUS.get(e.code, 400), {"error": e.code, "detail": e.detail})


def route_refusal(request: Request, route: str) -> Optional[HTTPException]:
    """The route layer's decision for this request under this route's policy, made here for every workflow route (the route layer makes it
    for writes only), the same way. None when allowed."""
    from agentic_os.app_kit import route_authz as ra  # noqa: PLC0415
    policy = policies()[route]
    headers = {k.lower(): v for k, v in request.headers.items()}
    if len(request.headers.getlist("authorization")) > 1:   # one credential per request: a repeated one is a smuggling signal
        return HTTPException(400, {"error": "invalid", "detail": "one Authorization header per request"})
    if ra.HEADER_EXEC in headers:                       # an execution authorization is an agent's: never a person here
        return HTTPException(403, {"error": "refused", "detail": "this is a human decision and needs a person holding the permission"})
    try:
        ctx = ra.authenticate(headers, app_name="projects", policy=policy, body={}, path_params=dict(request.path_params), replay_guard=None)
    except Exception:  # noqa: BLE001 - a credential that cannot be judged is refused
        return HTTPException(403, {"error": "refused", "detail": "the presented credential did not verify"})
    ctx = ra.local_owner(request.scope, ctx)
    allowed, status, reason, _ = ra.decide(policy, ctx, {}, app_name="projects")
    if not allowed and ra.enforces(request.scope):
        return HTTPException(status, {"error": "refused" if status == 403 else "principal_required", "detail": reason})
    return None


def mount(app: Any, runner: WorkflowRunner, person: Callable[[Request], str]) -> Dict[str, RoutePolicy]:
    app.state.workflow_runner = runner
    from agentic_os.governed_writes.authorization import tenant_holds_financial  # noqa: PLC0415

    def require_person(request: Request, route: str) -> str:
        """Authenticate and authorize the caller for this route (route_authz: human_only + writes:decide) and return the person."""
        refused = route_refusal(request, route)        # reads AND writes: a write was judged by the route layer too; the same answer again
        if refused is not None:
            raise refused
        name = person(request)
        if not name:
            raise HTTPException(401, {"error": "principal_required", "detail": "Sign in to use workflows."})
        why = runner.launcher_refusal(name)
        if why:
            # another tenant's runs do not exist for this caller; a requester is told what it lacks
            raise HTTPException(404 if "another tenant" in why else 403, {"error": "not_found" if "another tenant" in why else "refused",
                                                                         "detail": "no such workflow" if "another tenant" in why else why})
        return name

    def financial(template_id: str) -> None:
        if not all(tenant_holds_financial(runner.tenant, s) for s in FINANCIAL.get(template_id, ())):
            from agentic_os import financial_access  # noqa: PLC0415
            raise HTTPException(403, {"error": "refused", "detail": financial_access.refusal("this workflow's data")})

    def guarded(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except WorkflowError as e:
            raise _http(e) from None

    def visible(view: Dict[str, Any]) -> bool:
        return all(tenant_holds_financial(runner.tenant, s) for s in FINANCIAL.get(str(view.get("template")), ()))

    @app.get("/api/workflows/templates")
    def _templates(request: Request) -> Dict[str, Any]:
        require_person(request, "GET /api/workflows/templates")
        return {"templates": runner.templates()}

    @app.get("/api/workflows/templates/{template_id}/candidates")
    def _candidates(template_id: str, request: Request, sample: bool = False) -> Dict[str, Any]:
        require_person(request, "GET /api/workflows/templates/{template_id}/candidates")
        financial(template_id)
        from agentic_os.agent_gateway.capabilities import mask_emails  # noqa: PLC0415  (the gateway readers' rule for lists of records)
        return {"candidates": mask_emails(guarded(lambda: runner.candidates(template_id, sample=sample))), "sample": sample}

    @app.post("/api/workflows/templates/{template_id}/preview")
    def _preview(template_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        name = require_person(request, "POST /api/workflows/templates/{template_id}/preview")
        financial(template_id)
        subject = body.get("subject_id")
        if set(body) - {"subject_id"} or not isinstance(subject, str) or not 0 < len(subject) <= 200:
            raise HTTPException(422, {"error": "invalid", "detail": "body: {subject_id}"})
        return guarded(lambda: runner.preview(template_id, subject, person=name))

    @app.post("/api/workflows/runs")
    def _launch(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        name = require_person(request, "POST /api/workflows/runs")
        t, subject, digest, sample = body.get("template_id"), body.get("subject_id"), body.get("digest"), body.get("sample", False)
        if (set(body) - {"template_id", "subject_id", "digest", "sample"} or not isinstance(t, str) or not isinstance(subject, str)
                or not isinstance(digest, str) or len(digest) != 64 or not isinstance(sample, bool)):
            raise HTTPException(422, {"error": "invalid", "detail": "body: {template_id, subject_id, digest (from the preview)[, sample]}"})
        financial(t)
        return guarded(lambda: runner.launch(t, subject, person=name, digest=digest, sample=sample))

    @app.get("/api/workflows/runs")
    def _runs(request: Request, limit: int = 30) -> Dict[str, Any]:
        require_person(request, "GET /api/workflows/runs")
        return {"runs": [v for v in guarded(lambda: runner.runs(limit=limit)) if visible(v)]}

    @app.get("/api/workflows/runs/{run_id}")
    def _run(run_id: str, request: Request) -> Dict[str, Any]:
        require_person(request, "GET /api/workflows/runs/{run_id}")
        view = guarded(lambda: runner.run(run_id))
        if not visible(view):
            raise HTTPException(404, {"error": "not_found", "detail": "no such run"})
        return view

    @app.post("/api/workflows/runs/{run_id}/refresh")
    def _refresh(run_id: str, request: Request) -> Dict[str, Any]:
        require_person(request, "POST /api/workflows/runs/{run_id}/refresh")
        if not visible(guarded(lambda: runner.run(run_id))):
            raise HTTPException(404, {"error": "not_found", "detail": "no such run"})
        return guarded(lambda: runner.refresh(run_id))

    @app.post("/api/workflows/runs/{run_id}/cancel")
    def _cancel(run_id: str, request: Request) -> Dict[str, Any]:
        name = require_person(request, "POST /api/workflows/runs/{run_id}/cancel")
        if not visible(guarded(lambda: runner.run(run_id))):
            raise HTTPException(404, {"error": "not_found", "detail": "no such run"})
        return guarded(lambda: runner.cancel(run_id, person=name))

    return policies()


def install(app: Any, writes: Any, *, desktop: bool, person: Callable[[Request], str], tenant: str,
            approvals_link: Callable[[str], str]) -> Dict[str, RoutePolicy]:
    """What Projects calls once its governed writes exist: the runner on the same writes, connections and context the rest of the app
    uses (the apps a person connected, read when a run needs them), and the routes. Templates register their context keys with
    Sidekick's capability registry so the person sees and sets them under Your context. With ``AGENTIC_OS_WORKFLOWS=off`` nothing is
    mounted (no route, no policy)."""
    import os  # noqa: PLC0415
    from agentic_os.governed_writes.workflow_actions import setting  # noqa: PLC0415
    if setting() == "off":
        return {}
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
                            tenant=tenant, context_store=context_store, approvals_path=approvals_link,
                            deciders=("local-owner",) if desktop else None,     # on the installed app only its session decides
                            single_person=desktop)                               # and a second approver never exists there
    return mount(app, runner, person)


__all__ = ["mount", "install", "policies", "ROUTES"]
