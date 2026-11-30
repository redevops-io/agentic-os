"""The installed app's "Your context" routes: create, edit, import, export and remove the context a person gives Sidekick, and run the follow-up workflow.

Every route needs the person's own session (``require_local_person``): a request without the local gate's session is nobody, whatever it carries. Every
route that changes something is registered ``human_only``: an agent or a service never stands in for the person here. An agent that wants a context entry
asks through a proposal the person approves (agentic_os/agent_gateway), never through these routes.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional

from fastapi import Body, HTTPException, Request

from agentic_os import app_definitions as D
from agentic_os.app_kit.route_authz import RoutePolicy
from agentic_os.model_egress import CATEGORIES, CATEGORY_WORDS, ModelEgress
from agentic_os.sidekick import followup
from agentic_os.sidekick.capability import CapabilityRegistry
from agentic_os.user_context import ContextError, UserContextStore, resolve
from agentic_os.user_context.model import MAX_ENTRIES, validate_entry
from agentic_os.user_context.portability import apply_import, export_pack, preview_import

try:                                                           # relationship memory is optional: Your context works identically without it (tests/test_user_context_independence.py)
    from agentic_os.user_context.relationships import RelationshipMemory, from_context_dir
except ImportError:                                            # the package removed from a build
    RelationshipMemory = from_context_dir = None               # type: ignore[assignment,misc]

from . import context_policies
from .desktop_api import TENANT, require_local_person

_WHY = "only the person who opened the installed app from its launcher: the session the local gate validated"
CONFIRM_REMOVE_ALL = "remove all my context"


class ContextService:
    """What the routes and Sidekick share: the store, the application store and the capability registry."""

    def __init__(self, store: UserContextStore, app_store: Any, registry: CapabilityRegistry, egress: Optional[ModelEgress] = None,
                 memory: Any = None):
        self.store, self.app_store, self.registry = store, app_store, registry
        # relationship memory: off until the person turns a category on; None when the package is not part of this build. Nothing below depends on it.
        self.memory = memory if memory is not None else (from_context_dir(store.dir, evidence_authorized=self._evidence_authorized) if from_context_dir is not None else None)
        self.egress = egress if egress is not None else ModelEgress(store.dir)
        self.app: Any = None                                     # set by mount(): where the desktop source authority lives

    def authority(self):
        return getattr(getattr(self.app, "state", None), "desktop_sources", None)

    def _evidence_authorized(self, source_id: str) -> bool:
        auth = self.authority()
        return bool(auth is not None and hasattr(auth, "is_live_source") and auth.is_live_source(source_id))

    def context_lines(self, limit: int = 8) -> List[str]:
        """The person's own words that help read a question (their terms, objectives and notes), for a model that was authorized to receive them."""
        out: List[str] = []
        for e in self.store.list(enabled=True):
            if e.kind == "term":
                out.append(f"{e.key} means {e.value}")
            elif e.kind in ("objective", "note") and e.level == "global":
                out.append((e.text or str(e.value or ""))[:240])
        return [o for o in out if o][:limit]

    def knowledge_model(self):
        """(model, context_lines): a model for a question about their documents only through an endpoint authorized for the question AND the passages (and,
        when it also holds their context, those lines too). (None, []) means answer extractively."""
        lines = self.context_lines()
        for cats, use in (({"question", "knowledge", "context"}, lines), ({"question", "knowledge"}, [])):
            if cats == {"question", "knowledge", "context"} and not lines:
                continue
            d = self.egress.decide(cats)
            if d.permitted:
                return self.egress.chat_model(d, parts={"questions": 1, "context_lines": len(use)}), use
        return None, []

    def model_assistant(self, categories: "set[str]"):
        """Sidekick's model fallback for content of these ``categories``: only through an endpoint the person authorized for ALL of them (never from an
        environment variable), one attempt, audited. None: nothing may be sent, so nothing is."""
        from agentic_os.sidekick_assistant import GroundedSidekick
        d = self.egress.decide(categories)
        if not d.permitted:
            if self.egress.environment():
                self.egress.audit("refused", categories=",".join(sorted(categories)), why="a configured endpoint is not authorized")
            return None
        return GroundedSidekick(model=self.egress.chat_model(d, parts={"questions": 1}))

    def declared_key(self, key: str):
        for sup in self.registry.context_supports():
            k = sup.key(key)
            if k is not None:
                yield sup, k

    def validate_declared(self, entry_dict: Dict[str, Any]) -> List[str]:
        """Run the declaring capability's own validator on a structured value. Returns the capabilities that declare the key (empty: nothing uses it yet)."""
        key = str(entry_dict.get("key") or "")
        declared = []
        for sup, k in self.declared_key(key):
            declared.append(sup.capability_id)
            if k.validate is not None and entry_dict.get("kind") not in ("note",):
                k.validate(entry_dict.get("value"))
        return declared

    def followups(self, only: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        if self.app_store is None:
            raise ContextError("apps_off", "Applications are not turned on in this installation.")
        out = followup.propose(self.store.list(), self.app_store, TENANT, only=only)
        if self.memory is not None and self.memory.any_enabled():
            # past choices that shaped THIS proposal, each cited with provenance and completeness; outside the proposals, so a proposal's digest never depends on memory
            try:
                out["memory"] = self.memory.cited_factors(entry_ids=[a["entry_id"] for a in out["context"]["applied"]], rule_ids=[p["rule_id"] for p in out["proposals"]])
            except (ContextError, Exception):                                    # noqa: BLE001
                out["memory"] = {"enabled": True, "factors": [], "unavailable": True, "statement": "Relationship memory could not be read, so nothing is cited from it."}
        return out

    def memory_lines(self) -> List[str]:
        """Relationship memory as lines for a model: only if the person authorized an endpoint for the ``memory`` category; each line carries its provenance."""
        try:
            return self.memory.model_lines(self.egress) if self.memory is not None else []
        except Exception:                                                        # noqa: BLE001
            return []

    def remember_entry(self, entry: Any) -> None:
        """Record a context entry in relationship memory if its category is on. Never raises: a memory is not a condition of saving context."""
        try:
            if self.memory is not None:
                self.memory.record_entry(entry)
        except Exception:                                                        # noqa: BLE001
            pass


def _err(e: ContextError) -> HTTPException:
    status = 409 if e.code in ("stale", "store_unavailable") else 422
    return HTTPException(status, {"error": e.code, "detail": e.message})


def mount(app: Any, *, store: UserContextStore, app_store: Any, registry: CapabilityRegistry, egress: Optional[ModelEgress] = None,
          clock: Optional[Callable[[], Any]] = None, memory: Optional[RelationshipMemory] = None) -> Dict[str, RoutePolicy]:
    policies: Dict[str, RoutePolicy] = {}
    svc = ContextService(store, app_store, registry, egress, memory)
    svc.app = app
    if svc.memory is not None and svc.authority() is not None:
        svc.authority().on_source_revoked = svc.memory.source_revoked           # a registration's end removes what memory derived from its documents
        svc.memory.purge_unauthorized_evidence()                                # and anything left from a run in which the app was not there to hear it
    egress = svc.egress
    app.state.user_context = svc

    def changing(route: str, name: str, max_body: Optional[int] = None) -> None:
        """Register the route's policy from the shared table (agentic_os/projects/context_policies.py), refusing a route or name that is not in it."""
        want = context_policies.ROUTES.get(route)
        if want is None or want != (name, max_body or 0):
            raise RuntimeError(f"{route} is not in agentic_os/projects/context_policies.py as {name!r} ({max_body or 0}): add it there")
        policies[route] = context_policies.policy(route)

    # ── state, declarations ───────────────────────────────────────────────────────────────────────────────
    @app.get("/api/context/state")
    def _state(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        st = store.state()
        rows = store.list() if store.usable else []
        counts: Dict[str, int] = {}
        for e in rows:
            counts[e.kind] = counts.get(e.kind, 0) + 1
        from agentic_os.knowledge import capabilities as _kc
        return {**st, "revision": store.revision(), "entries": len(rows), "by_kind": counts, "limit": MAX_ENTRIES, "location": str(store.dir), "knowledge": _kc.report(),
                "storage_note": "Kept in your own user folder, protected by your operating system's file permissions. It is not encrypted.",
                "conflicts": len(store.conflicts()) if store.usable else 0}

    @app.get("/api/context/declarations")
    def _declarations(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        apps = []
        if app_store is not None:
            apps = [{"id": a["id"], "name": a["definition"].get("name", a["id"]), "collections": [{"name": c["name"], "fields": [{"name": f["name"], "type": f["type"], "required": bool(f.get("required")), "choices": f.get("choices", [])}
                                                       for f in c["fields"]]} for c in a["definition"]["state"]["collections"]]}
                    for a in app_store.installed(TENANT)]
        return {"capabilities": [s.public() for s in registry.context_supports()], "applications": apps,
                "kinds": {"preference": "a default you like", "rule": "a limit you set", "convention": "a workflow you define", "objective": "what you are trying to achieve",
                          "term": "a word of yours and what it means", "note": "free text for a model; never used to decide anything"},
                "scopes": ["global", "app", "workflow"],
                # what this version cannot express, stated so a screen can say it instead of offering something that would do nothing
                "unsupported": [{"what": "project", "words": "A minimum, a limit or a preference applies to a whole application, not to one project inside it. To make a workflow "
                                                              "behave differently for one project, define a workflow whose trigger names that project."}]}

    # ── entries ───────────────────────────────────────────────────────────────────────────────────────────
    @app.get("/api/context/entries")
    def _entries(request: Request, kind: Optional[str] = None, level: Optional[str] = None, ref: Optional[str] = None) -> Dict[str, Any]:
        require_local_person(request)
        return {"state": store.state(), "entries": [e.to_dict() for e in store.list(kind=kind, level=level, ref=ref)], "conflicts": store.conflicts()}

    @app.post("/api/context/entries")
    def _add(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        try:
            declared = svc.validate_declared(validate_entry(body, source="user").to_dict())
            e = store.add(body, actor=who, source="user")
        except ContextError as e:
            raise _err(e) from None
        svc.remember_entry(e)
        return {"entry": e.to_dict(), "declared_by": declared, "conflicts": [c for c in store.conflicts() if e.id in c["entry_ids"]],
                **({} if declared or e.kind in ("term", "note", "objective") else {"warning": "No workflow uses this key yet, so it will not change anything."})}
    changing("POST /api/context/entries", "context.add_entry")

    @app.put("/api/context/entries/{entry_id}")
    def _update(entry_id: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        try:
            cur = store.get(entry_id)
            if cur is None:
                raise ContextError("not_found", "No such entry.")
            expected = body.pop("version", None) if isinstance(body, dict) else None
            checked = validate_entry(body, existing=cur)
            declared = svc.validate_declared(checked.to_dict())
            e = store.update(entry_id, body, actor=who, expected_version=expected if isinstance(expected, int) else None)
        except ContextError as e:
            raise _err(e) from None
        svc.remember_entry(e)
        return {"entry": e.to_dict(), "declared_by": declared, "conflicts": [c for c in store.conflicts() if e.id in c["entry_ids"]]}
    changing("PUT /api/context/entries/{entry_id}", "context.update_entry")

    @app.post("/api/context/entries/{entry_id}/enabled")
    def _enabled(entry_id: str, request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        if not isinstance(body.get("enabled"), bool):
            raise HTTPException(422, {"error": "bad_request", "detail": "enabled is true or false"})
        try:
            e = store.set_enabled(entry_id, body["enabled"], actor=who)
        except ContextError as err:
            raise _err(err) from None
        svc.remember_entry(e)
        return {"entry": e.to_dict(), "conflicts": [c for c in store.conflicts() if e.id in c["entry_ids"]]}
    changing("POST /api/context/entries/{entry_id}/enabled", "context.enable_entry")

    @app.delete("/api/context/entries/{entry_id}")
    def _delete(entry_id: str, request: Request) -> Dict[str, Any]:
        who = require_local_person(request).principal
        try:
            return {"deleted": store.delete(entry_id, actor=who)}
        except ContextError as e:
            raise _err(e) from None
    changing("DELETE /api/context/entries/{entry_id}", "context.delete_entry")

    @app.get("/api/context/applied")
    def _applied(request: Request, capability: str, app_id: str = "", workflow: str = "") -> Dict[str, Any]:
        """What WOULD apply to a workflow right now, with the reason for every entry: the screen's "what Sidekick will use" view."""
        require_local_person(request)
        sup = next((s for s in registry.context_supports() if s.capability_id == capability), None)
        if sup is None:
            raise HTTPException(404, {"error": "not_found", "detail": "That workflow does not take your context."})
        return resolve(sup, store.list(), app_id=app_id, workflow_id=workflow or capability).to_dict()

    # ── portability ───────────────────────────────────────────────────────────────────────────────────────
    @app.get("/api/context/export")
    def _export(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        return export_pack(store)

    @app.post("/api/context/import/review")
    def _import_preview(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        require_local_person(request)
        try:
            return preview_import(store, body.get("pack"))
        except ContextError as e:
            raise _err(e) from None
    changing("POST /api/context/import/review", "context.import_review", max_body=1_200_000)

    @app.post("/api/context/import/apply")
    def _import_apply(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        idx = body.get("indexes")
        try:
            return apply_import(store, body.get("pack"), idx if isinstance(idx, list) and all(isinstance(i, int) for i in idx) else None, actor=who)
        except ContextError as e:
            raise _err(e) from None
    changing("POST /api/context/import/apply", "context.import_apply", max_body=1_200_000)

    # ── remembered folders (a hint to register again; never authority) ────────────────────────────────────
    @app.get("/api/context/locations")
    def _locations(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        return {"locations": store.locations(), "note": "These are places you used before. Registering one again asks you to confirm it, as the first time."}

    @app.post("/api/context/locations")
    def _remember(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        try:
            return {"location": store.remember_location(str(body.get("path") or ""), str(body.get("label") or ""), actor=who)}
        except ContextError as e:
            raise _err(e) from None
    changing("POST /api/context/locations", "context.remember_location")

    @app.post("/api/context/locations/forget")
    def _forget(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        try:
            return {"forgotten": store.forget_location(str(body.get("path") or ""), actor=who)}
        except ContextError as e:
            raise _err(e) from None
    changing("POST /api/context/locations/forget", "context.forget_location")

    # ── start again / remove everything ───────────────────────────────────────────────────────────────────
    @app.post("/api/context/remove-all")
    def _remove_all(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        if body.get("confirm") != CONFIRM_REMOVE_ALL:
            raise HTTPException(422, {"error": "confirmation_required", "detail": f'Type "{CONFIRM_REMOVE_ALL}" to confirm.'})
        try:
            removed = store.clear(actor=who)
        except ContextError as e:
            raise _err(e) from None
        # "Remove everything" removes the relationship memory too, and says whether a check of its files found anything left
        mem = None
        try:
            if svc.memory is not None and (svc.memory.any_enabled() or svc.memory.graphs_dir.exists()):
                mem = svc.memory.erase_all(actor=who)
        except Exception:                                                        # noqa: BLE001
            mem = {"verified": False, "remnants": [], "note": "Relationship memory could not be removed or checked. Your context was removed."}
        return {"removed": removed, **({"memory": mem} if mem is not None else {})}
    changing("POST /api/context/remove-all", "context.remove_all")

    @app.post("/api/context/recover")
    def _recover(request: Request) -> Dict[str, Any]:
        who = require_local_person(request).principal
        return {"state": store.recover(actor=who)}
    changing("POST /api/context/recover", "context.recover")

    # ── the follow-up workflow ────────────────────────────────────────────────────────────────────────────
    @app.post("/api/workflows/followup/propose")
    def _propose(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        require_local_person(request)
        try:
            rid = body.get("record_id")
            return svc.followups({"record_id": rid} if isinstance(rid, str) else None)
        except ContextError as e:
            raise HTTPException(409, {"error": e.code, "detail": e.message}) from None
    changing("POST /api/workflows/followup/propose", "workflows.followup_propose")

    @app.post("/api/workflows/followup/apply")
    def _apply(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        if app_store is None:
            raise HTTPException(409, {"error": "apps_off", "detail": "Applications are not turned on in this installation."})
        approve, ack = body.get("approve"), body.get("acknowledge") or []
        if not (isinstance(body.get("proposal_id"), str) and isinstance(body.get("digest"), str) and isinstance(approve, list) and isinstance(ack, list)
                and all(isinstance(x, str) for x in approve + ack)):
            raise HTTPException(422, {"error": "bad_request", "detail": "proposal_id, digest and the steps to approve are required."})
        out = followup.apply_steps(store.list(), app_store, TENANT, proposal_id=body["proposal_id"], digest=body["digest"], approve=approve, acknowledge=ack,
                                   by=f"{who} (Sidekick follow-up)", on_applied=svc.memory.record_applied if svc.memory is not None else None)
        if out["status"] == "stale":
            raise HTTPException(409, {"error": "stale", "detail": out["message"]})
        if out["status"] == "refused":
            raise HTTPException(409, {"error": "refused", "detail": out["message"]})
        return out
    changing("POST /api/workflows/followup/apply", "workflows.followup_apply")
    # ── model endpoints: who may receive what you wrote ───────────────────────────────────────────────────
    def _egress_view() -> Dict[str, Any]:
        d = egress.decide({"question"})
        serving = d.authorization.id if d.permitted and d.authorization else None
        eps = [{**a.public(), "serves_questions": a.id == serving, "in_use": (a.id == serving) if serving else False} for a in egress.list()]
        return {"state": egress.state(), "endpoints": eps, "serving": serving, "environment": egress.environment(),
                "categories": {c: CATEGORY_WORDS[c] for c in CATEGORIES},
                "note": "Nothing is sent to any model unless you authorize that endpoint here for the kind of content named. A configured address alone sends nothing.",
                "local_only": not egress.list()}

    @app.get("/api/model-egress")
    def _egress_get(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        return _egress_view()

    @app.post("/api/model-egress")
    def _egress_authorize(request: Request, body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        who = require_local_person(request).principal
        try:
            a = egress.authorize(body.get("url"), categories=body.get("categories") or [], model=str(body.get("model") or ""), allow_external=body.get("allow_external") is True,
                                 key_env=str(body.get("key_env") or ""), note=str(body.get("note") or ""), actor=who)
        except ContextError as e:
            raise _err(e) from None
        return {"authorization": a.public(), **_egress_view()}
    changing("POST /api/model-egress", "model_egress.authorize")

    @app.delete("/api/model-egress/{auth_id}")
    def _egress_revoke(auth_id: str, request: Request) -> Dict[str, Any]:
        who = require_local_person(request).principal
        return {"revoked": egress.revoke(auth_id, actor=who), **_egress_view()}
    changing("DELETE /api/model-egress/{auth_id}", "model_egress.revoke")
    if svc.memory is not None:
        from . import memory_api
        from agentic_os.local_agents import LocalAgentStore
        policies.update(memory_api.mount(app, memory=svc.memory, agents=LocalAgentStore.from_env, store=store, on_entry=svc.remember_entry))
    return policies


__all__ = ["mount", "ContextService", "CONFIRM_REMOVE_ALL"]
