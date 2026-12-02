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
| T7 | The repackaged containers contain something the qualified build did not | BEFORE the credential, `sign-container` extracts both containers with the pinned 7-Zip and fails unless every payload is byte for byte the file `sign-inner` signed and everything else is the qualified installer's (`windows_container_check.py`); AFTER signing, `verify-signed` compares the extracted files (`msiexec /a`, 7-Zip), the MSI tables and binary streams (Windows Installer COM), and checks that the payload inside each installer is the signed file |
| T8 | An unsigned, untimestamped or wrongly signed file passes | the verifier is called with `--require-timestamp`, the exact signer CN and BOTH EKUs (code signing and the Artifact Signing one) |
| T9 | The signed or unsigned file is published | the owner-signed post-sign record names the signing link's sha256 AND the post-sign results' sha256; `windows-link-check` in `release-publish`; `presign_record.py manifest-check` (the release manifest names the signed hashes and no arm64 file) is NOT called by any workflow: manifest-check is run by whoever assembles the final manifest, with the command in the signing procedure |
| T10 | Stale pins name an older candidate | placeholders in the repository; `check_freeze.py --require-frozen` runs first in every guard |
| T11 | The arm64 Store-track build is mixed into the seven-variant release | its own record, artifacts and evidence; its Store-track assembler needs every post-sign row, each once |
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
| `sign-container` | macos | Azure OIDC, only from the login step on | `round2-containers`, `signed-inner`, the unsigned installers, pinned tools | `signed-containers-final`, `container-check` |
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
| the container check runs before the credential | replace its command in `sign-container` by `echo` | `...::test_the_containers_are_checked_against_the_manifest_and_the_signed_payloads_before_the_credential` |
| a payload that is not the signed file is refused | make `compare_msi` expect the unsigned hash | `...::test_containers_with_every_payload_replaced_by_its_signed_file_pass` and `...::test_every_way_the_repackaged_containers_can_differ_is_refused_before_signing` (14 cases) |
| the payload inside each installer is the signed file | drop the `signed_hashes` branch of `windows_payload_compare.compare` | `...::test_a_payload_signed_by_another_signing_is_refused_even_with_the_right_digest` |
| the arm64 Store-track needs every row | set `complete = True` | `...::test_the_store_track_needs_every_post_sign_row_and_none_missing` |
| the uninstaller result is produced by the job | change `--out post-sign-installed/uninstaller-result.json` | `...::test_the_installed_uninstaller_is_found_through_the_products_own_entry_and_verified` |
| dispatch inputs reach a shell only through env | put `${{ github.event.inputs.prebuild_run_id }}` back in a `run:` | `...::test_no_workflow_expression_of_a_dispatch_input_is_pasted_into_a_shell_command` |
| the installed uninstaller is the signed file | drop the sha256 comparison in `compare_uninstaller` | `...::test_the_installed_uninstaller_must_be_the_file_that_was_signed_and_its_signature_must_verify` |
| the signed acceptance ran on the signed bytes | drop the `bound_variants` branch in `gate_retention.py` | `tests/test_gate_retention.py::test_the_acceptance_of_the_signed_installers_must_have_run_on_the_signed_bytes` |
| the MSI tables are compared | skip the `CustomAction` table | `...::test_every_change_to_what_the_msi_does_is_refused` (11 cases) |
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

## Not covered, and what the author could not verify

- `sign-inner` and `sign-container` have not run with Azure. In the trial their pre-login halves ran for real (pinned JDK, jsign, venv from the lock, scope file, `--dry-run`, 7-Zip, the container check on macOS) and the signing itself was replaced by
  `signtool` with a throwaway certificate. The Azure login, the signing script's `--real` mode and the Azure CLI's own sha256 (the runner image's) are untested.
- The NSIS setup's own installer script is not extractable with the 7-Zip build used: what it writes, runs and registers is compared only through its files. The release gate `windows-nsis-script-person` requires a person; the automatic comparison does not cover it.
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
