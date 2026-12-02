# Review brief: Windows prebuild, signing and post-signing qualification

For the independent reviewer. The author is an AI session that wrote the change and the tests and does not certify it. Nothing here signs, publishes or releases; no signing run and no Azure
login has been made with these workflows.

## What changed, and how to see the whole diff

The Windows build moved out of the signing workflow. Before: the signing workflow built the unsigned files itself (job `collect`), signed them, rebuilt the containers and signed those; the files it
signed were never the files that had been tested. Now: `windows-prebuild-r0prime.yml` (x64) and `windows-prebuild-r0prime-arm64.yml` build the unsigned installers and the signable payloads once,
with no credentials; the acceptance and the independent black-box run test exactly those installers; `windows-signing-r0prime.yml` and `-arm64.yml` take the run id of that prebuild, verify every
payload against a manifest and a signed record, sign those payloads, repackage them with `cargo tauri bundle` (no application code is compiled), sign the containers, and qualify the result.

    git diff origin/qual/presign-record-enforcement...HEAD -- .github/workflows packaging/signing packaging/acceptance tests
    files: windows-prebuild-r0prime{,-arm64}.yml (new)  windows-signing-r0prime{,-arm64}.yml (rewritten)  release-publish.yml  desktop-candidate-acceptance.yml
           packaging/signing/{windows_prebuild_manifest,windows_payload_compare,windows_post_sign,windows_arm64_store_track,check_freeze,presign_record}.py  freeze.json
           packaging/acceptance/{required_gates.json,gate_retention.py}

## Threat model

| # | Threat | Where it is met |
|---|---|---|
| T1 | A change to a workflow or a script makes signing run without a check | the structural tests of the workflow text (below); the protection of `release/0.6.0` and of the `windows-signing` environment, which this change does not provide: see "Not covered" |
| T2 | The prebuild's artifacts are replaced between the prebuild and the signing (another payload, an extra file) | `verify-inputs` and `sign-inner` recompute the sha256 of EVERY payload and of the request list against the manifest AND the signed record before any credential is used |
| T3 | Another commit than the qualified one is built or signed | `guard`: the freeze pins, the prebuild run's workflow, event and conclusion, the manifest's commit and tree, the record's commit and tree |
| T4 | Application code is rebuilt during signing (a rebuilt launcher or sidecar replaces the qualified one) | the signing workflow has no compile step (test); `repackage` runs `state-compare`: the build tree after bundling may differ from the prebuild's only by a signed payload (checked by authenticode digest) |
| T5 | A job that does not sign gets signing credentials | credentials exist only in `sign-inner` and `sign-container` (`environment: windows-signing`, `id-token: write`, `azure/login`); every other job has `contents: read` and `actions: read` (test) |
| T6 | A signed installer contains something the tests never saw | `verify-signed`: the extracted content of each final installer is compared with the qualified unsigned one; any unexpected file, missing file or changed non-payload fails; a payload may differ only by its signature (authenticode digest) |
| T7 | The unsigned or a tampered file is published | `release-publish`: the post-sign record (owner-signed) links the signed installer to the qualified one and names the signing link's hash; `windows-link-check` (the signing link and the post-sign results, the latter bound by their hash in the record); `release-publish` publishes only the signed installers and runs no manifest. `presign_record.py manifest-check` (the release manifest names the signed hashes and no arm64 file) is NOT called by any workflow: manifest-check is run by whoever assembles the final manifest, with the command in the signing procedure |
| T8 | Stale pins name an older candidate | the pins are placeholders in the repository; `check_freeze.py --require-frozen` runs first in every guard |
| T9 | The arm64 Store-track build is mixed into the seven-variant release | its own record (`presign-record-arm64.json`, schema `redevops.presign-record-arm64/1`), its own artifacts and evidence; refused in the seven-variant manifest |

## What each stage can reach

| Job | Runner | Credentials | Reads | Writes |
|---|---|---|---|---|
| prebuild `guard` | ubuntu | none (`contents: read`) | the repository | nothing |
| prebuild `build` | windows (arm64: windows-11-arm) | none | the repository at BUILD_COMMIT | artifacts: `unsigned-installers`, `signable-payloads`, `round1-state`, `prebuild-manifest` |
| signing `guard` | ubuntu | none (`contents: read`, `actions: read`) | the repository, the prebuild run's manifest | nothing |
| `verify-inputs` | ubuntu | none | the prebuild run's payloads, request list, build tree, manifest | artifact `verified-payloads` |
| `sign-inner` | macos | Azure OIDC (`windows-signing`) | `verified-payloads` only (re-checked before login) | `signed-inner` |
| `repackage` | windows | none | the prebuild's build tree (digest-checked), `signed-inner` | `round2-containers` |
| `sign-container` | macos | Azure OIDC (`windows-signing`) | `round2-containers` (record re-checked before login) | `signed-containers-final` |
| `verify-signed` | windows | none | the prebuild's installers and manifest, the signed installers and payloads | `post-sign-qualification` (results, `signing-link.json`) |
| `verify-installed` (x64) / `install-smoke` (arm64) | windows / windows-11-arm | none | signed installers | uninstaller result / Store-track results |

## Controls, and the command that shows each one failing when it is removed

Run from the repository root with the project's test environment (`uv run --extra dev pytest -q -p no:cacheprovider ...`). "Remove" means delete the quoted step or flag from the workflow, or apply
the quoted change to a copy of the file; the named test then fails. For the Python controls the test also shows the refusal on bad input.

| Control | Show it fail (test, or command on a copy) |
|---|---|
| Prebuild is dispatch-only, no credentials | `tests/test_windows_signing_workflows.py::test_the_prebuild_is_dispatch_only_and_holds_no_credential_of_any_kind` (add `push:` or `id-token: write` to a prebuild workflow) |
| Credentials only in the two signing jobs | `...::test_only_the_two_signing_jobs_have_azure_a_token_or_the_signing_environment` (add `azure/login` to `repackage`) |
| Nothing is compiled while signing | `...::test_the_signing_workflow_compiles_nothing` (add `cargo build` or the `collect` job back) |
| Every stage checks before it uses | `...::test_every_stage_checks_what_it_is_given_before_it_uses_it` (delete the manifest verify from `sign-inner` or move it after `azure/login`) |
| Every payload equals the manifest | `tests/test_windows_prebuild.py::test_every_change_to_what_the_prebuild_made_is_refused` (and: change one byte of a payload, then `python3 -I packaging/signing/windows_prebuild_manifest.py verify --manifest M --payloads D --requests R` exits 1) |
| Manifest equals the signed record | `...::test_the_manifest_must_agree_with_the_signed_pre_sign_record` |
| Record is signed, for this commit and tree, complete | `tests/test_presign_record.py::test_every_missing_or_mismatched_element_makes_the_record_refused` (about 35 cases) |
| Signed payloads are the qualified ones signed | `tests/test_windows_prebuild.py::test_the_signed_payloads_are_the_qualified_ones_signed` |
| Build tree changes only by signing | `...::test_repackaging_may_change_only_the_payloads_and_only_by_signing_them` |
| Authenticode digest ignores only the signature | `...::test_a_signature_does_not_change_the_authenticode_digest_and_any_other_change_does` |
| Final installer content equals the qualified one | `...::test_every_unexpected_difference_fails_the_comparison` and `::test_every_failure_of_the_post_sign_qualification_is_refused` |
| NSIS uninstaller after install | `...::test_the_installed_uninstaller_command_accepts_only_the_qualified_one_signed` |
| Freeze pins | `tests/test_windows_signing_workflows.py::test_a_run_is_refused_while_the_pins_are_placeholders_and_...`, `...::test_a_run_is_accepted_only_when_the_frozen_pins_agree_everywhere`, `...::test_the_pins_that_name_the_candidate_are_placeholders_and_no_real_commit_or_phrase_is_written` |
| Signed link and release manifest | `tests/test_presign_record.py::test_the_post_sign_record_takes_the_windows_links_from_the_signing_link_and_names_its_hash`, `::test_a_signing_link_that_is_not_of_this_record_is_refused`, `::test_the_final_release_manifest_must_name_the_signed_windows_installers_and_no_arm64_file`, `::test_the_publication_check_ties_the_signing_link_and_the_post_sign_results_to_the_record` |
| arm64 is separate | `tests/test_presign_record.py::test_the_arm64_record_is_separate_from_the_seven_variant_one_and_needs_its_own_store_track_results`, `tests/test_windows_signing_workflows.py::test_the_arm64_store_track_is_separate_from_the_seven_variants` |
| Release-scope gates need these results | `tests/test_gate_retention.py` (the four `windows-*` gates are in the floor of manual gates) |
| Verified downloads | `tests/test_gh_release_download.py` |

Whole set: `pytest -q tests/test_windows_prebuild.py tests/test_windows_signing_workflows.py tests/test_presign_record.py tests/test_gate_retention.py tests/test_gh_release_download.py`.

## Not covered, and what the author could not verify

- No run of the signing workflows, `sign-inner`, `sign-container` or `verify-signed` has been made: they need Azure and a real signing session. The trial (see the pull request) ran only the prebuild and the
  acceptance on its output, on Windows runners, with the pins set on a throwaway branch.
- `cargo tauri bundle` in the repackage job: the prebuild's own bundle steps (the same command, in collect mode) logged no `Compiling` line on x64 or arm64 (the compile lines of the trial are in the launcher build and the CLI install only), but the repackage job itself, in apply mode with signed payloads, has not run. `state-compare` is the control after the fact.
- The PE Authenticode digest is this repository's implementation of the standard algorithm, normalizing at most 7 bytes of padding; it is tested on synthetic PE files and on the real payloads of the trial,
  not against `signtool`. A reviewer should check it against a signed file made by the real service when one exists.
- NSIS extraction by 7-Zip and MSI extraction by `msiexec /a` are used by `verify-signed`; that job did not run in the trial, so neither extraction has been exercised on a real installer yet.
- `release/0.6.0` and the `windows-signing` environment are not protected by a rule that this change adds. Anyone with write access to the branch can change a workflow and its tests together.
- The black-box party and the owner's signature on the records do not exist yet.

## What the trial on Windows runners showed

- Prebuild, x64 and arm64, on the integration commit with the pins set on a throwaway branch: both built the unsigned installers and payloads once with `contents: read` and no Azure; the manifest verified against the downloaded files, and failed for a wrong commit, a wrong run id, one changed payload byte and one changed installer byte.
- Found and fixed by the trial: a build has TWO launchers (the MSI build and the NSIS build each make one), so payload roles are `launcher-1`, `launcher-2`, `sidecar`, `nsis-uninstaller`; the upgrade job of the candidate acceptance did not take the Windows installers from the prebuild run; a retention run on some variants only called a gate that names another variant misconfigured.
- Two builds of one commit gave different payload and installer hashes (checked between the first and the second trial run), which is why the stages after the prebuild take that run's files.
- Acceptance on the prebuild's unsigned installers (install over the previous version, upgrade state, native, functional, hostile documents, demo isolation, UI, launcher window, uninstall) passed on both Windows installers, except gates owned by another change that fail on the integration commit (open screens, health states): those were skipped on the throwaway branch only and the retention check then correctly reported them missing.

