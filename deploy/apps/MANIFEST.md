# Connection manifest: `aos.suite-manifest/v1`

`./suite.sh up` and `./suite.sh verify` write `connections.json` after every core is healthy and its key has passed
an authenticated read. It tells another program where each system of this installation is and how to authenticate to
it; the desktop app imports it (`config import_manifest`).

**It never holds a secret value.** A secret field is a reference, `{"ref": "NAME"}`: the `NAME=` line of the keys
file named in `secrets.path`. Importing the manifest therefore leaves no app key in the manifest file. The keys stay in
`keys.env` (0600), which the running stack needs as its compose `--env-file`.

Within v1, fields are only ever added. A reader ignores a field it does not know, and refuses a `secrets.store` kind it
does not know instead of guessing.

## Files

The files are in `deploy/apps/.suite/<compose project>/`, or in `SUITE_STATE_DIR` when that is set. The directory is
mode 0700.

| file | mode | written by | content |
| --- | --- | --- | --- |
| `connections.json` | 0600 | suite.sh | the manifest below |
| `keys.env` | 0600 | suite.sh | `NAME=value` lines (dotenv: no quotes, no `export`), every generated secret and API key; the compose `--env-file` |
| `seed.json` | 0600 | suite.sh | the ids of the seeded records (the same as each core's `tenant` below) |
| `model.env` | 0600 | the desktop app (or you) | the model the suites call; see "The model" |

## `connections.json`

```json
{
  "schema": "aos.suite-manifest/v1",
  "suite": "community",
  "env_dir": "/abs/path/deploy/apps/.suite/rails-suite",
  "secrets": {"store": "file", "path": "/abs/path/deploy/apps/.suite/rails-suite/keys.env", "format": "dotenv", "mode": "0600"},
  "services": [
    {"id": "lago", "label": "Lago", "url": "http://127.0.0.1:3020", "kind": "core",
     "connection": {"provider": "lago", "fields": {"base_url": "http://127.0.0.1:3020", "api_key": {"ref": "LAGO_API_KEY"}}},
     "internal_url": "http://lago-api:3000", "health": "/health", "version": "v1.53.0",
     "auth": {"kind": "bearer", "key_ref": "LAGO_API_KEY"},
     "tenant": {"customer_external_ids": {"harbor-view": "suite-harbor-view"}, "invoice_ids": {"SUITE-INV-1001": "<lago id>"},
                "overdue_invoice_ids": ["<lago id>"]},
     "status": "ready"},
    {"id": "suite-finance", "label": "Finance suite", "url": "http://127.0.0.1:8303", "kind": "suite",
     "internal_url": "http://suite-finance:8300", "health": "/health", "manifest": "/suite",
     "image": "ghcr.io/redevops-io/rails-suite-finance:0.8.6", "apps": ["billing", "books"], "cores": ["lago", "erpnext"],
     "auth": {"kind": "bearer", "key_ref": "AGENTIC_OS_CONTROL_TOKEN"}, "status": "ready"},
    {"id": "projects", "label": "Projects", "url": "http://127.0.0.1:8090", "kind": "console",
     "internal_url": "http://projects:8787", "health": "/healthz", "auth": {"kind": "basic", "ref": "OUTREACH_BASIC_AUTH"}}
  ],
  "generated_at": "2026-12-18T12:00:00Z",
  "compose_project": "rails-suite",
  "compose_file": "/abs/path/deploy/apps/compose.yml",
  "profiles": ["workflows"],
  "tenant": {"name": "Summit Roofing Co.", "slug": "summit-roofing", "synthetic": true, "currency": "USD"}
}
```

Notes on the fields:

- `id`, `label`, `url`, `kind` and `connection` are what the importer uses. `id` matches `^[a-z0-9][a-z0-9._-]{0,62}$`.
  `kind` is `core`, `suite` or `console`.
- `url` is the address on the host. Ports are published on 127.0.0.1 unless `AOS_BIND_ADDR` says otherwise.
  `internal_url` is the address on the compose network, for a container of the same project.
- `connection.provider` is a provider of the desktop app's connections: `twenty`, `erpnext`, `chatwoot`, `lago`,
  `listmonk`, `umami` or `postiz`. `connection.fields` are that provider's setup fields. A secret field is
  `{"ref": NAME}`; a plain field (`base_url`, a user name, an account or website id) is its value. A core with no
  provider there (Metabase, changedetection.io), or whose key does not exist yet (Postiz until you create it), has no
  `connection`.
- Only the cores and suites of the active profiles appear. `workflows` means revenue, finance and customer-success.
- A core's `status` is one of the following:
  - `ready`: the key passed an authenticated read, and the seeded tenant was read back.
  - `seed_missing`: the read worked, but the tenant was not found.
  - `no_key`: the core offers no programmatic key (Postiz).
  - `unhealthy (...)`: anything else.
- A suite's `status` is `ready` when its manifest answers. Where the suite has a read-only capability over a core, that
  capability must also answer with the core connected: `billing.summary` for finance, `outreach.refresh` for revenue.

### Each provider's setup fields

| provider | fields |
| --- | --- |
| twenty | `base_url`, `api_key` (ref) |
| erpnext | `base_url`, `api_key` (ref), `api_secret` (ref) |
| chatwoot | `base_url`, `api_token` (ref), `account_id` |
| lago | `base_url` (the API), `api_key` (ref) |
| listmonk | `base_url`, `api_user`, `api_token` (ref) |
| umami | `base_url`, `username`, `password` (ref), `website_id` |
| postiz | `base_url`, `api_key` (ref) |

### `auth.kind`: how a program other than the importer uses the named secret

| kind | fields | request |
| --- | --- | --- |
| `bearer` | `key_ref` | `Authorization: Bearer <key>` (Twenty, Lago, the suites' `/invoke`) |
| `frappe_token` | `key_ref`, `secret_ref` | `Authorization: token <key>:<secret>` (ERPNext) |
| `header` | `header`, `key_ref` | `<header>: <key>` (Chatwoot `api_access_token`, changedetection.io `x-api-key`) |
| `token_pair` | `user_ref`, `key_ref` | `Authorization: token <user>:<key>` (Listmonk API user) |
| `password_login` | `user_ref`, `key_ref`, `login_path` | a session from the login call (Metabase `/api/session`, Umami `/api/auth/login`) |
| `basic` | `ref` (value `user:password`) | HTTP Basic (the Projects operator sign-in) |
| `api_key` | `header`, `key_ref` | `Authorization: <key>` (Postiz public API) |

### Each core's `tenant`: the ids of the one synthetic tenant

| core | fields |
| --- | --- |
| twenty | `company_ids`, `person_ids`, `opportunity_ids` (each keyed by account) |
| erpnext | `site`, `company`, `customers`, `lead_ids`, `sales_invoice_ids` (one overdue), `payment_entry_ids` (one with the wrong amount), `sales_order_ids` |
| chatwoot | `account_id`, `inbox_id`, `contact_ids`, `conversation_ids` (one urgent) |
| lago | `customer_external_ids`, `invoice_ids`, `overdue_invoice_ids` |
| listmonk | `list_id`, `subscriber_ids` |
| metabase, umami, changedetection, postiz | none in v1 |

## The model

Every suite reads the model from two env files, in this order (a later file wins):

1. `deploy/apps/model.defaults.env`: an OpenAI-compatible server on the Docker host, no key.
2. `<env_dir>/model.env`, if it exists.

The desktop app writes `model.env` into `env_dir` when it imports the manifest, and rewrites it on every model change.
Run `./suite.sh up` (or `docker compose ... up -d`) afterwards, so the suites restart with it. Names:
`REDEVOPS_LLM_BASE_URL`, `REDEVOPS_LLM_MODEL`, `REDEVOPS_LLM_API_KEY` and `REDEVOPS_LLM_ALLOW_EXTERNAL`, plus their
older aliases. No suite sets a model name in `environment:`, which would override the file.
