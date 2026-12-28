# rAIls community suite: the six domain suites on one Docker host

This directory runs the community application suite on your own machine: the six domain suites, each over the
open-source systems its apps act through, plus Projects (the console and dashboards). One command generates the
secrets, starts what you chose, creates the API keys, seeds one synthetic company into every system and writes a
connection manifest.

Everything here is public. The suite images are built from this repository (`Dockerfile.suite`) and published as
`ghcr.io/redevops-io/rails-suite-<suite>`; Projects is `ghcr.io/redevops-io/redevops-projects`; every other image is
the upstream project's own, pinned by digest. No registry account or login is needed. CI checks that
(`scripts/check_suite_public.py --deploy`).

If a suite image cannot be pulled, `./suite.sh up` builds the suite images from this checkout instead. This happens
before a version is published, or while its package is not yet public. The build uses `Dockerfile.suite` and public
sources only, takes a few minutes once, and the script says when it does this.

## What runs

| profile | suite image | apps | systems it starts |
| --- | --- | --- | --- |
| `revenue` | `rails-suite-revenue` | agentic-crm, outreach-engine, market-radar, growth-assistant | ERPNext, Twenty, changedetection.io, Listmonk, Postiz |
| `intelligence` | `rails-suite-intelligence` | control-tower, growth-engine, market-radar | Metabase, Umami, changedetection.io |
| `finance` | `rails-suite-finance` | billing, books | Lago, ERPNext |
| `customer-success` | `rails-suite-customer-success` | support, guide, lifecycle | Chatwoot, Listmonk |
| `content` | `rails-suite-content` | social-autopilot, growth-assistant | Postiz, ERPNext, Listmonk |
| `security-compliance` | `rails-suite-security-compliance` | compliance, agentic-privacy, edge-sentinel | none (see "Not included") |
| `workflows` | revenue, finance, customer-success | the four workflow templates below | Twenty, ERPNext, Chatwoot, Lago, Listmonk |

The `workflows` profile is the set the four cross-app workflow templates need:

| template | systems |
| --- | --- |
| lead to follow-up | Twenty, then Listmonk or Chatwoot |
| overdue invoice | Lago or ERPNext, Twenty, Chatwoot |
| support escalation | Chatwoot, Twenty, ERPNext |
| month-end payment correction | ERPNext |

Projects (`projects`) has no profile and always starts.

## Requirements

- **Docker.** On a Mac: Docker Desktop (Apple silicon or Intel). On Linux: Docker Engine with the Compose plugin.
  Compose v2.24 or later.
- **bash and awk** on the host, and **openssl** or `/dev/urandom` for the random values. They are present on macOS and
  on common Linux distributions. Python is not needed on the host: the bootstrap runs inside the Projects container.
- **Memory available to Docker.** On a Mac this is the Docker Desktop setting (Settings, Resources, Memory), not the
  Mac's RAM. The table gives the sum of the containers' memory limits, which is the most the profile can use. Idle use is
  lower. On Apple silicon, the 27 containers of `workflows` used 3.0 GB once seeded:

  | containers | idle use |
  | --- | --- |
  | Chatwoot | 0.8 GB |
  | Lago | 0.7 GB |
  | Twenty | 0.65 GB |
  | ERPNext | 0.5 GB |
  | the three suites | 0.2 GB |
  | Projects | 0.1 GB |
  | Listmonk | 0.1 GB |

  The `intelligence` profile used 1.9 GB, most of it Metabase (1.45 GB with its database). The first start needs more
  than idle use, because every database migrates at once.

  | profiles | containers' memory limits | give Docker at least |
  | --- | --- | --- |
  | `security-compliance` | 1.25 GB | 4 GB |
  | `intelligence` or `customer-success` | 4.1 to 4.25 GB | 6 GB |
  | `finance` or `content` | 6.5 to 7 GB | 8 GB |
  | `workflows` (the default) | 12.6 GB | 8 GB (12 GB is comfortable) |
  | `revenue` | 9.6 GB | 12 GB |
  | all profiles | 19.5 GB | 24 GB |

  With less memory than this, the first start is slow and can fail its health checks. The databases' first-boot
  migrations swap. Start one profile at a time, or stop other containers.
- **Disk.** About 15 GB for the images of `workflows`, plus the data volumes.
- **First start.** It pulls the images and runs every system's database migrations. With the images already pulled
  and enough memory, `workflows` was healthy in about one minute on Apple silicon. Pulling the images takes longer.
  Under memory pressure, Twenty's migrations alone took 13 minutes. Later starts take one to three minutes.
- **Architecture.** Every image runs on `linux/amd64` and `linux/arm64`, so no emulation is needed on Apple silicon or
  on ARM servers.

| system | image | amd64 | arm64 |
| --- | --- | --- | --- |
| suites, Projects | `ghcr.io/redevops-io/rails-suite-*`, `redevops-projects` | yes | yes |
| ERPNext v16 | `frappe/erpnext` + `mariadb` + `redis` | yes | yes |
| Twenty | `twentycrm/twenty` + `postgres` + `redis` | yes | yes |
| Chatwoot | `chatwoot/chatwoot` + `pgvector/pgvector` + `redis` | yes | yes |
| Lago | `getlago/api`, `getlago/front`, `getlago/postgres-partman` + `redis` | yes | yes |
| Listmonk | `listmonk/listmonk` + `postgres` | yes | yes |
| changedetection.io | `ghcr.io/dgtlmoon/changedetection.io` | yes | yes |
| Metabase | `metabase/metabase` + `postgres` | yes | yes |
| Umami | `ghcr.io/umami-software/umami` + `postgres` | yes | yes |
| Postiz | `ghcr.io/gitroomhq/postiz-app` + `postgres` + `redis` | yes | yes |

## Start

```bash
git clone https://github.com/redevops-io/agentic-os.git
cd agentic-os/deploy/apps
./suite.sh up                       # the workflows profile
./suite.sh up revenue intelligence  # or any set of profiles
```

`./suite.sh up` does the following, in order:

1. It creates the keys file `.suite/<project>/keys.env` (mode 0600, in a 0700 directory) from `.env.example`. It
   generates every password and secret the systems need, once. It never prints them and never replaces one that
   exists.
2. It starts the profiles and waits until every service is healthy. Set `SUITE_WAIT_SECONDS` to change the limit,
   which is 30 minutes by default.
3. It creates an administrator and an API key in each system that allows it, and writes them to the keys file:
   - ERPNext: setup wizard, then an API key pair
   - Twenty: workspace, then an API key
   - Chatwoot: account, then a user token and an API inbox
   - Lago: organization, then an API key
   - Listmonk: API user
   - changedetection.io: its API key
   - Metabase: setup and the administrator
   - Umami: administrator password and a website
4. It restarts the suites, so they read their keys.
5. It seeds one synthetic tenant, **Summit Roofing Co.** (`bootstrap/tenant.json`), into every running system. The
   tenant has three customer accounts, the opportunities, an overdue invoice, a payment that does not match its
   invoice, an open sales order, an urgent support conversation, and a mailing list. Every name and address is
   invented, and every e-mail address is under `.example`.
6. It runs one authenticated read per system and per suite, and writes the connection manifest. It prints the
   manifest's absolute path and the next step: in the desktop app, open **Apps › Import suite connections** and choose
   that file and the `keys.env` next to it. This chooser import sends the contents of the two files you chose, never a
   path, and resolves every key reference from that `keys.env`. `MANIFEST.md` also describes the full app's path import. The script writes nothing into the desktop
   app's own folders.

Run `./suite.sh up` again at any time: it keeps the keys and the seeded records and creates nothing twice.

Then open Projects at <http://127.0.0.1:8090>. The sign-in is `OUTREACH_BASIC_AUTH` in the keys file: the part before
the colon is the user name, and the rest is the password. Each system is on its own port (below), and its administrator
password is in the keys file as well.

| command | what it does |
| --- | --- |
| `./suite.sh up [profile ...]` | start, or start again; idempotent |
| `./suite.sh status` | the services and their health |
| `./suite.sh verify` | the authenticated read per system again, and the manifest written again |
| `./suite.sh down` | stop and remove the containers; the data and the keys are kept |
| `./suite.sh reset --yes` | remove the containers, **all data volumes** and networks of this installation, and its state folder (`make reset CONFIRM=yes` does the same) |

`reset` deletes a state folder only if `suite.sh` made it, that is, if it holds the `.rails-suite-state` mark and only
the files listed below. It refuses `/`, your home folder and this directory. In any other case it removes nothing and
says why. `SUITE_STATE_DIR` must name an empty or new folder.

Options:
- `--project NAME` runs a second, separate installation (compose project, volumes, keys file).
- `--build` builds the suite images from this checkout (`Dockerfile.suite`) instead of pulling them. Local builds are
  named `local/<project>/rails-suite-<suite>:dev`.

The keys file is the only source of the installation's settings and secrets. A setting that names a line of
`.env.example` and is set in your shell is copied into the keys file on the first `up` only, for example
`TWENTY_PORT=3110 ./suite.sh up`. Secrets are never taken from the shell. After the first `up`, the script ignores a
value exported in your shell, for example an `AGENTIC_OS_CONTROL_TOKEN` you use for agentic-os. It names the ignored
variables, never their values. To change a setting, edit the keys file.

## The files it writes

| file | mode | content |
| --- | --- | --- |
| `.suite/<project>/keys.env` | 0600 | every setting, generated secret and API key of this installation; it is the `--env-file` of compose |
| `.suite/<project>/connection-manifest.json` | 0600 | each system's address, how it authenticates and the **name** of its key in `keys.env` (never a value), and the ids of the seeded tenant; the desktop app imports it; schema `aos.suite-manifest/v1` in [MANIFEST.md](MANIFEST.md) |
| `.suite/<project>/seed.json` | 0600 | the ids of the seeded records |
| `.suite/<project>/model.env` | 0600 | the model the suites call; written by the full desktop app or by you (see "Model endpoint") |
| `.suite/<project>/profiles`, `lago_overdue.txt`, `.rails-suite-state` | 0600 | the profiles last started, the seeded overdue invoice's dates, and the mark that lets `reset` delete the folder |

`.suite/` is ignored by git. Keep the keys file private, and back it up together with the volumes. A database keeps
the password it was created with.

## Addresses

Every port is published on `127.0.0.1` only. To reach the stack from another machine, put TLS and your own
authentication in front of it first. Then set `AOS_BIND_ADDR` in the keys file.

| service | address | setting |
| --- | --- | --- |
| Projects | http://127.0.0.1:8090 | `PROJECTS_HTTP_PORT` |
| suite-revenue, -intelligence, -finance, -customer-success, -content, -security-compliance | http://127.0.0.1:8301 to 8306 | `SUITE_<NAME>_PORT` |
| ERPNext | http://127.0.0.1:8092 | `ERPNEXT_PORT` |
| Twenty | http://localhost:3010 | `TWENTY_PORT`, `TWENTY_SERVER_URL` (keep both in step) |
| Chatwoot | http://127.0.0.1:3003 | `CHATWOOT_PORT` |
| Lago (API, app) | http://127.0.0.1:3020, http://127.0.0.1:8095 | `LAGO_API_PORT`, `LAGO_FRONT_PORT` |
| Listmonk | http://127.0.0.1:9000 | `LISTMONK_PORT` |
| changedetection.io | http://127.0.0.1:5001 | `CHANGEDETECTION_PORT` |
| Metabase | http://127.0.0.1:3001 | `METABASE_PORT` |
| Umami | http://127.0.0.1:3002 | `UMAMI_PORT` |
| Postiz | http://127.0.0.1:4200 | `POSTIZ_PORT` |

A suite serves `GET /health` and `GET /suite` without a credential. Running a capability
(`POST /m/<app>/invoke`) needs `Authorization: Bearer <AGENTIC_OS_CONTROL_TOKEN>`. A capability with side effects
still needs an approval.

## Model endpoint

The suites call an OpenAI-compatible `/v1` endpoint: your own vLLM, Ollama or LM Studio, or a hosted provider. They
read it from `.suite/<project>/model.env`, after the defaults in `model.defaults.env`, which point at a server on the
Docker host with no key.

- **With the full desktop app:** after the import (above), the app writes `model.env` for the model you choose into
  the manifest's `env_dir`, this state folder, and writes it again when you change the model. It writes there only if
  the folder carries `suite.sh`'s `.rails-suite-state` marker and passes the checks listed in `MANIFEST.md`
  ("`env_dir` and `model.env`").
- **With the Store build, or without the desktop app:** write `model.env` yourself (mode 0600), next to `keys.env`, with
  `REDEVOPS_LLM_BASE_URL`, `REDEVOPS_LLM_MODEL` and, if the provider needs one, `REDEVOPS_LLM_API_KEY`. The Store build
  shows you these lines.

Then run `./suite.sh up`, so the suites restart with it. The seeding and the reads above do not need a model.

**A model server on this computer.** Inside a container, `127.0.0.1` and `localhost` are the container itself.
Write the address as `http://host.docker.internal:<port>/v1`. `suite.sh up` warns when `model.env` names a loopback
address.
- **Mac (Docker Desktop):** `host.docker.internal` reaches a server that listens on `127.0.0.1`. Nothing else is
  needed.
- **Linux (Docker Engine):** compose maps `host.docker.internal` to the host's Docker bridge address (`host-gateway`,
  usually `172.17.0.1`). A server that listens only on `127.0.0.1` is not reachable there. Start it on the bridge
  address, or on `0.0.0.0` with a firewall that keeps the port off other networks. Examples:
  - Ollama: `OLLAMA_HOST=172.17.0.1:11434`
  - vLLM: `--host 172.17.0.1`
  - LM Studio: serve on the local network

## Profile and safety

`AGENTIC_OS_PROFILE` is `development` unless you set it. The suite images do not start without a profile.
`production` enforces approvals and needs the durable stores, which the suites keep on their `/data` volumes.
`SUITE_PERMISSIONS=1` turns on the basic permissions plane (run `agentic-os permissions init` first). With `off`, the
suites run without it, and approvals still apply.

## Without suite.sh

`docker compose --env-file .suite/<project>/keys.env -p <project> --profile <p> up -d` starts the same services.
It creates no key and seeds nothing.

Overlays:
- `compose.egress.yml` puts the stack on an internal network behind an allowlist egress proxy; see
  `../egress/README.md`.
- `compose.metabase-theme.yml` applies the console's theme to Metabase.
- `compose.build.yml` is what `--build` adds.

## Not included, and caveats

- **CrowdSec and OpenSCAP.** They are host-level tools, and the `security-compliance` suite runs without them.
  edge-sentinel and compliance report them as not connected.
- **ONLYOFFICE.** It is optional, and no app of the six suites needs it.
- **The Postiz API key.** Postiz creates its public API key only in its own settings page. Create it there, put it in
  the keys file as `POSTIZ_API_KEY`, and run `./suite.sh up` again. Until then, the content suite shows Postiz as not
  connected.
- **changedetection.io's example watches.** A new changedetection.io adds two example watches and fetches them once
  when it first starts. Those pages are on news.ycombinator.com and changedetection.io. `suite.sh` removes both watches
  right after it reads the API key.
- **Twenty's sample records.** A new Twenty workspace has Twenty's own sample companies and people. The seeded tenant
  is added next to them.

## Upgrading from the earlier deploy/apps stack

The earlier file ran a private console and six private agent images under the compose project `apps`. None of them is
used here. Stop the earlier stack with `docker compose -p apps down`. Its volumes stay until you remove them. This
stack uses its own compose project (`rails-suite` by default), its own volumes and a new keys file.
