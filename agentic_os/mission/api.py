"""FastAPI router for Mission Runtime — the /missions control-plane surface.

Thin: it delegates to a MissionRuntime. Mount into the existing control_plane.py with
`app.include_router(build_router(runtime))`. FastAPI is imported lazily so the kernel stays
usable (and testable) without the web dependency.
"""

import math
from typing import Any

from .api_gate import GATE, admin_only, caller_of, public
from .grants import WILDCARD, InvalidGrants, known_permissions, validate as validate_grants
from .control_auth import separation_applies, tenant_limits
from .approval import strip_approval_keys
from .principal import PrincipalError
from .runtime import MissionRuntime, ResumeDriveFailed, ResumeNotAuthorized, ResumeNotNeeded
from .simulator import simulate
from .types import Budget, to_jsonable


def _tenancy_enabled() -> bool:
    """Does this deployment define tenants? A tenant config we cannot read counts as YES: the rule this
    serves is that a tenant claim needs a principal, and an unreadable config proves nothing safe."""
    from .control_auth import ConfigError, tenant_tokens  # noqa: PLC0415
    try:
        return bool(tenant_tokens())
    except ConfigError:
        return True


class CredentialResumeCeiling:
    """The control-plane credential rules, read by the permission plane when a person resumes a mission (``grant_resume``): the
    credential that passed the route's role checks holds ``evidence.<tenant>.resume`` for its own tenant (every tenant for the admin
    credential), and nothing else (never ``reexecute``, never another scope's action)."""

    def __init__(self, caller) -> None:
        self.tenant = getattr(caller, "tenant", None)

    def allows(self, principal, permission: str) -> bool:
        parts = str(permission).split(".")
        if len(parts) != 3 or parts[0] != "evidence" or parts[2] != "resume":
            return False
        return self.tenant is None or parts[1] == self.tenant


def _grants_refused(status: int, detail: str):
    """A refused mission creation for its grants: logged (a deployment learns what to configure) and answered with ``detail``."""
    import logging  # noqa: PLC0415

    from fastapi import HTTPException  # noqa: PLC0415   (FastAPI is imported lazily, see the module docstring)
    logging.getLogger("agentic_os.mission.api").warning("POST /missions refused (%s): %s", status, detail)
    return HTTPException(status, detail)


def build_router(runtime: MissionRuntime):
    from fastapi import APIRouter, HTTPException, Request
    from pydantic import BaseModel, Field

    # default-deny: the gate is router-level, so every route (incl. ones added later) is protected.
    router = APIRouter(prefix="/missions", tags=["missions"], dependencies=[GATE])

    class CreateMission(BaseModel):
        goal: str = Field(max_length=20_000)
        constraints: list[str] = Field(default=[], max_length=100)
        policy_refs: list[str] | None = Field(default=None, max_length=100)
        allowed_capabilities: list[str] | None = Field(default=None, max_length=100)   # optional: the only capabilities it may bind
        template: str | None = None
        budget_usd: float | None = None
        tenant: str = ""            # honoured ONLY for the unscoped admin token; a tenant token forces its own tenant

    class Approve(BaseModel):
        node_id: str
        decision: str = "approve"
        edit: dict[str, Any] | None = None

    _DECISIONS = {"approve", "reject", "accept", "resolve"}

    def _tenant_of(mid: str) -> str:
        m = runtime._missions.get(mid)
        if m is None:
            held = runtime.unverified_view(mid)         # a mission held back for want of a provable log: its tenant is what its record says
            return held["tenant"] if held else ""
        return getattr(m, "tenant", "") or ""

    def _visible(mid: str, request: Request) -> bool:
        c = caller_of(request)
        return c is None or c.tenant is None or _tenant_of(mid) == c.tenant

    def _authorize_mission(mid: str, request: Request) -> None:
        """404 for unknown AND for another tenant's mission (no existence leak). A mission that exists but is held back because its log cannot
        be proven answers 409 with the reason, to whoever may see it: it is not "not found"."""
        if mid in runtime.unverified and _visible(mid, request):
            held = runtime.unverified_view(mid)
            raise HTTPException(409, f"mission {mid} is unavailable: {held['unavailable']} {held['remedy']}")
        if mid not in runtime._missions or not _visible(mid, request):
            raise HTTPException(404, "mission not found")

    def _principal(caller):
        """The authenticated principal behind the credential (never a name taken from the request body). The router gate resolves a
        caller for every POST; if it ever did not, the action is refused."""
        from .principal import principal_of_caller  # noqa: PLC0415
        if caller is None:
            raise HTTPException(401, "an authenticated credential is required for this action")
        return principal_of_caller(caller)

    def _deny_approver(request: Request) -> None:
        c = caller_of(request)
        if c is not None and c.role == "approver":
            raise HTTPException(403, "approver credentials may only approve")

    def _mission_view(mid: str) -> dict:
        m = runtime._missions.get(mid)
        if not m:
            raise HTTPException(404, "mission not found")
        plan = runtime._plans.get(mid)
        return {
            "id": m.id, "goal": m.goal, "state": m.state.value, "template": m.template,
            "outcome": m.outcome,
            "active_plan": to_jsonable(plan) if plan else None,
            "pending_human": runtime.repo.pending_human(mid),
            "pending_reconciliation": runtime.repo.pending_reconciliation(mid),
            "failure": _failure_of(mid) if m.state.value == "failed" else None,
        }

    def _failure_of(mid: str) -> "dict | None":
        """Why a failed mission stopped, from its own event log: the last block reason or the last failed node with the operator's error. The
        cockpit shows it; without it a mission just reads "failed"."""
        why = None
        for e in runtime.repo.timeline(mid):
            p = e.get("payload") or {}
            if e["type"] == "MissionBlocked":
                why = {"kind": "blocked", "reason": p.get("reason"), "detail": str(p.get("detail") or p.get("notes") or "")[:500]}
            elif e["type"] in ("NodeFailed", "VerificationFailed"):
                res = p.get("operator") if isinstance(p.get("operator"), dict) else {}
                why = {"kind": "node", "capability": p.get("capability"), "reason": res.get("error") or p.get("reason") or p.get("decision"),
                       "detail": str(res.get("summary") or p.get("error") or "")[:500]}
        return why

    @router.post("")
    def create(body: CreateMission, request: Request):
        _deny_approver(request)
        c = caller_of(request)
        if c is None and _tenancy_enabled():
            # Defence in depth, not a new behaviour on any mounted router in this repo: build_router
            # attaches GATE, whose non-GET branch always resolves a caller (503 unconfigured, 401 invalid),
            # so an unauthenticated POST cannot reach a handler here. A mount that drops the dependency
            # would otherwise let an anonymous caller pick the tenant of a governed mission — the one thing
            # tenancy exists to prevent. An isolated single-operator demo (no tenant tokens configured)
            # is untouched.
            raise HTTPException(401, "this deployment is tenancy-enabled: a mission must be created by an "
                                     "authenticated caller, not by a tenant named in the request body")
        tenant = c.tenant if (c is not None and c.tenant is not None) else body.tenant
        req_usd = body.budget_usd
        if req_usd is not None and (not math.isfinite(req_usd) or req_usd < 0):
            raise HTTPException(422, "budget_usd must be a finite number >= 0")
        req_refs = body.policy_refs
        if c is not None and c.tenant is not None:
            # a tenant caller never chooses its own authority: grants and the spend ceiling come from server config
            allowed, cap = tenant_limits(c.tenant)
            if req_refs is not None and WILDCARD in req_refs:
                raise _grants_refused(422, "wildcard policy_refs are not accepted")
            if req_refs is None:
                # the tenant's configured grants that are mission permissions (its policy_refs also hold route permissions
                # such as writes:decide, which no capability requires): server config narrowing itself, not a caller's request
                try:
                    known = known_permissions(runtime.registry)
                except InvalidGrants as e:
                    raise _grants_refused(422, str(e)) from e
                policy_refs = [r for r in allowed if r in known]
                if not policy_refs:
                    from .control_auth import ENV_TENANT_LIMITS  # noqa: PLC0415
                    raise _grants_refused(422, f"tenant {c.tenant!r} has no mission grants configured: add the mission "
                                               f"permissions to its policy_refs in {ENV_TENANT_LIMITS}")
            else:
                outside = [r for r in req_refs if r not in set(allowed)]
                if outside:
                    raise _grants_refused(403, f"policy_refs {outside} are not granted to this tenant")
                policy_refs = list(req_refs)
            ceiling = Budget().usd if cap is None else cap
            req_usd = ceiling if req_usd is None else min(req_usd, ceiling)
        else:
            # The unscoped admin/control credential names the grants explicitly. Nothing is assumed: no grants, no mission.
            if req_refs is None:
                raise _grants_refused(422, "policy_refs is required: name the permissions this mission runs under "
                                         "(there is no default grant)")
            policy_refs = list(req_refs)
        try:
            policy_refs = validate_grants(policy_refs, runtime.registry, require=True)
        except InvalidGrants as e:
            raise _grants_refused(422, str(e)) from e
        budget = Budget(usd=req_usd) if req_usd is not None else None
        # With an authority guard wired (the production profile), the mission carries the authenticated principal behind the
        # credential: the owner's envelope for that principal (``<tenant>:<principal id>``) is what authorizes its actions.
        # Requester separation also applies when the development profile has no guard.
        principal = _principal(c) if c is not None and not c.anonymous else None
        try:
            m = runtime.create_mission(body.goal, constraints=body.constraints,
                                       policy_refs=policy_refs, template=body.template, budget=budget,
                                       tenant=tenant, principal=principal,
                                       **({"allowed_capabilities": body.allowed_capabilities} if body.allowed_capabilities is not None else {}))
        except InvalidGrants as e:
            raise _grants_refused(422, str(e)) from e
        runtime.run(m.id)
        return _mission_view(m.id)

    @router.get("")
    def list_missions(request: Request, sentinel_ids: bool = False):
        if sentinel_ids:
            caller = caller_of(request)
            if not caller or caller.anonymous or not caller.tenant or caller.role != "requester":
                raise HTTPException(403, "scoped mission credential required")
            return {"tenant": caller.tenant, "ids": [r["id"] for r in runtime.missions() if _visible(r["id"], request)]}
        return {"missions": [r for r in runtime.missions() if _visible(r["id"], request)]}

    @router.get("/{mid}")
    def get(mid: str, request: Request):
        _authorize_mission(mid, request)
        return _mission_view(mid)

    @router.get("/{mid}/plans")
    def plans(mid: str, request: Request):
        _authorize_mission(mid, request)
        plan = runtime._plans.get(mid)
        return {"plans": [to_jsonable(plan)] if plan else []}

    @router.post("/{mid}/simulate")
    def resimulate(mid: str, request: Request):
        _authorize_mission(mid, request)
        _deny_approver(request)
        m = runtime._missions.get(mid)
        plan = runtime._plans.get(mid)
        if not m or not plan:
            raise HTTPException(404, "mission not found")
        plan.projection = simulate(plan, m, runtime.registry, runtime.policy)
        return to_jsonable(plan.projection)

    @router.post("/{mid}/approve")
    def approve(mid: str, body: Approve, request: Request):
        _authorize_mission(mid, request)
        c = caller_of(request)
        if c is not None and c.role == "requester":
            # A missing approver credential cannot grant the requester decision rights.
            raise HTTPException(403, "approval requires an approver credential")
        if body.decision not in _DECISIONS:
            raise HTTPException(422, f"decision must be one of {sorted(_DECISIONS)}")
        # the client may never smuggle an approval marker (``_approval*``) through the edit payload: approval
        # authority is the authenticated decision above + the signed token the operator verifies at /invoke.
        edit = strip_approval_keys(dict(body.edit)) if body.edit else None
        c = caller_of(request)
        from .runtime import ApprovalError  # noqa: PLC0415
        try:
            runtime.approve(mid, body.node_id, body.decision, edit, principal=_principal(c))
        except ResumeNotAuthorized:
            # a mission reconstructed from the log is read-only until a resume authorization is granted (replay boundary)
            raise HTTPException(403, "mission was reconstructed from the log; resuming it needs a resume authorization: "
                                     f"POST /missions/{mid}/resume")
        except PrincipalError as e:
            raise HTTPException(403, str(e))
        except ApprovalError as e:
            raise HTTPException(409, str(e))
        return _mission_view(mid)

    class Resume(BaseModel):
        tenant: str = ""        # the mission's tenant: required with the admin credential, optional (and must match) with a tenant one

    @router.post("/{mid}/resume")
    def resume(mid: str, request: Request, body: Resume | None = None):
        """Resume a mission rebuilt from the log after a restart, so it can be decided and continue. Who may: the credentials that may
        approve it (tenant-scoped, 404 cross-tenant; a requester credential is refused where the tenant has an approver). The admin
        credential must name the mission's tenant (``"default"`` for a mission without one). The grant goes through the runtime's
        permission check and is recorded with the principal that asked (``ReplayAuthorized``); approving still needs approve's own
        credential. The owner's authority is read again first, on a repeat too (revoked or expired: 403, nothing dispatched). A repeat
        while the grant is current grants nothing and answers with ``granted_now: false``. A mission waiting for an approval, or paused by an
        operator, is not driven. If driving fails, the grant is withdrawn and the answer is 500 naming any step already sent. The
        answer says what happens next: the approval it waits for, steps waiting for reconciliation, outstanding steps."""
        _authorize_mission(mid, request)
        c = caller_of(request)
        if c is None:                      # the router gate always resolves a caller for a POST; refuse if it ever did not
            raise HTTPException(401, "an authenticated credential is required for this action")
        if c.role == "requester" and separation_applies(c.tenant):
            raise HTTPException(403, "resuming requires an approver credential")
        named = (body.tenant if body else "").strip()
        scope = _tenant_of(mid) or "default"
        if c.tenant is None:
            if not named:
                raise HTTPException(422, "the admin credential must name the mission's tenant: {\"tenant\": \"<tenant>\"}")
            if named != scope:
                raise HTTPException(403, "the named tenant is not this mission's tenant")
        elif named and named != c.tenant:
            raise HTTPException(403, "the named tenant is not this credential's tenant")
        try:
            report = runtime.resume_mission(mid, principal=_principal(c), ceiling=CredentialResumeCeiling(c), scope=scope)
        except ResumeNotNeeded as e:
            raise HTTPException(409, str(e))
        except ResumeDriveFailed as e:
            raise HTTPException(500, str(e))
        except ResumeNotAuthorized as e:
            raise HTTPException(403, str(e))
        except PrincipalError as e:
            raise HTTPException(403, str(e))
        return {**_mission_view(mid), "resume": report}

    class Reconcile(BaseModel):
        node_id: str
        outcome: str                       # "executed" | "not_executed"
        evidence: dict = {}                # {kind, reference, provider_ref?, observed_at?, note?}: what was checked, and where
        reason: str = ""
        result: dict | None = None         # the provider's real result, required when later steps read what this node produced
        resume: bool = True

    @router.post("/{mid}/reconcile")
    def reconcile(mid: str, body: Reconcile, request: Request):
        """Resolve a mission parked in WAITING_RECONCILIATION and resume it. Declaring that a side effect did or did not happen is
        what unlocks (or forecloses) a resend, so it is held to a higher bar than an approval: tenant-scoped (404 cross-tenant);
        only an approver or admin credential (never a requester); the actor is the credential, never the body; evidence is
        mandatory; with no credential configured the endpoint is disabled (503). Who, when, why and the evidence are on the mission log."""
        _authorize_mission(mid, request)
        c = caller_of(request)
        if c is None:                      # the router gate always resolves a caller for a POST; refuse if it ever did not
            raise HTTPException(401, "reconciliation requires an authenticated approver or admin credential")
        if c.role == "requester":
            raise HTTPException(403, "reconciliation requires an approver or admin credential, not a requester credential")
        if body.outcome not in ("executed", "not_executed"):
            raise HTTPException(422, "outcome must be 'executed' or 'not_executed'")
        from .reconcile import ReconciliationConflict, ReconciliationError  # noqa: PLC0415
        try:
            runtime.reconcile_node(mid, body.node_id, executed=body.outcome == "executed", evidence=body.evidence,
                                   reason=body.reason, result=body.result, resume=body.resume, principal=_principal(c))
        except ReconciliationConflict as e:
            raise HTTPException(409, str(e))
        except ReconciliationError as e:
            raise HTTPException(422, str(e))
        return _mission_view(mid)

    class CompensationAction(BaseModel):
        node_id: str | None = None
        reason: str = ""

    _COMP_ACTIONS = {"retry", "approve", "acknowledge", "verify_manually"}
    _COMP_APPROVER_ACTIONS = {"approve", "acknowledge", "verify_manually"}   # consequential: approver credential

    @router.post("/{mid}/compensation/{action}")
    def compensation(mid: str, action: str, body: CompensationAction, request: Request):
        """Operator path for COMPENSATION_FAILED (docs/COMPENSATION.md): retry | approve | acknowledge |
        verify_manually. Behind the router-level gate; tenant-scoped (404 cross-tenant); approve/acknowledge/
        verify_manually need the approver credential when the tenant has one (AGENTIC_OS_APPROVER_TOKENS); retry is not
        available to an approver-only credential. Who/when/why is recorded in the mission log."""
        _authorize_mission(mid, request)
        if action not in _COMP_ACTIONS:
            raise HTTPException(404, "unknown compensation action")
        c = caller_of(request)
        if action in _COMP_APPROVER_ACTIONS:
            if c is not None and c.role == "requester" and separation_applies(c.tenant):
                raise HTTPException(403, "this compensation action requires an approver credential")
        else:
            _deny_approver(request)
        from .compensation_runner import InterventionError  # noqa: PLC0415
        try:
            runtime.compensation_intervention(mid, action, reason=(body.reason or "")[:500], node_id=body.node_id,
                                              principal=_principal(c))
        except InterventionError as e:
            raise HTTPException(409, str(e))
        return _mission_view(mid)

    @router.get("/{mid}/events")
    def events(mid: str, request: Request, sentinel_after: int | None = None, sentinel_limit: int = 128):
        _authorize_mission(mid, request)
        if sentinel_after is not None:
            from .security_timeline import security_page
            caller = caller_of(request)
            if not caller or caller.anonymous or not caller.tenant or caller.role != "requester":
                raise HTTPException(403, "scoped mission credential required")
            try:
                return security_page(runtime, mid, caller.tenant, sentinel_after, sentinel_limit)
            except ValueError:
                raise HTTPException(409, "mission security projection unavailable") from None
        return {"timeline": runtime.repo.timeline(mid)}

    @router.get("/{mid}/explain")
    def explain(mid: str, request: Request):
        _authorize_mission(mid, request)
        return runtime.explain(mid)

    return router


def build_capabilities_router(runtime: MissionRuntime):
    from fastapi import APIRouter, Request

    router = APIRouter(tags=["capabilities"], dependencies=[GATE])

    @router.get("/capabilities")
    @public
    def capabilities(request: Request, need: str | None = None, k: int = 5):
        """The capability catalogue. Anonymous callers get a trimmed view: the name, the operator and what the capability ``provides``. The detail
        (inputs and outputs, cost, permissions, side effects and undo, approval flags, secrets, network and authority requirements, isolation, resource keys,
        data classes and the embedding) is for a caller that presents a valid control or tenant token, or for a server that has opted out of gating reads
        (``AGENTIC_OS_GATE_READS=0``, local demos on loopback)."""
        from .control_auth import reads_gated  # noqa: PLC0415
        detail = caller_of(request) is not None or not reads_gated()
        if need:
            matches = runtime.registry.discover(need, k)
            if detail:
                return {"need": need, "matches": [{"capability": c.name, "operator": c.operator, "score": round(s, 3)} for c, s in matches]}
            return {"need": need, "matches": [{"capability": c.name, "operator": c.operator} for c, _s in matches]}
        if detail:
            return {"capabilities": [to_jsonable(c) for c in runtime.registry.all()]}
        return {"capabilities": [{"name": c.name, "operator": c.operator, "provides": list(c.provides)} for c in runtime.registry.all()]}

    @router.get("/learning")
    @admin_only
    def learning():
        """What the four learning loops have learned so far (capability / planning / business)."""
        return runtime.learning.policy()

    return router


def _approval_binding(runtime, mid: str, node_id: str) -> "dict | None":
    """What an approval of this node is bound to. A capability that applies a saved plan (infra.provision) refuses to run unless the approval
    carries the digest of the plan that was reviewed. The digest comes from the result of the plan step this node depends on, exactly as it
    was recorded; the cockpit shows it and sends it back as the approval's `plan_digest` edit. The server never fills it in at approval time:
    an approver who was shown an older plan sends the older digest, and the operator refuses it (stale or swapped plan)."""
    plan = runtime._plans.get(mid)
    node = next((n for n in (plan.graph.nodes if plan else []) if n.id == node_id), None)
    if node is None:
        return None
    deps, found = set(node.depends_on or []), None
    for e in runtime.repo.timeline(mid):
        p = e.get("payload") or {}
        res = p.get("result")
        if e["type"] == "NodeSucceeded" and p.get("node_id") in deps and isinstance(res, dict) and res.get("plan_digest"):
            found = {"plan_digest": str(res["plan_digest"]), "from": p.get("capability"), "summary": str(res.get("summary") or "")[:300]}
    return found


def build_cockpit_router(runtime: MissionRuntime):
    """P6 — the human-facing shell: an inbox of open human tasks + a one-page cockpit to launch,
    watch, approve/resolve and EXPLAIN a mission. No build step; vanilla JS over the JSON API."""
    from fastapi import APIRouter, Request
    from fastapi.responses import HTMLResponse

    router = APIRouter(tags=["cockpit"], dependencies=[GATE])

    @router.get("/inbox")
    def inbox(request: Request):
        c = caller_of(request)
        rows = runtime.inbox()
        if c is not None and c.tenant is not None:
            rows = [r for r in rows
                    if ((getattr(runtime._missions[r["mission_id"]], "tenant", "") or "") if r["mission_id"] in runtime._missions
                        else (runtime.unverified_view(r["mission_id"]) or {}).get("tenant", "")) == c.tenant]
        for r in rows:
            if r.get("kind") == "approval" and r.get("node_id") and r["mission_id"] in runtime._missions:
                binding = _approval_binding(runtime, r["mission_id"], r["node_id"])
                if binding:
                    r["binding"] = binding
        return {"inbox": rows}

    @router.get("/templates")
    def templates(request: Request):
        """The mission templates this runtime can plan, for the cockpit's menu."""
        from .templates import TEMPLATES  # noqa: PLC0415
        return {"templates": sorted(TEMPLATES)}

    @router.get("/buildinfo")
    @public
    def buildinfo():
        """The interpretation context this runtime links against (contracts + canonicalization +
        schema versions) — the same block stamped onto every plan's EXPLAIN."""
        from agentic_os.mission.runtime_meta import runtime_build_metadata
        return runtime_build_metadata()

    @router.get("/cockpit", response_class=HTMLResponse)
    @public
    def cockpit():
        return _COCKPIT_HTML

    return router


_COCKPIT_HTML = r"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Mission Plane · redevops.io</title>
<style>
:root{
  --bg:#0e0f13;--panel:#16171d;--card:#1b1c23;--line:#2a2c36;--line2:#363945;
  --fg:#e9e8ee;--mut:#9a9aa6;--dim:#6f6f7c;
  --teal:#4fd1c5;--amber:#f5b544;--red:#ff6b6b;--blue:#7fb0ff;--violet:#b39ddb;--grey:#6b7280;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.55 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
h2{font-size:11px;text-transform:uppercase;letter-spacing:.09em;color:var(--dim);margin:0 0 10px;font-weight:700}
.mut{color:var(--mut)}.dim{color:var(--dim)}code{color:var(--teal);font-size:12px}
a{color:var(--teal);cursor:pointer;text-decoration:none}
input,select,button{font:inherit}
input,select{background:#0d0e12;border:1px solid var(--line);color:var(--fg);border-radius:8px;padding:7px 10px}
button{background:var(--teal);color:#08110f;border:0;border-radius:8px;padding:7px 12px;font-weight:650;cursor:pointer}
button:hover{filter:brightness(1.08)}button.sec{background:#282a33;color:var(--fg)}button.red{background:var(--red);color:#1a0808}
button.sm{padding:4px 9px;font-size:12px}
/* shell */
.top{display:flex;gap:12px;align-items:center;justify-content:space-between;
  padding:12px 20px;border-bottom:1px solid var(--line);background:var(--panel);position:sticky;top:0;z-index:5}
.top h1{font-size:15px;margin:0;font-weight:700;letter-spacing:.2px}
.shell{display:grid;grid-template-columns:340px 1fr;min-height:calc(100vh - 55px)}
.side{border-right:1px solid var(--line);background:var(--panel);overflow:auto;max-height:calc(100vh - 55px)}
.side section{padding:14px 16px;border-bottom:1px solid var(--line)}
.main{overflow:auto;max-height:calc(100vh - 55px);padding:20px 24px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
/* pills — mission + node status share one scale */
.pill{font-size:10.5px;padding:2px 8px;border-radius:999px;font-weight:700;letter-spacing:.02em;white-space:nowrap}
.st-done,.st-succeeded{background:#0e211d;color:var(--teal)}
.st-failed,.st-compensation_failed{background:#271417;color:var(--red)}
.st-waiting,.st-waiting_human,.st-waiting_reconciliation{background:#271f13;color:var(--amber)}
.st-running,.st-ready,.st-planning{background:#13202e;color:var(--blue)}
.st-pending{background:#1d1e26;color:var(--dim)}
.st-skipped{background:#1d1e26;color:var(--mut)}
.st-compensated{background:#211a2b;color:var(--violet)}
/* mission rows */
.mrow{display:block;padding:9px 11px;border:1px solid transparent;border-radius:9px;margin:3px 0;cursor:pointer}
.mrow:hover{background:#1c1d25}.mrow.sel{background:#1c1e29;border-color:var(--line2)}
.mrow .g{font-weight:600;color:var(--fg)}
/* cards */
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:16px}
.tabs{display:flex;gap:4px;margin:2px 0 16px;flex-wrap:wrap}
.tab{padding:6px 12px;border-radius:8px;color:var(--mut);cursor:pointer;font-weight:600;font-size:13px;border:1px solid transparent}
.tab:hover{color:var(--fg)}.tab.on{background:var(--card);color:var(--fg);border-color:var(--line)}
/* projection strip */
.proj{display:flex;gap:10px;flex-wrap:wrap}
.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:9px 13px;min-width:96px}
.stat b{display:block;font-size:17px;font-weight:700}.stat span{font-size:10.5px;text-transform:uppercase;letter-spacing:.06em;color:var(--dim)}
/* task / graph node */
.node{display:flex;gap:10px;align-items:flex-start;padding:10px 12px;border:1px solid var(--line);
  border-left:3px solid var(--line2);border-radius:9px;margin:7px 0;background:#191a21}
.node.n-done{border-left-color:var(--teal)}.node.n-failed{border-left-color:var(--red)}
.node.n-waiting{border-left-color:var(--amber)}.node.n-running,.node.n-ready{border-left-color:var(--blue)}
.node.n-compensated{border-left-color:var(--violet)}.node.n-pending,.node.n-skipped{border-left-color:var(--line2)}
.node .cap{font-weight:600}.node .meta{font-size:12px;color:var(--mut);margin-top:2px}
.node{cursor:pointer}.node:hover{border-color:var(--line2)}
.rchips{display:flex;flex-wrap:wrap;gap:5px;margin-top:7px}
.rchip{font-size:11px;background:#12291f;color:#7fe0a8;border-radius:6px;padding:2px 8px}
.rchip.k{background:#1e2028;color:var(--mut)}.rchip.k b{color:var(--fg);font-weight:600}
.rfail{color:var(--red);font-size:12px;margin-top:6px}
.drawer{position:fixed;top:0;right:0;width:min(460px,94vw);height:100vh;background:var(--panel);border-left:1px solid var(--line);box-shadow:-24px 0 60px rgba(0,0,0,.45);z-index:60;overflow:auto;transform:translateX(100%);transition:transform .2s}
.drawer.open{transform:translateX(0)}
.drawer .dh{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:15px 18px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--panel)}
.drawer .db{padding:16px 18px}.drawer h3{font-size:14px;margin:0;font-family:ui-monospace,monospace;color:var(--teal)}
.drawer h4{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--dim);margin:16px 0 6px}
.kv{display:grid;grid-template-columns:auto 1fr;gap:5px 12px;font-size:13px}.kv .kk{color:var(--dim)}
.backdrop{position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:59;display:none}.backdrop.open{display:block}
.flag{font-size:10px;padding:1px 6px;border-radius:5px;background:#242630;color:var(--mut);margin-left:6px}
.flag.gate{background:#271f13;color:var(--amber)}.flag.undo{background:#211a2b;color:var(--violet)}
/* belief chips */
.chip{display:inline-flex;flex-direction:column;gap:3px;border:1px solid var(--line);border-radius:9px;
  padding:8px 11px;margin:5px 6px 0 0;min-width:150px;background:#191a21;vertical-align:top}
.chip .k{font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:.05em}
.chip .v{font-weight:600;word-break:break-word}
.bar{height:4px;border-radius:3px;background:#2a2c36;overflow:hidden;margin-top:4px}
.bar>i{display:block;height:100%;background:var(--teal)}
/* timeline */
.tl{border-left:2px solid var(--line2);margin-left:6px;padding-left:14px}
.tev{position:relative;padding:5px 0}
.tev:before{content:"";position:absolute;left:-19px;top:11px;width:7px;height:7px;border-radius:50%;background:var(--dim)}
.tev.ok:before{background:var(--teal)}.tev.bad:before{background:var(--red)}.tev.wait:before{background:var(--amber)}
/* inbox packet */
.packet{border:1px solid var(--line);border-left:3px solid var(--amber);border-radius:9px;padding:11px 12px;margin:8px 0;background:#191a21}
.packet .ev{font-size:12px;margin:3px 0}
pre{white-space:pre-wrap;font-size:12px;color:#cfd0d8;margin:6px 0 0;background:#131319;padding:9px;border-radius:8px}
.empty{color:var(--dim);padding:40px 0;text-align:center}
</style></head><body>
<div class=top>
  <h1>🛰 Mission Plane <span class=dim style="font-weight:500">· redevops.io Agentic OS v5</span></h1>
  <div class=row>
    <input id=goal aria-label="Mission goal" placeholder="New mission goal…" style="width:230px">
    <select id=tpl aria-label="Mission template"><option value="">no template</option></select>
    <input id=grants aria-label="Mission grants" title="The permissions this mission runs under, comma-separated. Required with the control token; a tenant token may leave it empty to use its configured grants. There is no default grant and no '*'." placeholder="grants, e.g. infra:read,infra:write" style="width:200px">
    <button data-act=launch>Launch</button>
    <button class="sec" data-act=refresh>↻</button>
  </div>
</div>
<form id=authbar hidden class=row style="padding:8px 20px;background:#271f13;border-bottom:1px solid var(--line)">
  <span>Bearer token required (control or tenant token). Held in memory only.</span>
  <input id=tokin aria-label="Control or tenant token" type=password autocomplete=off placeholder="token" style="width:240px">
  <button type=submit class=sm>Use token</button>
</form>

<div class=shell>
  <aside class=side>
    <section><h2>Inbox — awaiting a human <span id=ibx_n class=dim></span></h2><div id=inbox></div></section>
    <section><h2>Missions <span id=ms_n class=dim></span></h2><div id=missions></div></section>
  </aside>
  <main class=main id=main><div class=empty>Select a mission, or launch one above.</div></main>
</div>
<div class=backdrop id=backdrop data-act=close></div>
<aside class=drawer id=drawer></aside>

<script>
const J=r=>r.json();
// Bearer token lives in MEMORY only (never web storage); lost on reload by design.
let TOKEN='';
const api=(u,o={})=>{
  if(TOKEN){o.headers=Object.assign({},o.headers||{},{authorization:'Bearer '+TOKEN});}
  return fetch(u,o).then(r=>{
    if(r.status===401||r.status===503){document.getElementById('authbar').hidden=false;}
    return J(r);});};
// escape for BOTH text and quoted-attribute contexts
const esc=s=>String(s==null?'':s).replace(/[&<>"'`]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;','`':'&#96;'}[c]));
// data-driven actions: no inline handlers are ever built from data
const A=(act,...args)=>`data-act="${esc(act)}" data-args="${esc(JSON.stringify(args))}"`;
const short=id=>String(id||'').replace(/^node[_-]?/,'').slice(0,6);
function pill(s){return `<span class="pill st-${esc(s)}">${esc(s)}</span>`}
let CUR=null, TAB='graph';

async function launch(){
  const g=document.getElementById('goal').value.trim(); if(!g)return;
  const t=document.getElementById('tpl').value||null;
  // the mission's grants are named by the person launching it: there is no default grant (docs/MISSION_EXECUTION.md#mission-grants)
  const grants=document.getElementById('grants').value.split(/[\s,]+/).filter(Boolean);
  const body={goal:g,template:t}; if(grants.length) body.policy_refs=grants;
  const m=await api('/missions',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)});
  if(!m||!m.id){ alert('Mission not created: '+((m&&m.detail)?(typeof m.detail==='string'?m.detail:JSON.stringify(m.detail)):'refused')); return; }
  document.getElementById('goal').value=''; CUR=m.id; await refreshAll(); openMission(m.id);
}
async function decide(mid,node,decision,kind,digest){
  let edit=null;
  if(kind==='disambiguation'){const v=(document.getElementById('v_'+node)||{}).value; edit={value:v};}
  // An approval of a plan-applying step carries the digest of the plan THIS page showed. It is the value rendered in the packet, never one
  // fetched now: if the plan changed since, the operator refuses the older digest.
  if(decision==='approve'&&digest){edit={plan_digest:digest};}
  await api(`/missions/${mid}/approve`,{method:'POST',headers:{'content-type':'application/json'},
    body:JSON.stringify({node_id:node,decision,edit})});
  await refreshAll(); if(CUR)openMission(CUR);
}
async function simulate(mid){await api(`/missions/${mid}/simulate`,{method:'POST'}); openMission(mid);}

/* ── left rail ── */
let TPL_LOADED=false;
async function loadTemplates(){
  if(TPL_LOADED) return;
  const r=await api('/templates'); if(!r||!Array.isArray(r.templates)) return;
  const sel=document.getElementById('tpl'), keep=sel.value;
  sel.innerHTML='<option value="">no template</option>'+r.templates.map(t=>`<option value="${esc(t)}">${esc(t)}</option>`).join('');
  sel.value=keep; TPL_LOADED=true;
}
async function refreshAll(){
  loadTemplates();
  const [ib,ml]=await Promise.all([api('/inbox'),api('/missions')]);
  const inb=ib.inbox||[];
  document.getElementById('ibx_n').textContent=inb.length?`(${inb.length})`:'';
  document.getElementById('inbox').innerHTML = inb.length? inb.map(t=>{
    const ev=(t.evidence||[]).map(e=>`<div class="ev mut">· <code>${esc(e)}</code></div>`).join('');
    const ctl = t.kind==='disambiguation'
      ? `<input id="v_${esc(t.node_id)}" placeholder="authoritative value" style="width:150px">
         <button class=sm ${A('decide',t.mission_id,t.node_id,'resolve','disambiguation')}>Resolve</button>`
      : `<button class=sm ${A('decide',t.mission_id,t.node_id,'approve','approval',(t.binding||{}).plan_digest||'')}>Approve</button>
         <button class="sm red" ${A('decide',t.mission_id,t.node_id,'reject')}>Reject</button>`;
    const bind = t.binding ? `<div class="ev mut" data-plan-digest="${esc(t.binding.plan_digest)}">· approving binds plan <code>${esc(String(t.binding.plan_digest).slice(0,16))}…</code>${t.binding.summary?' · '+esc(t.binding.summary):''}</div>` : '';
    return `<div class=packet><div class=row style="justify-content:space-between">
        <b>${esc(t.kind)}</b><a ${A('open',t.mission_id)}>open ↗</a></div>
      <div class="mut" style="font-size:12px">${esc(t.goal||'')}</div>
      <div style="margin:5px 0">${esc(t.prompt||'')}</div>${ev}${bind}
      <div class=row style="margin-top:8px">${ctl}</div></div>`;
  }).join('') : '<div class=dim>Nothing waiting. 🎉</div>';

  const ms=ml.missions||[];
  document.getElementById('ms_n').textContent=ms.length?`(${ms.length})`:'';
  document.getElementById('missions').innerHTML = ms.length? ms.slice().reverse().map(m=>
    `<div class="mrow${m.id===CUR?' sel':''}" ${A('open',m.id)}>
      <div class=row style="justify-content:space-between">
        <span class=g>${esc(m.goal||m.id)}</span>${pill(m.state)}</div>
      <div class=dim style="font-size:12px">${esc(m.template||'—')}${m.awaiting_human?' · ⏳ needs you':''}${m.awaiting_reconciliation?' · ⚠ outcome unknown: reconcile':''}</div></div>`
  ).join('') : '<div class=dim>No missions yet.</div>';
}

/* ── detail ── */
async function openMission(mid){
  CUR=mid;
  document.querySelectorAll('.mrow').forEach(e=>e.classList.remove('sel'));
  const [m,ev,x]=await Promise.all([
    api(`/missions/${mid}`), api(`/missions/${mid}/events`), api(`/missions/${mid}/explain`)]);
  window._M={m,ev:ev.timeline||[],x}; renderDetail();
  refreshAll();
}
// ── per-node results + a click-through detail drawer (observability, not a picture) ──
function resultChips(r){
  if(!r||typeof r!=='object') return '';
  const parts=[];
  if(r.summary) parts.push(`<span class=rchip>✓ ${esc(String(r.summary).slice(0,90))}</span>`);
  for(const [k,v] of Object.entries(r)){
    if(['summary','status','action'].includes(k)||v==null||typeof v==='object') continue;
    parts.push(`<span class="rchip k">${esc(k)} <b>${esc(String(v).slice(0,44))}</b></span>`);
  }
  return parts.length?`<div class=rchips>${parts.join('')}</div>`:'';
}
function failReason(id){
  const ev=(window._M&&window._M.ev)||[];
  const f=ev.find(e=>(e.payload||{}).node_id===id && /fail|reject/i.test(e.type));
  return f?(f.payload.reason||f.payload.error||f.payload.detail||f.type):'failed';
}
function openNode(id){
  const {m,ev}=window._M; const nodes=((m.active_plan||{}).graph||{}).nodes||[];
  const n=nodes.find(z=>z.id===id); if(!n) return;
  const trail=ev.filter(e=>(e.payload||{}).node_id===id).map(e=>{
    const cls=/fail|reject/i.test(e.type)?'bad':/succeed|done|commit/i.test(e.type)?'ok':/wait|park|approv/i.test(e.type)?'wait':'';
    return `<div class="tev ${cls}"><code>${esc(e.type)}</code></div>`;}).join('')||'<span class=dim>—</span>';
  const resBlock=n.result?`${resultChips(n.result)}<pre>${esc(JSON.stringify(n.result,null,2))}</pre>`
    :(n.status==='pending'||n.status==='ready'?'<div class=dim>Not run yet.</div>':'<div class=dim>No result recorded.</div>');
  const isInfra=/^infra\.|supply_chain/.test(n.capability);
  const where=isInfra
    ? `<h4>Where to see the details</h4><div class=mut style="font-size:12.5px;line-height:1.7">
        · <b>Logs</b> — the service's stdout → journald / Loki, tagged app · env · git SHA.<br>
        · <b>Metrics</b> — fleet <code>/health</code> + mission SLOs → control-tower / Metabase.<br>
        · <b>Traces</b> — this node's span → OTEL / Langfuse.<br>
        · <b>Record</b> — the result + status trail here are the authoritative, replayable audit record.</div>`
    : `<h4>Where to see the details</h4><div class=mut style="font-size:12.5px;line-height:1.7">
        · <b>Result</b> — exactly what this app returned, above.<br>
        · <b>Evidence & trail</b> — every state transition is event-sourced (replayable/auditable).<br>
        · <b>Metrics</b> — this app's <code>/health</code> + the mission SLOs (control-tower).</div>`;
  const dec=((window._M.x||{}).decisions||{})[id];
  const explain=dec?`<h4>Why this step ran this way — EXPLAIN</h4>
      <div class=kv>
        <span class=kk>chosen</span><span><code>${esc(dec.capability)}</code> · ${esc(dec.reason||'')}</span>
        <span class=kk>confidence</span><span>${dec.confidence!=null?Math.round(dec.confidence*100)+'%':'—'} <span class=dim>calibrated success rate</span></span>
        <span class=kk>cost</span><span>$${Number(dec.cost_usd||0).toFixed(4)} · ${esc(dec.latency_ms||0)}ms · value ${esc(dec.estimated_value||'—')}</span></div>
      ${dec.confidence!=null?`<div class=bar style="margin-top:7px"><i style="width:${Math.round(dec.confidence*100)}%"></i></div>`:''}
      ${dec.alternatives&&dec.alternatives.length
        ?`<div class=dim style="font-size:12px;margin-top:10px">Candidates considered (ranked by confidence):</div>`
          +dec.alternatives.map(a=>`<div class=meta style="margin-top:3px">↳ <code>${esc(a.capability)}</code> <span class=dim>${esc(a.operator)}</span> · ${Math.round((a.confidence||0)*100)}%</div>`).join('')
        :`<div class=dim style="font-size:12px;margin-top:8px">Sole provider — no alternative capability could satisfy this step.</div>`}`:'';
  document.getElementById('drawer').innerHTML=`
    <div class=dh><h3>${esc(n.capability)}</h3><button class="sec sm" data-act=close>✕ close</button></div>
    <div class=db>
      <div class=kv>
        <span class=kk>app</span><span>${esc(n.operator||'')}</span>
        <span class=kk>status</span><span>${pill(n.status)}</span>
        ${n.produces?`<span class=kk>produces</span><code>${esc(n.produces)}</code>`:''}
        ${n.approval_required?'<span class=kk>gate</span><span>human approval</span>':''}
        ${n.side_effecting?'<span class=kk>effect</span><span>side-effecting</span>':''}
        ${n.undo?`<span class=kk>undo</span><code>${esc(n.undo)}</code>`:''}</div>
      <h4>${n.status==='failed'?'✕ What failed & why':(n.status==='done'?'✓ What it produced':'Result')}</h4>
      ${n.status==='failed'?`<div class=rfail>${esc(failReason(id))}</div>`:''}
      ${resBlock}
      ${explain}
      <h4>Status trail</h4><div class=tl>${trail}</div>
      ${where}
    </div>`;
  document.getElementById('drawer').classList.add('open');
  document.getElementById('backdrop').classList.add('open');
}
function closeNode(){ document.getElementById('drawer').classList.remove('open'); document.getElementById('backdrop').classList.remove('open'); }

function renderDetail(){
  const {m,ev,x}=window._M; const p=m.active_plan;
  const proj=p&&p.projection?p.projection:null;
  const nodes=(p&&p.graph&&p.graph.nodes)||[];
  const capOf={}; nodes.forEach(n=>capOf[n.id]=n.capability);
  const projStrip = proj? `<div class=proj>
     <div class=stat><b>$${Number(proj.expected_usd||0).toFixed(2)}</b><span>est cost</span></div>
     <div class=stat><b>${Math.round((proj.expected_success||0)*100)}%</b><span>success</span></div>
     <div class=stat><b>${Math.round((proj.expected_latency_ms||0)/1000)}s</b><span>latency</span></div>
     <div class=stat><b>${esc(proj.expected_approvals||0)}</b><span>approvals</span></div></div>` : '';

  const why = m.failure ? `<div class=packet data-failure><b>Why it failed</b>
     <div style="margin:5px 0">${esc(m.failure.capability||m.failure.kind||'')}${m.failure.reason?' · <code>'+esc(m.failure.reason)+'</code>':''}</div>
     <div class=mut style="font-size:12px">${esc(m.failure.detail||'')}</div></div>` : '';
  const tabs=['graph','world','timeline','explain'];
  const tabbar=tabs.map(t=>`<div class="tab${t===TAB?' on':''}" ${A('tab',t)}>${t==='graph'?'Graph · Tasks':t[0].toUpperCase()+t.slice(1)}</div>`).join('');

  let body='';
  if(TAB==='graph'){
    const counts={}; nodes.forEach(n=>counts[n.status]=(counts[n.status]||0)+1);
    const legend=Object.entries(counts).map(([s,c])=>`${pill(s)} ${c}`).join(' &nbsp; ')||'<span class=dim>no plan compiled</span>';
    body=`<div class=card><h2>Execution graph — ${nodes.length} node${nodes.length===1?'':'s'} ·
        enforced depends_on <span class=dim>(rev ${esc(p?p.revision:'—')}${p&&p.reason?' · '+esc(p.reason):''})</span></h2>
      <div class=row style="margin-bottom:6px">${legend}</div>
      ${nodes.map(n=>{
        const deps=(n.depends_on||[]).map(d=>`<code>${esc(capOf[d]||short(d))}</code>`).join(', ');
        const flags=[n.approval_required?'<span class="flag gate">⛉ approval</span>':'',
          n.side_effecting?'<span class=flag>side-effect</span>':'',
          n.undo?`<span class="flag undo">↩ ${esc(n.undo)}</span>`:'',
          n.cost&&n.cost.usd?`<span class=flag>$${Number(n.cost.usd).toFixed(2)}</span>`:''].join('');
        const rchips = n.status==='done' ? resultChips(n.result) : '';
        const failLine = n.status==='failed' ? `<div class=rfail>✕ ${esc(failReason(n.id))}</div>` : '';
        return `<div class="node n-${esc(n.status)}" ${A('node',n.id)} title="click for details, results and where to look">
          <div style="flex:1">
            <div class=row style="justify-content:space-between"><span class=cap><code>${esc(n.capability)}</code></span>${pill(n.status)}</div>
            <div class=meta>${esc(n.operator||'')}${deps?' &nbsp;⇠ '+deps:''}${n.produces?' &nbsp;→ writes <code>'+esc(n.produces)+'</code>':''}</div>
            <div style="margin-top:4px">${flags}</div>
            ${rchips}${failLine}
          </div></div>`;
      }).join('')||'<div class=dim>No nodes yet — mission still planning.</div>'}
      <div class=row style="margin-top:10px"><button class="sec sm" ${A('simulate',m.id)}>Re-simulate</button></div></div>`;
  } else if(TAB==='world'){
    const ws=x.world_state||{};
    const chips=Object.entries(ws).map(([k,v])=>{
      let val=v, conf=null, conflict=false, state=null;
      if(v&&typeof v==='object'&&!Array.isArray(v)){
        if('value'in v)val=v.value; if('confidence'in v)conf=v.confidence;
        conflict=!!v.conflict; state=v.state||null;
      }
      const vs=typeof val==='object'?esc(JSON.stringify(val)):esc(val);
      const bar=conf!=null?`<div class=bar><i style="width:${Math.round(conf*100)}%"></i></div>
         <div class=dim style="font-size:11px">${Math.round(conf*100)}% conf${state?' · '+esc(state):''}${conflict?' · ⚠ conflict':''}</div>`:'';
      return `<div class=chip><div class=k>${esc(k)}</div><div class=v>${vs}</div>${bar}</div>`;
    }).join('')||'<div class=dim>World state is empty.</div>';
    body=`<div class=card><h2>World / belief state <span class=dim>(Observed → Verified → Believed → Committed)</span></h2>${chips}</div>`;
  } else if(TAB==='timeline'){
    const items=(ev.length?ev:(x.steps||[])).map(e=>{
      const t=e.type||e.kind||e.event||'event';
      const pl=e.payload||e; const label=pl.capability||pl.key||pl.node||pl.detail||'';
      const cls=/fail|reject|error/i.test(t)?'bad':/wait|approv/i.test(t)?'wait':/done|commit|succeed|verified/i.test(t)?'ok':'';
      return `<div class="tev ${cls}"><code>${esc(t)}</code> <span class=mut>${esc(typeof label==='object'?JSON.stringify(label):label)}</span></div>`;
    }).join('')||'<div class=dim>No events yet.</div>';
    body=`<div class=card><h2>Timeline — event-sourced activity</h2><div class=tl>${items}</div></div>`;
  } else {
    const steps=(x.steps||[]).map(s=>`<div class=mut><code>${esc(s.type)}</code> ${esc((s.payload||{}).capability||(s.payload||{}).key||'')}</div>`).join('')||'<div class=dim>—</div>';
    body=`<div class=card><h2>EXPLAIN — decision trace</h2>${steps}
      <h2 style="margin-top:14px">What the learners updated</h2>
      <pre>${esc(JSON.stringify(x.learning||{},null,2))}</pre></div>`;
  }

  document.getElementById('main').innerHTML = `
    <div class=row style="justify-content:space-between;align-items:flex-start;margin-bottom:6px">
      <div><div style="font-size:18px;font-weight:700">${esc(m.goal||m.id)}</div>
        <div class=dim style="font-size:12px">${esc(m.template||'no template')}
          ${m.outcome?' · outcome: <code>'+esc(m.outcome)+'</code>':''}</div></div>
      ${pill(m.state)}</div>
    ${why}
    ${projStrip}
    <div class=tabs style="margin-top:14px">${tabbar}</div>
    ${body}`;
}

// one delegated listener; handlers are looked up by name, args come from escaped data-args JSON
const ACTS={launch:()=>launch(),refresh:()=>refreshAll(),close:()=>closeNode(),
  decide:(...a)=>decide(...a),open:id=>openMission(id),node:id=>openNode(id),simulate:id=>simulate(id),
  tab:t=>{TAB=t;renderDetail();}};
document.addEventListener('click',ev=>{
  const el=ev.target.closest&&ev.target.closest('[data-act]'); if(!el) return;
  const f=ACTS[el.getAttribute('data-act')]; if(!f) return;
  let args=[]; try{args=JSON.parse(el.getAttribute('data-args')||'[]');}catch(e){}
  f(...args);});
document.getElementById('authbar').addEventListener('submit',ev=>{
  ev.preventDefault(); TOKEN=document.getElementById('tokin').value.trim();
  document.getElementById('tokin').value=''; document.getElementById('authbar').hidden=true; refreshAll();});
refreshAll();
setInterval(()=>{ refreshAll(); }, 5000);
// Deep-link from /overview: /cockpit?template=<t>&goal=<g>[&run=1] pre-fills the launch form so a
// customer lands with the workflow ready to run (run=1 launches it immediately).
(function(){
  const p=new URLSearchParams(location.search), g=p.get('goal'), t=p.get('template'), gr=p.get('grants');
  if(!g && !t) return;
  if(g) document.getElementById('goal').value=g;
  if(gr) document.getElementById('grants').value=gr;
  if(t){const s=document.getElementById('tpl');
    if(![...s.options].some(o=>o.value===t)){const o=document.createElement('option');o.value=t;o.textContent=t;s.appendChild(o);}
    s.value=t;}
  if(p.get('run')==='1'){ launch(); return; }
  const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='Launch');
  if(b){ b.scrollIntoView({block:'center'}); b.style.boxShadow='0 0 0 3px var(--teal)';
    setTimeout(()=>{ b.style.boxShadow=''; }, 4500); }
})();
</script></body></html>"""
