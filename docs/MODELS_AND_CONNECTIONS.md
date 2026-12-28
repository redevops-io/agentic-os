# Models and connections: one configuration per installation

This page covers how the desktop app is configured: the models it may use, the apps a person connects, and the suite services it links to. It
also says where each setting is kept and how the suite's separately started services get the same model. Keys can be entered and kept in a
desktop build whose launcher hands the credential store's key to the app's service (see below); in a build whose launcher does not, a key is named
by an environment variable instead.

## What is configured, and where it is kept

| What | File (per-user, private) | Schema | Written by |
|---|---|---|---|
| Model endpoints a person authorized (address, model, what may be sent, roles, whether a key is kept) | `<context dir>/model-egress.json` | `aos.model-egress/v1` | Settings › Models, the launcher window's Model view |
| Connected apps (when, which account, the address, the last check) | `<state dir>/app-connections.json` | `aos.app-connections/v1` | Connections › Apps, the launcher window's Apps view |
| Linked suite services (id, label, address, kind, health path), the imported suite (its folder, state folder, compose project and profiles, as text) and where the suite's model environment is written | `<state dir>/linked-services.json` | `aos.linked-services/v1` | the launcher window's Apps view, the suite manifest import, `POST /api/installation-config/*` |
| Keys (a model's API key, an app's token) | `<app state>/credentials/` (AES-GCM files) | — | the same screens; never shown again |

`<context dir>` is `~/Library/Application Support/io.redevops.agentic-apps/context` on macOS, `%LOCALAPPDATA%\io.redevops.agentic-apps\context` on
Windows and `~/.local/share/io.redevops.agentic-apps/context` on Linux. `<state dir>` is the `authority` folder beside it. The Mac App Store build keeps
both inside its container.

`GET /api/installation-config` (and the sidecar's `config` command) returns one view over the three files, `aos.installation-config/v1`. That view
includes the credential store's state, the endpoints, the endpoint each role uses (`models.roles`, the endpoint id per role, and
`models.role_models`, the address, model and boundary per role), the connected apps with their addresses, the linked services and the generated
environment's path. It never includes a key. The `apps` role names only an endpoint the person gave that role; an endpoint with no role is never
used for the suite.

An agent connected through the agent gateway sees the models and apps by state only (`projects.get_status`): counts and `ok`/`warn`, never an
address, a model id or an endpoint id. The `/api/installation-config` routes answer the person's own session only.

## The credential store

The keys are encrypted with a 32-byte master key that is not kept beside them. A launcher that supports it keeps the master key in the operating
system's secret store and hands it to the app's service on its private standard-input pipe when the service starts. The Mac App Store build's
launcher does; the other builds' launchers do once they carry the same key handover. The places below are where each build keeps the key:

| Build | Where the master key is | `credentials.store` |
|---|---|---|
| macOS (Developer ID and Mac App Store) | a generic-password item in the login Keychain | `macos-keychain` |
| Windows | a generic credential in Windows Credential Manager (DPAPI-protected for the user) | `windows-credential-manager` |
| Linux (deb, and snap where the desktop keyring is reachable) | an item in the desktop keyring over the Secret Service API (GNOME Keyring, KWallet) | `secret-service` |
| Linux without a keyring service (for example the strict snap without `password-manager-service`) | a file only the user can read (0600, in a 0700 folder) | `key-file` |

The screens show `credentials.words` under every key field. For `key-file` those words say plainly that anyone who can read the user's files can read
the keys. A service started without the launcher (a source checkout or a server) gets no master key. In that case a key is named by an environment
variable, or by `REDEVOPS_SECRET_BACKEND` for app connections, as before.

## Models: any OpenAI-compatible endpoint

An endpoint is a base address, a model and (if the server needs one) a key. Manual entry works on every screen.

- **Looking on this computer** probes loopback ports 11434 (Ollama), 1234 (LM Studio), 8080 (llama.cpp server, LocalAI), 8000 (vLLM, mlx-lm,
  SGLang), 1337 (Jan) and 5000 (text-generation-webui, KoboldCpp). A server counts as found only when `GET /v1/models` answers with a model list
  holding at least one model id. An open port, an error page or another service's JSON does not count. `AGENTIC_OS_LOCAL_MODEL_SERVERS`
  (`Name=http://127.0.0.1:9000;...`, loopback only) replaces the list.
- **List models** reads `GET <address>/v1/models` for any address, with an optional key. The key is used for that one request and kept nowhere.
- **Test** sends one fixed one-line prompt and reports in plain words whether a model answered.
- **Save tests first.** Saving an endpoint (`POST /api/model-egress`, the `model` command's `authorize` op) lists its models with `GET /v1/models`
  and, when a role that answers questions or plans is named, sends the one-line test prompt. The result is returned as `check` and shown. A failing
  endpoint is refused with `test_failed` and the words of what failed, unless the request carries `"save_anyway": true` (the screens' "Save
  anyway" button).
- **Listing an outside address** asks it only after the person confirmed it (`"allow_external": true`); a typed outside address is otherwise
  refused with `external_not_allowed` before any request leaves.
- **What may be sent** to an endpoint is named per category: the question, entries from Your context, passages from registered documents, and records
  and figures from your applications (`app_state`).
- **Roles** (optional) say who uses the endpoint. `sidekick` answers questions and needs the question category. `apps` is used by your governed apps
  and the suite's services and needs `app_state`. `planner` plans missions and needs the question category. Roles restrict: an endpoint that
  names roles is used only for those roles. An endpoint with no roles named may answer Sidekick and plan, inside your network first, as
  before; the suite and the governed apps use only an endpoint that names `apps`.
- **A changed boundary needs consent again.** When an endpoint saved as inside your network no longer resolves as inside (for example a host
  removed from `REDEVOPS_LLM_IN_BOUNDARY_HOSTS`), it is not used until the person confirms it again (`needs_consent`).
- **Inside or outside your network** is checked, never taken from what was typed. Inside means loopback, RFC 1918, link-local and unique-local
  IPv6 (fc00::/7), `localhost`, `.local`, `.internal` and `.svc` names, and hosts listed in `REDEVOPS_LLM_IN_BOUNDARY_HOSTS`. Documentation
  addresses (TEST-NET), benchmarking, CGNAT, reserved and public addresses are outside. An outside endpoint needs a separate, explicit
  confirmation, and a key goes to it only over `https://`.

## Connected apps

Connections › Apps › Available, or the launcher window's Apps view, offers "Connect & verify". The credential is checked with the app itself and
kept only if the app accepted it. The record keeps the non-secret address; the key stays in the credential store.

## The suite's services: one set of names

Services the desktop app does not run in its own process (the suite servers, context-runtime, agents) read the model from their environment,
under these canonical names (`agentic_os/llm_env.py`):

| Name | Value |
|---|---|
| `REDEVOPS_LLM_BASE_URL` | the OpenAI-compatible API base **with** its `/v1` (`http://127.0.0.1:8000/v1`): a client calls `<base>/chat/completions` |
| `REDEVOPS_LLM_MODEL` | the model id |
| `REDEVOPS_LLM_API_KEY` | the key; unset for a keyless local server |
| `REDEVOPS_LLM_ALLOW_EXTERNAL` | the base address of an outside endpoint the person explicitly allowed for their apps' records; a governed app uses an outside endpoint only when this names exactly that address |
| `REDEVOPS_LLM_MAX_CLASSIFICATION` | the most sensitive data class a service may send to the endpoint (`public`, `internal`, `customer_confidential`, ...). The desktop app writes the ceiling of what the person allowed the endpoint (an endpoint allowed your apps' records: `customer_confidential`), so a suite service never sends `secret` data to it. A value that is not a data class allows only public data; unset, a hosted deployment behaves as before |

A suite service's sends are recorded by that service, not in the desktop app's model-egress audit: it runs in its own process, without the
app's store.

A key is taken only from the family of its address: with `REDEVOPS_LLM_BASE_URL`, the key is `REDEVOPS_LLM_API_KEY`, then `OPENAI_API_KEY` (the
governed apps' key before the canonical name existed). The other products keep their own names, read only by their own readers and never paired
with this family: `SIDEKICK_MODEL_*` (the hosted Sidekick), `RDO_LLM_*` (the mission bootstrap) and `MISSION_PLANNER_*` (the planner). A hosted
deployment configured with those names behaves as before; `REDEVOPS_LLM_BASE_URL` does not override them.

The launcher passes the canonical address, model and key to the services it starts, but never `REDEVOPS_LLM_ALLOW_EXTERNAL`, `OPENAI_BASE_URL` or
`CHAT_LLM_*` from the shell it was started from: consent to an outside endpoint is given in Settings › Models only.

**The generated environment.** `POST /api/installation-config/suite-env {"path": "/abs/suite/model.env"}`, or the `config` command's `suite_env`
op, writes the file. The file must be named `model.env`, in a suite's state folder: the folder `./suite.sh up` made and marked with
`.rails-suite-state`, at its real path (the folder itself not a link), never your home folder or the root, and only you can write it (on Windows,
a folder whose ACL gives no one else access). Neither a manifest nor a request can choose any other place (`not_suite_state`). A `model.env` this app did not write (it starts with a generated header) is never replaced. The file is written all-or-nothing,
mode 0600. It holds the canonical names that have a value, from the endpoint that names the `apps` role: no older alias and no empty value, so it
never blanks a key another `env_file` provides. A service that reads an older name maps it in its own compose file.

Every path written is recorded, at most 16 (copies waiting to be removed count too): a 17th folder is refused (`too_many_copies`) until
one is forgotten, so no copy that may hold a key is ever dropped from the record. Every authorization or revocation rewrites every recorded
copy, also when the change is made by another process of the app (the `model` command, the browser UI); writes and rewrites take one lock, so
a revocation made while a copy is being written is applied to it. Each copy is written through its opened folder (not followed through a
link), after its folder and mark are checked again; the temporary file is `model.env.<hex>.tmp`, one left by an interrupted write is
removed on the next write, and the folder is synced after the rename. When the environment cannot be rendered at all, every recorded copy is
removed; when one copy cannot be rewritten, that copy is removed. A copy that cannot even be reached to be removed (its folder is not
readable, or its folder is gone: removed, moved, or on a volume that is not mounted) is never forgotten: it stays recorded as waiting for
removal (`suite_env.pending`, with the reason: after a suite reset, "nothing is left to remove" and you may forget it; if you moved the suite
folder, delete `model.env` in its new place) and is removed when the app starts and
on every later write or change of the models, as soon as it can be reached. Forgetting (`DELETE /api/installation-config/suite-env`, or the
`config` command's `suite_env_forget`) names the copies still waiting; only for the paths the person confirms (`drop_paths` in the command,
`?drop_path=<path>` repeated on the route; at most 16 absolute paths) does the app stop tracking them, and the answer then names every path
where a copy holding a key may remain. A path is dropped only if it was already waiting BEFORE that call: a copy that is still kept up to date
is forgotten as usual (deleted, or, when it cannot be reached, it becomes pending and is named), never dropped in the same call, and a waiting
copy that is not in the list (for example one another client added after the person was shown the list) stays tracked and is named in
`not_dropped`. `drop_pending` without paths is refused (`drop_paths_required`). In the launcher window (Apps, "The suite's model.env", both
builds) Forget needs two deliberate presses; the control for the copies still waiting appears only once no copy is kept up to date (so the
person forgets first), its first press lists the paths it would drop, and its own confirmed second press sends exactly those paths. The answer's words are shown as they are. Either way the failure is recorded
(`suite_env.error`) and audited (`suite_env_failed`, with the number of copies still pending). A copy that cannot be rewritten is named in the answer's
`dropped`, with whether it was removed. A key or a model name is refused when it is authorized unless it is printable
text without a space, a quote mark (`'`) or a backslash (`bad_key`, `bad_model`), and an address with a space, a line break, a quote mark
or a backslash is refused (`bad_url`): the file could not hold them, and compose would print a value that ends in a backslash.
When no endpoint names the `apps` role, the file holds only its header and the
services run without a model. `DELETE /api/installation-config/suite-env`, or the `config` command's `suite_env_forget` op, stops the rewrites and
deletes the file. Compose reads it with:

```yaml
services:
  some-suite-service:
    env_file:
      - path: ./model.env
        required: false
```

A service picks up a change when it restarts. There is no runtime-configuration HTTP endpoint: each suite service would need its own credential
for it, and a model choice changes rarely.

**The suite's connection manifest.** `./suite.sh up` writes `connection-manifest.json`, `aos.suite-manifest/v1` (deploy/apps/MANIFEST.md),
next to its `keys.env` in the suite's state folder, and prints that folder. `POST /api/installation-config/import {"path": ...}`, or the `config`
command's `import_manifest` op, imports it. In the desktop app, Apps › "Import suite connections" opens the system's file chooser: choose
`connection-manifest.json` and `keys.env` together. The launcher sends their contents (`import_manifest {manifest, keys}`), so this works in the
Mac App Store build's sandbox too; a path written in that manifest is then never opened for keys, and nothing is deleted
(`secrets_not_chosen` when the manifest names keys and no keys file was chosen). Every service becomes a
linked service. A service that carries credentials is connected through "Connect & verify": checked with the app, kept only if it accepted them.
A secret field is normally a reference, `{"ref": "NAME"}`: the `NAME=value` line of the keys file the manifest names in
`secrets` (`{"store": "file", "path": "/abs/keys.env", "format": "dotenv"}`). Imported by path, that must be the `keys.env` beside the manifest,
in the same real folder, which carries the `.rails-suite-state` mark; a regular file (not a link) of your user with mode 0600
(`secrets_not_beside_manifest`, `secrets_not_suite_state`, `secrets_unsafe`). A resolved key goes only to the service its entry describes: the
address field the provider's setup card uses must be written as plain text (a reference there is refused, `ref_in_address`) and have the
entry's scheme, host and port, on this computer or your private network, unless you allow that host for this import (`allow_hosts`).
Otherwise (`secret_wrong_destination`, `external_not_allowed`, or `secret_destination_unknown` when the card has no address field or no card
is available in this build) nothing is sent. A reference is resolved at import, and its value goes only to the app's credential store; it is never logged or shown. A
reference that is not in the file (`secret_ref_missing`) or is empty there (`secret_ref_empty`) connects nothing for that app, and the answer
names the reference. A keys file of an unknown kind of store is refused (`secrets_store_unknown`). A hand-written manifest may also hold a key as
plain text.
`env_dir` in the manifest is the suite's own state folder. The app writes the generated environment there only when that folder passes every
rule above (most importantly, it carries `./suite.sh`'s `.rails-suite-state` mark); when it does not, nothing is written, and the answer's
`refused` names `env_dir` and says why. The Mac App Store build (the Store distribution, or a process in the App Sandbox: the same test decides the pages' `app.store`) ignores
`env_dir` and writes nothing outside its container: its answer
(`suite_env.store_build`) lists the lines to put in the suite's `model.env`, with the key's place named, never the key, and the launcher shows them. A manifest given by path must be a regular file of
your user that nobody else can write. The app never deletes or changes a manifest, by either way of importing (`manifest_deleted` is always
false). A field counts as a key only when the app's setup card for that provider declares it secret (Chatwoot's `account_id`, Umami's
`website_id` and user name, Listmonk's API user are not); a manifest with a key written as text gets advice in `words` to delete it or to use a
reference instead.

## Governed apps, Sidekick and the mission planner

- **Governed apps** (`agentic_os/app/llm_settings.py`, `llm.py`) take their model from these sources, first match wins:
  1. in the installed desktop app, the endpoint the person allowed for their apps' records (it names the `apps` role, or no role). The choice in
     Settings › Models wins over the shell the app was started from, including a settings file it names. Its key is read from the credential
     store at the moment of use. When the person chose one that cannot be used now (its key cannot be read, or its address needs their
     confirmation again), no model is called at all, and `/api/installation-config` says why under `models.problems.apps`; the shell's
     endpoint is never used in its place;
  2. the settings file named by `REDEVOPS_LLM_SETTINGS_FILE`;
  3. the environment (the canonical names). In the installed app `REDEVOPS_LLM_ALLOW_EXTERNAL` from the shell is ignored.

  Settings are read once per call, so one request never mixes one endpoint's address with another's key. An endpoint from the installation is
  sent at most what the person allowed it (its categories set the ceiling, so `SECRET` data never goes to it), and every send is written to the
  egress audit before it leaves, with its outcome after; when the audit cannot be written, nothing is sent. An outside endpoint is used only with the person's explicit consent for that endpoint, and
  `REDEVOPS_PRIVACY_MODE=strict_private` still refuses it.
- **Sidekick** in the installed app asks only an endpoint authorized for the question and the `sidekick` role (or no role). A hosted deployment
  reads `SIDEKICK_MODEL_*`, as before. The model client never follows a redirect, so a key is never sent to a second address.

  *What Sidekick sends.* The model chooses which entries of the built-in help answer the question; their text, as the app wrote it, is what
  is shown. Context Runtime ranks the entries against the question and each entry's curated keywords (BM25 with a coverage bonus, no model),
  and the most relevant are packed into the budget: the context window less the system instructions, the question, the chat overhead, the
  tokens kept for the reply (a quarter of the window, at most 2,048, because a model that thinks first spends that allowance too) and a
  margin, and never more than 2,500 tokens. The window comes from the endpoint (`/v1/models`: `max_model_len`, `context_length` and the
  like, llama.cpp's `meta.n_ctx`; for an address on this computer or network also llama.cpp `/props` and Ollama `/api/show`, else
  Ollama's 4,096), then `SIDEKICK_MODEL_CONTEXT_WINDOW` for a hosted deployment, then 8,192. A trained window that the server does not serve is
  never used. A server that answers that the prompt is too long is asked again with half of what was sent, down to 1,024 tokens. A model
  that answers with an identifier it was not shown is ignored.

  *When the model fails.* Each reply says what happened (`model_status`; `model_error` with the reason, the window and the budget, never
  the server's text): no model set up (how to set one up), unreachable or timed out, key refused, model not found, rate-limited, server
  error, a window too small for one entry, or an unusable reply. In the installed app the reply offers Open Settings (the model is chosen under Models there). No general
  text is presented as the model's answer. Questions the built-in help answers directly work without a model.
- **The mission planner**: in the installed app, the endpoint the person allowed for planning (it names the `planner` role, or no role) comes
  first, through the egress audit; when they chose one that cannot be used now, the offline template planner plans. Otherwise it reads
  `MISSION_PLANNER_*`, as before.

## The `model` and `config` commands

The launcher runs `redevops-sidecar model` (Model view) and `redevops-sidecar config` (Apps view) once per action. Each reads one JSON line on
standard input, which carries the credential store's key and the request, and prints one JSON line. Nothing travels on the command line. The
operations are documented in `agentic_os/desktop_model_cli.py` and `agentic_os/desktop_config_cli.py`.
