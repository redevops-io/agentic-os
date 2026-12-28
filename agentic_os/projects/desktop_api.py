"""The person at the installed app: approvals, connected agents and installed applications, as JSON for the Projects UI.

Mounted only behind the desktop's local capability gate, and every route requires the **session that gate validated**: the
person who opened the app from its own launcher. An agent's token reaches only ``/api/agent-gateway/``; a page of another
site or port cannot send the session header; no command line reaches these routes.

Nothing here is a second approval engine or a second permission system:

* approvals are ``ApprovalCenter``'s cards and its ``decide()``, the ones the signed-in pages use, so the same refusals,
  the same digest of what was shown and the same authority checks apply;
* connecting an agent gives it a stored, scoped, expiring authority (``local_agents.connect_agent``) and its token FILE; a
  token is never returned, except in the Mac App Store build, which writes no token file (no other app may read its container)
  and returns the token ONCE in the client settings the person pastes. This is the ONLY place an agent can be given a permission that changes anything: the command
  line grants reading only, so an agent that can run commands cannot give itself more;
* an application's records are read and added through the same store and checks as its signed-in pages.
"""
from __future__ import annotations

import dataclasses
import json
from typing import Any, Callable, Dict, List, Mapping, Optional

from fastapi import Body, HTTPException, Request
from fastapi.responses import Response

from agentic_os import app_definitions as D
from agentic_os.app_kit.route_authz import RoutePolicy
from agentic_os.local_agents import CLIENTS        # one list: the command line, the launcher and this page
from agentic_os.local_capability import SESSION_SCOPE_KEY
from agentic_os.products.principal import LOCAL_OWNER

from .approval_center import ApprovalCenter, DecisionRefused, Person
from .pending import PendingDecisions

#: the tenant of everything an installation's own agents do (local_agents.TENANT)
TENANT = "local"
MAX_SOURCE_IDS = 200
_WHY = "only the person who opened the installed app from its launcher: the session the local gate validated"


def require_local_person(request: Request) -> Person:
    """The person at the app. A request without the gate's session is nobody, whatever else it carries."""
    if request.scope.get(SESSION_SCOPE_KEY) is None:
        raise HTTPException(401, {"error": "session_required", "detail": "open the app from its window: this needs the app's own session"})
    return Person(LOCAL_OWNER)


def _import_refusal(reason: str) -> str:
    """What a person is told when a pasted or chosen file cannot be brought over. The checker's own words name internal fields
    ("bundle: missing definition, state, from_tenant ..."): a file that is not an exported application at all is said to be that,
    and the checker's sentence is kept for the technical details. A refusal about the application itself is already a sentence."""
    if reason.startswith(("bundle:", "schema must be", "that is not an exported application", "state is collections")):
        return ("Not brought over: this is not an application exported from this app, or part of it is missing. In the other "
                "installation, open the application and choose Export, then bring the whole file here.")
    return f"Not brought over: {reason}."


def _app_identity() -> Dict[str, Any]:
    from .local_settings import app_identity  # noqa: PLC0415
    return app_identity()


def _card(card: Any) -> Dict[str, Any]:
    out = dataclasses.asdict(card)
    out["changes"] = [{"label": k, "value": v} for k, v in card.changes]
    out["outcome"] = [{"label": k, "value": v} for k, v in card.outcome]
    out["ref"] = card.ref
    out["item_id"] = card.item_id                 # how Today, Attention and the dashboards name this approval: one URL-safe segment
    return out


def mount(app: Any, *, center: Optional[ApprovalCenter], pending: Optional[Any] = None, agents: Optional[Any], app_store: Optional[Any],
          grantable: Callable[[], Mapping[str, str]]) -> Dict[str, RoutePolicy]:
    """Add the routes and return the policies of those that change something. ``agents`` is the local agent store (None:
    this installation connects none); ``grantable`` maps each permission this installation can give to what it means."""
    policies: Dict[str, RoutePolicy] = {}

    def changing(route: str, name: str, max_body: Optional[int] = None) -> None:
        extra = {} if max_body is None else {"max_body": max_body}
        policies[route] = RoutePolicy(name, "human_only", permission="writes:decide", rationale=_WHY, **extra)

    @app.get("/api/desktop")
    def _features(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        return {"approvals": center is not None, "agents": agents is not None, "applications": app_store is not None,
                "context": bool(getattr(app.state, "user_context", None) is not None),
                # a person may confirm a model-proposed contract figure here (agentic_os/projects/facts_api.py)
                "fact_confirmation": bool(callable(getattr(app.state, "fact_confirmation_offered", None)) and app.state.fact_confirmation_offered()),
                # an answer from documents can be exported with its envelope and verdicts (agentic_os/projects/facts_api.py)
                "answer_export": bool(callable(getattr(app.state, "answer_export_offered", None)) and app.state.answer_export_offered()),
                # how the pages name this app, and whether it is the Mac App Store build; Settings has Members, Security and Retention
                # for the person at it, and the Local files form can list the folders allowed in the app's window (local_settings.py)
                "app": _app_identity(), "settings": True, "folders": True}

    # ── approvals: the shared center, as the signed-in pages use it ─────────────────────────────────────────────
    def _approval_routes() -> None:
        @app.get("/api/approvals")
        def _approvals(request: Request) -> Dict[str, Any]:
            person = require_local_person(request)
            # the one reader every surface that counts what waits goes through (agentic_os/projects/pending.py)
            read = (pending or PendingDecisions(center)).read(person, recent=20, session=request.scope.get(SESSION_SCOPE_KEY))
            if read.answered:
                return {"waiting": [_card(c) for c in read.cards], "recent": [_card(c) for c in read.recent],
                        "problems": list(read.notes), "status": read.as_dict()}
            if read.state == "stale":                  # what was last read, said to be that, with the reason it is not current
                return {"waiting": [_card(c) for c in read.last_known], "recent": [], "problems": [read.reason], "status": read.as_dict()}
            return {"waiting": [], "recent": [], "problems": [read.reason], "status": read.as_dict()}

        @app.get("/api/approvals/{origin}/{record_id}")
        def _approval(origin: str, record_id: str, request: Request) -> Dict[str, Any]:
            person = require_local_person(request)
            try:
                return _card(center.card(person, origin, record_id))
            except DecisionRefused as e:
                raise HTTPException(e.status, {"error": "refused", "detail": e.detail, **({"code": e.code} if e.code else {})}) from None

        @app.post("/api/approvals/{origin}/{record_id}/decision")
        def _decide(origin: str, record_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
            person = require_local_person(request)
            decision, digest, attested = body.get("decision"), body.get("digest"), body.get("attested", False)
            if (set(body) - {"decision", "digest", "attested"} or decision not in ("approve", "reject", "execute")
                    or not isinstance(digest, str) or not isinstance(attested, bool)):
                raise HTTPException(422, {"error": "invalid", "detail": "body: {decision: approve|reject, digest, attested?}"})
            try:
                return _card(center.decide(person, origin, record_id, decision=decision, digest=digest, attested=attested))
            except DecisionRefused as e:
                raise HTTPException(e.status, {"error": "refused", "detail": e.detail, **({"code": e.code} if e.code else {})}) from None
        changing("POST /api/approvals/{origin}/{record_id}/decision", "desktop.decide")
    if center is not None:
        _approval_routes()

    # ── agents: the only place a permission that changes something is given ─────────────────────────────────────
    def _agent_routes() -> None:
        @app.get("/api/local-agents")
        def _agents(request: Request) -> Dict[str, Any]:
            require_local_person(request)
            from agentic_os import local_agents as L  # noqa: PLC0415
            store = agents
            # each agent's health comes from evidence (a request with its token since this run of the app started, its token file, and
            # whether the settings its client was given still lead here), never from its record alone (release audit SNAP-M1)
            return {"agents": L.agents_listing(store, since=L.PROCESS_STARTED_AT), "clients": list(CLIENTS), "default_days": L.DEFAULT_DAYS,
                    "max_days": L.MAX_DAYS, "gateway": L.discover_gateway(store.dir),
                    "grantable": [{"grant": g, "meaning": text, "changes": g in L.WRITING} for g, text in grantable().items()]}

        @app.get("/api/local-agents/authority")
        def _authority(request: Request) -> Dict[str, Any]:
            """What each agent is allowed, as the authority store holds it (Settings, Authority)."""
            require_local_person(request)
            from agentic_os import local_agents as L  # noqa: PLC0415
            return L.authority_view()

        @app.post("/api/local-agents")
        def _connect(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
            require_local_person(request)
            from agentic_os import local_agents as L  # noqa: PLC0415
            name, grants, days, client = body.get("name"), body.get("grants"), body.get("days", L.DEFAULT_DAYS), body.get("client", "generic")
            if (set(body) - {"name", "grants", "days", "client"} or not isinstance(name, str) or not isinstance(grants, list)
                    or not all(isinstance(g, str) for g in grants) or isinstance(days, bool) or not isinstance(days, (int, float))
                    or client not in CLIENTS):
                raise HTTPException(422, {"error": "invalid", "detail": "body: {name, grants[], days?, client?}"})
            try:
                made = L.connect_agent(name, grants=grants, client=client, days=days, allowed=tuple(grantable()))
            except L.LocalAgentError as e:
                raise HTTPException(422, {"error": "invalid", "detail": str(e)}) from None
            except L.ConnectFailed as e:
                # what was stored is taken back, or the sentence says the agent may still be connected and how to disconnect it
                raise HTTPException(500, {"error": "connect_failed", "detail": str(e), "may_be_connected": e.may_be_connected,
                                          **({"agent_id": e.agent_id} if e.may_be_connected else {})}) from None
            return made
        changing("POST /api/local-agents", "desktop.connect_agent")

        @app.post("/api/local-agents/{agent_id}/revoke")
        def _revoke(agent_id: str, request: Request) -> Dict[str, Any]:
            require_local_person(request)
            from agentic_os import local_agents as L  # noqa: PLC0415
            if not L.disconnect_agent(agent_id):
                raise HTTPException(404, {"error": "not_found", "detail": "no connected agent with this id"})
            authority = getattr(app.state, "desktop_sources", None)
            if authority is not None:                          # what the person let this agent read goes with the agent, at once
                authority.forget_agent(agent_id, "agent_revoked")
            return {"revoked": True, "id": agent_id}
        changing("POST /api/local-agents/{agent_id}/revoke", "desktop.revoke_agent")

        @app.post("/api/local-agents/{agent_id}/reconnect")
        def _reconnect(agent_id: str, request: Request) -> Dict[str, Any]:
            """An agent whose token file is gone gets a new token in the same file; it keeps its name, grants and authority. The token is
            not returned: the settings name the file."""
            require_local_person(request)
            from agentic_os import local_agents as L  # noqa: PLC0415
            if not any(r.id == agent_id and r.active for r in agents.list()):
                raise HTTPException(404, {"error": "not_found", "detail": "no connected agent with this id"})
            try:
                return L.reconnect_agent(agent_id)
            except L.LocalAgentError as e:
                raise HTTPException(409, {"error": "not_reconnected", "detail": str(e)}) from None
        changing("POST /api/local-agents/{agent_id}/reconnect", "desktop.reconnect_agent")

        # Which of the person's registered sources a connected agent may read: the person's explicit, per-agent, per-session choice. None by default.
        # The authorization lives on the registration (agentic_os/desktop_sources.py), so it ends with it; nothing here persists it.
        def _agent_and_authority(agent_id: str) -> Any:
            authority = getattr(app.state, "desktop_sources", None)
            if authority is None:
                raise HTTPException(404, {"error": "not_found", "detail": "this installation registers no sources"})
            if not any(r.id == agent_id and r.active for r in agents.list()):
                raise HTTPException(404, {"error": "not_found", "detail": "no connected agent with this id"})
            return authority

        @app.get("/api/local-agents/{agent_id}/sources")
        def _agent_sources(agent_id: str, request: Request) -> Dict[str, Any]:
            require_local_person(request)
            authority = _agent_and_authority(agent_id)
            authority.sync_agent(agent_id, next((r.grants for r in agents.list() if r.id == agent_id and r.active), ()))
            return {"sources": authority.agent_sources(request, agent_id)}

        @app.put("/api/local-agents/{agent_id}/sources")
        def _set_agent_sources(agent_id: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
            require_local_person(request)
            ids = body.get("source_ids")
            if (set(body) != {"source_ids"} or not isinstance(ids, list) or len(ids) > MAX_SOURCE_IDS
                    or not all(isinstance(i, str) and 0 < len(i) <= 200 for i in ids)):
                raise HTTPException(422, {"error": "invalid", "detail": "body: {source_ids: [id, ...]}"})
            authority = _agent_and_authority(agent_id)
            grants = next((r.grants for r in agents.list() if r.id == agent_id and r.active), ())
            return {"sources": authority.set_agent_sources(request, agent_id, ids, grants)}
        changing("PUT /api/local-agents/{agent_id}/sources", "desktop.authorize_agent_sources")
    if agents is not None:
        _agent_routes()

    # ── applications ────────────────────────────────────────────────────────────────────────────────────────────
    def _application_routes() -> None:
        def _apps() -> Any:
            return app_store

        def _named(record: Dict[str, Any], tenant: str) -> Dict[str, Any]:
            """A record as the screen shows it: ``updated_by`` is the agent's label as on an approval card (``requester_label``: a name the
            agent chose for itself is marked so and carries its id), or the recorded id when there is none; ``updated_by_id`` is always the
            recorded id. ``tenant`` is where the record is kept. The stored record and an export keep the id."""
            recorded = record["updated_by"]
            return {**record, "updated_by": center.recorded_by(recorded, tenant) if center is not None else recorded, "updated_by_id": recorded}

        def _found(app_id: str) -> Dict[str, Any]:
            found = _apps().current(TENANT, app_id)
            if found is None:
                raise HTTPException(404, {"error": "not_found", "detail": "no such application"})
            return found

        @app.get("/api/applications")
        def _applications(request: Request) -> Dict[str, Any]:
            require_local_person(request)
            return {"applications": [{"app_id": a["id"], "name": a["definition"]["name"], "version": a["version"],
                                      "summary": a["definition"]["summary"], "installed_by": a["installed_by"]}
                                     for a in _apps().installed(TENANT)]}

        @app.get("/api/applications/{app_id}")
        def _application(app_id: str, request: Request) -> Dict[str, Any]:
            require_local_person(request)
            found, store = _found(app_id), _apps()
            collections = [c["name"] for c in found["definition"]["state"]["collections"]]
            kept = store.kept_under(TENANT, app_id) if hasattr(store, "kept_under") else TENANT
            return {"app_id": found["id"], "version": found["version"], "installed_by": found["installed_by"], "definition": found["definition"],
                    "records": {name: [_named(r, kept) for r in store.records(TENANT, app_id, name, 200)] for name in collections},
                    "changed_capabilities": D.contract_changes(found["contracts"], store.catalog())}

        @app.post("/api/applications/{app_id}/collections/{collection}/records")
        def _add(app_id: str, collection: str, request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
            person = require_local_person(request)
            _found(app_id)
            if set(body) != {"values"} or not isinstance(body["values"], dict):
                raise HTTPException(422, {"error": "invalid", "detail": "body: {values: {...}}"})
            try:
                return _apps().add(TENANT, app_id, collection, body["values"], by=person.principal)
            except D.DefinitionError as e:
                raise HTTPException(422, {"error": "invalid", "detail": str(e)}) from None
        changing("POST /api/applications/{app_id}/collections/{collection}/records", "desktop.add_record")

        @app.get("/api/applications/{app_id}/export")
        def _export(app_id: str, request: Request) -> Response:
            person = require_local_person(request)
            _found(app_id)
            bundle = _apps().export_bundle(TENANT, app_id, by=person.principal)
            name = f"{bundle['definition']['id']}-v{bundle['definition']['version']}.app-bundle.json"      # both validated: safe in a header
            return Response(json.dumps(bundle, indent=1, ensure_ascii=False), media_type="application/json",
                            headers={"content-disposition": f'attachment; filename="{name}"'})

        def _checked(body: Dict[str, Any]) -> "tuple[dict, dict, dict]":
            store = _apps()
            try:
                bundle = body.get("bundle")
                definition, state = D.check_bundle(bundle, store.catalog())
                if store.current(TENANT, definition["id"]) is not None or store.counts(TENANT, definition["id"]):
                    raise D.DefinitionError(f"this installation already has {definition['id']}: an import never overwrites")
            except (ValueError, TypeError, RecursionError) as e:                            # DefinitionError is a ValueError
                reason = str(e) if isinstance(e, D.DefinitionError) else "that is not an exported application"
                raise HTTPException(422, {"error": "invalid", "detail": _import_refusal(reason), "technical": reason}) from None
            return bundle, definition, state

        @app.post("/api/applications-import/review")
        def _review(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
            require_local_person(request)
            bundle, definition, state = _checked(body)
            rows: List[List[str]] = D.describe(definition, None, TENANT, _apps().catalog(), {})
            counts = ", ".join(f"{name}: {len(r)}" for name, r in sorted(state.items())) or "none"
            rows.insert(2, ["What arrives with it", f"Records ({counts}). Who last changed each is what the other installation said and is "
                                                    f"marked as such. Exported from tenant {bundle['from_tenant']} by {bundle['exported_by']} "
                                                    "(as the file says; not verified)."])
            return {"name": definition["name"], "digest": bundle["content_sha256"], "rows": [{"label": k, "value": v} for k, v in rows],
                    "technical": json.dumps(definition, indent=2, sort_keys=True, ensure_ascii=False)}
        changing("POST /api/applications-import/review", "desktop.review_import", max_body=D.MAX_BUNDLE_BYTES + 200_000)

        @app.post("/api/applications-import")
        def _bring(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
            person = require_local_person(request)
            bundle, definition, _ = _checked(body)
            if body.get("digest") != bundle["content_sha256"]:
                raise HTTPException(409, {"error": "conflict", "detail": "what you confirmed is not what was sent: review it again"})
            try:
                _apps().import_bundle(TENANT, bundle, by=person.principal)
            except D.DefinitionError as e:
                raise HTTPException(409, {"error": "conflict", "detail": f"not brought over: {e}"}) from None
            return {"installed": True, "app_id": definition["id"]}
        changing("POST /api/applications-import", "desktop.import_application", max_body=D.MAX_BUNDLE_BYTES + 200_000)
    if app_store is not None:
        _application_routes()

    return policies


__all__ = ["mount", "TENANT", "CLIENTS"]
