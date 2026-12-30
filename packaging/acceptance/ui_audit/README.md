# Real-build UI audit: method, drivers and records

Green test suites missed every user-facing defect of two months of desktop releases. Each was caught only when an independent agent or person drove
the actual installed build through its real UI, on a current OS, with the real OS credential store. So every installer the release manifest
publishes needs a real-build UI audit record (`redevops.real-build-audit/1`) bound to its exact sha256 and its group's source commit.
`scripts/release/release_manifest.py validate` opens and checks that record; see its docstring, sections REAL-BUILD AUDIT and HARNESS PROVENANCE.

This folder holds:

- the method (this file);
- the drivers that earlier audits used to drive the real UI and keep evidence, cleaned and parameterised (`common/`, `macos/`, `windows/`, `linux/`);
- `write_record.py`, which writes an audit record or a re-test record and refuses one the gate would refuse.

`.github/workflows/ui-audit-windows-arm64.yml` runs the Windows driver on a hosted Windows 11 on Arm runner.

## 1. What a real-build UI audit is

An audit counts only when **all** of these hold. The record states each one as a boolean, and the gate refuses any record where one is false.

| Record field | Meaning |
|---|---|
| `real_build: true` | These are the actual installer bytes the manifest names: the signed (and, for macOS, notarized) file, with its sha256 checked before install. The installer is installed through the OS's normal path: browser download and drag to Applications for a DMG, the installer's own wizard for MSI/NSIS, `apt install` for a deb, and the AppImage file run with its own runtime. An unsigned input, a re-signed copy, an extracted payload or a build from source is not the real build. |
| `real_ui: true` | The audit is driven through the app's real UI: the launcher window and the pages it opens in the user's default browser, by an agent or a person. Scripted gates and headless browsers are supporting evidence only. |
| `real_credential_store: true` | The app uses the OS credential store of the audited account: the macOS login keychain, Windows Credential Manager, or the Secret Service of a real login session (gnome-keyring). A null keyring, `REDEVOPS_SECRETS_NO_KEYRING`, an injected key or a key file in place of the store is not real. |
| `scratch_instance: false` | No sandboxed copy, no scratch bundle id, no fake or throwaway HOME, no environment allowlist and no stand-in host process. |

A clean VM, a dedicated OS account or a fresh hosted runner is fine. For a clean install, one of them is required: it is a real installation of the OS used the normal way.

A hosted Windows 11 on Arm runner is real Windows 11 on Arm with its real Credential Manager. It is acceptable for the arm64 installers, for which no other Arm machine is available. The report states its limits: one session, no reboot, no standard user, no LAN.

The earlier Mac App Store build audit (scratch bundle id, null keyring, launcher page rendered in Chromium) is an example of what does **not** count.

Model servers are stand-ins (`common/standin_model.py`). Never use a real key or credential: dummy keys only, kept in a file outside the evidence folder, and logged only as `sha256("Bearer <key>")[:12]`.

## 2. Severity classes

| Class | Record severity | Meaning | What happens |
|---|---|---|---|
| Blocker | `blocker` | The user cannot complete a core journey, loses data or credentials, or is told something false about security. | Fix before publishing. |
| Major | `major` | A journey fails or misleads in a way a real user meets: a false status, a lost setting, a dead end, a wrong platform statement. | Fix and requalify. |
| Minor | `minor` | Wrong or confusing, but it has a workaround and does no harm. | Document and schedule. |
| Cosmetic | `cosmetic` | Wording, formatting or layout only. | Fix if practical. |
| Harness defect | not a severity | The harness failed, not the product: a wrong locator, a missing permission, the session or the VM. | Correct the harness and rerun on the same artifact. |

The gate refuses an installer while any of its audits has a Blocker or Major finding, unless that finding meets both conditions below:

- Its `status` is `fixed-in-this-artifact` or `harness-defect`. Use `harness-defect` when a finding filed as Blocker or Major turns out, on the rerun, to have been the harness.
- Its `evidence` is `{path, sha256}` of a passed `redevops.audit-retest/1` record of **this** installer and **this** audit.

A product fix changes the installer's sha256, so a fixed product is a new installer that needs its own audit. On the same sha256, `fixed-in-this-artifact` fits only a finding that a re-test shows does not occur on these bytes.

Harness defects are listed in the report in their own section, and in the record as `harness_defects`. They are not counted as findings.

## 3. Checklists

Each audit covers the common checklist, then its platform's list. For every item, record what the user sees: a screenshot, the UI tree or text, and the exact words. When something is not covered, say so in a "Not covered" section with the reason.

### Common to every platform

- **Install and first start.**
  - What the installer and the OS show.
  - First start from the menu, Start menu or Finder.
  - A second launch raises the existing window.
  - Closing the window: does it quit, does it warn, what does the open page then say?
- **Launcher window.**
  - Start & open, Check this device (unsupported checks must not be shown as failures), Stop.
  - About / Legal: no internal slot ids, no "private candidate" text on a public build, component counts consistent.
  - Model, AI agents, Apps and Folders views.
- **Browser hand-off.** Start & open opens the user's **default** browser at a one-time link, and the page loads. A page that browser cannot open is a finding (Ubuntu's snap Firefox and `file://` under `~/.cache`).
- **Models.**
  - Local server detection.
  - On-premises address.
  - Hosted HTTPS shape: the outside-the-network confirmation.
  - A keyed server: the key is saved, no file holds it in plaintext, and it is read back after a restart (the stand-in's log shows its fingerprint).
  - Wrong key (401), unknown model (404), server down.
  - Choosing which model is in use.
  - Remove/revoke deletes the key record.
- **Credential store.**
  - The item the app creates: service or target, label, attributes. Never its secret.
  - What happens when the store is locked, absent, or its prompt is cancelled, and whether the app recovers without a restart.
- **Platform wording.** The Security and Models pages name this platform's store (Keychain, Credential Manager or Secret Service), and say true things about where keys live.
- **Folders.**
  - An allowed folder is indexed and quoted in answers.
  - A folder whose permission the user refuses, or that is unreadable, must not be shown as Healthy or Done.
  - A removable drive.
  - One bad folder must not break answers from the others.
- **Sidekick.**
  - Answers through the authorized model, with no invented answer when the model is down.
  - Times shown in the user's zone.
- **Agents.**
  - Connect an agent. The token wording must match where the token really is.
  - The bundled `rails-mcp` lists its tools (`common/mcp_call.py`).
  - `apps_request_install` creates a pending approval; Approve, then "Done and verified".
- **Settings and data across restart, reboot and upgrade.** Notifications, quiet hours, reminders (the time the user typed), approvals, models, agents and folders.
- **Offline.** The app starts, local paths work, and hosted addresses give a clear message.
- **Upgrade from the previous published version.**
  - Create state in the old version, then install over it.
  - What is kept, and what the app tells the user.
- **Uninstall.**
  - What the uninstaller offers.
  - What is left: install folder, shortcuts, data folders, credential-store item, firewall rules, processes.
  - Whether the retention text in the app matches what is left.
- **Accessibility spot checks.** Keyboard-only pass of the launcher. A screen reader where available. Contrast by eye.
  - On macOS, Tab moves only between text fields until System Settings › Keyboard › Keyboard navigation is on (`defaults write -g AppleKeyboardUIMode -int 2`, then reopen the app and Safari); without it a keyboard pass sees focus stay on one button. The macOS drivers run no automated accessibility checker: say so in "Not covered".
- **What shipped (packaging).** Establish each capability from the installed bytes, not the repository: the About record (`Contents/Resources/Licenses/about.json` on macOS: release state, source commit, tree, dirty files, UI bundle pin), the served UI files hashed against the lock, and the frozen sidecar's module list (`packaging/sbom/archive.py` `ExecutableArchive(...).pyz`, run on the controlling machine on a copy of the installed sidecar; it needs PyInstaller, never run the copy). A module that is present can still be inactive: the Projects product integration, which carries the interactive Sidekick views, mounts its routes only when `AGENTIC_OS_PRODUCTS` names a registry, so record the running sidecar's environment variable NAMES (never values) as well. The app's API refuses a top-level browser navigation ("This address is not a page"), so a route cannot be probed by opening it in the browser.

### macOS DMG

- **Download and install.**
  - Download the DMG with Safari in the audited account, so it gets the quarantine attribute. `macos/install_dmg.sh` checks the sha256 and adds the attribute if the file came another way.
  - The DMG window, then drag to Applications.
  - The Gatekeeper dialogs on the signed and notarized app. Record codesign and `spctl` output, and the DMG's stapled ticket (`codesign -dv` prints `Notarization Ticket=stapled`; `stapler` needs the developer tools, which a clean Mac does not have, and calling it there only opens their installer). After a real drag, `macos/install_dmg.sh DMG SHA OUT --verify-only` records these without copying the app again.
  - In a clean VM driven over ssh: macOS keeps `~/Downloads`, `~/Documents` and `~/Desktop` from the ssh shell, so check the downloaded file from a Terminal window in the audited session; there is no `python3` until the developer tools are installed, so run `ax_text.py` and `common/mcp_call.py` on the controlling machine (`UI_AUDIT_REMOTE` runs the app's `rails-mcp` in the VM).
  - Over ssh, App Management protection also keeps the shell from changing anything inside `/Applications/*.app` (for example `xattr -dr com.apple.quarantine` on an unsigned pre-sign build): run such a command from a Terminal window in the session. `gui.js type` goes through System Events keystrokes, which can drop quote characters: prefer a glob (`/Applications/Agentic*.app`) to a quoted path, and check what the Terminal received.
- **Keychain.**
  - The login keychain item (`macos/keychain_check.sh io.redevops.agentic-apps.r0prime.credentials`), with no "Keychain Not Found" dialog.
  - Prompts, and what "Always Allow" and "Deny" do.
  - Cancel, then recover without reinstalling.
  - Lock the login keychain from a Terminal window in the audited session (`security lock-keychain login.keychain-db`). A `security lock-keychain` run over ssh does not lock it for the GUI session, so the app goes on reading its item and the "locked" case is not tested. An app that is already running keeps its unlocked key in memory: quit it, lock, then open it again. Unlock from the same Terminal; never type a password into a prompt of the controlling machine.
- **Privacy prompts.**
  - Documents, Desktop or Downloads (TCC): refuse one and check the folder status.
  - The Local Network prompt on a real LAN; a VM's NAT gateway may not count as a LAN.
- **App lifecycle.**
  - A Finder-launched app gets no shell environment variables: no advice may depend on them.
  - Quit (⌘Q) leaves no processes or listeners.
- **Upgrade.** Replace the app over the previous version: what Finder asks, and what the app says.
- **Clean-up** for a rerun in the same account:
  - quit the app;
  - remove the app from Applications;
  - remove `~/Library/Application Support/io.redevops.agentic-apps*`, and the app's Caches and WebKit folders;
  - run `security delete-generic-password -s io.redevops.agentic-apps.r0prime.credentials`;
  - run `tccutil reset SystemPolicyDocumentsFolder io.redevops.agentic-apps.r0prime`.

  A VM snapshot taken before any install is simpler.

### Windows MSI and NSIS, x64 and arm64

- **Installing.**
  - The signed installer through its own wizard (`windows/install.ps1 -Mode wizard`): SmartScreen and UAC as a user meets them, each page captured.
  - NSIS installs per user into `%LOCALAPPDATA%`; the MSI installs per machine.
  - An MSI installed over an earlier NSIS install must not install into one user's profile.
- **Shortcuts and launch.**
  - Start-menu and desktop shortcuts: target and "Start in".
  - Launch from Start-menu search.
  - Start & open opens Edge (or the default browser).
- **Credential Manager.**
  - The Generic item `io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1` (`windows/credman.ps1`: never the secret).
  - The key's `.enc` record, and no plaintext key in any file.
  - Read back after an app restart, and after a reboot where the machine allows one.
  - Remove deletes the `.enc` record. The master key stays, by design: record it.
- **Browser and platform wording.**
  - Edge must not offer to save the model API key as a password.
  - No `⌘` hints or Unix paths on Windows.
- **Uninstall.**
  - Uninstall with the app running.
  - The NSIS page's "Delete the application data" box as the user finds it, then ticked and cleared (`uninstall.ps1 -AppData tick|untick`, separate installs): ticked must remove the Credential Manager item and the sidecar's folders under `%LOCALAPPDATA%\io.redevops.agentic-apps`; `installed.ps1` lists that folder's entries (`app_data_entries`) and the item's name from `cmdkey /list` (`cmdkey_targets`).
  - What is left: `credentials-key.lock`, the key-check file, `.where` and launcher logs; HKCU ZoneMap writes.
- **arm64 only.**
  - The installed binaries are native arm64: record the PE machine type.
  - The launcher's web view runs on the **evergreen** WebView2 runtime the user has. CI pins a fixed runtime 131 for WebDriver; an audit must not.
  - `.github/workflows/ui-audit-windows-arm64.yml` (section 5) gives the evidence on a hosted Windows 11 on Arm runner.

### Linux deb

- **Installing and launching.**
  - `sudo apt install ./file.deb` (`linux/install.sh`). The desktop entry validates. Launch from the menu (`linux/launch.sh`).
  - The default browser is Ubuntu's snap Firefox: Start & open must open the app there.
- **Secret Service.**
  - The item (`linux/secret_service.py --match application=io.redevops.agentic-apps.r0prime`: never the secret).
  - Locked keyring: Cancel, unlock, then Start & open with a keyed model, without a restart.
  - No session bus: the fallback to a key file, and what the Models and Security pages say about it.
- **Folders.** A removable drive under `/media`.
- **Upgrade.** `apt install` over the previous version.
- **Purge.** What is left in `~/.local/share`, `~/.local/state` and `~/.cache`, and the keyring item.

### AppImage

- **Its own runtime.** Run the file with its own runtime on the architecture it is built for. An extracted payload is not the real build, and neither is an amd64 file under emulation. Record whether it needs libfuse2: stock Ubuntu 24.04 has fuse3 only.
- **Desktop integration.**
  - No menu entry is installed: how a user starts it again.
  - The `rails-mcp` helper is copied to the state folder, so agent configs survive the changing mount path.
- **Data.** Data folders and the keyring item are the same as the deb's, so switching formats keeps state.
- **Upgrade and removal.**
  - Upgrade by replacing the file.
  - Removal: delete the file, then check what is left.

## 4. Drivers

Each driver takes the installer path and sha256 (where it installs) and an output folder, and writes evidence only there. None needs a real credential. None prints a secret, a token or a one-time launch code.

| Platform | Script | Does |
|---|---|---|
| all | `common/standin_model.py` | OpenAI-compatible stand-in, optional key, logs fingerprints only; `make-key`, `fingerprint` |
| all | `common/mcp_call.py` | MCP stdio client for `rails-mcp`; the helper reads the token file itself; with `UI_AUDIT_REMOTE` the helper runs in the VM |
| all | `common/evidence_index.py` | `SHA256SUMS` of the evidence folder; refuses when a file holds the dummy key or a launch code |
| macOS | `macos/install_dmg.sh` | sha256 check, quarantine as a download, Finder copy, codesign/spctl/stapler verdicts |
| macOS | `macos/gui.js`, `macos/drive.sh` | input with CoreGraphics, accessibility tree from System Events, AXPress by name, the window's text through the pasteboard (`text`: fast on long pages), screenshots; local or in a VM (`UI_AUDIT_REMOTE`) |
| macOS | `macos/ax_text.py` | an accessibility dump as visible text with click centres, and as a tree |
| macOS | `macos/keychain_check.sh` | the login keychain item's attributes, never its secret |
| Windows | `windows/install.ps1`, `windows/wizard.ps1`, `windows/uninstall.ps1` | sha256 check, the installer's own wizard with defaults (or silent), each page captured; what is left after uninstall |
| Windows | `windows/uia.ps1` | UI Automation on the launcher window (WebView2), installer dialogs or Edge: dump, invoke, toggle, set (a key from a file, never logged), close |
| Windows | `windows/screenshot.ps1` | the whole desktop of the session, and one window by itself (PrintWindow: what is in front of it does not hide it) |
| Windows | `windows/credman.ps1` | Credential Manager items: target, type, persistence, time, secret size; never the secret |
| Windows | `windows/installed.ps1` | uninstall entries, shortcuts, signatures, data folders, `.enc` records, processes, ports, firewall rules, credential items |
| Windows | `windows/edge_cdp.ps1`, `windows/cdp.py` | the user's Edge with DevTools on 127.0.0.1 (a separate profile, by a machine policy that `-Mode policy` writes elevated, so Edge and the app then run with the user's normal token); the app's tab captured, clicked, typed into and sent keys as user input; a sweep of every page |
| Windows | `windows/audit_session.ps1` | the whole scripted pass the arm64 workflow runs (usable on any Windows machine or VM) |
| Linux | `linux/install.sh`, `linux/launch.sh` | sha256 check, apt install or AppImage placement; start from the menu or the file |
| Linux | `linux/session.sh` | a desktop session for a VM with no display: Xvfb, the systemd user bus with the display in its activation environment (so the keyring's unlock prompt can appear), the real gnome-keyring unlocked as at login, XFCE, the default browser set with xdg-utils (prefer a real graphical login) |
| Linux | `linux/window.py` | the launcher window through tauri-driver and WebKitWebDriver |
| Linux | `linux/browser.py` | the app's pages in the Firefox it opened (Marionette): shots, text, clicks, a sweep |
| Linux | `linux/shot.sh`, `linux/click.sh` | screenshot of the whole screen; a click at a point |
| Linux | `linux/secret_service.py` | Secret Service collections and items, never a secret |

Python drivers run with `python3 -I`. `window.py` and `browser.py` need python3-selenium. `secret_service.py` needs python3-dbus. Everything else uses the standard library, PowerShell 5.1, or the OS's own tools.

## 5. Windows on Arm on a hosted runner

Run the workflow once per installer:

```bash
gh workflow run ui-audit-windows-arm64.yml -R redevops-io/agentic-os -f signing_run_id=52582286135 -f installer=msi
gh workflow run ui-audit-windows-arm64.yml -R redevops-io/agentic-os -f signing_run_id=52582286135 -f installer=nsis
```

The workflow does the following:

1. Downloads `signed-containers-final` from that `windows-signing-r0prime-arm64.yml` run.
2. Checks the installer's sha256 and size against `packaging/release/manifests/r0prime-v0.1.13.json`.
3. Runs `windows/audit_session.ps1`.
4. Uploads the artifact `ui-audit-windows-arm64-<installer>-<run id>`. It holds:
   - `session.json` (every step, ok or error) and `facts.json`;
   - `environment.json` (OS build, WebView2 and Edge versions);
   - screenshots under `shots/` and UI Automation dumps under `ax/`;
   - install and uninstall facts, the stand-in log, the MCP tool list and `SHA256SUMS`.

Inputs beyond the run and the installer:

- `uninstall_app_data` = `default` | `tick` | `untick`: the NSIS uninstaller's "Delete the application data" box (ignored for the MSI).
- `source` = `signing` (default) | `prebuild`. With `prebuild`, `signing_run_id` names a `windows-prebuild-r0prime-arm64.yml` run: its `unsigned-installers` are checked against that run's own `prebuild-manifest` (schema, arch, run id, sha256, size) and the manifest is kept with the evidence. This is a **pre-sign pass** on unsigned bytes, to find Blockers and Majors before signing. It is never `real_build: true` and is never recorded; the record comes from a `signing` run on the signed bytes.

The workflow is not the audit. The auditor:

- reviews every screenshot and dump;
- reruns with `install_mode=silent`, or explores further where the evidence is thin;
- classifies what they saw, writes the report, and records it (section 6).

The harness revision of such a run is `git:<the workflow run's head commit>`, which is a commit on main.

## 6. Writing and checking the record

The publication workflows run `validate --repo .` with no evidence root, so for publication everything below is committed to the repository:

| What | Where |
|---|---|
| the audit record | `audits/<installer sha256>/<name>.json`. The gate reads **every** file of that folder as an audit, and anything else there (a report, a screenshot, a subfolder) refuses the installer. |
| the report | `audit-reports/<installer sha256>/<name>.md` (the gate accepts any path in the repository outside `audits/`) |
| re-test records | `audit-retests/<installer sha256>/<audit name>.<finding id>.json` |

Write the report for publication:

- Use relative paths only. Include no home paths, user names, host names, IP addresses other than loopback, token values or one-time codes.
- Do not commit the raw evidence. Cite each file by its sha256 from the evidence folder's `SHA256SUMS`, because a link to an uncommitted file fails the docs check.
- Run the privacy gate and gitleaks on exactly the files you commit.

The findings file is a list, or `{"findings": [...], "harness_defects": [...]}`:

```json
{"findings": [
  {"id": "W-1", "severity": "major", "status": "open", "title": "One unreadable folder blocks all document answers", "evidence": "shots/A23-add-denied.png sha256 3f65..."},
  {"id": "W-9", "severity": "cosmetic", "title": "Client hints use Unix paths"}],
 "harness_defects": [{"id": "H-1", "what": "UIA watcher hung on WebView2", "handling": "replaced, rerun"}]}
```

Write the record from a checkout whose refs are current. The harness commit must be reachable from `refs/remotes/origin/main` or `refs/remotes/origin/release/0.6.0`.

```bash
git fetch origin main release/0.6.0
SHA=f4045ce6d8548d65827844deccd64d40a31075c54cfcca2619423d9884e0b616
python3 -I packaging/acceptance/ui_audit/write_record.py audit --repo . \
  --installer "dl/Agentic Apps R0-prime_0.1.12_arm64_en-US.msi" \
  --source-commit d4588f2f3358a567191f756740e4bb0d19d4daac --manifest packaging/release/manifests/r0prime-v0.1.13.json \
  --os-version "Windows 11 Enterprise 10.0.26200 ARM64 (hosted windows-11-arm)" --auditor "independent agent (Claude)" \
  --real-build true --real-ui true --real-credential-store true --scratch-instance false \
  --findings findings.json --report "audit-reports/$SHA/windows-arm64-msi.md" --name windows-arm64-msi \
  --harness-commit 0123456789abcdef0123456789abcdef01234567
```

Use `--artifact-sha256 HEX` instead of `--installer` when the file is not at hand.

Two forms name the harness:

- `--harness-commit C` for drivers run from a clean checkout of commit C. Its `packaging/acceptance/ui_audit/` must equal C. This is checked in `--harness-checkout`, which defaults to `--repo`.
- For a hand-run harness, `--harness-scripts-commit C` with `--harness-script PATH...` (or `--harness-scripts-all`). The digest is computed exactly as `release_manifest.py harness-digest --repo . --commit C PATH...` prints it. The scripts must live under `packaging/acceptance/ui_audit/`, `integrated_journey/` or `functional_pack/`.

`write_record.py` runs the gate's own checks: `audit_problems`, `harness_of` and `harness_problems` of `scripts/release/release_manifest.py` in this checkout. It refuses, writing nothing, when the gate would refuse:

- a false real-build boolean or a scratch instance;
- a missing report, or a report under `audits/`;
- an open Blocker or Major;
- an unpublished or dirty harness.

On success it prints the reference for the installer's `qualification` list in the manifest:

```json
{"kind": "real-build-audit", "path": "audits/<sha256>/windows-arm64-msi.json", "sha256": "...", "harness": "git:..."}
```

A Blocker or Major cleared by a passed re-test on the same installer is recorded like this:

```bash
python3 -I packaging/acceptance/ui_audit/write_record.py retest --repo . --artifact-sha256 "$SHA" \
  --audit "audits/$SHA/windows-arm64-msi.json" --finding W-1 --result pass \
  --os-version "Windows 11 Enterprise 10.0.26200 ARM64" --auditor "independent agent (Claude)" \
  --update-audit --status harness-defect --harness-commit 0123456789abcdef0123456789abcdef01234567
```

Exit status: 0 written, 1 refused, 2 usage. The re-test path is unique per installer, audit and finding. `--update-audit` re-checks the audit with the gate before rewriting it; then update the manifest reference to the audit's new sha256.

Then check the whole manifest the way publication will. `--draft` skips only the owner-signed records that do not exist yet:

```bash
python3 -I scripts/release/release_manifest.py validate --manifest packaging/release/manifests/r0prime-v0.1.13.json --repo . \
  --freeze packaging/signing/freeze.json --groups windows-arm64 --draft
```

Each audit is written once. An audit of the same installer with an open finding cannot be left out: the gate reads the whole `audits/<sha256>/` folder.
