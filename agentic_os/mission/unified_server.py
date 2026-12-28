"""Unified desktop — the thin control-plane server for the P2 vertical slice.

Exposes exactly the surfaces the minimal desktop shell needs — Sidekick, Needs You, Mission progress,
Evidence, Action receipt, Connections — over the two-domain governed Mission from ``unified_demo``. It adds
NO business logic: state-changing work stays in the Mission Runtime; this is a read/drive BFF.

Credential invisibility is enforced here by omission — no endpoint returns a token or reads one into a
response. The shell only ever learns "CRM — Connected" / "Support — Connected" via ``/api/connections``.

Run:  python -m agentic_os.mission.unified_server  (binds 127.0.0.1; POST routes need AGENTIC_OS_CONTROL_TOKEN)
      or uvicorn agentic_os.mission.unified_server:app  (needs TWENTY_API_KEY + CHATWOOT_API_TOKEN in env,
resolved only through the broker; point *_BASE_URL at real cores or leave them for the in-memory projection).
"""
# NB: no `from __future__ import annotations` — FastAPI must see real annotation objects (Request, path
# params) on the endpoint functions defined inside _build_app(), not PEP 563 string forward-refs.
import os
import tempfile
from typing import Any, Dict, List

from .control_auth import require_control_token
from .demo_limits import DemoLimits, RateLimited, caller_key
from .receipt import mission_receipt
from .types import MissionState
from .unified_demo import build_unified_runtime, connections_view, seed_mission

# One long-lived runtime over a persistent JSONL store (restart durability is proven in the headless test;
# a running server just keeps the one runtime).
_STORE = os.environ.get("UNIFIED_STORE") or os.path.join(tempfile.gettempdir(), "unified_desktop_events.jsonl")
_RT, _ = build_unified_runtime(_STORE)
from . import gate_notify as _gate_notify
_gate_notify.install_from_env(_RT)      # opt-in (AGENTIC_OS_GATE_NOTIFY=1 + a recipient); a no-op otherwise
_MISSIONS: List[str] = []

# The anonymous demo surfaces are bounded by work, not by identity: a token bucket per caller and a cap on
# how many demo missions this process will create. See agentic_os/mission/demo_limits.py for why the socket
# peer keys the bucket and what an operator has to declare for a proxy to change that.
_LIMITS = DemoLimits()


def _open_demo_missions() -> int:
    """Missions this process is still holding open — created and parked at a human, not yet resolved.

    A demo mission parks at the approval gate and stays there, so this is the resource a quota has to bound;
    counting every mission ever created would never fall and would eventually refuse a fresh demo.
    """
    return sum(1 for mid in _MISSIONS if _RT.repo.pending_human(mid))

# The deployed agents the bridge reaches (same URL map the console uses). Empty in local/demo mode → the
# bridge simply finds no deployed capabilities; set these to point one Sidekick UI at all deployed apps.
_AGENT_URLS: Dict[str, str] = {k: v for k, v in {
    "revenue": os.environ.get("REVENUE_URL", ""), "intelligence": os.environ.get("INTEL_URL", ""),
    "content": os.environ.get("CONTENT_URL", ""), "security": os.environ.get("SEC_URL", ""),
    "finance": os.environ.get("FINANCE_URL", ""), "customer-success": os.environ.get("CS_URL", ""),
}.items() if v}


def _mission_head(mid: str) -> Dict[str, Any]:
    state = _RT.repo.state(mid)
    return {
        "id": mid,
        "goal": _RT.repo.goal(mid),
        "state": state.value if isinstance(state, MissionState) else state,
        "pending_human": _RT.repo.pending_human(mid),
        "node_status": {k: (v.value if hasattr(v, "value") else v)
                        for k, v in (_RT.repo.node_status(mid) or {}).items()},
        "results": _RT.repo.node_results(mid),
    }


def _needs_you() -> List[Dict[str, Any]]:
    """Fold every parked mission into one canonical attention list (source, mission, capability, decisions)."""
    items: List[Dict[str, Any]] = []
    from .compensation_runner import attention_items  # noqa: PLC0415
    for mid in _MISSIONS:
        items.extend(attention_items(_RT, mid))      # COMPENSATION_FAILED / unverified compensation: needs a human
        pend = _RT.repo.pending_human(mid)
        if not pend:
            continue
        items.append({
            "mission_id": mid, "node_id": pend.get("node_id"), "capability": pend.get("capability"),
            "title": f"Approve: {pend.get('capability')}", "why": pend.get("prompt")
            or "A consequential cross-domain action needs your sign-off.",
            "goal": _RT.repo.goal(mid), "decisions": ["approve", "reject"],
            "evidence": pend.get("evidence"),
            "expired": bool(pend.get("expired")),     # stale: notified-and-timed-out, still awaiting a human
            "notices": _notices(mid, pend.get("node_id")),
        })
    return items


def _notices(mid: str, node_id: Any) -> List[Dict[str, Any]]:
    """Read-only delivery receipts (delivered/failed/acknowledged) when gate notifications are enabled."""
    from . import gate_notify
    n = gate_notify.current()
    return n.outbox.notices_for(mid, str(node_id)) if n else []


def _build_app():
    from fastapi import FastAPI, Header, HTTPException, Request
    from fastapi.responses import HTMLResponse

    app = FastAPI(title="ReDevOps Unified Desktop (P2 slice)")
    from .service import install_integrity_handler
    install_integrity_handler(app)

    @app.get("/api/connections")
    def connections():
        return connections_view(_RT)

    @app.post("/api/sidekick")
    async def sidekick(request: Request):
        """Minimal NL-intent surface: a cross-domain sync intent seeds the governed two-domain Mission."""
        # First thing, before the body is even read: this route answers anonymously, so per-caller work has
        # to be bounded by something other than a credential. A refused request stops here — no mission is
        # created, no event is written, and no provider is called.
        try:
            _LIMITS.take(caller_key(request.scope))
        except RateLimited as e:
            raise HTTPException(429, str(e), headers={"Retry-After": str(e.retry_after)}) from None
        body = await request.json()
        if not isinstance(body, dict):
            body = {}
        # This surface creates the governed DEMO mission under the runtime's own identity: goal, account and
        # grants come from seed_mission, so an anonymous caller gets a demo mission or nothing. A tenant name
        # or a grant list in the body used to be ignored silently, which is the kind of quiet tolerance that
        # turns into a real cross-tenant path the day a handler starts reading the field. Refusing it is the
        # isolation boundary of the synthetic demo, and it is not authentication: the route still answers
        # anonymously, exactly as the demo journey expects.
        if body.get("tenant") or body.get("policy_refs"):
            raise HTTPException(400, "this surface creates the demo mission with its own identity; a request "
                                     "cannot name a tenant or choose grants here")
        t = str(body.get("text") or "").lower()
        if any(w in t for w in ("sync", "support", "account", "pilot", "onboard", "revenue")):
            # The resource quota, checked before the mission exists rather than after: a demo mission parks
            # at the approval gate until a human resolves it, so unbounded requests would accumulate parked
            # missions and their event history in this process.
            try:
                _LIMITS.check_mission_quota(_open_demo_missions())
            except RateLimited as e:
                raise HTTPException(429, str(e), headers={"Retry-After": str(e.retry_after)}) from None
            m = seed_mission(_RT)
            _LIMITS.mission_created()
            _MISSIONS.append(m.id)
            state = _RT.repo.state(m.id)
            return {"reply": "Started a governed Mission: read the CRM account, then sync it into Support. "
                             "It's paused for your approval before the Support write.",
                    "mission_id": m.id, "state": state.value if isinstance(state, MissionState) else state,
                    "actions": [{"label": "Review approval", "kind": "open_needs_you"}]}
        return {"reply": "Try: \"sync the pilot account from revenue into support\".",
                "mission_id": None, "actions": []}

    @app.post("/api/gate-notify/callback")
    async def gate_notify_callback(request: Request):
        """Signed acknowledgement callback. Records 'seen' only; it can never approve (see the GATE notifications section of docs/SECURITY_MODEL.md)."""
        from . import gate_notify
        n = gate_notify.current()
        secret = os.environ.get(gate_notify.ENV_CALLBACK_SECRET, "")
        if n is None or not secret:
            raise HTTPException(503, "gate notification callbacks are not enabled")
        # Explicitly public-by-signature (no bearer): it can ONLY record 'acknowledged', never approve.
        if "application/json" not in request.headers.get("content-type", "").lower():
            raise HTTPException(415, "content-type must be application/json")
        try:
            declared = int(request.headers.get("content-length", "0") or 0)
        except ValueError:
            raise HTTPException(400, "bad content-length")
        if declared > gate_notify.MAX_CALLBACK_BYTES:
            raise HTTPException(413, "body too large")
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > gate_notify.MAX_CALLBACK_BYTES:
                raise HTTPException(413, "body too large")
        res = n.handle_callback(raw, request.headers.get("x-aos-timestamp", ""),
                                request.headers.get("x-aos-signature", ""), secret)
        if not res["ok"]:
            raise HTTPException(401 if res["reason"] in ("bad signature", "stale timestamp", "replay", "bad timestamp") else 400,
                                res["reason"])
        return res

    @app.get("/api/needs-you")
    def needs_you():
        return {"items": _needs_you()}

    @app.get("/api/missions/{mid}")
    def mission(mid: str):
        if _RT.repo.state(mid) is None:
            raise HTTPException(404, "unknown mission")
        return _mission_head(mid)

    @app.get("/api/missions/{mid}/events")
    def events(mid: str):
        return {"events": _RT.repo.timeline(mid)}

    @app.get("/api/missions/{mid}/evidence")
    def evidence(mid: str):
        return {"evidence": _RT.evidence.ledger(mid)}

    @app.get("/api/missions/{mid}/receipt")
    def receipt(mid: str):
        return mission_receipt(_RT, mid)

    @app.post("/api/missions/{mid}/approve")
    async def approve(mid: str, request: Request, authorization: str = Header(default=None)):
        require_control_token(authorization)      # mutating: bearer token required (503 when unset)
        if _RT.repo.state(mid) is None:
            raise HTTPException(404, "unknown mission")
        if mid not in _RT._missions:
            # this demo server keeps one runtime and does not rebuild missions from its log: a mission started by an earlier
            # process is read-only here (its events and receipt stay readable). The mission service resumes them: POST /missions/<id>/resume
            raise HTTPException(409, "this mission was started by an earlier process; this server does not resume missions from its log")
        body = await request.json()
        from .runtime import ResumeNotAuthorized
        try:
            _RT.approve(mid, body.get("node_id"), body.get("decision", "approve"), actor="control-token")
        except ResumeNotAuthorized:
            raise HTTPException(403, "mission was reconstructed from the log; resuming it needs a resume authorization")
        return _mission_head(mid)

    # ── bridge: one control surface over the DEPLOYED agents (their /capabilities + /invoke) ──────────
    @app.get("/api/bridge/capabilities")
    def bridge_capabilities():
        """List every capability the deployed agents publish — so the UI shows all apps' commands at once."""
        from .bridge import discover_capabilities
        caps, _bases = discover_capabilities(_AGENT_URLS)
        return {"agents": sorted(set(_AGENT_URLS)), "capabilities": [c.as_dict() for c in caps]}

    @app.post("/api/bridge/invoke")
    async def bridge_invoke(request: Request, authorization: str = Header(default=None)):
        require_control_token(authorization)      # mutating: bearer token required (503 when unset)
        """Issue a real command to a deployed agent (credential-free — the agent resolves its own creds)."""
        from .bridge import BridgeError, build_bridge
        body = await request.json()
        _caps, client = build_bridge(_AGENT_URLS)
        try:
            result = client.invoke(str(body.get("operator", "")), str(body.get("capability", "")),
                                   body.get("inputs") or {}, str(body.get("idempotency_key", "")))
        except BridgeError as e:
            raise HTTPException(502, str(e))
        return {"result": result}

    @app.get("/", response_class=HTMLResponse)
    def shell():
        from .unified_shell import SHELL_HTML
        return HTMLResponse(SHELL_HTML)

    return app


app = _build_app()


def default_host() -> str:
    """Loopback unless explicitly overridden (UNIFIED_HOST) — the mutating endpoints are token-gated, but
    the desktop BFF should not listen on all interfaces by default."""
    return os.environ.get("UNIFIED_HOST", "127.0.0.1")


if __name__ == "__main__":  # python -m agentic_os.mission.unified_server
    import uvicorn
    uvicorn.run(app, host=default_host(), port=int(os.environ.get("UNIFIED_PORT", "8090")))
