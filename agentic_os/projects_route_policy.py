"""Authorization policy for every state-changing route the Projects API serves (see agentic_os/app_kit/route_authz.py; audit finding F22).

The Projects API is a demo surface by default: its "identity" is a demo session or the socket peer and it ships over a sample provider.
In the production profile the same enforcement layer the apps use refuses every write route that has no policy and every call that does
not carry an authenticated context, BEFORE the handler runs. Outside production nothing is blocked (the demo keeps working).

Adding a write route without an entry here fails CI (tests/test_projects_route_authz.py) and is refused in production.

Access classes: a decision a person makes (approve, reconcile, connect an app, confirm sources, promote policy, a batch of approvals,
the demo's simulated outcome) is `human_only`: an agent or a service never stands in for it. Everything else that changes state needs an
authenticated human with the permission, an agent's execution authorization, or a service capability. A pure query is `read_only`.
"""
from __future__ import annotations

from agentic_os.app_kit.route_authz import RoutePolicy as P

APP = "projects"
PREFIX = "/api/projects/{project_id}"

PROJECTS_ROUTE_POLICIES = {
    "POST /api/apps/{provider}/connect": P("projects.connect_app", "human_only", rationale="connecting an external app is a person's decision"),
    "POST /api/apps/{provider}/disconnect": P("projects.disconnect_app", "authority_required", rationale="deletes an app's stored credential; it only narrows what the system can reach (desktop: the validated launch session)"),
    "POST /api/apps/{provider}/check": P("projects.check_app", "authority_required", rationale="checks a stored credential with its app again; nothing changes there"),
    "POST /api/apps/{provider}/connect/start": P("projects.connect_app_start", "human_only", rationale="starts an external authorization a person completes"),
    "POST /api/outcomes": P("projects.record_outcome", "authority_required"),
    "POST /api/sidekick": P("projects.sidekick", "authority_required"),
    "POST /api/sources/propose": P("projects.propose_sources", "read_only", rationale="proposes sources from text; nothing is connected"),
    "POST /api/sources/confirm": P("projects.confirm_sources", "human_only", rationale="confirming what the system may read is a person's decision"),
    "POST /api/sources/remove": P("projects.remove_source", "authority_required", rationale="forgets a source registered in this process; it only narrows what the system may read (desktop: the validated launch session, hosted: the control token)"),
    "POST /api/app-directory/record-link": P("projects.app_directory_record_link", "authority_required", rationale="computes a link from configured routes, filtered by the caller's permission ceiling; nothing is stored, fetched or forwarded (in production it needs an authenticated context, as the directory does)"),
    "POST /api/app-directory/ref-link": P("projects.app_directory_ref_link", "authority_required", rationale="validates a record reference and computes a link; nothing is stored, fetched or forwarded (in production it needs an authenticated context, as the directory does)"),
    f"POST {PREFIX}/capture": P("projects.capture", "authority_required"),
    f"POST {PREFIX}/capture/{{capture_id}}/resolve": P("projects.capture_resolve", "authority_required"),
    f"POST {PREFIX}/capture/{{capture_id}}/archive": P("projects.capture_archive", "authority_required"),
    f"POST {PREFIX}/policy/promotion-cycle": P("projects.policy_promotion_cycle", "human_only", rationale="promoting a policy is a governance decision"),
    f"POST {PREFIX}/today/batch": P("projects.today_batch", "human_only", rationale="a batch can approve many items at once"),
    f"POST {PREFIX}/today/batch/undo": P("projects.today_batch_undo", "authority_required"),
    f"POST {PREFIX}/today/notifications/ack": P("projects.today_ack", "authority_required"),
    f"PUT {PREFIX}/today/notification-prefs": P("projects.today_prefs", "authority_required"),
    f"POST {PREFIX}/today/{{item_id}}/approve": P("projects.today_approve", "human_only", rationale="approval is a person's decision"),
    f"POST {PREFIX}/today/{{item_id}}/reconcile": P("projects.today_reconcile", "human_only", rationale="resolving an unknown outcome needs a named person and evidence"),
    f"POST {PREFIX}/today/{{item_id}}/snooze": P("projects.today_snooze", "authority_required"),
    f"POST {PREFIX}/today/{{item_id}}/dismiss": P("projects.today_dismiss", "authority_required"),
    # Dashboards (agentic_os/dashboards/routes.py): a person's own saved views, handing a finding to the intake, and a CI lane reporting a run.
    "PUT /api/dashboards/views": P("dashboards.save_view", "authority_required"),
    "DELETE /api/dashboards/views/{view_id}": P("dashboards.delete_view", "authority_required"),
    "POST /api/dashboards/{dashboard_id}/track": P("dashboards.track", "authority_required"),
    # one run of a large suite is one request (a run replaces itself, so it cannot be split): 20,000 results fit in 16 MB
    "POST /api/dashboards/qa/results": P("dashboards.ingest_qa", "authority_required", max_body=16_000_000),
    "DELETE /api/dashboards/qa/results": P("dashboards.ingest_qa", "authority_required"),
    f"POST {PREFIX}/today/{{item_id}}/simulate-outcome": P("projects.today_simulate_outcome", "human_only", rationale="a demo-only simulation of an outcome; never an agent's call"),
}

#: The two POST routes the Governed Agent Gateway adds when ``AGENT_GATEWAY_TOKEN`` is set (see ``mount_agent_gateway``). They are in a
#: separate table because the routes exist only then: the Projects API merges this table into its policies exactly when the gateway is
#: mounted, so a policy never outlives its route. Both are `read_only` for the route layer on purpose: the gateway authenticates every call
#: itself (a static bearer compared in constant time; a missing or wrong bearer is a 401 from the gateway) and wires READ capabilities only,
#: so the route layer has no state change to authorise. Writes, mission delegation and the sandbox are not exposed on this surface.
AGENT_GATEWAY_ROUTE_POLICIES = {
    "POST /api/agent-gateway/capabilities/{name}/invoke": P(
        "projects.agent_gateway_invoke", "read_only",
        rationale="invokes a READ capability of the governed agent gateway; the gateway authenticates the call with its own bearer, applies its permission check and egress policy, and audits it. No write capability is registered on this surface"),
    "POST /api/agent-gateway/mcp": P(
        "projects.agent_gateway_mcp", "read_only",
        rationale="the gateway's MCP endpoint: every method goes through the same bearer check, permission check, egress policy and audit as the REST route, and only read capabilities are registered"),
    "POST /api/agent-gateway/mcp-http": P(
        "projects.agent_gateway_mcp_http", "read_only",
        rationale="MCP over Streamable HTTP for standard MCP clients (agent_gateway/protocols/streamable.py): every message goes through the same bearer check, permission check, egress policy and audit as the REST route"),
    "DELETE /api/agent-gateway/mcp-http": P(
        "projects.agent_gateway_mcp_http_end", "read_only",
        rationale="a client ending its Streamable-HTTP session; no session is kept, the route answers 405 and changes nothing"),
}
