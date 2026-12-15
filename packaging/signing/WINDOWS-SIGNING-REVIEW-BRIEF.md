# Review brief: Windows prebuild, signing and post-signing qualification

For the independent reviewer (the second review: the first one's findings are fixed here, each with a test; section "Findings of the first review"). The author is an AI session that wrote the change and the tests and does not
certify it. Nothing here signs, publishes or releases. No run of the production signing stages (`sign-inner`, `sign-container`) has been made: they need Azure. Every other stage, and the signing itself with a TEST certificate made
in the run, was exercised on Windows and macOS runners on a throwaway branch (section "What the trial showed").

## What changed, and how to see the whole diff

The Windows build moved out of the signing workflow. Before: the signing workflow built the unsigned files itself, signed them, rebuilt the containers and signed those; the files it signed were never the files that had been tested. Now:
`windows-prebuild-r0prime.yml` (x64) and `windows-prebuild-r0prime-arm64.yml` build the unsigned installers and the signable payloads once, with no credentials; the acceptance and the independent black-box run test exactly those installers;
`windows-signing-r0prime.yml` and `-arm64.yml` take the run id of that prebuild, verify every payload against a manifest and a signed record, sign those payloads, repackage them with `cargo tauri bundle` (nothing is compiled), check the
repackaged containers, sign the containers, and qualify the result.

    git diff origin/qual/presign-record-enforcement...HEAD -- .github/workflows packaging/signing packaging/acceptance tests

## Threat model

| # | Threat | Where it is met |
|---|---|---|
| T1 | A change to a workflow or a script makes signing run without a check | the structural tests of the workflow text; the protection of `release/0.6.0` and of the `windows-signing` environment, which this change does not provide: see "Not covered" |
| T2 | The prebuild's artifacts are replaced between the prebuild and the signing | `verify-inputs` and `sign-inner` recompute the sha256 of EVERY payload and of the request list against the manifest AND the signed record before any credential is used |
| T3 | Another commit than the qualified one is built or signed | `guard`: freeze pins, the prebuild run's workflow, event, conclusion and head sha (the manifest records the workflow sha that wrote it), the manifest's commit and tree, the record's commit and tree, BUILD_COMMIT is an ancestor of the dispatched ref |
| T4 | Application code is rebuilt during signing | no compile step (test); the bundling logs are checked for compile, download and index lines (`check_no_compile.py`, fails the job); `state-compare`: the build tree changes only by a signed payload |
| T5 | A job that does not sign gets signing credentials | credentials only in `sign-inner` and `sign-container`; every other job has `contents: read` and `actions: read` (test); every checkout has `persist-credentials: false` (test) |
| T6 | Something unpinned runs while the Azure token exists | everything a credentialed job runs is provisioned BEFORE `azure/login`, by sha256 (JDK, jsign, 7-Zip) or by a hash lock (Python venv); a test fails if any fetch, install or unpack step follows the login |
| T7 | The repackaged containers contain something the qualified build did not (a changed or added custom action, property, registry entry, service, file, or a payload that is not the signed one) | `verify-containers`, a credential-free Windows job between `repackage` and `sign-container`, runs the content check (`windows_container_check.py`) AND the MSI table comparison (`windows_msi_tables.py`, tables read through the Windows Installer COM object) and publishes `approved-containers.json` (sha256 of each container, the manifest's hash, the prebuild run, this run's id and sha) only if both pass. `sign-container` needs that job and, BEFORE the login, only re-hashes the files it signs against the list (`check_approved_containers.py`): it opens no archive. After signing, `verify-signed` repeats the comparison on the signed installers (`msiexec /a`, 7-Zip, the MSI tables) and checks that the payload inside each installer is the signed file |
| T8 | An unsigned, untimestamped or wrongly signed file passes | the verifier is called with `--require-timestamp`, the exact signer CN and BOTH EKUs (code signing and the Artifact Signing one) |
| T9 | The signed or unsigned file is published | the owner-signed post-sign record names the signing link's sha256 AND the post-sign results' sha256; `windows-link-check` in `release-publish`; `presign_record.py manifest-check` (the release manifest names the signed hashes and no arm64 file) is NOT called by any workflow: manifest-check is run by whoever assembles the final manifest, with the command in the signing procedure |
| T10 | Stale pins name an older candidate | placeholders in the repository; `check_freeze.py --require-frozen` runs first in every guard |
| T11 | The arm64 Store-track build is mixed into the seven-variant release | its own record, artifacts and evidence; its pre-sign record carries only the rows checkable on the unsigned prebuild (MSI platform, PE machine), the guard refuses without them; its Store-track assembler needs every post-sign row, each once, and fails the signing run otherwise; a Store upload takes only a run whose six rows passed |
| T12 | The installed uninstaller is another product's | it is found through the product's own uninstall entry (not a search of Program Files), must sit beside the product's sidecar, its signature is verified, and it is byte for byte the file `sign-inner` signed |

## What each stage can reach

| Job | Runner | Credentials | Reads | Writes |
|---|---|---|---|---|
| prebuild `guard` | ubuntu | none (`contents: read`) | the repository | nothing |
| prebuild `build` | windows (arm64: windows-11-arm) | none | the repository at BUILD_COMMIT | `unsigned-installers`, `signable-payloads`, `round1-state`, `prebuild-manifest` |
| signing `guard` | ubuntu | none | the repository, the prebuild run's manifest | nothing |
| `verify-inputs` | ubuntu | none | the prebuild run's payloads, request list, build tree, manifest | `verified-payloads` |
| `sign-inner` | macos | Azure OIDC (`windows-signing`), only from the login step on | `verified-payloads`, pinned tools | `signed-inner` |
| `repackage` | windows | none | the prebuild's build tree (digest-checked), `signed-inner` | `round2-containers` |
| `verify-containers` | windows (arm64: windows-11-arm) | none (`contents: read`, `actions: read`) | `round2-containers`, `signed-inner`, the prebuild's installers and manifest | `approved-containers`, `container-verify` |
| `sign-container` | macos | Azure OIDC, only from the login step on | `round2-containers`, `approved-containers` (hashes only), the manifest, pinned tools | `signed-containers-final` |
| `verify-signed` | windows | none | the prebuild's installers and manifest, the signed installers and payloads | `post-sign-qualification` (results, `signing-link.json`, `tested.json`, MSI tables compare) |
| `verify-installed` (x64) / `install-smoke` (arm64) | windows / windows-11-arm | none | signed installers | `post-sign-installed` (`uninstaller-result.json`, `tested.json`) / Store-track results |

The signed installers are installed and tested (launch, shutdown, upgrade, demo isolation, hostile documents, UI, uninstall) by `desktop-candidate-acceptance.yml` dispatched on purpose on the signing run's
`signed-containers-final` (procedure: "The signed installers are tested by a separately dispatched acceptance run"). The release gate `windows-signed-acceptance` accepts only a report whose `candidate_artifacts` are exactly the signed hashes.

## Controls, and the command that shows each one failing when it is removed

Run from the repository root (`uv run --extra dev pytest -q -p no:cacheprovider <file> -k <test>`). Each control below was removed in turn in the working tree and its test failed (the removal is the quoted change; the author's record of the 18 removals is in the evidence folder named in the pull request). A reviewer repeats any of them: apply the change to a copy, run the test, see it fail.

| Control | Removal (what to change) | Test that then fails |
|---|---|---|
| verify-signed uses the hash-locked venv | replace the `--require-hashes ... -r signing-venv.lock` install by `pip install signify==0.7.1` | `tests/test_windows_signing_review_fixes.py::test_the_post_sign_job_uses_the_locked_verifier_venv_and_never_a_bare_pip_install` |
| the timestamp is required | drop `"--require-timestamp"` from `windows_prebuild_manifest.verify_signatures` | `...::test_the_verifier_gets_a_required_timestamp_both_ekus_and_the_exact_signer`, `...::test_a_file_with_no_timestamp_fails_the_signature_row` |
| both EKUs | drop the second OID from `EXPECT_EKUS` | `...::test_the_verifier_gets_a_required_timestamp_both_ekus_and_the_exact_signer` |
| every download in a credentialed job is hash-checked | replace the JDK `[ "$GOT" = "$WANT" ]` by `true` | `...::test_every_download_in_a_credentialed_job_is_checked_against_a_pinned_sha256_before_it_is_used` |
| nothing is fetched after the login | add a `curl` step after `azure/login` | `...::test_nothing_is_downloaded_installed_or_unpacked_after_the_azure_login` |
| the containers are decided by a credential-free job that `sign-container` needs | remove `needs: verify-containers` from `sign-container`, or add `environment`/`id-token` to `verify-containers` | `...::test_the_containers_are_decided_by_a_credential_free_job_that_sign_container_depends_on`, `...::test_the_verify_job_has_no_credential_surface` |
| the signing job opens no archive | put `7zz`, `msiexec` or `windows_container_check` back in `sign-container` | `...::test_a_credentialed_job_opens_no_archive_it_did_not_pin_and_parses_no_installer`, `...::test_the_approved_list_check_opens_no_archive_and_imports_no_installer_code` |
| a container that is not on the approved list is refused | change one byte of a container after the verify job | `...::test_a_container_that_is_not_on_the_approved_list_and_every_mismatch_of_the_list_is_refused` (13 cases) |
| an MSI with an added or changed custom action, property, registry entry or service is refused BEFORE signing | skip the table comparison in `windows_container_verify.py` | `...::test_a_repackaged_msi_whose_tables_were_changed_is_refused_by_the_verify_job_and_nothing_is_approved` (7 cases) |
| an id that is re-pointed to another random id is not hidden | replace the graph labels by a blank | `...::test_every_change_to_what_the_msi_does_is_refused` (the re-pointing cases), `...::test_two_builds_with_the_ids_swapped_between_two_equal_looking_files_are_told_apart` |
| the manifest the approval rests on is the one the owner-signed record names (checked in `sign-container` before the login, after the record's signature) | drop `--record` from a `check_approved_containers.py` call, or the comparison in the script | `...::test_the_manifest_the_approval_rests_on_is_the_one_the_owner_signed_record_names`, `...::test_sign_container_checks_the_manifest_against_the_signed_record_before_the_login` |
| the job that opens the repackaged archives uses a hash-pinned 7-Zip 26.06 (`verify-containers`, `verify-signed`) | point `--seven-zip` back at the runner's `Program Files\7-Zip`, or delete the hash comparison | `...::test_the_job_that_opens_the_repackaged_archives_uses_a_hash_pinned_7zip_of_version_25_or_later` (both jobs, both architectures), `...::test_the_pinned_7zip_hashes_are_the_published_ones_and_are_in_the_freeze_checklist` |
| a ComponentId that is empty, repeated, nil or not a v4/v5 GUID is refused; the name-based ones must be the same in both MSIs | skip the duplicate test in `component_ids` | `...::test_a_component_id_that_is_empty_repeated_nil_or_not_a_bundler_guid_is_refused_not_ignored` (6 cases), `...::test_the_name_based_component_ids_must_be_the_same_in_both_msis_and_the_random_ones_may_differ` |
| contents cannot be permuted among the files of the MSI (File row -> cabinet member hash, a payload -> its signed file) | skip the mapping comparison in `windows_container_verify.py` | `...::test_contents_permuted_among_the_files_of_a_repackaged_msi_are_refused`, `...::test_the_file_to_content_mapping_ties_a_payload_to_its_signed_file` |
| every MsiFileHash row is the MD5 of its file | skip the MD5 comparison in `file_members` | `...::test_an_msi_file_hash_that_is_not_the_md5_of_its_file_is_refused` |
| an MSI with a sub-storage is refused, not compared at the top level only | delete `nested(...)` in `streams` | `...::test_an_msi_with_a_sub_storage_is_refused_instead_of_being_compared_at_the_top_level_only` |
| only the pinned upload-artifact may be a `uses:` step after the login; `bash -c`, `eval`, `source`, `openssl`, `ssh` and socket/ssl one-liners are recognised | add a local action or `bash -c` after `azure/login` | `...::test_only_the_upload_of_the_results_may_be_a_uses_step_after_the_login`, `...::test_every_way_of_fetching_or_unpacking_after_the_login_is_recognised` |
| the NSIS manual verification record is complete, bound and attested | accept a record with a missing signature, another commit or hash, a failed criterion, a changed capture or a key nobody listed | `tests/test_nsis_manual_verification.py` (about 55 cases: unsigned, altered after signing, unlisted key, wrong namespace, release key, empty verifier list, wrong signed/unsigned/commit/post-sign hash, every incomplete step or criterion, differences listed, capture missing, changed, empty, misplaced, performer independence, machine not reverted) |
| any way of fetching or unpacking after the login is recognised | remove a token from `FETCH` | `...::test_every_way_of_fetching_or_unpacking_after_the_login_is_recognised` (33 snippets) |
| bytes after the certificate table are refused | drop the `cert_off + cert_size != len(data)` test | `tests/test_windows_prebuild.py::test_bytes_after_the_certificate_table_are_refused_because_no_digest_covers_them` |
| a payload that is not the signed file is refused | make `compare_msi` expect the unsigned hash | `...::test_containers_with_every_payload_replaced_by_its_signed_file_pass` and `...::test_every_way_the_repackaged_containers_can_differ_is_refused_before_signing` (14 cases) |
| the payload inside each installer is the signed file | drop the `signed_hashes` branch of `windows_payload_compare.compare` | `...::test_a_payload_signed_by_another_signing_is_refused_even_with_the_right_digest` |
| the arm64 Store-track needs every row | set `complete = True` | `...::test_the_store_track_needs_every_post_sign_row_and_none_missing` |
| the arm64 pre-sign record needs its unsigned checks, passed | drop the `ARM64_PRESIGN` loop of `verify_arm64` | `test_presign_record.py::test_the_arm64_record_is_separate_from_the_seven_variant_one_and_needs_its_own_pre_sign_checks` |
| the arm64 pre-sign checks read the real bytes | return a constant from `msi_template` or skip `pe_machine` | `...::test_the_arm64_pre_sign_checks_run_on_the_unsigned_prebuild_and_fail_on_the_wrong_platform_or_machine` |
| the uninstaller result is produced by the job | change `--out post-sign-installed/uninstaller-result.json` | `...::test_the_installed_uninstaller_is_found_through_the_products_own_entry_and_verified` |
| dispatch inputs reach a shell only through env | put `${{ github.event.inputs.prebuild_run_id }}` back in a `run:` | `...::test_no_workflow_expression_of_a_dispatch_input_is_pasted_into_a_shell_command` |
| the installed uninstaller is the signed file | drop the sha256 comparison in `compare_uninstaller` | `...::test_the_installed_uninstaller_must_be_the_file_that_was_signed_and_its_signature_must_verify` |
| the signed acceptance ran on the signed bytes | drop the `bound_variants` branch in `gate_retention.py` | `tests/test_gate_retention.py::test_the_acceptance_of_the_signed_installers_must_have_run_on_the_signed_bytes` |
| the MSI tables are compared | skip the `CustomAction` table | `...::test_every_change_to_what_the_msi_does_is_refused` (18 cases) |
| bundling logs have no compile line | delete the `check_no_compile.py` line from `repackage` | `...::test_repackage_fails_on_a_compile_line_and_checks_the_record` |
| the record binds the results by hash | drop the hash comparison in `windows_link_check` | `tests/test_presign_record.py::test_results_other_than_the_ones_the_record_was_made_with_are_refused_even_when_every_row_passes` |
| the ancestry check | delete the `git merge-base --is-ancestor` line from the signing guard | `...::test_the_signing_workflow_is_dispatch_only_checks_ancestry_and_never_keeps_the_token` |
| checkouts do not keep the token | delete `persist-credentials: false` | the same test |
| prebuild dispatch-only, no credentials | add `push:` or `id-token: write` to a prebuild workflow | `tests/test_windows_signing_workflows.py::test_the_prebuild_is_dispatch_only_and_holds_no_credential_of_any_kind` |
| credentials only in the two signing jobs | add `azure/login` to `repackage` | `...::test_only_the_two_signing_jobs_have_azure_a_token_or_the_signing_environment` |
| every stage checks before it uses | move the manifest verify of `sign-inner` after `azure/login` | `...::test_every_stage_checks_what_it_is_given_before_it_uses_it` |
| every payload equals the manifest; manifest equals the signed record; signed payloads are the qualified ones signed; the build tree changes only by signing | change one byte of a payload / a record hash / a signed file | `tests/test_windows_prebuild.py` (`test_every_change_to_what_the_prebuild_made_is_refused`, `test_the_manifest_must_agree_with_the_signed_pre_sign_record`, `test_the_signed_payloads_are_the_qualified_ones_signed`, `test_repackaging_may_change_only_the_payloads_and_only_by_signing_them`) |
| the Authenticode digest ignores only the signature, and handles a file that ends in zeros | change the padding rule in `authenticode_digest` | `tests/test_windows_prebuild.py::test_a_signature_does_not_change_the_authenticode_digest_and_any_other_change_does`, `::test_a_file_that_ends_in_zeros_of_its_own_still_digests_the_same_signed_and_unsigned`, `::test_a_signed_file_is_only_digested_with_the_size_of_the_file_it_was_made_from` |
| freeze pins; the signed link and the release manifest; arm64 separate; verified downloads | see the file names | `tests/test_windows_signing_workflows.py` (freeze), `tests/test_presign_record.py`, `tests/test_gh_release_download.py` |

Whole set: `pytest -q tests/test_windows_prebuild.py tests/test_windows_signing_workflows.py tests/test_windows_signing_review_fixes.py tests/test_presign_record.py tests/test_gate_retention.py tests/test_gh_release_download.py`.

## Findings of the first review, and where each is fixed

Blocking: (1) verify-signed's signify 0.7.1: every venv is built from `signing-venv.lock` (signify 0.9.3, olefile 0.47, every dependency by sha256, `check_venv_matches_lock.py`). (2) `--require-timestamp` and the second EKU in the verifier call
(`windows_prebuild_manifest.verify_signatures`, shared by the post-sign job and the uninstaller check). (3) The credentialed jobs provision everything by sha256 before the login. (4) The repackaged containers are extracted and compared with
the signed set before any credential (`windows_container_check.py`). Should-fix: S1 the payload inside each installer is the signed file (and every payload is in an installer); S2 arm64 needs the exact rows; S3 `verify-installed` writes `uninstaller-result.json`
and `tested.json`; S4 `manifest-check` is not wired (T9 says so); S5 inputs through env; S6 the uninstaller and the signed acceptance's binding; S7 MSI tables and binary streams compared, the NSIS script named as a gap with a person gate;
S8 no `pip install pefile`, the vcpkg ref and OpenSSL port recorded; S9 compile guard and `--record` in repackage; S10 the WebView2 offline installer recorded and compared. Notes: the vacuous test assertion is a real one (the run's head sha equals the manifest's
workflow sha); ancestry; dispatch-only; `persist-credentials: false`; post-sign results bound by hash.

## Findings of the second review, and where each is fixed

B4 residual: the MSI tables were not read before signing (they need Windows) and 7-Zip parsed attacker-influenced archives inside the credentialed job: the content check and the table comparison moved into `verify-containers`; `sign-container` re-hashes only. Should-fix:
(a) random ids are labelled by the graph they sit in, so a re-pointed reference is seen and no column is dropped except the cabinet sequence (its set is compared), the component GUID and the file-hash values (counted); (b) the post-login fetch pattern covers urllib, requests,
http.client, git, gh, uv, Invoke-WebRequest/iwr/irm, BITS, WebClient, 7-Zip, msiextract, msiexec, Expand-Archive, nc, scp, rsync; (c) the certificate table must end at the end of the file; (d) `|| true` removed from the container-listing `msiexec` (it hid a failed extraction; the verify job
now supersedes it, and the step fails if msiexec extracts nothing); (e) the prebuild build checkout has `persist-credentials: false` (the build uses no git credential: the scripts run no git network command; the trial prebuild passed); (f) the limits are in the procedure ("Limits that remain, named").

## Findings of the third review, and where each is fixed

N1: the manifest-to-record comparison is back, before the login: `check_approved_containers.py --record` fails unless the manifest's sha256 (and the prebuild run) is the one the owner-signed record names, after the step that verifies the record's signature. N2: `verify-containers` and `verify-signed`
install a hash-pinned 7-Zip 26.06 (x64 and arm64 assets, the digests GitHub publishes) and extract only with it; the pins are in the freeze checklist. c) ComponentId is validated (a version 4 or 5 GUID, distinct, not nil; the name-based ones equal in both MSIs) instead of masked. d) the File row to
cabinet member mapping is compared (members are named by the File keys, which the reference graph labels), so contents cannot be permuted among files, and a payload's place must hold its signed file. e) every MsiFileHash row must be the MD5 of the member it names (the encoding was checked against the real MSI:
four little-endian signed 32-bit integers); a sub-storage or `_Storages` stream makes the comparison refuse instead of reading the top level only (the real MSI lists 49 flat entries). f) the post-login pattern knows `bash -c`, `eval`, `source`, `openssl`, `ssh` and socket/ssl one-liners, and only the pinned `upload-artifact` may be a `uses:` step after the login.

## Not covered, and what the author could not verify

- `sign-inner` and `sign-container` have not run with Azure. In the trial their pre-login halves ran for real (pinned JDK, jsign, venv from the lock, scope file, `--dry-run`, 7-Zip, the container check on macOS) and the signing itself was replaced by
  `signtool` with a throwaway certificate. The Azure login, the signing script's `--real` mode and the Azure CLI's own sha256 (the runner image's) are untested.
- Limits named in the procedure: the Azure CLI is the runner image's own (hash recorded, not pinned); the vcpkg ref and OpenSSL port are recorded, not pinned; the WebView2 offline installer is unpinned at its source (hash recorded and compared; repeat the prebuild after a legitimate update); the Windows runner's 7-Zip is the image's own (version recorded in `container-verify.json`; 25.00 fixed a crash on malformed Compound File archives, the MSI container).
- The NSIS setup's own installer script is not extractable with the 7-Zip build used: what it writes, runs and registers is compared only through its files. The release gate `windows-nsis-script-person` requires a person's attested verification of the signed setup (`NSIS-MANUAL-VERIFICATION.md`: steps S1-S7, criteria C1-C14, a record bound to the signed and unsigned setups' sha256 and the candidate commit, captures by hash, an SSH signature by a person whom the owner listed in a register the owner signed, captures that are regular files of a known type made by `nsis_state_diff.py`, a self-test that must flag known-bad installs; the independence flags are attestations the owner relies on, which the gate cannot verify; the post-sign record is required and its owner signature verified in the gate run; `release-publish` requires the owner-signed report of that run, bound to the same record; `tests/test_nsis_manual_verification.py`, `tests/test_nsis_state_diff.py`); the automatic comparison does not cover it, and no record exists yet.
- The MSI comparison accounts for what the bundler writes anew at every build (product code, package code, random ids, 8.3 short names, the signed payloads' sizes). A reviewer should judge that list (`windows_msi_tables.py`).
- The Authenticode digest is this repository's implementation; it ignores the checksum, the certificate directory entry and the certificate table, and treats the 0 to 7 bytes between the unsigned size and the certificate table as padding that must be zero.
  It matched `signtool`'s output in the trial; it was not compared with a file signed by the production service.
- The pre-sign records and their signatures (owner's key) and the independent black-box result do not exist yet; the trial removed the record checks (they are unit-tested; they ran on no runner).
- `release/0.6.0` and the `windows-signing` environment are not protected by a rule this change adds. Anyone with write access can change a workflow and its tests together.
- The signed MSI and NSIS are installed and tested by a separately dispatched acceptance run, not by the signing workflow; that run is a person's step, and its report is bound to the signed hashes at release scope only.

## What the trial showed

A throwaway branch (deleted afterwards) set the pins to the integration commit and signed with a certificate made in the run (`TEST ONLY Agentic Signer`, valid two days, not the production identity, no Azure, no secret). It removed only the record checks
(the owner-signed pre-sign record does not exist; those checks are unit-tested and ran on no runner) and replaced the two Azure signing steps by `signtool` with a real RFC 3161 timestamp. Everything else ran as in the pull request, on Windows and macOS runners:

- Both prebuilds (x64, arm64) wrote manifests with the WebView2 hashes (the MSI and the NSIS hold the same file), and the arm64 one records the vcpkg ref and the OpenSSL port.
- Both full signing runs passed `guard`, `verify-inputs`, the pre-login halves of `sign-inner` and `sign-container` on macOS (pinned JDK, jsign and 7-Zip, the venv from the lock, the scope file, `--dry-run`, and the container check with the real installers), `repackage`
  (Tauri CLI, `cargo tauri bundle` with no compile, download or index line, `state-compare`), the post-sign job (signatures with `--require-timestamp` and both EKUs on every payload and both installers, `msiexec /a` and 7-Zip extraction, 36 MSI tables and 9 binary streams, the WebView2 check, the link) and the
  installed checks (x64: the NSIS uninstaller found through the product's uninstall entry, verified, equal to the signed file; arm64: both installers installed, native_check 20 pass 0 fail, uninstalled).
- Negative controls on the real artifacts, each refused where a control exists and the genuine file accepted: one byte changed in the signed MSI, in the signed NSIS setup, in a signed payload, in the repackaged MSI, in the repackaged NSIS setup; a signed payload changed, missing or extra
  before signing; a file signed without a timestamp (refused with `--require-timestamp`, ACCEPTED without it: the hole the first review found); a wrong signer CN; a wrong commit phrase; another architecture's prebuild run.
- Defects the trial found and this pull request fixes: the PE digest guessed the padding (an arm64 sidecar ends in zeros of its own), a PowerShell parse error in the uninstaller finder, a COM property called as a method, the MSI's random short names, the cabinet compared as a blob and the package copy `msiexec /a` writes into its target.

Second round (after the second review), on a new throwaway branch with the same test certificate: both prebuilds (the build checkout now keeps no token) and three full signing runs.
- Genuine x64 and arm64: `verify-containers` read the real repackaged MSI's 36 tables and 9 streams through the Windows Installer COM object, compared them with the qualified MSI's (random ids labelled by the reference graph) and wrote the approved list; `sign-container` re-hashed the files against it and signed nothing it was not given; the post-signing jobs (6 of 6 rows, the installed uninstaller, the arm64 install smoke) passed.
- TAMPERED x64 (a custom action added to the repackaged MSI before the verify job): `verify-containers` failed with `table CustomAction: ... signed only: [['TrialEvil', ...]]`, no approved list was written, and `sign-container`, the container signing and `verify-signed` never started. The inner payloads had been signed earlier by design.
- On the genuine run's real repackaged MSI, five more table changes were each refused (a property changed, a property added, a registry value added, an execute-sequence row added, a second custom action) and the untouched MSI was approved; a launch-condition row could not be tested because the MSI has no such table.
- The Windows runner images' own 7-Zip was 26.06 (recorded in `container-verify.json`), above the 25.00 that fixed a crash on malformed Compound File archives.

Third round (after the third review): the changed jobs on the same kind of throwaway branch, test certificate, no Azure. Genuine x64 and arm64: `verify-containers` installed the hash-pinned 7-Zip 26.06 (x64 and arm64 builds, banners in `container-verify.json`), compared 36 tables and 9 streams, the File-to-content mapping and every
MsiFileHash MD5 on the real MSI and approved it; `sign-container` compared the manifest with a stand-in record (the trial has no owner key) and, in the same step, REFUSED a record that names another manifest; every later job passed. Tampered x64 (a custom action added to the repackaged MSI): `verify-containers` failed, no approved list was
written and nothing after it ran.

