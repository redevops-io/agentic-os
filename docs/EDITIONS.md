# Editions: the Mac App Store version and the desktop download

The desktop app ships in two editions built from the same source:

- the **desktop download** (Developer ID DMG on macOS, the Windows installer, the Linux snap and deb, a source checkout), and
- the **Mac App Store version** ("rAIls Apps"), the sandboxed `mas` flavour of the launcher (cargo feature `mas`) with a sidecar that marks itself
  `AGENTIC_OS_DISTRIBUTION=mas` (`packaging/pyi_rth_mas_distribution.py`, read through `agentic_os/distribution.py`).

**Rule: only deployment mechanics may differ between the editions. What a person can do across the apps (connect a
model, connect an application, connect an AI agent, run a workflow, ask Sidekick, approve) is the same in both.** A difference is allowed only
when it is one of:

| Kind | Meaning |
|---|---|
| mechanics | How the app is installed, started, sandboxed or given access: the macOS sandbox, folder access through the Folders view, who starts Docker, how the browser is opened, how a client reaches the agent port. The person reaches the same function by another route. |
| naming | The app names itself as its App Store record does ("rAIls Apps", App Review Guideline 2.3.8) and shows its own version and build. |
| privacy | The Store app contacts no service on its own initiative (App Privacy: Data Not Collected): a built-in default address is not used, and the person names the address instead. The function is the same once an address is named. |
| to remove | A functional difference that still exists on `main` and is being removed by the named pull request. It may not be added to; the row goes when the change lands. |

`tests/test_edition_parity.py` counts every use of an edition marker in the code (the markers are listed below) and
fails when a file's count does not match the table in the next section. A new Store-only (or default-only) branch therefore needs a row here,
with its kind and its reason, before it can merge; a branch that is removed needs its row lowered or deleted.

## Every place the builds differ

Markers counted (the "Uses" column). In Python (`agentic_os/`, `packaging/`, `scripts/`), read as a syntax tree, so comments and docstrings
never count: calls of `is_mac_app_store()`, `builtin_endpoint(` and `store_identity(` however they are reached (module attribute or `as`
alias); the names `DISTRIBUTION_ENV`, `MAC_APP_STORE` and `APP_SANDBOX_CONTAINER_ID` and the exact strings `"AGENTIC_OS_DISTRIBUTION"` and
`"APP_SANDBOX_CONTAINER_ID"`; and every read of a name bound to the edition question (`store_build = is_mac_app_store()`, then each
`if store_build:` is one more use). The definitions in `agentic_os/distribution.py` are not counted. In the launcher's Rust
(`deploy/launcher/src-tauri/`), `feature = "mas"` and `CARGO_FEATURE_MAS` outside comments. In JavaScript, TypeScript and HTML
(`deploy/launcher/ui/`, `agentic_os/`), `isMas` and `STORE_BUILD` outside comments.

<!-- parity-table: begin (tests/test_edition_parity.py reads the first two columns) -->
| File | Uses | Kind | What differs | Why it is allowed |
|---|---|---|---|---|
| `agentic_os/about_ui.py` | 1 | naming | About shows the Store app's own name, bundle identifier, version and build (its Info.plist) instead of the shared record's | Guideline 2.3.8; the same About and licences pages in both |
| `agentic_os/agent_gateway/external/deployment_inspection.py` | 1 | privacy | The demo inspection has no built-in target in the Store build; the person names one | Data Not Collected; the inspection is the same once named |
| `agentic_os/app_connections.py` | 2 | naming / to remove | `product()`: the Store name in the texts (naming). `_no_store_text()`: the desktop download says it has no key store, so "Connect & verify" refuses there (**to remove: #1187**, a credential store in every desktop build) | #1187 removes the second branch; then the row is naming only (1 use) |
| `agentic_os/content/clients.py` | 2 | privacy | The VibeXGen client has no built-in base address in the Store build; the person names `VIBEXGEN_BASE_URL` | Data Not Collected; the client is the same once named |
| `agentic_os/dashboards/sources.py` | 1 | mechanics | The local-files remedy adds "First allow the folder in the app's own window, under Folders" | The sandbox: a Store app reads only folders the person granted in a system panel |
| `agentic_os/desktop_sources.py` | 4 | mechanics / naming | The "not allowed to read this folder" reply names the Store window and its Folders view; a folder counts as allowed when the process runs in the App Sandbox (`APP_SANDBOX_CONTAINER_ID`) | The sandbox's folder grants; the Store name |
| `agentic_os/local_agents.py` | 4 | mechanics | Where an agent's token is kept. The Store build writes no token file and shows the client settings once, with the token in them and `RAILS_TOKEN_FILE` set empty, so a token file the client inherited cannot replace it. Every other build writes the token to a private file that the helper reads (`RAILS_TOKEN_FILE`), so no secret is printed, and offers the Node.js bridge as a last alternative. Every build listens on the same stable agent ports and hands out the bundled helper `rails-mcp`. The Store build also offers one more client entry, "Advanced: web address" (a Streamable-HTTP address with the token in a header), under a warning that any program that takes the port first receives the token | The sandbox: no other app may read the Store app's container, so a token file would be useless to a client there. The web-address entry exists only where a client cannot be given a file; every build's recommended path is the helper, which checks the app before the token leaves. Connecting, the helper, the grants and what an agent can do are the same |
| `agentic_os/local_capability.py` | 1 | naming | The local service names the Store app | Guideline 2.3.8 |
| `agentic_os/local_capability_ui.py` | 1 | naming / mechanics | The sign-in panel names the Store window, and does not offer "Running the server yourself?" (`STORE_BUILD`) | The Store app's server is started only by its own window (the sandboxed sidecar has no command line of its own); audit TF-10 |
| `agentic_os/local_capability_shim.js` | 2 | mechanics | `STORE_BUILD` (set by `local_capability_ui.shim_source`) hides the developer path on the sign-in panel | The Store app's server is started only by its own window; audit TF-10 |
| `agentic_os/projects/context_api.py` | 4 | mechanics | Where a kept key lives is described as "the storage that macOS gives rAIls Apps alone" | The container is the sandbox's storage |
| `agentic_os/projects/local_settings.py` | 2 | naming / mechanics | `app_identity()` gives the pages the app's name and `store: true`; the UI uses it only for the Folders wording (see the UI table). `store: true` comes from `store_build()` (the Store distribution, or a process in the App Sandbox), the same test that makes the server show the suite's model.env lines instead of writing them | Guideline 2.3.8; folder grants; the sandbox writes nothing outside its container |
| `deploy/launcher/src-tauri/build.rs` | 1 | mechanics | Which commands and which capability file each flavour compiles | The flavour's command list is the sum of the rows below |
| `deploy/launcher/src-tauri/src/credentials_key.rs` | 1 | naming | The name of the master key's item in the system key store (`item_service`): the Store flavour and the other builds each keep their own item, so two installs never share a key | Each bundle keeps its own key. Since #1187 every desktop build creates and keeps the key the same way (Keychain, Windows Credential Manager, Secret Service) |
| `deploy/launcher/src-tauri/src/folder_grants.rs` | 2 | mechanics | Security-scoped bookmarks of the folders the person allowed | The sandbox |
| `deploy/launcher/src-tauri/src/main.rs` | 58 | mechanics / naming | Grouped: (mechanics) the Store flavour is macOS only; the UI and links are opened through LaunchServices instead of a private redirect file (`open_link`); folder grants (Folders view, `--folder-grants-on-stdin`, folders handed over by "Open With"); the Docker commands (`docker_available`, `advanced_docker_*`, `list_installable_apps`, `apps_status`, `apply_selected_apps`) are not compiled, because a sandboxed app cannot start Docker. (naming) `FLAVOUR`, the window title, `store_identity`. Tests of either flavour. The `model_*` commands, the credential key record and the `linked_url*` commands are the same in both flavours since #1187 | Docker: the person starts the community suite with its command in Terminal and connects its apps under Connections, as the Sidekick answer "install-editions" says; the sandbox for the rest |
| `deploy/launcher/src-tauri/src/opener.rs` | 3 | mechanics | LaunchServices (`NSWorkspace openURL:`) instead of the redirect file | The sandbox: the browser cannot read a file in the app's container |
| `deploy/launcher/src-tauri/src/sidecar_env.rs` | 4 | mechanics | `STORE_ONLY` settings (`AGENTIC_OS_AGENT_PORTS`, `AGENTIC_OS_DISTRIBUTION`) are forwarded only by the Store launcher; any other launcher refuses them | So that a session variable cannot make another build behave as the Store build |
| `deploy/launcher/ui/app.js` | 14 | naming / mechanics | The window's name, tagline and About values (naming: product, version, build, bundle identifier, the source-access line); the Folders link (mechanics); Docker controls only where Docker is present and not in the Store build (mechanics); the Apps view is the same in both builds (the suite's services from its imported manifest, their status and links, the command that starts the suite, its model.env and Forget): the Store build only says that the suite runs outside the app, and does not name the default state folder (mechanics) | The window follows the launcher's commands (see `main.rs`) |
| `packaging/pyi_rth_mas_distribution.py` | 1 | mechanics | Sets `AGENTIC_OS_DISTRIBUTION=mas` in the Store sidecar before any code runs | The marker itself |
| `scripts/generate_sidecar_env_names.py` | 1 | mechanics | Keeps the Store-only names out of the forwarded list | Same as `sidecar_env.rs` |
<!-- parity-table: end -->

### Not counted, listed for completeness

| Where | What differs | Kind |
|---|---|---|
| `deploy/launcher/src-tauri/tauri.mas.conf.json`, `capabilities-mas/`, `packaging/stores/macos-mas/` | The Store bundle identifier, product name, entitlements, sandbox capability, Info.plist additions | mechanics / naming |
| `packaging/redevops-sidecar.spec` (`SIDECAR_FLAVOUR=mas`) | The Store sidecar is a onedir bundle with the runtime hook above | mechanics |
| `deploy/launcher/src-tauri/tauri.mas.conf.json` (`externalBin`), `packaging/macos/build-mas.sh` | Every desktop build ships the MCP helper `rails-mcp` beside the sidecar (`tauri.conf.json` `externalBin`, staged by `packaging/stage-sidecar.sh`). The Store build installs its own copy with its own App Sandbox and Info.plist instead of the bundler's | mechanics |
| redevops-projects `src/data/appIdentity.ts`, `src/views/Sources.tsx`, `src/views/ContextPlaces.tsx`, `src/components/SetupChecklist.tsx` (`appIdentity.store`, `folders.store`; redevops-projects#82 adds the last one and a guard test that lists every use) | The Folders wording: "reads only folders you allowed in the rAIls Apps window, under Folders" against "You confirm each time you start the app"; the setup card's folder step says to allow the folder in the window first | mechanics |

### Removed by this change

| Was | Now |
|---|---|
| `deploy/launcher/src-tauri/src/linked_apps.rs`: the Apps view of apps that run elsewhere was the Store window's only | **#1187**: the linked-apps commands in every desktop build; the file has no edition branch. **B-M4**: no fixed list of apps or ports any more; both builds show the imported suite's services |
| `deploy/launcher/src-tauri/src/lifecycle.rs`: the stdin line with folder grants and the key record was the Store flavour's | **#1187**: the key record goes to the sidecar in every build; the folder grants are sent from `main.rs` (counted there) |
| `agentic_os/local_agents.py`: only the Store build listened on the stable agent ports and shipped the helper; the DMG, deb and Windows builds told a client to start `node`, which a fresh computer does not have | Every desktop build ships `rails-mcp`, listens on the agent ports and hands out the helper (`tests/test_agent_helper_every_build.py`) |
| `agentic_os/stack_knowledge.py`: the Store build served 5 `STORE_ANSWERS`, the desktop download 51 entries | One set of entries in both editions (`knowledge()` has no branch). Each entry has a part about this app, true in both editions and free of server words, and, where it applies, a part about a server installation or the stack as a whole, after a lead that says so. Entries about installing and running say how each edition does it (`install-editions`) |

## Connectors: the same list in both editions

Connections, Apps lists the same applications in both editions (`agentic_os/app_connections.py`: `OFFERED_CONNECTORS` and `business_specs`).
None is hidden in the Store build. The applications that feed a dashboard are listed first; a connector that nothing in this version reads is
listed under a "Connect only" heading that says so, in both editions.

## Answers to read again after the other workstreams land

The Sidekick setup answers are written against the screens of this version. Read these again when the named change lands:

| Entry | Depends on | What to check |
|---|---|---|
| `credentials` | B: a credential store in every desktop build | The answer says every edition keeps keys encrypted with the master key in the system key store (Keychain, Credential Manager, Secret Service): true only once B lands |
| `set-up-model` | B: one model setting, the Model view in both builds, TF-7/TF-8 | The window's Model view in both editions; what "Use this model" does (TF-8); which local servers are looked for |
| `connect-app` | A: the community suite; this repo: the Connect only heading | The Available tab's headings; the list of applications that feed a dashboard |
| `connect-agent` | The helper in every build (this change) and B | The client settings in each edition: the Store build shows the token once; the others name the token file |
| `install-editions` | A: the community suite's start command, and the Apps view of the window | "its one command in Terminal ... the app's own window shows that command under Apps and does not run it for you" (both editions, B-M4) |
| `run-template` (in `PENDING`, not served) | D: workflow templates launchable from the app | Move it into `STACK_KNOWLEDGE` with D's change and check its words against D's screen |
| `sidekick-help` | redevops-projects: the setup card on Today and Summary | The card's name and where it is |
