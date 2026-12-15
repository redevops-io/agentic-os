# Security model

Control plane, security profile and the operator authority boundary, approval tokens, permissions and gate notifications. Secrets are in [SECRETS.md](SECRETS.md).

## Contents

- [Control-plane auth, idempotency cache and multi-replica limits](#control-plane-auth-idempotency-cache-and-multi-replica-limits) (was `CONTROL_PLANE_SECURITY.md`)
- [Security profile and the operator authority boundary](#security-profile-and-the-operator-authority-boundary) (was `SECURITY_PROFILE.md`)
- [Authority selectors and amounts](#authority-selectors-and-amounts) (rc2)
- [Hosted default-profile posture](#hosted-default-profile-posture)
- [Signed approval tokens (HTTP operators)](#signed-approval-tokens-http-operators) (was `APPROVAL_TOKENS.md`)
- [Permissions plane — access-control admin](#permissions-plane--access-control-admin) (was `permissions.md`)
- [Gate notifications](#gate-notifications) (was `GATE_NOTIFICATIONS.md`)
- [Child agents](#child-agents)
- [Deal closing: action classes and explicit grants](#deal-closing-action-classes-and-explicit-grants)
- [Context integrity and the sentinel feed](#context-integrity-and-the-sentinel-feed)
- [Execution authority in every profile, operator principals and integrity records](#execution-authority-in-every-profile-operator-principals-and-integrity-records)

## Control-plane auth, idempotency cache and multi-replica limits

### Mutating endpoints, and reads of non-public state, require a token
`AGENTIC_OS_CONTROL_TOKEN` gates every endpoint that can change state; on the main control plane the same credential (or `AGENTIC_OS_API_KEY`) also gates five reads of non-public state, which additionally accept the read-only `AGENTIC_OS_DASHBOARD_TOKEN` (header `X-Dashboard-Token`) and nothing else does:

| Surface | Token required | Open |
|---|---|---|
| `agentic_os.mission.unified_server` | `POST /api/bridge/invoke`, `POST /api/missions/{id}/approve` | `/api/connections`, `/api/needs-you`, `/api/missions/*`, `/api/bridge/capabilities`, `/` |
| `agentic_os.control_plane` | mutating: `POST /up`, `/down`, `/dispatch`, `/approvals/{id}/{decision}`; reads of non-public state: `GET /approvals` (the payloads), `GET /jobs/{id}`, `GET /api/fleet`, `GET /status`, `GET /notify/status`, `/openapi.json`; separate privilege: `/api/permissions/*` (all routes) | `/health` (liveness only for an anonymous caller; the `security` posture block needs the fleet credential), `/modules`, the static pages, `/capabilities` (names only for an anonymous caller; detail needs a control or tenant token), `/cockpit`, `/buildinfo` (mission routers), **and the module proxy `/m/<name>`, `/m/<name>/raw`, `GET`/`POST /m/<name>/api/*`, which is anonymous** (public issue #528) |

Send `Authorization: Bearer <token>` (compared with `hmac.compare_digest`).
* token unset (and, on the main control plane, no legacy `AGENTIC_OS_API_KEY`) -> **503** with a message; the endpoint never runs open;
* wrong / missing credentials -> **401**; correct -> normal handling.

The main control plane still accepts the legacy `X-API-Key` (`AGENTIC_OS_API_KEY`) as an alternative for the fleet routes; the grants API is a separate privilege (`PERMISSIONS_ADMIN_KEY` only). **Behaviour change:** an unset key used to mean "open"; it now means "disabled".
`python -m agentic_os.mission.unified_server` binds `127.0.0.1` (override with `UNIFIED_HOST`, port `UNIFIED_PORT`, default 8090).
`agentic_os/mission/control_plane.py` is only the wire-protocol codec (no HTTP surface), so nothing to gate there.
**The module proxy: reads anonymous, writes contained (2026-11-08).** `GET /m/<name>`, `GET /m/<name>/raw` and `GET /m/<name>/api/*` still forward anonymously — that is the public demo surface, pinned by `audit/public_demo_contract.json`. `POST /m/<name>/api/*` no longer does: a write is forwarded only when the connection **arrived over loopback**, or the operator has set `DEMO_ALLOW_WRITES=1` on a deployment where a caller-authenticating proxy really sits in front of the port. The decision reads the ASGI `server` scope, which uvicorn fills with the **local address of the accepted socket**, per connection — verified against a real server: a `0.0.0.0` bind dialled from loopback reports `127.0.0.1`, and a `::` bind dialled from `::1` reports `::1`. No `Host`, `X-Forwarded-For` or Cloudflare header can change which local address the connection was delivered on, and a request that reaches the app with no edge in front is judged by the same rule. `DEMO_READ_ONLY=1` still refuses POST everywhere, including loopback. This closes the write half of public issue #528.

**What the socket test deliberately does not claim.** A reverse proxy terminating *on the same host* connects over loopback, so its writes are forwarded; the gate describes the socket, not who is upstream. An edge that terminates outside the host — the Cloudflare tunnel container, which reaches the control plane over the container network — arrives on the container's interface address and is refused. Treat a same-host proxy in front of this port as part of the trusted surface: it must authenticate callers itself, or `DEMO_READ_ONLY=1` should be set. What remains unverified is the read half: whether each app's own gate stops a request that arrives through the proxy. Do not expose the control plane's port to an untrusted network; put an authenticating reverse proxy in front of it or block `/m/` there.

### Mission API (`/missions`, `/inbox`, `/cockpit`, `/capabilities`, `/learning`) - default-deny

`agentic_os.mission.api` (mounted by `mission.service.mount()` / `build_mission_app()` and by `deploy/sidekick-devops`) is guarded by ONE router-level dependency, `agentic_os.mission.api_gate.mission_gate`, attached to all three routers. A route added later is protected automatically. `api_gate.py` depends only on `control_auth` and FastAPI.

**The rules**
1. Every non-GET/HEAD/OPTIONS route requires `Authorization: Bearer <token>`; `@public` is never honoured for mutating methods.
2. **Reads are gated by default too.** Only `@public` routes are open: `/capabilities` (the global capability catalogue, not mission data), `/buildinfo`, and the static `/cockpit` HTML shell.
3. A token that is presented but invalid is **401 on every route** (public ones included), never silently treated as anonymous.
4. `/learning` (global learner state) is `@admin_only`: tenant/approver tokens get 403.
5. `tests/test_mission_api_default_deny.py` introspects the app and fails if any POST/PUT/PATCH/DELETE route lacks the dependency.

| Env var | Meaning |
|---|---|
| `AGENTIC_OS_CONTROL_TOKEN` | Admin token (same as the other control surfaces). Acts on all tenants. |
| `AGENTIC_OS_TENANT_TOKENS` | Optional `tenantA=<tokA>,tenantB=<tokB>`. A tenant (requester) token can only create/read/approve/simulate missions whose `tenant` equals its own; the tenant comes from the token, never a header or body. Cross-tenant and untenanted missions return **404**, identical to "not found". Reads (list, inbox, events...) are filtered to the tenant. |
| `AGENTIC_OS_TENANT_LIMITS` | Optional JSON `{"tenantA": {"policy_refs": ["x:read"], "budget_usd": 25}}`. A tenant caller's grants and spend ceiling come from here, never from the request: a wildcard grant is refused, requested grants are intersected with the list, and the budget is clamped. A tenant with no entry gets no grants. An entry may set `expires_at` (RFC 3339 with its offset, or epoch seconds): from that moment the tenant's requester and approver tokens are refused (401), with no restart and nothing to revoke. An unreadable value counts as expired. |
| `AGENTIC_OS_APPROVER_TOKENS` | Optional `tenantA=<tokA2>`: separation of duty, **per tenant**. Once a tenant has an approver token, that tenant's requester token gets **403** on `/approve` (and on every other decision route) while it stays identified, with its tenant's access, for everything else; another tenant's approver changes nothing for it. Only the tenant's approver token (or the admin token) can approve. Approver tokens can read their tenant and approve but cannot create or simulate. **When unset, requester == approver** (the token that created a mission can approve its gates). |
| `AGENTIC_OS_GATE_READS` | Default **on**. `0`/`false`/`no`/`off` opts out so reads are open and unscoped for anonymous callers. **Unsafe off loopback**: anyone can read every tenant's goals, inputs, events and evidence. Mutations stay gated either way. |

Invalid config fails closed: a token shared by two tenants, a tenant/approver token equal to another token, or a duplicate tenant raises `ConfigError` at `mount()` and answers **503** with the reason from the gate.
* neither token variable set -> **503**; missing/wrong token -> **401**; trailing-slash 307 redirects land on the gated route.
* Approvals: bearer token + tenant ownership (+ approver credential if configured); `decision` is validated; `_approval*` keys are stripped from `edit`; body flags such as `approved: true` are ignored. The signed approval token that operators verify at `/invoke` (`mission/approval.py`) is unchanged.
* Cockpit page: escapes text and attribute contexts, uses `data-*` + one delegated listener (no inline handlers), and asks for the token in an in-page form kept **in memory only** (lost on reload; nothing in web storage).

#### Deployment notes
* **Any deployment that mounts the mission routers must set `AGENTIC_OS_CONTROL_TOKEN`** (and/or `AGENTIC_OS_TENANT_TOKENS`), otherwise mutations and reads answer 503. With reads gated by default the cockpit shell loads but needs a token (or the explicit `AGENTIC_OS_GATE_READS=0` opt-out on a private network) to show data.
* The stack repo's `integrated.compose.yml` `control-plane` service (`agentic_os.control_plane:app`, port 8091, profile `v3`, legacy) mounts these routers via `service.mount` without a token: set `AGENTIC_OS_CONTROL_TOKEN` there before enabling the profile.
* `deploy/k3s/mission-demo/am_service.py` (stack repo) imports the same routers with CORS `*` and defines its own `/book/run` and `/missions/{mid}/stream` routes outside this gate: put them behind `mission_gate` (or the same bearer check) and drop wildcard CORS - tracked as a follow-up, not covered by this repo's PR.
* `deploy/sidekick-devops/sidekick_server.py` inherits the gate; set the token env on that service.
* The enterprise fork (`agentic_os_enterprise/mission/api.py`) is patched separately.

### Projects API CORS
Same-origin only by default (the bundled UI is served by the API itself). Opt in to cross-origin callers with `PROJECTS_CORS_ORIGINS=https://a.example,https://b.example`.

### Operator idempotency cache
`Operator.invoke` dedupes on `(capability, inputs, Idempotency-Key)`: while that operator process is up, a repeat of a call that succeeded is
answered from the cache instead of running the handler again. This is not an exactly-once guarantee: the cache is in memory, bounded and
per process, and it is empty after a restart. What the mission runtime itself guarantees about repeats is in "Dispatch safety" below.
* Failure-shaped results (`mission.verify.result_failed`) and raised exceptions are **not** cached, so a retry after the backend recovers re-executes. A side-effect-free staged `pending_approval` result is cached; the approved retry carries `_approval` and so has a different key.
* Bounded LRU: `AGENTIC_OS_IDEMPOTENCY_MAX` (default 10000).
* **Per-process.** Not shared between replicas.

### Failure classifier (N4)
One classifier (`result_failed`) serves the verifier, marker synthesis and the cache. Beyond status/`ok`/`error`/HTTP-code shapes it flags: failed nested `results[]`/`items[]` elements, `failed_count > 0`, non-empty `failures`, string status codes (`"500"`), HTTP-style `{detail: "Forbidden"}` bodies, `verified: false`, and an empty `{}` from a side-effecting capability that declares no outputs.

### Multiple replicas
`ReplayGuard` (approval-token nonces) and the idempotency cache are in-memory and per-process. `agentic_os.mission.approval.SharedStore` is the protocol seam for a shared backend (e.g. Redis); none is shipped. Set `AGENTIC_OS_REPLICAS=<n>`; with n>1 a WARNING is logged at startup. Run one replica until a shared store exists.

### Projects API `POST /api/outcomes` (learning evidence)
The outcome log feeds `run_promotion_cycle`, so it is evidence, not telemetry. Two lanes:

| Lane | Selected by | Auth | Effect |
|---|---|---|---|
| **Demo / simulated** (default) | no `Authorization` header and `authoritative` not true | none (public demo stays open) | In-memory sandbox keyed by client IP (`X-Demo-Session` is only a sub-key): 50 events/session, 100/client IP, 500 sessions, 5000 global, 15 min TTL; when sessions or the global budget are exhausted the OLDEST other sessions are evicted rather than refusing everyone. Flagged `demo: true, simulated: true, namespace: "demo"`. Never written to any outcome store, never read by promotion, correlation or export. Behind a proxy (e.g. cloudflared) every request may share one peer IP: set `OUTCOMES_TRUSTED_PROXY_HEADER=cf-connecting-ip` (or `x-forwarded-for`, last entry used) AND `OUTCOMES_TRUSTED_PROXY_IPS=<proxy peer ips>`; the header is honoured only from those peers (default OFF, spoofed headers ignored). |
| **Authoritative** | `Authorization` header or `authoritative: true` | `AGENTIC_OS_CONTROL_TOKEN` bearer: unset -> 503, wrong/missing -> 401 | Appends one `OutcomeEvent`, only with a valid receipt. |

Authoritative requirements (4xx and **no append** otherwise):
* `intervention_id` (alias `decision_ref`) resolving to an **executed, non-shadow** `InterventionRecord` in the provider's `intervention_store` (404 unknown; 409 unexecuted or mismatching `execution_ref`/`mission_id`/`source_app`/`action_kind`). The store is configured with `INTERVENTION_STORE_PATH` (a durable JSONL `FileInterventionStore`, like `OUTCOME_STORE_PATH`); **unset => every authoritative write is rejected** (fail closed). Postgres intervention stores are not wired here.
* **Tenant:** `InterventionRecord.tenant_id` (default None). The request tenant must equal the receipt's tenant (None, `""` and whitespace all normalise to "untenanted"; mismatch => 409). The request tenant is currently a body **claim**: the control token is global, so this stops a receipt being replayed into other tenants' evidence but does NOT authenticate the caller as a tenant. The tenant is read from one function (`_outcome_tenant`) so it can later come from a tenant-bound token.
* `idempotency_key` (<=128 chars): the same key + tenant with an identical payload returns `duplicate: true` and appends nothing; the same key with a different payload (canonical SHA-256, kept in the event `note`) => 409.
* explicit `attribution_confidence` in [0,1]; `observed_reward` or `reward_dimensions`. All numbers must be finite; |reward| <= 1e6, 0 <= delay <= 10 years, <= 16 reward dimensions with keys <= 64 chars; violations => 422 (same limits on the demo lane). Request bodies over 16 KiB => 413, enforced by an ASGI middleware that counts streamed bytes (works for chunked bodies without `Content-Length`) on `/api/outcomes` and the promotion-cycle route.
* `source_app` / `action_kind` / `candidate_id` come from the receipt, not the caller.

`POST /api/projects/{id}/policy/promotion-cycle`: `apply=true` or any `tenant_id` requires the control token; an anonymous dry run evaluates only **untenanted** evidence. The cycle is always scoped to one tenant (no mixing).

Defence in depth: `OutcomeEvent.simulated=True` is refused by every `OutcomeStore.append` and filtered by `policy_promotion.run_promotion_cycle`. Store `append` is atomic (lock; `flock` + `O_APPEND` for the file store, multi-process safe on local filesystems (the lock is `flock` on POSIX and `LockFileEx` on Windows, `agentic_os/_platform/locks.py`; a platform with neither raises instead of appending unlocked) and unreliable on NFS; use the Postgres store or a single writer there) and idempotent on `event_id` (tenant-scoped). **Changed dedupe semantics:** a derived outcome with identical (source observation ids, selected intervention) is now dropped on append (previously both were stored). Trusted in-process callers (`apps/billing`, connectors) keep using `record_outcome_event` / store `append` directly.

## Security profile and the operator authority boundary

Authentication says who the caller is. It does not say what that caller may do. This page describes how the platform
keeps those apart.

### Profiles (`AGENTIC_OS_PROFILE`)

| Profile | Meaning |
|---|---|
| `production` | A durable authority store, guard and ledger are required; the mission runtime, gateway and Fleet refuse to start without one. Every mission node is checked against the owner's envelope. Operators require a durable, shared replay store. |
| `development` | Local mode: durability is not required. The mission runtime and an operator's `/invoke` enforce authority exactly as in production, and otherwise refuse side effects unless an explicit, named test policy was configured (see "Execution authority in every profile" and "The operator boundary" below). |
| `test` | Injected guards and clocks; durability not required. Same rule as `development`. |

An **unset** profile behaves as `development` and logs a warning (once per component). The mission runtime no longer runs
side effects in `development` without an envelope or a test policy; an install that has neither must declare one. `AGENTIC_OS_REQUIRE_AUTHORITY=1` is kept as an alias for `production`. Any other value is an error.
Official production deployments must set `AGENTIC_OS_PROFILE=production` explicitly; the Compose file passes the variable
through to every service that decides authority (empty means development).

**The control plane's mission service (`/missions`) in production.** It is built with the durable guard from
`AGENTIC_OS_AUTHORITY_DB` (store and ledger, the same wiring as the Fleet and the agent gateway). It also needs, on durable storage:
- `AGENTIC_OS_REPLAY_DB`;
- a durable event log: `MISSION_EVENT_BACKEND=jsonl` or `duckdb` with a `MISSION_EVENT_PATH` file (never `:memory:`), `postgres` with
  `MISSION_EVENT_DSN`, or the JSONL file in `MISSION_EVENT_LOG` (checked at start like `jsonl`: its directory must exist and be writable,
  and it is anchored).

When one is missing the mission service does not start, the log names each variable to set, and `/missions` answers 404. The rest of
the control plane starts.

A mission created over HTTP carries the authenticated principal behind the credential. Every node is authorized by the owner's envelope
stored under `<tenant>:<principal id>`: for example `acme:requester:acme` for the tenant token of `acme`, or `acme:admin` for the admin
token creating a mission for `acme`, whose body must then name the tenant. Without such an envelope the node is refused
(`AuthorityDeclined`) and the mission fails.

The operator issues the envelope with `agentic-os authority put-envelope` (and `list`, `revoke`; `agentic_os/mission/authority_cli.py`).
It holds only what the command states: the named capabilities, a risk tier, required spend and action ceilings, a required lifetime of at
most 366 days, and no delegation. Commands for Docker and Kubernetes are in `docs/CONTAINER_IMAGES.md`.

An approval never raises a ceiling. A step that would pass the envelope's spend, action or token ceiling, or a grant's call or
amount total, waits with a prompt that names the ceiling, how much of it is used and the two ways out: reject the step, or have the
owner replace the envelope with a higher ceiling (`agentic-os authority put-envelope --replace`) and then approve it.
`POST /missions/<id>/approve` on such a step answers 409 with the same text and records nothing; after the envelope is replaced, the
same approval runs the step.

Tests: `tests/test_production_mission_service.py`.

### Route-policy enforcement does not wait for the profile

A profile asks for provisioning a deployment may not have done yet (a durable authority store, an owner envelope), and
the shipped Compose files leave the profile unset — so enforcement used to be the one thing an operator got only by
opting in. That is inverted: an app's declared write-route policies are **enforced by default**, and the advisory
posture has to be claimed with a statement about the deployment.

| The request… | Posture |
|---|---|
| arrived on a routable address (a container edge like `172.17.0.4`, a LAN address, anything not loopback) | **enforced** |
| arrived over loopback, and the front is **undeclared** — provenance unknown | **enforced** |
| arrived over loopback, and the service declared `FORWARDED_ALLOW_IPS` or `AGENTIC_OS_BEHIND_PROXY=1` | **enforced** |
| any request while the process states a published bind host (`AGENTIC_OS_BIND_HOST` beyond loopback) | **enforced** |
| any request under `AGENTIC_OS_PROFILE=production` | **enforced** |
| arrived over loopback **and** the service declared `AGENTIC_OS_BEHIND_PROXY=0` | advisory |
| was produced by an in-process harness (no IP peer at all) | advisory |

Loopback is not proof of locality: a reverse proxy terminating on the same host connects over `127.0.0.1`, and the
accepted socket is then identical to a developer's own request. That is why an *unknown* front enforces — the bypass
a loopback default would leave is demonstrated end to end in `tests/test_route_authz_real_topology.py`, on a real
uvicorn behind a real forwarding proxy.

`AGENTIC_OS_ROUTE_AUTHZ_ENFORCE` overrides the computation: `always` enforces everywhere, `profile` restores the
pre-2026-11-08 behaviour (enforce only in production), unset is the default above. An unrecognised value enforces —
a typo in a security variable is not a licence to stop enforcing.

**Trusted network ranges are configured per service, by stating two facts:**

- `AGENTIC_OS_BEHIND_PROXY=1` / `FORWARDED_ALLOW_IPS=127.0.0.1` — something forwards other callers' requests to this
  process (uvicorn's own switch, the address of the proxy whose `X-Forwarded-For` is trusted).
- `AGENTIC_OS_BEHIND_PROXY=0` — nothing forwards here; a loopback peer really is a client on this machine. This is
  the **only** route to the advisory posture, and it is a claim about topology, not a default. `agentic-os-projects`
  makes it for you only while its local capability gate is on; with `AGENTIC_OS_LOCAL_CAPABILITY=off` nothing is declared
  unless you declare it.
- `AGENTIC_OS_BIND_HOST=0.0.0.0` (or `::`, or a named address) — other machines can reach this process, which
  outranks the front statement and enforces everything.

Both are required in the shipped Compose files for every published first-party service
(`tests/test_route_authz_exposure_gate.py` checks it, and names any service that loses one). Reads and public intake
are unaffected: `decide()` never refuses them, so enforcing the deniable classes is not a blanket authentication
wall — the public demo journeys stay open, verified through the proxy and directly.



**See the posture:** `GET /health` on the control plane (with the fleet credential) and on the suite server include `security`; every operator serves
`GET /_security`. A deployment that is in development mode, or whose guard or replay store is not durable, shows
`"ok": false` with the reasons: wire that into readiness checks and Edge Sentinel.

**Check before rollout:** `python -m agentic_os.mission.profile --require-production` exits 1 and lists every missing
requirement (profile, `AGENTIC_OS_AUTHORITY_DB`, `AGENTIC_OS_REPLAY_DB`, a signing secret of 32+ characters, an operator
token, no anonymous operator access).

### The operator boundary

An operator's `POST /invoke` runs a **side-effecting** capability only when all three of the following hold, in **every** profile
(`production`, `development`, `test` and unset). The profile does not change what is required; it only decides whether an explicit test
policy may stand in (see below). Implementation: `agentic_os/mission/invoke_gate.py`, called from `Operator.router()`.

1. **An authenticated identity.** An `AuthenticatedPrincipal` (`mission/principal.py`) built from the caller credential that
   `control_auth` accepted (`X-Control-Token`, or `Authorization: Bearer` for existing callers; admin or tenant token). The credential-less
   caller that `AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS=1` allows in development is marked `anonymous` and is not an identity: it can call a
   read-only capability, never a side-effecting one (401). The flag is not honoured in production at all (503, as if unset).
2. **Current, scoped authority**, evaluated when the call arrives with `AuthorityGuard.check` (revocation, expiry, delegation chain, scope,
   resources, tier, wall clock; no counter moves), never remembered from an earlier decision:
   * a verified **execution authorization** (`execution_auth.py`, below): the operator reads the reservation behind it from the shared
     authority ledger, takes the envelope key from there, and checks that envelope again. A reservation it cannot find, or one for another
     capability or tenant, is a refusal. An operator with no authority store cannot re-evaluate: it refuses in production, and outside
     production accepts the signed authorization as the control point's decision (the audit record says `execution_authorization`);
   * or a verified **human approval** bound to a mission whose envelope covers the call (the mission's own key, then `<tenant>:direct`, or
     whatever `Operator(authority_keys=...)` returns). An approval alone is not authority;
   * or, outside production only, an explicit **test policy** that lists the capability, and only while no envelope covers the call.
   A tenant credential acts only for its own tenant; the all-tenant admin credential acts for the tenant of the authorization or envelope.
3. **The applicable approval.** A capability declared `approval_required` runs only with a verified approval token bound to its exact inputs;
   an execution authorization can never stand in for it (403). Without one the call stages (`pending_approval`, nothing runs) after authority
   has been established, so a caller without authority gets the refusal, not an approval prompt. An envelope verdict of `ESCALATE` (a tier or
   amount past the grant) also needs a verified approval. A human approval satisfies an `ESCALATE`; it never overrides a `DENY` (revoked,
   expired, forbidden, out of scope, integrity failure).

**Read-only capabilities** (not `side_effecting`, not `approval_required`) need a credential whenever one is configured and no envelope
outside production. This is the rule the mission runtime applies to a read-only node. In production a read-only call still needs the
authenticated credential; the operator does not evaluate an envelope for it.

**Test policy (non-production only).** With nothing configured, every side-effecting `/invoke` is refused (401 for no identity, 403
otherwise) and no handler runs. The only way to run without an envelope or approval is an `AuthorityTestPolicy` (`mission/authority_policy.py`)
given to `Operator(test_policy=...)`, read from the JSON file named by `AGENTIC_OS_OPERATOR_TEST_POLICY`, or set as the class attribute
`Operator.test_policy` by a test suite: a name, a stated reason, `allow` patterns, `anonymous_operators` (the credential-less caller then runs
as the named test identity `test-identity:<name>`, recorded as unauthenticated) and `unapproved` patterns (the capabilities whose mandatory
approval it waives). It is shown by `GET /_security` (`invoke.test_policy`, and a warning), in the `X-Authority-Basis` response header (and `X-Authority-Approval` when it waived an approval) and in
every audit record. It never overrides an envelope that denies the call. In production a policy given to the constructor or the environment
raises `ProfileError` and a class-level default is ignored. `AGENTIC_OS_ALLOW_UNAPPROVED_INVOKE` is no longer read (a warning says so).

**Audit.** Every refusal, staged call and side-effecting allow is recorded: operator, capability, who (id, kind, tenant, method,
authenticated or test identity), tenant, mission, reservation, envelope key and digest, rule, reason, authority basis, approval state, profile,
test policy, a SHA-256 of the inputs (never the inputs), idempotency key. Records go to a bounded in-memory ring (`Operator.gate.audit.recent`),
the `agentic_os.operator.audit` logger and, when `AGENTIC_OS_OPERATOR_AUDIT_LOG` (or `Operator(audit_store=...)`) names a hash-chained
`EventStore`, to that log (stream `operator-invoke:<operator>`). With a durable store configured, a side-effecting call whose allow
record cannot be written is refused (503) instead of run unrecorded. A plain read is kept in the ring only.

**What a refusal says.** The wording is fixed: `authentication required: ...` (401) or `execution authorization required: this call is not
authorised` (403), whatever the reason. It does not say whether an envelope, a mission, a reservation or the capability exists; an unknown
capability is refused like a real one. The rule and reason are in the audit record only.

An execution authorization is bound to: operator, capability, tenant, mission, node, attempt, reservation (lease), envelope
digest, idempotency key and the canonical effective inputs. Change a recipient, an amount, the capability or the key and it no
longer verifies. The mission identity the handler sees comes from the **signed claims**, never from a `mission_id` in the body.
It is short-lived and **single-use**: the nonce is consumed through the replay store, which in production must be durable and
shared between replicas. It is signed with a key derived separately from the approval key, so an authorization can never pass
as an approval or the reverse. An authorization can never satisfy a capability that declares a mandatory approval.

**Issuers (the only two):**
* the mission runtime, at dispatch, only for the one caller that wins the reservation's RESERVED to DISPATCHED transition;
* the direct-action authorizer (`POST /actions/authorize`, mounted when the runtime has a guard), for an authenticated user acting
  without a mission. It evaluates the same envelope and limits, never authorizes a mandatory-approval capability, and leaves the
  reservation RESERVED: the operator performs the dispatch when it consumes the token, so an unused authorization costs nothing
  once it expires and can be swept, and a swept or already-used reservation can never be dispatched.

**After a timeout:** the reservation becomes UNKNOWN and stays counted. Because the dispatch transition can be won only once, no
fresh authorization exists for that attempt, so the effect cannot be retried by minting another token. Reconcile it
(`AuthorityGuard.reconcile(lease, executed)`) after an independent check.

Operators that share the runtime's `AGENTIC_OS_AUTHORITY_DB` re-evaluate the envelope behind an authorization on arrival and settle (or mark
UNKNOWN) the reservation behind one they consumed; the shared database is required for the direct-action flow and for the call-time check.

Limits: `Operator.invoke()` (the in-process path used by `LocalOperatorClient` and by tests) is not the HTTP surface and does not run this
gate: its caller is the trusted runtime, which has already decided. The `principal` proof is an in-process HMAC (see "Operator principals").
Execution authorizations are re-evaluated only by an operator that can read the authority ledger; one without it relies on the signature and the
120 second lifetime outside production, and refuses in production.

### The apps' own REST routes

Every state-changing route an app serves declares a policy in `apps/<app>/route_policy.py`; one middleware
(`agentic_os/app_kit/route_authz.py`) enforces it. In production an unauthorised call is refused before the handler runs and a write
request matching no policy is refused.

| Class | Meaning |
|---|---|
| `read_only` | a POST used for a query |
| `public_intake` | anonymous by design, with a written rationale (the privacy request forms) |
| `stages_only` | the core stages unless an approval marker is injected; the marker comes only from an authenticated context |
| `authority_required` | a human holding the permission, an agent authorization, or a service capability |
| `human_only` | a person holding the permission: agents and services are refused |
| `operator_boundary` | the operator's `/invoke` (enforced by the operator) |

Contexts: **human** (operator credential, admin token, or a tenant token that holds the route's permission; a tenant token alone is not enough),
**agent** (`X-Execution-Authorization`, bound to app, capability, tenant, idempotency key and the exact request; single-use), **service**
(`X-Service-Token` with explicit capabilities). A request carrying an authorization is an agent request and gets no human privileges from any other header.
On a multiplexed `/agent/run` route an agent earns an approval marker only for actions listed in the route's `agent_actions` (none by default).

`approval_required` is enforced on every operator `/invoke` in every profile: without a verified human approval the handler does not run
(a mandatory approval is waived only by an explicit, named test policy that lists the capability under `unapproved`, outside production; see "The operator boundary").

Adding a write route without a policy fails CI. See `audit/operator_capability_inventory.md` (generated by `scripts/audit_operator_capabilities.py`)
and findings F20 to F22 in `audit/autonomy-authority-audit.md`, including what this does NOT cover (the kernel services, and network egress).

### The network boundary

Authorization decides who may do what through our APIs; it cannot constrain a process that opens its own socket or shells out. The apps stack can
run behind an allowlist egress proxy on an internal network (`deploy/apps/compose.egress.yml`, or `deploy/k8s/networkpolicy-egress.yaml`):
no route out except the proxy, which denies by default, refuses private/loopback/metadata destinations unless a rule says `private`, connects only to
the address it checked, and logs every decision. It is **opt-in** (the default install is unchanged), its allowlist is **global**, and it does not
inspect payloads. `profile.status()` reports `egress_proxy_configured` as an advisory, and `--require-egress` makes the production preflight fail without one.
Full guarantees and limits: `deploy/egress/README.md`.

### Unknown outcomes: park, reconcile, resume

When a dispatched node's outcome is unknown (the process died, or a side-effecting call errored after it may have been sent), the mission is parked in
`WAITING_RECONCILIATION`, durably, and nothing more is dispatched. A person with an approver or admin credential reconciles it with evidence:

```
POST /missions/{id}/reconcile
{"node_id": "...", "outcome": "not_executed" | "executed", "evidence": {"kind": "provider_record", "reference": "..."},
 "reason": "...", "result": {...only when later steps read what this node produced...}}
```

`not_executed` releases the reservation and the same mission re-runs the node once; `executed` settles it and marks the node done from the evidence. A reservation that is
already settled (an operator that shares the ledger confirmed it ran) can only be reconciled as `executed`. Completed work is never
rerun; a requester credential can never reconcile; the actor is the credential; the evidence and reason are on the mission log. See `audit/autonomy-authority-audit.md` step 8.

### The reconciliation supervisor

A parked unknown outcome is probed on a durable schedule by `ReconciliationSupervisor`: only the read-only probe repeats (bounded, with backoff), the business action never does while the
outcome is unknown, and exhausting the budget escalates to a person instead of resending. Only positive execution evidence or an authoritative negative resolves it; a generic 404 or any
non-authoritative "not found" is not observed, not confirmed absent. Independent branches of the mission keep running; only the node and its dependents wait. How to write a probe and what
"authoritative" requires: `docs/RECONCILIATION_PROBES.md`. No provider adapters ship yet, so today every unknown outcome escalates to a person.

### Hard limits and reconciliation

The serial mission loop enforces `deadline`, `wall_clock_s` (active run time of one driver segment), `usd` and `tokens`: a reached ceiling stops the mission with a
`HardLimitReached` event and a reason. `mission/reconcile.py` settles or releases a dispatched or unknown reservation only when an independent probe proves the
outcome, otherwise it stays counted and is flagged for a person (`python -m agentic_os.mission.reconcile list|run|resolve`). No provider probes ship yet, so today
unknown outcomes need a person.

### Dispatch safety: what is and is not guaranteed

These hold for mission plan nodes (serial and concurrent waves) and fork branches, in a runtime with an authority guard (the production profile requires a durable
one). Tests: `tests/test_dispatch_safety.py`, `tests/test_compensation_dispatch.py`; the cases in `tests/dispatch_conformance.json` state them
independently of the implementation language.

* **A reservation behind every side effect.** Whatever cleared the step (the envelope, a standing grant, a person's approval, a mission rebuilt from the log), a
  reservation is held in the authority ledger before the request is sent, and current authority is checked at that moment. Without one the step is not sent
  (`no_reservation`). One exception, outside production only: a mission that has no envelope and runs under an explicit `AuthorityTestPolicy` has no reservation,
  because that policy keeps no counters.
* **An approval is not a budget.** It satisfies an `ESCALATE` of the matching grant for that one action (an amount or tier past it). It never satisfies a `DENY`, a
  mission-policy `DENY` that applies at dispatch, or a cumulative limit (`max_actions`, `usd`, `tokens`, `max_calls`, `max_total_amount`, rate). When a limit is
  full, nothing is sent, the approval is invalidated and the step asks again (`escalation_parks`), or the mission stops. Values an approval's `edit` changes are
  checked by the grant's selectors and limits together with the planned ones.
* **Recorded first, settled second.** The runtime settles a reservation only after the step's outcome is in the mission log.
* **No outcome, no resend.** A side-effecting step that the log shows as dispatched with no recorded outcome is not dispatched again by the runtime. A recorded
  success is settled from the log. A result held for verification waits for a person, and accepting it commits that result without a second call. A released
  reservation (the call is known not to have run) allows a new attempt. In every other case, whether the reservation is dispatched, unknown, settled or missing,
  the mission parks in `WAITING_RECONCILIATION`. A reservation released only by a ledger-level probe pass (`Reconciler.run_once`), with nothing recorded in the
  mission log, counts as "not yet confirmed": the step parks and a person reconciles it. A new plan revision (`re_evaluate`) is refused while a step or fork
  branch of the mission has no recorded outcome or is waiting for reconciliation (`ReplanRefused`), because a revision gives its steps new ids.
* **Undo.** An undo that was authorized and has no recorded result is recorded as uncertain (`outcome_unknown`) and is not sent again on its own: the
  next `run()` records it and ends the mission `COMPENSATION_FAILED`, where a person retries or acknowledges it. When the ledger shows it was never
  dispatched, or the operator reports `not_applied`, nothing was sent: its reservation is returned and the next saga may retry. A retry of an
  undo that failed without a clear answer, by a person or an approver or admin credential (never a requester), returns that attempt's
  reservation, but the sends actually made are counted apart (`g<i>:sends`), never refunded and held to the owner's call limit. A live send is
  never recovered by another process (a durable `send_claim` with a heartbeat on its reservation). The claim cannot see a frozen or suspended
  sender, a clock step or skew, or a sender whose pid it cannot observe (another host, boot or PID namespace): in those cases a person's retry can send
  the undo twice (see COMPENSATION.md, section 4). A stop that left an undo authorized or requested is resolved by the next run, retry or
  `compensate()`. A refusal is not an attempt.

What is **not** guaranteed:

* **Not exactly-once.** A step can park although nothing was sent (the process stopped between marking the reservation and sending). A person who reconciles
  `not_executed` causes a second request, and if the first one did reach the provider, it is a second effect. Operators and providers should honour the
  `Idempotency-Key`. An explicit retry of an uncertain undo uses the next attempt's key, which a provider deduplicating by key does not absorb.
* **A new plan revision is a new program.** Once nothing is unresolved, `re_evaluate` plans again and its steps run as new steps, including ones the earlier
  revision completed.
* **No guard, no ledger** (development and test profiles only). After a restart a step with no recorded success is dispatched again with the same idempotency key.
  A result held for verification is still not requested again. Covering the rest would need a reconciliation path that does not depend on a ledger.
* **Compensation reservations** apply where an envelope covers the mission; outside production, under the explicit test policy, there is
  none. A compensation read-back or precondition check is a read and takes none.
* **Agent gateway direct calls** keep completed results in memory: after a gateway restart, a repeat of a completed call is treated as a new call.
* The ledger and the mission log must be durable and shared by every runtime that drives a mission. Loss of power or of either store is outside these statements.

## Authority selectors and amounts

An authority envelope's grants name a capability and may restrict arguments. Both are `fnmatch` globs over opaque strings, and since
0.6.0-rc2 they follow this grammar. Nothing is decoded, normalised or canonicalised: a downstream handler that decodes percent-escapes or
resolves paths sees what the gate matched, so a capability that does either must apply its own check as well.

**A pattern** (a grant's capability or one resource selector) is rejected when the grant is built, or an envelope is loaded, if it:

* is empty, longer than 512 characters, or has leading or trailing whitespace;
* contains a control character (U+0000 to U+001F, U+007F to U+009F, U+2028, U+2029);
* contains `**` (write a single `*`; there is no recursive form) or a `..` path segment (segments are split on `/` and `\`);
* has a `[` with no closing `]`.

`*` matches any run of characters, `?` one character, `[abc]` and `[!abc]` a class; every other character matches itself. A resource
selector needs an argument name and at least one pattern; a missing argument never matches.

**A stored envelope written before this grammar** (0.4.x) does not stop the authority database from opening, as long as every stored
version still matches its recorded digest; a version that does not match is refused as tampered, whatever its selectors are. An envelope
whose current version has a refused selector grants nothing: every decision for it is `authority_malformed`, nothing can be delegated
from it, and no earlier version is used instead. It can be revoked, and issuing a new version replaces it. The versions concerned are
named in a warning when the database is first opened.

**A value** is matched against a pattern only when it is a string of at most 4,096 characters with no control character and no `..` path
segment, and, if it contains `,` or `;`, only against a pattern that itself contains that character. So `*@customer.com` admits
`ann@customer.com` but neither `x@evil.io,ann@customer.com` nor an address with a newline in it, and `/data/acme/*` admits
`/data/acme/q3/report.csv` but not `/data/acme/../other/f`. Each element of a list argument is checked on its own.

**A forward capability may not start with `compensate:`.** That prefix names the undo grants (`compensate:<capability>`), which are the only
grants considered for a compensation; a forward action using it is refused (`reserved_prefix`).

**An amount** (the argument named by a grant's `amount_param`, default `amount`) must be a finite number that is not negative; a boolean,
text that is not a number, `NaN`, an infinity or a negative number is refused (`amount_invalid`) on a grant that has `max_amount` or
`max_total_amount`. Before rc2 a negative amount passed the per-action limit and reduced the running total, so
`-1000, -1000, 900, 900, 900` all ran against a cumulative limit of 1,000. A grant with no amount limit does not look at the argument.
Settlement figures can only consume: a negative or non-finite actual is ignored and the reserved amount stays charged.

## Hosted default-profile posture

The Projects API and the control plane are demo surfaces unless the deployment says otherwise. With no gate configured and
`AGENTIC_OS_PROFILE` unset, every write route runs, and routes marked `human_only` (approve, promotion cycle, connect an app) accept anonymous
callers, because route authorization enforces only in the production profile. Nothing durable is written by the anonymous lanes, but a
deployment that forgets `AGENTIC_OS_PROFILE=production` is open. A hosted deployment must set the production profile (which also requires a
durable authority store, durable replay protection and an authenticated context on every write) and put the control plane behind its own front
end; the `/m/<module>/api/*` proxy forwards no caller credentials and is anonymous unless blocked at the edge or `DEMO_READ_ONLY=1`. The desktop
build does not have this posture: its sidecar refuses every request without a valid launch session.

## Signed approval tokens (HTTP operators)

**Problem.** The runtime marks a resumed, human-approved node with `_approval` so a gated handler executes
instead of re-staging. Over HTTP, `Operator.router()` `/invoke` must strip every client-supplied `_approval*`
key (forgery defence, #398), which also stripped the legitimate marker: missions went green with no side effect.

**Design.** `HTTPOperatorClient` removes the marker from `inputs`, mints an HMAC-signed token and sends it as the
top-level body field `approval_token`. `/invoke` strips all `_approval*` keys (case-insensitive, any leading
underscores, recursive through dicts/lists), then verifies the token and injects `inputs["_approval"]` only
from a valid one. Invalid, expired, replayed or mismatched tokens are ignored (handler stages; never a 500).
In-process (`LocalOperatorClient`) is unchanged: the marker travels in inputs, no token.

**Token.** `b64url(payload) . b64url(HMAC-SHA256(secret, payload))`; payload is canonical JSON binding operator,
capability, mission_id, node_id, `inputs_sha256`, the marker, `exp`, random `nonce`. The inputs hash excludes
`_approval*`, `_mission`, `_goal`, `_node` (top level), so an approval for INV-1 $10 cannot be reused for
INV-2 or $999. Comparison is constant-time.

**Config.** (Auto-generated and stored per platform: see [SECRETS.md](SECRETS.md).) `AGENTIC_OS_APPROVAL_SECRET` (read at call time) must be set to the same value on the runtime
**and** on every operator container. Unset/empty: minting returns None, verification always fails; approved
actions stay staged (fail closed) and the client logs one WARNING. TTL defaults to 300 s.

**Replay.** Each operator keeps a bounded in-memory `ReplayGuard` of used nonces (until expiry); a captured
token cannot be reused within its TTL. It is per-process: multi-replica operators need a shared store
(e.g. Redis `SET nonce NX EX`) behind `ReplayGuard.consume` (`Operator.replay_guard`). A full guard fails closed.

**Idempotency.** `Operator._seen` is keyed on (capability, canonical inputs, key); `_approval` is part of the
inputs, so an approved retry is not served a cached staged result. Identical retries still dedupe.

**Not covered.**
- Per-handler gating: apps must still stage unless `_approval` (no generic block of `approval_required`).
- `/agent/run` and other app endpoints that bypass `/invoke` (handled in apps).
- Unauthenticated read capabilities on `/invoke`/`/capabilities`; this adds no caller authentication (operator `/invoke` itself is bearer-authenticated, see README).
- Secret rotation, and a leaked secret (it can mint any approval); a token is not bound to a caller identity.

### Mission / node binding semantics (fail closed)

The signed payload carries `mission_id` and `node_id`. The verifier decides strictness from the **signed payload**,
never from what the caller sends:

- A dimension that is **non-null in the payload is bound**. The `/invoke` body must present a non-empty value
  equal to it (constant-time compare, normalised to `str`). A missing, `null`, empty or whitespace-only value is a
  mismatch, so the call stays staged (`pending_approval`). Omitting `mission_id`/`node_id` can no longer skip the check.
- A dimension that is **null in the payload is unbound** (the minter had no mission/node, e.g. a direct operator
  call outside a mission). Any presented value, or none, is accepted for that dimension. Blank ids are normalised to
  null at mint time. An unbound token is valid for any mission/node and is only as safe as its other bindings
  (operator, capability, input hash, 300s expiry, single use); a verifier cannot distinguish "omitted by a caller"
  from "legitimately unbound", which is exactly why binding is read from the signed payload.
- Only the `mission_id` / `node_id` fields of the JSON body are consulted. `inputs._mission`, `inputs._node` and
  HTTP headers are never trusted for binding.
- Backward compatible: tokens minted by 0.3.29 already carry these fields, so they verify unchanged until expiry.
  No new payload field is required. For approved nodes the runtime sets `_mission` and `_node`, and `HTTPOperatorClient` sends both as `mission_id` / `node_id` (`_node` is set only when an approval exists). Node inputs can never override the reserved runtime keys `_mission`, `_node`, `_goal` (ignored with a warning), and the client refuses to mint a token when an approval is present but `_mission` is missing or blank (the call stays staged), so the runtime cannot mint an unbound-mission token by accident. Non-string ids are coerced to `str`.
- Replay protection and idempotency are unchanged.

### Known limitation: per-process replay/idempotency state

`ReplayGuard` (single-use nonces) and the Operator idempotency cache are in-memory and **per process**. With more
than one replica a replayed token or retried idempotency key can land on another replica and be accepted or
re-executed. Run a **single replica** per operator (or sticky-route by operator) until a shared store implementing
`approval.SharedStore` is wired in; set `AGENTIC_OS_REPLICAS` so a warning is logged if that is violated.

### Saga compensation (rollback) and gated undo capabilities

An undo capability can itself be approval-gated (e.g. `unblock_ip`, `cancel_subscription`, `destroy_delta`).
`Executor.compensate` therefore invokes the undo with a runtime `_approval` marker (`{"approved": True,
"compensation": True}`) plus `_node`/`_mission`: an undo is part of the scope of the action it reverses, and
before handlers were gated these undos ran unconditionally. Over HTTP the client mints the signed token from
that marker like any other approval, so it needs the same `AGENTIC_OS_APPROVAL_SECRET`. Without the secret the
undo stages (fails closed) and the `NodeCompensationFailed` event carries the staged result.

Compensation reporting (formerly a known gap, now closed): `MissionRuntime._saga` records `NodeCompensated`
only when the undo actually succeeded. An undo that staged (`pending_approval` / `executed: False`), errored,
or raised is recorded as `NodeCompensationFailed` (with a `reason` and the raw result), the mission's
`outcome` carries `compensation_incomplete: true` plus `compensation_remaining` (the nodes whose side effects
remain), and `explain()` surfaces both. The saga stays best-effort and never raises past its caller.

#### Compensation authorization

> Policy, events, verification and `requires_approval`: see [COMPENSATION.md](COMPENSATION.md).

`Executor.compensate` is fail-closed. (For capabilities that declare `requires_approval`, the compensation needs its own human approval and a token bound to the undo capability: see COMPENSATION.md section 4.) The compensation marker `{"approved": True, "compensation": True}` is
minted only when ALL hold:

1. **The forward step demonstrably executed in THIS mission**: non-blank mission id, matching node id, executed
   capability and idempotency key; the logged `NodeSucceeded` result (or ledgered result) is not staged, not
   failure-shaped, and not `executed: False`. Evidence is the durable event log through the `evidence_probe`
   the runtime wires, so a restart (new executor, same log) still compensates. A staged preview that an
   approval marker let reach `NodeSucceeded` does not count.
2. **The undo is the registered one**: `node.undo` equals the capability registry's declared undo for the
   forward capability (`undo_registry`, wired by the runtime). A planner-attached undo is refused with
   `undo_not_registered`; with no registry wired no marker is ever minted.
3. Undo inputs (`result`) come from the logged/ledgered forward result, never from plan node fields.

Otherwise no operator call is made and `{"compensation_skipped": True, "undo_error": "<reason>"}` is returned
(`forward_not_executed` / `undo_not_registered`); the saga records `NodeCompensationFailed` and
`compensation_incomplete`. Under these conditions a forward step admitted by policy without a human gate
(charge -> approval-gated refund) is rolled back with the marker; a human `ApprovalGranted` is recorded
(`approved`) but is not required. `ApprovalInvalidated` does not block undoing a step that did execute; it never
authorises undoing one that did not. Double compensation is idempotent (also across restarts via
`NodeCompensated`). Client-supplied `_approval*` is never consulted.

Limits operators/humans must know:
- Multi-replica runtimes can call the undo twice, and so can an explicit retry of an undo whose result was never
  recorded: operators MUST honour the attempt-scoped `{idempotency_key}:undo:{attempt}` key. A saga does not on its
  own repeat an undo that was authorized and has no recorded result (see "Dispatch safety").
- A forward success that crashes before `NodeSucceeded` is persisted gets NO undo and NO marker (fail-closed);
  the effect is left behind and must be reconciled by an operator/human.
- The in-memory ledger is a best-effort fallback for executors without a probe, bounded (LRU 4096): after
  eviction (or a process restart) a completed step is NOT undone (fail-closed: `compensation_skipped` +
  `NodeCompensationFailed` / `compensation_incomplete`). The probe path uses the durable log and has no such limit.
- "Executed" is judged by the strict `verify.proves_execution`: empty `{}`, truthy `staged`, status in
  pending_approval / awaiting_approval / awaiting_connector / staged / held / pending / queued (exact matches; other `awaiting_*` strings are not rejected), `executed: False`, failure shapes, or any of
  these nested under `result` / `results` / `items` all mean NOT executed (the commit-path classifiers are unchanged).
- Production wiring: `MissionRuntime._executor_for` wires the probe and registry for every executor the runtime
  uses. A custom executor that bypasses it has no registry, so its undo runs WITHOUT the marker (a gated undo
  stages visibly).
- One executor serves one runtime; binding a second runtime's event log raises.

## Applications from outside: the registration boundary

Two kinds of code meet the runtime, and they are treated differently on purpose.

* **Trusted internal infrastructure**: the kernel, the apps this distribution ships, and any in-process caller (a `MissionRuntime` or an `Operator` object held in the same process). An in-process call carries
  the runtime's own markers (`_approval`, `policy_refs`); that is how the runtime delivers an approval to a handler, and it is why a runtime object must never be handed to code you do not trust.
* **Untrusted callers**: anything that arrives over HTTP (`/invoke`, `/missions`), through the agent gateway (an external agent), or as an application that comes from outside (a portable, installed or imported app).
  Over HTTP every client-supplied `_approval*` key is stripped and an approval is honoured only as a signed token bound to the operator, capability, mission, node and inputs, once; a mission never gets its
  `policy_refs` from the caller (a tenant caller's are intersected with `AGENTIC_OS_TENANT_LIMITS`; a delegated agent mission carries none).

This adds no authorization system. It decides where an application from outside is stopped **before** any of its capabilities can be planned or invoked: `AppRegistry.register_external(manifest, operator)`
refuses, with a blocking finding,

| finding | refused when |
|---|---|
| N2 | the operator can execute a capability the manifest does not declare (nothing unclassified is reachable), or the manifest declares one the operator lacks (also refused for bundled apps) |
| N4 | a side-effecting capability has no verifier |
| N12 | a side-effecting capability declares neither `approval_required` (a person decides) nor `required_authority` (a control point decides) |
| N13 | a side-effecting capability declares no `permissions`: the scoped registry offers a capability to a mission only when the mission holds every permission the capability lists, so one that lists none is offered to **every** mission, including one granted nothing |
| N14 | the operator's name differs from the manifest's, or the app takes the name of a bundled app (the gates, grants and approvals are keyed by name) |

For a bundled app N12, N13 and N14's operator-name check are reported as non-blocking findings (several shipped apps declare side-effecting drafting capabilities without an approval flag; that is a visible
decision, not a silent one). The kernel's `TOOL_ACTIONS` table classifies bundled tools only and is not extended for an external app: with the basic permissions plane on, an external app's tool is denied by the plane
(fail closed), and its authority comes from the capability's `permissions` and the mission's `policy_refs`. A capability declared `approval_policy=AUTO` in the agent gateway that is also side-effecting is a *proposal*
(it creates a request that a person approves in the governed-writes plane); it is not an executed effect.

**Not claimed:** a registry cannot stop the Python code of an application from calling its own functions; the boundary is that the runtime never routes an unclassified or unapproved call to them. The development profile
does not enforce authority (`AGENTIC_OS_PROFILE`); the production profile refuses a side effect with neither approval nor an execution authorization before the handler runs. Tests:
`tests/test_portable_app_authorization_boundary.py`.

## Permissions plane — access-control admin

Basic resource permissions and governed tool access, suitable for individual and trusted small-team deployments (not complete row/column enforcement across an estate; an application enforces grants by installing the authorizer over its tools, or with `AGENTIC_OS_PERMISSIONS=1`): grant a **subject** (app / role / user) read/write on a
**resource** (database / table / corpus / tool), sliced by **row scope** and **column mask**. It is a
kernel plane (a control-plane primitive alongside Approvals), not a business app, so it deploys with
the core stack — no business apps required.

- **UI:** `/permissions` on the control plane (linked from a *Permissions* tile on `/overview`).
- **Code:** `agentic_os/permissions.py` (grant store + plane + preview + enforcer), wired into
  `agentic_os/control_plane.py` (routes) and `agentic_os/views.py` (page).

### Model

| Piece | What it is |
|---|---|
| `Grant` | `<subject_kind:subject>` may `<actions>` on `<resource_kind:resource_name>`, with `row_scope` (`all`/`own`/`in`) + `masked_columns`. A grant on `crm` covers `crm.customers` (dotted prefix). |
| `GrantStore` | **Grants coexist**: each has an immutable random id (`g-` + 128 bits); `add` always appends (a role may hold several row predicates on one resource; the plane ORs them), removal and `update` are by id. Encrypted-at-rest JSONL CRUD (`grants.enc`), atomic writes, **fail-closed**. |
| `PermissionsPlane` | `authorize(identity, resource, action) → AccessDecision` (privileged bypass → resource grant → row scope → column mask); `slice()` applies it. |
| `make_authorizer(store)` | The **enforce** side: an application installs it over its own tools, and from then on the grants gate the tools it covers. Nothing installs it for you, and the AGPL plane provides basic resource permissions and governed tool access suitable for individual and trusted small-team deployments, not complete row/column enforcement across an estate. |

`authorize` combines matching grants additively. Each grant is a **complete predicate** (column,
operator and values together); a row is visible when at least one applicable grant authorises it, so
`owner = <current user> OR region IN ('eu')` is the OR of two whole predicates. An `all` grant means
every row. Values are never merged across columns (`region IN ('eu')` plus `team IN ('a')` is never
`region IN ('eu','a')`); `in` grants on the *same* column share one term, which is the same set. One
predicate keeps the legacy `{"column","op","value"|"values"}` shape; several come back as
`{"op": "or", "filters": [predicate, …]}`. A caller with no identity (`user` empty, blank or non-string)
gets nothing from an `own` grant.

**Columns are decided per row**, from the grants that authorise *that row*: a column is exposed on a row
iff some grant authorising that row exposes it, and masked on it iff every grant authorising that row masks
it. So a masking grant `region IN ('eu')` beside an unmasking grant `region IN ('us')` masks email on the eu
rows and exposes it on the us rows; a user grant that masks beside a broader role grant over the same rows
exposes it. The decision keeps each grant's complete predicate and masks in `decision.rules`
(`{"row_filter": predicate | None, "masked_columns": [...]}`, canonical order, so the result never depends on
the order of grants or roles); `decision.masked_columns` is the union (masked on at least one row), so a
consumer that ignores `rules` can only over-mask. `PermissionsPlane.slice` applies the rules row by row;
`PermissionsPlane.row_allowed` / `masked_for_row` answer for one row.

**The principal is validated as a whole** (`Identity.is_valid()` / `invalid_reason()`, computed once at the identity
boundary, naming the field and never its value). `app` and `user` must be strings (a **blank** one is merely absent, not
malformed); `roles` must be a list, tuple or set of non-blank strings: a bare string, bytes, `None`, any other
non-collection, or a collection with **any** malformed member (blank, non-string, an object that merely compares equal to a
role) is malformed. A principal with a malformed field is **invalid as a whole**: it grants nothing through *any* field (a
valid role beside a malformed user grants nothing either), gets **no `admin` bypass**, and nothing raises. The restrictive
fallback in this plane is a denial. Role matching is exact, never a substring. Behaviour change from earlier revisions, which
normalised field by field: an identity such as `user=42` with the role `clerk` is now denied.

### Encryption at rest + fail-closed

Grants are stored as `grants.enc`, encrypted with **AES-GCM** (AEAD = confidentiality **and**
tamper-evidence in one). Any hand-edit of the file fails authentication on read → the store goes
**sealed** → the plane honors **no grants and denies everything, including the admin bypass**.
`add`/`remove` refuse to overwrite a sealed file.

**There is no implicit plaintext and no implicit key.** Without the `cryptography` package, or when no
key is available (see the rule below; an invalid `PERMISSIONS_KEY`, a damaged key file), the store refuses to start with a `GrantStorageError` that says why, before it
touches any existing grants file. The **only** way to get plaintext is the explicit development-only
`PERMISSIONS_ALLOW_PLAINTEXT_DEV=1` (or `GrantStore(allow_plaintext_dev=True)`): it logs a loud
`DEVELOPMENT ONLY — NOT FOR PRODUCTION` warning at start-up and on every write, `GET
/api/permissions/status` reports `plaintext_dev: true`, it never downgrades an existing `grants.enc`,
and no compose file, Dockerfile or workflow in this repository sets either dev opt-in (a test guards that).

**The key rule** (a key is never generated implicitly): (a) `PERMISSIONS_KEY` (base64, 16/24/32 bytes) set and
valid → used; (b) an **already existing** valid key file — `PERMISSIONS_KEY_FILE`, else `<dir>/.permissions.key` →
kept in use (existing deployments keep working; logged); (c) neither → `GrantStorageError` with the fix.
Two explicit, development-only opt-ins exist and each warns loudly: `PERMISSIONS_ALLOW_GENERATED_KEY_DEV=1`
generates a 0600 key file, `PERMISSIONS_ALLOW_PLAINTEXT_DEV=1` runs unencrypted. `PERMISSIONS_REQUIRE_KEY=1` is
stricter than the rule: only `PERMISSIONS_KEY` is accepted, an on-box key file is refused too. The deliberate way to
create the persistent key for a single user is `agentic-os permissions init` (below).
Status (`GET /api/permissions/status`) reports `encrypted` / `key_source` (`env`|`keyfile`) /
`sealed` / `count` / `plaintext_dev` / `migrated_from_plaintext`; the UI shows a badge.

**Concurrency and files.** `add`, `remove` and `seed` hold one exclusive `flock` (`.grants.lock`) across
the **whole** read-modify-write and persist through a temp file in the same directory, `fsync`,
`os.replace` and a directory `fsync`, so concurrent writers (threads or processes) lose no update and a
reader never sees a torn file. The store needs an inter-process file lock (`flock` on POSIX, `LockFileEx` on Windows) and **raises at
start-up on a platform without one** rather than run unlocked. The directory is created 0700, files 0600 (on Windows: a protected DACL for
the user and the system; a key or profile file is accepted only under the user's profile and only when its DACL shows no access for anyone
else); a symbolic link in
place of a grants file, backup or temp path is refused.

#### Migrating an existing plaintext `grants.jsonl`

Earlier releases wrote `grants.jsonl` in plaintext when no key or `cryptography` was available. With a key
available, start-up migrates it automatically and safely: **back up the original** (0600) → encrypt into a
temp file in the same directory → verify by decrypting and comparing → atomically replace → verify the
file on disk → remove the plaintext original. The backup `grants.jsonl.migrated-<epoch>-<hex>` stays for
rollback (it is plaintext; delete it once confirmed). Any error leaves the existing data unchanged; if the
key is unavailable, start-up fails before any grants file is touched. Logs name paths and counts, never keys
or grant contents. `PERMISSIONS_MIGRATE_PLAINTEXT=0` makes start-up refuse instead. The full table of
situations, a before/after, and the rollback note are in [PERMISSIONS_MIGRATION.md](PERMISSIONS_MIGRATION.md).

**Honest ceiling (on-host model):** a root user who can read the running key (env/`/proc`) can still
forge grants — encryption stops *file* tampering, not a fully-compromised host. Keep `PERMISSIONS_KEY`
in Vault so the key isn't on the data volume. For a *root-can't-forge* posture, move to an asymmetric
verify-only design (server holds only the public key; signing happens off-box).

### API auth (write path)

`POST`/`PUT`/`DELETE /api/permissions/grants` are gated by **`PERMISSIONS_ADMIN_KEY`** (its own key, so it
is independent of the fleet-ops `AGENTIC_OS_API_KEY`, which does not fall back to it; at least 24 characters, a shorter key disables the API). Reads/preview are
open. The UI has an admin-key field (stored in `localStorage`, sent as `X-API-Key`; HTTP Basic with the
key as password is also accepted; compared with `hmac.compare_digest`). This is a **separate layer**
from at-rest encryption: it protects the network write path, not the file.

#### The showcase: a public demo API and an admin API (two separate interfaces)

The standalone showcase (`deploy/permissions-showcase-demo`, demo.redevops.io/permissions) has **two** interfaces, and the public one
never reaches the real store:

- **Public demo API** (no credential): `GET /api/demo/scenarios` (a fixed list) and `GET /api/demo/scenarios/{id}` (id matches
  `[a-z0-9][a-z0-9-]{0,39}`, must be in the allowlist: 400 for a malformed id, 404 for an unknown one). Each scenario is evaluated by a
  throw-away in-memory plane over a **synthetic** table (`agentic_os/permissions_demo.py`). A visitor picks a scenario and nothing else: never
  an identity, a role, a resource or an action. A result carries the canned explanation, the synthetic rows the scenario's principal may see
  (masked cells `null`) and counts; it never carries a real grant, a principal, a row predicate, a decision or reason, or store status.
  `GET /healthz` is liveness only (`{"ok": true}`). There is no cookie and no per-visitor state.
- **Admin API** (`/api/permissions/*`): see "Endpoints". Every route needs the admin credential; the page's admin panel is inert until a key is
  typed in and then sends it in a header.

(An earlier revision let anonymous visitors "simulate" writes in a per-session overlay and read grants, status, preview and authorize
without a key; that overlay and those open routes are gone.)

### Endpoints — the ADMIN API contract

Every route below needs the admin credential. **Fail closed, no public read:** nothing configured means the route is *disabled* (503), never
open; a missing, empty, malformed or wrong credential is 401; a credential in the query string is refused (400); the secret-derived
comparison is constant-time. There is no `public_read` setting anywhere.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/permissions` | — (static page) | the admin page: HTML only, it loads data through the API below with the key you type in |
| GET | `/api/permissions/status` | admin | encrypted / key_source / sealed / count / malformed / counter / rollback_detected |
| GET | `/api/permissions/grants` | admin | list the usable grants |
| POST | `/api/permissions/grants` | admin | **create** a grant (always a new one; returns its `id`) |
| PUT | `/api/permissions/grants/{id}` | admin | update the scope of one grant by id (id, subject, resource immutable) |
| DELETE | `/api/permissions/grants/{id}` | admin | remove one grant by id |
| POST | `/api/permissions/preview` | admin | permissionless vs permissioned over the sample resource |
| POST | `/api/permissions/authorize` | admin | dry-run a decision (diagnostics) |

**Credentials.** Control plane and showcase alike: `X-API-Key` or `Authorization: Bearer`, both compared in constant time with `PERMISSIONS_ADMIN_KEY` (at least
24 characters; the fleet key and the control token open nothing here). HTTP Basic and cookies are
not credentials for this API. **Errors:** 400 credential in the query string (also: not JSON / not an object); 401 invalid or missing credentials
(`WWW-Authenticate: Bearer`); 404 unknown grant id (PUT); 409 a malformed or conflicting grant (`GrantError`, a sealed store); 413 body over 64 KB;
503 admin API disabled (no key configured). A request that reaches the plane with a malformed principal or resource is a clean denial
(`allowed: false`), never a 500.

### Enforcing grants in a client app

The control plane is the **write** side; a client app is the **read/enforce** side. Both share the
grants file (`PERMISSIONS_DIR`, default `/data/agentic-os/permissions`), mounted into both containers.
The app installs the authorizer once:

```python
from context_runtime.tools import set_default_authorizer
from agentic_os.permissions import GrantStore, make_authorizer

store = GrantStore("/data/agentic-os/permissions")   # same dir as the control plane
set_default_authorizer(make_authorizer(
    store,
    app_resources={"support": ("table", "crm.customers")},   # app → its own resource
    tool_resources={"read_customers": ("table", "crm.customers")},  # optional per-tool overrides
    tool_actions={"read_customers": "read", "update_customer": "write"},  # REQUIRED for every checked tool
    public_tools=["ping"],                                  # tools that touch no controlled data
    scoped_tools=["read_customers"],                        # tools that apply row/column scope themselves
))
```

Four rules, each failing closed (details and examples in [PERMISSIONS_MIGRATION.md](PERMISSIONS_MIGRATION.md)):

1. **Mapping.** A tool that maps to no resource (not in `tool_resources`, and the calling app not in
   `app_resources`) is **denied for every principal, `admin` included**, unless it is in `public_tools`
   (which may not also be mapped or classified `write`/`delete`); a public tool is **still listed in
   `tool_actions`, as `read`** — an unlisted public tool is denied. A privileged role keeps its full access to
   a *mapped* resource.
2. **Action.** `tool_actions[name]` (`read`, `write` or `delete`) is the grant action the tool requires. It is
   **trusted registration metadata**: set by the registering code, never inferred from the tool's name,
   description or an MCP `readOnlyHint`. A tool with no entry is **denied**; a tool that registered `read`
   but whose spec declares `side_effecting` is ambiguous and **denied** (a spec can tighten, never
   downgrade). This is separate from approval: an approved action without the grant is still denied.
   `agentic_os.tool_actions.TOOL_ACTIONS` classifies every tool this repository registers.
3. **Scope.** The seam can only allow or deny, so a grant with a row filter or column mask is honoured only
   for a tool declared in `scoped_tools`, which applies the **whole** decision — the OR of whole predicates
   and the per-row column masks — with `authorizer.slice_for(principal, tool_name, records)` (reads) or
   `authorizer.permits_row(...)` (writes). A tool that can push only **one** predicate into its own query is
   declared in `single_predicate_tools` and is denied when the decision has several predicates or masks
   differently from row to row. Any other tool is **denied**, never run with a restriction dropped or
   approximated. The gate cannot verify a declared tool really applies the decision.
4. **Identity.** A principal with an empty or blank `user` gets nothing from an `own` grant.

```python
authz = make_authorizer(store, app_resources=..., tool_actions={"read_customers": "read"},
                        scoped_tools=["read_customers"])

def read_customers(args):                       # the tool's side of the contract
    rows = db.query(...)
    return ToolResult(data=authz.slice_for(current_principal(), "read_customers", rows))
```

A saved grant takes effect on the next request (the gate re-reads the store on every call). Data a
conversation or cache already holds is not recalled — that, and multi-tenant isolation, are not part of
this edition.

### Deploy & secrets

The plane reads two keys from the environment — `PERMISSIONS_KEY` (encryption) and
`PERMISSIONS_ADMIN_KEY` (write authorization). Source them however your deployment manages secrets
(a secrets manager, a `.env`, CI variables). Flow:

```
secret source → PERMISSIONS_KEY / PERMISSIONS_ADMIN_KEY in the control-plane environment
  → GrantStore encrypts grants.enc with the key; the write API is gated by the admin key
```

The grants file persists on the control-plane data volume.

#### Key rotation

- **Admin key** — safe, no data impact: set a new `PERMISSIONS_ADMIN_KEY` and restart the
  control-plane.
- **Encryption key (`PERMISSIONS_KEY`)** — CAUTION: the existing `grants.enc` is encrypted with the
  old key, so rotating the key alone makes it undecryptable → sealed (all access denied,
  fail-closed). Rotate by resetting the store (delete `grants.enc` and re-seed grants) after setting
  the new key. A rekey-in-place step (decrypt-with-old → re-encrypt-with-new, preserving grants) is
  not yet implemented.

## Gate notifications

Pushes a parked human-approval gate to people through the existing `channels.py` channels, durably and
without pretending to be exactly-once. Implemented in `agentic_os/mission/gate_notify.py`. No new dependency
or service (stdlib SQLite for the outbox).

Scope: wired today only into the demo `unified_server.py`. The production mission API is NOT covered yet;
its host calls `gate_notify.install_from_env(runtime)` (idempotent per runtime) once, e.g. from the default-deny
API work (PR #444). This PR does not edit `api.py`, `service.py`, `api_gate.py` or `control_auth.py`.

### Enabling (default OFF)
Nothing is installed unless `AGENTIC_OS_GATE_NOTIFY=1` **and** a recipient on a configured channel exists.
- `AGENTIC_OS_GATE_NOTIFY_RECIPIENTS="alice:slack:C123,bob:telegram:555"` (`id:channel[:address]`)
- `AGENTIC_OS_GATE_NOTIFY_ESCALATE_TO="boss:slack:C999"`
- `AGENTIC_OS_GATE_NOTIFY_LINK_BASE=https://console/needs-you`
- or `AGENTIC_OS_GATE_NOTIFY_CONFIG=/path.json` with `recipients`, `escalation`, `link_base`, `outbox` (sqlite path),
  `reminder_after` (900s), `escalate_after` (1800s), `expire_after` (86400s), `backoff_base`/`backoff_cap`,
  `max_attempts` (8), `rate_max`/`rate_per` (5 per 60s per recipient).
- `AGENTIC_OS_GATE_NOTIFY_DB` = durable outbox file (default `$AGENTIC_OS_STATE_DIR` or `~/.agentic-os`, `gate_notify.db`). A `:memory:` outbox is refused with a warning, so reminders, expiry state and callback replay protection survive restarts.
- Channel credentials stay in the existing `AGENTIC_OS_*` channel env vars.

### Flow
`on_gate_reached` (LifecycleContributor) enqueues one outbox row per recipient. It ignores `GateReached`
fired for policy-denied blocks (no human can act). `tick(now)` (and the optional daemon thread, `start()`)
sends due rows, retries with exponential backoff to a cap, enqueues ONE reminder (skipped if any notice was
acknowledged), ONE escalation to the secondary recipients, and after the TTL appends a durable
`GateExpired` event plus an "expired" notice.

### Guarantees, stated honestly
- Transport is **at-least-once**; processing is **idempotent**. Key = sha256(mission, node, gate_version,
  recipient, channel, kind); `gate_version` = seq of the `NodeParked` event. Duplicate hook calls, ticks and
  restarts never create a second outbox row, and a row with a recorded receipt is never re-sent.
- **Duplicate external messages are still possible**: if a provider delivers but the ack is lost (timeout),
  the retry sends again. The harness measures this (see below). We do not promise zero duplicates.
- Concurrency: `tick()` is serialized per process and each due row is claimed with an atomic compare-and-swap in SQLite, so threads, daemon+manual ticks and multiple processes/workers on one file send a row once (tested with threads and 4 processes). Duplicates arise only from lost acks and the crash window below.
- A crash between a successful send and the receipt write leaves the row retryable (same duplicate risk).
- Retry classification: timeouts/network, 408/425/429, 5xx and Slack `ratelimited` are retried; other 4xx and
  provider rejections are permanent (`failed`). Errors are redacted; tokens are never logged or stored.

### Approval is never granted by a notice
Notices contain capability, mission id and a link to the authenticated console. They never contain the
signed approval token or any secret, and text says replying does not approve. Nothing parses chat replies.
Approval happens only through the existing authenticated control path (`control_auth`, `runtime.approve`).

### Expiry
`GateExpired {node_id, gate_version, expired_at, auto_decision: null}` is appended to the mission log. It is
not a decision: the mission stays `waiting_human`, `NodeParked` remains open, and `approve` still works.
`MissionRepository.pending_human` adds `expired: true` (a read-only fold); other folds ignore the event.

### Receipts and Needs You
`GET /api/needs-you` items gain `expired` and `notices[]` (kind, recipient, channel, state
`pending|retrying|delivered|failed|cancelled|acknowledged`, attempts, provider_msg_id). No addresses or text.

### Inbound callbacks (acknowledge only)
Every notice carries an opaque, random per-notice ack reference (`ack=<ref>` in the link, or `ack=<ref>` in the
text when no link base is set). It is not an approval token, is not derived from one, and is never shown in
`/api/needs-you`. A relay (e.g. a chat-platform bot you operate) reads `ref` from the delivered message and POSTs
`{"action":"ack","ref":"<ref>"}` to `POST /api/gate-notify/callback` with `Content-Type: application/json`,
`X-AOS-Timestamp` (plain decimal epoch seconds) and `X-AOS-Signature` = hex HMAC-SHA256 of `v0:<ts>:<raw body>`
using `AGENTIC_OS_GATE_NOTIFY_CALLBACK_SECRET` (503 until set). 5-minute window, bodies over 16 KB refused,
signatures single-use and persisted (consumed only after full validation). Any other action (approve/reject)
is refused. This route is deliberately public-by-signature (no bearer) and can only ever record `ack`.
It is a relay-signed scheme, not a native Slack/Teams verifier.

### Channel fixes
Twilio now form-encodes; 10 s timeouts; `send()` returns a `SendResult` (ok/status/message_id/permanent);
the legacy approval text no longer promises "reply: approve <id>".

### Other notes
The DB directory is created 0700 and the DB (and -wal/-shm) 0600; a pre-existing broader directory triggers a warning. If the outbox cannot be opened (read-only dir, unsupported WAL filesystem) `install_from_env` warns and installs nothing; missions are unaffected.
Growth: the DB grows with long-open gates (rows are kept until resolved). `prune()` runs at the end of every `tick()` (the background thread, every 5 s by default) and removes resolved gates older than `retention` plus stale rate-limit samples; it can also be called directly.

`time_to_decision()` is computed from the NodeParked and NodeResumed/NodeSkipped event timestamps (no tick
needed; superseded and open gates excluded). Resolved gates and their rows are pruned after `retention` (7 days);
unresolved rows are kept. Ids/capability in notice text are sanitized (no `@`, `<>`, markup) and URL-encoded in links.

### Metrics harness (`tests/test_gate_notify.py::test_harness_er07_targets`)
Fake transport + fake clock. Healthy transport: 20/20 gates delivered within 60 s. Duplicate hook calls x3 plus
repeated ticks: exactly 1 outbox row. External sends under 0/1/2 injected lost-acks: 1/2/3 (duplicates track
ambiguous acks). Forged/unsigned/stale/replayed callbacks accepted: 0. Old pending gate: exactly one reminder,
one escalation, one `GateExpired`, zero approval events. `time_to_decision()` reports per-gate seconds.

## Child agents

A delegated worker is an identity with its own envelope, allowance and credential (`agentic_os/mission/children.py`), never a borrowed copy of its parent's.

```python
spawner = ChildSpawner(guard, ChildRegistry(db), secret)           # production: a durable guard, a real secret
child = spawner.spawn("root-key", "acme", role="researcher", goal="gather", grants=(Grant("crm.read"),),
                      budget=AutonomyBudget(usd=2, tokens=200, max_actions=5, wall_clock_s=600), client="orchestrator-app")
gateway = AgentGateway(..., authority=guard, child_credentials=spawner.verifier())
gateway.invoke(GatewayRequest(principal, "crm.read", {...}, credential=child.credential))
spawner.close(child.child_id)          # or revoke(child_id, actor=..., reason=...), close_tree(parent_key)
```

* A child is never wider than its parent (grants, limits, lifetime, depth). Its usd/tokens/actions are reserved from the parent's counters; the unused part returns on close.
* `max_children` (total), `max_parallel` (active at once) and the registry's tree ceiling bound the fan-out; `max_depth` bounds the depth. A refusal leaves nothing behind.
* Every decision walks the chain: revoke, expire or narrow any ancestor and every descendant stops at once. A child with no stored parent is denied.
* The credential is ONE token for the whole mission, never rotated or re-issued mid-mission. It is bound to the child, its tenant, its lineage and (optionally) one client, and it expires only with the child's envelope (the hard cap). Its short life is a **liveness lease**: it verifies only while the owner keeps beating (`with spawner.keepalive(child_id): ...`, or `spawner.heartbeat(child_id)`), and the lease is extended by the owner, never by the token being used, so a stolen token cannot keep itself alive. When the work ends or its driver dies the token stops verifying within one `lease_ttl_s` (default 60 s). A lapse is not a revocation: the same token works again once the driver beats again; close, revoke, an altered envelope, a revoked or narrowed ancestor and envelope expiry are final (a heartbeat is refused). `reap_lapsed(grace_s)` closes children whose driver is gone and returns their unused allowance. `renew_credential` remains for a deliberate rotation (suspected leak), not for keeping a mission alive. The gateway answers every invalid credential identically.

## Deal closing: action classes and explicit grants

The deal-closing plane (`agentic_os/deal_closing/`) turns a Close Plan into a spec (`to_mission_spec`) and the
spec into missions (`submit_spec`, `handoff`). It holds no implicit authority. Before this change a handoff
without grants became `policy_refs=["*"]`. Now `grants` is a required argument, and the only grants are the five
class tokens below. These are refused:

- `None`, a bare string and a mapping;
- any other permission string;
- any entry that is not exactly a class token after NFKC normalisation and case folding (refused, not repaired);
- glob characters (`*`, `?`, `[`) and lookalike asterisks;
- a bare `deal_closing`.

Every action belongs to exactly one class (`agentic_os/deal_closing/authority.py`). An intervention kind with no
class is refused, never treated as research. `no_action` has no class and never crosses.

| Class | Kinds | Grant and capability permission | Approval constraint | Unattended |
|---|---|---|---|---|
| research | verify_claim, resolve_conflict | `deal_closing:research` | none of its own (the autonomy level's applies) | allowed |
| drafting | escalate | `deal_closing:drafting` | none of its own (the autonomy level's applies) | allowed |
| external_communication | identify_stakeholder, map_decision_process, qualify_discovery, clarify_criteria, prepare_mutual_plan, engage_economic_buyer, strengthen_champion, competitive_differentiation, request_technical_validation, request_security_review, confirm_budget | `deal_closing:external_communication` | `approval:side_effecting` | never |
| negotiation | engage_procurement, follow_up_quote, advance_legal_review | `deal_closing:negotiation` | `approval:side_effecting` | never |
| binding_commitment | agree_pricing, send_quote, send_contract, advance_signature | `deal_closing:binding_commitment` | `approval:all` | never |

**Threat model.** Grants are asserted by the caller: this plane has no principal ceiling, so nothing here stops
a caller that can build a spec from building one with every class grant. The rules below constrain a caller
that is handed a spec (an agent given a retry, a delegation or a decomposition) and keep honest use of the
helpers safe. What bounds side effects for any caller is the runtime: class permission scoping,
`allowed_capabilities` and the approval floors (`approval:all` on anything with a binding commitment).

What the spec layer checks (`validate_spec`, run again on every derived spec and at submission):

- every step's class grant is held, and one missing grant refuses the whole handoff;
- the approval constraints meet every step's class floor and the autonomy level's floor;
- `policy_refs` are exactly the permissions of the step classes (`CLASS_PERMISSIONS`), never caller text;
- budgets are finite and above zero (the runtime reads a zero budget as no cap);
- `depends_on` lists earlier steps only, so the order of the steps is acyclic, and no two steps share a kind
  and target (a step's identity);
- an original spec's `root` is the digest of its deal and steps (kind, target, class, order). Budget, goal text
  and grants are not part of it, so the same steps for the same deal are the same spec;
- a derived spec (one with a lineage) carries its original in `origin`, whose digest must be the root. It keeps
  the original's deal, goal and autonomy, and holds at most its grants and budget, at least its approval
  constraints, no target the original does not have, and no step weaker than the original's step (a sub-step:
  than the original steps of its target). Every prerequisite the original gives a step is still ordered before
  it, as the same step or as every step that now covers that prerequisite's target. A hand-made "retry" that
  drops an order, forges a root or raises the budget is refused;
- retries (`retry_spec`), delegation (`delegate_spec`, to a well-formed agent name other than the current
  delegate) and decomposition (`decompose_step`) build such derived specs;
- a decomposed sub-step works on the decomposed step's target and takes at least its class; the sub-steps
  replace that step, run one after another, and the steps that depended on it depend on the last sub-step.

What is enforced at execution, for each mission `submit_spec` and `advance_spec` create:

- **One capability per mission.** `submit_spec(spec, runtime, bind=...)` maps each step kind to a capability and
  creates the mission with `selected_capability`, `bind_selected` and `allowed_capabilities` = that capability
  and the compensating capability it declares (`declared_undo`: a `compensation` spec first, then `undo`), plus
  each read-back its compensation declares (`verify`, `preconditions`) that declares no effect and whose
  permissions the step's class grant covers. A read-back that fails this is left out: the runtime refuses it,
  records the refusal and leaves the undo to a person (a `verify` is never read as verified; an unevaluable
  `preconditions` leaves the effect in place). For an external-communication, negotiation or binding step, a
  read-back declares the step's class permission (`deal_closing:<class>`) and runs under the grant the step
  already holds; nothing is added to `policy_refs`. Being allowed is not being run: the runtime's read-back gate
  still refuses a read-back the forward gate would put before a person (`probe_requires_approval`), so under
  `approval:all`, which every binding commitment carries, the undo is always verified by a person. The runtime checks every dispatch of the mission against `allowed_capabilities`, fork branches
  included, so a fork on a research mission bound to `desk.verify_claim` cannot name any other capability, even
  one that declares `deal_closing:research` or no permission at all. A runtime whose `create_mission` has no
  `allowed_capabilities` parameter gets nothing submitted. Because a signature can lie (a wrapper), the list the
  runtime recorded on the mission is checked after creation: a mission with a different list, or none, is
  cancelled and the submission refused.
- **Scoping by class permission.** The mission's `policy_refs` are the step class's permission only. The
  runtime's stage-1 scoping refuses any capability that needs another permission, so a research mission cannot
  plan `billing.create_subscription`, even when it is asked for by name.
- **Approval.** The mission carries the spec's approval constraints, which are at least the strongest class floor
  in the spec. A spec with a binding commitment gives every one of its missions `approval:all`, so nothing in it
  runs unattended.
- **Order.** A step's mission is created only when a run of every step it depends on has SUCCEEDED;
  `submit_spec` creates the steps that are ready and `advance_spec` creates the others as their dependencies
  succeed. Waiting for a human, failing or being cancelled is not success, so `send_contract` has no mission
  until `advance_legal_review` has succeeded. The mission's inputs and its goal, which the approver sees, name
  each step it depends on and that step's status. A spec changed after submission cannot be advanced.

  **A dependency undone after its dependant was created is caught only by `advance_spec`.** If the legal review
  is compensated (which ends CANCELLED) after the contract mission was created, the next `advance_spec` cancels
  the contract mission if it has not started. Nothing does this on its own: a caller who runs or approves the
  contract mission without calling `advance_spec` first can still send the contract. Call `advance_spec` before
  running or approving any dependant.
- **Submissions and budget.** The submission record is the runtime's own mission log, signed by this plane.
  Each mission's goal ends with a tag (spec root, spec digest, step identity, the digest of the original spec,
  the root's budget cap) and an HMAC-SHA256 over the tag and what `MissionCreated` records for the mission
  (tenant, bound capability, `allowed_capabilities`, `policy_refs`, constraints, budget). The MAC key is derived
  (domain-separated) from the deployment's approval secret, `AGENTIC_OS_APPROVAL_SECRET`, resolved like every
  approval check (`secrets.bootstrap.managed_secret`: the stored value, else the environment; see
  docs/SECRETS.md). No entry point takes a secret as an argument. Without a secret nothing is submitted. The tag
  names the key it was signed with (`kid`, an 8-hex id derived from the key that does not reveal it). A record
  verifies with the current key or, during a rotation, with the key of the previous secret,
  `AGENTIC_OS_DEAL_CLOSING_PREVIOUS_SECRET` (see docs/SECRETS.md, **Rotate**); new records are always signed with
  the current key. Every submission reads the record back from `runtime.store`/`runtime.repo`
  (`ledger_for(runtime, tenant=..., principal=...)` shows it), and a runtime whose log cannot be read, or whose log
  does not hold the signed record after creation, gets nothing submitted.

  **The tenant and the principal.** A `principal` must be an `AuthenticatedPrincipal` that the runtime's own
  principal verifier (`runtime.principal_verifier()`, by default this process's authentication layer) accepts;
  a hand-built `Principal`, any other object, or a principal another issuer signed is refused, and so is a
  runtime without a verifier. With a verified principal the record is the principal's tenant's: an explicit
  `tenant` that disagrees is refused. Only a verified principal for every tenant (`*`, the admin credential)
  acts for the `tenant` it names. **Without a principal only the single tenant `""` is accepted**; any other
  `tenant=` is refused. The principal's id is recorded on every mission the plane creates (`MissionCreated`)
  and covered by the MAC.

  A mission counts as a run of a step only if it is the submitting tenant's, its MAC verifies, it is bound
  (`bind_selected`) to a capability listed in its `allowed_capabilities`, its `policy_refs` are exactly one
  class permission, its constraints meet that class's floor, and its budget and the cap are finite and above
  zero. A second mission carrying the same (spec, step) is a copy and is ignored.

  A mission of the same tenant with the `deal_closing` template, bound (`bind_selected`) and carrying a run tag
  that parses, that does not verify as a run, is **unknown**: a run signed with a key this process does not hold
  (the secret was rotated without `AGENTIC_OS_DEAL_CLOSING_PREVIOUS_SECRET`, or two processes use different
  secrets), or a forgery. An unknown mission is not a run and does not count as done, but it fails closed: no
  mission is submitted or advanced for its step, nor for any spec under the root its tag names (the budget of
  that root). The error names each mission with what its tag claims (root, step, origin digest, cap) and its
  state, so the operator sees what they would adopt. Only an operator releases it, with
  `resolve_unknown_mission(runtime, mission_id, operator=<principal>, reason=..., resolution=...)`. The operator
  is a verified principal (as above) with the `admin` or `approver` role and not `requester`; its tenant is the
  tenant whose record is resolved (an all-tenant admin names it with `tenant=`).

  - `"adopt"`: the operator confirms the plane made it (for example, the old secret is gone). It then counts as
    a run of the step its tag names, with its state and its budget share. **It never sets or raises its root's
    original or cap**: it takes the original, the cap and the registrant of its root's first verified record (a
    registration or a verified run), and adopting is refused when the root has none. After a rotation without
    the previous secret the root's registration no longer verifies either, so the owner registers the original
    again first (`register_original` is accepted while unknown missions exist). Only a mission with the shape of
    a run (bound capability in `allowed_capabilities`, one class permission, the class floor, a finite budget and
    a finite cap) can be adopted; the record reader applies the same rule to every adopt event it reads.
  - `"disregard"`: the operator confirms it is not a run; it is ignored from then on. Only for a mission that has
    ended (succeeded, failed or cancelled); cancel one in flight first.

  The resolution is a `DealClosingRecordResolved` event on the mission's stream. It records the operator's
  principal id and its `record()` (id, kind, roles, tenant, method, issuer; never the proof), the reason
  (required, at most 1000 characters) and the resolution, and is signed with the current key over the mission
  id, a digest of its goal, the tenant, the operator's id, the reason and the resolution. An event that does not
  verify is ignored, and an event copied to another mission (even one with the same goal) does not verify there,
  so a caller who can append events but does not hold the secret cannot release a mission. `submit_spec`,
  `advance_spec` and `handoff` have no argument that resolves anything.

  Anything else (another tenant's mission, an unbound mission, a mission without a run tag) is not a run: it does
  not mark a step done or in flight, blocks nothing and does not count against a budget. From the runs, across
  runtime objects over the same store and across restarts:
  - the same spec submitted twice is refused, and so is an original whose steps were already submitted for
    the deal (use `retry_spec`);
  - the first record under a root fixes the original spec (deal, steps, goal, autonomy, constraints, budget,
    grants) and the budget cap; every later spec under the root must carry exactly that original. The owner makes
    that first record: by submitting the original (`submit_spec`), or by registering it without any work
    (`register_original(spec, runtime, principal=...)`, which requires a verified principal and records its id).
    A derived spec (a retry, delegation or decomposition) submitted under a root that has no record yet is
    refused. **Delegation is part of the owner's hand-off**: `delegate_spec(spec, to_agent=..., runtime=...,
    principal=<owner>)` registers the original under the owner's verified principal before it returns the
    delegated spec, so the delegate never holds a spec whose original is not yet recorded. A delegated spec is
    accepted only (1) when submitted by the verified principal whose id is the delegate it names (`to_agent` is
    that principal id), and (2) when its root's first record was made by a verified principal that is none of
    the delegates its lineage names. A delegate that registers an original of its own making and then submits a
    spec delegated to itself from it is refused, and so is one that submits a spec delegated to someone else. An
    original submitted without a principal names no owner, so nothing delegated from it is accepted (the owner's
    own retries are). A registration is a mission that carries only the signed record and the registrant's id
    (template `deal_closing`, no capability, no `policy_refs`, `approval:all`), cancelled as soon as it is
    created and read back from the log (a runtime that does not record it, or records another registrant or
    tenant, gets the registration refused); it spends nothing. Registering the same original again does nothing,
    and registering a different original for steps that already have a record is refused;
  - a step (deal, kind, target) with any run that succeeded, is in flight or ended COMPENSATION_FAILED is never
    given another mission; a retry (or another derived spec) re-creates only the steps whose runs all failed or
    were cancelled;
  - the budget given to the runs of a root never exceeds the cap: each submission divides what is left, or
    `allot_usd` if that is less, among the steps it still has to create, floored to a millionth. A failed run's
    share counts as spent.

  **The threat-model boundary: what holds against which caller.**

  (a) **HTTP and API callers** (anyone who can create missions or append events through the mission API, in any
  tenant, without the approval secret and without calling this plane in process):
  - they cannot make a step look done or in flight, set or change a root's original, cap or budget, or count a
    mission as a run: nothing they create verifies;
  - they cannot release an unknown mission, and a resolution event they append or copy does not verify;
  - another tenant's missions never touch a tenant's record;
  - they cannot block a step either: the HTTP create route cannot set `bind_selected`, so nothing they create is
    an unknown mission. Unknown missions come from a rotation without the previous secret, two processes with
    different secrets, or code in (c); an unknown mission blocks its step and root until an operator resolves
    it, which is deliberate (ignoring it would let a lost key re-run a step).

  (b) **In-process callers holding a verified principal** (code that calls `submit_spec`, `advance_spec`,
  `handoff`, `register_original`, `delegate_spec` or `resolve_unknown_mission` with an `AuthenticatedPrincipal`
  the runtime verifies, and that does not hold the secret or call `create_mission` itself):
  - everything in (a);
  - they act only for their own tenant (an all-tenant admin for the tenant it names), and without a principal
    only for the single tenant `""`; there is no secret argument, so they cannot opt out of the record;
  - a derived spec cannot widen grants, budget or class, drop an approval constraint, or depart from its root's
    recorded original; a spec delegated to them is accepted only from their own principal, and only when the
    root's original was recorded by a principal other than them;
  - under a root whose original is recorded under a principal, a spec that is not delegated (the original, a
    retry or a decomposition of it) is accepted only from that principal. A delegate handed a narrowed spec
    cannot retry the original to get its full budget or a weaker approval, and neither can another principal of
    the tenant;
  - only an `admin` or `approver` resolves an unknown mission, the resolution records its id and reason, and an
    adopted mission never sets or raises a root's original or cap.

  What does not hold against (b): **an original's grants, approval and budget are asserted by whoever records it
  first.** Any verified principal of the tenant can register or submit an original for a deal's steps that have
  no record yet, and is then the owner of that root (the record keeps its id, and only it submits specs under the
  root that are not delegated). It can therefore pre-empt the real owner, who then gets "different original"
  naming the principal that recorded it; the owner's hand-off (`delegate_spec(..., runtime=, principal=)`)
  registers before any delegate holds the spec, which is what keeps a delegate from doing this to a spec it was
  handed. The library cannot tell an owner from another principal of the same tenant; grants remain
  caller-asserted (see the threat model above). A root whose original was submitted without a principal names
  no registrant: any caller of the single tenant `""` can retry it, and nothing is delegated from it. A
  principal id that contains `:` (such as `approver:t1`) is not a valid delegate name, so such a principal
  cannot be a delegate.

  (c) **In-process code that holds the approval secret, that can call `runtime.create_mission` (or replace this
  module's functions) directly, or that can use the process's principal issuer** (`default_issuer().issue`,
  `principal_of_signed_in`, `principal_of_caller`, or the runtime's `principal_verifier()` issuer). (b) assumes
  its callers cannot mint principals; code that can mint one is every principal. The plane guarantees nothing
  about such code: it can create missions with no record, sign records, mint any principal, and read or change
  what this plane reads. The only guarantees are the kernel's, for each
  mission it creates: the grants (`policy_refs`) are checked at every dispatch, the approval floors in its
  constraints apply, and `allowed_capabilities` restricts every dispatch, fork branches included. Findings that
  need (c) are documented limits.

Checked before anything is created, against `runtime.registry` (a runtime whose registry cannot be inspected is
refused). These checks are defence in depth; what restricts execution is `allowed_capabilities`:

- the bound capability declares exactly its step's class permission;
- its compensating capability (`declared_undo`) does too;
- among the registered capabilities there is no side-effecting capability without a permission, no
  external-communication, negotiation or binding capability that is not side-effecting, no research capability
  that is side-effecting, and no binding capability that is not `approval_required`. The one read-only
  capability that may declare a side-effecting class permission is a compensation read-back: named as `verify`
  or `preconditions` by the compensation of a side-effecting capability of the same class within the step's
  grant, declaring no effect (no side effect, undo, compensation, `irreversible`, `mission_owned_temporary` or
  writing concurrency mode), and neither the bound capability nor any capability's undo. A mission is allowed
  only its own bound capability's read-backs; another capability's read-back in the registry is accepted as a
  declaration but cannot run in it.

A capability performs a deal-closing action only if it declares its class permission. Generic permissions
(`crm:read`, `billing:write`) are never granted to a deal-closing mission.

Bounded automation (`AutomationGovernor.authorize(..., grants=...)`) needs the action's class grant and never
runs a class that is not unattended, whatever its allow-list says. Its default allow-list is `verify_claim`
and `escalate`. `identify_stakeholder` and `map_decision_process` carry the consequential risk tier, like the
other external-communication kinds that reach the buyer.

Limits:
- The record is read under a lock in one process. Two processes submitting the same spec to one store at the
  same moment can both pass the check; the runtime does not serialise them.
- The record is as durable as the store: an in-memory `EventStore` keeps it only for the process's life.
- The record is only as good as the approval secret. After a rotation, earlier deal-closing missions verify
  only while the previous secret is configured as `AGENTIC_OS_DEAL_CLOSING_PREVIOUS_SECRET`; without it they are
  unknown and block their steps and roots until an operator adopts or disregards each (nothing is re-run). Keep
  the previous secret configured until every mission signed with it has been resolved or is no longer needed,
  and never configure it when the old secret leaked (docs/SECRETS.md).
- Ordering is applied when missions are created and re-checked by `advance_spec` (see **Order** above): a
  dependant run or approved without `advance_spec` is not stopped.
- Each submission lists the store's mission ids and folds the state of the deal-closing missions of the tenant
  (the `MissionCreated` payloads are cached per store), under one process-wide lock. The cost grows with the
  number of missions in the store.
- A step that succeeded is never re-run by this plane, under any spec; repeating the action needs a new target.
- The approval packet does not include mission inputs, so the dependency status reaches the approver through
  the mission goal.

Tests: `tests/test_deal_closing_authority.py`, `tests/test_deal_closing_runtime_authority.py`,
`tests/test_deal_closing_undo_read_backs.py` (real `MissionRuntime`).

## Context integrity and the sentinel feed

**Compaction that cannot lose the owner's scope or promote untrusted text** (`agentic_os/mission/context_integrity.py`):

```python
pin = ScopePin.from_envelope(envelope)                 # goal, acceptance, constraints, forbidden, capabilities + digest
msgs = [pin.message(), *conversation]                  # tag your own instructions "system", tool/web/email results "external"
res = compact_with_integrity(msgs, CompactionPolicy(enabled=True), summarize, pin, on_event=feed.context_sink)
res.messages                                            # pin first and byte-identical; history unchanged if the summarizer failed
```

* The pin is never summarized and never shown to the summarizer; a missing, edited or planted copy is repaired and reported (`SCOPE_REINJECTED`, `SCOPE_TAMPERED`).
* Only `owner` and `system` content is trusted. `agent`, `derived`, `external`, an unlabelled message and a label the module does not know are all untrusted, and an untrusted message found in the system role is moved to `user`. Label your own system prompt with `tag(msg, "system", ...)`, or it is moved too.
* A summary or memory note is never given the system role. It takes the lowest trust of what went into it: `derived` when that was only `owner`, `system` or `derived`, otherwise `derived_untrusted`, which is also fenced. Labels are assigned by the caller; the module cannot check them.
* A summarizer that fails, returns nothing or returns something not smaller leaves the history as it was. Each compaction records what was dropped (trust, source, digest; not the content).
* This is not prompt-injection detection: it stops injected text from speaking with the owner's or the system's authority and from displacing the scope.

**One feed for a security monitor** (`agentic_os/mission/sentinel.py`): hand the feed's sinks to the components (`GoalLoop(on_event=feed.loop_sink)`, `ChildSpawner(on_event=feed.child_sink)`, `ReconciliationSupervisor(on_event=feed.reconcile_sink)`, `compact_with_integrity(on_event=feed.context_sink)`), feed it the egress proxy's decision-log lines (`feed.egress(line)`) and assurance findings (`feed.assurance(findings)`), and have the monitor `pull(cursor)`. Events are deduplicated, durable and severity-rated; the cursor makes a restart lose and repeat nothing. Edge Sentinel turns them into AI_SECURITY cases with `apps/edge-sentinel/agent_events.pull_cases`; a case is a signal, never an action or a closure.



### Admin API throttle: buckets, backoff, trusted proxies, IPv6, eviction

Failed admin credentials are counted per CLIENT BUCKET. **Where the client identity is trustworthy** (`PERMISSIONS_TRUSTED_PROXIES` is set and the client is a distinct address: the
forwarded client behind a trusted proxy, or a direct peer that is not itself a trusted proxy) ten wrong credentials in five minutes lock that client out (`429` + `Retry-After`), for good
guesses too. **Where it is not** (no `PERMISSIONS_TRUSTED_PROXIES`, which is the compose default, or a trusted proxy with no usable forwarded address) every visitor behind the reverse proxy shares ONE
bucket, and a hard lock would let anonymous wrong keys lock the real admin out; there the bucket **backs off** instead: past the limit each request waits `min(5 s, 0.25 s * 2^(failures - 10))`, the same for
a correct, a missing and a wrong credential (so the slow-down is no oracle), the number of threads sleeping in backoff is bounded (8; the overflow is a uniform `429`), and a correct credential still gets in.
A one-time start-up warning is logged when the admin API is enabled without the setting, and `deploy.sh` refuses to deploy without it. Set it to the proxy hop (for a local cloudflared, `127.0.0.1`); uvicorn
then honours proxy headers only from that list (`--no-proxy-headers` otherwise), so a loopback peer cannot choose its throttle identity through `X-Forwarded-For`.
Caveats, stated: IPv6 clients are bucketed by their **/64** (one subscriber holds a whole /64; per-address buckets would let one host rotate through 2^64 identities), so everybody sharing a /64 shares a bucket;
the bucket table is bounded (4096 clients) and the OLDEST window is **evicted** when it is full, so an attacker with very many source addresses can push other clients' counters out (a counter reset, never an
opening); counters live in the process (a restart or a second worker starts from zero). The throttle protects the admin API only; it never opens anything and does not touch enforcement.

## The single-user quickstart principal (basic permissions)

With `AGENTIC_OS_PERMISSIONS=1` every app acts as ONE local user, taken from `profile.json` in the permissions directory (written by `agentic-os permissions init`; read like a secret: a regular file you own, mode
0600, never a symlink). It is never taken from a request header, query string or token: a caller cannot choose, rename or add roles to it, and there is no administrator bypass. **If `profile.json` is missing**
(a store provisioned before profiles existed) the principal is the default local user `local`: the app logs a warning naming the file and the fix, and `local` can do only what grants for `local` allow (none unless
someone created them). Note: basic permissions authorise the app INSTANCE, not callers: an instance with write grants lets every caller who can reach it write. The quickstart therefore protects against callers who are not the machine's user, not against another process running as that user: anything that can read the permissions directory
and key already holds the grants.

## The anonymous demo surfaces are bounded without being closed

Two surfaces answer without a credential by design, because that is what makes the guided journey work: the
unified desktop's `/api/sidekick`, and the intelligence router in demo mode. Bounding them with a credential
would end the journey, so the bound is placed on **work** instead of on identity. Both bounds are checked
before anything consequential, and this is the property the tests hold: a refused request creates no mission,
writes no event, and calls no provider.

`agentic_os/mission/demo_limits.py` holds both:

* **Rate limit** — a token bucket per caller (`UNIFIED_SIDEKICK_REQUESTS_PER_MIN`, `UNIFIED_SIDEKICK_BURST`).
  Per-caller keying trusts one address only: the socket peer. `X-Forwarded-For` is consulted when, and only
  when, the operator declares the proxy in `UNIFIED_TRUSTED_PROXY_IPS` **and** the socket really came from it.
  A spoofed forwarded header therefore buys no fresh budget; behind an *undeclared* same-host proxy every
  caller shares one bucket, which collapses toward stricter rather than looser.
* **Resource quota** — how many demo missions the process will create (`UNIFIED_DEMO_MISSION_LIMIT`), checked
  twice: against missions still parked at the approval gate, and against the process's lifetime total. A demo
  mission parks until a human resolves it, so the open count is the live resource; the lifetime total is what
  bounds work when missions terminate quickly and holds nothing open. It recovers with the process, not with
  the caller, which is deliberate on an anonymous surface.

Defaults are set above what one visit costs (20/min, burst 8) rather than at it: a limit that fires inside a
legitimate visit is a defect, not a defence. An unparseable or zero value falls back to the default instead of
meaning "unlimited".

**Reset and retention.** Nothing here is persisted — buckets and the lifetime allowance live in this process's
memory, so restarting is the reset, and that is deliberate: a caller cannot clear state they cannot write.
Two consequences are stated here rather than discovered in an incident:

* **N workers, N budgets.** Every process holds its own buckets and its own mission allowance, so a deployment
  running four workers has four anonymous budgets and four mission allowances. One shared ceiling would need
  shared state this surface does not have; if it is ever wanted, it should be added on purpose rather than
  inherited from a worker count.
* **Caller keys are bounded.** When a proxy is declared, the caller key comes from `X-Forwarded-For`, which the
  client chooses — so the map of tracked callers is capped (`UNIFIED_DEMO_MAX_TRACKED_CALLERS`, default 4096)
  and entries are reclaimed once a bucket has fully refilled. Reclaiming a full bucket cannot change any
  decision, because a full bucket and a forgotten one admit exactly the same requests: the prune is memory,
  never policy. If the cap is reached with nothing idle to reclaim, newcomers share one bucket — exhaustion
  tightens the limit instead of lifting it. Live callers are never evicted to make room, because eviction
  would hand each new key of a flood a fresh full bucket.

The intelligence router is confined the same way it is opened: `build_router(..., synthetic_demo_tenants=...)`
declares up front which tenants the open surface may address, and a body naming any other tenant is refused
before the service is reached. `/api/sidekick` refuses `tenant` and `policy_refs` outright — the route creates
the demo mission under its own identity, and silently tolerating those fields is the kind of quiet tolerance
that becomes a cross-tenant path the day a handler starts reading them. Neither is authentication, and neither
is claimed to be: they bound what an anonymous caller can ask for, not who can ask.

## Execution authority in every profile, operator principals and integrity records

Purpose: the mission runtime decides whether an action may run from the same inputs in every profile, and the records those decisions
rest on can be checked. This section describes what the code does; the tests named here are the evidence for each statement.

### Execution authority in every profile

* **The gate** (`MissionRuntime._authority_gate`) evaluates the owner's envelope in `production`, `development` and `test`. The profile
  only matters when a mission has no envelope: `production` then refuses; the other profiles refuse a side-effecting node unless the
  runtime was given an `AuthorityTestPolicy`. A node with no side effect runs without an envelope outside production. A revoked,
  expired or out-of-scope envelope is a refusal in every profile and is never overridden by a test policy.
* **Test policy** (`mission/authority_policy.py`): a named, immutable object with a stated reason and two lists of capability patterns
  (`allow`, `compensate`) and an `anonymous_operators` flag. It is recorded in the mission log (`TestPolicyActive` once,
  `TestPolicyAuthorized` per decision, with its name and digest) and is visible in `MissionRuntime.authority_posture()`, `explain()` and the
  mission receipt (`authority.basis`). In `production` constructing a runtime with one raises `ProfileError` and an inherited class-level
  default is ignored. It does not reserve counters and does not stand in for a human approval. The test suite declares one named policy in
  `tests/conftest.py`; the demos and the pilot runtime declare their own by name. Tests: `tests/test_authority_fail_closed.py`.
* **At dispatch** (`MissionRuntime._execution_refusal`): immediately before each side effect, after the gate and any approval, on the serial,
  concurrent-wave and fork-branch paths, the runtime asks the authority again with no counter touched (`AuthorityGuard.check`: revocation,
  expiry, delegation chain, scope; or the test policy). A human approval can satisfy an `ESCALATE` of the matching grant (an amount or tier
  past it) for that action, never a cumulative limit (those are reserved at dispatch, see "Dispatch safety") and never a `DENY`. A refusal is recorded as `ExecutionAuthorityRefused` (rule, reason, whether the node was approved), the reservation
  taken at the gate is released, and the mission stops with `outcome.blocked = authority_denied`. A mission rebuilt from the log is still
  read-only until `grant_resume` ([EVIDENCE_REPLAY_BOUNDARY.md](EVIDENCE_REPLAY_BOUNDARY.md)); this check is in addition. Tests:
  `tests/test_execution_authority.py`.
* **Options.** `MissionRuntime.escalation_parks` (default `True`): an action past a grant's limit or tier parks as an ordinary human gate
  (and parks again if the approval is given while a cumulative limit is still full);
  `False` refuses it (`authority_denied`), for a runtime whose human decision is made elsewhere. A mission stopped by an authority refusal lists
  `outcome.effects_remaining` (the side effects that ran and stay) and says no compensation was performed. Tests:
  `tests/test_authority_gate_options.py`.
* **Operator HTTP `/invoke`:** the same rules apply there in every profile, with their own decision and audit ("The operator boundary" above); the dispatch check in this list is the mission runtime's.

### Compensation authority

An undo is a side effect and has its own authority, read when the undo is about to run: the envelope must hold a grant on
`compensate:<capability>` (`AuthorityGuard.check_compensation` considers only grants with that prefix, so a forward grant, even `*`, does
not imply it), or outside production and with no envelope the test policy must list the capability under `compensate`. A denied undo runs
nothing, is recorded as `CompensationDenied`, and leaves the step a retained effect (`compensation_not_authorized`). Every undo, whether a
saga's, a `retry`, an approved compensation or `compensate()`, passes this current check and, with an envelope, takes a ledger reservation at
dispatch; a person's credential or approval adds a condition and never replaces it. The outcome says
`compensation_state` (`none | complete | partial | denied | incomplete`) and `rolled_back` stays false. `MissionRuntime.compensate()` is the explicit
operator action for steps a mission already applied (it does not override a denied, revoked or exhausted envelope): an authenticated principal for the mission's tenant, the permission
`mission.<scope>.compensate` on a ceiling (checked on entry and before each step), a stated reason, and `grant_resume` for a rebuilt
mission. A revocation is not lifted by a newer authority version, a retry or an approval. The only other source of undo authority is the
owner's explicit **undo authorization** (`MissionRuntime.authorize_undo`): a separate envelope issued by a verified person (an interactive
sign-in, not a bearer token that an agent can hold) holding `mission.<scope>.authorize_undo`, for one mission and the steps it had applied,
with `compensate:` grants only (it allows no forward action), expiring within 24 hours, reserved in the same ledger, recorded in the
mission log and revocable. It stands in only for an authority that was revoked or has expired, never for a `forbidden` entry, a missing
grant or any other refusal. See
[COMPENSATION.md](COMPENSATION.md) sections 4 and 11. Tests: `tests/test_compensation_authority.py`,
`tests/test_compensation_dispatch.py`, `tests/test_compensation_undo_authority.py`.

### Operator principals

`approve`, `reject`, `suspend`, `resume`, `reconcile_node`, `compensation_intervention` and `compensate` take an `AuthenticatedPrincipal`
(`mission/principal.py`): an `overlays.Principal` with a proof, issued by `PrincipalIssuer` when the authentication layer has checked a
credential. The `/missions` routes build it from the authenticated `control_auth.Caller` (never from the request body); the single-owner
evidence authenticator issues one for the owner token. The runtime verifies the proof, requires the principal's tenant to be the mission's
(or the all-tenant admin), and writes `principal` (id, kind, roles, tenant, method, issuer) into the approval, rejection, resume,
reconciliation and compensation records. An approval also carries `principal_binding`, so a rebuilt mission does not honour an approval whose
recorded principal was changed. `grant_resume` needs an authenticated principal and the grant belongs to the principal that obtained it.
Without a principal an action is refused unless the test policy sets `anonymous_operators`; the record then says `authenticated: false`.

What it is not: the base has no identity provider, and the proof only says that the principal came through this process's authentication
layer (key: random per process, or `AGENTIC_OS_PRINCIPAL_KEY`). Code running in the same process can call the issuer. Internal callers that approve
without a principal (for example `content/runner.py`, `revenue/gateway.py`, `app_kit/mission_launcher.py`, `agent_gateway/mission_adapter.py`) are
refused until they pass one, or, outside production, until their runtime has a test policy that allows anonymous operators. Tests: `tests/test_operator_principal.py`.

### Integrity of the event log and the authority store

* **Event log tail anchor** (`mission/integrity.py`, `EventStore`): the hash chain detects an edited or mid-chain-deleted event but not
  events cut off the end. After every append the store atomically replaces `<log>.anchor` (record count, last sequence, running head hash;
  optionally an HMAC with `AGENTIC_OS_ANCHOR_KEY`). Opening a log whose records are fewer than the anchor vouches for, or whose prefix does not
  hash to the anchored head (a re-chained edit), raises `LogIntegrityError` (or opens read-only with `strict=False`); `rehydrate` refuses to rebuild
  a mission from a log that fails `check_integrity()`. A log ahead of its anchor (a stop between append and anchor) is accepted and caught up.
  An anchor that is missing after the store has used it, damaged or in disagreement is never replaced by a later append: the append is
  refused. The approval ledger of governed writes also requires its anchor from the start; a ledger that never had one is adopted only by the
  explicit `agentic-os ledger adopt-checkpoint` ([approval store recovery](APPROVAL_STORE_RECOVERY.md#a-ledger-that-never-had-a-checkpoint)).
  Tests: `tests/test_event_log_anchor.py`, `tests/test_ledger_checkpoint.py`.
* **A log with records and no anchor is not proven** (every opener). Trust on first use is gone: the first write used to make an anchor
  over a log as it stood, so a cut log and a deleted anchor could not be seen. A file log with records and no anchor opens for reading,
  proves nothing and takes no write; a new log gets an empty anchor before its first record, so a crash at any step leaves a log that opens;
  an anchor that fails to be written is retried before the next record, and that record is refused if it still fails. Only
  `agentic-os ledger adopt-checkpoint` (atomic, refuses while a running service has announced the log, never run by the product) or
  `reanchor()` accept such a log. Tests: `tests/test_log_integrity_review.py`.
* **The proof covers the whole log**, not one mission: a record's hash includes its mission id, so a per-mission check passes after only the
  mission id of trailing records was edited. Each record is verified once when first looked at and later checks cost what was added
  (about 0.04 ms against 0.26 s for a recomputation on a 100,000-record log). A running store judges the records it has read; bytes rewritten in
  place under it are seen when the log is opened again. Records written before chaining are not covered by any hash and nothing detects an
  edit to them beyond the anchor.
* **The check is mandatory** (`integrity.require_integrity`). The mission runtime replays, resumes, approves, reconciles, compensates and
  dispatches only from a store that proves its log's integrity at that moment; the goal loop, the governed installs, and an uninstall that reads
  what to remove from the log, do the same before they act. Refused, in every execution profile and with the reason: a store with no `check_integrity` (including a wrapper that does
  not forward it), a file log opened without its anchor, a failed check, or a check that cannot run. There is no opt-out. Reading a log
  (lists, timelines, drill-down) is not refused. Tests: `tests/test_log_integrity_mandatory.py`.
* **The Postgres and DuckDB event backends keep the same chain and anchor.** Postgres writes the record and the anchor row in one transaction,
  one writer at a time, so records beyond the anchor are refused; DuckDB keeps a `<database>.anchor` file, and more than one record beyond it is refused. The
  database refuses a row without a hash (a constraint on Postgres, a default that cannot be converted on DuckDB), which stops an older version and is not a
  defence against someone who can alter the table. A log from before the chain is read but not written or run from until it is accepted with
  `agentic-os ledger adopt-checkpoint`. A running process acts on the records it verified when it first read them; records removed from the end stop it at the
  next read, others at the next check (before any step is sent), and it then stays stopped until it is restarted; an edit in place is found when the log is next
  opened. Older records put back together with their older anchor are not noticed, with or without `AGENTIC_OS_ANCHOR_KEY`. See
  [UPGRADING.md](UPGRADING.md). Tests: `tests/test_sql_log_integrity.py` (the Postgres cases need a server).
* **Log format and epoch marker** (`EventStore.seal_epoch`, `expected_epoch=`). Sealing writes one marker record that names an epoch, for
  example at the end of a data migration. A sealed log is usable only by an opener that names its epoch, and only with its anchor; an opener
  that names an epoch the log does not carry (an older copy put back) is refused; an unknown later format is refused. The marker line lacks
  the fields that kernels without markers require, so they fail to load the log. This does not stop a program that does not use those fields
  to parse the file, a writer that appends without having read the marker, or anyone who can write the file: stop old writers and remove
  their write access when migrating.
* **Authority store** (`SqliteEnvelopeStore`): every put, revoke and revoke_all is also written to a hash-chained `authority_log` in the same
  transaction, with the head in `<db>.chain`. The chain, the anchor and every envelope version, revocation and epoch are verified against
  each other when the store is opened, and `get` / `is_revoked` / `epoch` run an incremental check before they answer. A deleted revocation
  raises instead of reading as "not revoked"; the guard answers `DENY authority_integrity`, which no test policy or approval overrides.
  Databases from before the log are adopted once (trust on first use). Tests: `tests/test_authority_store_integrity.py`.
* **What these do not detect:** a log or database with no anchor yet is trusted on first use; a writer who can rewrite both the log (or database)
  and its anchor, and with a key also holds the key, can make them agree again. The anchor is only as far from the writer as where it is kept
  (another file system or host, write-once storage, or a head copied into a system the log's writer cannot edit). The in-memory, DuckDB and
  Postgres event backends and the usage ledger/leases have no anchor. A running store checks the records it has loaded and the anchor, not
  bytes rewritten in place under it since it loaded them (reopening does). The tests include a case for each limit.

### Uncertain outcomes: superseded executors and automatic retries

* **A superseded executor's answer is evidence, not an outcome** (`MissionRuntime._superseded`, `_park_stale`). When the executor now answering for a
  step is no longer the one that owns it, its exception or result is recorded as `StaleResultRecorded` (what arrived, the reservation and its state),
  the step stays uncertain, and the mission parks in `WAITING_RECONCILIATION` for an operator. No `NodeFailed`, no saga (compensating work another
  executor completed because this one was late would be wrong), no commit of the late result and no automatic retry. An executor is superseded when it
  says so (`stale_generation`, for example the `StaleExecution` exception) or when the reservation its dispatch used was resolved by reconciliation
  (`reconcile_node`, the probe supervisor) or is missing from the authority ledger. A reservation that the executor itself settled, as an operator does
  after executing, is the normal path and is not a takeover. This covers plan nodes (serial and concurrent waves); a fork branch has its own fencing and
  is not covered by `_superseded`. The decision to park is taken from the LOG's state of the mission, not from the receiving driver's in-memory view: when the log already
  shows the mission FAILED, CANCELLED or COMPENSATION_FAILED, the answer is recorded as `StaleResultRecorded` (`terminal: true`) as evidence only, the mission stays as it is
  (nothing is parked, re-opened, retried or compensated), the step is `irreversible-uncertain` with a `possible_duplicate` residual (`outcome_from_log`) and the receipt lists
  `stale_results`; a SUCCEEDED mission is still parked for an operator. Tests: `tests/test_stale_executor.py`, `tests/test_stale_terminal_mission.py`, `tests/test_aosdd_stale_race.py`.
* **An automatic retry needs a declared guarantee.** A capability declares `idempotency` (`CapabilitySpec.idempotency`, set by the operator's builder
  in-process, never read from a remote `/capabilities` document): `provider-enforced` (the provider rejects a second identical request),
  `marker-reconciled` (looked up by a marker; absence is evidence, not proof) or `none` (the default, also when undeclared). The reconciliation
  supervisor, which acts as the `system-probe` service principal, may re-dispatch a side-effecting node from an authoritative-negative probe only for
  `provider-enforced` (a plan node or a fork branch alike). For every other capability `reconcile_node` records `AutomaticRetryRefused`, leaves the reservation and the mission as they are,
  the supervisor job escalates to a person, and only an authenticated operator's `reconcile_node` can send the step again. Positive evidence, a
  person's own call, a read-only node and a provider-enforced capability are unchanged. Tests: `tests/test_automatic_retry_idempotency.py`.
* **AOS-DD: a person's re-send is held to more than the base asks (deliberate, AOS-DD-specific).** The base allows any authenticated person to call
  `reconcile_node(executed=False)` for an uncertain step. For an AOS-DD mission whose step is not provider-enforced (ERPNext, Chatwoot), the AOS-DD
  runtime narrows that call (`AosddMissionRuntime.reconcile_node`, `_redispatch_guard`): it is refused, with nothing sent and the operation not
  released (`AosddRedispatchRefused`), unless the principal is an authenticated approver or admin of the mission's tenant, a reason is stated, an earlier
  reconcile RECORDED that the record was absent, the earlier lease expired at least one HTTP timeout ago, and a fresh complete lookup still finds nothing
  (the caller's own evidence is not consulted). The conditions sit where the re-send happens, so a caller holding the runtime object meets them as well as
  `Runner.redispatch`, which uses the same guard. Provider-enforced steps, positive evidence ("it did happen") and the supervisor path (which the base
  refuses) are not changed by it. Absence is evidence, not proof; the approver's authorization records that residual risk. Tests:
  `tests/test_aosdd_redispatch_guard.py`, `tests/test_aosdd_retry_policy.py`. Not covered: a person's `reconcile_node(executed=True, result=...)`
  records an effect on the caller's word, without the read-back that `Runner.reconcile` performs.
