# Running the published container images

Two images are published for each release, for `linux/amd64` and `linux/arm64` (the community suite images are below):

| Image | What it runs | Port in the container |
|---|---|---|
| `ghcr.io/redevops-io/redevops-runtime:X.Y.Z` | the control plane (`agentic_os.control_plane`): fleet, permissions, missions | 8080 |
| `ghcr.io/redevops-io/redevops-projects:X.Y.Z` | the Projects UI and API (`agentic-os-projects`), behind a one-time sign-in link | 8787 (`PROJECTS_PORT`) |

`X.Y.Z` is the release you run, without the `v` (a release candidate is `X.Y.ZrcN`); the commands below take it from `VERSION`. Each
image runs as uid 10001 and **exits at start unless `AGENTIC_OS_PROFILE` is set**: `development` for an evaluation, or `production` for
anything that acts on real systems. The commands below were last run with the `0.8.0` images. To upgrade an existing installation,
follow [UPGRADING.md](UPGRADING.md) first.

```sh
VERSION=X.Y.Z    # the release you run, without the v
```

## The control plane (`redevops-runtime`)

The grant store needs a key, `PERMISSIONS_KEY`; without it the container exits at start. Create it once and keep the file outside any
repository (the key is not printed):

```sh
mkdir -m 700 keys
docker run --rm --user "$(id -u)" -v "$PWD/keys:/out" "ghcr.io/redevops-io/redevops-runtime:$VERSION" \
  agentic-os permissions key --env-file /out/permissions.env
```

Then start it with its state on a named volume:

```sh
docker run -d --name control-plane -p 127.0.0.1:8080:8080 \
  -e AGENTIC_OS_PROFILE=development \
  -e AGENTIC_OS_HOME=/data -e PERMISSIONS_DIR=/data/permissions \
  --env-file keys/permissions.env \
  -v agentic_os_data:/data \
  "ghcr.io/redevops-io/redevops-runtime:$VERSION"
curl http://127.0.0.1:8080/health
```

The fleet routes answer 503 until `AGENTIC_OS_CONTROL_TOKEN` or `AGENTIC_OS_API_KEY` is set. The root `docker-compose.yml` runs the same
server from source; its comments describe every setting.

### Missions under `production`

From 0.7.0 (`0.7.0rc2` and earlier do not start the mission service under `production`: `/missions` answers 404).

Under `production`, `/missions` needs three durable stores on the volume. If one is missing, the mission service does not start, `/missions`
answers 404, and the server's log names each missing variable. `/health`, the fleet and the permissions routes start either way.
- **Authority store:** `AGENTIC_OS_AUTHORITY_DB`, the owner's envelopes and what they have used.
- **Replay store:** `AGENTIC_OS_REPLAY_DB`, single-use approvals.
- **Mission event log**, one of:
  - `MISSION_EVENT_BACKEND=jsonl` or `duckdb` with `MISSION_EVENT_PATH`;
  - `MISSION_EVENT_BACKEND=postgres` with `MISSION_EVENT_DSN`;
  - the JSONL file in `MISSION_EVENT_LOG`.

```sh
TOKEN=$(openssl rand -hex 32)    # the admin token; keep it, the requests below use it
docker run -d --name control-plane -p 127.0.0.1:8080:8080 \
  -e AGENTIC_OS_PROFILE=production \
  -e AGENTIC_OS_HOME=/data -e PERMISSIONS_DIR=/data/permissions \
  -e AGENTIC_OS_AUTHORITY_DB=/data/authority.db -e AGENTIC_OS_REPLAY_DB=/data/replay.db \
  -e MISSION_EVENT_BACKEND=jsonl -e MISSION_EVENT_PATH=/data/missions.jsonl \
  -e AGENTIC_OS_CONTROL_TOKEN="$TOKEN" \
  --env-file keys/permissions.env \
  -v agentic_os_data:/data \
  "ghcr.io/redevops-io/redevops-runtime:$VERSION"
```

Nothing runs until the owner's envelope exists. Every step of a mission is checked against the envelope of whoever created it:
- the admin token (`AGENTIC_OS_CONTROL_TOKEN`) uses `<tenant>:admin`, and its `POST /missions` must name `tenant` and the
  mission's grants (`policy_refs`; there is no default grant and no `*`, see [Mission grants](MISSION_EXECUTION.md#mission-grants)) in the body;
- a tenant token from `AGENTIC_OS_TENANT_TOKENS` uses `<tenant>:requester:<tenant>`.

A tenant token also needs its tenant in `AGENTIC_OS_TENANT_LIMITS`: a tenant caller's grants and spend ceiling come only from there, and a
tenant with no entry gets no grants, so its missions end `failed` before any step (`MissionBlocked`, reason `no_permitted_plan`). Name
the grants its missions use (`<module>:<read|write>`, no wildcard) and a spend ceiling. For the onboarding missions below, add to the
`docker run` above:

```sh
  -e AGENTIC_OS_TENANT_TOKENS="acme=$TENANT_TOKEN" \
  -e AGENTIC_OS_TENANT_LIMITS='{"acme": {"policy_refs": ["billing:write", "support:write", "books:write", "compliance:write"], "budget_usd": 50}}' \
```

The envelope for that token is issued with `--principal-id requester:acme`.

Issue the envelope in the container, which already has `AGENTIC_OS_AUTHORITY_DB` (with Compose: `docker compose exec control-plane ...`):

```sh
docker exec control-plane agentic-os authority put-envelope --tenant acme --principal-id admin \
  --grant billing.create_subscription --grant support.send_onboarding --grant books.record_revenue --grant compliance.file_consent \
  --usd 50 --max-actions 200 --days 30
docker exec control-plane agentic-os authority list
curl -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"goal":"onboard a customer","template":"onboarding","tenant":"acme","policy_refs":["billing:write","support:write","books:write","compliance:write"]}' \
  http://127.0.0.1:8080/missions
```

The envelope holds exactly what the command states:
- the capabilities named by `--grant`; nothing by default. A pattern with no literal prefix before its first wildcard (`*.*`, `[a-z]*`), or one that matches every known capability, needs `--all-capabilities`;
- the highest risk tier that runs without an approval (`--max-tier`, default 1);
- a spend ceiling, an action ceiling and a lifetime of at most 366 days, all three required;
- no delegation.

A capability that always needs an approval (here `compliance.file_consent`) still waits for one: `POST /missions/<id>/approve`.
A `put-envelope` for a key that already has an envelope is refused unless `--replace` is given; it then says which version it replaces. `agentic-os authority revoke --tenant acme --principal-id admin` ends it,
and is permanent for that key. The Helm chart sets all three stores; its README has the `kubectl exec` form.

**After a restart or a `helm upgrade`.** Nothing that was already sent is sent again. Missions do not continue on their own:
- A mission that was **in flight** (for example **waiting for an approval**) is listed again with its state. It is read-only until a person
  resumes it: approving it first answers `403 mission was reconstructed from the log; resuming it needs a resume authorization`. From
  `0.8.0rc1`, resume it with the credential that may approve it (`0.7.0` has no resume route):

  ```sh
  curl -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
    -d '{"tenant":"acme"}' http://127.0.0.1:8080/missions/<id>/resume
  ```

  A tenant or approver credential resumes its own tenant's missions (a requester credential is refused where the tenant has an approver
  credential); the admin credential must name the mission's tenant (`"default"` for a mission created without one). The owner's envelope is
  read again first, and again on a repeat: a revoked or expired envelope refuses the resume (403) and nothing is sent. The resume lasts 15 minutes and is recorded in
  the mission log with the credential that asked (`ReplayAuthorized`, or `ReplayRefused` with the reason); it is not an approval, and
  approving still needs a credential that may approve. A mission waiting for an approval stays waiting; then `POST /missions/<id>/approve`
  works as before. A mission an operator paused stays paused; only the operator's resume control continues it. Any other mission continues
  at once; if that fails, the answer is 500, says whether a step was already sent, and the resume can be asked for again. The answer's `resume` field says what happens next: the
  approval it waits for, the steps not done yet, and the steps waiting for reconciliation. Sending the request again while the resume lasts
  grants nothing again: the answer says `"granted_now": false`. If the owner's envelope was revoked or expired in between, the repeat is
  refused (403) and the resume is withdrawn (`ReplayAuthorizationWithdrawn` in the mission log).
  - A step with a `NodeDispatched` event and no `NodeSucceeded` was sent and may have taken effect (for example, the service was stopped while
    the provider handled it). The resume never sends it again: it waits for reconciliation. Check it with the provider, then answer with
    `POST /missions/<id>/reconcile`.
  - **Do not create a new mission for the same work**: a new mission sends every step again, including the ones the stranded mission
    already performed (a second subscription, a second message). `GET /missions/<id>/events` (same token) answers a `timeline` with a
    `NodeSucceeded` event for each step that ran.
- A mission that had **finished** (succeeded, failed or cancelled) is still listed by `GET /missions` with its state, but
  `GET /missions/<id>` answers 404 for it. Its record stays in the event log.
- New missions run as before, and the envelope's ceilings keep counting what was already used.

## The Projects server (`redevops-projects`)

```sh
docker run -d --name projects -p 127.0.0.1:8787:8787 \
  -e AGENTIC_OS_PROFILE=production \
  -e AGENTIC_OS_REPLAY_DB=/state/replay.db -e AGENTIC_OS_AUTHORITY_DB=/state/authority.db \
  -v projects_state:/state \
  "ghcr.io/redevops-io/redevops-projects:$VERSION"
docker logs projects        # the one-time sign-in link, valid for 300 s
```

* `production` needs `AGENTIC_OS_REPLAY_DB` on the volume: without it the server stops with `ReplayProtectionNotDurable`.
  `AGENTIC_OS_AUTHORITY_DB` keeps the authority of connected agents. With `development` neither is required.
* Every API route, health included, answers 401 until a browser opens the one-time link printed at start. The page at `/` answers
  without it and is what the image's health check reads.
* **Publish the port under the same number it has in the container.** The server accepts only the `Host` values `127.0.0.1:<port>` and
  `localhost:<port>` of the port it listens on, and answers 400 to any other. To use another port, set `PROJECTS_PORT` to it and publish
  that same number (`-e PROJECTS_PORT=9000 -p 127.0.0.1:9000:9000`).
* To serve it under a host name, add each exact `Host` value, port included, to `PROJECTS_ALLOWED_HOSTS` (comma separated, for example
  `PROJECTS_ALLOWED_HOSTS=apps.example.com:8787`). The container listens on all interfaces and says so at start; it serves plain HTTP,
  so put TLS in front of it before you publish it beyond `127.0.0.1`.
* Approvals, applications, connected agents and the audit log of agents' calls are kept where you point them, on the same volume:
  `AGENTIC_OS_WRITES_DIR=/state/writes`, `AGENTIC_OS_APPS=1`, `AGENTIC_OS_LOCAL_AGENTS_DIR=/state/agents`,
  `AGENT_GATEWAY_AUDIT_PATH=/state/gateway-audit.jsonl`. With these the server started under `production`.
* Behind your own authentication instead of the one-time link: `AGENTIC_OS_LOCAL_CAPABILITY=off`, as described in
  [UPGRADING.md](UPGRADING.md#self-hosted-projects-server-agentic-os-projects-from-04).

## The community suite images (`rails-suite-<suite>`)

One image per domain suite of `agentic_os/suites.py`, built by `Dockerfile.suite` from this repository and its public dependencies
only (the kernel from the checkout, then only the chosen suite's apps), published for `linux/amd64` and `linux/arm64` by
`.github/workflows/oci-suite-release.yml` from a release tag, signed keyless and attested like the two images above:

| Image | Suite apps | Cores they act through |
|---|---|---|
| `ghcr.io/redevops-io/rails-suite-revenue` | agentic-crm, outreach-engine, market-radar, growth-assistant | ERPNext, Twenty, changedetection, Listmonk, Postiz |
| `ghcr.io/redevops-io/rails-suite-intelligence` | control-tower, growth-engine, market-radar | Metabase, Umami, changedetection |
| `ghcr.io/redevops-io/rails-suite-finance` | billing, books | Lago, ERPNext |
| `ghcr.io/redevops-io/rails-suite-customer-success` | support, guide, lifecycle | Chatwoot, Listmonk |
| `ghcr.io/redevops-io/rails-suite-content` | social-autopilot, growth-assistant | Postiz, ERPNext, Listmonk |
| `ghcr.io/redevops-io/rails-suite-security-compliance` | compliance, agentic-privacy, edge-sentinel | none required (CrowdSec, OpenSCAP optional) |

Each serves its apps on port 8300 (`/health`, `/suite`, `/m/<app>/capabilities`, `/m/<app>/invoke`). It exits at start unless
`AGENTIC_OS_PROFILE` and `AGENTIC_OS_PERMISSIONS` (`1` after `agentic-os permissions init`, or `off`) are set, and `/invoke` answers 503
until `AGENTIC_OS_CONTROL_TOKEN` is set (send it as `Authorization: Bearer <token>`). The cores' addresses and keys are the apps' own
settings (`TWENTY_URL`, `TWENTY_API_KEY`, `LAGO_API_URL`, `LAGO_API_KEY`, ...); `deploy/apps` runs every suite next to its cores.

```sh
docker build -f Dockerfile.suite --build-arg SUITE=finance -t rails-suite-finance .      # or pull the published image
docker run --rm -p 127.0.0.1:8303:8300 -e AGENTIC_OS_PROFILE=development -e AGENTIC_OS_PERMISSIONS=off \
  -e AGENTIC_OS_CONTROL_TOKEN="$(openssl rand -hex 24)" rails-suite-finance
```

`apps/video-ad` is in no suite: it needs a video engine that is not public. Three things keep it out of every suite image:
1. `agentic_os/suites.py` may hold only literal suite declarations. No statement there can add an app at import time,
   and no suite may list an excluded app.
2. `Dockerfile.suite.dockerignore` keeps `apps/video-ad`, and the kernel's capability manifest that names it, out of the
   suite build's context. Whatever code runs during the build, it cannot copy what is not there.
3. Before anything is pushed, the publish workflow lists every file of every layer of both platforms
   (`scripts/release/suite_image_apps.py`). The run fails if any path names `video-ad` or `video_ad`, or if `/app/apps`
   holds anything but the suite's own apps.

Before every build, `scripts/check_suite_public.py` checks statically that each suite composes only public code. It
reads `Dockerfile.suite` the way Docker reads it:
- the file holds only printable ASCII, space and newline (no tab, carriage return, form feed, vertical tab or Unicode
  space, any of which could make the check and Docker split the file differently)
- lines are split on newline only; a continuation is joined with nothing inserted; a blank or comment line inside a
  continuation is refused
- `<<` appears only in the one heredoc RUN, which is exactly `--network=none python - <<'TAG'`. Its body must match, byte for byte, a
  body listed by sha256 in the checker (`HEREDOC_SHA256`, with a comment on what it does). Changing that Python means
  changing the checker, in a reviewed pull request
- the base is the pinned base of `Dockerfile` (by digest), or a stage of the file
- every `COPY` is one of a fixed list of stages, sources and destinations (`DOCKERFILE_COPY`), so nothing lands in
  `/etc`, a pip configuration folder or `site-packages`. Only the throwaway `select` stage takes `apps/`. The image, which
  is the last and unnamed stage, takes only what `select` chose. `WORKDIR` is `/app` only
- `RUN --network=none` on every RUN except the install RUN (`apt-get` and `pip`, which fetch the pinned public
  dependencies)
- every other `RUN` is a chain (`&&` only) of allowlisted commands: `apt-get` for git, `pip install` of the checkout
  without extras plus `uvicorn`, removing the apt lists and logs, creating the `app` user and `/data`. No other command,
  operator, variable or substitution, and no `RUN` flag but `--network=none`
- `ENV` sets only listed names to their exact values (`HOME=/home/app`, `PYTHONPATH=/app/apps`, ...), and only after the
  last `pip install`; `ARG` sets only `SOURCE_DATE_EPOCH` and `SUITE`; `PIP_*`, `UV_*`, `XDG_*` and proxy variables are refused
- no parser directive (`# syntax=`, `# escape=`, `# check=`), so the builder's own frontend is used
- the project's dependencies and its `[build-system]` requirements fetch only from the listed public repositories
  (`git+https` only)
- apps import only the standard library and listed public modules, including through literal `importlib.import_module`/`__import__`.
  A suite app may not hold a symbolic link (the build would copy its target unscanned) or a compiled module

**What the check cannot promise.** The hash pin fixes the heredoc's text, not what that text runs. The heredoc imports the
checkout's kernel (`agentic_os`), and `pip install .` runs the checkout's build hook (`hatch_build.py`) and its build
backend. That code is trusted at the reviewed commit. The check does not read it, so it cannot promise that code run
during the build fetches nothing. The protection is the following:
- review of the tagged commit;
- `--network=none` on the heredoc and every other RUN but the install RUN, so the kernel import has no network;
- the release workflow's layer scans, the privacy gate and the suite gate above.

The install RUN keeps the network. Taking it away would need the dependencies vendored first. The project's direct-URL
git dependencies (`name @ git+https://...`) cannot be satisfied from a local wheel folder without repeating the
dependency list in the Dockerfile, so that is not done.

With `--deploy` it also checks every file under `deploy/apps`, for images, build inputs, registry logins and repository names.
It refuses compose features that bring in other inputs: `extends` from a file outside `deploy/apps`, and symbolic links.
Every YAML file under `deploy/apps` is read, except the git-ignored state folder `deploy/apps/.suite`. No such file may have a
top-level `include`, `models`, `configs` or `secrets`. A compose file has only the top-level keys `services`, `volumes`,
`networks`, `name` and `x-*`, and each service only the keys the suite uses (`provider`, `models`, `develop` and the
like are refused).
There are two kinds of build:
- A suite image is `{context: ../.., dockerfile: Dockerfile.suite}`, with at most `args: {SUITE: <suite>}`.
- The optional egress overlay (`compose.egress.yml`) builds `deploy/egress` with no `dockerfile:` key and no arguments.
  Its Dockerfile is checked too: a `python:N.M-slim` base pinned by digest, `useradd` as the only RUN, and COPY of its
  own files only.

A string `build:` other than `../egress`, any other context or Dockerfile, `cache_from`, `cache_to` and every other build
key are refused. The
`suite-public-check` workflow runs the check with `--deploy` on every pull request and on `main`.
It checks how the images are built, not what they run: `CMD`, `ENTRYPOINT` and the `HEALTHCHECK` command are not
checked beyond their URLs, and are left to review. It is a lint of the files as written, not a substitute for review.
The release workflow also scans the built layers. After
publishing, the workflow fails unless an anonymous client can pull the pushed digest. It never changes a package's visibility: a new
package that GitHub created private must be made public by the owner before its digest is pinned in `deploy/apps`.

Both publish workflows (`oci-release.yml` and `oci-suite-release.yml`) refuse to move a tag. Before building, they ask the
registry for the manifest of each tag the run will push (`X.Y.Z` and `X.Y.Z-<commit12>`). Only a 404 counts as absent. Any
other answer stops the run before anything is pushed: an existing tag, a server error, a rate limit, a token or network
failure. To publish again after making a package public, use a new version.
