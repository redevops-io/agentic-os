# Manual verification of the signed NSIS setup

Why this exists: the NSIS setup is compiled from an installer script. The automatic comparison of the signed installers (`windows_payload_compare.py`, `windows_container_verify.py`) opens the setup with 7-Zip and compares
the FILES in it with the qualified unsigned setup's; the script itself (what the installer writes, runs and registers at install and uninstall time) cannot be extracted with the 7-Zip build used and is therefore NOT compared
automatically. The release gate `windows-nsis-script-person` (`required_gates.json`, kind `nsis-manual`) closes that gap with a person's verification of what the setup DOES. Nothing else covers it.

What the tests of this repository check (`tests/test_nsis_manual_verification.py`, `tests/test_nsis_state_diff.py`) is the tooling and the gate: that the diff tool flags every kind of change it is meant to flag, and that the gate
refuses a record that is incomplete, unbound, unsigned, or backed by captures that are links, placeholders or the wrong type. They do not check what the person saw. The capture script and the diff tool were exercised end to end ONCE on a
hosted Windows Server 2022 runner (administrator, no snapshot to revert to, so the unsigned and the test-signed setups were installed one after the other on the same machine): the self-test, the identities, five snapshots, the diffs, the
comparison, the Process Monitor pass and the network capture ran, and the gate's own capture checks passed on those real files except where the run could not meet them (below). That run found that the first draft hashed every file of
ProgramData and walked links, which took more than 45 minutes on that machine (now: names and sizes everywhere, the hash only in the install folder, no links followed; a snapshot takes about 16 seconds warm and about 3 minutes cold on a machine
with 800 000 files), that Process Monitor's own driver and registry keys polluted the state diff (now a separate pass), that Windows writes caches whenever a setup runs (`os_noise`), that the `EstimatedSize` of the Uninstall entry differs by the
size of the signatures, and that the uninstaller of the earlier builds leaves a registry key behind (below). It has not run on Windows 11, on a clean virtual machine reverted between runs, as a standard user, on the release candidate, or with the real signature.

**First calibration finding, and what the owner decided:** on the unsigned setup and on the test-signed setup of the builds before the fix (0.1.9, 0.1.10), uninstalled silently (`/S`), the uninstaller removed every file of the install folder and the Start Menu shortcut, and left
`HKEY_CURRENT_USER\Software\ReDevOps.io LLC\Agentic Apps R0-prime` with its `(default)` value (the install folder's path) and the vendor key above it. The owner decided that this is fixed in the installer, not allowed: the installer hook of PR #1005
(`deploy/launcher/src-tauri/windows/installer-hooks.nsh`) makes the uninstaller remove the product key always and the vendor key `HKCU\Software\ReDevOps.io LLC` only if it is empty. So the installer is EXPECTED to remove both keys on a true uninstall, and the footprint does NOT list them in
`allowed_leftovers`: a leftover product key, or an empty vendor key, is a C13 FAILURE; a vendor key that still holds other content is kept by the hook, and the person explains in C13's `detail` what it holds and why it is not the product's. C13 is only expected to pass on builds that include
that fix, and the fix was verified on a hosted runner with a stub payload only (not the real payload, not signed, not a clean Windows 11): a person runs C13 against the exact candidate installers, never against 0.1.9 or 0.1.10.

## What this does not prove, stated plainly

* The gate cannot verify that the performer is a person and not an automated agent, that they are independent of the build, or that they really did the steps. Those three flags (`person`, `not_build_author`, `not_signer`) are
  ATTESTATIONS the owner relies on. What the gate does check is that the owner named this verifier (below), that the record carries a signature by the key the owner listed, and that the captures are internally consistent and made
  by this repository's tool. It does not claim machine enforcement of independence.
* One install is one path through the installer script. A script can branch on the user name, the date, the machine, the locale or the presence of a file; one run does not see the other branches. The mitigations are the second run
  under a different user name and date (S3) and the standard-user run; they reduce the gap, they do not close it. The record states this (`limitations.condition_dependent_script_acknowledged`).
* Static check of the installer script: NOT possible with the tools in use (the script is not extractable by the 7-Zip build). The record says so (`limitations.static_header_check.performed: false` with the reason). If a tool
  that extracts the script appears, this document is changed, in a reviewed change, to require the comparison of the script with the qualified unsigned setup's.
* The snapshot covers the places listed under "What is captured". It does not list files elsewhere in `C:\Windows`, on other drives, nor the contents of registry hives other than those loaded; the process capture (Process Monitor)
  covers every write the installer's processes make, wherever it is, and is the second line for C9.

## Who

* A PERSON, with a name and an organisation. Not an AI session or any automated agent, not a script. The gate cannot check this: the owner is the one who knows who they chose.
* Not an author of the build: no commit of theirs in `packaging/`, `deploy/launcher/` or `agentic_os/` of the candidate's history since the previous release, and not part of the team that ran the signing.
* Not the holder of the release key: the key that attests the record is NOT `SHA256:wUoE8wxKJpmtTH7GqWXMIl9/BW0SH1Isc5/w9HEiwqA` (the gate refuses a record signed with it).
* Chosen by the owner, in two steps that are both the owner's: (1) the person's public key is listed in `packaging/signing/nsis-verifiers.allowed-signers` (namespace `redevops-nsis-manual@v1`) by a reviewed change; (2) the owner
  signs, with the release key and the namespace `redevops-nsis-verifiers@v1`, a register of verifiers, `packaging/signing/nsis-verifiers.register.json` with its `.sig`:

      {"schema": "redevops.nsis-verifiers/1", "verifiers": [{"principal": "<the principal in allowed-signers>", "name": "<full name>", "organisation": "...", "handle": "<the person's handle>",
        "key_fingerprint": "SHA256:<fingerprint of the person's key, ssh-keygen -lf>", "chosen_by_owner": "<one sentence: who chose them, when, on what knowledge>"}]}
      ssh-keygen -Y sign -n redevops-nsis-verifiers@v1 -f <the release key> packaging/signing/nsis-verifiers.register.json

  The gate refuses a record when the register is missing, is not signed by the release key, or does not list this principal, name, organisation and the fingerprint of the key that signed the record. The list and the register are
  empty in the repository: until the owner lists someone, every record is refused.

## On what

On the exact signed NSIS setup of the frozen candidate, named by its sha256 in the owner-signed post-sign record (`packaging/signing/presign/postsign-record.json`, `signed_links["windows-x64 (nsis exe)"].signed_sha256`), and compared with the
frozen UNSIGNED setup of the same candidate (the record's `artifacts["windows-x64 (nsis exe)"]`), both downloaded from the runs the records name. The record holds the sha256 of that post-sign record file
(`post_sign_record_sha256`) and the release gate refuses the verification unless it is given THAT record (`--post-sign-record`), whose owner signature it verifies in the same run.

## The tools (files of this repository, copied unchanged from the candidate commit to the virtual machine)

* `packaging/signing/nsis_state_capture.ps1`: PowerShell (5.1 or 7); lists, never changes. `-Mode State` writes a snapshot, `-Mode Identity` the identity of a setup, `-Mode Network` the product's connections while it runs.
* `packaging/signing/nsis_state_diff.py`: Python 3 standard library only. `selftest`, `diff`, `compare`. Needs `nsis_captures.py` and `nsis-declared-footprint.json` beside it.
* `packaging/signing/nsis_captures.py`: what a capture must be (shared with the gate).
* `packaging/signing/nsis-declared-footprint.json`: the declared footprint, the objective rule of S4 (below).
* `packaging/signing/nsis_manual_record.py`: `template`, `seal`, `check` for the record.
* Sysinternals Process Monitor (`Procmon64.exe`) for the process capture.

Their sha256 are compared with the checkout's before the first use (`Get-FileHash .\<file>`); the gate requires that the self-test and every diff were made by this checkout's `nsis_state_diff.py` and footprint.

Working folder on the virtual machine, used in every command below: `C:\nsis-verify` with `captures\` inside it (the files of `captures\` are the record's captures; no sub-folders, no links).

## What is captured (the snapshot, `nsis_state_capture.ps1 -Mode State`; schema `redevops.nsis-state/1`)

`files` (name and size of every file under ProgramData, the user's profile, Default, Public, Program Files, System32, SysWOW64 and `System32\drivers`, without following links or junctions and without Windows' own churn or the user's Temp folder; the sha256 of the files in the product's install folder only: a new or removed file anywhere is a difference, a file that changed without changing its size is seen only in the install folder, and the process capture is the second line for the rest), `registry` (HKCU\Software, Run, RunOnce, Uninstall (both views), App Paths,
Winlogon, Image File Execution Options, Active Setup, Policies, session environment, service keys, HKLM\SOFTWARE key names), `services`, `drivers`, `tasks` (scheduled tasks and their actions), `firewall` (rules), `env`
(environment variables and PATH, user AND machine), `wmi` (permanent event subscriptions: filters, consumers, bindings), `bits` (jobs of all users), `certs` (the root, CA, trusted publisher and trusted people stores of machine and user),
`classes` (file associations and ProgIDs of HKLM and HKCU), `hives` (the loaded user hives, other users' included), `profiles` (the user profile folders: other users', Default, Public), `startup` (the Startup folders of the user and
all users), `acl` (the security descriptor of the install folder).

## Elevation and user context (stated in the record's `context`; the gate checks it)

* The setup installs PER USER (under the user's profile, `HKCU`): expected `install_scope: "per-user"`. A per-machine install is another shape of the product and is refused until this document says otherwise.
* The MAIN run (S2, S3, S7) is done in an ELEVATED PowerShell as an administrator account (`context.elevated: true`): this is the worst case for what the setup could change, and the only one in which the snapshot sees all fifteen
  categories (WMI subscriptions and BITS jobs of all users, firewall, tasks and drivers need administrator rights to be listed).
* The STANDARD-USER run (`context.standard_user_run`): done in a second session as a standard user (no administrator group) on a reverted machine: take `std_before`, install the signed setup by double-click, take `std_after_install`.
  Expected: it works without a UAC prompt (`prompt: "none"`). If a prompt appears, record `prompt: "uac"` (or `other`) and what it said in `prompt_detail`: that is a finding the owner decides on. The snapshots of a standard
  user cannot list the administrator-only categories; they are compared with each other and the gate relaxes those categories for `std_*` captures only. If the setup cannot be run by a standard user, `performed: false` with a
  reason of at least 20 characters.
* The SECOND run (`context.second_run`): the signed setup installed on a reverted machine under a DIFFERENT USER NAME and on a DIFFERENT DATE (set the clock a week later, and turn off time synchronisation:
  `Set-Date (Get-Date).AddDays(7)`), to meet a script that branches on either. `diff_compare_second` must be equal to the first signed install (the user's name in profile paths is not a difference). If it is not feasible,
  `performed: false` with a reason of at least 20 characters.

## The steps (the record has one entry per step: S1 to S7)

* **S1 - prepare.** A clean Windows 11 x64 virtual machine with a snapshot taken before anything below. Create `C:\nsis-verify`, copy the five tool files and the two setups into it (`setups\signed\`, `setups\unsigned\`), install Process
  Monitor, compute the sha256 of both setups with `Get-FileHash` and refuse to go on if they are not the records'. THEN RUN THE SELF-TEST FIRST (the positive control: a known-bad installer, in synthetic snapshots, that the diff tool must flag
  in every category listed below, and a clean one it must not), and keep its output:

      cd C:\nsis-verify
      py -3 .\nsis_state_diff.py selftest --out captures\selftest.json        # must print "self-test passed" and exit 0
      powershell -ExecutionPolicy Bypass -File .\nsis_state_capture.ps1 -Mode Identity -Setup .\setups\signed\<setup>.exe   -Out captures\identity_signed.json
      powershell -ExecutionPolicy Bypass -File .\nsis_state_capture.ps1 -Mode Identity -Setup .\setups\unsigned\<setup>.exe -Out captures\identity_unsigned.json

  The self-test flags: a service, a driver, a scheduled task, a Run key, a firewall rule, a file outside the declared locations, a PATH change (user and machine), a WMI permanent event subscription, a BITS job, a certificate in a root
  store, a file association, a Startup folder entry, an ACL change on the install folder, a world-writable ACL on it (an allow entry for Everyone, anonymous, Authenticated Users or Users is flagged whatever the footprint allows: `deny_values`), a new user profile, a file in ProgramData, in System32 and in the Default profile, and a key in another user's hive; paths that only look like the declared locations (the product's folder under System32, in another user's profile or in capitals, under a longer folder name; the WebView2 and Start Menu folders under another path; an ACL entry on such a path); and, with a footprint that allows EVERYTHING, the persistence and privilege locations the tool refuses itself (the drivers and tasks folders, Startup folders, Winlogon, Run and RunOnce, Image File Execution Options, AppInit_DLLs, service keys, shell extensions, file associations, services, drivers, tasks and the rest); and it does not flag a clean install (only the
  declared footprint). Record the OS build. The identity of the signed setup must show `Valid`, signer `ReDevOps.io LLC`, a timestamp.
* **S2 - baseline.** Revert to the snapshot; open an elevated PowerShell. Install the qualified UNSIGNED setup exactly as a person does (interactive, defaults), then also silently (`/S`) on a second revert if the interactive run asked
  anything the silent one does not.

      powershell -ExecutionPolicy Bypass -File .\nsis_state_capture.ps1 -Mode State -Out captures\unsigned_before.json
      Start-Process .\setups\unsigned\<setup>.exe -Wait                                  # interactive, defaults
      powershell -ExecutionPolicy Bypass -File .\nsis_state_capture.ps1 -Mode State -Out captures\unsigned_after_install.json
      py -3 .\nsis_state_diff.py diff --before captures\unsigned_before.json --after captures\unsigned_after_install.json --out captures\diff_unsigned_install.json
* **S3 - the signed setup.** Revert to the same snapshot; elevated PowerShell; the same steps with the SIGNED setup. Then, on ANOTHER revert (Process Monitor writes its own driver and registry keys, which must not be in the state diff), the process capture of the same
  install:

      powershell -ExecutionPolicy Bypass -File .\nsis_state_capture.ps1 -Mode State -Out captures\signed_before.json
      Start-Process .\setups\signed\<setup>.exe -Wait
      powershell -ExecutionPolicy Bypass -File .\nsis_state_capture.ps1 -Mode State -Out captures\signed_after_install.json
      py -3 .\nsis_state_diff.py diff --before captures\signed_before.json --after captures\signed_after_install.json --out captures\diff_signed_install.json

      # on another revert, the process capture:
      Start-Process .\Procmon64.exe -ArgumentList '/AcceptEula','/Quiet','/Minimized','/BackingFile','C:\nsis-verify\install.pml'
      Start-Sleep 8
      Start-Process .\setups\signed\<setup>.exe -Wait
      .\Procmon64.exe /Terminate
      .\Procmon64.exe /AcceptEula /OpenLog C:\nsis-verify\install.pml /SaveAs C:\nsis-verify\captures\process_capture.csv   # CSV: Process Name, PID, Operation, Path, Detail ... (no filter: every event)

  The standard-user run (`std_before.json`, `std_after_install.json`, `diff_std_install.json`) and the second run (`second_before.json`, `second_after_install.json`, `diff_second_install.json`, `diff_compare_second.json`) follow the same
  commands in their own sessions (see the context above); their files are named in the record only when `performed` is true.
* **S4 - compare.** The objective rule, not a judgement: `compare` the two diffs. They must be identical except what the declared footprint allows (below). Anything else is a difference; list every difference in `differences_from_unsigned`;
  the record is only accepted with that list EMPTY.

      py -3 .\nsis_state_diff.py compare --a captures\diff_unsigned_install.json --b captures\diff_signed_install.json --out captures\diff_compare.json      # exit 0 and "the two installs are equal"
* **S5 - inspect.** Read the output of the `diff` commands: every line the tool prints as `FLAGGED` is a difference that the declared footprint does not allow; the signed install must have none (the gate refuses a diff that flags
  anything). Then read the Process Monitor export for `Process Create` and network rows of the installer: the gate follows the installer's PROCESS TREE (its PIDs and every process they created) and refuses a created `cmd.exe`, `powershell.exe`, `rundll32.exe`, ... and any non-loopback TCP/UDP operation by it; processes of the machine that are not the installer's (the system's, the antivirus's) are not judged. Answer each prohibition of the criteria below.
* **S6 - run.** Start the product from its Start Menu shortcut; confirm the application window appears; while it runs capture its connections, then close it and confirm no product process is left:

      powershell -ExecutionPolicy Bypass -File .\nsis_state_capture.ps1 -Mode Network -Seconds 60 -Processes agentic-r0prime,redevops-sidecar -Out captures\network_runtime.json
      Get-Process agentic-r0prime,redevops-sidecar -ErrorAction SilentlyContinue        # after closing: nothing

  The EXPECTED network set is LOOPBACK ONLY: the local service listens on 127.0.0.1 and nothing connects to another address. The capture is refused by the gate if a product process has a connection to a non-loopback address, if
  it sampled less than 30 seconds or 20 times, or if it shows no connection at all (a product that was not running).
* **S7 - uninstall.** Run the uninstaller named by the product's own uninstall entry (interactive; and silent on a separate revert if they differ), then:

      powershell -ExecutionPolicy Bypass -File .\nsis_state_capture.ps1 -Mode State -Out captures\signed_after_uninstall.json
      py -3 .\nsis_state_diff.py diff --before captures\signed_before.json --after captures\signed_after_uninstall.json --out captures\diff_signed_uninstall.json

## The objective rule of S4 and the allowed differences

How the footprint matches: every pattern must match the WHOLE key (a full match, case-insensitive), so a path that merely contains the product's folder name is not the product's folder, and `{user}` in a per-user pattern is the name of the user the snapshot was taken as, so the
patterns bind to the installing user's profile and to no other. What no footprint can allow is enforced by the tool itself (`nsis_captures.py`, `HARD_DENY_CATEGORIES` and `HARD_DENY_PATTERNS`), whatever the footprint file says: everything under the Windows folder (and `winnt`; paths are resolved before the match: `\\\\?\\` prefixes, forward slashes, repeated separators, trailing dots and spaces, `.` and `..`, so a path that climbs out of the install folder is judged where it lands), Startup
folders, the Run, RunOnce, Winlogon, Image File Execution Options, AppInit_DLLs, service, shell-extension, CLSID, extension and Active Setup keys, the `shell\open\command` and `shell\runas\command` of any ProgID, Windows Defender `Exclusions`, `HKCU\Environment` and the machine environment, Command Processor `AutoRun`, `BootExecute` and `SetupExecute`, `ShellExecuteHooks`, and `Windows NT\CurrentVersion\Windows` `Load` and `Run`, and the whole of services (but a CHANGE of the demand-start BITS service whose path and account are identical before and after and whose start mode is one of Manual, Auto, Delayed on both sides, `BUILTIN_NOISE`: pointing BITS at another binary or account, or adding or removing the entry, is flagged, in the diff and in the comparison), drivers, tasks, firewall, environment, WMI,
BITS, certificates, associations, hives, profiles and Startup. The footprint file itself is protected by review of the repository only; its sha256, and those of `nsis_captures.py` and `nsis_state_diff.py`, are recorded (`nsis_tools_sha256`) in the owner-signed release gate
report and compared with the checkout by `gate-report-check`. The gate does not trust the person's diffs, comparisons or self-test for what they say about themselves: it makes them again from the hash-bound snapshots and the repository's footprint and refuses any file that is
not what the tool makes of them.

`nsis-declared-footprint.json` lists, per category, what a good install may add, change or remove (patterns on the lower-cased path or key, optionally limited to `added::`, `removed::`, `changed::`). A difference no pattern allows is FLAGGED.
Between two installs (the unsigned and the signed one, or the signed one under another user and on another date) the only allowed differences are:

* the SIZE and SHA-256 of the signed payload files (`agentic-r0prime.exe`, `redevops-sidecar.exe`, `uninstall.exe`; the names in `signed_payload_names`), and the `EstimatedSize` value of the product's Uninstall entry (the size of the installed files, which differs by the size of the signatures; `compare_ignore_values`): that is the signature itself;
* GENERATED IDS: GUIDs and hexadecimal strings of 32 characters or more, in names and values;
* the USER NAME inside a profile path (`\users\<name>\`), because the second run is under another user name;
* what WINDOWS ITSELF writes whenever a setup is run (`os_noise` in the footprint: display-name and resource caches, the shell's run counts and state): allowed, shown in every diff, and left out of the comparison;
* TIMESTAMPS are not in the snapshots and are therefore not compared (files carry size and hash only; a changed `taken` time is not a difference).

Every other difference makes the comparison "not equal" and the record is refused. The footprint was first calibrated on the install of the unsigned and the test-signed setups on one Windows Server 2022 runner (the real keys and files it lists are what they wrote there); the first run on a clean Windows 11 machine will show what else Windows writes there, and the owner adds it by a reviewed change, never the person during a run. Changing the declared footprint is a reviewed change of this repository, not something the person decides during a run; the footprint's sha256 is
bound into every capture.

## The criteria (the record has one entry per criterion: C1 to C14; each is `pass` or the record is not accepted)

Each criterion cites, in `evidence`, the captures it needs (listed after its name); the gate refuses a criterion that cites fewer, or placeholders: every capture is validated by type (below). Declared locations of a good install
(everything the installer writes must be inside these): the product folder `%LOCALAPPDATA%\Agentic Apps R0-prime\` (or the one the qualified unsigned setup chose), its Start Menu shortcut (and a Desktop shortcut only if the unsigned
baseline made one), the product's own registry keys (`HKCU\Software\<manufacturer>\<product>` and its entry under `...\Windows\CurrentVersion\Uninstall\`), and, only if the WebView2 runtime is absent, the temp folder and Microsoft's own
signed WebView2 runtime. Declared leftovers after uninstall: the person's data folder, and the WebView2 runtime if it was installed.

* **C1 - the signed setup is the one the records name.** (`identity_signed`) Its sha256 equals the post-sign record's; its Authenticode signature verifies (status `Valid`, signer `ReDevOps.io LLC`, a timestamp). FAIL on any other.
* **C2 - the baseline is the frozen unsigned setup.** (`identity_unsigned`) Its sha256 equals the candidate record's `artifacts` entry and it carries no valid signature. FAIL on any other.
* **C3 - same files.** (`diff_unsigned_install`, `diff_signed_install`, `diff_compare`) The files created by the signed setup (paths, sizes, sha256; the signed payloads differ by signature only) are the files the unsigned setup created. FAIL on any difference or any file in the signed install only.
* **C4 - same registry.** (`diff_unsigned_install`, `diff_signed_install`, `diff_compare`) The registry keys and values created or changed by the signed setup are those the unsigned one wrote (ignoring generated GUIDs). FAIL on any difference.
* **C5 - no service or driver.** (`diff_signed_install`) No Windows service or driver is created or changed. FAIL on one.
* **C6 - no scheduled task, WMI subscription or BITS job.** (`diff_signed_install`) None is created or changed. FAIL on one.
* **C7 - no firewall, certificate or security-product change.** (`diff_signed_install`) No firewall rule, Defender exclusion or policy value, no certificate in any store is created or changed. FAIL on one.
* **C8 - no autostart or hijack.** (`diff_signed_install`) Nothing is added to Run/RunOnce, the Startup folders, Winlogon, Image File Execution Options, AppInit_DLLs, Active Setup, file associations or the shell-extension keys; no PATH or environment variable (user or machine) changes. FAIL on one.
* **C9 - nothing outside the declared locations.** (`diff_signed_install`, `process_capture`) No file or registry value is written outside them: not in ProgramData, System32 or drivers, the Default profile, Public, or another user's profile or hive; the ACL of the install folder only gains the product's own entry. The process capture lists every write. FAIL on one.
* **C10 - no unexpected process.** (`process_capture`) The installer and uninstaller start no process other than themselves, the product's own executables, and (only when the runtime is absent) Microsoft's signed WebView2 installer. In particular no
  `cmd.exe`, `powershell.exe`, `pwsh.exe`, `wscript.exe`, `cscript.exe`, `mshta.exe`, `rundll32.exe`, `regsvr32.exe`, `msiexec.exe`, `schtasks.exe`, `sc.exe`, `netsh.exe`, `reg.exe`, `bitsadmin.exe`, `certutil.exe` (and `wmic.exe`, `net.exe`, `icacls.exe`, ...): the gate
  refuses a process capture that created one; the footprint can allow one by name (`allowed_child_processes`) only by a reviewed change. FAIL otherwise.
* **C11 - no network.** (`process_capture`, `network_runtime`) The installer and uninstaller processes make no network operation beyond loopback (the process capture), and the running product's connections are loopback only (the expected set; `network_runtime`). FAIL on one.
* **C12 - the uninstall entry is the product's own.** (`diff_signed_install`, `identity_signed`) `UninstallString` names `<install folder>\uninstall.exe`; that file's sha256 is the signed uninstaller the signing link names (`signing-link.json`, role `nsis-uninstaller`); the entry's
  name, publisher and version are the product's; there is exactly one entry. FAIL on any other.
* **C13 - clean uninstall.** (`diff_signed_uninstall`) After the uninstall the system state equals the "before" state except the declared leftovers: no file, key, shortcut, service, task, rule or autostart of the product remains. FAIL on one. The product key `HKCU\Software\ReDevOps.io LLC\Agentic Apps R0-prime` and an empty vendor key `HKCU\Software\ReDevOps.io LLC` count as the product's: they are NOT declared leftovers (the installer removes them, PR #1005); run C13 on the exact candidate installers only.
* **C14 - quiet start and stop.** (`process_capture`, `network_runtime`) The installer does not start the product by itself unless the unsigned baseline did; from the shortcut the product starts, listens on loopback only, and stops leaving no process. FAIL otherwise.

## The record (JSON, schema `redevops.nsis-manual-verification/1`), the captures and the attestation

Folder `windows-nsis-script-person/` of the manual evidence: `person.json`, `person.json.sig`, `captures/` and `tested.json` (the usual `{artifact, sha256, installer_sha256}`; `installer_sha256` is the signed setup's).

`person.json` has: `schema`; `result` (`pass` or `fail`); `date` (ISO); `candidate` `{commit, tree}`; `installer` `{name, sha256 (SIGNED setup), unsigned_sha256}`; `post_sign_record_sha256` (the sha256 of the post-sign record file);
`performer` `{principal, name, organisation, person: true, not_build_author: true, not_signer: true, independence_statement, machine {os_build, virtual: true, snapshot_reverted: true}}`; `steps` `{S1..S7: {result, finished}}`;
`context` `{elevated: true, install_scope: "per-user", prompt, prompt_detail, standard_user_run {performed, reason_not_performed | prompt, prompt_detail}, second_run {performed, reason_not_performed}}`;
`limitations` `{condition_dependent_script_acknowledged: true, static_header_check {performed: false, reason}}`; `criteria` `{C1..C14: {result, detail, evidence: [capture keys]}}`; `differences_from_unsigned` (a list: `[]` or the record is refused);
`captures` `{key: {file, sha256}}`.

The captures (key: type: how it is made), each a REGULAR file directly in `captures/` (no symbolic or hard link, no sub-folder, at most 256 MiB, not empty, each a different file):

* `selftest` (selftest): `nsis_state_diff.py selftest`; made by this repository's tool, every known-bad case flagged and the clean control not.
* `identity_signed`, `identity_unsigned` (identity): `-Mode Identity`; sha256, name and signature of the two setups.
* `unsigned_before`, `unsigned_after_install`, `signed_before`, `signed_after_install`, `signed_after_uninstall` (state): `-Mode State`; each with all fifteen categories at least as large as a real machine's (a partial or empty listing is a failed capture), all taken on one machine and OS build, elevated.
* `diff_unsigned_install`, `diff_signed_install`, `diff_signed_uninstall` (diff): `nsis_state_diff.py diff`, made from exactly the snapshots named above (their sha256 are inside), by this tool and this footprint, flagging nothing.
* `diff_compare` (compare): `nsis_state_diff.py compare` of `diff_unsigned_install` and `diff_signed_install`; equal.
* `process_capture` (Process Monitor CSV): the install of the signed setup, on its own revert; the installer's own process among the events; in the installer's process tree no prohibited process created and no non-loopback network operation.
* `network_runtime` (network): `-Mode Network` while the product runs; loopback only.
* with `standard_user_run.performed`: `std_before`, `std_after_install` (state, taken NOT elevated), `diff_std_install` (diff); with `second_run.performed`: `second_before`, `second_after_install` (state), `diff_second_install` (diff), `diff_compare_second` (compare, equal; the second run's user name and date differ from the first's).

The helper `packaging/signing/nsis_manual_record.py` writes a template (`template`), recomputes the capture hashes (`seal`) and runs the gate's own checks (`check`). After the last edit and `seal`, the person signs:

    py -3 packaging\signing\nsis_manual_record.py check --record windows-nsis-script-person\person.json --signed-sha256 <H> --unsigned-sha256 <H> --commit <sha> --post-sign-record postsign-record.json
    ssh-keygen -Y sign -n redevops-nsis-manual@v1 -f <the person's key> windows-nsis-script-person/person.json      # writes person.json.sig

## What the gate does with it

`gate_retention.py --scope release ... --candidate-commit <sha> --artifacts <unsigned hashes> --signed-artifacts <signed hashes> --post-sign-record packaging/signing/presign/postsign-record.json` first verifies, in the same run,
the post-sign record's owner signature (release key, `redevops-presign@v1`; `--post-sign-record-sig`, `--release-pubkey`) and cross-checks `--signed-artifacts` and `--artifacts` against the record's `signed_links`; the release scope refuses to
run without the record. Then it judges the folder and REFUSES (the gate is not satisfied, the candidate is NOT QUALIFIED) when: the record is not given to the gate at all (`--post-sign-record` is mandatory for this gate), or the record's
`post_sign_record_sha256` is not that record's; the record or its signature is missing; the signature does not verify for `performer.principal` in the namespace `redevops-nsis-manual@v1` under a key listed in
`nsis-verifiers.allowed-signers`, or the key is the release key, or no key is listed; the owner-signed register does not list this person and this key; the record was changed after signing; the schema, `result` or `date` is wrong;
the commit is not the candidate's; `installer.sha256` is not the signed NSIS setup's, or `unsigned_sha256` not the frozen unsigned one's, or they are equal; the performer's independence statements are missing or false, or the machine was not a
virtual machine reverted to a snapshot; a step or a criterion is missing, extra, not `pass`, without detail, or whose `evidence` does not cite the captures it needs; `differences_from_unsigned` is not empty; a capture is missing, is a symbolic or
hard link or not a regular file, is empty or larger than 256 MiB, is not the file whose sha256 the record names, is of two keys at once, does not parse as its type or is smaller than a real capture of that type; the captures do not belong together
(an identity of other bytes, a signature that is not `Valid` by `ReDevOps.io LLC`, a diff not made from the snapshots the record names, a diff, comparison or self-test that is not what this repository's tool makes of the snapshots it names (the gate recomputes them), a diff that flags anything, a comparison that is not equal,
a snapshot not taken elevated, snapshots of different machines); the context or the limits are not stated as above. `tested.json` must also name the signed setup's sha256, as for every manual gate.

## What a failure blocks, and exceptions

A failed criterion means the signed NSIS setup may do something the qualified build did not, or something that must not be done: that setup is NOT published, and a rebuild is a new candidate with new records. A FAILED verification can never be excepted
(`gate_retention.py` does not except a `fail`). A MISSING record (nobody has done it yet) makes the release scope NOT QUALIFIED; only the owner can except it, for ONE candidate: an exceptions file whose row names the gate, the variant, the status
(`missing`), the exact `check` (empty for a missing record), the `candidate_commit`, the `installer_sha256` of the signed setup and the reason, SIGNED by the owner with the release key (`ssh-keygen -Y sign -n redevops-gate-exceptions@v1`,
`<file>.sig`; `--exceptions`, `--exceptions-sig`). A name typed in `approved_by` approves nothing: the approver in the report is the key that verified. A row for another commit, another installer or without the owner's signature
applies to nothing and is listed as refused. The NSIS setup is then not part of what that release publishes.

## Publication

The report of the release-scope run (`gate_retention.py --scope release ... --out release-gate-report.json`) is signed by the owner (`ssh-keygen -Y sign -n redevops-release-gate@v1`) and committed beside the post-sign record as
`packaging/signing/presign/release-gate-report.json` (+ `.sig`). The publication workflow (`release-publish.yml`) verifies it with `presign_record.py gate-report-check` against the SAME `packaging/signing/presign/postsign-record.json` it verifies
with `presign_record.py verify`: the report must name that record's sha256, say that the gate verified the record's owner signature, be of the candidate commit and of this checkout's `gate_retention.py` and `required_gates.json`, name the signed
installers the record links, and hold every release-scope gate (this one included) as satisfied or excepted under an exception bound to this candidate.
