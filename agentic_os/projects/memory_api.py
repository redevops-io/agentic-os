"""The installed app's relationship-memory routes: turn a category on, see what was recorded and where it came from, search, correct, delete, export, import.

Same conventions as the rest of "Your context" (``context_api``): every route needs the person's own session; every route that changes or computes something is
registered ``human_only`` in ``context_policies``; an agent has none of these routes. An agent reads memory only through the gateway capability
``memory.relations.read``, behind the ``memory.read`` grant and the person's per-agent choice made here (``/api/local-agents/{agent_id}/memory``).

Everything is off until the person turns a category on. When the graph store is not available in this installation the state says so (``available: false``,
with a reason) and every other route answers 503 ``unavailable``; nothing else in the app is affected.

A later screen drives exactly these routes; ``docs/USER_RELATIONSHIP_MEMORY.md`` lists the acceptance checks it must satisfy.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from fastapi import Body, HTTPException, Request

from agentic_os.app_kit.route_authz import RoutePolicy
from agentic_os.user_context.model import ContextError
from agentic_os.user_context.relationships import MemoryOff, MemoryUnavailable, RelationshipMemory

from . import context_policies
from .desktop_api import require_local_person

CONFIRM_DELETE_ALL = "delete my {category} memory"


def _http(e: Exception) -> HTTPException:
    if isinstance(e, MemoryUnavailable) or (isinstance(e, ContextError) and e.code == "unavailable"):
        return HTTPException(503, {"error": "unavailable", "detail": getattr(e, "message", None) or str(e)})
    code, msg = getattr(e, "code", "bad_request"), getattr(e, "message", None) or str(e)
    status = 404 if code == "not_found" else 409 if code in ("stale", "store_unavailable", "category_off") else 422
    return HTTPException(status, {"error": code, "detail": msg})


def mount(app: Any, *, memory: RelationshipMemory, agents: Optional[Callable[[], Any]] = None, store: Any = None,
          on_entry: Optional[Callable[[Any], Any]] = None) -> Dict[str, RoutePolicy]:
    policies: Dict[str, RoutePolicy] = {}
    app.state.relationship_memory = memory

    def changing(route: str, name: str, max_body: Optional[int] = None) -> None:
        want = context_policies.ROUTES.get(route)
        if want is None or want != (name, max_body or 0):
            raise RuntimeError(f"{route} is not in agentic_os/projects/context_policies.py as {name!r} ({max_body or 0}): add it there")
        policies[route] = context_policies.policy(route)

    def guard(f: Callable[[], Any]) -> Any:
        try:
            return f()
        except (ContextError, MemoryUnavailable) as e:
            raise _http(e) from None

    @app.get("/api/memory/relations/state")
    def _state(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        return memory.state()

    @app.post("/api/memory/relations/categories/{category}/enabled")
    def _enabled(category: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        if not isinstance(body.get("enabled"), bool) or set(body) - {"enabled", "retention_days", "confirm_delete"}:
            raise HTTPException(422, {"error": "bad_request", "detail": "body: {enabled: bool, retention_days?: int, confirm_delete?: bool}"})

        def run() -> Dict[str, Any]:
            memory._check_category(category)
            if body["enabled"]:
                return {"category": category, "enabled": True, "settings": memory.enable(category, retention_days=body.get("retention_days"), actor=who),
                        "note": "From now on this category records. Nothing recorded before this moment exists."}
            held = memory.list_edges(category)["total"] if memory.enabled(category) and memory.availability()[0] else 0
            if held and body.get("confirm_delete") is not True:
                raise ContextError("confirmation_required", f"Turning '{category}' off deletes the {held} item(s) it holds. Send confirm_delete: true to confirm.")
            return memory.disable(category, actor=who)
        return guard(run)
    changing("POST /api/memory/relations/categories/{category}/enabled", "memory.relations.enable")

    @app.post("/api/memory/relations/categories/{category}/retention")
    def _retention(category: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        return guard(lambda: memory.set_retention(category, body.get("retention_days"), actor=who))
    changing("POST /api/memory/relations/categories/{category}/retention", "memory.relations.retention")

    @app.post("/api/memory/relations/categories/{category}/data-use")
    def _data_use(category: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        return guard(lambda: memory.set_data_use(category, learning=body.get("learning"), restricted_sources=body.get("restricted_sources"), actor=who))
    changing("POST /api/memory/relations/categories/{category}/data-use", "memory.relations.data_use")

    @app.get("/api/memory/relations/{category}/items")
    def _items(category: str, request: Request, relation_type: str = "", source_id: str = "", status: str = "", q: str = "", recorded_from: str = "", recorded_to: str = "",
               limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        require_local_person(request)
        return guard(lambda: memory.list_edges(category, relation_type=relation_type, source_id=source_id, status=status, q=q, recorded_from=recorded_from, recorded_to=recorded_to,
                                               limit=limit, offset=offset))

    @app.get("/api/memory/relations/{category}/items/{edge_id}")
    def _explain(category: str, edge_id: str, request: Request) -> Dict[str, Any]:
        require_local_person(request)
        return guard(lambda: memory.explain_edge(category, edge_id))

    @app.post("/api/memory/relations/query")
    def _query(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        require_local_person(request)
        allowed = {"category", "seeds", "relation_types", "direction", "max_depth", "max_nodes", "timeout_ms", "explain"}
        if set(body) - allowed:
            raise HTTPException(422, {"error": "bad_request", "detail": "unknown field(s): " + ", ".join(sorted(set(body) - allowed))})
        return guard(lambda: memory.query(category=body.get("category"), seeds=body.get("seeds") or [], relation_types=body.get("relation_types") or (),
                                          direction=body.get("direction", "out"), max_depth=body.get("max_depth", 2), max_nodes=body.get("max_nodes", 200),
                                          timeout_ms=body.get("timeout_ms", 2000), explain=body.get("explain") is True))
    changing("POST /api/memory/relations/query", "memory.relations.query")

    @app.post("/api/memory/relations/{category}/delete")
    def _delete(category: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        if set(body) - {"edge_id", "source_id", "recorded_from", "recorded_to", "everything", "confirm"}:
            raise HTTPException(422, {"error": "bad_request", "detail": "body: one of edge_id, source_id, recorded_from/recorded_to, everything (with confirm)"})
        if body.get("everything") is True and body.get("confirm") != CONFIRM_DELETE_ALL.format(category=category):
            raise HTTPException(422, {"error": "confirmation_required", "detail": f'Type "{CONFIRM_DELETE_ALL.format(category=category)}" to confirm.'})
        return guard(lambda: memory.delete(category, edge_id=str(body.get("edge_id") or ""), source_id=str(body.get("source_id") or ""), recorded_from=str(body.get("recorded_from") or ""),
                                           recorded_to=str(body.get("recorded_to") or ""), everything=body.get("everything") is True, actor=who))
    changing("POST /api/memory/relations/{category}/delete", "memory.relations.delete")

    @app.post("/api/memory/relations/runtime_learning/items/{edge_id}/promote")
    def _promote(edge_id: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        """The one way an inferred observation can become anything with authority: YOU write an entry (a rule or a preference) because of it, confirming, with a reason.
        Promotion to a grant or a fact is always refused."""
        who = require_local_person(request).principal
        if store is None or set(body) - {"to", "reason", "confirm", "entry"}:
            raise HTTPException(422, {"error": "bad_request", "detail": "body: {to: constraint|preference|grant|fact, reason, confirm: true, entry: {kind, key, value}}"})
        return guard(lambda: memory.promote_observation(edge_id, to=body.get("to"), person=who, confirm=body.get("confirm"), reason=body.get("reason"), entry=body.get("entry"),
                                                        store=store, on_entry=on_entry))
    changing("POST /api/memory/relations/runtime_learning/items/{edge_id}/promote", "memory.relations.promote")

    @app.get("/api/memory/relations/{category}/export")
    def _export(category: str, request: Request) -> Dict[str, Any]:
        require_local_person(request)
        return guard(lambda: memory.export_pack(category))

    @app.post("/api/memory/relations/{category}/import/review")
    def _import_review(category: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        require_local_person(request)
        return guard(lambda: memory.review_import(category, body.get("pack")))
    changing("POST /api/memory/relations/{category}/import/review", "memory.relations.import_review", max_body=4_000_000)

    @app.post("/api/memory/relations/{category}/import/apply")
    def _import_apply(category: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        return guard(lambda: memory.import_pack(category, body.get("pack"), actor=who))
    changing("POST /api/memory/relations/{category}/import/apply", "memory.relations.import_apply", max_body=4_000_000)

    @app.post("/api/memory/relations/{category}/activate")
    def _activate(category: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids or len(ids) > 500 or not all(isinstance(i, str) for i in ids):
            raise HTTPException(422, {"error": "bad_request", "detail": "body: {ids: [item id, ...], reason: text}"})
        return guard(lambda: memory.activate(category, ids, reason=str(body.get("reason") or ""), actor=who))
    changing("POST /api/memory/relations/{category}/activate", "memory.relations.activate")

    # ── which categories a connected agent may read: the person's per-agent choice (never stored; none by default) ──
    def _held(rec: Any) -> tuple:
        from agentic_os.local_agents import GRANTABLE
        return tuple(g for g in rec.grants if g in GRANTABLE)

    def _agent(agent_id: str) -> Any:
        store = agents() if agents is not None else None
        rec = next((r for r in store.list() if r.id == agent_id and r.active), None) if store is not None else None
        if rec is None:
            raise HTTPException(404, {"error": "not_found", "detail": "no connected agent with this id"})
        return rec

    @app.get("/api/local-agents/{agent_id}/memory")
    def _agent_get(agent_id: str, request: Request) -> Dict[str, Any]:
        require_local_person(request)
        rec = _agent(agent_id)
        return memory.agent_view(agent_id, _held(rec))

    @app.put("/api/local-agents/{agent_id}/memory")
    def _agent_put(agent_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        require_local_person(request)
        cats = body.get("categories")
        if set(body) != {"categories"} or not isinstance(cats, list) or not all(isinstance(c, str) for c in cats):
            raise HTTPException(422, {"error": "invalid", "detail": "body: {categories: [category, ...]}"})
        rec = _agent(agent_id)
        return guard(lambda: memory.authorize_agent(agent_id, cats, _held(rec)))
    changing("PUT /api/local-agents/{agent_id}/memory", "memory.relations.authorize_agent")
    return policies


__all__ = ["mount", "CONFIRM_DELETE_ALL"]
