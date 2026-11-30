"""The route policies of the installed app's "Your context", workflow and model-endpoint routes, in ONE place.

The routes exist only on an installed desktop (like the agent and application routes of desktop_api), so they are NOT in the hosted app's central table
(``projects_route_policy``): ``context_api.mount`` returns these policies for the app to merge, and refuses a route that is not in this table. Every one is ``human_only``: only the person who opened the installed app from its launcher, in the session the
local gate validated. An agent or a service never stands in for them here.
"""
from __future__ import annotations

from typing import Dict, Tuple

from agentic_os.app_kit.route_authz import RoutePolicy

WHY = "only the person who opened the installed app from its launcher: the session the local gate validated"
_PACK = 1_200_000

#: route -> (capability name, largest body in bytes; 0 = the default)
ROUTES: Dict[str, Tuple[str, int]] = {
    "POST /api/context/entries": ("context.add_entry", 0),
    "PUT /api/context/entries/{entry_id}": ("context.update_entry", 0),
    "POST /api/context/entries/{entry_id}/enabled": ("context.enable_entry", 0),
    "DELETE /api/context/entries/{entry_id}": ("context.delete_entry", 0),
    "POST /api/context/import/review": ("context.import_review", _PACK),
    "POST /api/context/import/apply": ("context.import_apply", _PACK),
    "POST /api/context/locations": ("context.remember_location", 0),
    "POST /api/context/locations/forget": ("context.forget_location", 0),
    "POST /api/context/remove-all": ("context.remove_all", 0),
    "POST /api/context/recover": ("context.recover", 0),
    "POST /api/workflows/followup/propose": ("workflows.followup_propose", 0),
    "POST /api/workflows/followup/apply": ("workflows.followup_apply", 0),
    "POST /api/memory/relations/categories/{category}/enabled": ("memory.relations.enable", 0),
    "POST /api/memory/relations/categories/{category}/retention": ("memory.relations.retention", 0),
    "POST /api/memory/relations/categories/{category}/data-use": ("memory.relations.data_use", 0),
    "POST /api/memory/relations/query": ("memory.relations.query", 0),
    "POST /api/memory/relations/{category}/delete": ("memory.relations.delete", 0),
    "POST /api/memory/relations/{category}/import/review": ("memory.relations.import_review", 4_000_000),
    "POST /api/memory/relations/{category}/import/apply": ("memory.relations.import_apply", 4_000_000),
    "POST /api/memory/relations/{category}/activate": ("memory.relations.activate", 0),
    "POST /api/memory/relations/runtime_learning/items/{edge_id}/promote": ("memory.relations.promote", 0),
    "PUT /api/local-agents/{agent_id}/memory": ("memory.relations.authorize_agent", 0),
    "POST /api/model-egress": ("model_egress.authorize", 0),
    "DELETE /api/model-egress/{auth_id}": ("model_egress.revoke", 0),
}


def policy(route: str) -> RoutePolicy:
    name, body = ROUTES[route]
    return RoutePolicy(name, "human_only", permission="writes:decide", rationale=WHY, **({"max_body": body} if body else {}))


def policies() -> Dict[str, RoutePolicy]:
    return {route: policy(route) for route in ROUTES}
