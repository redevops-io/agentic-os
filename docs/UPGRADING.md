# Upgrading

This page covers moving to `v0.8.0` (and `v0.8.1`, `v0.8.2`, `v0.8.3`, `v0.8.4`, `v0.8.5`, `v0.8.6`) from:

| You run | Called below |
|---|---|
| kernel `v0.7.0` and its container images, or the release candidates `v0.8.0rc1` and `v0.8.0rc2` | **0.7**: read [From 0.7](#from-07) and the three sections it links: [1. Back up first](#1-back-up-first), [Credential isolation](#credential-isolation-from-080rc2) and [5. Going back](#5-going-back) |
| kernel `v0.4.34`, or a clone of `main` at `f2d1b9b7` | **0.4** |
| tags and container images `v0.6.1`, `v0.6.2` | **0.6** |
| desktop `r0prime-v0.1.8` | **desktop** |

The desktop app keeps its own version number.

## From 0.8.5 to 0.8.6

The community application suite, one model and app configuration, workflow templates, the same functions in every desktop build, and approvals, delegation and external effects bound to what was reviewed (the v0.8.6 entry in [CHANGELOG.md](../CHANGELOG.md) lists every change). Before you replace the code or the image:

**Hosted Projects deployments**

- Workflow routes (`/api/workflows/...`) are mounted wherever the governed writes are mounted (they need `AGENTIC_OS_WRITES_DIR`), unless `AGENTIC_OS_WORKFLOWS=off`. Set `AGENTIC_OS_WORKFLOWS` to `on` (the default), `no-messages` (nothing is sent to a customer) or `off`. Any other value counts as `off`. Every workflow-template route (templates, candidates, preview, runs, refresh, cancel), reads included, is `human_only` with `writes:decide`; a requester credential gets 403 and another tenant's approver gets 404. The templates for invoices, payment corrections and support escalations also need the tenant's financial-data grant: `egress:financial`, or the per-source grants `egress:financial:erpnext` (all three) and `egress:financial:lago` (invoice recovery).
- A run needs `AGENTIC_OS_AUTHORITY_DB` (otherwise `unavailable`) and `AGENTIC_OS_APPROVAL_SECRET` of at least 32 characters (otherwise nothing is planned). The business keys a run writes into the applications are keyed from the approval secret: after a rotation, keys written before it are no longer recognised.
- A hosted deployment serves workflows to one tenant, `PROJECTS_TENANT` (default `default`). Run one deployment per tenant.
- Workflow runs are kept in `<AGENTIC_OS_WRITES_DIR>/workflows/workflow-runs.sqlite`. Back it up with the governed writes.
- To offer the month-end payment correction, set `AGENTIC_OS_PEOPLE` to a JSON object `{"<person>": ["<credential>", ...]}` with at least two people. Credentials are `local-owner`, `operator`, `admin`, `approver:<tenant>`, `requester:<tenant>` or a declared single owner. Without it, `local-owner`, `operator` and `admin` are one person and every other credential belongs to nobody, so the correction cannot be launched. Invalid JSON, a credential listed twice or a person named twice names nobody. The correction still needs `AGENTIC_OS_PAYMENT_CORRECTIONS=1` and the bank's statement export. On the installed desktop and Store app it is refused (403). See [WORKFLOW_TEMPLATES.md](WORKFLOW_TEMPLATES.md#separation-of-duties-people-not-credentials).
- Agent ids that start with `workflow-` are reserved. An entry with such an id in the agents file is now ignored when the file is loaded, with a warning ("the id is reserved"), and no such id can be issued or given authority. Rename any such agent before you upgrade.
- Approvals have a new final state, `withdrawn` (a workflow run was cancelled; nothing was changed). Accept it if you read approval states.
- The governed-writes database adds the columns `proposer` and `proposer_people` to its `requests` table the first time it is opened. The change is additive. Back up `AGENTIC_OS_WRITES_DIR` first, as for any upgrade.
- A Chatwoot connection made in Connections needs its numeric account id. One saved without it is reported as needing it, for reads and writes, and is never replaced by account 1 or by the deployment's own Chatwoot. Connect it again with the account id. `CHATWOOT_ACCOUNT_ID` for an environment-configured Chatwoot is unchanged.
- A Twenty connected in Connections writes for real unless `TWENTY_WRITE_SHADOW_MODE` is `1`, `true` or `yes`. The environment-configured Twenty keeps its shadow default.
- Where the agent gateway is served, Projects also serves MCP over Streamable HTTP at `/api/agent-gateway/mcp-http` (POST; GET and DELETE are answered too), with the same bearer tokens and grants as `/api/agent-gateway/mcp`. Add it to any proxy or WAF path list that names the gateway routes.
- Sidekick's model client no longer follows HTTP redirects, because the request carries the endpoint's key. Configure the final address of the model endpoint.

**Approvals, delegation and recovery (hosted and desktop)**

- A requester credential can no longer decide a mission or fork approval (`POST /missions/{id}/approve`), even when its tenant has no approver credential and in the development profile (it gets 403). Under 0.8.5 a tenant's requester token could approve while `AGENTIC_OS_APPROVER_TOKENS` named no approver for that tenant. Before you upgrade, give each tenant that approves missions an approver credential in `AGENTIC_OS_APPROVER_TOKENS`, and update any automation that approved with the requester token. Resume, compensation decisions and the Projects approval screens keep their 0.8.5 rule (a requester decides only while its tenant has no approver).
- No credential decides a mission it created. A mission created with the administrator token (`AGENTIC_OS_CONTROL_TOKEN`) is refused when that token approves it ("the requester cannot decide this request"). Name the mission's `tenant` when you create it with the administrator token and decide it with that tenant's approver token, or create it with the tenant's own token and decide it with the approver or administrator token. A mission the administrator token created without a tenant cannot be approved by anyone; create it again with a tenant. Under 0.8.5 the requester was recorded only with an authority guard, so missions created then without one are not affected.
- A mission or fork approval is now bound to the resolved inputs, tenant, target and attempt. Approvals still pending from 0.8.5 lack part of that record. Approving a pending mission approval after the upgrade records the decision, then invalidates it ("inputs changed since approval") and asks again: approve it a second time. Approving a pending fork approval is refused with "fork approval expired or inputs changed; run the fork to request fresh approval"; rejecting it still works. Decide pending approvals before you upgrade where you can. In the desktop app (0.1.12), an install or other change an agent proposed before the update and still waiting in Approvals goes back to waiting after the first approval, with the note "approve it again"; nothing runs until the second approval, and it then runs once.
- `missions.delegate_goal` callers need explicit downstream scopes: each permission the delegated mission uses must be in the token scopes, the identity provider's grants and `AGENTIC_OS_MISSION_GRANTS_GATEWAY`. A token that carries only `missions.delegate`, a token whose scopes contain `*`, a customer's agent, and a call carrying a child `credential` are refused (`authority:delegation_not_allowed`). Gateway idempotency fingerprints now bind the client, token scopes, effective grants, capabilities and authority origin, and a retry rechecks downstream access before it returns a cached mission.
- A side-effecting mission step on a capability whose isolation class is `external-provider` or `social-provider` (the external-agent and social operators, and governed MCP tools other than the in-process bridge) is now refused with `readback_unavailable` unless the runtime has an authority ledger and a read-back adapter for that capability. This applies in every profile and is on by default; no shipped entry point configures read-back adapters yet. Missions that use those operators stop at that step after the upgrade.
- A dispatch whose outcome is unknown stays parked until it is reconciled with an independent read-back; neither a restart nor a released reservation retries it. In the development profile without an authority guard, replay of such a dispatch now parks it too. Check the parked missions after the first start and reconcile them (`POST /missions/{id}/reconcile`). Reconciliation needs an authority ledger: without one (`AGENTIC_OS_AUTHORITY_DB` unset) a parked mission cannot be reconciled, and is left parked; configure the ledger to reconcile it.
- Today's manual reconciliation (`delivered` / `not_delivered`) is accepted only for simulated sends; for a real adapter it returns 403 `manual_reconciliation_unavailable`. The external-agent reconciliation reports a failed, cancelled or refuted task as `unknown`, not `absent`.
- `InboxApprovalStore(ttl=0)` and `MissionRuntime(approval_grant_ttl_s=0)` no longer mean "never expires": a TTL must be positive, or construction raises `ValueError`. Approving an older approval id after a newer request for the same fingerprint is refused as superseded.
- Shared gateway approvals and idempotency (`InboxApprovalStore(db_path=...)`, `SqliteIdempotencyStore(path)`) are opt-in for a trusted host and need a database file shared by every worker of one deployment, as a regular file (not a symlink) with mode 0600 owned by the service user ([NR14_IDEMPOTENCY.md](NR14_IDEMPOTENCY.md)). Without them the gateway keeps its in-process stores, as before.

**Model settings (hosted and desktop)**

- Sidekick sends a model at most 2,500 tokens of its help, ranked for the question and fitted to the model's context window, which it reads from the endpoint. A hosted deployment whose endpoint does not report its window can set `SIDEKICK_MODEL_CONTEXT_WINDOW` (tokens; default 8192). Sidekick now says when its model is not set up, cannot be reached, refuses the key, lacks the model or fails, with the reason in `model_status` and `model_error`, instead of answering with general text; nothing is needed to keep the built-in answers.
- The trust-boundary check no longer uses Python's `is_private`. Inside is exactly: loopback, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, fe80::/10, fc00::/7 and their IPv4-mapped forms, `localhost`, names ending `.local`, `.internal`, `.svc` or `.cluster.local`, and the hosts in `REDEVOPS_LLM_IN_BOUNDARY_HOSTS`. Everything else is outside, including 100.64.0.0/10 and the documentation, benchmarking and reserved ranges. If your model server is in such a range, name it in `REDEVOPS_LLM_IN_BOUNDARY_HOSTS`, or use https and authorize it as outside. An endpoint saved as inside under 0.8.5 whose address is outside under these rules is listed with `needs_consent` and is not used until it is authorized again. In the desktop app, Sidekick, the governed apps and the planner then make no model call and do not fall back to another endpoint.
- The governed apps read the key `REDEVOPS_LLM_API_KEY` first, then `OPENAI_API_KEY`, and only for `REDEVOPS_LLM_BASE_URL`. If both are set, check that `REDEVOPS_LLM_API_KEY` is the one you mean. `REDEVOPS_LLM_BASE_URL` is the API base with `/v1`. A key of `EMPTY`, `none`, `None` or `-` counts as no key (a keyless server), and a `REDEVOPS_LLM_API_KEY` set to one of them is not followed by `OPENAI_API_KEY`.
- `REDEVOPS_LLM_ALLOW_EXTERNAL`, set to exactly `REDEVOPS_LLM_BASE_URL`, lets the governed apps send data up to `customer_confidential` to that endpoint outside the trust boundary, unless `REDEVOPS_PRIVACY_MODE=strict_private`. Leave it unset unless you mean it. The desktop app ignores it from the shell; consent there is given in Settings › Models.
- `REDEVOPS_LLM_MAX_CLASSIFICATION`, when set, is the most sensitive data class a governed app sends to that endpoint. A value that is not a data class allows only public data. Unset, nothing changes.
- `SIDEKICK_MODEL_*`, `RDO_LLM_*` and `MISSION_PLANNER_*` are read only by their own readers, as before.
- Saving a model endpoint (`POST /api/model-egress`, the `model` command's `authorize`) now tests it first. A failing endpoint is refused with `test_failed` unless the request carries `save_anyway: true`. A key or model name with a space, a single quote (`'`), a backslash, or a control or non-ASCII character is refused (`bad_key`, `bad_model`), and so is an address with any of these (`bad_url`). Listing the models of an outside address (`POST /api/model-egress/models`) needs `allow_external: true` (otherwise 422 `external_not_allowed`).
- An endpoint can name roles (`sidekick`, `apps`, `planner`). One that names roles is used only for them. Only an endpoint that names `apps` is written into the suite's `model.env`. In the desktop app the governed apps use an endpoint that names `apps`, else one that names no role, if it may receive your apps' records.
- `AGENTIC_OS_LOCAL_MODEL_SERVERS` replaces the list of local model servers that detection probes: `name=http://127.0.0.1:port;...`, at most 8 entries, `http://` only, loopback only when probed. The desktop launcher forwards it to the app's server.

**Desktop builds**

- Every desktop build keeps model and app keys in the encrypted credential store. The launcher creates a master key in the OS secret store on first start: the login Keychain on macOS, Credential Manager on Windows, the Secret Service on Linux, and a 0600 key file in the app data folder only where no Secret Service answers (for example the strict snap). Do not delete `credentials-key.where` in the app data folder or `key-check` in the credentials folder, unless the app's own message tells you to. If the OS item is lost, the app keeps the store closed and its words say what to do; nothing is saved under a second key.
- Every desktop build listens for agents on the first free port of 47615, 47616 and 47617. Only the Mac App Store launcher passes `AGENTIC_OS_AGENT_PORTS` (other ports, or `off`) to the app's server; the other desktop builds always use these ports. Copy an agent's settings again from Connections > Agents to use the bundled `rails-mcp` helper, which needs no Node.js. The Node.js bridge is still offered as the last alternative.
- To connect the suite, open Apps > Import suite connections and choose the suite's `connection-manifest.json` and its `keys.env`. The launcher does not run `./suite.sh`; it shows the command and each service's status.
- Only one copy of the launcher runs. A second copy shows the first one's window and exits.
- The person's choice in Settings › Models overrides `REDEVOPS_LLM_*` from the environment for the governed apps (an operator's `REDEVOPS_LLM_SETTINGS_FILE` still comes first). A choice that cannot be used now (its key cannot be read, it needs consent again) means no model, with the reason; the environment's endpoint is not used in its place.
- Desktop builds embed Projects UI v0.5.14. Without `AGENTIC_OS_APPROVAL_SECRET`, the installed app derives its local approval secret from the credential store's key, so business keys written by workflow runs stay recognised only while that store's key is unchanged.
- "Stop tracking the copies not removed" (Apps, the suite's `model.env`) now drops only the paths it listed. A script that called `DELETE /api/installation-config/suite-env?drop_pending=true` must pass the paths as `?drop_path=<path>` (repeated) instead; `drop_pending` alone is refused with `drop_paths_required`.
- The desktop app keeps the installation configuration's links in `linked-services.json` in its state folder. Back it up with the app's other data.

**The community suite (`deploy/apps`)**

- `deploy/apps` is a new stack. The earlier one ran a private console and six private agent images under the compose project `apps`. Stop it before you update the checkout, while the earlier files are still in `deploy/apps`: `docker compose -p apps down` there. The new `compose.yml` requires values (`${...:?}`) that only the new keys file provides, so do not use it to stop the earlier stack. Its volumes stay until you remove them. The new stack uses the compose project `rails-suite` by default, its own volumes and a new keys file. `Caddyfile` is removed and `.env.example` is rewritten.
- Start it with `./suite.sh up [profiles]` ([deploy/apps/README.md](../deploy/apps/README.md)). Ports are on `127.0.0.1`: Projects 8090, the suites 8301 to 8306. To reach the stack from another machine, put TLS and your own authentication in front of it, then set `AOS_BIND_ADDR`.
- `up` with no profile starts `workflows`. An empty `AGENTIC_OS_PROFILE` is written into `keys.env` as `development`. `SUITE_PERMISSIONS` is `off` by default, so the suites run without the permissions plane (approvals still apply). `SUITE_STATE_DIR` and `--project` (or `COMPOSE_PROJECT_NAME`) move the state folder.
- `SUITE_VERSION` defaults to `0.8.6`. Until the `rails-suite-*` images of v0.8.6 are published and public, `up` builds them from the checkout and says so. It then writes `SUITE_REGISTRY=local/<project>` and `SUITE_VERSION=dev` into `keys.env`, and keeps using the local images. Once the published images are public, set `SUITE_REGISTRY=ghcr.io/redevops-io` and `SUITE_VERSION=0.8.6` in `keys.env` and run `./suite.sh up` again.
- The suites read the model from `.suite/<project>/model.env` with the canonical names (`REDEVOPS_LLM_BASE_URL`, `REDEVOPS_LLM_MODEL`, `REDEVOPS_LLM_API_KEY`, `REDEVOPS_LLM_ALLOW_EXTERNAL`, `REDEVOPS_LLM_MAX_CLASSIFICATION`). The full desktop app writes it after an import; otherwise write it yourself, mode 0600. For a model server on the Docker host, use `http://host.docker.internal:<port>/v1`.
- The suite's Projects service is still the `redevops-projects` 0.8.5 image, pinned by digest. It has no workflow routes. The workflow templates need a Projects server from this release.

**Publishing images**

- `oci-release.yml` and the new `oci-suite-release.yml` stop before pushing unless GHCR answers 404 for both tags (`X.Y.Z` and `X.Y.Z-<commit12>`). For a package's first publish, GHCR must answer 404 to the job's token; a 401 or 403 stops the run. `oci-suite-release.yml` then requires that a client with no credential can pull the pushed digest: make the six packages public before you pin their digests.
- A desktop candidate needs the integrated-journey gates in `packaging/acceptance/required_gates.json` ([RELEASING.md](RELEASING.md)). The macOS and Windows signing procedures at this tag sign and verify `rails-mcp`.

Nothing in the logs or ledgers is migrated: mission events written by 0.8.5 are read as they are, and the new checks apply to what they record (see the pending fork approvals above). The installation configuration (`linked-services.json`), the workflow runs (`workflow-runs.sqlite`) and the people mapping are new, so no earlier record needs converting.

## From 0.8.4 to 0.8.5

Customers' agents under delegation grants, durable business keys, a kernel path for Stripe refunds and a sealing keyring (the v0.8.5 entry in [CHANGELOG.md](../CHANGELOG.md) lists every change). Before you replace the code or the image:

- Set `AGENT_GATEWAY_BUSINESS_HANDLER_DEADLINE_S` (seconds) at or above the longest a business-keyed handler can run, provider timeouts and retries included. The minimum is 60 and the default, when it is unset or empty, is 3600. A value that is not a number, is not finite or is below 60 refuses start-up. Its effect: when a business-keyed action was dispatched and its handler never answered (for example, the process crashed inside it), `reconcile_unknown` refuses it with `handler_may_be_running` until this deadline has passed since the action's `dispatched_at`. An action whose handler returned a failure can be reconciled at once. The deadline is measured on the wall clock, so a forward clock step shortens the wait.
- `reconcile_unknown` answers `evidence_unavailable` while no evidence verifier is installed. Neither the kernel nor the Projects API installs one, so until the owning workflow installs one through `app.state.agent_gateway_business_keys.configure(evidence_verifier=...)`, an unknown business-keyed action stays refused (`duplicate_action`), and neither `resolve` (`outcome_unknown`) nor `reconcile_unknown` moves it. A verifier must pass the suite in `tests/conformance/_evidence_verifier_suite.py` ([docs/AGENT_GATEWAY_EXTERNAL_AGENTS.md](AGENT_GATEWAY_EXTERNAL_AGENTS.md#customers-agents-delegation)).
- Business-key values are identifiers, checked against an allow-list after NFKC normalisation and case folding: letters, numbers, the characters `- _ . / : # @ + & '` and single spaces inside the value. Anything else is refused before the handler runs: `business_key_invisible_character` (control and format characters, combining marks left after normalisation, Hangul fillers, the braille blank, line and paragraph separators), `business_key_character_not_allowed` (any other character) or `business_key_invalid` (two spaces in a row). Check that your order, claim and line ids fit; ids in scripts that keep combining marks after normalisation are refused. A capability that declares `business_key` on a gateway without business keys is refused (`business_key_unavailable`); the Projects API installs them whenever `AGENTIC_OS_AUTHORITY_DB` is set.
- If you use `SealKeyring` (`agentic_os/sealing.py`, new in this release) or the stores' `read_versioned` and `put_if`, handle the reason codes by cause:
  - `lock_unavailable` (`SecretLockUnavailableError`) means contention only: hold and retry.
  - A lock or directory that can never be taken gives `config_invalid` (`SecretStoreConfigError`): a symlink in the lock's place, `EACCES` or `EPERM`, a read-only file system or directory, `ENOTDIR` or `EISDIR`, a name too long, a `lock_path` whose directory is missing (nothing creates it), or a platform with no file lock. `EACCES`, `EPERM` or `EROFS` while writing the encrypted-file store's temp file or replacing the secret gives `config_invalid` too. Fix the configuration; a retry does not help.
  - Any other `OSError` while opening the lock (`EIO`, `ENOSPC`, `EDQUOT`, `EMFILE`, `ESTALE` and similar) gives `write_failed`.
  - Known limitation: on Windows, `winerror` 5 (`ERROR_ACCESS_DENIED`) while opening the lock file is still `lock_unavailable`, also when it is a real ACL denial. A lock that stays unavailable on Windows may be a permissions problem.
  - Misuse (a malformed Vault `expected` token, or a `put_if` timeout outside (0, 3600] seconds) raises `SecretUsageError`, which is a `SecretAccessError` and a `ValueError`, not `SecretWriteConflictError`.
  - The bare `runtime_contracts` `FileSecretStore` is refused for sealing (`config_invalid`), even with `allow_development_store=True`, because it truncates in place. Use `WindowsSafeFileSecretStore` for a development keyring.
- If you set `AGENT_GATEWAY_DELEGATION_ROLES_FILE`, the Projects API refuses to start when the file is unsafe. On Windows it checks the owner and DACL of the open file and of every folder above it up to the drive root, and fails closed: the owner must be the service's account, SYSTEM, Administrators or TrustedInstaller, nobody else may change the file, and nobody else may delete, rename or replace what a folder above it holds (being allowed only to create new entries is accepted). Set the folder's ACL and owner with `icacls` as shown in [docs/AGENT_GATEWAY_EXTERNAL_AGENTS.md](AGENT_GATEWAY_EXTERNAL_AGENTS.md#customers-agents-delegation), including `/setowner` for a folder or file created from a prompt that was not elevated. ACE flags that are not exact SDDL flag tokens are now refused, here and in the Windows private-file check; Windows' own SDDL conversion never writes such flags. On Linux and macOS the file and every directory above it must be owned by the service's user or root, and no directory above it may be writable by its group or other users unless it is sticky. Under WSL, keep the file on the Linux file system.
- Delegation ceilings and grants refuse more capability names as money words (F-1): the match now drops case, width, accents and separators, reads look-alike digits as letters, splits camel case and covers more words and languages. The word list is not the boundary: a customer's agent can only ever be given the capabilities in `CUSTOMER_FACING`, which stays the hard guard.
- Stripe refunds through `run_test_mission` and `run_acceptance` go through the kernel's financial path. Set `AGENTIC_OS_REFUND_PIN_STORE` or `AGENTIC_OS_AUTHORITY_DB`, run `initialise_refund_state()` once to create the refund state, and pass a mission id and an approval record. Without them a refund is refused, and a refund through the adapter registry from any adapter other than the hardened Stripe one sends nothing (`provider_not_hardened`).

Nothing in the logs or ledgers is migrated. Business keys, delegation and the sealing keyring are new, so no earlier record needs converting.

## From 0.8.3 to 0.8.4

Deal closing takes explicit class grants, and compensation read-backs are held to the step's approval (the v0.8.4 entry in [CHANGELOG.md](../CHANGELOG.md) lists every change). Before you replace the code or the image:

- Code that builds a Close Plan mission passes `grants` to `to_mission_spec`, `handoff` and `authorize`: only the class tokens `deal_closing:research`, `deal_closing:drafting`, `deal_closing:external_communication`, `deal_closing:negotiation` and `deal_closing:binding_commitment`. Missing grants no longer become `["*"]`; they are refused.
- Submit with `submit_spec(spec, runtime, bind=...)`, one bound capability per step. Each bound capability and its undo declare exactly its class permission. The runtime's `create_mission` must accept `allowed_capabilities`.
- Set `AGENTIC_OS_APPROVAL_SECRET` wherever deal-closing specs are submitted; without it nothing is submitted. When you rotate it, set the previous value in `AGENTIC_OS_DEAL_CLOSING_PREVIOUS_SECRET` until the missions signed with it have ended ([docs/SECRETS.md](SECRETS.md)).
- Pass an `AuthenticatedPrincipal` (`principal=`) to `submit_spec`, `advance_spec` and `handoff`. A delegated or retried spec needs its original submitted or registered (`register_original`) by the owner first.
- A compensation read-back that the step's `approval:` constraints, `approval_required` or `MissionPolicy` would put before a person is now refused (`probe_requires_approval`) and left to a person, instead of running unattended. An undo of an external-communication or negotiation step can be read back by a read-only capability that declares the step's class permission.

Nothing in the logs is migrated. A dispatch snapshot from 0.8.2 or 0.8.3 that names a grant twice is read as its set, so those missions keep their undo.

## From 0.8.2 to 0.8.3

Mission grants fail closed (the v0.8.3 entry in [CHANGELOG.md](../CHANGELOG.md) lists every change). Before you replace the code or the image:

- Every `POST /missions` with the admin/control credential names `policy_refs`; a tenant's mission permissions are in its `policy_refs` in `AGENTIC_OS_TENANT_LIMITS`.
- Code that creates missions passes explicit `policy_refs` (no `"*"`, no default); `MissionRuntimeLauncher` takes `policy_refs=[...]`.
- Set `AGENTIC_OS_MISSION_GRANTS_GATEWAY`, `AGENTIC_OS_MISSION_GRANTS_INBOUND` and `AGENTIC_OS_MISSION_GRANTS_SIDEKICK_CONFIRMED` (and optionally `AGENTIC_OS_MISSION_GRANTS_SIDEKICK`) where those paths are used.
- Never set `AGENTIC_OS_DEV_WILDCARD_GRANTS` in a deployment: in the production profile or a packaged build it stops the runtime at startup.
- A compensation's `verify` and `preconditions` read-backs need the mission's grants too (and a place in `allowed_capabilities` when one is set), or the read-back is refused and the undo is left unverified or not sent. A read-back is judged by the grants recorded when its forward step was dispatched, so granting its permission helps only steps dispatched after the grant; a refusal for a step already dispatched can only be acknowledged.
- A read-back that declares no permission now requires `capability:<name>` in the mission's grants, like any capability that declares none. A read-back registered `approval_required`, or gated by the mission's `approval:` constraints or `MissionPolicy`, is refused rather than run without its approval.
- Missions in flight from 0.8.2 or 0.8.3 whose dispatch snapshots name a grant twice keep their undo: a repeated grant is read once.

Nothing in the logs is migrated. Missions in flight at the upgrade continue; an undo of a step they dispatched before the upgrade has no recorded grants and is left to a person ([docs/MISSION_EXECUTION.md](MISSION_EXECUTION.md#mission-grants)).

## From 0.8.1 to 0.8.2

Replace the code or the image; nothing is migrated and nothing behaves differently. v0.8.2 changes release tooling only.

## From 0.8.0 to 0.8.1

Replace the code or the image; nothing is migrated. Answers from documents are on in 0.8.1 and carry resolved contract figures; set
`AGENTIC_OS_DOCUMENT_ANSWERS=0` to keep them off. The contract-figure index is written in the same pass that indexes a registered folder's passages. From any
other version, follow the sections below for `v0.8.0` first.

## From 0.7

Nothing has to be accepted, adopted or migrated: `v0.8.0` opens the logs and stores `v0.7.0`, `v0.8.0rc1` and `v0.8.0rc2` wrote. Back up as in
[1. Back up first](#1-back-up-first), read [Credential isolation](#credential-isolation-from-080rc2) and set what it names, replace the
code or the image, and start it. Those two sections, and [5. Going back](#5-going-back), are the parts of the rest of this page that also
apply to you.

To go back to `v0.7.0`, restore the backup ([5. Going back](#5-going-back)), and know what that does:
* `v0.7.0` opens the logs `v0.8.0` wrote, including its `ReplayAuthorizationWithdrawn` events (written when a resume fails, and when a
  resume is asked for again after the owner's envelope was revoked or expired). But it cannot decide a mission rebuilt from the log:
  approving one answers 403 and it has no resume route. That holds on the restored backup too, for every mission still in flight.
* Restoring the backup undoes what `v0.8.0` recorded, not what it did: a mission that finished on `v0.8.0` is waiting again in the
  restored log, though its steps already took effect in the connected systems. Check those systems before anyone decides it again.

What changes from `v0.7.0` (the first three items came with `v0.8.0rc1`, the last two with `v0.8.0rc2`; from `v0.8.0rc2`, only the way names are compared in the last item is new):

* **Missions rebuilt from the log can be resumed over HTTP.** In `v0.7.0` a mission that was waiting for an approval at a restart stayed
  read-only: approving it answered 403 and there was no route to resume it. Now `POST /missions/<id>/resume`, with the credential that may
  approve it (the admin credential names the mission's tenant: `{"tenant": "<tenant>"}`), resumes it; then approve or reject it as before.
  The owner's envelope is read again first, and a step that was sent with no recorded outcome waits for reconciliation and is never sent
  again. A mission that had finished is still listed by `GET /missions` with its state after a restart; only `GET /missions/<id>` answers
  404 for it. Details: section 4 and `docs/CONTAINER_IMAGES.md` ("After a
  restart or a `helm upgrade`").
* **`keepassxc-cli`, the LibreOffice engine (`soffice`) and the capability-inventory probe get an allowlisted environment**, not a copy of
  the parent's. If one of them needed a variable of yours (for example a font or Java setting for LibreOffice), name it in
  `AGENTIC_OS_CHILD_ENV_SOFFICE` or `AGENTIC_OS_CHILD_ENV_KEEPASSXC` (names only, comma- or space-separated). Credential, socket and
  code-injection names stay refused, and a refused name stops the launch with an error that names the setting. A Flatpak `keepassxc-cli`
  no longer works; use a native one (`KEEPASSXC_CLI`). An allowlist is not isolation: see "What a child process inherits" in
  [SECRETS.md](SECRETS.md).
* **An OAuth client's own name is shown as such**: quoted, marked "self-chosen name" and followed by its connection id, on approval cards,
  in "updated by" on application records and in Sidekick. Stored records, exports and `updated_by_id` keep the id. A script that compared
  the displayed `updated_by` or `requester_label` with a client's name has to compare the id instead.
* **Credentials no longer reach a process because they are in its environment** (new in `v0.8.0rc2`). Before starting it: an
  infra operator sets `AGENTIC_OS_INFRA_CREDENTIALS` (even to `none`), and whoever relied on an environment variable overriding a
  stored managed secret, on credentials in an app's `.env`, or on Windows User variables for the managed secrets reads
  [Credential isolation](#credential-isolation-from-080rc2) in section 4.
* **A local agent cannot be connected under a name another connected agent already has** (new in `v0.8.0rc2`; case, spacing,
  invisible characters and, from `v0.8.0`, letters that look alike across scripts are ignored when names are compared; a name with a
  word that mixes scripts, such as a Cyrillic letter inside a Latin word, is refused). Two agents that already share a name keep
  working and are shown with their id appended.

The rest of this page is for moving from **0.4**, **0.6** and the **desktop** build, apart from the three sections linked above, which
**0.7** needs too.

Statements are from runs with synthetic data on macOS (arm64) and local Docker, with each build's locked dependencies, from source
exports of the exact commits. Runs of the mission log and authority store, the install paths, the Projects server, the control plane,
the access rules and the container paths were made with commit `ebe68e01`; the remaining ones with `c078ffa2`, the same line before
the changes this page ships with. Anything not run is marked **(not tested)** or **(read from code)**.

Not covered by any run: Windows and Linux hosts, the signed desktop installers, the published image digests (images were built locally
from each tree), Kubernetes other than a local kind cluster, upgrading an installed Helm release in place, the DuckDB event backend,
real model providers and real connected applications.

## Do these first

0. **From 0.4, every event log has to be accepted once, with a command, before the new build uses it**, also when nothing is waiting:

   | You have | Until you accept the log | Steps |
   |---|---|---|
   | a Projects server with governed writes (`AGENTIC_OS_WRITES_DIR`) | the server does not start | [Projects server](#self-hosted-projects-server-agentic-os-projects-from-04) |
   | a Projects server with an audit log of agents' calls (`AGENT_GATEWAY_AUDIT_PATH`) | the server does not start | the same |
   | missions in a file (`MISSION_EVENT_LOG`, or `MISSION_EVENT_BACKEND=jsonl`) | the control plane starts; open missions are listed and held | [Missions of the control plane](#missions-of-the-control-plane-accept-the-old-log-once) |
   | missions on Postgres or DuckDB (from any older version) | the same | the same |

1. **Decide or cancel waiting mission approvals on the control plane before upgrading.** After a restart, a mission restored from the log
   has to be resumed (`POST /missions/<id>/resume`) before it can be approved or rejected (section 4). Rejecting is how a waiting request
   is cancelled.
2. **Decide or cancel everything else that is waiting** with the build you run now, including agent proposals on a Projects server.
3. **Back up** (section 1).

## 1. Back up first

Stop every process that uses the data, then copy all of it. Take the copy **before the new build starts for the first time**: the new
build adds records and files that an older build does not maintain.

| What | Where |
|---|---|
| Mission event log | the file in `MISSION_EVENT_LOG` (or `MISSION_EVENT_PATH`) and its `.anchor` if present; with Postgres, a database dump |
| Authority store | `AGENTIC_OS_AUTHORITY_DB`, plus `<db>.usage`, `<db>.chain`, and any `-wal` files |
| Used approvals | `AGENTIC_OS_REPLAY_DB` |
| Governed writes and applications | the whole `AGENTIC_OS_WRITES_DIR` |
| Permissions | the whole permissions folder **and** its key (`PERMISSIONS_KEY` or the key file; keep the key apart from the data) |
| Fleet approvals and profile | `AGENTIC_OS_HOME` (default `.agentic-os`) |
| Other files you configured | capture notes, dashboards, reconcile jobs, child agents, mission leases, audit logs, `agents.json` |
| Containers | every named volume (for the root compose file: `agentic_os_data`) |
| Desktop, macOS | `~/Library/Application Support/io.redevops.agentic-apps` |
| Desktop, Windows / Linux | `%LOCALAPPDATA%\io.redevops.agentic-apps` / `~/.local/state/io.redevops.agentic-apps` (read from code) |

Restoring such a copy and starting the older build on it was tested with the library-level stores, with the Docker volume of a Projects
server, and with a Postgres dump restored into an empty database (`v0.4.34` then decided each waiting mission once).

## 2. Before you upgrade

1. **Decide or cancel everything that is waiting**, with the build you run now. After the upgrade several kinds of waiting item behave
   differently (section 4).
2. **Reconcile actions with an unknown outcome**, if you can.
3. **If you have an authority database** (`AGENTIC_OS_AUTHORITY_DB`) written by **0.4**: check it for selectors the new grammar refuses
   (`**`, leading or trailing white space, a `..` path segment, control characters, an unclosed `[`, an empty pattern, more than 512
   characters). The new build opens such a database, but **an envelope whose current version has one of these grants nothing**: every
   decision for it is `authority_malformed` until a new version is issued (for an agent: reconnect it or issue it a new token). It can
   still be revoked, and no earlier version is used in its place. Other envelopes are not affected. A stored version that does not match
   its recorded digest is still refused as tampered, and then the whole database does not open. Stores written by **0.6** or the desktop
   build already refuse such selectors when they are written.

   Run this with the **new** build's Python, against a **copy** of the database, to see which envelopes are concerned:

   ```python
   import json, sqlite3, sys
   from agentic_os.mission.authority import AuthorityEnvelope

   db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
   rows = db.execute("SELECT mission_id, version, body FROM envelopes ORDER BY mission_id, version").fetchall()
   latest = {mission: version for mission, version, _ in rows}
   current = 0
   for mission, version, body in rows:
       try:
           AuthorityEnvelope.from_dict(json.loads(body))
       except Exception as e:
           is_current = latest[mission] == version
           current += is_current
           print(f"{mission} v{version} ({'current: grants nothing after the upgrade' if is_current else 'superseded: no effect'}): {e}")
   print(f"{current} envelope(s) will grant nothing until a new version is issued")
   sys.exit(1 if current else 0)
   ```

## 3. Installing the new code

| Path | Command | Result |
|---|---|---|
| clone + uv | update the checkout, then `uv sync` | works from **0.4** and **0.6** (tested by replacing the tree in place, not with `git pull`) |
| `pip install 'agentic-os[...] @ git+...'` from **0.4** or **0.6** | the same command with the new commit, with or without `--upgrade` | the new code replaces the old, and the installed version reads `0.8.0` |

Dependencies move from **0.4**: `runtime-contracts` v0.3.14 to v0.3.17, `discovery-runtime` v0.1.19 to v0.1.21,
`knowledge-frontier` v0.2.0 to v0.2.1, `redevops-connectors` v0.1.0 to v0.1.1.

The names of the `agentic-os` CLI commands are unchanged. A permissions store opens in both directions, and a grant revoked by the new
build stays revoked in the old one. A **0.6** permissions store holds fewer grants than a new one; tools added since then have no grant
until you add one (read from code).

## 4. What changes, and what you must do

### Mission service and control plane (`/missions`)

* **A mission restored from the log after a restart is read-only until a person resumes it.** Approving it first answers
  `403 mission was reconstructed from the log; resuming it needs a resume authorization`. Resume it with `POST /missions/<id>/resume`
  and the credential that may approve it (the admin credential names the mission's tenant: `{"tenant": "<tenant>"}`); then approve or
  reject it as before. `docs/CONTAINER_IMAGES.md` ("After a restart or a `helm upgrade`") describes the answer, the refusals and the
  steps that wait for reconciliation.
  * The read-only state was tested over HTTP: missions waiting when you upgrade (from **0.4** and from the desktop line's code), and a
    mission created by the new build and still waiting at its next restart. The resume route was tested on missions rebuilt by the same build.
  * A mission created and decided within the same running process is not affected.
  * If you run your own launcher, `agentic_os.mission.service.mount(app, runtime=..., service_resume=ServiceResume(...))` resumes
    missions without a person (read from code).
  * From **0.4** only: going back to the old build lets you decide them.
* Nothing is written to the log by starting the new build. Waiting missions stay waiting. All built-in templates and the constraint,
  budget, tenant, principal and named-policy variants rebuilt without plan divergence. A changed operator registry can still cause a
  refused or quarantined mission (not tested).

### Python embedders of `MissionRuntime`

* A rebuilt mission needs `grant_resume(...)` before `approve`, `run` or `resume`.
* `approve`, `reject`, `suspend`, `resume`, `reconcile_node` and `compensate` take an authenticated `principal`. A free-text `actor` is
  refused (`PrincipalRequired`) unless the runtime declares a test policy that allows anonymous operators. The `approve` case was run;
  the others are read from code.
* A side-effecting step needs an authority envelope, or outside production an explicit `AuthorityTestPolicy`. **From 0.4, in a runtime
  with neither, approving an old waiting request records the approval and then fails the mission** (`ExecutionAuthorityRefused`). The
  approved action does not run and the request cannot be decided again.
* **From 0.4:** an approval that was recorded but whose action had not yet started is not honoured. The mission records
  `ApprovalNotHonoured` and asks again.
* An action that was dispatched and never answered is not sent again. After a resume grant it parks for reconciliation.
* The Postgres event backend keeps its data across upgrade, but **its missions do not run until you accept the log** (next section).

### Missions of the control plane: accept the old log once

With the root compose file and the published images. `LOG` is `--log /data/missions.jsonl` for a file log (the path in `MISSION_EVENT_LOG`), or
`--postgres` for Postgres (`MISSION_EVENT_DSN` is read from the service's settings). Add your `-f` and `--env-file` options to each command.

```sh
docker compose stop control-plane                                                      # and everything else that uses the log
docker compose run --rm --no-deps --user 0 -v "$PWD:/backup" control-plane tar czf /backup/data.tgz -C /data .     # Postgres: also pg_dump
# set the new image, then:
docker compose run --rm --no-deps --user 0 control-plane chown -R 10001:10001 /data    # a volume from 0.4 belongs to root
docker compose run --rm --no-deps control-plane agentic-os ledger adopt-checkpoint $LOG                     # shows the log; no record is changed
docker compose run --rm --no-deps control-plane agentic-os ledger adopt-checkpoint $LOG --confirm <the SHA-256 it showed> --by "Your Name"
docker compose up -d control-plane
```

Run with logs made by `v0.4.34`, one in a file and one on PostgreSQL 16: the waiting mission was held before, and restored with its request
still waiting afterwards. The published `v0.4.34` runtime image has no Postgres driver, so an operator who ran it on Postgres built their own
image; the Postgres run used `v0.4.34` with `psycopg[binary]` added.

The runtime image contains the Postgres and DuckDB drivers (`0.7.0rc1` and older did not: there, `/missions` answered 404). **An event log that cannot be opened**,
for example a database that is not reachable when the control plane starts, is now in the server's log, and `/health` answers 503 until the
control plane is restarted with a log it can open.

### Missions on Postgres or DuckDB

A mission is now replayed, resumed, approved, reconciled, compensated or dispatched only from an event store that proves its log is
complete and unmodified. The JSONL log, the Postgres backend and the DuckDB backend all do. A Postgres table or DuckDB file **written by an
older version has no hash chain and no anchor**, so it is readable and nothing else until you accept it. This applies if you set
`MISSION_EVENT_BACKEND=postgres` or `duckdb`, or construct `PostgresEventStore` or `DuckDBEventStore`. A new database needs nothing.

1. Upgrade. Opening the log adds empty columns (`prev`, `hash`; on DuckDB also `chained`), and on Postgres a table, `events_anchor`. No record is changed, and the
   old version can still write, so you can go back at this point. Missions are listed with the reason they are held.
2. Stop every service that uses the log, of either version (the command cannot see a Postgres service of an older version), and back the
   database up.
3. Look at what you would be trusting, then accept it:

```sh
MISSION_EVENT_DSN=... agentic-os ledger adopt-checkpoint --postgres          # Postgres, without containers: shows the log; no record is changed
agentic-os ledger adopt-checkpoint --log /path/to/events.duckdb              # DuckDB: the same
agentic-os ledger adopt-checkpoint ... --confirm <the SHA-256 it showed> --by "Your Name"
```

4. Start the new version. Open missions and waiting approvals are restored from the same records, under the same rules as after any restart.

Accepting appends one record that names you and writes the anchor. Old records are not rewritten and get no hash; from then on a change to
them is noticed. Run with a log made by `v0.4.34` on each backend (PostgreSQL 16): refused before, accepted once, the mission restored with its
request still waiting, and a write by `v0.4.34` refused afterwards. The command cannot tell whether records were changed or removed *before* you accepted the log.

* **After that an older version cannot write to the log**: the database refuses its rows with an error that says so. It can still read.
  Its decisions fail with an internal error (HTTP 500) and change nothing; its server log names the constraint below.
  Removing that rule to go back (Postgres: the constraint `events_row_has_no_hash_upgrade_agentic_os`) is one-way: rows written without a
  hash make the new version refuse the log, and only a backup brings it back.
* DuckDB keeps its anchor in a second file, `<database>.anchor`. Keep, move and back up the two together. If the process did not stop cleanly
  there is a third, `<database>.wal`, which holds the newest records: copy it too, and never delete it. A copy without it is refused as truncated.
* **Older records put back together with their older anchor are not noticed**, on either backend and with or without a key: a restored
  backup, or the last records deleted and an earlier copy of the anchor put back. To notice that, keep a copy of the anchor somewhere the log's
  writer cannot change.
* Anyone who can write both the
  records and the anchor can rewrite both, unless `AGENTIC_OS_ANCHOR_KEY` is set. Set it, the same on every instance, before
  the first record or before accepting the log: an anchor made without the key is refused once there is one.
* Several instances can write to one Postgres log. **Nothing decides which instance runs a mission**: run a mission from one at a time.
* A process keeps the log's records in memory, as with a JSONL log.
* A log that is edited, shortened or loses its anchor is refused, not repaired: restore a backup.

For the JSONL log (`MISSION_EVENT_BACKEND=jsonl`, `MISSION_EVENT_PATH`):

* Do not point `MISSION_EVENT_PATH` at your DuckDB file. A file that is not a JSONL log is refused and left unchanged.
* The log has a second file beside it, `<log>.anchor`. Keep, move and back up the two together.
* `build_production_runtime` refuses to start when the path is missing, the directory does not exist or cannot be written, the log
  disagrees with its anchor, or the log has records but no anchor. For the last case, after checking the log:
  `EventStore(path, strict=False).reanchor()`.
* These settings choose the event log only. The requirements of `AGENTIC_OS_PROFILE=production` are unchanged.

Also refused now: your own event store, or a wrapper around one, without `check_integrity` (a wrapper must forward the wrapped store's
check); a file log opened with `EventStore(..., anchor=False)`; and governed install, local-AI install, an uninstall that reads what to
remove from the log, and the goal loop, on any of these stores. A **decision** is not recorded on such a store either: install and
local-AI install approvals, the goal loop's escalation decisions and limit raises, and a policy change that grants more. What is still
recorded without proof: requests for an install, suspending or cancelling a mission, and revoking or tightening a policy (stopping
something is never refused for lack of proof).

### Event logs without a checkpoint (anchor)

A file event log (`<log>`) has a small second file, `<log>.anchor`, that says how many records it held and what they hashed to, so that
records cut off its end are noticed. **A log that holds records and has no anchor is no longer trusted.** Before, the first write to it
made an anchor over the log as it stood, which made a cut-off log and a deleted anchor invisible. Now such a log opens for reading,
proves nothing, and takes no write (the reason says so, and how to accept it). This holds for every opener: the control plane
(`MISSION_EVENT_LOG`, the pilot service), `MISSION_EVENT_BACKEND=jsonl`, AOS-DD, the revenue and billing mission logs, the agent gateway
and operator-invoke audit logs, and the approval ledger. A missing, damaged or disagreeing anchor also stops every later write, in the
process that used it and after a restart.

| You ran | Your event logs | After the upgrade |
|---|---|---|
| **0.4** (`v0.4.34` and older) | a hash chain, **no anchor** | **every such file log is refused** until you adopt it (below) |
| **0.6** (`v0.6.x` tags and images), desktop `r0prime-v0.1.8` | a chain and an anchor, written after every append | not refused. Refused only if the anchor was deleted, or could not be written (a read-only folder, a full disk) |

Refused means: missions in it are listed with the reason and are not restored, nothing is replayed, resumed, approved, reconciled,
compensated or sent, and no write is made. At start the control plane lists them; the approval ledger refuses decisions and proposals with
a 503 (the desktop app and the Projects container do not start, nor does a Projects server whose gateway audit log is refused). In the control plane's API such a mission is **unavailable, not missing**: `GET /missions` answers 200 and lists it with an
`unavailable` reason (missions that had finished are listed with their states); `GET /missions/<id>` (and `/events`, `/explain`),
`/approve` and `POST /missions` answer `409` with the reason and the command; and `GET /inbox` lists it with `kind: "unavailable"` and the
reason, because a person may be waiting on it. A caller restricted to one tenant sees only its own tenant's
missions, as before.

**Adopting a log that never had an anchor.** Run, with everything that uses the log stopped:

```sh
agentic-os ledger adopt-checkpoint --log /path/to/events.jsonl                       # any other event log: shows what would be trusted
agentic-os ledger adopt-checkpoint --writes-dir "$AGENTIC_OS_WRITES_DIR"            # the approval ledger (also compares it with the list)
agentic-os ledger adopt-checkpoint ... --confirm <the SHA-256 it showed> --by "Your Name"
```

The refusal names the command for the log it is about. **The approval ledger (`events.jsonl` beside `requests.sqlite`) is adopted only with
`--writes-dir`** (the desktop app: `redevops-sidecar records adopt-checkpoint`): `--log` on that file is refused, because it would skip the
comparison with the list of requests and the checkpoint it leaves cannot be replaced afterwards.

**A log whose last line a crash tore** (a write that was cut off: the line has no end) is adopted too. The unfinished line was never
acknowledged and is not counted; adoption sets it aside, exactly as the desktop start check does: a copy of the whole file is kept first, as
`events.jsonl.unfinished-<digest>` next to the log, and the command says so. No complete record is dropped (a last record that is whole but
lacks its newline is a record and stays). If the copy cannot be kept, nothing is changed. Any other damaged line (a line that is not a record,
a blank line, a gap in the numbering, a record whose hash does not match) is refused with its line number; the command repairs nothing:
restore the log from a backup taken before the damage, or keep a copy and correct that line by hand, then run it again.

**Stop the service first, always.** The command refuses while a running service has announced that it uses the log, but that
announcement is a marker in the user's temporary folder: a service on another computer, under another user, in a container with its own
temporary folder, or under systemd `PrivateTmp` is not seen. Adopting a log under a service that is not seen lets that service start
accepting decisions on it without a restart. Stop everything that uses the log, whether or not the command says it saw one.

It checks the chain, the numbering and (for the approval ledger) the agreement with the list, and changes nothing without `--confirm`.
**It cannot tell a log that never had an anchor from one whose anchor was deleted, and it cannot tell whether records were cut from the
end: running it is you vouching for the log.** It refuses if any anchor file exists, if anything disagrees, or if a running service has
announced that it uses the log. The checkpoint is made ready before the adoption record is written, so if it cannot be written nothing
changes; if the record is written and the checkpoint is not, it says so, and running it again writes only the checkpoint. Tried on macOS
with synthetic data, with logs made by the published `v0.4.34` (a control-plane mission log and an approval ledger with a waiting
request: refused before, adopted once, the mission restored, the request still waiting and carried out when a person approved it) and by
`v0.6.0` (accepted as it was; refused, then adopted, once its anchor was deleted).

Two deployments need a change besides adopting: a log mounted into a container **as a single file** (or kept in a read-only folder) has
nowhere to write its anchor, so it is refused. Mount the folder, or give the store an `anchor_path` in a writable place.

**The proof now covers the whole log.** Each record's hash covers its mission id, so a check of one mission's records misses a mission
whose trailing records were given another id. The check now recomputes every record of the log (once; later checks cost only the records
added). On a synthetic 100,000-record log (51 MB) the first check in a process takes about 0.25 s, a check after that about 0.04 ms, and
a full recomputation at every dispatch would cost about 0.26 s each. One damaged mission now stops every mission in that log.

### The authority usage ledger (`<AGENTIC_OS_AUTHORITY_DB>.usage`)

A write an agent makes through the gateway with an idempotency key is now refused once it has executed, also after a restart and from
another process. What was executed is recorded in the usage ledger, the file beside the authority database. **Keep, move, back up and
restore the two together.**

* Nothing to do for a new installation or an upgrade. The first start records in the authority database which ledger belongs to it, and
  writes made before the upgrade are recognised. **The ledger must be in place at that first start**: one that is missing then cannot be
  told from one that never existed.
* If the ledger is later missing, empty, or another installation's, writes with an idempotency key are refused
  (`authority:ledger_replaced`; the log says so at start). Reads still work. Stop the service and restore the file.
* If it cannot be restored, check in the connected applications what was already done, then accept the loss:

  ```sh
  python -m agentic_os.mission.reconcile --db "$AGENTIC_OS_AUTHORITY_DB" accept-ledger --by "Your Name" --reason "why it was lost"
  ```

  Who and why are recorded in the authority log. **Writes the lost ledger recorded can then be sent again**, and used-up limits start from zero.
* An **older copy** of the same ledger, or one that rows were deleted from, is not noticed: writes it no longer records can be sent again.
* The check covers writes through the agent gateway. Missions have their own log and are not stopped by it.
* Going back to an older build removes the protection while that build runs. Writes it completes are recognised after upgrading again. An old
  and a new build running at the same time can both send the same write.

### HTTP operators (`POST /invoke`), from 0.4

* With a control token alone, a side-effecting capability now answers `403 execution authorization required`. Read-only capabilities are
  unchanged.
* `AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS=1` reaches read-only capabilities only; a side-effecting call answers 401.
* `AGENTIC_OS_ALLOW_UNAPPROVED_INVOKE` is ignored.

See [SECURITY_MODEL.md](SECURITY_MODEL.md) for the identity, authority and approval a call now needs.

### Self-hosted Projects server (`agentic-os-projects`), from 0.4

**Upgrading a container, in order.** `VOLUME` is the volume that holds the server's state, mounted at `/state`; `IMAGE` is the new image. Use
the paths your server has in `AGENTIC_OS_WRITES_DIR` and `AGENT_GATEWAY_AUDIT_PATH`; leave out a log you do not have. If you set
`AGENTIC_OS_ANCHOR_KEY`, pass it to the `adopt-checkpoint` commands too.

```sh
# 1. decide or reject what is waiting, then stop and remove the old container
# 2. back up
docker run --rm --user 0 -v $VOLUME:/state -v "$PWD:/backup" $IMAGE tar czf /backup/projects-state.tgz -C /state .
# 3. the new image runs as uid 10001; a volume from 0.4 belongs to root
docker run --rm --user 0 -v $VOLUME:/state $IMAGE chown -R 10001:10001 /state
# 4. look at each old log: this changes nothing
docker run --rm -v $VOLUME:/state $IMAGE agentic-os ledger adopt-checkpoint --writes-dir /state/writes
docker run --rm -v $VOLUME:/state $IMAGE agentic-os ledger adopt-checkpoint --log /state/gateway-audit.jsonl
# 5. accept each one: the same command with the SHA-256 it showed
docker run --rm -v $VOLUME:/state $IMAGE agentic-os ledger adopt-checkpoint --writes-dir /state/writes --confirm <SHA-256> --by "Your Name"
docker run --rm -v $VOLUME:/state $IMAGE agentic-os ledger adopt-checkpoint --log /state/gateway-audit.jsonl --confirm <SHA-256> --by "Your Name"
# 6. start the new image with your settings and AGENTIC_OS_PROFILE; behind your own sign-in also AGENTIC_OS_LOCAL_CAPABILITY=off (below)
```

To go back, restore `projects-state.tgz` into an empty volume and start the old image. Both directions were run on a volume written by the
published `v0.4.34` image, with nothing waiting.

* A server with a log that was not accepted **does not start**, and names every such log and its command. While it runs, an agent's call is
  refused **before anything is done** if its audit record could not be written (`audit_unavailable`; `/healthz` answers 503). After the log is
  repaired, the same call with the same idempotency key works. If the log fails after that check, while a call is running, the call's true
  result is returned and its record is **held in memory** until it can be written, before any other call runs. **A restart loses it, and accepting
  a log needs a restart**: the server's own log then has the only copy, in the line "ran, and its audit record could not be written". Keep that line. It
  shows the idempotency key as a short SHA-256 digest, so that lines about the same key can be matched; it is not a way to hide the key, and
  a key that can be guessed can be found from it.
* **Every API route, including health and the agent gateway, answers 401** until a browser session is opened with the one-time link that
  is printed at start. Scripts stop working, and so do **agent tokens from `AGENT_GATEWAY_AGENTS_FILE` and the shared `AGENT_GATEWAY_TOKEN`**.
  With this sign-in gate on, connect each agent again on the Agents screen (needs `AGENTIC_OS_LOCAL_AGENTS_DIR`). With it off, the old tokens
  keep working. The gate accepts requests only on the port the server listens on: publish that port under the same number (`PROJECTS_PORT`).
* For a hosted server behind your own authentication, set `AGENTIC_OS_LOCAL_CAPABILITY=off`. With the gate off the server states nothing
  about what is in front of it, and the access rules of the write routes are enforced. Set `AGENTIC_OS_BEHIND_PROXY=1` (or
  `FORWARDED_ALLOW_IPS`) when a proxy or tunnel forwards to it. `AGENTIC_OS_BEHIND_PROXY=0` states that nothing forwards to it; on a
  loopback bind outside the production profile that makes the rules advisory, so set it only if it is true. With
  `AGENTIC_OS_BEHIND_PROXY=1`, the access rules matched `v0.4.34` for the requests tried.
* **Decide or reject what is waiting before you upgrade.** If you did not, nothing is lost and nothing is decided: an application install
  that `v0.4.34` left waiting was still waiting after the ledger was accepted, and was carried out once a person approved it.
* Accepting a log is you vouching for it: the command cannot tell a log that never had a checkpoint from one whose checkpoint was deleted
  ([details](APPROVAL_STORE_RECOVERY.md#a-ledger-that-never-had-a-checkpoint)). It approves and runs nothing.
* Outside a container, run the same `agentic-os` commands as the user the server runs as. A source install that is started without
  `AGENTIC_OS_PACKAGED=1` starts with an old approval ledger and refuses decisions and new proposals with a 503 until it is accepted.
* Installed applications and their records carry over. At a later start the server may add one `RequestListed` record per waiting request.

### Containers

How to run the published images, with their settings: [CONTAINER_IMAGES.md](CONTAINER_IMAGES.md).

* **`AGENTIC_OS_PROFILE` is required** by the images built from the new tree (`Dockerfile` and `Dockerfile.projects`); they exit at start
  without it. Images built from **0.6** did not ask.
* The root `docker-compose.yml` takes it from you and has no default: every `docker compose` command on that file stops until it is
  set in `.env`, in your env file (`--env-file`) or in the shell. Use `production` for anything that acts on real systems, with
  `AGENTIC_OS_AUTHORITY_DB=/data/authority.db` and `AGENTIC_OS_REPLAY_DB=/data/replay.db`; or `development` for an evaluation. Both
  were started from an empty volume. If you added the profile with an override file before, keep or drop it, but set the variable.
* `deploy/docker-compose.yml` (the stand-in fleet demo) does not pass the profile through; add it with an override file (read from
  code).
* The new image runs as uid 10001. A volume written by a **0.4** (root) container fails with `PermissionError ... grants.enc`. Re-own it
  once, with the stack stopped:

  ```sh
  docker compose run --rm --no-deps --user 0 control-plane chown -R 10001:10001 /data
  ```

  After that, grants and fleet approvals were intact and a waiting fleet approval could be decided once (`development` profile).
* The root compose file now publishes on `127.0.0.1` only; set `AOS_BIND_ADDR` to expose it (read from the compose file).
* `deploy/apps/compose.yml` now uses compose profiles. **A plain `docker compose up -d` manages only `caddy`, `projects` and
  `projects-console`.** Use `docker compose --profile '*' up -d` (or name your profiles), and the same for `down`, or containers from the
  old file may keep running unchanged (listing tested; the running stack was not).
* `deploy/apps` and `deploy/sidekick-devops` no longer have default passwords: follow "Upgrading an existing install" in
  [deploy/apps/README.md](../deploy/apps/README.md) (**not tested**).

### Projects container, from `0.7.0rc1`: copy "Your context" first

`0.7.0rc1` kept "Your context" and the model authorizations in the container's home folder. They are lost when that container is removed.
The new image keeps them in `context` beside the authority database. With the old container (`OLD`) stopped and **not yet removed**, and its
state volume (`VOLUME`) mounted at `/state`:

```sh
docker cp OLD:/home/app/.local/share/io.redevops.agentic-apps/context ./context
docker run --rm --user 0 -v VOLUME:/state -v "$PWD/context:/old:ro" IMAGE sh -c 'mkdir -p -m 700 /state/context && cp -n /old/* /state/context/; chown -R 10001:10001 /state/context'
```

`docker cp` fails if nothing was saved there; then there is nothing to copy. `IMAGE` is the new image. Do this before its first start: a file that is
already in `/state/context` is not replaced.

### Projects server with the one-time link: which applications and proposals you see

You see those of the tenant `local` and of the server's own tenant (`PROJECTS_TENANT`, else `default`). Decide the waiting proposals of any other
tenant before you upgrade, or with `AGENTIC_OS_LOCAL_CAPABILITY=off` and that tenant's approver credential. If you installed an application again on
`0.7.0rc1`, both copies are listed; the older one has its tenant after its name. Only you can use the older copy, and it cannot be
updated: move what you need into the newer one.

### Kubernetes (Helm)

Both charts take the security profile from you, with no default: without it the chart does not render. Each was installed from this
tree into a local kind cluster with locally built images; **upgrading an installed release was not tested**.

* **Runtime chart** (`deploy/reference-system/redevops-runtime`): set `runtime.profile`. `production` also sets
  `AGENTIC_OS_AUTHORITY_DB` and `AGENTIC_OS_REPLAY_DB` to files on the ledger volume, so `runtime.mission.ledger.persistent` must stay
  `true`; `development` is an evaluation without the production requirements. Both started and answered `/health`.
* **Sidekick chart** (`deploy/sidekick-devops/helm`): set `profile=development`. `production` is refused: this server wires no
  authority store, so it does not start under that profile, with the chart or with its compose file.
* If you set `AGENTIC_OS_PROFILE` on a deployment by hand (`kubectl set env`), set the chart value instead.
* Coming from chart 0.3.x there are further breaking changes: see "Upgrading from chart 0.3.x" in the
  [chart README](../deploy/reference-system/redevops-runtime/README.md).

### Desktop, from `r0prime-v0.1.8`

Tested from source with the packaged entry point, not with an installer.

* Waiting approvals stay waiting and are decided once. Applications, records, notes, saved dashboard views and connected agents carry over.
* The first start adds one `RequestListed` record for each waiting request.
* **A model address set by configuration no longer receives what you type** until you authorize that address in the app.
* Folders registered in the old build are not known to the new one; register them again.

### Files the new build adds

`<event log>.anchor` (from the first append; the governed-writes approval ledger is not used without one, see above), `<authority db>.chain` and an `authority_log` table (when the authority store is first
opened), and new tables in the governed-writes database. A log written without an anchor opens as "unanchored".

### Credential isolation, from `0.8.0rc2`

Secrets no longer reach a process just because they are in the environment it was started from. What to configure:

- **Infra operator: set `AGENTIC_OS_INFRA_CREDENTIALS` once, even to `none`.** terraform and ansible no longer inherit the
  environment. While the setting is unset, the infra operator refuses to start a tool when the environment holds a
  credential the tool used to inherit, `SSH_AUTH_SOCK` included, which almost every interactive installation has. Set
  `NAME=reference` pairs, for example `AWS_SECRET_ACCESS_KEY=keepassxc:Redevops/aws-key`, or `=env:AWS_SECRET_ACCESS_KEY`
  to keep reading an exported value. ansible with your ssh agent needs `SSH_AUTH_SOCK=env:SSH_AUTH_SOCK`. A tool that reads
  its own credential files (`~/.aws/credentials`) needs `none`. The error names the setting to set (docs/SECRETS.md,
  "Credentials of the infra, sky and compliance operators").
- **Sky and compliance operators.** `sky` and the compliance scanner receive only the credentials named in
  `AGENTIC_OS_SKY_CREDENTIALS` and `AGENTIC_OS_COMPLIANCE_CREDENTIALS`, and a reference that cannot be read stops the
  launch. While the setting is unset they differ from infra:
  - `sky` refuses to start when the environment holds a cloud credential it used to inherit (credential-like `AWS_*`,
    `AZURE_*`, `ARM_*`, `GOOGLE_*`, `OCI_*`, `RUNPOD_*`, `LAMBDA_*` and the other clouds SkyPilot supports). `SSH_AUTH_SOCK`
    alone does not stop it; it is not passed either.
  - the compliance scanner never refuses for an unset setting: it runs with no inherited credential. Name a credential
    only if your scan script uses one.
- **Managed secrets: the stored value wins.** For `AGENTIC_OS_APPROVAL_SECRET`, `TWENTY_APP_SECRET` and
  `OUTREACH_BASIC_AUTH`, a stored value (secrets file, then keyring, then Vault) now wins over an environment variable of
  the same name; a differing environment value is ignored and logged once, by name. The platform no longer exports these
  secrets into its own environment. A container with no secrets file uses the variable as before. A container with a
  persistent HOME keeps a value generated there earlier. To use the deployment's value, either delete the `NAME=` line
  from `~/.config/redevops/secrets.env` (or `$REDEVOPS_SECRETS_FILE`) and restart **with the deployment's variable set**
  (a start without it generates and stores a new value in operator-gate mode), or write the deployment's value into
  that file. `agentic-os secrets rotate NAME` does not apply the deployment's value: it stores a new random value,
  which then wins over the variable. `agentic-os secrets get` and `list` follow the same precedence: `list`
  shows `used=file|keyring|vault|env` and flags a differing environment variable. On Linux and macOS the shell-profile
  block of `init` still exports the secrets file into interactive shells.
- **Desktop.** The runtime sidecar receives only the variables the runtime's own code reads (model-provider keys, channel
  and gateway tokens, integration keys and URLs, Vault and secret-store settings), listed in
  `deploy/launcher/src-tauri/src/runtime_env_names.txt`, and none of the session's other variables. Anything else, such as
  a variable read only through a key reference (`key_ref = env:NAME`), goes in `AGENTIC_OS_SIDECAR_ENV`
  (deploy/launcher/README.md, "What the sidecar inherits").
- **App `.env` files.** Only the names in `apps/<app>/.env` that read as credentials (`*_API_KEY`, `*_TOKEN`,
  `*_PASSWORD`, `*_SECRET`, `*_PAT`, connection URLs, HMAC and JWT secrets, ...) are kept private: that app's own code
  reads them and they are no longer exported into the process environment; the names are logged once so you can move
  them to the secret store. A platform credential placed there (`OPENAI_API_KEY`, `OPERATOR_BASIC_AUTH`, ...) is
  therefore not taken from it any more: set it in the process environment or the secret store. Every other name in the
  file (a front-end URL, an account id, a path, a non-secret platform setting) is still set in the process environment
  when the environment does not already have it, as before.
- **Windows, managed secrets.** They are no longer written as User environment variables. The first start removes the
  ones earlier versions wrote, only where they hold the stored value; `agentic-os secrets migrate-env` does the same on
  demand and prints `removed`, `kept` (with the reason) or `failed` per secret (exit 1 on `failed`). Restart programs
  that were already running. A variable you set yourself with another value is kept and reported; remove it, or
  `rotate` refuses while it would override the new value.

## 5. Going back

**Restoring the backup from section 1 is the only way back that returns you to the old state.** Anything done after the upgrade is then
lost; check external systems for actions already performed so they are not repeated.

Running the older build on data the new build has used:

| Data | From 0.4 | From 0.6 / desktop |
|---|---|---|
| Mission log (JSONL; Postgres and DuckDB only until the log is accepted or written by the new build, after that read-only): read, decide waiting items once, including ones the new build created | works | works, but the desktop line's code itself cannot decide restored missions over HTTP |
| Governed writes, applications, records | works | desktop: works |
| Permissions store | works | works |
| Envelopes, revocations and used approvals written by the new build are honoured | yes | yes |
| New-build-only data (Your context) | not tested | desktop: ignored, and still there after upgrading again |
| Container volume | works with the root image; re-own it again before the next upgrade. Tested with a Projects volume and a control plane's file log: what the old build added was recognised after upgrading again, without accepting the log again | not tested |

**Not supported**

* **0.4: downgrade, change authority, upgrade again.** If the old build writes an envelope, a revocation or a tenant-wide revocation to an
  authority database that the new build has opened, the new build **refuses the whole store** afterwards. All three were reproduced.
  Issuing or revoking agent authority and creating child agents are such writes (read from code). Restore the backup instead.
* Relying on the new protections after going back. The older builds do not check the tail anchor or the authority chain, **0.4** does not
  require a resume authorization or an authenticated principal, and desktop `r0prime-v0.1.8` **sends questions to a configured model
  address again without asking**.
* Running an old and a new build on the same data at the same time (**not tested**).
