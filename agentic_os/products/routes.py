"""HTTP routes added to the Projects API when a products registry is configured.

``GET /api/products`` lists the registered products with their live status; the decision routes carry a person's click
to the product (``approvals.py``). Every write route here is ``human_only`` (``PRODUCT_ROUTE_POLICIES``): an agent or a
service credential never stands in for the person, and in the production profile Projects refuses an unauthenticated call
before the handler runs. Each route needs an identifiable principal (``principal.py``); there is no ``actor`` in any body.
"""
from __future__ import annotations

import ipaddress
import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, HTTPException

from agentic_os.app_kit.route_authz import RoutePolicy as P

from . import approvals, qa as qamod, remediation, sentinel as sn
from .client import ProductError
from .hub import ProductHub
from .principal import SEPARATED, current_principal, may_decide
from .schemas import ACTION_ID, CASE_ID, RUN_ID

_PID = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_DIGEST = re.compile(r"^(sha256:)?[0-9a-f]{64}$")      # the product's own digest, as it reports it

PRODUCT_ROUTE_POLICIES = {
    "POST /api/products/{product_id}/actions/{request_id}/decision": P(
        "products.decide_action", "human_only",
        rationale="approving or rejecting a product action is a person's decision; the product re-checks it and executes separately"),
    "POST /api/products/{product_id}/actions/{request_id}/execute": P(
        "products.execute_action", "human_only",
        rationale="executing an approved product action is a second, separate human step"),
    "POST /api/products/{product_id}/runs/{run_id}/approval": P(
        "products.approve_run", "human_only",
        rationale="approving a quality run is a person's decision; the product binds it to the estimate digest"),
    "POST /api/products/{product_id}/runs/{run_id}/escalation": P(
        "products.escalate_finding", "human_only",
        rationale="a person decides that a run which did not pass is a finding worth a security case; the case proposes no action"),
    "POST /api/products/{product_id}/cases/{case_id}/remedy": P(
        "products.propose_remedy", "human_only",
        rationale="a person proposes the remedy of a finding; it is only staged, and still needs an approval and a separate execution"),
    "POST /api/products/{product_id}/runs/{run_id}/retest": P(
        "products.start_retest", "human_only",
        rationale="a person asks for the re-test of a finding; the run itself still needs its own approval"),
    "POST /api/products/{product_id}/cases/{case_id}/resolution": P(
        "products.resolve_case", "human_only",
        rationale="closing a finding case is a person's decision, made only on a re-test that passed and bound to that record"),
}


def _http(e: ProductError) -> HTTPException:
    status = e.status if e.status in (401, 403, 404, 409, 422, 429) else 503 if e.unavailable else 409 if e.code in ("conflict", "stale_approval") else 502
    if e.code == "stale_approval":
        status = 409
    if e.code == "no_approval_secret":
        status = 503
    return HTTPException(status, e.as_dict())


def _require_principal(hub: ProductHub, product_id: str = "") -> str:
    p = current_principal(hub.registry.single_owner)
    if not p:
        raise HTTPException(401, {"error": "principal_required",
                                  "detail": "Sign in to Projects so the product can attribute your decision to you."})
    if not may_decide(p):                                        # every caller of this is a person's decision
        raise HTTPException(403, {"error": "separation_of_duties", "detail": SEPARATED})
    role, _, tenant = p.partition(":")
    if product_id and tenant and role in ("approver", "requester"):
        from agentic_os.agent_gateway.product_capabilities import tenant_has_product  # noqa: PLC0415
        if not tenant_has_product(tenant, product_id):           # a decision never crosses a tenant restriction
            raise HTTPException(403, {"error": "tenant_not_granted", "detail": f"your tenant is not granted the product {product_id}"})
    return p


def _spec(hub: ProductHub, product_id: str, kind: str):
    spec = hub.spec(product_id) if _PID.match(product_id) else None
    if spec is None or spec.kind != kind:
        raise HTTPException(404, {"error": "not_found", "detail": "unknown product"})
    return spec


def public_status(st: Dict[str, Any]) -> Dict[str, Any]:
    keep = ("id", "display_name", "kind", "ui_url", "version", "features", "unavailable", "health", "configured", "ready",
            "gate", "approval_secret", "info")
    out = {k: st[k] for k in keep if k in st}
    out["capabilities"] = sorted(_caps(st))
    return out


def _caps(st: Dict[str, Any]) -> list:
    if not st.get("ready"):
        return []
    from .schemas import INPUT_SCHEMAS
    return [c for c in INPUT_SCHEMAS if c.startswith(st["kind"] + ".")]


def make_router(hub: ProductHub) -> APIRouter:
    r = APIRouter()

    @r.get("/api/products/interactive/{view_id}")
    def interactive_view(view_id: str, thread: str, project: str):
        from fastapi.responses import JSONResponse
        views = getattr(hub, "views", None)
        view = views.read(view_id, thread, project) if views else None
        if not view:
            raise HTTPException(404, {"error": "view_unavailable"})
        return JSONResponse(view, headers={"Cache-Control": "no-store"})

    @r.get("/api/products")
    def _products() -> Dict[str, Any]:
        return {"products": [public_status(s) for s in hub.statuses()],
                "registry_errors": len(hub.registry.errors)}

    @r.get("/api/products/{product_id}/records/{record_id}")
    def _record(product_id: str, record_id: str) -> Dict[str, Any]:
        """The approval card of a product record (an Edge Sentinel action or a QA run), read fresh from the product."""
        spec = hub.spec(product_id) if _PID.match(product_id) else None
        if spec is None:
            raise HTTPException(404, {"error": "not_found", "detail": "unknown product"})
        try:
            if spec.kind == "security" and re.match(ACTION_ID, record_id):
                return sn.approval_card(spec, hub.sentinel(product_id).action(record_id, actor="projects:ui"))
            if spec.kind == "quality" and re.match(RUN_ID, record_id) and hub.ready(product_id):
                return qamod.approval_card(spec, hub.qa(product_id).run(record_id, actor="projects:ui"))
        except ProductError as e:
            raise _http(e)
        raise HTTPException(404, {"error": "not_found", "detail": "unknown record"})

    @r.post("/api/products/{product_id}/actions/{request_id}/decision")
    def _decision(product_id: str, request_id: str, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        spec = _spec(hub, product_id, "security")
        if not re.match(ACTION_ID, request_id):
            raise HTTPException(404, {"error": "not_found", "detail": "unknown action"})
        approved, digest = body.get("approved"), body.get("digest")
        extra = set(body) - {"approved", "digest", "rationale"}
        if extra or not isinstance(approved, bool) or not isinstance(digest, str) or not _DIGEST.match(digest) \
                or not isinstance(body.get("rationale", ""), str) or len(body.get("rationale", "")) > 200:
            raise HTTPException(422, {"error": "invalid", "detail": "body must be {approved: bool, digest: <64 hex>, rationale?: str<=200}"})
        principal = _require_principal(hub, product_id)
        try:
            out = approvals.sentinel_decision(hub, product_id, request_id, approved=approved, digest=digest,
                                              rationale=body.get("rationale", ""), principal=principal)
        except ProductError as e:
            raise _http(e)
        return {"product": spec.id, "request_id": request_id, "result": out,
                "source_refs": [f"{spec.id}:{request_id}"]}

    @r.post("/api/products/{product_id}/actions/{request_id}/execute")
    def _execute(product_id: str, request_id: str, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        spec = _spec(hub, product_id, "security")
        if not re.match(ACTION_ID, request_id):
            raise HTTPException(404, {"error": "not_found", "detail": "unknown action"})
        digest = body.get("digest")
        if set(body) - {"digest"} or not isinstance(digest, str) or not _DIGEST.match(digest):
            raise HTTPException(422, {"error": "invalid", "detail": "body must be {digest: <64 hex>}"})
        principal = _require_principal(hub, product_id)
        try:
            out = approvals.sentinel_execute(hub, product_id, request_id, digest=digest, principal=principal)
        except ProductError as e:
            raise _http(e)
        return {"product": spec.id, "request_id": request_id, "result": out,
                "source_refs": [f"{spec.id}:{request_id}"]}

    @r.post("/api/products/{product_id}/runs/{run_id}/approval")
    def _qa_approval(product_id: str, run_id: str, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        spec = _spec(hub, product_id, "quality")
        if not re.match(RUN_ID, run_id):
            raise HTTPException(404, {"error": "not_found", "detail": "unknown run"})
        approved, digest = body.get("approved"), body.get("estimate_digest")
        if set(body) - {"approved", "estimate_digest", "rationale"} or not isinstance(approved, bool) \
                or not isinstance(digest, str) or not _DIGEST.match(digest) \
                or not isinstance(body.get("rationale", ""), str) or len(body.get("rationale", "")) > 200:
            raise HTTPException(422, {"error": "invalid", "detail": "body must be {approved: bool, estimate_digest: <64 hex>, rationale?: str<=200}"})
        principal = _require_principal(hub, product_id)
        try:
            out = approvals.qa_approval(hub, product_id, run_id, approved=approved, estimate_digest=digest,
                                        rationale=body.get("rationale", ""), principal=principal)
        except ProductError as e:
            raise _http(e)
        return {"product": spec.id, "run_id": run_id, "result": out, "source_refs": [f"{spec.id}:{run_id}"]}

    # ── a quality finding as a security case, closed only on a passed re-test (remediation.py) ──────────────────────────────
    @r.post("/api/products/{product_id}/runs/{run_id}/escalation")
    def _escalate(product_id: str, run_id: str, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        spec = _spec(hub, product_id, "quality")
        if not re.match(RUN_ID, run_id):
            raise HTTPException(404, {"error": "not_found", "detail": "unknown run"})
        sev, sec = body.get("severity", "high"), body.get("security_product", "")
        if set(body) - {"severity", "security_product"} or sev not in remediation.SEVERITIES or not isinstance(sec, str) \
                or (sec and not _PID.match(sec)):
            raise HTTPException(422, {"error": "invalid", "detail": "body must be {severity?: medium|high|critical, security_product?: id}"})
        principal = _require_principal(hub, product_id)
        try:
            out = remediation.escalate_finding(hub, product_id, run_id, severity=sev, security_product=sec, principal=principal)
        except ProductError as e:
            raise _http(e)
        return {"product": spec.id, "run_id": run_id, "result": out,
                "source_refs": [f"{spec.id}:{run_id}", f"{out['security_product']}:{out['case_id']}"]}

    @r.post("/api/products/{product_id}/cases/{case_id}/remedy")
    def _remedy(product_id: str, case_id: str, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        spec = _spec(hub, product_id, "security")
        if not re.match(CASE_ID, case_id):
            raise HTTPException(404, {"error": "not_found", "detail": "unknown case"})
        kind, run, ip, hours = body.get("type"), body.get("finding_run_id"), body.get("ip"), body.get("duration_hours")
        try:
            ip = str(ipaddress.ip_address(ip)) if isinstance(ip, str) else None
        except ValueError:
            ip = None
        if set(body) - {"type", "finding_run_id", "ip", "duration_hours"} or kind != "edge_block" or not isinstance(run, str) or not re.match(RUN_ID, run) \
                or ip is None or not (hours is None or (isinstance(hours, int) and not isinstance(hours, bool) and 1 <= hours <= 8760)):
            raise HTTPException(422, {"error": "invalid", "detail": "body must be {type: \"edge_block\", finding_run_id, ip: <one address>, duration_hours?: 1..8760}"})
        principal = _require_principal(hub, product_id)
        try:
            out = remediation.propose_edge_block(hub, product_id, case_id, finding_run_id=run, ip=ip, duration_hours=hours, principal=principal)
        except ProductError as e:
            raise _http(e)
        return {"product": spec.id, "case_id": case_id, "result": out,
                "source_refs": [f"{spec.id}:{case_id}", f"{spec.id}:{out['request_id']}"]}

    @r.post("/api/products/{product_id}/runs/{run_id}/retest")
    def _retest(product_id: str, run_id: str, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        spec = _spec(hub, product_id, "quality")
        if not re.match(RUN_ID, run_id):
            raise HTTPException(404, {"error": "not_found", "detail": "unknown run"})
        if body:
            raise HTTPException(422, {"error": "invalid", "detail": "this request takes no body: the re-test repeats the finding run's target and profile"})
        principal = _require_principal(hub, product_id)
        try:
            out = remediation.start_retest(hub, product_id, run_id, principal=principal)
        except ProductError as e:
            raise _http(e)
        return {"product": spec.id, "run_id": run_id, "result": out, "source_refs": [f"{spec.id}:{run_id}", f"{spec.id}:{out['retest_run_id']}"]}

    @r.post("/api/products/{product_id}/cases/{case_id}/resolution")
    def _resolve(product_id: str, case_id: str, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        spec = _spec(hub, product_id, "security")
        if not re.match(CASE_ID, case_id):
            raise HTTPException(404, {"error": "not_found", "detail": "unknown case"})
        first, again, qp = body.get("finding_run_id"), body.get("retest_run_id"), body.get("quality_product", "")
        if set(body) - {"finding_run_id", "retest_run_id", "quality_product"} or not isinstance(first, str) or not isinstance(again, str) \
                or not re.match(RUN_ID, first) or not re.match(RUN_ID, again) or not isinstance(qp, str) or (qp and not _PID.match(qp)):
            raise HTTPException(422, {"error": "invalid", "detail": "body must be {finding_run_id, retest_run_id, quality_product?: id}"})
        principal = _require_principal(hub, product_id)
        try:
            out = remediation.resolve_case(hub, product_id, case_id, finding_run_id=first, retest_run_id=again, quality_product=qp,
                                           principal=principal)
        except ProductError as e:
            raise _http(e)
        return {"product": spec.id, "case_id": case_id, "result": out, "source_refs": [f"{spec.id}:{case_id}", f"qa:{again}"]}

    return r


__all__ = ["make_router", "PRODUCT_ROUTE_POLICIES", "public_status"]
