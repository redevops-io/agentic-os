# ReDevOps Business Apps — portable deployment

The four-business-systems agentic suite, packaged to run on one Docker host
(self-host or a cloud VM). This is the same stack that runs at
`demo.redevops.io/demo`, with the proxmox-specific bits (cloudflared, host
networking, the local registry) removed and every image pulled from GHCR.

## What deploys

| Layer | Services | Registry |
|---|---|---|
| **Operating console** | `projects-console` (the `demo.redevops.io/demo` surface) | private (GHCR, access required) |
| **Projects and dashboards** | `projects` (signed `redevops-projects` image, pinned by digest) on port 8090 | public (GHCR) |
| **6 governed domain agents** | revenue · intelligence · finance · customer-success · content · security-compliance | private (GHCR, access required) |
| **OSS cores** | Twenty CRM · Metabase · Postiz (+ their Postgres/Redis) | public (Docker Hub) |
| **Front door** | Caddy | public |

The domain agents include the **learning + discovery** engine. The console and
agent images are private: pulling them needs a registry account that has been
granted read access (`docker login ghcr.io`). The runtimes + control plane underneath install
separately (see `/projects/core-install`).

## Prerequisites

- A host with **>= 32 GB RAM** and **Docker + Docker Compose v2** (Twenty +
  Metabase + Postiz + four Postgres instances are heavy).
- An **OpenAI-compatible LLM endpoint** the host can reach (your own vLLM/Ollama,
  or a hosted provider).

## Deploy

```bash
git clone --branch v0.4.34 https://github.com/redevops-io/agentic-os.git
cd agentic-os/deploy/apps

cp .env.example .env
# edit .env: point REDEVOPS_LLM_BASE_URL at your model, set TENANT, set APPS_TAG=v0.4.13.

# Platform secrets (TWENTY_APP_SECRET, AGENTIC_OS_APPROVAL_SECRET, OUTREACH_BASIC_AUTH) are generated
# for you, idempotently, into ~/.config/redevops/secrets.env (Windows: .\bootstrap-secrets.ps1):
# It also writes this installation's own database passwords and Postiz signing key into .env.
./bootstrap-secrets.sh               # or: make secrets
docker login ghcr.io                  # the console and agent images are private
# one --profile per agent you run (revenue, intelligence, content, finance, customer-success, security-compliance);
# without one, only the front door, Projects and the console start
docker compose --env-file .env --env-file ~/.config/redevops/secrets.env --profile revenue up -d
# See docs/SECRETS.md.

# watch it come up (first boot pulls images + runs DB migrations)
docker compose ps
```

Open **http://\<host\>:8080** — the operating console, with a tile per business
system and a cross-domain attention queue.

Open **http://\<host\>:8090** — Projects, with the dashboards (`PROJECTS_HTTP_PORT` in `.env` changes the port). It asks for the operator sign-in that
`bootstrap-secrets` generated (`agentic-os secrets get OUTREACH_BASIC_AUTH`, or read it in
`~/.config/redevops/secrets.env`: the part before the colon is the user, the rest is the password). A dashboard is
offered when its application is connected: put `TWENTY_API_KEY`, `POSTIZ_API_KEY` or the Metabase admin sign-in in `.env`
and edit `dashboards.yaml`. The QA dashboard appears when the first test results are reported to it
(`docs/DASHBOARDS.md`). An application without a credential is shown as not connected, never as zero.

### Upgrading an existing install

The database passwords no longer have a default. A database keeps the password its volume was created with, so
`bootstrap-secrets` does not generate one for a database that already exists: it names the missing setting and stops.

1. Put the current password in `.env`. If you had never set `TWENTY_DB_PASSWORD`, `METABASE_DB_PASSWORD` or
   `POSTIZ_DB_PASSWORD`, the database was created with the fallback that your previous `compose.yml` carried
   (`git show <your previous version>:deploy/apps/compose.yml`). If you had set it, it is already in your `.env`.
2. Run `./bootstrap-secrets.sh` again and start the stack. Nothing is changed in any database.
3. A password that was a published default is public. Replace it when convenient: change it inside the database
   (`docker compose exec twenty-db psql -U postgres -c '\password'`, likewise `metabase-db` with `-U metabase` and
   `postiz-db` with `-U postiz`), put the same value in `.env`, then `docker compose up -d`.

## First-run wiring

- **Twenty** (`:3010`): open it at the address in `TWENTY_SERVER_URL` (default `http://localhost:3010`; set it to `http://<host>:<port>` when you browse from another machine, or the page stays blank). Create an account, then a personal **API key**
  (Settings → APIs). Paste it into `.env` as `TWENTY_API_KEY` and
  `docker compose up -d revenue-agent` to connect the revenue agent.
- **Metabase** (`:3001`) and **Postiz** (`:4200`): complete their first-run setup;
  the intelligence / finance / content agents connect by service name automatically.

Agents **degrade gracefully** — a core that isn't wired yet just shows
`connected: false` on that agent's `/health`; nothing crashes.

## Verify

```bash
for p in 8220 8221 8222 8230 8231 8232; do
  curl -fsS http://localhost:$p/health && echo || echo "agent on $p not ready yet"
done
curl -fsS http://localhost:8080/health && echo   # console
```

## Safety

`SHADOW_MODE=true` (the default) keeps every agent in **stage-for-approval**
mode: it drafts the action and a human approves it in the console — nothing is
sent to a real CRM / social account / customer until you approve. Flip to
`false` only once you've reviewed the behavior for your tenant.

## Teardown

```bash
docker compose down           # stop, keep data volumes
docker compose down -v        # stop and delete all data
```
