# Integrated journey (release gate)

From the installer to cross-app work, on the installed product build. The journey uses real application services with synthetic
business data and a real OpenAI-compatible model server. A person's actions are performed in the app's UI, in a real browser.
Nothing in it is a mock of an integration. A desktop release (and the Store build) is not qualified until this journey passes on
macOS (DMG), the macOS Store build and Linux (deb and snap). These are the `integrated-journey-*` gates in
[`required_gates.json`](../required_gates.json). Windows follows and does not block.

The rule for every step: it never passes unless what it names really happened, and any doubt is a failure. A read of a real
application that fails is a failure, never "unchanged"; a refusal for another cause than the one a step checks is a failure.

## Where it lives and why

It lives here, beside the other acceptance gates, because:

- `gate_retention.py` judges every registered gate from a script in this repository.
- The harness must be public, like the product it qualifies.
- It must run from a checkout of the candidate commit: the suite it starts is that commit's `deploy/apps`.

The UI is driven with Playwright, step by step, with deterministic locators (accessible names, visible words). There is no LLM-driven
browser agent, so a step's result does not depend on a model's judgement or a paid service.

## One command per platform

| Platform | Command |
|---|---|
| macOS, desktop DMG | `python3 packaging/acceptance/integrated_journey/journey.py --platform macos-dmg --installer <app.dmg> --out <new dir>` |
| macOS, Store build | `python3 packaging/acceptance/integrated_journey/journey.py --platform macos-store --installer "<rAIls Apps.app>" --out <new dir>` |
| Linux, deb (Lima VM on a Mac) | `packaging/acceptance/integrated_journey/run_linux_lima.sh --deb <app_arm64.deb> --out <new dir> [--vm NAME]` |
| Linux, snap (Lima VM on a Mac) | `packaging/acceptance/integrated_journey/run_linux_lima.sh --snap <app.snap> --out <new dir>` |
| Linux, CI | `.github/workflows/integrated-journey.yml`: nightly, the newest successful native-packaging run on `main`; by hand, `--ref <branch> -f packaging_run_id=<run id> -f candidate_sha=<commit>` (the nightly retests the newest such run until `native-packaging` is dispatched on `main` again). It checks out that run's commit, builds the suite images from it and installs its amd64 deb (same version as the checkout); a missing or mismatched run is refused, never replaced by another |
| Windows (signing VM) | `pwsh -File packaging/acceptance/integrated_journey/run_windows.ps1 -Installer <setup.exe or .msi> -Out <new dir> -ModelGguf <file.gguf>` |
| Team deployment (template 4) | `python3 packaging/acceptance/integrated_journey/team_journey.py --out <new dir> [--suite-build] [--projects-image REF]` |

What the macOS commands need:

- Python 3.10 or later with `playwright` and its Chromium.
- Docker.
- A free disk for the suite's images.

Run them under `env -i` with a short allowlist (`PATH`, `HOME`, `LANG`, `TMPDIR`, `PLAYWRIGHT_BROWSERS_PATH`). The app runs with a scratch
`HOME` and a null keyring, so the login Keychain is never touched.

The Store build is given as `build-mas.sh --assemble-only` wrote it: `<out>/unsigned/<App>.app`, with `APP-DIGEST.txt` beside it. Its
tree digest must be the one in that file, which is the digest `owner-sign-upload-mas.sh` checks before it signs and uploads. It runs
sandboxed as a copy under a scratch bundle id of this run only (`io.redevops.sandboxspike.isuitef<8 random hex digits>`), so two runs
never share a container. The container is found under the account's real home folder, whatever `HOME` the harness has. The run stops
if that container already exists, and `uninstall` fails if it (or the MCP helper's, `<id>.rails-mcp`) is still there afterwards. One
Store journey runs at a time per account (a lock file at `/tmp/io.redevops.sandboxspike.isuitef-<uid>.lock`, the same
whatever `TMPDIR` is). At its start, it removes the scratch containers an
earlier run left when it stopped before `uninstall`: only folders named `io.redevops.sandboxspike.isuitef<8 hex>` or
`io.redevops.sandboxspike.isuitef<8 hex>.rails-mcp`. The real app's container is never touched.

Every file of the copy that runs is compared with the given app (`install/store-files.json`). Each file is identical, or changed for
one of these reasons, checked where it can be:

- the main executable is the sandbox check host this run compiled (`work/store/sandbox-check-host`), the same bytes once the code
  signature is taken out. It starts the sidecar as the launcher does (no WebDriver exists for WKWebView, so the launcher window itself
  is not driven);
- `Contents/Info.plist` differs only in `CFBundleIdentifier`, which is the scratch id;
- `Contents/MacOS/rails-mcp`, the MCP helper, is the given helper with `mas_bundle.set_helper_bundle_id` applied for the scratch id,
  the same bytes once the code signature is taken out;
- `CodeResources` in a signature folder codesign writes (`Contents/_CodeSignature/` of the app and of each nested bundle the given app
  has), or a file the given app itself has there;
- any other Mach-O file is identical once its code signature is taken out, with nothing after the signature.

Every file keeps the given file's mode, and no file may be setuid, setgid or sticky. Any other difference fails `install`.

Known limit: the Mach-O comparisons leave out the code signature blob, and with it the entitlements the copy was signed with. The
copy's entitlements come from `sign-mas.sh`'s templates in the same checkout, not from the given app, so this check says nothing
about the given app's entitlements. Folder modes are not compared either.

### Development runs and the verdict

Run a qualifying journey from a clean worktree of the candidate commit, for example
`git worktree add --detach ../journey-<sha> <sha>`. Then run every command from that worktree. A checkout with untracked files, or a
harness from another checkout, gives a `REHEARSAL`. On macOS and for the team run, the commit must be read from git. The environment
variables `JOURNEY_REPO_COMMIT` and `JOURNEY_REPO_DIRTY` are accepted only from `run_linux_lima.sh`, for the archive it copies into
the Linux VM (`JOURNEY_REPO_FROM_ARCHIVE=1`).

The verdict is `PASS` only for a qualifying run. Any of these makes a run a development run. Its verdict is then `REHEARSAL` (exit 4)
even when every step passed, and the gates refuse it:

- `--suite-manifest` (a suite someone else started) or `--suite-cmd` (another bootstrap command);
- the builtin model server, or any server that does not answer the language check (see below);
- a checkout that is not its commit: a tracked file changed or an untracked file that is not ignored (`uv.lock` aside; the run's own
  `--out` folder aside when it is inside the checkout), or a commit that is not known. This holds for the repository the journey runs
  on and for the harness's own checkout, and the two must be the same commit;
- on the team journey, a Projects image other than the one `deploy/apps/compose.yml` pins by digest.

`status.py` shows a passed step of such a run as `rehearsal pass`, never `PASS`, and marks its column `REHEARSAL`. Exit 4 is not
`gate_retention.py`'s 3 ("qualified only with the listed exceptions"): a development run is never a qualified one.

`--keep-suite` leaves the suite running and makes `cleanup` fail.

### Secrets

Nothing secret is ever under `--out`. These live in a private `0700` folder in the temporary directory, which `cleanup` removes:

- the suite's state with its `keys.env`;
- the agent's connect answer with its token;
- the app's scratch home with its credential store. For the strict snap it is in `~/snap/<name>/common` instead: the snap has a private
  `/tmp` and may write only its own folders, so a scratch home in the temporary directory hid the agent's token file from the MCP
  helper, which an agent starts outside the snap. `snap remove --purge` in `uninstall` removes it;
- the team tokens.

The one-time launch code is redacted from the sidecar's logs and from failure evidence. The screen that shows an agent's token once is
never captured. Docker runs with a scratch `DOCKER_CONFIG` that has no registry login and no credential helper, because every image
of the suite is public. The engine the person's own configuration points at (`DOCKER_HOST`, or the current context's endpoint) is
passed as `DOCKER_HOST`, and it must be a socket on this machine (`unix://`): a remote engine (`ssh://`, `tcp://`) is refused, and so
is a context that cannot be read. `DOCKER_CONTEXT` is not passed on.

### The model

`--model-server auto` (the default) picks the first of these that is available:

1. **`mlx`**: a small instruct model already on this computer (Qwen2.5-0.5B-Instruct in the Hugging Face cache), served by
   `mlx_lm.server`. macOS on Apple silicon only.
2. **`llama`**: `llama-server` with a `.gguf` file you name in `--model-path`.
3. **`builtin`**: a minimal OpenAI-compatible server. It speaks real HTTP and returns deterministic text, but it is not a language
   model. A run on it is a development run (verdict `REHEARSAL`), and the gates refuse it (`model_server.is_language_model` must be true).

Other options:

- **`url`**: use a model server someone else started on this machine's loopback. `run_linux_lima.sh` uses it to forward the Mac's MLX
  server into the VM. It is refused if `/v1/models` says it is the builtin server.

Whatever the kind, a server counts as a language model only once it answered, through the recording front, a question with one right
answer: "What is the capital city of France?" must come back naming Paris. An echo, a canned reply or the builtin server fails
`model-server`.
- Nothing is ever downloaded by the journey itself. The CI workflow downloads a 400 MB GGUF.

Every call the app makes to the model passes through a recording front (`model/calls.jsonl`). The front records:

- the path and the status;
- the tokens and the finish reason;
- the request and response sizes, with their sha256.

The words themselves are not recorded.

### The suite

`suite-up` runs the public bootstrap in `deploy/apps` with the `workflows` profile, under a compose project of this run only
(`isuite-f-<8 random hex digits>`). It refuses to start if any container, volume or network already carries that project's label.
`cleanup` removes exactly that project. Before the bootstrap, the images of the `workflows` profile are read with `docker compose
config`, with placeholder values for the settings the bootstrap generates. A private image there fails the step, and so does a
compose file that cannot be read. `--suite-manifest FILE` uses a suite that someone else started; that run does not remove it, and it
is a development run. The contract the bootstrap meets is in [`suite.py`](suite.py):

- the command and its arguments;
- `SUITE_PORT_BASE`;
- `<state-dir>/connection-manifest.json`, with per core `base_url` (loopback) and `credentials`, plus `seed`.

The public community suite (`deploy/apps/suite.sh up workflows`) is found first. For it, the harness:

- passes `--project isuite-*` and `SUITE_STATE_DIR`;
- gives every `*_PORT` in `.env.example` one of this run's own ports;
- reads its `connection-manifest.json` (`aos.suite-manifest/v1`, `deploy/apps/MANIFEST.md`). A secret there stays a reference into the suite's
  `keys.env`; it is read when a request is made and never copied into evidence;
- takes the seed ids (the lead, the overdue invoice, the urgent conversation, the mis-keyed payment) from each core's `tenant` and from
  `bootstrap/tenant.json`;
- removes it with `suite.sh --project <it> reset --yes`, then whatever is still labelled with that project.

The effects each workflow template must have are in [`templates.json`](templates.json). That file is the contract with the templates:

- each effect is a count read from the application's own API;
- the count must rise by exactly `delta` after approval;
- it must not change before approval, after a refusal, or on a repeated launch.

Each template runs for its seeded record (`subject`, one of the template's candidates in the kernel's `kernel_id`). The order is:

1. launch, and an approval waits;
2. that run is refused, which frees the record;
3. a new run is launched and approved;
4. a repeated launch sends nothing.

Template notes (from the templates' own real-service run):

- All four templates are model-free. Their launch needs the apps, not the model step. The model steps are still required: they qualify
  Sidekick.
- Lead follow-up and invoice recovery send to an open conversation of the contact in the sending inbox, or open a new one. The probe
  therefore counts outgoing messages over every conversation of the contact.
- The month-end correction cancels the original Payment Entry and submits its amendment. The count of submitted entries does not grow,
  so the probes are the original's cancellation and one submitted amendment (`amended_from`).
- The correction needs a second approver, so it is offered on team deployments only (owner decision, 2026-12-18). On the desktop,
  `month-end-payment-correction-team-only` checks that the installed app does not offer it: its Workflows page draws the other
  templates and has no card for this one (Projects UI v0.5.14, audit B4-05: a one-person app does not show a template that needs a
  second approver; a hosted deployment still shows its card, which says it is for team deployments). The API must still list it,
  as `team_only`. The preview and `POST /api/workflows/runs` must both be refused with the
  server's own team-only reason: 403, `refused`, and the words "Needs a second approver — available on team deployments". A refusal
  for any other cause fails the step. The server refuses the template before it plans anything, in the preview and in the launch, so
  there is no plan digest to send. A digest that is not the plan's would be a 409 `conflict`, which fails. If the preview does show a
  plan, the step fails, and the launch is sent with that plan's real digest. Where the API gives the template's `availability`, it
  must be `team_only`.

The apps are connected the way the launcher connects them. Every build whose `serve` takes `--credentials-key-on-stdin` receives a
credential-store key record first on the tether. The launcher takes that key from the OS secret store. The harness never opens one: it
holds a random key in memory for the journey and sends the same key again on restart.

### The credential store

Every desktop build keeps the person's keys in an encrypted store whose key the launcher takes from the OS store and sends on the
tether. The journey checks the sidecar's half on every platform:

- `credentials-round-trip`: a model key and an app key are saved, the app restarts with the same store key, and both are read back
  and used. The model server receives the same key (a hash prefix in `calls.jsonl`), and the app's check with the real core passes.
- `credentials-other-key`: the app restarts with a different store key, as an OS store that lost or replaced its item would give.
  The app must fail closed and say why. It must not save a new key. With the right key back, both saved keys must work again: nothing
  is orphaned.
- `credentials-no-key`: the same, with no store key at all (the OS store is locked or refused).

In `credentials-other-key` and `credentials-no-key`, the sidecar must still be running and answering. The person must be told why,
in the app's own words: "locked with a different key" for another key, and "credential store is not open" for no key. Those are
`KEY_MISMATCH` and `UNAVAILABLE` in `agentic_os/desktop_credentials.py`.

`os-store` is the launcher's half: the real launcher with the OS store. That is the Keychain on the notarized DMG and the Store build,
Secret Service on GNOME, the key file in the strict snap, and Credential Manager on Windows. The checks drive the launcher window and
the OS store's own tools, so they are done by hand on a scratch user or VM, never on a person's own account. Each check is described
in `OS_STORE_CHECK_TEXT` in [`journey.py`](journey.py):

- 1.x: the DMG and the macOS Keychain;
- 2.1: the Store build;
- 3.x: Windows Credential Manager;
- 4.x: GNOME Secret Service;
- 7.x: a start over SSH with no session bus;
- 8.x: the strict snap's key file. The snap declares no `password-manager-service` plug (by design, `snap/snapcraft.yaml`), so it
  cannot reach a keyring even when one runs, and its supported store is the key file under `SNAP_USER_DATA`. 8.3 checks that store as
  shipped, with a Secret Service running and unlocked: the keyring call is denied and no keyring item is made; the key file, marker
  and records are the user's (files 0600, their folders 0700); saved keys survive an app restart and a snap refresh; removing a key
  in the app deletes its record, and removing the last one leaves the store set up; and the screens, in the text they show, say the
  key is in a file that anyone who can read your files can read: Settings > Security names no other key store, and the Model view
  says the snap is not allowed to use the desktop's keyring (never that the computer has none);
- 9.x: key-file crash recovery;
- 10.1: a key mismatch, with and without saved records.

The checks are recorded as JSON in a folder that also holds their evidence files:

```json
{"schema": "redevops.os-store-record/1", "scratch_system": true, "system": "scratch macOS user on ...", "platform": "macos-dmg",
 "installer_sha256": "<the sha256 of the installer the journey installs>",
 "checks": {"1.1": {"pass": true, "evidence": ["shot.png", "ls.txt"]}}}
```

`--os-store-record FILE` passes the record to the journey. The step requires all of these:

- `scratch_system: true`;
- the journey's platform;
- the sha256 of the installer this journey installed;
- every check the platform needs, passed;
- evidence files that exist beside the record.

The record and every evidence file are hashed into `journey.json` (`os_store_record`). The checks each platform needs:

| platform | checks |
|---|---|
| macos-dmg | Developer ID-signed: 1.1-1.4, 10.1; ad-hoc signed (a candidate): 1.1-1.3, 10.1 |
| macos-store | 2.1, 10.1 |
| linux-deb | 4.1-4.4, 7.1, 7.2, 9.1, 9.2, 10.1 (5 and 6, KDE and KeePassXC, are recommended) |
| linux-snap | 8.1-8.3, 9.1, 9.2, 10.1 |
| windows | 3.1-3.4, 10.1 |

Without a record, the step fails as "not run here".

On macos-dmg the step reads the installed app's own signature (`codesign -dvvv`). With the `Developer ID Application: ... (Q8A92DM4T7)`
chain and `TeamIdentifier=Q8A92DM4T7`, 1.4 is required: a copy re-signed with the same Developer ID reads the key back with no
access prompt. With `Signature=adhoc`, 1.4 is not required: an ad-hoc build's Keychain item is bound to its cdhash, so a re-signed
copy is always asked about twice (the item's ACL, then its partition). Anything else, or a signature that cannot be read, requires
1.4. `journey.json` (`os_store_record`) names the checks required, the signature kind, team id and cdhash it was decided from, and
any check the record holds that was not required, with its own status, as "recorded, not required"; such a check does not decide
the step.

### Template 4 on a team deployment

`team_journey.py` is the `integrated-journey-team-template4` gate. It starts the public suite (`suite.sh up workflows`) under a compose
project of its own. It then restarts the suite's Projects service as a team runs it:

- governed writes are on (`AGENTIC_OS_WRITES_DIR`), and so are payment corrections (`AGENTIC_OS_PAYMENT_CORRECTIONS=1`);
- the bank's statement export holds the seeded payment at the amount the bank received (`AGENTIC_OS_BANK_STATEMENTS_DIR`);
- ERPNext is connected by its compose address, with the suite's keys passed by reference;
- the tenant has an approver credential (`AGENTIC_OS_APPROVER_TOKENS`), with `writes:decide` in its limits, and the deployment has an
  admin token (`AGENTIC_OS_CONTROL_TOKEN`);
- `AGENTIC_OS_PEOPLE` says which person holds each credential.

`--projects-image` runs another Projects image. The run qualifies only if that image is the one `deploy/apps/compose.yml` pins, by
digest: one of the image's repository digests must equal the pin (`projects_image.is_compose_pin`, which the gate requires). Any other
image makes the run a `REHEARSAL`.

Separation of duties compares people, never credential names. The mapping is
`{"robin": ["operator", "admin"], "sam": ["approver:<tenant>"]}`:

- robin holds two credentials: the suite's operator sign-in (HTTP Basic) and the admin token;
- sam holds the tenant's approver credential.

The steps are:

1. robin launches the correction for the seeded mis-keyed payment with the operator sign-in. An approval waits, and ERPNext is
   unchanged.
2. robin's approval with that credential is refused.
3. robin's approval with his other credential, the admin token, is refused too: one person with two credentials.
4. Projects restarts with sam's credential named for nobody. That credential's approval is refused (fail closed). Projects then
   restarts with both people again.
5. sam refuses the run, and nothing changes.
6. A new run is approved by sam. The original Payment Entry is cancelled and one amendment is submitted, both read back from
   ERPNext.
7. A repeated launch changes nothing.

Each refusal must be the server's own separation-of-duties refusal: HTTP 403, error `refused`, with the words "(separation of
duties)" from `agentic_os/governed_writes`. A failed sign-in, a credential without the right to decide, or a wrong digest fails the
step. Before the attempt, that credential must read the waiting request with its digest (HTTP 200). Before and after, the request
must be `pending` and its run stage `waiting_approval`. ERPNext must be read as a count before and after, and be unchanged; an
unreadable ERPNext fails the step.

The positive control: the approver's credential that was refused while it was named for nobody approves the second run
(`correction-approve`) once it is named for sam again.

`tested.json` names the Projects image that ran, by the running container's image id (sha256), with its repository digests. A restart
onto another image fails.

The admin and approver tokens are random. They are written to a 0600 env file in the private folder, never into the evidence, and
cleanup deletes them.

## The result

`<out>/journey.json` (`redevops.integrated-journey/1`) holds one row per step with:

- `id`, `status` (`pass` or `fail`) and `seconds`;
- `detail`;
- `evidence` (paths relative to `<out>`, including screenshots under `screens/`);
- `blocked_by`, when a step could not run because a step it needs failed. Such a step is recorded as `fail`, never as `pass`.

The file also holds:

- `installer_sha256` (the same as `tested.json`'s), the installer and sidecar sha256;
- `repo_commit`, `repo_dirty`, `harness_commit` and `harness_dirty`. The Linux VM gets an archive of the commit, so
  `run_linux_lima.sh` passes them in. It copies the working tree's files into the VM only when the checkout is not its commit, and then
  only tracked files (`checkout_state.sh overlay`): never an ignored or untracked file such as `deploy/apps/.suite/` or a keys file;
- the model server facts, including its language check;
- the suite facts: `bootstrap`, `given_manifest`, `given_command`, the images and the manifest's sha256;
- `qualifying` and `non_qualifying` (why a run is a development run);
- `evidence_sha256`: the sha256 of every other evidence file (`model/calls.jsonl`, screenshots, logs, `tested.json`);
- `summary` (with `first_failures`) and `verdict`.

`<out>/tested.json` names the installer for `gate_retention.py`. `status.py <out> [<out> ...]` prints a step-by-platform table.
The process exits 0 only on `PASS`.

`gate_retention.py` judges each platform's run separately. Every hand-run gate of one platform must have started the same sidecar
(`one sidecar` is per platform). The platforms' sidecars differ by nature: Mach-O, ELF, and the Store copy's re-signed one.

## Windows runbook (signing VM, Docker Desktop)

Windows runs the same journey. It does not block a release.

1. On the VM, install or check the following:
   - Docker Desktop, set to Linux containers. Give it at least 16 GB of memory.
   - Git and Python 3.12.
   - `python -m pip install playwright==1.56.0`, then `python -m playwright install chromium`.
   - `llama-server.exe` (a llama.cpp release for Windows), on `PATH`.
   - The model file, `qwen2.5-0.5b-instruct-q4_k_m.gguf`, copied to the VM.
2. Check out the candidate commit of this repository. Copy the unsigned candidate installer (`.exe` or `.msi`) to the VM.
3. Run the following from the checkout. Use a new `-Out` directory for every run:

   ```powershell
   pwsh -File packaging/acceptance/integrated_journey/run_windows.ps1 -Installer C:\candidate\setup.exe -Out C:\journey\run1 -ModelGguf C:\models\qwen2.5-0.5b-instruct-q4_k_m.gguf
   ```

   The script checks its prerequisites first and stops (exit 2) naming the ones that are missing.
4. Copy `C:\journey\run1` back next to the other platforms' evidence. `status.py` adds the run to the table.

What differs on Windows:

- The installer runs silently (`/S`, or `msiexec /qn`) and is removed with its own uninstaller.
- The app's sidecar is the installed `redevops-sidecar.exe`.
- The suite needs `deploy/apps/bootstrap.ps1`, or a bootstrap that runs under Docker Desktop.
