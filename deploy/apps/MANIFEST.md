# Connection manifest: `aos.suite-manifest/v1`

`./suite.sh up` and `./suite.sh verify` write `connection-manifest.json` after every core is healthy and its key has passed
an authenticated read. It tells another program where each system of this installation is and how to authenticate to
it.

**It never holds a secret value.** A secret field is a reference, `{"ref": "NAME"}`: the `NAME=` line of the keys
file. The keys stay in `keys.env` (0600), which the running stack needs as its compose `--env-file`.

## Importing it in the desktop app

The desktop app has two ways to import the manifest. They differ in what the app may open.

**Chooser import** (**Apps › Import suite connections**). This is the way to use.
1. In the file chooser, pick `connection-manifest.json` and `keys.env`. Both are in the state folder that `up` printed.
2. The app sends the **contents** of the two files you chose, never a path. It opens no path the manifest names
   for reading: not `secrets.path`, not `compose_file`.
3. Every reference resolves from the `keys.env` you chose. If a manifest uses references and no keys file was chosen,
   nothing is connected. A reference whose name has no line in that file, or an empty line, leaves that service
   unconnected, and the import names the reason.

**Path import** (the full desktop app's Projects API, `POST /api/installation-config/import` with `{path}`, and the
desktop config command's `import_manifest {path}`). These take the manifest's absolute path.
- The app opens the manifest only if it is a regular file, owned by you, and not writable by group or others.
- If the manifest uses references, the app reads only the `keys.env` beside the manifest. `secrets.path` must be the
  absolute path of a file named `keys.env` in the manifest's own folder (the same real folder). That folder must hold
  the `.rails-suite-state` marker, and the file must be a regular file (not a symbolic link), owned by you, with mode
  0600, and not too large. Otherwise nothing is read, and the import names the reason (`secrets_not_beside_manifest`,
  `secrets_not_suite_state`, `secrets_unsafe`). So import by path only the manifest that `suite.sh` wrote, from the
  state folder it printed.
- On Windows there are no mode bits or uids, so the checks differ. The manifest is checked only as a regular file that
  is not too large; its owner and who may write it are not checked. The `.rails-suite-state` marker is checked only
  as a regular file; its owner is not checked. `keys.env` is checked from its owner and DACL instead of mode 0600. It
  must be a regular file (not a link or reparse point) under your user profile folder. It must be owned by you (or the
  system or administrators), and its DACL must grant access to no one but you, the system and the administrators. If
  its security descriptor cannot be read, it is not used. So on Windows, path import relies on the state folder's
  ACLs to stop someone else from replacing the manifest or creating the marker.
- It opens no other path the manifest names for reading. `env_dir` is opened to write `model.env` (next section).

In both imports, a key that a reference resolves goes only to the service its entry describes. The address is the
field the provider's setup card uses (`base_url` for the suite's systems). It must be written as plain text: a
reference in an address field (`url`, `base_url`, `host`, `endpoint` and the like) is refused (`ref_in_address`).
It must have the same scheme, host and port as the entry's `url`, and be on this computer or your private network,
the same rule as for model endpoints. A key for any other host is sent only if you allow that host explicitly for
this import (`allow_hosts`). Otherwise nothing is sent to that service, and the import names the reason
(`secret_wrong_destination`, `external_not_allowed`, or `secret_destination_unknown` when the card has no address
field, the entry gives none, or the app has no card for that provider).

Neither import deletes or changes the manifest or the keys file.

### `env_dir` and `model.env`

`env_dir` is the absolute path of the suite's own state folder, the folder `suite.sh` created and marked with the file
`.rails-suite-state`. Both import modes of the full desktop app write `model.env` into `env_dir`, and only when all of
these checks pass:
- `env_dir` itself is not a symbolic link. A parent folder may be one (on macOS, `/tmp` and `/var` are), so the app
  resolves the real path and checks and writes there.
- It is a folder, not the root of a file system and not your home folder.
- It is owned by you and not writable by group or others.
- It holds the `.rails-suite-state` marker, a regular file (not a link), owned by you on macOS and Linux.
- An existing `model.env` there is a regular file (not a link) that the app wrote itself; its first line is the
  app's header. Any other file of that name is never replaced.

Where the platform allows it, the app then opens the final folder without following a link (`O_NOFOLLOW`). On that
open folder it checks again that it is a folder you own, not writable by group or others, and that it still holds the
marker. It writes `model.env` relative to that open folder, so swapping the folder after the check cannot redirect
the write.

If any check fails, the app writes nothing there and the import says why. The Store build never writes into
`env_dir`. Instead it shows you the lines to put in `model.env`.

## Which fields are secrets

Only these fields name a secret, and they hold the name of a `keys.env` line, never its value:
- `ref`: in `connection.fields`, a secret field is the object `{"ref": "NAME"}`. In `auth`, `ref` holds a bare `NAME`.
- `key_ref`, `secret_ref` and `user_ref`, in `auth`, each hold a bare `NAME`.

Every other field is a plain value and is not a secret. That includes the non-secret identifiers a connection needs:
Chatwoot `account_id`, Umami `website_id`, the Listmonk `api_user` and the Umami `username`. In `connection.fields`
these are never written as refs. `auth` does name the same login identities by `user_ref` (`LISTMONK_API_USER`,
`UMAMI_ADMIN_USER`, `METABASE_ADMIN_EMAIL`), because a program using `auth` reads them from `keys.env`.

**The reference format.**
- A reference is a JSON object `{"ref": "NAME"}` inside `connection.fields`. Inside `auth`, it is one of the fields
  `ref`, `key_ref`, `secret_ref` or `user_ref`, and its value is a `NAME`.
- `suite.sh` writes every `NAME` to match `[A-Z][A-Z0-9_]*`. The desktop reader is wider: it also accepts lower case
  and a leading `_`. A `NAME` resolves to the value of the last `NAME=` line of the keys file.
- `secrets` is `{"store": "file", "format": "dotenv", "mode": "0600", "path": <absolute path>}`. It says what kind of
  file the references resolve from and where `up` wrote it. The chooser import never opens `path`. The path import
  opens it only under the checks above. A reader refuses any other `store` or `format`.
- **Every reference the manifest holds resolves to a non-empty value.** If a key line is empty (not created yet, or
  deleted by hand), the service loses its references and its `connection`. `missing_keys` lists the names, `status`
  says `keys missing in keys.env: ...`, and `suite.sh verify` exits non-zero.

### References

A reference names a line of the keys file and never holds a value:
- in `connection.fields`, a secret field is the object `{"ref": "NAME"}`
- in `auth`, the fields `key_ref`, `secret_ref`, `user_ref` and `ref` hold the bare `NAME`

`suite.sh` writes every `NAME` to match `[A-Z][A-Z0-9_]*`. To resolve a reference, a reader does the following:
1. It accepts only `secrets.store == "file"` and `secrets.format == "dotenv"`.
2. In the chooser import, it reads the keys file the person chose, as contents. In the path import, it opens
   `secrets.path` only if that path is absolute and names a regular file, not a symbolic link, owned by the reading
   user and with mode 0600.
3. It takes the value of the last `NAME=` line. The value is the rest of the line, with no quoting and no expansion.

Every reference in a manifest that `suite.sh` writes resolves to a non-empty value. When a line is still empty (for
example `POSTIZ_API_KEY` before you create it), that service has no `connection` and its `auth` keeps only `kind` and
the non-secret fields. `missing_keys` lists the empty names, its `status` says `keys missing in keys.env: ...`, and
`verify` exits 1. A reader therefore never meets a reference that resolves to nothing.

Within v1, fields are only ever added. A reader ignores a field it does not know, and refuses a `secrets.store` kind it
does not know instead of guessing.

## Files

The files are in `deploy/apps/.suite/<compose project>/`, or in `SUITE_STATE_DIR` when that is set. The directory is
mode 0700.

| file | mode | written by | content |
| --- | --- | --- | --- |
| `connection-manifest.json` | 0600 | suite.sh | the manifest below; `up` prints its absolute path |
| `keys.env` | 0600 | suite.sh | `NAME=value` lines (dotenv: no quotes, no `export`), every generated secret and API key; the compose `--env-file` |
| `seed.json` | 0600 | suite.sh | the ids of the seeded records (the same as each core's `tenant` below) |
| `model.env` | 0600 | the full desktop app (into `env_dir`, after its checks) or you | the model the suites call; see "The model" |

## `connection-manifest.json`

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

- `id`, `label`, `url`, `kind`, `health` and `connection` are what the importer uses. `id` matches `^[a-z0-9][a-z0-9._-]{0,62}$`.
  `kind` is `core`, `suite` or `console`. `health` is kept only when it is a plain path (letters, digits, `/-._~`, no `..` or
  `//`); the launcher's Apps view reads each service's status at `<url><health>`, `/health` when there is none.
- The launcher's Apps view lists the services of the last imported manifest, so it has no list of ports of its own. A new
  import replaces the services an earlier manifest linked (a profile turned off, a changed port, an entry whose new address
  is refused); services you linked by hand stay. A manifest entry with the id of a service you linked by hand is not used
  (refused as `shadowed`): your link is kept as it is. `compose_file`'s folder, `env_dir`, `compose_project`, `profiles` and `generated_at` are kept as text, so the
  view can show where the suite was started and its command (`./suite.sh up`, `./suite.sh status`). The app never opens,
  runs or trusts them.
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
  - `keys missing in keys.env: ...`: a key it refers to is empty (see "The reference format"); `missing_keys` lists them.
  - `unhealthy (...)`: anything else.
  - Any status can be followed by `keys missing in keys.env: NAME, ...`. See "References".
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
2. `<env_dir>/model.env` (the state folder, next to `keys.env`), if it exists.

The full desktop app writes `model.env` into `env_dir` when you import the manifest, and again when you change the model,
but only if `env_dir` passes the checks under "Importing it in the desktop app". The Store build shows you the lines
instead, and you write `model.env` yourself (mode 0600). Run `./suite.sh up` (or `docker compose ... up -d`) afterwards, so the suites restart with it. Names:
`REDEVOPS_LLM_BASE_URL`, `REDEVOPS_LLM_MODEL`, `REDEVOPS_LLM_API_KEY`, `REDEVOPS_LLM_ALLOW_EXTERNAL` and
`REDEVOPS_LLM_MAX_CLASSIFICATION`: the canonical names only, no `OPENAI_*` or other alias. No suite sets a model name in `environment:`, which would override the file.
