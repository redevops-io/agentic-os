"""One enforcement layer for an app's own REST write routes.

Every state-changing route declares a `RoutePolicy`; one ASGI middleware applies it. There are three authorization
CONTEXTS and they obtain authority differently, but all pass the same policy enforcement point:

* human   - an authenticated person: the app's operator credential (HTTP Basic), or a bearer tenant token. A tenant token
            identifies a tenant; it does NOT confer every permission: it needs the route's permission among the refs that
            tenant was granted (`AGENTIC_OS_TENANT_LIMITS`).
* agent   - a runtime/direct-action issued execution authorization (`X-Execution-Authorization`), bound to this app, this
            route's capability, the tenant, an idempotency key and the exact request (body + path parameters), single-use
            and replay-protected. It can never stand in for a human decision, nor for an action the route marks human-only.
* service - an internal workload identity (`X-Service-Token`) holding explicit capabilities
            (`AGENTIC_OS_SERVICE_TOKENS`), for platform components that call the app.

Access classes (per route):
  read_only           a POST used for a query; no state change
  public_intake       unauthenticated BY DESIGN (e.g. a data-subject request form); needs a written rationale; records only
  stages_only         the handler stages a preview unless handed an approval marker; the marker comes ONLY from an
                      authenticated context (never from the body); an AGENT gets one only for an action the policy lists in
                      `agent_actions` (default: none), so a multiplexed route never lets an agent approve what it was not given
  authority_required  a real side effect: human with the permission, an agent authorization, or a service capability
  human_only          a human decision (approve, execute): agents and services are refused
  operator_boundary   the operator's `/invoke`, which enforces the execution-authorization boundary itself

In the production profile a request that fails its policy is refused BEFORE the handler runs, and a write route with no
policy is refused outright. In other profiles the context is still computed (so a standing grant works the same through
REST) but nothing is blocked. A CI test fails when a write route is added without a policy.
"""
from __future__ import annotations

import base64
import contextvars
import hmac
import ipaddress
import json
import logging
import os
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any

from agentic_os.app_kit.reachability import arrived_on_loopback
from agentic_os.mission.approval import strip_approval_keys
from agentic_os.mission.execution_auth import strip_exec_auth_keys, verify_execution_authorization
from agentic_os.mission.profile import is_production

log = logging.getLogger("agentic_os.route_authz")

ACCESS = ("read_only", "public_intake", "stages_only", "authority_required", "human_only", "operator_boundary")
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
HEADER_EXEC = "x-execution-authorization"
HEADER_SERVICE = "x-service-token"
MAX_BODY = 1_000_000

# Whether a policy is acted on used to be decided solely by the execution profile, and the shipped deployment
# files leave that profile unset: the default `docker compose up` computed every policy and honoured none of
# them. The posture below is decided per request from facts the process can actually observe, and it fails
# closed: enforcement is what a deployment gets without asking, and the only way to get the advisory posture
# is to state something true about the deployment.
#
#   enforce  — the decision is returned to the client (401/403) instead of logged and allowed through.
#   advisory — the decision is computed and recorded, and the request proceeds (declared-local development).
#
# A request is enforced unless one of these is positively true:
#   * the request was produced by an in-process harness (no network peer exists at all), or
#   * the peer is loopback AND the deployment declared that nothing forwards to it
#     (`AGENTIC_OS_BEHIND_PROXY=0`).
# Unknown provenance enforces. In particular a loopback peer with no declaration enforces, because a reverse
# proxy terminating on the same host connects over 127.0.0.1 and is indistinguishable at the socket — see
# agentic_os/app_kit/reachability.py and tests/test_route_authz_real_topology.py, which demonstrate both the
# ambiguity and its closure.
# `AGENTIC_OS_ROUTE_AUTHZ_ENFORCE` overrides the computation: `profile` restores the pre-audit behaviour
# (enforce iff production), `always` enforces everywhere, and the unset default is `auto`.
ENV_ENFORCE = "AGENTIC_OS_ROUTE_AUTHZ_ENFORCE"
# Uvicorn's own "I sit behind a proxy on these addresses" switch. Its presence is the operator telling us
# that loopback peers may be forwarding other people's requests, so loopback stops being proof of locality.
ENV_FORWARDED_ALLOW_IPS = "FORWARDED_ALLOW_IPS"
# The deployment's statement about what fronts it: `0`/`false`/`no` says nothing forwards to this process
# (loopback really is a local client); `1`/`true`/`yes` says something does. Any other value, including the
# unset default, is UNKNOWN and enforces — the absence of a statement is not evidence of locality.
ENV_BEHIND_PROXY = "AGENTIC_OS_BEHIND_PROXY"


def front_declaration() -> str:
    """`proxied`, `direct`, or `unknown` — what the deployment has stated about its front.

    `unknown` is the default and is treated as exposed. A deployment that wants the advisory posture has to
    say `AGENTIC_OS_BEHIND_PROXY=0`, which is a claim about its own topology rather than a default.
    """
    if os.environ.get(ENV_FORWARDED_ALLOW_IPS, "").strip():
        return "proxied"                  # uvicorn is parsing forwarded headers: loopback peers may relay
    value = os.environ.get(ENV_BEHIND_PROXY, "").strip().lower()
    if value in ("1", "true", "yes"):
        return "proxied"
    if value in ("0", "false", "no"):
        return "direct"
    return "unknown"


def _bind_is_published() -> bool:
    """The bind host this process was told to use. `0.0.0.0`/`::`/a named address means other machines can
    reach it; only an explicit loopback bind counts as unpublished."""
    host = (os.environ.get("AGENTIC_OS_BIND_HOST", "") or os.environ.get("HOST", "")).strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1"):
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True                       # a name we cannot place counts as published


def _peer(scope: dict):
    """The address the socket arrived on, as an IP object, or None when the entry is not an address.

    The ASGI `server` entry is written by the server implementation, never by the caller, so a remote client
    cannot forge it. It is not, however, always an address: uvicorn over a Unix socket reports the socket
    *path* there (`server=("/run/app.sock", 0)`) and reports **no client at all** (`client=None`). An
    unplaceable `server` therefore means "this process cannot tell where the request came from", which is
    not the same statement as "no request came from anywhere" — see `_in_process_harness` for that call.
    """
    host = ((scope or {}).get("server") or ("", 0))[0] or ""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _in_process_harness(scope: dict) -> bool:
    """True only for a request no socket carried — an in-process call, which is the one case that gets the
    advisory posture without a peer address.

    Two shapes reach `_peer` as None and they must not be conflated:

    * a real socket this process cannot place, because the transport put the **socket path** in `server`:
      uvicorn on a Unix domain socket reports `server=("/run/app.sock", 0)` and `client=None`. nginx-fronting
      uvicorn-`--uds` is a common hardened topology and looks exactly like this from the inside;
    * a request with no accepted socket: no `server` entry at all, or a non-address **label** such as the
      `testserver` a test transport writes.

    A path is not a hostname: a value containing a path separator can only name a socket, so the first case
    is unknown provenance and enforces. Treating it as a harness would leave every policy advisory on a
    deployment that is in practice behind a front — a fail-open resting on the assumption that only tests
    hide the peer. A bare label stays advisory: every harness in this repository produces one, and no
    network client can forge `server` at all.

    Residual and stated rather than hidden: the ASGI spec makes `server` optional, so a server that omits it
    on a routable socket would read as in-process. uvicorn sets it — verified over both TCP and a Unix socket
    in tests/test_route_authz_real_topology.py; other fronts are unverified here, so a deployment on anything
    other than uvicorn should set `AGENTIC_OS_ROUTE_AUTHZ_ENFORCE=always` until it has checked.
    """
    scope = scope or {}
    server = scope.get("server")
    if not server:
        return True                                        # no accepted socket: built in process
    name = str(server[0] or "")
    return "/" not in name                                 # a label is a harness; a path is a socket


def enforces(scope: dict) -> bool:
    """True when a policy decision on THIS request must be acted on rather than recorded.

    Enforcement is the default. Advisory behaviour is available in exactly two situations — an in-process
    request with no network peer, or a loopback peer in a deployment that declared itself directly reachable —
    and nothing else buys it: an address the process cannot place, a declared proxy, an unknown front, or a
    published bind host all mean the declared policies are enforced.
    """
    if is_production():
        return True
    mode = os.environ.get(ENV_ENFORCE, "").strip().lower() or "auto"
    if mode == "profile":
        return False                      # production already returned above: pre-audit behaviour
    if mode == "always":
        return True
    if mode == "exposure":                # the interim posture, kept for operators who set it
        return not arrived_on_loopback(scope)
    if mode != "auto":
        return True                       # an unrecognised posture is not a licence to stop enforcing
    if _bind_is_published():
        return True                       # the operator told us other machines can reach this process
    peer = _peer(scope)
    if peer is None:
        # An unplaceable peer is not the same as no peer. Only a request that no socket carried — an
        # in-process call — stays advisory; a socket that reports neither an address we can place nor any
        # client identity is unknown provenance, and unknown provenance enforces.
        return not _in_process_harness(scope)
    if peer.is_loopback:
        return front_declaration() != "direct"    # loopback + undeclared provenance enforces
    return True                           # a routable peer (container network, LAN, internet)





_marker: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar("route_authz_marker", default=None)


@dataclass(frozen=True)
class RoutePolicy:
    capability: str
    access: str
    permission: str = ""                      # default "<app>:write" (set at install)
    agent_actions: tuple = ()                 # body.action values an AGENT may approve on this route (allowlist; default none)
    rationale: str = ""
    max_body: int = 0                         # largest request body this route accepts, in bytes; 0 = the default (MAX_BODY)

    def __post_init__(self) -> None:
        if self.access not in ACCESS:
            raise ValueError(f"access must be one of {ACCESS}, got {self.access!r}")
        if self.access in ("public_intake", "read_only", "stages_only") and not self.rationale.strip():
            raise ValueError(f"{self.capability}: access '{self.access}' needs a written rationale")
        if self.access in ("authority_required", "human_only", "stages_only") and not self.capability:
            raise ValueError("a capability name is required")


@dataclass
class AuthzContext:
    kind: str = "anonymous"                   # anonymous | human | agent | service
    subject: str = ""
    tenant: "str | None" = None
    permissions: tuple = ()
    capabilities: tuple = ()
    claims: "dict | None" = None
    credential_rejected: bool = False         # a credential was presented but did not verify
    approval_marker: "dict | None" = None


def current_marker() -> "dict | None":
    """The approval marker the CURRENT request earned from an authenticated context, else None. Apps' existing marker helpers
    OR this with their own operator-credential check; a request body can never supply it."""
    return _marker.get()


def route_inputs(body: Any, path_params: "dict | None") -> dict:
    """The canonical effective inputs of a REST call: JSON-object body (approval/authorization keys stripped) plus path
    parameters. Issuer and verifier must agree; this is the one definition."""
    base = dict(body) if isinstance(body, dict) else {}
    out = strip_exec_auth_keys(strip_approval_keys(base))
    if path_params:
        out["_path_params"] = {str(k): str(v) for k, v in path_params.items()}
    return out


def operator_credential() -> tuple:
    user = os.environ.get("OPERATOR_BASIC_AUTH_USER", "")
    pw = os.environ.get("OPERATOR_BASIC_AUTH_PASS", "")
    if not (user and pw):
        from agentic_os.secrets.bootstrap import managed_secret  # noqa: PLC0415  (the managed secret is never in os.environ)
        combo = os.environ.get("OPERATOR_BASIC_AUTH") or managed_secret("OUTREACH_BASIC_AUTH")
        user, _, pw = combo.partition(":")
    return user, pw


def _basic_operator(auth_header: str) -> bool:
    user, pw = operator_credential()
    if not (user and pw) or not auth_header.startswith("Basic "):
        return False
    try:
        gu, _, gp = base64.b64decode(auth_header[6:]).decode("utf-8", "replace").partition(":")
    except Exception:  # noqa: BLE001
        return False
    return bool(hmac.compare_digest(gu.encode(), user.encode()) & hmac.compare_digest(gp.encode(), pw.encode()))


def service_identities() -> dict:
    """`AGENTIC_OS_SERVICE_TOKENS`: {"console": {"token": "...", "capabilities": ["billing.*"]}}. Malformed means none."""
    raw = os.environ.get("AGENTIC_OS_SERVICE_TOKENS", "").strip()
    if not raw:
        return {}
    try:
        d = json.loads(raw)
        return {str(k): {"token": str(v["token"]), "capabilities": tuple(v.get("capabilities", ()))}
                for k, v in d.items() if isinstance(v, dict) and v.get("token")}
    except Exception:  # noqa: BLE001
        return {}


def _granted(perm: str, refs) -> bool:
    return any(fnmatchcase(perm, r) for r in refs)


def authenticate(headers: "dict[str, str]", *, app_name: str, policy: RoutePolicy, body: Any, path_params: dict,
                 replay_guard) -> AuthzContext:
    """Classify the caller. An execution authorization wins over every other credential on the request: a request that
    carries one is an AGENT request and gets no human privileges from any other header."""
    exec_tok = headers.get(HEADER_EXEC)
    if exec_tok:
        claims = verify_execution_authorization(
            None, exec_tok, operator=app_name, capability=policy.capability, inputs=route_inputs(body, path_params),
            idempotency_key=headers.get("idempotency-key", ""), replay_guard=replay_guard,
            tenant=os.environ.get("AGENTIC_OS_TENANT", "").strip() or None)      # a deployment bound to a tenant refuses others
        if claims is None:
            return AuthzContext(credential_rejected=True)
        return AuthzContext(kind="agent", subject=claims["lease_id"], tenant=claims["tenant"], claims=claims)
    svc = headers.get(HEADER_SERVICE)
    if svc:
        for name, ident in service_identities().items():
            if hmac.compare_digest(svc.encode(), ident["token"].encode()):
                return AuthzContext(kind="service", subject=name, capabilities=ident["capabilities"])
        return AuthzContext(credential_rejected=True)
    auth = headers.get("authorization", "")
    if _basic_operator(auth):
        return AuthzContext(kind="human", subject="operator", permissions=("*",),
                            approval_marker={"approved": True, "by": "operator-basic"})
    if auth.startswith("Bearer "):
        from agentic_os.mission.control_auth import resolve_caller, tenant_limits
        try:
            caller = resolve_caller(auth)
        except Exception:  # noqa: BLE001 - HTTPException: not a configured token
            return AuthzContext(credential_rejected=True)
        if caller.role == "admin":
            return AuthzContext(kind="human", subject="admin", permissions=("*",),
                                approval_marker={"approved": True, "by": "admin-token"})
        refs = tuple(tenant_limits(caller.tenant)[0]) if caller.tenant else ()
        return AuthzContext(kind="human", subject=f"{caller.role}:{caller.tenant}", tenant=caller.tenant,
                            permissions=refs,
                            approval_marker={"approved": True, "by": f"tenant:{caller.tenant}"})
    return AuthzContext()


#: Set on the ASGI scope by the desktop's local capability gate (``agentic_os.local_capability``), and only by it: the gate removes any copy
#: that arrives from an outer layer and sets the key after it has checked Host, Origin, Fetch-Site, the session and (on a write) the CSRF
#: header. A network client cannot put a key on the scope. The literal is repeated here so this module does not import the desktop gate
#: (``products/principal.py`` does the same; tests/test_route_authz_local_owner.py pins that the three are equal).
LOCAL_SESSION_SCOPE_KEY = "agentic_os.local_session"
LOCAL_OWNER = "local-owner"


def local_owner(scope: dict, ctx: AuthzContext) -> AuthzContext:
    """The person at the desktop, when the request carries no other credential.

    The desktop app has one user and no operator token: the local session IS the authentication. Without this the production profile, which
    enforces every route policy, would refuse the owner's own captures and decisions as anonymous. A request that presents any other
    credential keeps that credential's verdict: an execution authorization stays an agent, a rejected credential stays rejected."""
    if ctx.kind != "anonymous" or ctx.credential_rejected or (scope or {}).get(LOCAL_SESSION_SCOPE_KEY) is None:
        return ctx
    return AuthzContext(kind="human", subject=LOCAL_OWNER, permissions=("*",), approval_marker={"approved": True, "by": LOCAL_OWNER})


def decide(policy: RoutePolicy, ctx: AuthzContext, body: Any, *, app_name: str) -> "tuple[bool, int, str, dict | None]":
    """(allowed, http status if refused, reason, approval marker for the handler). Pure."""
    action = str((body or {}).get("action", "")) if isinstance(body, dict) else ""
    perm = policy.permission or f"{app_name}:write"
    agent_ok = action in policy.agent_actions
    marker = None
    if ctx.kind == "human" and _granted(perm, ctx.permissions):
        marker = ctx.approval_marker                       # a person with the permission may approve
    elif ctx.kind == "agent" and agent_ok:
        marker = {"approved": True, "by": "execution-authorization", "lease": ctx.subject}
    access = policy.access
    if access in ("read_only", "public_intake", "operator_boundary"):
        return True, 200, "", None
    if access == "stages_only":
        return True, 200, "", marker
    if ctx.credential_rejected:
        return False, 403, "the presented credential did not verify", None
    if ctx.kind == "anonymous":
        return False, 401, "authentication and authority are required for this action", None
    if access == "human_only":
        if ctx.kind != "human" or not _granted(perm, ctx.permissions):
            return False, 403, "this is a human decision and needs a person holding the permission", None
        return True, 200, "", marker
    # authority_required
    if ctx.kind == "human":
        if not _granted(perm, ctx.permissions):
            return False, 403, f"this credential does not hold the '{perm}' permission", None
        return True, 200, "", marker
    if ctx.kind == "agent":
        return True, 200, "", marker
    if ctx.kind == "service":
        if not any(fnmatchcase(policy.capability, c) for c in ctx.capabilities):
            return False, 403, "this service identity lacks the capability", None
        return True, 200, "", None
    return False, 403, "refused", None


class RouteAuthzMiddleware:
    """Pure ASGI (so the request-scoped marker reaches sync handlers running in the threadpool)."""

    def __init__(self, app, *, owner, app_name: str, policies: dict, replay_guard=None) -> None:
        self.app, self.owner, self.app_name, self.policies = app, owner, app_name, policies
        self.replay_guard = replay_guard
        self._warned: set = set()

    def _templates(self):
        """Policy keys compiled with Starlette's own path compiler, most specific first. Matching against the declared
        templates (not the framework's route tree) keeps this independent of how FastAPI nests included routers."""
        if not hasattr(self, "_compiled"):
            from starlette.routing import compile_path
            rows = []
            for key in self.policies:
                method, _, template = key.partition(" ")
                regex, _fmt, convertors = compile_path(template)
                rows.append((template.count("{"), len(template), method, template, regex, convertors, key))
            self._compiled = sorted(rows, key=lambda r: (r[0], -r[1]))
        return self._compiled

    @staticmethod
    def _route_path(scope) -> str:
        """The path the app's own routes are declared against. When the app is mounted under a base path (`/projects`), the server keeps the
        full path and records the prefix in `root_path`; matching must be against what is left, or every request would look like a route
        nobody classified (and be refused in production)."""
        path, root = scope["path"], scope.get("root_path", "") or ""
        if root and path.startswith(root.rstrip("/") + "/"):
            return path[len(root.rstrip("/")):]
        return path

    def _match(self, scope):
        method = "WS" if scope["type"] == "websocket" else scope["method"]
        path = self._route_path(scope)
        for _n, _l, m, template, regex, convertors, key in self._templates():
            if m != method:
                continue
            hit = regex.match(path)
            if hit:
                return key, {k: convertors[k].convert(v) for k, v in hit.groupdict().items()}
        return None, {}

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or (scope["type"] == "http" and scope["method"] not in WRITE_METHODS):
            return await self.app(scope, receive, send)
        key, path_params = self._match(scope)
        policy = self.policies.get(key) if key else None
        if policy is None:
            # A write request that matches no declared policy: either a real route nobody classified, or a path that
            # does not exist. Production refuses both (fail closed); the CI registry test catches the first.
            label = f"{'WS' if scope['type'] == 'websocket' else scope['method']} {scope['path']}"
            if enforces(scope):
                return await self._refuse(scope, send, 403, f"{label} has no authorization policy")
            if label not in self._warned:
                self._warned.add(label)
                log.warning("write request %s to %s matches no RoutePolicy (refused in production)", label, self.app_name)
            return await self.app(scope, receive, send)
        limit = policy.max_body or MAX_BODY
        if scope["type"] == "http":
            # A body over the route's limit is REFUSED, never cut: a truncated body used to reach the handler and fail there as
            # "invalid JSON", which told the client nothing about the real cause.
            cl = {k.lower(): v for k, v in scope.get("headers", [])}.get(b"content-length", b"")
            if cl.isdigit() and int(cl) > limit:
                return await self._refuse(scope, send, 413, f"request body exceeds {limit} bytes")
        body_bytes, receive = await self._buffer(scope, receive, limit) if scope["type"] == "http" else (b"", receive)
        if len(body_bytes) > limit:
            return await self._refuse(scope, send, 413, f"request body exceeds {limit} bytes")
        try:
            body = json.loads(body_bytes) if body_bytes else {}
        except Exception:  # noqa: BLE001
            body = {}
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        ctx = authenticate(headers, app_name=self.app_name, policy=policy, body=body, path_params=path_params,
                           replay_guard=self.replay_guard)
        ctx = local_owner(scope, ctx)
        allowed, status, reason, marker = decide(policy, ctx, body, app_name=self.app_name)
        scope.setdefault("state", {})["authz"] = ctx
        if not allowed and enforces(scope):
            return await self._refuse(scope, send, status, reason)
        token = _marker.set(marker)
        try:
            return await self.app(scope, receive, send)
        finally:
            _marker.reset(token)

    @staticmethod
    async def _buffer(scope, receive, limit: int = MAX_BODY):
        chunks, more = [], True
        while more:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                break
            chunks.append(msg.get("body", b""))
            more = msg.get("more_body", False)
            if sum(map(len, chunks)) > limit:
                break
        data = b"".join(chunks)
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": data, "more_body": False}
            return await receive()
        return data, replay

    @staticmethod
    async def _refuse(scope, send, status, reason):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        payload = json.dumps({"error": "unauthorized" if status == 401 else "too_large" if status == 413 else "forbidden", "reason": reason}).encode()
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
        if status == 401:
            headers.append((b"www-authenticate", b'Basic realm="operator"'))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": payload})


def _walk(routes, out):
    """Flatten a router tree. Handles both flattened routes and FastAPI's lazily-included routers
    (`effective_candidates()` yields each included route with its full, prefixed path)."""
    for r in routes:
        if hasattr(r, "effective_candidates"):
            _walk(r.effective_candidates(), out)
            continue
        route = getattr(r, "original_route", r)
        path = getattr(r, "path", "") or getattr(getattr(r, "starlette_route", None), "path", "") or getattr(route, "path", "")
        if not path:
            continue
        if route.__class__.__name__ in ("WebSocketRoute", "APIWebSocketRoute"):
            out.add(f"WS {path}")
        for m in (getattr(route, "methods", None) or set()) & WRITE_METHODS:
            out.add(f"{m} {path}")


def write_routes(app) -> "list[str]":
    """Every state-changing HTTP route and every WebSocket route the app really serves, as 'METHOD /path'."""
    out: set = set()
    _walk(app.router.routes, out)
    return sorted(out)


def unclassified(app, policies: dict) -> "list[str]":
    return [r for r in write_routes(app) if r not in policies]


def install(app, app_name: str, policies: dict, *, replay_guard=None) -> None:
    """Apply `policies` ({'POST /path': RoutePolicy}) to `app`. Safe to call once per app, after the app object exists."""
    from agentic_os.mission.approval import default_replay_guard
    norm = {k: (v if v.permission else RoutePolicy(v.capability, v.access, f"{app_name}:write", v.agent_actions, v.rationale, v.max_body))
            for k, v in policies.items()}
    app.add_middleware(RouteAuthzMiddleware, owner=app, app_name=app_name, policies=norm,
                       replay_guard=replay_guard or default_replay_guard())
    # added after, so it runs BEFORE authorization: a hostile body is refused (400) before anything parses it (rc2, G5)
    from agentic_os.app_kit.json_depth import JsonDepthMiddleware
    app.add_middleware(JsonDepthMiddleware)
    app.state.route_policies = norm


class RouteCatalog:
    """Lets the direct-action authorizer see REST route capabilities next to the mission registry's: an agent obtains an
    authorization for 'billing.agent_run' the same way it does for an operator capability."""

    def __init__(self, base=None, apps: "dict | None" = None) -> None:
        self.base, self.apps = base, dict(apps or {})

    def add_app(self, app_name: str, policies: dict) -> None:
        self.apps[app_name] = policies

    def get(self, capability: str):
        spec = self.base.get(capability) if self.base is not None else None
        if spec is not None:
            return spec
        from types import SimpleNamespace
        for app_name, pols in self.apps.items():
            for pol in pols.values():
                if pol.capability == capability and pol.access in ("authority_required", "stages_only"):
                    return SimpleNamespace(operator=app_name, side_effecting=True, approval_required=False, undo=None,
                                           compensation=None, cost=None, route_access=pol.access,
                                           agent_actions=pol.agent_actions)
        return None
