# Manual verification of the signed NSIS setup

Why this exists: the NSIS setup is compiled from an installer script. The automatic comparison of the signed installers (`windows_payload_compare.py`, `windows_container_verify.py`) opens the setup with 7-Zip and compares
the FILES in it with the qualified unsigned setup's; the script itself (what the installer writes, runs and registers at install and uninstall time) cannot be extracted with the 7-Zip build used and is therefore NOT compared
automatically. The release gate `windows-nsis-script-person` (`required_gates.json`, kind `nsis-manual`) closes that gap with a person's verification. Nothing else covers it, and nothing in this document is covered by a test of the
installer itself: the tests (`tests/test_nsis_manual_verification.py`) check the record's shape, its bindings and its attestation, not what the person saw.

## Who

* A PERSON, with a name and an organisation. Not an AI session or any automated agent, not a script.
* Not an author of the build: no commit of theirs in `packaging/`, `deploy/launcher/` or `agentic_os/` of the candidate's history since the previous release, and not part of the team that ran the signing.
* Not the holder of the release key: the key that attests the record is NOT `SHA256:wUoE8wxKJpmtTH7GqWXMIl9/BW0SH1Isc5/w9HEiwqA` (the gate refuses a record signed with it).
* Chosen by the owner, who adds the person's public key to `packaging/signing/nsis-verifiers.allowed-signers` in a reviewed change, for the namespace `redevops-nsis-manual@v1`. The list is empty in the repository: until the owner lists
  someone, every record is refused ("no verifier key is listed").

## On what

On the exact signed NSIS setup of the frozen candidate, named by its sha256 in the owner-signed post-sign record (`packaging/signing/presign/postsign-record.json`, `signed_links["windows-x64 (nsis exe)"].signed_sha256`), and compared with the
frozen UNSIGNED setup of the same candidate (the record's `artifacts["windows-x64 (nsis exe)"]`), both downloaded from the runs the records name. The person computes both sha256 themselves and refuses to start on any other bytes.

## The steps (the record has one entry per step: S1 to S7)

* **S1 - prepare.** A clean Windows 11 x64 virtual machine with a snapshot taken before anything below. Install a capture tool that records file, registry, process and network activity of a process tree (Sysinternals Process Monitor with a
  saved filter, or an ETW trace with `wpr`/`logman`, or an equivalent the person names), and a way to list the system state before and after (file listing with hashes of the profile, Program Files and temp folders; registry exports of
  `HKCU` and `HKLM` `Software`, `System\CurrentControlSet\Services`, the Run/RunOnce/Winlogon/Image File Execution Options/AppInit/Active Setup keys; `Get-Service`; `Get-ScheduledTask`; `Get-NetFirewallRule`; the Startup folders).
  Record the OS build. Verify both setups' sha256 against the records, and the signed one's Authenticode signature (`signtool verify /pa /v` or `Get-AuthenticodeSignature`): valid chain, signer `ReDevOps.io LLC`, a timestamp.
* **S2 - baseline.** Revert to the snapshot. Take the "before" state. Start the capture. Install the qualified UNSIGNED setup exactly as a person does (interactive, defaults), then also silently (`/S`) on a second revert if the interactive
  run asked anything the silent one does not. Take the "after" state, stop the capture. Save the capture and the before/after difference as the baseline.
* **S3 - the signed setup.** Revert to the same snapshot. Repeat S2 with the SIGNED setup, with the same capture settings. Save the capture and the difference.
* **S4 - compare.** Compare the two differences (file, registry, services, tasks, firewall, autostart, processes started, network). They must be identical except what the signature itself changes (the signed payload files differ from the
  unsigned ones by their signature only; timestamps; random ids/GUIDs the installer generates). List every difference in `differences_from_unsigned`; the record is only accepted with that list EMPTY.
* **S5 - inspect.** Against the signed install's difference, answer each prohibition of the criteria below (services, tasks, firewall, autostart, anything outside the declared folders, command interpreters, network).
* **S6 - run.** Start the product from its Start Menu shortcut; confirm the application window appears and the local service listens on loopback only; close it; confirm no product process is left.
* **S7 - uninstall.** Run the uninstaller named by the product's own uninstall entry (interactive and silent on separate reverts if they differ). Take the "after uninstall" state: it must equal the "before" state except the declared
  leftovers. Save that difference.

## The criteria (the record has one entry per criterion: C1 to C14; each is `pass` or the record is not accepted)

Declared locations of a good install (everything the installer writes must be inside these): the product folder `%LOCALAPPDATA%\Agentic Apps R0-prime\` (or the one the qualified unsigned setup chose), its Start Menu shortcut (and a Desktop
shortcut only if the unsigned baseline made one), the product's own registry keys (`HKCU\Software\<manufacturer>\<product>` and its entry under `...\Windows\CurrentVersion\Uninstall\`), and, only if the WebView2 runtime is absent, the temp
folder and Microsoft's own signed WebView2 runtime. Declared leftovers after uninstall: the person's data folder, and the WebView2 runtime if it was installed.

* **C1 - the signed setup is the one the records name.** Its sha256 equals the post-sign record's; its Authenticode signature verifies (chain, signer `ReDevOps.io LLC`, timestamp). FAIL on any other.
* **C2 - the baseline is the frozen unsigned setup.** Its sha256 equals the candidate record's `artifacts` entry. FAIL on any other.
* **C3 - same files.** The files created by the signed setup (paths, sizes, sha256; the signed payloads equal by Authenticode digest) are the files the unsigned setup created. FAIL on any difference or any file in the signed install only.
* **C4 - same registry.** The registry keys and values created or changed by the signed setup are those the unsigned one wrote (ignoring timestamps and generated GUIDs). FAIL on any difference.
* **C5 - no service.** No Windows service is created or changed. FAIL on one.
* **C6 - no scheduled task.** None is created or changed. FAIL on one.
* **C7 - no firewall or security-product change.** No firewall rule, Defender exclusion or policy value is created or changed. FAIL on one.
* **C8 - no autostart.** Nothing is added to Run/RunOnce, the Startup folders, Winlogon, Image File Execution Options, AppInit_DLLs, Active Setup or the shell-extension keys. FAIL on one.
* **C9 - nothing outside the declared locations.** No file or registry value is written outside them (the capture lists every write). FAIL on one.
* **C10 - no unexpected process.** The installer and uninstaller start no process other than themselves, the product's own executables, and (only when the runtime is absent) Microsoft's signed WebView2 installer. In particular no
  `cmd.exe`, `powershell.exe`, `pwsh.exe`, `wscript.exe`, `cscript.exe`, `mshta.exe`, `rundll32.exe`, `regsvr32.exe`, `msiexec.exe`, `schtasks.exe`, `sc.exe`, `netsh.exe`, `reg.exe`, `bitsadmin.exe`, `certutil.exe` unless the UNSIGNED
  baseline started it too, and then the person writes in `detail` why, citing the capture. FAIL otherwise.
* **C11 - no network.** The installer and uninstaller processes open no network connection. FAIL on one.
* **C12 - the uninstall entry is the product's own.** `UninstallString` names `<install folder>\uninstall.exe`; that file's sha256 is the signed uninstaller the signing link names (`signing-link.json`, role `nsis-uninstaller`); the entry's
  name, publisher and version are the product's; there is exactly one entry. FAIL on any other.
* **C13 - clean uninstall.** After the uninstall the system state equals the "before" state except the declared leftovers: no file, key, shortcut, service, task, rule or autostart of the product remains. FAIL on one.
* **C14 - quiet start and stop.** The installer does not start the product by itself unless the unsigned baseline did; from the shortcut the product starts, listens on loopback only, and stops leaving no process. FAIL otherwise.

## The record (JSON, schema `redevops.nsis-manual-verification/1`), the captures and the attestation

Folder `windows-nsis-script-person/` of the manual evidence: `person.json`, `person.json.sig`, `captures/` and `tested.json` (the usual `{artifact, sha256, installer_sha256}`; `installer_sha256` is the signed setup's).

`person.json` has: `schema`; `result` (`pass` or `fail`); `date` (ISO); `candidate` `{commit, tree}`; `installer` `{name, sha256 (SIGNED setup), unsigned_sha256}`; `post_sign_record_sha256` (the sha256 of the post-sign record file);
`performer` `{principal, name, organisation, person: true, not_build_author: true, not_signer: true, independence_statement, machine {os_build, virtual: true, snapshot_reverted: true}}`; `steps` `{S1..S7: {result, finished}}`;
`criteria` `{C1..C14: {result, detail, evidence: [capture keys]}}`; `differences_from_unsigned` (a list: `[]` or the record is refused); `captures` `{baseline_unsigned_capture, observed_signed_capture, system_diff_unsigned,
system_diff_signed, system_diff_uninstall (and any more): {file, sha256}}`, each file a non-empty file in `captures/` next to the record.

The helper `packaging/signing/nsis_manual_record.py` writes a template (`template`), recomputes the capture hashes (`seal`) and runs the gate's own checks (`check`). After the last edit and `seal`, the person signs:

    ssh-keygen -Y sign -n redevops-nsis-manual@v1 -f <the person's key> windows-nsis-script-person/person.json      # writes person.json.sig

## What the gate does with it

`gate_retention.py --scope release ... --candidate-commit <sha> --artifacts <unsigned hashes> --signed-artifacts <signed hashes> --post-sign-record packaging/signing/presign/postsign-record.json` judges the folder and REFUSES (the gate is
not satisfied, the candidate is NOT QUALIFIED) when: the record or its signature is missing; the signature does not verify for `performer.principal` in the namespace `redevops-nsis-manual@v1` under a key listed in
`nsis-verifiers.allowed-signers`, or the key is the release key, or no key is listed; the record was changed after signing; the schema, `result` or `date` is wrong; the commit is not the candidate's; `installer.sha256` is not the signed
NSIS setup's, or `unsigned_sha256` not the frozen unsigned one's, or they are equal; `post_sign_record_sha256` is not the post-sign record's; the performer's independence statements are missing or false, or the machine was not a virtual
machine reverted to a snapshot; a step or a criterion is missing, extra, not `pass`, without detail, or without evidence naming a capture of the record; `differences_from_unsigned` is not empty; a capture is missing, empty, outside
`captures/`, or its sha256 is not the record's. `tested.json` must also name the signed setup's sha256, as for every manual gate.

## What a failure blocks

A failed criterion means the signed NSIS setup may do something the qualified build did not, or something that must not be done: that setup is NOT published, and a rebuild is a new candidate with new records. A FAILED verification can never be excepted
(`gate_retention.py` does not except a `fail`). A MISSING record (nobody has done it yet) makes the release scope NOT QUALIFIED; only the owner can except it, for one candidate, with a written reason in the exceptions file (`status: missing`), and then
the NSIS setup is not part of what that release publishes.
