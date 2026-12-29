# ReDevOps Launcher — the desktop shell

A native window (Tauri 2) around **the same Today-first UI the browser shows**, plus a tray, deep links, window restore and
OS credential storage. It is a delivery surface, not a control plane — it owns no approvals, notification state, navigation or
business logic. **Read [DESKTOP.md](DESKTOP.md)** for the architecture, the credential model, health states, what is verified
and what is deliberately not built yet.

```
Desktop shell (this dir)
  ├─ connection screen  → which deployment (URL on disk, token in the OS keychain) · unavailable / unauthenticated / incompatible
  ├─ the deployment's own UI loaded in the window — the very page the browser shows (no copy)
  ├─ tray + deep links (redevops://open?section=…&item=…) + window restore + single instance
  └─ local runtime: "Use this computer" starts the frozen sidecar (`redevops-sidecar serve`); Docker is an opt-in advanced tier
```

> Older text below this point describes the original P0.1 launcher scaffold; the bootstrap/acceptance material is still accurate,
> the "Install / Start → docker compose" flow is not how the shell works any more.

The brain is `agentic_os/mission/bootstrap.py`:
- `bootstrap(outcome, catalog, …)` runs the full vertical — **device posture (P0.2) → default LLM
  (no creds needed) → resolve plan (P0.3) → governed install: park/approve/execute (P0.3.5) →
  auto-provision app keys on-device → plain-language notices**.
- `python -m agentic_os.mission.bootstrap` prints a device-readiness report: "verified" or "not verified", one line per check with its reason (exit 0 once printed).

## Why a launcher (and what it is NOT)
"One-click" honestly means *one action* that runs an agent-guided sequence — not that every
configuration happens with zero interaction. The launcher shells out to the tested Python brain and
to `docker compose`; it holds **no business logic**. On Windows it must ensure the **WSL2** Docker
backend is present (the rootless containment membrane needs a Linux/POSIX host that enforces memory limits, so it is also unavailable on macOS — see `device_posture` and `docs/RUNNING_AGENTIC_APPS_LOCAL.md`); the
device report will say `local_container: deny … run inside WSL2` when it isn't.

## iOS / Apple
iOS **cannot host** the runtime (no daemons/containers). The Apple story is a separate thin
**SwiftUI Mission client** that talks to a deployed instance's API over Tailscale (watch missions,
approve/deny HITL, view evidence) — it is not this launcher and not a Runtime node.

## Acceptance (P0.1) — the bar is the user journey, not the build
P0.1 is **not** done when `cargo tauri build` succeeds. It is done when:

> A non-technical user starts from a **clean Windows 11** machine and reaches the **first
> verified Mission** — without opening a shell or editing any configuration.

That end-to-end path (Sentinel prerequisites → default LLM → Sidekick outcome → install →
Twenty key provisioned → Mission parks → approve → executes → **survives a reboot**) is the real
proof. See [ACCEPTANCE.md](ACCEPTANCE.md) for the exact steps and the snapshot matrix.

## Test environment — a Proxmox Windows 11 VM (not a dev laptop)
Windows is tested on a **Win11 VM on our Proxmox host**, provisioned like a *customer* machine
(no dev tools pre-installed) so the installer's prerequisite detection is actually exercised.
Provision it with [`provision-win11-vm.sh`](provision-win11-vm.sh); snapshot to pristine and
re-run the installer repeatedly. Tauri recommends real VMs / CI over Linux→Windows
cross-compilation, and MSVC + WebView2 are present natively in the VM.

```bash
# prereqs: Rust, Node, and the Tauri CLI (cargo install tauri-cli), plus Docker Desktop
cd deploy/launcher
cargo tauri dev        # run the app
cargo tauri build      # produce a .dmg (macOS) / .msi (Windows)
```

Distribution: notarized `.dmg` + `brew install --cask` (macOS); `.msi` + `winget` (Windows).

**macOS + iOS are not virtualized on this PC Proxmox box** (Apple's licence permits macOS
virtualization only on Apple hardware, and there is no supported iOS VM image — the route is
Xcode + the iOS Simulator on a Mac). Those targets use a **hosted/rented Mac**; a physical
iPhone is only needed later for push/backgrounding/Keychain/real-network acceptance.

## Native control plane lifecycle (`src-tauri/src/lifecycle.rs`)
The frozen sidecar is a PyInstaller onefile executable: a bootloader process plus a Python child that
owns `127.0.0.1:8787`. The launcher therefore treats it as one unit:
- **Start** spawns the sidecar as `serve --exit-on-stdin-eof` with `PROJECTS_PORT=0` and
  `AGENTIC_OS_HANDOFF=stdout`, in its own process group (Unix) / a Windows Job Object with kill-on-close.
  It reads the single hand-off line (port, one-run secret) from the sidecar's stdout, then proves with
  the HMAC handshake that the process on that port is the one it started
  (`src/capability.rs`, `src/launch.rs`, contract in `docs/LOCAL_API_SECURITY.md`). A stale or foreign
  listener cannot answer the handshake and is never adopted; nothing is opened before it passes.
- **Start & open** / `open_ui`: every click re-proves the sidecar (3 bounded attempts; a busy sidecar is
  never stopped), opens a new sign-in transaction and opens `http://127.0.0.1:<port>/#tx=<id>` in the
  system browser (Linux: the URL itself; macOS and Windows: a private redirect page, a 0600 file in a 0700
  per-user directory, deleted after 60 s and on exit). The id is not a credential: the page signs in with
  a verifier it keeps in memory, approved at once only when its connection belongs to the same OS account,
  otherwise by the person, who types the code the page shows under **Sign-in requests** in this window (the
  window never shows codes; `docs/LOCAL_API_SECURITY.md` 4.3). A failed open revokes the transaction and denies
  any request that already named it. The launcher window stays the control panel and never loads the
  sidecar origin. A leftover v0.3.2 sidecar on port 8787 is only reported as a warning.
- **Stop** and **quit** (`RunEvent::Exit`) close the sidecar's stdin pipe and send SIGTERM to the
  process group, wait up to 3 s, then SIGKILL the group / terminate the job.
- If the launcher itself dies (crash, SIGKILL) the OS closes the pipe; the sidecar sees EOF and shuts
  down cleanly, so the bootloader removes its `_MEI*` temp dir. A hard kill of the whole sidecar group
  (the forced stop after the grace period) cannot clean it: that leak is a documented limit.
- Checks: `cargo test` (this crate; `-- --ignored --test-threads=1` with `RDO_SIDECAR` or `RDO_TEST_PYTHON` runs the
  real-sidecar handshake tests (sequentially: the flood test exhausts loopback ports for parallel tests), plus `RDO_STALE_SIDECAR` for the stale v0.3.2 refusal),
  `packaging/check-sidecar-lifecycle.py` and `packaging/check-sidecar-locales.sh` against a frozen sidecar. The Windows paths are compile-checked
  only and still need a run on a Windows host.

## What the sidecar inherits (`src-tauri/src/sidecar_env.rs`)
A launcher started from Finder, the Dock, the Start menu or a desktop session holds whatever that session exported:
cloud keys, registry tokens, other programs' secrets. The sidecar is the runtime, so it receives every variable the
runtime's own code reads and nothing else. Every sidecar launch (start, device check, agent commands) clears the
launcher's environment and passes, by name:
- the base names a process needs: `PATH`, `HOME`, the temporary directory, locale and time zone, the XDG directories,
  the user name and, on Windows, the system variables (`SystemRoot`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, ...); on
  Linux also `DBUS_SESSION_BUS_ADDRESS` and `XDG_RUNTIME_DIR`, which the OS keyring (Secret Service) needs; proxies and
  certificate authorities (`HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, ...);
- every variable the runtime's code reads, listed in `src-tauri/src/runtime_env_names.txt`: model-provider keys
  (`OPENAI_API_KEY`, `GROQ_API_KEY`, `GEMINI_API_KEY`, ...), channel and gateway tokens, the permissions key, the keys
  and URLs of the integrations (HubSpot, ERPNext, Twenty, Chatwoot, ...), Vault and secret-store settings, and the
  platform's own settings. The list is generated from the source by `scripts/generate_sidecar_env_names.py`;
  `tests/test_sidecar_env_names.py` fails when the code starts reading a name the list lacks. The Mac App Store build
  (feature `mas`) compiles in `src-tauri/src/runtime_env_names_mas.txt` instead: the same list without the names the
  generator's `NOT_IN_THE_STORE` leaves out, each for a stated reason (today `DOCKER_HOST`, which only the container-engine
  check reads and which the sandboxed Store sidecar cannot use);
- the variables the runtime reads indirectly: the one `REDEVOPS_KEEPASSXC_PASSWORD_ENV` names, each
  `AGENTIC_OS_CHILD_ENV_<TOOL>` setting and the names it lists, and each `AGENTIC_OS_<TOOL>_CREDENTIALS` setting and the
  variables its `env:` references name;
- the names you list in `AGENTIC_OS_SIDECAR_ENV` (comma- or space-separated): a variable a key reference reads
  (`key_ref = env:MY_KEY`) or a tool started by the runtime needs.

A name that makes a process load other code (`LD_*`, `DYLD_*`, `PYTHONPATH` and the other Python start-up hooks,
`NODE_OPTIONS`, ...) never passes, whatever lists it. Nothing passes because of its prefix or shape: the session's other
credentials (cloud, registry, payment, ssh agent, kubeconfig) stay behind.

What changes for an existing install: a variable the runtime does not read itself (for example a key read through
`key_ref = env:NAME`) must be named in `AGENTIC_OS_SIDECAR_ENV`. An allowlist is not isolation: the sidecar runs as the
same user and can read that user's files; the list closes inheritance, one route by which a session's secrets reached
the runtime and its children. Values are not inspected, so a URL setting that carries `user:password@` passes as it is.
Checks: `cargo test sidecar_env` (canary variables planted in the parent, and a real child started the same way).

## Webview security and the About / Legal view (RC3)
- **Window name.** The window title, the page `<title>` and the page heading are `Agentic Apps R0-prime`
  (`packaging/identity.json`); the page carries the line "<release state>, release line r0-prime." (the build's state from its
  About record, `build.release_state`: "Private candidate", "Release candidate" or "Release"; the page's own text, shown when the
  record cannot be read, is "Private candidate"; `packaging/release_state.py`) and no
  logo (the six bundle icon files are the rAIls mark generated by `brand/rails_mark.py`, see `src-tauri/icons/README.md`;
  they replaced the temporary neutral artwork of D-LIC-11 option b, and the previous letter mark is not retained).
  The Mac App Store build (cargo feature `mas`) names itself `rAIls Apps`, its App Store record's name: the launcher
  sets the window title at start, and the page replaces its title, heading and tagline and drops the release line and the
  candidate and Docker wording once the launcher answers `flavour` with `mas` (docs/release/MAC_APP_STORE.md section 11).
- **Content Security Policy** (`tauri.conf.json` `app.security.csp`), exactly:
  `default-src 'none'; script-src 'self'; style-src 'self'; img-src data:; connect-src ipc: http://ipc.localhost; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'`.
  The page logic is the external `ui/app.js` and the styles `ui/app.css`: no inline script or style, no
  event-handler attribute, no `eval`. `connect-src` admits only Tauri's IPC transport (`ipc://localhost` on
  macOS/Linux, `http://ipc.localhost` on Windows); if a webview blocks it, Tauri falls back to its postMessage
  channel. `img-src data:` is only the empty `data:,` favicon. Tauri appends the hash of `app.js` to
  `script-src` at run time. The webview never loads the control plane's origin (the browser does).
- **Least privilege.** `capabilities/default.json` lists only `allow-<command>` for the app's own commands
  (generated from `APP_COMMANDS` and `DEFAULT_ONLY_COMMANDS` in `build.rs`); no `core:*`, shell, fs, http, opener or other plugin permission.
  The Mac App Store flavour (`cargo build --features mas`, or `cargo tauri build --config tauri.mas.conf.json`) compiles
  `capabilities-mas/mas.json` instead: no Docker or compose command, the Folders view and the Store identity, and
  LaunchServices to open the browser (`docs/release/MAC_APP_STORE.md` section 11). Both flavours have the Model view and the
  same Apps view: the imported suite's services with their status and Open (`linked_urls_status`, `linked_url_open`), the
  command that starts the suite (shown, never run: the launcher does not run `suite.sh`), the suite's model.env with Forget,
  and the connections (`config_action`, the sidecar's `config` command); both hand the sidecar the
  credential store's key on its stdin (`src/credentials_key.rs`: Keychain, Credential Manager or Secret Service; section 14 there).
  Apps › "Import suite connections" opens the system's file chooser: the person picks `connection-manifest.json` and its
  `keys.env` in the folder `./suite.sh up` printed. The page sends their texts (bounded by the launcher), never a path, so the
  import also works in the Store build's sandbox; the sidecar resolves the manifest's key references from the chosen keys text. A connect field whose name says url or address follows the linked-address rules.
  One copy of the launcher runs per user (`<app data dir>/launcher.lock`); a second one asks the first to show its window
  (`<app data dir>/launcher.show`) and exits.
  `src/guard.rs` is a navigation guard: the webview can only be at the app's own origin
  (`tauri://localhost`, `http(s)://tauri.localhost`, `about:blank`); anything else (including `127.0.0.1`) is cancelled.
- **Remove container data** (advanced section) needs two clicks: the webview has no native dialogs (confirm/alert/prompt are
  silent no-ops in the macOS WKWebView), so the first click arms the button (announced in a live region) and a second,
  deliberate click runs it. A confirming click or Enter within about 800 ms of arming is ignored (a double-click, two quick Enter
  presses or a held key never run it): the button reads "Armed: confirm available in a moment" and is `aria-disabled` (it keeps
  keyboard focus), then "Click again to confirm: remove container data". Escape, leaving the button, any other click or the 8 s
  time-out (counted from the first click) disarms it. A single click never runs it.
- **Navigation origin per OS.** `tauri://localhost` everywhere; `http(s)://tauri.localhost` only on Windows; `about:blank` is
  refused. **Signals.** SIGTERM/SIGINT/SIGHUP request a graceful `exit(0)` (`src/signals.rs`, no new crate), so the Exit hook
  stops the control plane and deletes the redirect pages; a second signal or 5 s without exit forces the same cleanup.
  SIGKILL cannot be handled: the sidecar still stops through its stdin tether and the redirect pages (0600, 60 s) stay until the next sweep.
- **About / Legal view** (footer button "About / Legal"; Escape or Back returns). Two read-only commands,
  `about_info` and `about_text(slug)` (`src/about.rs`), read the app's own `Licenses/about.json` (schema
  `redevops.about/1`, written by `packaging/notices/generate_about.py`) and one of six fixed text files.
  The page never passes a path: the name must equal one of the six constants, the file must be a regular
  file under the size limit (2 MiB record, 4 MiB text), listed in the record with a sha256 that matches, and
  valid UTF-8. No network, no sidecar: it works with the control plane stopped. Each legal slot is shown with the record's own text and its fixed state tag (pending, approved-verified, unverified-draft; not-applicable is hidden), as text only; the
  view states that nothing in it is a legal statement or clearance, and `about.rs` refuses a record whose slots do not follow `redevops.about/1` (old `placeholder`/`filled` states included).
- Tests: `cargo test` (context CSP/page/ACL checks, `about.rs`, `guard.rs`), `tests/test_launcher_tauri_config.py`,
  `tests/test_launcher_about_contract.py`, and `tests/test_launcher_page_browser.py` (headless Chromium with the same
  CSP header and a stub `__TAURI__`; `RDO_BROWSER_TESTS=1`, `RDO_AXE_JS=<axe.min.js>`; axe-core 4.10.3 and 4.11.3 both pass, 106 tests each, including the Apps and AI agents views). **CI does not run `tests/test_launcher_page_browser.py`** (no workflow sets those two variables, so it is skipped there); run it locally with an `env -i` allowlist before a launcher change. The real WKWebView/WebView2,
  Tauri's injected scripts and the ACL at run time are covered only by the GUI acceptance checklist (rows D-05 to D-11).

## Status — precise

**Software vertical: COMPLETE** — posture → LLM/PAIR resolution → capability plan → governed
install (park/approve/execute + saga) → on-device provisioning → durable ledger + telemetry →
bootstrap. Fully unit-tested, and exercised end-to-end by
[`acceptance_check.py`](acceptance_check.py) (`python deploy/launcher/acceptance_check.py` →
all-PASS JSON artifact).

**Physical validation:**
- **PAIR / Ollama runner** (`agentic_os/mission/pair_real.py::RealPairRunner`): **IMPLEMENTED,
  NOT HARDWARE-VALIDATED.** Shells to the PAIR installer + Ollama per the docs; structurally
  wiring-tested (`tests/test_pair_real.py`), but never run against a real PAIR install. Validate
  on a GPU/PAIR host before relying on it.
- **Windows launcher** (this `src-tauri/` + `ui/`): **IMPLEMENTED / SCAFFOLDED, NOT
  INTERACTIVE-VALIDATED.** Not compiled here (no Rust/Tauri toolchain, no GUI); build/run in the
  Win11 VM per [ACCEPTANCE.md](ACCEPTANCE.md).
- **iOS Mission client**: **NOT IMPLEMENTED.**

"Complete" above means the *software* is complete and tested; it does **not** mean validated on
target hardware. The three lines above are the source of truth for what has and hasn't been proven
on a real machine.

## Acceptance
Run the single executable definition of "the installer works on a customer machine":
```bash
python deploy/launcher/acceptance_check.py            # simulated (stub runners) — CI-runnable
python deploy/launcher/acceptance_check.py --live     # on a target with PAIR + Docker
```
It emits `{acceptance_version, passed, platform, mode, steps{posture, inference_resolution,
approval, local_ai_install, app_provisioning, first_mission, verification, restart_recovery,
idempotency}}`.

## Uninstall (Windows & macOS)
Two layers — the stack, then the launcher app.

**1. Remove the stack** (in the launcher, or by hand):
- **Uninstall (keep my data)** → `docker compose down --remove-orphans` — removes containers, keeps
  the data volumes and the on-device keys.
- **Remove everything** → `docker compose down -v --remove-orphans` — also deletes the data volumes
  (the UI confirms first). To also remove provisioned credentials + local AI, the governed
  `agentic_os.mission.uninstall.uninstall(..., remove_data=True, remove_local_ai=True, confirmed=True)`
  flow tears down modules, deletes the on-device secret files, and runs `PairRunner.uninstall()`.

**2. Remove the launcher app:**
- **Windows:** `winget uninstall ReDevOps.Launcher` (or Settings → Apps → ReDevOps Launcher → Uninstall).
- **macOS:** drag **ReDevOps Launcher** from Applications to the Trash; remove leftovers with
  `rm -rf ~/Library/Application\ Support/io.redevops.launcher` and, if present, the on-device secrets
  at `~/.redevops/secrets`.

Docker Desktop / WSL2 and any local AI (PAIR/Ollama) are left in place unless you chose the full
wipe — they're general tools you may use for other things.
