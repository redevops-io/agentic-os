# Signing procedure for the Agentic Apps R0-prime candidate (macOS arm64 now, Windows x64 prepared)

Status: a PROCEDURE and its tools, prepared for the independent review required by owner decision 10 (2026-11-04). **Nothing has been signed,
notarized, stapled or uploaded.** No identity, key, Keychain item, Apple credential, Azure account or ssh-agent was used to prepare or test any of it.
Signing needs the owner's separate, explicit authorization (`AUTHORIZATION-TEMPLATE.md`); this document authorizes nothing.

Evidence levels used below: OBSERVED (seen in a run on this Mac), STATIC (read from source or documents), INFERRED, UNVERIFIED.

Revision (RC3, scope format v3; the changed signing files need a NEW independent review round before any RC3 signing): the macOS and Windows scope files are scope_version 3 (the SSHSIG manifest script stays scope_version 2) with four new required keys that pin the About check (`check_about_sha256`, `generate_about_sha256`, `about_record_sha256`, `legal_signers_sha256`); `build_commit` is verified against the record; the one-use ledger is keyed on the scope file AND the input artifact; the gate refuses the release key as a legal-decision signer. See 3.5 for what is checked and what is not, and the accepted limits.
Revision: round 5 fixes applied (R5-01 to R5-06 and the INFO items; table in `reports/signproc.md`): the scripts start with an unconditional `bash -p` / `env -i` re-exec before any function or PATH-resolved command runs, the unit-test switch is refused in `--real`, the ledger is a hash-chained directory with an atomic claim, the literals have a source-verifying gate, Windows python packages are pinned by name and version.
Revision: round 4 independent review fixes applied (findings R4-01 to R4-11; table in `reports/signproc.md`). Scope files were then **version 2** (now version 3 for the macOS and Windows scripts, see 3.5; `AUTHORIZATION-TEMPLATE.md`); the new shared library `signing-common.sh` is bound by hash like the scripts.

Files (all in `packaging/signing/`): `signing-common.sh`, `sign_and_notarize_r0prime_macos_v3.sh`, `sign_windows_r0prime_v3.sh`, `r0prime_win_signcommand.sh`,
`sign_manifest_sshsig.sh`, `verify_signature_v2.py` (the frozen verifier, byte-identical), `tools/make_adhoc_fixture.sh`, `DIFF-vs-v2.md`,
`SSHSIG-manifest-signing.md`, `AUTHORIZATION-TEMPLATE.md`, `README.md`; tests in `tests/test_signing_procedure_r0prime.py`.
Frozen references (read-only, unchanged): `sign_and_notarize_macos_v2.sh`, `sign_windows_artifact_signing_v2.sh`, their ERRATA and the two independent
reviews of the v0.3.2 runs (both APPROVE). The names used here come from `packaging/identity.json` (R0-prime line); no frozen name is reused.

---------------------------------------------------------------------------------------------------------------------------------------

## 1. What is signed, in which order, and what is NOT

| # | Platform | Object | How | Why this order |
|---|---|---|---|---|
| 1 | macOS | `Contents/MacOS/redevops-sidecar` (PyInstaller onefile Mach-O arm64) | `codesign --force --timestamp --options runtime --identifier io.redevops.agentic-apps.r0prime.sidecar --entitlements packaging/macos/sidecar.entitlements.plist` | nested code first |
| 2 | macOS | `Contents/MacOS/agentic-r0prime` (Tauri launcher Mach-O arm64) | `codesign --force --timestamp --options runtime`, no entitlements | |
| 3 | macOS | `Agentic Apps R0-prime.app` (bundle) | same flags, never `--deep`; seals `Info.plist`, `icon.icns` and every file of `Resources/Licenses/` | the bundle seal covers the two signed executables |
| 4 | macOS | the dmg (rebuilt by the script from the signed app) | `codesign --force --timestamp` (no runtime flag for a disk image) | a disk image is signed last |
| 5 | macOS | notarization of the signed dmg, then staple the dmg | `notarytool submit --wait --timeout`, `notarytool log`, `stapler staple`, `stapler validate` | only the dmg is stapled |
| 6 | Windows | installed `agentic-r0prime.exe`, `redevops-sidecar.exe` (stage `inner`) | Jsign 7.6 + Azure Artifact Signing, RFC 3161 timestamp | inner files BEFORE the installers are packaged |
| 7 | Windows | NSIS `uninstall.exe` (stage `inner`) | same | generated while the NSIS installer is built |
| 8 | Windows | MSI and NSIS setup exe (stage `container`) | same | containers last, after they were rebuilt from the signed inner files |
| 9 | evidence | top-level `release-manifest.json` of the matching evidence set | SSHSIG, namespace `redevops-qa-release@v1`, existing release key via the owner's ssh-agent | separate approval; see `SSHSIG-manifest-signing.md` |

Not signed, by design: the six Mach-O libraries the sidecar extracts to `$TMPDIR/_MEI*` at every start (ad-hoc signed, not part of the bundle, not covered by
the notarization ticket: see Risk R1); third-party DLLs of the Windows tooling (NSIS plugins, WiX extensions: never signed with the release identity); the
libraries inside the Windows PyInstaller onefile (unsigned content of the sidecar).

Signing is not publication, a signature is not a licence, and a notarization ticket is not permission to distribute (section 3).

---------------------------------------------------------------------------------------------------------------------------------------

## 2. Who does what

* An agent may prepare, review and test with **stubs and ad-hoc signatures of copies** only. An agent never holds, reads or is given an identity, a notary
  profile, a token, a key or an agent socket, and never runs a `--real` mode.
* The owner (or a person the owner supervises at the owner's own terminal) runs every real command. Identity, notary profile name and Azure coordinates are
  typed or exported by the owner in that shell at run time and are never put in a file of the repository, a CI variable, a chat message or a transcript.
* A person who did not run the signing reviews the output (section 8).

---------------------------------------------------------------------------------------------------------------------------------------

## 3. Gates before ANY real signing

### 3.1 Always (private candidate or not)

| Gate | How it is checked | Owner of the check |
|---|---|---|
| G1 Authorization | the filled-in `AUTHORIZATION-TEMPLATE.md` exists, one approval per item (macOS sign, macOS notarize/upload, Windows inner, Windows container, manifest SSHSIG); its scope file hashes are what the scripts check | owner |
| G2 Independent review done | the final independent review (owner decision 10) of the exact evidence set AND of this procedure and its scripts has a verdict that names the sha256 of every script, the plist, `identity.json` and the evidence manifest | reviewer |
| G3 Exact bytes, built from a clean checkout | the input was built from a clean checkout of the exact commit (`git status` clean, `git rev-parse HEAD` and the tree hash recorded in the evidence); a local development build is not a candidate | build agent / owner |
| G4 Hashes recomputed from the exact evidence set | `tools/verify_evidence.sh --candidate-dir <candidate> --expect-manifest-sha256 <digest>` of that set passes strictly; the dmg's sha256 is recomputed on the machine that signs and compared with the evidence (the scripts also compare it with `--expected-sha256`) | signer |
| G5 Manifest digest obtained out of band | the digest to be signed comes from the evidence INDEX/review and the delivery message, not from the machine being signed on; never sign a superseded manifest | owner |
| G6 Input is verified unsigned | `packaging/acceptance/macos-r0prime/verify_dmg.sh --expect unsigned` passes on the input dmg (Licenses present, arm64 only, no unexpected Mach-O, `minos`) | signer |
| G7 Scripts are the reviewed ones | `shasum -a 256` of the signing script, `signing-common.sh`, plist, verifier, `identity.json`, the gate file and tool, `check_about.py`, `generate_about.py`, `agentic_os/about_record.py` and `legal-allowed-signers` equal the values in G2 (the scope file binds all of them except the evidence manifest) | signer |
| G8 Names are R0-prime | the dry run prints `Agentic Apps R0-prime.app`, `agentic-r0prime`, `io.redevops.agentic-apps.r0prime`, `io.redevops.agentic-apps.r0prime.sidecar` and the dmg name `Agentic Apps R0-prime_0.1.12_aarch64.dmg`; a frozen name aborts the run | signer |
| G9 Sidecar entitlement decision | `docs/MACOS_ENTITLEMENTS.md`: the provisional decision 4 (keep `disable-library-validation` on the sidecar only) is the stated basis; the owner accepts the residual risk R1 for this named build | owner |
| G11 Ledger | a real run needs `--ledger DIR` (absolute, a directory outside the repository, created 0700): the scope is CLAIMED atomically (`mkdir` of `claims/<scope sha>`) right before the first use of the owner's session, so of several parallel runs of one scope exactly one proceeds; every event is a separate file created with O_EXCL (a planted symlink is never followed) carrying the sha256 of the previous one, and `LENGTH` records the count and last hash: a broken chain, a gap or a truncated tail is refused. The same scope is refused again unless `--allow-reuse` is passed (recorded). **RC3:** the INPUT ARTIFACT is claimed too (`claims/<artifact key>`: `dmg-<sha256 of the input dmg>`, `win-<stage>-<hash of the stage and the sorted input hashes>`, `manifest-<sha256 of the manifest>`), before the scope claim, so a scope file rewritten for the same artifact (a different byte string, a different scope sha256) cannot start a second run, and in particular cannot submit the same dmg to the notary service twice, unless the owner passes `--allow-reuse`; the repeat is recorded (`artifact_reuse=1`). A failed run burns its scope AND its artifact claim on purpose; a removed artifact claim that the chain records is refused as tampering. Limit: the owner's own account can still delete the whole directory | signer |
| G12 Literals verified against their sources | `tools/check-literals-against-sources.sh <sources root>` exits 0 (every digest and fingerprint typed into `packaging/signing/**` re-verified against the frozen scripts, the evidence set and the committed release PUBLIC key; a missing source is a FAILURE). The unit test without a source root is a self-consistency check only and says so. **A signer MUST run this gate with the real sources root before the first real run** and attach its output | signer |
| G10 The evidence set matches the identity | the evidence set that describes the dmg being signed is for the R0-prime identity (see 3.3) | owner |
| G13 Pre-sign qualification record | `python3 -I packaging/acceptance/gate_retention.py --scope presign ... --record-out presign-record.json` reports plain QUALIFIED, and the owner signs the record (`ssh-keygen -Y sign -n redevops-presign@v1`) with the release key. The macOS script (`--presign-record`, `--presign-sig`, `--real`), both Windows signing workflows and `release-publish` run `packaging/signing/presign_record.py verify` and refuse without a record for this commit, tree and these artifact hashes, with every mandatory gate, an independent black-box result bound to the package and the seven installer hashes, and no invalid evidence (`PRESIGN-RECORD.md`). A rebuilt installer is a different artifact and is refused. **Enforced by code, not by this table**; what stays procedural: who may change the verifier and the workflows (branch protection and review), the owner's key, and the black-box party's independence. | signer, reviewer |

### 3.2 Private candidate versus DISTRIBUTION candidate, and the release state a build shows

* **Signing a private candidate** (the signed dmg/installers stay on the owner's machines; nothing is published, uploaded to a release, linked, mirrored or sent to a
  third party) needs gates G1 to G10. The licence decisions of `packaging/distribution-gate.json` may be OPEN. The signature states origin of the bytes
  ("built and signed by the company identity"); for that reason `D-LIC-1` (product licence wording and copyright line) and `build-05` (the entitlement) should be decided
  before the owner signs under the company identity (`SIGNING_REQUEST.md` section 6 makes the same proposal; it is a recommendation, not a script check).
* **A signed DISTRIBUTION candidate** (anything that leaves the owner's control: download page, release asset, package index, customer, public repo, store) needs, in addition,
  `python3 -I packaging/check-distribution-gate.py --platform <macos|windows> --distribution` to exit 0, i.e. every distribution-blocking decision DECIDED in writing
  (`docs/legal/OWNER_DECISION_FORM.md`, recorded in `packaging/distribution-gate.json` with hash, decider and date, counsel reference where counsel decides).
  When this section was first written the gate refused both platforms (macOS 15 OPEN, Windows 16 OPEN). Checked on `main` on 2026-12-23, all 18 distribution-blocking
  decisions are DECIDED (decision dates 2026-11-12 and 2026-11-28) with a written record and a valid detached signature, and
  `--platform all --distribution --about-slots` exits 0. Run it again before every signing: the answer is the gate file's and can change.
  The gate does not judge licences; it checks that written decisions exist. Nothing in this procedure, in a signature, in a notarization ticket or in a passing
  script says that anything is cleared, compliant or permitted.
* **The release state the build says it is** (owner decision D1, 2026-12-23). Every desktop build except the Mac App Store build shows one of three states on the
  launcher's first screen ("<state>, release line r0-prime."), in the About note and as the About "Build" value. It is fixed when the build is made, by ONE build
  input, `REDEVOPS_RELEASE_STATE` (the `release_state` input of `native-packaging.yml` and both `windows-prebuild-r0prime` workflows; and the `release_state`
  input of `snap-railsapps.yml`, which takes `release-candidate` (the default) or `release` only, because it uploads to candidate only), and written into the About record (`build.release_state`) by `generate_about.py`:

  | State | Value | Meaning | Where it may be published |
  |---|---|---|---|
  | Private candidate | `private-candidate` (the default: unset or empty) | internal testing | nowhere public |
  | Release candidate | `release-candidate` | public pre-release testing | a GitHub prerelease; the snap's edge, beta or candidate channel |
  | Release | `release` | qualified production distribution | a GitHub release that is not a prerelease; the snap's candidate channel (awaiting its real-build audit) and stable channel; the Microsoft Store |

  The snap's candidate channel is the one channel that takes two states (owner decision S1, 2026-12-26): it may carry a Release-labelled revision awaiting its
  real-build audit, and only that exact revision is promoted to stable (`check --channel snap-stable` passes on it; a release-candidate revision never does).

  No gate moves with the label. A release candidate or a release is a DISTRIBUTION build (the gate above is enforced at build time, as with
  `REDEVOPS_DISTRIBUTION_BUILD=1`), is built from a clean checkout, and only by a push or dispatch run of `main` or `release/*` in this repository (a
  release only of `release/*`: `main` builds release candidates); a local or
  pull-request build can only be a private candidate (`packaging/release_state.py`; any other value is refused). Every qualification, signing and publication gate of
  this procedure applies to it unchanged: a label says what a build was made to be, not that it qualified. Before anything is published,
  `python3 -I packaging/release_state.py check --channel <channel> <files>` reads the About record inside every installer and refuses a build whose state is not the
  one that channel takes: a private candidate goes to no public channel, and a release candidate or a release to no channel but its own (snap candidate takes either). `release-publish` runs it with
  the channel it was dispatched with (`--channel github-prerelease` or `--channel github-release`) on exactly the files it uploads, and `snap-railsapps` with `--channel snap-candidate`; every file added to a release by hand (the DMG,
  the Linux packages) is staged with `privacy_scan.py stage --channel <channel>`, which refuses an installer without a channel or with the wrong state ("Publishing
  what was signed" below). Run `check --channel github-release` on every asset before a prerelease is promoted to a release, and `check --channel snap-stable`
  before `snapcraft release` to stable. GitHub cannot refuse an edit of a release page, nor an asset uploaded to it by hand, so those are caught after the
  fact, by `release_state.py check-release` (prerelease: every installer a release candidate; release: every installer a release; and the signing evidence,
  below): `release-state-check.yml`
  runs it on every `release` event (published, prereleased, released, edited; GitHub runs it from the release's tagged commit and sends no event for an
  uploaded asset or for a change made by a workflow's own token) and daily from `main` over every release, so a hand upload or a promotion is found within a
  day at the latest; `release-publish` runs it on the installers already on a page before it adds a group to it; `published-artifacts-acceptance` runs it
  too. A failure is reported to the owner, and the page is put back by the owner's decision. The releases that carry desktop installers and were published
  before this existed (v0.3.2, v0.6.1, r0prime-v0.1.2 to r0prime-v0.1.12, all private-candidate builds) are listed in `PRE_STATE_TAGS` and reported, not
  refused. Promotion does not change the files: a release-candidate build is refused there, and the release is built again as `release` from the same commit
  and qualified as that build. A build made as a release that then fails qualification is simply never published.

  **Publishing a release (GA).** `release-publish` publishes a `release` with its `channel` input set to `github-release` (the typed confirmation is
  `PUBLISH <tag> <groups> github-release`), under the same gates as a prerelease: the stage step and Gate 6 take only installers whose state is `release`,
  and Gate 6 (before) checks every installer already on the page against `github-release`. The release is never public before every GitHub group is on it:
  the first group creates it as a DRAFT (not a prerelease) at that run's commit of `release/0.6.0`, where the tag is made when the draft is published; a later
  group is added only while it is still a draft; no asset already on it is replaced; and a prerelease page, or a release that is already public, refuses the
  run (one page never mixes release states; a `github-prerelease` run refuses a draft in the same way). The page is read from the release list
  (`release_manifest.py release-json`), because `releases/tags/<tag>` never returns a draft, and two releases of the tag refuse the run. The notarized DMG is
  staged by hand with `privacy_scan.py stage --channel github-release` ("Publishing what was signed") and uploaded to the draft once the first
  `release-publish` run has created it: `gh release upload "$TAG" -R redevops-io/agentic-os <the staged files>`, without `--clobber` and without the staged
  `release-notes.md` (the page text is the one `release-publish` scanned and set). A later `release-publish` run checks it again in Gate 6 (before).
  `release-state-check.yml` does not read a draft (it is not public, and its read-only token cannot see one); it checks the page on the `published` and
  `released` events once the owner publishes it, and daily.

  Publishing the draft is the owner's action, outside the workflow, and comes only after these checks on the operator's machine, with the tools that open every
  installer (7-Zip, msitools and squashfs-tools; the DMG is opened with `hdiutil`, so on macOS):

  ```sh
  TAG=r0prime-vX.Y.Z; R=redevops-io/agentic-os
  gh api --paginate --slurp "repos/$R/releases?per_page=100" > releases.json
  python3 -I scripts/release/release_manifest.py release-json --releases releases.json --tag "$TAG" > draft.json   # the one release of the tag
  # a draft, not a prerelease, of this tag; every file of every GitHub Release group of the manifest is on it with the manifest's sha256
  python3 -I scripts/release/release_manifest.py draft-check --manifest "packaging/release/manifests/$TAG.json" --release-json draft.json
  rm -rf draft-assets && gh release download "$TAG" -R "$R" -D draft-assets      # gh finds a draft by its pending tag; every asset
  python3 -I packaging/release_state.py check --channel github-release draft-assets/*          # every installer a release, with its signing evidence
  python3 -I packaging/release_state.py check-release --release-json draft.json draft-assets    # and every installer the page lists was checked
  gh release edit "$TAG" -R "$R" --draft=false --latest=false   # or --latest=true: the owner's decision (without it GitHub chooses by date and version)
  ```

  The draft's `target_commitish` in `draft.json` is the commit the tag is made at when it is published. After publication, run
  `published-artifacts-acceptance` on the release (docs/RELEASING.md), then `oci-desktop-release.yml`, which mirrors the published release only.

  Where a public build comes from: a DMG, deb or AppImage that is published is the artifact of a `native-packaging` dispatch on `main` or a `release/*` branch
  with the `release_state` input set (a local build, including `build-local-macos-candidate.sh` and the VM builds of `scripts/release/release_orchestrate.py`,
  can only be a private candidate, so that path no longer produces anything a public channel takes); the Windows installers come from a
  `windows-prebuild-r0prime` dispatch with the same input; the snap from `snap-railsapps` (candidate; progression candidate -> stable since 2026-12-25, and no upload without the exact-version sources already on the GitHub Release, docs/release/SNAP_STORE.md "Source availability before every upload"). A `release` snap is built by `snap-railsapps` with
  `release_state: release`, from `release/0.6.0` only, uploaded to candidate, audited there, and that revision promoted to stable by the owner (S1; desktop 0.1.12). The branch rule reads the branch a run was dispatched from (`GITHUB_REF`), not the commit it builds (the Windows prebuild builds the
  frozen `BUILD_COMMIT`): a tripwire against mistakes, as the CI-context rule is. What the tools check on a file staged by hand is its label; that it is the
  artifact of the named CI run is the operator's step: download it from that run (`gh run download <run-id>`) and compare its sha256 with the run's build
  report before staging. The label is a plain field of the About record, so a person who edits it or fakes the CI context in a local build defeats the label
  check; the CI-built paths (`release-publish`, the snap workflow) take their files only from runs they verify themselves.
  Precondition: `release-publish` and `snap-railsapps` run from `release/0.6.0` and use that branch's tools, and a release's tag is made on it, so these checks
  take effect only once `release/0.6.0` is fast-forwarded to a `main` that has them. Do that before the first release-candidate publication.
  Signing: a release candidate or a release is signed in distribution mode (`--distribution`, scope `distribution=yes`), so the distribution gate and the
  distribution About check run again at signing. Every publishing tool given a channel (`release_state.py check` and `check-release`,
  `release_manifest.py stage --channel`, `privacy_scan.py stage --channel`) takes a signed installer (dmg, pkg, msi, msix, appx, exe) only next to signing
  evidence (`EVIDENCE*.txt`), and takes signing evidence only when it records distribution-mode signing (the "gate enforced (--distribution) and passed"
  line) and not private-candidate signing (the "PRIVATE-CANDIDATE signing" line); the daily check reads the evidence on each page too. The evidence must
  be of the installer's own platform: each script words the line its own way (Windows "distribution:    gate enforced (--distribution) and passed", macOS
  "distribution gate: enforced (--distribution) and passed"), and a Windows evidence file never stands for a DMG, nor a macOS one for an MSI or NSIS setup.
  Windows signing mode (owner decision D5, 2026-12-25): `windows-signing-r0prime(-arm64).yml` take the mode from the build, never from an input. Their
  `verify-inputs` job reads the release state from the About record of the qualified build tree (`release_state.py signing-mode`: private candidate
  `distribution=no`, release candidate or release `distribution=yes`); both signing stages write it into their scope file and pass `--distribution` with
  `yes`, so `r0p_gate` runs `check-distribution-gate.py --platform windows --distribution --about-slots` and the container stage runs `check_about.py
  --distribution --expect-commit` on the About record before anything is signed. `sign-container` reads the About record it hands to that check again and
  refuses to sign when it calls for the other mode, and the prebuild refuses a record whose state is not the one it was dispatched with (a build commit
  that predates the input ignores it and writes a private candidate). The macOS DMG of a release candidate is signed with `--distribution` by hand.
* **Signing a private candidate does not imply permission to distribute it.** Notarization uploads the signed dmg to Apple (an Apple-held copy); that is not a distribution
  to users but it is a disclosure to a third party, so it needs its own approval (A-05 of `SIGNING_REQUEST.md`).
* The scripts are distribution-neutral: they never publish, tag, release or upload except the one explicit notarization submission.

* **The scripts enforce this** (round 4, R4-09). In `--real`, `r0p_gate` prints the gate's list of open decisions for the platform and then: with `--distribution` it runs the gate with `--distribution` and REFUSES while any blocker is OPEN or the gate file is malformed (before any signing or upload); without it, it prints "PRIVATE-CANDIDATE SIGNING: signing and notarization do NOT imply permission to distribute" and records it in the evidence. The scope file says `distribution=yes|no` and must agree with the flag. The gate file (`packaging/distribution-gate.json`) and the gate tool are bound by sha256 in the scope (`gate_sha256`, `gate_tool_sha256`); the scripts always run the repository copy (no `--gate`). The gate itself now fails closed: any `REDEVOPS_DISTRIBUTION_BUILD` value other than empty or exactly `0` means distribution, and a DECIDED entry must reference a file of the repository whose sha256 matches.

### 3.3 Identity and evidence-set consistency (open point)

The evidence set `evidence-macos-arm64-unsigned-final3` (manifest sha256 `a16c3687...`) describes the candidate `macos-arm64-unsigned-final2`, which carries the FROZEN names
(`Agentic Apps.app`, `io.redevops.agentic-apps`, version 0.1.0): its `SIGNING_REQUEST.md` lists the old identifiers. The R0-prime identity (rc2) changed the names; a candidate rebuilt
with them needs its own evidence set. The scripts here sign only the R0-prime names and **refuse a dmg that holds `Agentic Apps.app`**. Before any signature the owner must decide
which dmg is signed: the rebuilt R0-prime candidate with a matching, reviewed, unsigned evidence set. Never sign a manifest whose set describes another dmg (G10).

---------------------------------------------------------------------------------------------------------------------------------------

### 3.4 What the scope file is, and is not (plainly)

The scope file plus `--i-have-owner-authorization <sha256>` is a **tripwire against mistakes**: the wrong file, the wrong script version, the wrong day, the wrong identity, a repeated run. It is
**not an authentication.** Anyone who can write a text file can produce a scope file that passes (the round 4 reviewer did, with public hashes and a fake identity string). What authenticates a real
run is that it happens in the owner's own terminal, with the owner's keychain identity, notarytool profile, `az` login or ssh-agent, which no script and no agent here holds. The scripts therefore bind
as much as they can into the scope (script, shared library, entitlement plist, `identity.json`, input hashes, identity and profile hashes, Team ID, gate file and tool, evidence-manifest digest, build and
procedure commit ids, tool hashes on Windows, a UTC window of at most 24 hours) and keep a one-time ledger, but none of that replaces the owner's own action. **Update (RC3):** `build_commit` is now compared with the record's `source.commit` (3.5); `procedure_commit` and `evidence_manifest_sha256` are recorded in the evidence and bind nothing at run time (the scripts cannot see the repository history or the evidence set); the reviewer compares them.

### 3.5 RC3: scope format v3, what is checked, what is only attested, accepted limits

* **Versions.** `scope_version` 3 for `sign_and_notarize_r0prime_macos_v3.sh` and `sign_windows_r0prime_v3.sh`; `sign_manifest_sshsig.sh` keeps scope_version 2. A test compares the key lists and versions in `AUTHORIZATION-TEMPLATE.md` with the scripts.
* **New keys (macOS and Windows, all required, 64 lowercase hex):** `check_about_sha256` (`packaging/notices/check_about.py`), `generate_about_sha256` (`packaging/notices/generate_about.py`), `about_record_sha256` (`agentic_os/about_record.py`), `legal_signers_sha256` (`packaging/legal-allowed-signers`). They are verified before the gate runs; the About check then runs as `python -I -B` from a private copy of those files plus the gate tool, re-hashed after copying, so it executes nothing unpinned.
* **Windows container stage:** `--real --stage container` requires `--licenses-dir DIR` (the Licenses folder of the installer tree; its `about.json` sha256 must appear in the `--container-listing`); the option is refused elsewhere. The stage-`inner` run has no record to check.
* **Build commit.** `build_commit` must equal the record's `build.source.commit`: macOS `--real` (the staged dmg's `Resources/Licenses`) and Windows `--real --stage container` (the `--licenses-dir` folder). Not verified: Windows stage `inner`, the SSHSIG script.
* **Binds nothing at run time:** `procedure_commit`, `evidence_manifest_sha256`. **Owner-attested only:** the form's storage place, who runs and who reviews, the notarization time-box, the certificate window, the quota acknowledgement, the dated frozen-signature check, the entitlement acceptance, the evidence directory and the gate ticks (`AUTHORIZATION-TEMPLATE.md` section 5a lists them).
* **Legal-decision signer separation.** The owner's ssh-agent signs any namespace (OBSERVED by the scope review with a fake agent), so a key that is both the release signer and the legal-decision signer would make the legal gate only as trustworthy as access to the release key. The gate therefore REFUSES the published release fingerprint (`SHA256:wUoE8wxKJpmtTH7GqWXMIl9/BW0SH1Isc5/w9HEiwqA`, the constant of `sign_manifest_sshsig.sh`) in `legal_signer_fingerprints` or `legal-allowed-signers`, in every build mode. The owner chooses a separate legal-decision key (ideally hardware-backed with touch confirmation) and confirms its fingerprint through an independent channel before a distribution run: a procedure step, not a code guarantee.
* **Accepted limits (documented, not fixed in code).** (1) The About check re-reads DATA files after they were hashed or pinned (gate file, `identity.json`, `tauri.conf.json`, `Cargo.toml`, `pyproject.toml`, `agentic_os/__init__.py`, `docs/legal/**`, the `.sig` files): a concurrent same-user writer could swap one; mitigation: run from a clean checkout of the exact commit on the signing host that only the owner controls. (2) The check proves consistency with the repository and the authorized commit, not that the record belongs to the artifact: the record's platform is not compared with the script's, `dirty_files` is not enforced, the Windows `inner` stage binds no commit, unlisted extra files in `Licenses/` are not rejected, the sidecar's embedded copy of the record is not examined in a signing run.
* **Review status.** The changed signing files (`signing-common.sh`, the macOS, Windows and SSHSIG scripts, `AUTHORIZATION-TEMPLATE.md`, this document) need an independent review round before any RC3 signing; nothing here authorizes a signing.

## 4. Authorization scope statements the owner must give

`AUTHORIZATION-TEMPLATE.md` has the fill-in form. Every approval states, in words and as a scope file the script checks:

1. WHAT (sign / notarize and upload / staple / Windows inner / Windows container / manifest SSHSIG), each separately.
2. WHICH bytes: the sha256 of every input (dmg; Windows request files; installers; manifest) and of the script and entitlement plist.
3. WHICH identity: macOS Developer ID Application identity (the scope holds `sha256(identity string)` and the Team ID); Windows Artifact Signing endpoint, account, profile and exact certificate CN; SSH release-key fingerprint.
4. WHICH time: a UTC window (`not_before`, `not_after`, at most 24 hours; a longer window is refused). For Windows the 3-day certificates and the timestamp make this a hard requirement (section 6.5).
5. WHERE data goes: macOS notarization uploads the signed dmg to the Apple notary service; Windows signing sends file digests to the Artifact Signing service through Jsign (what exactly Jsign sends to the service, the digest or more, was not observed here: UNVERIFIED); SSHSIG sends nothing anywhere.
6. WHAT is not authorized: publication, tags, releases, CI use of the secrets, re-use of the authorization for another hash or date.

---------------------------------------------------------------------------------------------------------------------------------------

## 5. macOS: step by step

Script: `sign_and_notarize_r0prime_macos_v3.sh` (bash 3.2 compatible, macOS only, never as root). Modes: `--dry-run` (default), `--adhoc-test`, `--real`.

### 5.1 Prepare (owner, once per run)

1. A fresh signing directory that is NOT a candidate/evidence directory. Copy the input dmg into it and check the hash:
   `mkdir -p "$SIGN/in" && cp -p "<candidate>/Agentic Apps R0-prime_0.1.12_aarch64.dmg" "$SIGN/in/" && shasum -a 256 "$SIGN/in/"*.dmg`
   The script refuses an input inside a directory that looks like a candidate or evidence set (names `macos-arm64-unsigned*`, `evidence-macos-arm64*`, `candidate/`, or files such as
   `README-LOCAL-BUILD.md`, `build-manifest.json`, `release-manifest.json`), and any directory named by `--protected-dir`.
2. The Developer ID Application certificate and its key are in the owner's login keychain (the script never reads the keychain; `codesign` does, with the identity named in the environment).
   The `notarytool` keychain profile was created beforehand by the owner (`xcrun notarytool store-credentials ...`); only its NAME is used.
3. Fill the scope file (`AUTHORIZATION-TEMPLATE.md`) and keep its sha256.

### 5.2 Rehearse without any secret (reviewers can run these too)

```
# 1. plan only (default): prints every command, creates nothing, mounts nothing
packaging/signing/sign_and_notarize_r0prime_macos_v3.sh --input-dmg "$SIGN/in/<dmg>" --expected-sha256 <hex> --out-dir "$SIGN/out-plan"
# 2. the whole sequence with the ad-hoc identity '-' on a COPY (no timestamp, no Apple, no keychain); output is ADHOC-TEST-ONLY_<dmg>
packaging/signing/sign_and_notarize_r0prime_macos_v3.sh --adhoc-test --input-dmg "$SIGN/in/<dmg>" --expected-sha256 <hex> --out-dir "$SIGN/out-adhoc"
```
`--adhoc-test` fails if R0P_CODESIGN_IDENTITY or R0P_NOTARY_PROFILE is set. Its spctl results are EXPECTED to be rejections.

### 5.3 The real run (owner, at the owner's terminal)

```
read -r R0P_CODESIGN_IDENTITY         # typed by the owner; exported below; never echoed into a file or a chat
read -r R0P_NOTARY_PROFILE
export R0P_CODESIGN_IDENTITY R0P_NOTARY_PROFILE
packaging/signing/sign_and_notarize_r0prime_macos_v3.sh --real --notarize \
    --i-have-owner-authorization "$(shasum -a 256 scope-macos.txt | awk '{print $1}')" --scope-file scope-macos.txt \
    --ledger "$HOME/r0prime-signing-ledger" \
    --input-dmg "$SIGN/in/<dmg>" --expected-sha256 <hex> --out-dir "$SIGN/out-real"
```
(Without `--notarize` the run signs and verifies only; the scope file must then say `notarize=no`.)

What the script does, in order, and what it refuses:

0. **How the script must be started (rounds 5 and 6).** Exactly what is and is not guaranteed:

   | Start | Caller's `BASH_ENV`/`ENV`, `SHELLOPTS`+`PS4`, exported functions, a function named `builtin` | PATH-resolved commands before the block |
   |---|---|---|
   | `./script` (shebang `#!/bin/bash -p`) | not read / not imported: nothing of the caller's runs before the block | none, PATH is replaced by a fixed value as the first statements |
   | `bash -p script` | same | none |
   | `bash script`, `sh script` | **NOT guaranteed**: `BASH_ENV` (bash), `SHELLOPTS` with a command substitution in `PS4`, and an exported function named `builtin` run BEFORE the block and nothing in the script can stop them; the script refuses loudly when `BASH_ENV`/`ENV` is set in such a start and otherwise re-executes itself | none |

   **Start the script as `./script` only.** A pre-set `R0P_REEXEC` (or any variable) is never consulted or trusted (round 6, R6-01); the re-exec marker is a positional argument (`--r0p-reexec`) that is trusted only together with privileged mode, and a start that skips the re-exec still ends in `r0p_scrub`, which refuses any environment that is not the allowlist. File descriptors 3 to 9 are closed by the re-exec and every other one up to the soft limit (at most 1024) by the library.
0a. **Starts safely (round 5):** the first executable lines run no function and no PATH-resolved command (reserved words, parameter expansion and `builtin exec` only) and re-execute the script through `/usr/bin/env -i` as `/bin/bash -p` (privileged mode: exported shell functions, `BASH_ENV`/`ENV`, `SHELLOPTS`/`BASHOPTS`/`CDPATH`/`GLOBIGNORE` are not honoured) with fixed PATH, the allowlisted variables and file descriptors 3 to 9 closed; the shebang is `#!/bin/bash -p` as well, so a direct `./script` never reads `BASH_ENV`. Residual: `bash script` (without `-p`) lets a hostile caller environment run a `BASH_ENV` file once in the first shell, and a function named `builtin` would run before the block; both need control of the operator's own shell environment. The re-executed copy then verifies it is that copy (privileged mode, marker, an environment that is exactly the allowlist, no `BASH_FUNC_*`) and closes file descriptors 10 to 63.
1. Requires the environment to BE the allowlist (PATH, HOME, LANG, TERM and three named `R0P_*` variables): if it is not, it re-executes itself once under `env -i`; no marker variable can skip this (round 4: the old `R0P_SCRUBBED` shortcut is gone). Sets PATH to the system directories (`/usr/bin:/bin:/usr/sbin:/sbin`; stubs only with the unit-test switch), unsets the identity and profile variables after reading them so no child inherits them, refuses xtrace and root, and requires system tool locations in `--real`.
2. Reads the names from `packaging/identity.json`; refuses a line that is not distinct from the frozen one.
3. Reads the scope file ONCE into a private copy, hashes the copy against the authorization argument and parses the copy; checks the UTC window (at most 24 h), the script, `signing-common.sh`, plist, `identity.json`, input, identity and profile hashes, the Team ID, that notarize/upload and `distribution` agree with the flags, the ledger (single use) and runs the distribution gate (3.2). The output directory name may contain only letters, digits, `.`, `_`, `-`, `/` and spaces and must not be a symlink.
4. Verifies the input dmg sha256 against `--expected-sha256` (a read), copies it to `out/work/input-copy.dmg` (sha256 re-checked) and attaches THAT copy read-only. The input is never opened for writing.
5. Refuses unexpected content: dmg root items other than the app, `.VolumeIcon.icns` and `Applications`; bundle directories other than `Contents/MacOS` and `Resources`; `Contents/MacOS` holding anything but exactly the launcher, the sidecar and the agent helper `rails-mcp`; any file other than those three that is executable, a library or has a Mach-O magic; non-arm64 binaries; an Info.plist that differs from identity.json (identifier, executable, versions, `LSMinimumSystemVersion` 11.0, `RedevopsReleaseLine`); a missing or executable file in `Resources/Licenses`.
6. Signs inside-out: sidecar (identifier, entitlement plist, `--options runtime`, `--timestamp`), the agent helper `rails-mcp` (its own identifier `helper_signing_identifier` from identity.json, `--options runtime`, `--timestamp`, no entitlements: a stdio helper that talks to the app on loopback needs none), launcher, bundle, never `--deep`.
7. Verifies per binary and for the bundle (`codesign --verify --strict`, no `--deep`): hardened-runtime flag, identifier, entitlements read back FAIL-CLOSED (`--entitlements - --xml`, fallback `:-`, cross-check with the human-readable dump; the sidecar must carry exactly `{"com.apple.security.cs.disable-library-validation":true}`, the agent helper, the launcher and the bundle none, nobody `get-task-allow`), the Developer ID Application / Developer ID Certification Authority / Apple Root CA chain, a secure timestamp, one Team ID equal to the scope's, `Info.plist` bound, sealed-resource count at least the number of `Licenses/` files.
8. Builds the dmg (`hdiutil` UDRW then UDZO, `Applications` link, volume icon flag), signs it, verifies it.
9. With `--notarize`: **one** `xcrun notarytool submit <signed dmg> --keychain-profile <name> --wait --timeout 30m --output-format json` (this UPLOADS the signed dmg, about 40 MB, to the Apple notary service; the ledger gets a `notary-submit` line and `notary/SUBMISSIONS.txt` records the submission before and after; the script also ends the call itself 90 s after the timeout), `notarytool log`, then, only if `Accepted`, `stapler staple` and `stapler validate` on the dmg.
10. Re-mounts the output, copies the app out, verifies its signature and that the binaries equal the signed ones, runs `spctl` on the dmg and the app copy, runs `stapler validate` on the app copy (EXPECTED: no ticket), writes `EVIDENCE.txt`, `OUTPUT.sha256`, `TRANSCRIPT.txt` and `TRANSCRIPT.sha256` (printed too), removes the staged copies file by file.

Output modes: umask 077, so the output directory is 0700 and every file in it, including the signed dmg, is 0600; the owner changes the mode when handing the dmg on.

What is uploaded to Apple, exactly: the signed dmg file (`out/<dmg>`; contents: the signed app with launcher, sidecar, agent helper and the eight `Licenses/` files, the volume icon, the `Applications` link). No source, no evidence set, no credentials (the profile is resolved by `notarytool` from the keychain).
What is stapled: the dmg only. The app inside has no ticket; an app copied out relies on Gatekeeper's online lookup (optional improvement, owner decision O-04: notarize and staple the app before building the dmg; not done by the script).

### 5.4 After the run (owner and reviewer)

1. Independent verification from a different account where possible: `packaging/acceptance/macos-r0prime/verify_dmg.sh --expect signed --team-id <Team ID> ...` (authority chain, runtime flags, timestamps, entitlement set, `spctl`, `stapler validate`).
2. Gatekeeper and stapler transcripts: `spctl -a -t open --context context:primary-signature -vv <dmg>`, `xcrun stapler validate <dmg>`, `spctl -a -vv <app copy>`.
3. **Offline-copy test** (UNVERIFIED until done; records, does not fix): on a clean test account of a Mac with the network switched off by hand, put a COPY of the stapled dmg through a quarantine flag
   (`xattr -w com.apple.quarantine "0081;$(printf %x "$(date +%s)");Safari;" <copy>`), mount it, drag the app to a disposable folder, run `spctl -a -vv` and open it from the Finder. Record what Gatekeeper says, with and without the network. Expectation: the dmg validates offline through its ticket; the unstapled app may need the online lookup.
4. Content equality of input and output (review method): signature-stripped binaries equal, `Info.plist`, icon and every `Licenses/` file byte-identical, cdhashes of dmg, launcher/bundle and sidecar present in the notary log's `ticketContents`.
5. Assemble a NEW evidence set for the signed artifacts (statement subjects = signed hashes, notary log, `codesign -dvvv`, stapler output); the unsigned set is not edited.

---------------------------------------------------------------------------------------------------------------------------------------

## 6. Windows: step by step

Scripts: `r0prime_win_signcommand.sh` (on the Windows build host, no secret) and `sign_windows_r0prime_v3.sh` (on the macOS signing host). Jsign 7.6 (`--storetype TRUSTEDSIGNING`) against Azure Artifact Signing, Public Trust.

### 6.1 Why two stages and a hand-off (STATIC, tauri-bundler 2.9.4 sources)

* The bundler signs, when `bundle.windows.signCommand` is set: the main binary (AFTER patching it in place with the package type, once per package type), every `externalBin` sidecar, the NSIS plugin DLLs and WiX extension DLLs (files of its tool cache), the NSIS uninstaller (a hook that runs the command while the installer is built), and the final installers.
  Consequences: (a) an executable cannot be signed before packaging and left alone, because the bundler patches the launcher afterwards; (b) the installers must be rebuilt after the inner files are signed; (c) the bundler would also sign third-party DLLs with whatever the command does, so the command must skip them; (d) the msi and nsis passes see different launcher bytes (explains the two different launcher hashes in the frozen v0.3.2 installers: INFERRED).
* The build host (Windows) has no secret. The signing host (the owner's Mac) holds access to Artifact Signing through the owner's `az` login. Files move by hand, hashes verified at every hop.

### 6.1a Tools, hashes and the scope on the signing host

The signing host resolves every external tool from the fixed system PATH plus an explicit owner-supplied tools directory (`R0P_TOOLS_DIR`, absolute, owned by the owner, not writable by group or others);
`az`, the java executable, the python executable and `osslsigncode` (or `none`) are pinned by sha256 in the scope (`tool_az_sha256`, `tool_java_sha256`, `tool_python_sha256`, `tool_osslsigncode_sha256`), and the Jsign jar and
the verifier are pinned as before. The Azure coordinates (`R0P_AZ_*`) are unset after they are read, so neither `az` nor Jsign inherits them. The inputs are hashed, copied into the private 0700 work directory, **re-hashed
immediately after the copy and again immediately before each Jsign call**; a file that differs from the authorized hash is refused and never signed (round 4, R4-02).

### 6.2 Round 1: collect the inner files (build host)

1. Clean checkout of the exact commit; build per `packaging/build-windows.ps1` up to the launcher and the staged sidecar (`cargo tauri build --no-bundle`). Keep a copy of the unpatched `target\release\agentic-r0prime.exe` (the bundler patches it in place per package type).
2. Write a config override OUTSIDE the repository, e.g. `override.json`: `{"bundle":{"windows":{"signCommand":{"cmd":"bash","args":["<abs>/r0prime_win_signcommand.sh","%1"]}}}}`.
3. For each package type, restoring the unpatched launcher first: `set R0P_HANDOFF_MODE=collect`, `set R0P_HANDOFF_DIR=<abs>\round1`, `cargo tauri bundle --bundles msi --config override.json`, then the same for `nsis`.
   (UNVERIFIED: `tauri bundle` with a config override and a pre-built binary was not run; if it behaves differently, use `cargo tauri build --config override.json` in a fresh checkout per package type.)
4. Result: `round1\requests-inner\<role>-<sha256>.exe` for launcher, sidecar, agent helper (`rails-mcp.exe`, role `helper`), uninstaller, and `round1\REQUESTS.sha256`, THIS build host's own record of what it asked to have signed (keep it; apply needs it); the unsigned installers are throw-away; unknown executables appear as `unknown-<sha256>.exe` (the signing script refuses that name: review the file, extend the helper, review again).

### 6.3 Stage inner (signing host)

```
export R0P_AZ_ENDPOINT=... R0P_AZ_ACCOUNT=... R0P_AZ_PROFILE=... R0P_AZ_EXPECTED_CN='CN=...'   # typed by the owner
packaging/signing/sign_windows_r0prime_v3.sh --stage inner --input <file> --sha256 <hex> [--input ... --sha256 ...] --outdir "$SIGN/win-inner"            # plan (default)
packaging/signing/sign_windows_r0prime_v3.sh --stage inner ... --real --i-have-owner-authorization <sha256 of scope-win-inner.txt> --scope-file scope-win-inner.txt
```
All files of the stage go in ONE invocation (Jsign makes one extra call per run to fetch the chain). The owner must already be logged in with `az login` as an identity that holds the "Artifact Signing Certificate Profile Signer" role; the token is requested once, into a 0600 file, and read by Jsign through `--storepass file:`.
Jsign settings (unchanged from the frozen v1 run that worked and from v2): `--storetype TRUSTEDSIGNING --keystore <endpoint> --alias <account>/<profile> --alg SHA-256 --tsmode RFC3161 --tsaurl http://timestamp.acs.microsoft.com --tsretries 3 --tsretrywait 10 --name "Agentic Apps R0-prime"`; jar pinned by sha256 (`6cf58aa0...`).
Verification before release (inside `work/`): `verify_signature_v2.py --require-timestamp --expect-cn <exact CN> --expect-eku 1.3.6.1.5.5.7.3.3 --expect-eku 1.3.6.1.4.1.311.97.1.0`; the signed bytes must differ from the input; `osslsigncode` with the Microsoft Identity Verification Root CA 2020 as an informational second opinion (read the `Timestamp Server Signature verification` line, not the exit code: frozen finding F6).

### 6.4 Round 2: rebuild the containers with the signed inner files (build host), then stage container

1. Copy the signed files and the `SHA256SUMS` of the stage-inner run into `round2\signed-inner\` (new directory; hashes re-checked by the helper).
2. Restore the unpatched launcher; `set R0P_HANDOFF_MODE=apply`, `set R0P_HANDOFF_DIR=<abs>\round2`, `set R0P_HANDOFF_REQUESTS=<abs>\round1\REQUESTS.sha256`, `set R0P_EXPECT_SIGNER_CN=<exact CN>`, `set R0P_EXPECT_ISSUER_SUBSTR=<issuer text from the authorization>`, `cargo tauri bundle --bundles msi --config override.json`; again for `nsis`. The helper replaces each inner file by its signed counterpart ONLY when the incoming file's unsigned hash is in THIS host's `REQUESTS.sha256`, `signed-inner/<role>-<sha256 of the incoming file>.exe` exists, matches `SHA256SUMS`, and `powershell.exe Get-AuthenticodeSignature` on it reports Status `Valid`, a signer subject whose first CN is exactly `R0P_EXPECT_SIGNER_CN`, an issuer containing `R0P_EXPECT_ISSUER_SUBSTR` and a timestamper certificate (round 4, R4-07; UNVERIFIED on a real Windows host); a file that is already one of the signed files is accepted; anything else FAILS the build (it never lets an unsigned inner file through); containers are copied to `round2\requests-container\` unsigned.
   (UNVERIFIED: that the NSIS uninstaller and the patched launcher have identical bytes in both rounds. If they do not, the lookup misses and the build fails: fail-closed, then use the online alternative below.)
3. On the build host record the **file list of each rebuilt installer** (for example `msiexec /a <msi> /qn TARGETDIR=<temp>` then a sorted listing with sha256, and the same for the NSIS exe with 7-Zip) into one text file. The container stage in `--real` REQUIRES it (`--container-listing FILE`, hash in the scope as `container_listing_sha256`) and records its hash and line count in the evidence. **The container signing does not inspect the installer contents**: the signature vouches for whatever the hand-off delivered, so the listing (inner file hashes equal to the signed `SHA256SUMS`) must be reviewed before the run, and the Windows acceptance kit must check the installed files afterwards. **RC3:** the stage also requires `--licenses-dir DIR` (the Licenses folder of the installer tree; its `about.json` sha256 must appear in this listing, see 3.5).
4. Check the container names equal the derived ones (`Agentic Apps R0-prime_0.1.12_x64_en-US.msi`, `Agentic Apps R0-prime_0.1.12_x64-setup.exe`), hand them to the signing host and run `--stage container` (same flags, own scope file).
5. On a Windows host: `Get-AuthenticodeSignature` on both containers and on the installed `agentic-r0prime.exe`, `redevops-sidecar.exe`, `uninstall.exe` (Windows acceptance kit step 11). The signing script cannot see inside the containers.

Online alternative (not the default): run the build on a host the owner controls and let `signCommand` call a script outside the repository that signs with the owner's `az` session. That puts Azure access on the build host; never in CI without a separate decision.
Alternative of v0.3.2: sign only the two containers (no inner signing). Weaker: the installed executables stay unsigned.

### 6.5 3-day certificates, timestamps, windows of time

* Public Trust certificates issued by Artifact Signing are valid for 3 days (the frozen leaf: 2026-11-04 03:12:51Z to 2026-11-07 03:12:51Z). Sign inside the authorized window and inside one certificate period, run stage inner and stage container close together, and **always apply the RFC 3161 timestamp**: after the leaf expires, a signature is acceptable only because of its timestamp countersignature. The scripts refuse a run without `--require-timestamp` verification in `--real`.
* The dated frozen-signature check (owner decision 9, on or after 2026-11-07T03:13Z: `packaging/acceptance/windows-r0prime/DATED-CHECK-RUNBOOK.md`) shows whether a real Windows host honours the timestamp after the leaf expired. **Do not rely on Windows signing for R0-prime before that check has been performed and recorded** (recommended gate; UNVERIFIED until the check exists).
* Quota: Basic SKU; expected `1 + number of files` sign-API calls per run (from Jsign's source, not observed). Two stages mean two runs.

### 6.6 Caveats carried over from the frozen ERRATA (still true)

* **MsiDigitalSignatureEx**: Jsign 7.6 does not write that stream into an MSI (osslsigncode warns). The frozen MSI was `Valid` and installed/removed on Windows Server 2022 without it (observed once); Windows 10/11, interactive installs, SmartScreen and `signtool verify /pa` were not tested.
* Azure sign calls and the leaf's CRL/OCSP behaviour are not observed by the scripts; the offline verifier does not check revocation.
* A new publisher identity (a new product name and signer) starts without SmartScreen reputation; Defender can flag an unsigned PyInstaller onefile.
* The signatures cover files, not behaviour: "signed" is not "works" is not "supported".

---------------------------------------------------------------------------------------------------------------------------------------

## 7. The evidence manifest (SSHSIG)

`SSHSIG-manifest-signing.md` and `sign_manifest_sshsig.sh`: namespace `redevops-qa-release@v1`, the EXISTING release key (public fingerprint in `SIGNING_REQUEST.md`), used only through the owner's ssh-agent
after separate explicit authorization; the signature is streamed (stdin to stdout) into a file outside the evidence directory so that no file is added to the set; verification with the public key only.
The key is never read or exported by any script, and it is never placed in an agent for a test. Since round 4 the script copies the PUBLIC key into a private directory, requires the fingerprint in `ssh-add -l` of the owner's agent, signs with `-U` under a throwaway HOME and `SSH_ASKPASS=/usr/bin/false`, and refuses otherwise: it can no longer fall back to a private key file beside the `.pub` (R4-01). The published release fingerprint is `SHA256:wUoE8wxKJpmtTH7GqWXMIl9/BW0SH1Isc5/w9HEiwqA`; the self-test refuses a key whose fingerprint equals it, and `--real` records whether the key matches it.

---------------------------------------------------------------------------------------------------------------------------------------

## 8. Evidence to produce after signing (kept together, hashes in one table)

macOS: `EVIDENCE.txt`, `TRANSCRIPT.txt` + `TRANSCRIPT.sha256`, `OUTPUT.sha256`, `codesign/*.dvvv.txt` (sidecar, helper, launcher, bundle, dmg), the entitlement dumps (`*.entitlements.plist` and `.human.txt`: an empty launcher plist is the proof of "none"), `codesign/SIGNED-BINARIES.sha256` (post-signing hashes), `notary/submit.json`, `notary/log.json` (+ sha256), `notary/staple.txt`, `notary/staple-validate.txt`, `verify/*.txt`, `FAILED.txt` if a run failed (a failed run is never reused), the independent `verify_dmg.sh --expect signed` transcript, the offline-copy test record, the spctl/stapler outputs.
Windows: `EVIDENCE.txt`, `SHA256SUMS` of each stage (pre- and post-signing hashes of every file), the `signcommand.log` of each round, verifier output and the osslsigncode summary, the Windows-side `Get-AuthenticodeSignature` of containers and installed files.
Manifest: the `.sig` file, the record file of `sign_manifest_sshsig.sh` and the verification line.
Plus: an ERRATA file for any statement in the evidence that turned out wrong (the frozen set's practice); the sha256 of the signing scripts, plist and verifier; which statements are UNVERIFIED. Public material only: no token, key, profile name or identity string is in any of them (the certificate's own name appears in `codesign -dvvv` Authority lines, as in the frozen evidence).

### Publishing what was signed

An evidence file that is published must not carry the operator's account name, home directory or any other personal or secret value. `EVIDENCE.txt` is redacted as it is written (`<home>`, `<user>`; `r0p_privacy_redact` in `signing-common.sh`) and the script refuses to finish if anything is left. The other records of a run (`TRANSCRIPT.txt`, `codesign/`, `notary/`, `verify/`) are NOT redacted and are not for publication.

Every file added to a release by hand, and the release notes, are staged through the privacy gate and uploaded only from the staged directory; a finding stages nothing. The same staging step runs the source gate (owner ruling 2026-12-25, the check `release-publish` runs in `validate --files`). It refuses to stage any installer (`.dmg .msi .exe .deb .AppImage .snap .rpm .pkg .msix`) unless both of these hold:

- the installer is a role-installer artifact of the named groups of the release manifest, with the same sha256;
- the source check passes on the files being staged. The gate opens the dmg with `hdiutil`, so run this on the operator's Mac. Its Licenses folder must hold `SOURCE-OFFER.md` naming the macos-dmg group's source commit (not only `SOURCE-OFFER.md.partial`), `THIRD_PARTY_NOTICES.txt`, and a `NOTICES_MISSING.json` that lists nothing. (The third-party source check that the snap upload requires, `scripts/release/third_party_sources.py`, can be run here with `release_manifest.py source-check --third-party-check`; it is not required for these files yet, docs/release/SNAP_STORE.md.)

Without `--source-manifest` and `--source-groups`, an installer is not staged:

```sh
# after the two named files, list every other file to be published (here: everything in a directory that holds exactly those)
python3 -I scripts/release/privacy_scan.py stage --source-manifest "packaging/release/manifests/$TAG.json" --source-groups macos-dmg --into "$BASE/upload" --channel github-prerelease "EVIDENCE-macos.txt=$BASE/out-macos/EVIDENCE.txt" "release-notes.md=$BASE/release-notes.md" "$BASE/to-publish"/*
```

`--channel` names where the files go (`github-prerelease` for a prerelease, `github-release` for a release, which is uploaded to its draft; §3.2). It is required as soon as an installer is staged,
and an installer whose About record states another release state (a private candidate, or a release candidate staged for a release) stages nothing. A signed
installer (the DMG) is staged only together with its `EVIDENCE*.txt`, which must record distribution-mode signing (§3.2).

Run it on the operator's machine (the running account name is then checked too) with `PRIVACY_DENYLIST_FILE` naming a private list of terms kept outside the repository, if there is one. The same gate runs in `verify_signed.py release-manifest`, in `release-publish` before anything is published, and in `published-artifacts-acceptance` over the live release. A finding on a file that is already published is reported to the owner; published files are not replaced without the owner's decision.

### REQUIRED at the next real signing run: the redaction at source has not yet run in a real signing

The redaction was tested with synthetic evidence and by replaying earlier evidence through it; no real signing run has used it. The next one does, and the release does not proceed until every line below is recorded as passed for each signed platform (macOS; Windows x64; Windows arm64 if signed).

| # | Pass criterion |
|---|---|
| R1 | The scripts that ran contain the redaction: `signing-common.sh` and the signing script used have the sha256 the scope file binds, and both name `r0p_privacy_redact`. |
| R2 | The script ended with exit status 0 and wrote `EVIDENCE.txt` (so `r0p_privacy_assert` passed). A stop with a `privacy:` message is a FAIL: nothing is edited by hand and nothing is re-run without the owner. |
| R3 | The redaction took effect: the macOS `EVIDENCE.txt` has `<home>` in its `ledger:` line and `<user>` as the owner in every `ls -l` block. |
| R4 | `env -i PATH=/usr/bin:/bin LOGNAME=runner python3 -I scripts/release/privacy_scan.py scan EVIDENCE.txt` prints `0 findings` (the shapes alone, as CI sees it). |
| R5 | The same scan on the operator's machine with `--require-denylist` and `PRIVACY_DENYLIST_FILE` prints `0 findings`. |
| R6 | `verify_signed.py` gives the same result for the run as it did before the redaction existed: the lines it requires (notary status, stapling, ledger, release commit, signer subject) are intact. |
| R7 | `TRANSCRIPT.txt`, `codesign/`, `notary/` and `verify/` are not redacted: none of them is in the staged upload directory. |

Record the result of R1 to R7, the sha256 of each `EVIDENCE.txt` and the two scan summary lines with the release's qualification evidence.

---------------------------------------------------------------------------------------------------------------------------------------

## 9. Abort and rollback rules

* Any gate fails or any doubt: stop. Nothing is retried, nothing is "fixed up" in place; use a NEW `--out-dir`/`--outdir` for the next attempt.
* **Notarization**: one submission per authorization. If the status is not `Accepted` (Invalid, Rejected, timeout, network error): do not re-sign, re-upload or resubmit without the owner's explicit OK; keep `notary/submit.json` and the log; never reuse a failed submission or its output dmg; if the status is unknown after the timeout, ask Apple's service about the submission id with `xcrun notarytool info <id> --keychain-profile ...` instead of uploading again.
  Time-box: `--notary-timeout` (default 30m); the owner decides in advance how long to wait overall (suggested: one working session) and records it in the authorization.
* A failed run leaves `FAILED.txt` (macOS) or `FAILED` (Windows) with the reason and nothing signed in the Windows outdir; macOS keeps `work/` for diagnosis; neither is a deliverable.
* If a signature was made but a later check fails: the signed file is quarantined (kept for diagnosis, never distributed), the cause is written in an ERRATA/decision note, and the next attempt starts from the unsigned input again.
* A certificate or key problem (suspected exposure, wrong identity used, wrong file signed): stop, tell the owner at once, and let the owner decide about revocation with the issuer (Apple, Azure); the scripts cannot revoke anything.
* Interrupts (INT/TERM/HUP) end the child tool, remove what the Windows script wrote and write the failure marker; mounts made by the macOS script are detached by its trap.

---------------------------------------------------------------------------------------------------------------------------------------

## 10. Secrets handling

* No credential is a command-line argument, a file in the repository, a CI secret, a chat message or an environment variable of a child process: the identity and profile come from `R0P_*` variables of the owner's own shell and are unset right after they are read; the environment of every script must be the allowlist (the scripts re-execute under `env -i` otherwise, and nothing can skip that); PATH is fixed.
* The macOS scripts print a placeholder instead of the identity and the profile; the transcript records `sha256(identity)` only. The Windows script writes the Azure token with `az` straight into a 0600 file in a 0700 directory, hands Jsign `file:<path>`, truncates and removes the file as soon as Jsign returns and on every failure path, and never echoes it.
* Transcripts, evidence and CI artifacts are reviewed for secrets before they leave the machine; the scripts never use `set -x`, and refuse to run under xtrace.
* Keys: no script reads a private key. The SSHSIG key is used through the owner's agent only. Test keys are throwaway files in temporary directories, deleted by name, never in an agent.
* Nothing in `~/.ssh`, `~/.gnupg`, the Keychain or `~/.azure` is read by this package; `az` and `codesign` read their own state when the owner runs them.

---------------------------------------------------------------------------------------------------------------------------------------

## 11. Risks (residual, to be accepted knowingly)

* **R1 Hardened runtime with `disable-library-validation` on the sidecar.** The onefile sidecar extracts six ad-hoc-signed Mach-O files to `$TMPDIR/_MEI*` at every start and loads them. Under the hardened runtime without the entitlement it does not start (OBSERVED, ad-hoc test: "different Team IDs"); with it, library validation is off for that process. Residual: a same-user writer (or root) can replace an extracted module between extraction and import and run code inside the sidecar, which holds the launch secret, the API session and the user's file access (OBSERVED proof of concept; it works identically on the current unhardened candidate). The hardened runtime without `get-task-allow` still blocks `DYLD_*` injection (OBSERVED) and debugger attach (INFERRED). The six libraries are not covered by the notarization ticket. Removal path: a onedir sidecar with every library signed by the Team ID, no entitlement. Behaviour with a REAL Developer ID, notarization and Gatekeeper is UNVERIFIED (INFERRED from the ad-hoc matrix).
* **R2 Same-user dylib planting** is the concrete form of R1; it is outside the threat model of `docs/LOCAL_API_SECURITY.md` (same-user malware) and is documented, not mitigated, by signing.
* **R3 3-day Windows certificates.** A signature without a verifiable RFC 3161 timestamp is useless after three days; re-signing is needed for every release; a failed or skipped timestamp must fail the run (it does, in `--real`).
* **R4 Timestamp-service dependency.** Both platforms depend on a third-party timestamp service at signing time (Apple's, `timestamp.acs.microsoft.com`); an outage blocks or degrades signing and the scripts do not work around it. Windows verification here is offline and does not prove revocation status.
* **R5 SSHSIG has no time and no identity.** The signature proves a holder of the key signed these bytes; it carries no time, no signer identity and no revocation; the date comes only from the record the owner keeps.
* **R6 Unreviewed real paths.** The `--real` branches of both scripts have never run (the frozen v2 production branches had not either); the first run is a first run. Notarization behaviour with the new bundle identifier and entitlements, and Azure behaviour with the new product name, are UNVERIFIED.
* **R7 Hand-off fragility (Windows).** The apply step depends on byte-identical unsigned inputs in both rounds (STATIC reasoning about the bundler); a miss fails closed but costs a round.
* **R8 Provenance.** A signature binds bytes to the identity; it does not show how the bytes were built. The evidence set and the clean-checkout build are the provenance; tag/commit history of the frozen line was rewritten (frozen ERRATA 3) and pins-04 (the exact commit public before it is referenced) is open.
* **R9 Quota and cost.** Artifact Signing is billed per signature beyond the included quota; the owner confirms before a Windows run (the script prints the expected call count).

---------------------------------------------------------------------------------------------------------------------------------------

* **R14 Ledger operations.** `--ledger` is a DIRECTORY (the script creates it; do not `touch` a file there). Keep ONE ledger: a fresh directory per run defeats the replay control by design. A process killed (SIGKILL, SIGINT, SIGTERM) inside a locked section leaves `lock/` behind; the next run waits about ten seconds and then refuses with a message that names it: remove it with `rmdir <ledger>/lock` only when no run is active. Under heavy contention (dozens of parallel runs) the closing `ended` event may fail to get the lock after a signature was made, so a signature file can exist next to exit status 1; the claim and the chain still show exactly one start. "Used" is decided from BOTH `claims/<scope>` and the verified chain: a scope recorded as started whose claim directory is missing is refused even with `--allow-reuse` (tamper). **RC3:** the ledger also holds `claims/<artifact key>` (input dmg, Windows stage inputs, manifest); a second real run for the same artifact is refused even with a new scope file unless `--allow-reuse` is passed, and a failed run burns the artifact claim. Ledger tampering by the owner's own account (deleting the directory, rewriting `LENGTH` after deleting the last event) cannot be prevented.
* **R15 The literals gate is procedural.** G12 (`tools/check-literals-against-sources.sh <sources root>`) is a checklist step the signer performs before the first real run, not a check the signing scripts make; the scope does not bind `LITERALS-PROVENANCE.json` or the checker. `release-signing-key.pub` is used only by the tests and the checker: it is not read by the signing scripts (the decisive comparison in a run is `--expected-fingerprint` against the public key given and the agent's list). The sources it is compared with are local files (the evidence set), not fetched from the owner's `.well-known` URL: the owner confirms the fingerprint against the published key out of band as part of the authorization.
* **R12 Tool pins cover executables only.** On Windows the hashes of `az`, java, the python executable and osslsigncode, plus the sorted list of installed python distributions with versions (names and versions of `signify` and its dependencies; **`tool_python_packages_sha256` covers names and versions only**, not the code), are bound by the scope; the FILES of the libraries, the JDK tree and az's modules are not hashed, and a tool is hashed once and run later (owner-only directories). Pin executables, not trees: this is a documented residual (a manifest of tool trees would close it). `--tools-dir` (jsign/jdk location) is a separate unvalidated option; the Jsign jar is pinned by hash. **Start-up hooks (round 6, R6-03):** the post-sign verifier runs in the python environment, and `python -I` still executes `sitecustomize`/`usercustomize` and `.pth` files of that environment; `python -I -S` would avoid that but removes site-packages, so `signify` cannot be imported (evaluated: not usable). The script therefore refuses any `sitecustomize`/`usercustomize` file under `<venv>/lib` and binds the sha256 of every `.pth` file (`tool_python_pth_sha256`, also printed in the evidence). A swapped library file (for example `signify/__init__.py`) is NOT detected: the owner builds a fresh venv from the pinned wheels (with hashes) on the day of the run, keeps it owner-only, and does not reuse an old one.
* **R13 Visible names.** The identity string and the notary profile name appear in the argv of `codesign` and `xcrun notarytool` (as the Authority line appears in `codesign -dvvv`); they are names, not credentials. The Windows hand-off helper takes `powershell.exe` from `%SystemRoot%\System32` (absolute path, not PATH).
* **R10 The scope file is not an authentication** (3.4). A passing scope check proves only that the stated hashes, window and flags agree; the owner's terminal and credentials are the authentication; the ledger stops accidental repeats, not a deliberate one by someone who can edit the ledger.
* **R11 Gate semantics.** The gate proves that written decisions exist in the repository copy bound by hash; it is not a legal conclusion and a repository writer can still edit the gate file (the hash binding makes that visible to the reviewer, not impossible).

## 12. UNVERIFIED (consolidated)

Real Developer ID signing and notarization of the new bundle id/entitlement; `codesign -d --entitlements - --xml` output on a Developer-ID-signed, timestamped binary; offline first launch of an app copied from a stapled dmg; hardened-runtime behaviour of the signed sidecar through "Start & open" with a Team ID; every Azure call; Jsign output for the new names; `tauri bundle` with `signCommand` and pre-built binaries; the PowerShell signature check of the hand-off helper (no Windows host); whether `ssh-keygen -Y sign -U` with a real agent behaves as the fake-agent tests show; byte-identity of the uninstaller and launcher across rounds; whether files inside the containers carry the signatures; Windows 10/11 behaviour of a Jsign-signed MSI without `MsiDigitalSignatureEx`; behaviour of the dated frozen-signature check; bash other than 3.2.57; Linux.

---------------------------------------------------------------------------------------------------------------------------------------

## Windows: prebuild, signing and post-signing qualification (replaces the old "collect" round of the signing workflow)

The unsigned Windows build is made ONCE, with no credential, by `windows-prebuild-r0prime.yml` (x64) and `windows-prebuild-r0prime-arm64.yml`. They write a PREBUILD MANIFEST (`windows_prebuild_manifest.py`): the source
commit and tree, the pins, this run, the sha256 of each installer, the sha256 and the Authenticode digest of EVERY signable payload (the launcher, the sidecar, the NSIS uninstaller), and a digest of the build tree. The
candidate acceptance (`desktop-candidate-acceptance.yml`, inputs `windows_source_run_id` and `windows_source_artifact` = `unsigned-installers`) and the independent black-box run test exactly those installers. The signed
pre-sign record (`PRESIGN-RECORD.md`) names the manifest's payloads, installers and run.

`windows-signing-r0prime.yml` and `-arm64.yml` take that run's id. `guard`, `verify-inputs`, `repackage` and `verify-signed` have no credential; only `sign-inner` and `sign-container` log in to Azure. They sign the
qualified payloads, repackage them (bundling only: nothing is compiled), sign the two containers, and `verify-signed` checks every signature, compares the extracted content of each final installer with the qualified one
(nothing missing, nothing unexpected, no executable changed beyond its signature) and writes `signing-link.json` (unsigned payload -> signed payload -> final installer). The owner signs the post-sign record that carries its
hash (`presign_record.py link --windows-link`); `release-publish` and `presign_record.py manifest-check` bind the publication and the release manifest to the signed hashes. The review brief is
`WINDOWS-SIGNING-REVIEW-BRIEF.md`.

Payload roles: the MSI build and the NSIS build each make their own launcher, so a build has two launchers, a sidecar, the agent helper and an NSIS uninstaller (seen on a Windows runner; the helper since it ships in every build). The manifest names them `launcher-1`, `launcher-2` (in the order of their file names), `sidecar`, `helper` and `nsis-uninstaller`; the roles are only labels, every check matches payloads by sha256. Two builds of the same commit do not give the same payload hashes, which is why the Windows build is made once and the later stages work on that run's files.

The arm64 build stays a separate Store-track set: its own manifest, its own record (`presign-record-arm64.json`, `presign_record.py make-arm64`), its own post-sign evidence (`windows_arm64_store_track.py`) and never an entry
of the seven-variant manifest.

The arm64 pre-sign record carries only the checks that can run on the UNSIGNED prebuild (`presign_record.ARM64_PRESIGN`: the MSI's platform, read from its summary information, and the PE
machine of the launchers and the sidecar), made by `windows_arm64_store_track.py presign --manifest prebuild-manifest.json --installers unsigned-installers --payloads round1/requests-inner --out checks.json`
on the prebuild run's artifacts, then `presign_record.py make-arm64 --manifest ... --presign-checks checks.json --repo . --commit C --tree T --out presign-record-arm64.json`, which the owner signs like the
x64 record. The other Store-track rows (Authenticode, the signed content of each installer, the MSI and NSIS install smoke on a `windows-11-arm` runner) need the signed files: the signing run makes them
in its `install-smoke` job and fails if any row is not passed. A Store upload takes the signed installers only from a run whose `arm64-store-track` results have all six rows passed.

The signed arm64 installers are also published as an OCI artifact on the public GHCR package `ghcr.io/redevops-io/agentic-apps-desktop`, tag `<app version>-windows-arm64`, as part of the whole desktop set
(owner decision 2026-12-28): one tag per platform and `<app version>-manifest`, the other platforms a byte-identical mirror of the published GitHub Release. They are still never files of the GitHub Release. The release manifest the owner signs (`verify_signed.py release-manifest`, with the arm64 signing run's
`signed-containers-final` under `<evidence>/signed/windows-arm64-container`) names them under `ghcr_artifacts.windows-arm64`, never under `platforms`, so `presign_record.py manifest-check`
and the published-release check read exactly what they read before. `.github/workflows/oci-desktop-release.yml` pushes them only from the named `windows-signing-r0prime-arm64.yml` run on
`release/0.6.0`. It runs only after that run's six Store-track rows have passed, the owner's signature over the release manifest has verified, and that manifest names exactly these files. Every other
file it pushes must be on the published release with the sha256 and size that manifest gives it.
Before the push, the arm64 installers are qualified like the other installers: `desktop-candidate-acceptance.yml` with `windows_arm64_source_run_id` and `windows_arm64_source_artifact`
(group `windows-arm64` of the per-artifact release manifest, `scripts/release/release_manifest.py`). None of the files bound by the owner's pre-sign records changes for this.
(Before schema `/2` the pre-sign record had to carry all six rows, which only the signing run itself could produce: no arm64 signing run could pass its guard.)

### What names the candidate, and where it is set (the freeze checklist)

Each platform group (`platform_groups` in `required_gates.json`: `macos-dmg`, `windows`, `linux-deb`, `linux-appimage`) is frozen on its OWN commit: a correction to one platform re-freezes that group only, and the qualification evidence of the others stays valid. Placeholders (`__SET_AT_FREEZE__`) are refused only for the groups a run names. At a group's freeze, set its pins in ONE change, then run `python3 -I packaging/signing/check_freeze.py --require-frozen --group <group>`:

1. `packaging/signing/freeze.json`: `product_slug`, `product_version`, and `groups.<group>.commit` and `.tree` (`windows` also `tree_prefix`). The older flat shape (`build_commit`, `tree`) is still read and means every group at that commit.
2. For the `windows` group only: `BUILD_COMMIT`, `TREE_PREFIX`, `PRODUCT_SLUG` and `PRODUCT_VERSION` in the `env:` of `.github/workflows/windows-prebuild-r0prime.yml`, `windows-prebuild-r0prime-arm64.yml`, `windows-signing-r0prime.yml` and `windows-signing-r0prime-arm64.yml`; they must equal `groups.windows`.
3. `.github/workflows/release-publish.yml` names NO commit: it reads each group's pin with `check_freeze.py --print-group <group>`, and a pin written into it is refused.
4. The confirmation phrases are NOT written anywhere: the guards derive them (`prebuild <BUILD_COMMIT>`, `prebuild arm64 <BUILD_COMMIT>`, `sign <BUILD_COMMIT>`, `sign arm64 <BUILD_COMMIT>`, `PUBLISH <tag> <groups>`).
5. The pre-sign records are made per group for that group's commit and tree, after its prebuild or build and its acceptance (`gate_retention.py --groups`, below).
6. The pinned tools that open the repackaged archives (credential-free jobs `verify-containers` and `verify-signed`, both architectures): 7-Zip 26.06, `7z2606-x64.exe` sha256 `9b697f65ecc2d9b0152f5ee96d72dde522a7827690349d9307935dacf40f42ec` and
   `7z2606-arm64.exe` sha256 `036a00d478ef81f4b4b85fb37b0f934d558341f3f51aa7d36d2a26454740e625` (the digests GitHub publishes for the ip7z/7zip release). At a freeze check that the version is still at least 25.00 (see the 7-Zip limit below) and, if it is changed,
   change both hashes in both workflows in one change. The credentialed jobs pin the JDK (sha256 `dc6db734...`) and jsign 7.6; the venv is `signing-venv.lock`.
7. `packaging/signing/LITERALS-PROVENANCE.json`: one `git_commit_tree` entry for every distinct group commit and tree, replacing the entries of the previous freeze. Verify what the commit is before writing them.

A guard refuses a run if a pin of a named group is a placeholder, if the Windows workflows and `groups.windows` disagree, if `release-publish.yml` carries a pin, or if a group's commit is not in the repository or its tree is not the frozen one (`tests/test_windows_signing_workflows.py`).

### Per-group records and publication (release manifest v2)

Records are per platform group. `gate_retention.py --scope presign --groups linux-deb,linux-appimage --artifacts ... --host-artifacts ... --blackbox-artifacts ...` qualifies those groups only: their manual gates, plus the product-wide `every_group` gates (black box, integrated journey, real-model packs), which may have run on another group's installer and are bound to it by `--host-artifacts`. The record is schema `redevops.presign-record/2` with a `groups` list; the owner signs it, the link (`presign_record.py link`) and the release-scope report exactly as before (same key, same namespaces), and `presign_record.py verify --group <g>` / `gate-report-check` refuse a record or report made for other groups. A `/1` all-variant record still qualifies every group. Commit them under `packaging/signing/presign/`, at the paths the release manifest names (the Windows group keeps `postsign-record.json` and `release-gate-report.json`).

The release manifest `packaging/release/manifests/<tag>.json` (`redevops.release-manifest/2`, `scripts/release/release_manifest.py`) lists every artifact of every group with its source commit and tree, the build that made it (workflow run and CI artifact, or a named local build for the DMG and the Store app), its sha256 and size, and its records. `release_manifest.py validate` refuses an artifact without provenance, a sha256 that differs from the file to be published, and any group none of whose records binds that exact sha256 and commit. Each installer also needs a `real-build-audit` record (`redevops.real-build-audit/1`: the installer's sha256 and commit, OS version, auditor, findings by severity, the report's path and sha256, which is opened and checked) from a UI audit and functional test of THAT build on a real OS, real UI and real credential store. Every audit of an installer is kept directly in `audits/<installer sha256>/` (no subdirectory) and all of them are read; finding ids are unique and the counts are whole numbers. An open Blocker or Major refuses the artifact unless it is `fixed-in-this-artifact` (or `harness-defect`) with a passed `redevops.audit-retest/1` record of that finding on that installer, naming the audit it answers (`audit`: its path under `audits/<sha256>/`, so one re-test never clears the same id in another audit). Groups may come from different commits: the release notes then list every commit.

Every record reference carries the harness revision (`git:<commit>` of a clean checkout, or `sha256:` of the hand-run driver scripts, named with their paths and commit; `release_manifest.py harness-digest` prints it; the scripts must be acceptance drivers under `packaging/acceptance/integrated_journey/`, `functional_pack/`, `ui_audit/` (where the real-build UI audit drivers are committed) `packaging/acceptance/*_ui.mjs`, or the drivers' own modules named in `release_manifest.HARNESS_SCRIPT_HELPERS` (a closed list, so a gate tool can never be named), each a regular file at that commit, never a directory or a symbolic link) separately from the artifact. The harness commit must be reachable from `refs/remotes/origin/main` or `refs/remotes/origin/release/0.6.0` (fully qualified: a tag named `origin/main` is not a branch) (also in the integrated journey and in `gate_retention.py`'s journey gate). A corrected, published harness re-qualifies the SAME installer sha256 under the new revision, without a product rebuild. A dirty, unrecorded or unpublished harness is refused; so is a record for another sha256. A product-wide gate that ran on another group's installer counts only if that installer is of the same build and commit (`host_bindings` in the group record).

Publication: dispatch `release-publish` from `release/0.6.0` with `release_tag`, `groups` (any of `windows`, `linux-deb`, `linux-appimage`), `channel` (`github-prerelease` for a prerelease of release candidates, `github-release` for a release, §3.2), `signing_run_id` (the Windows signing run, ONLY when `windows` is named; empty otherwise) and the confirmation `PUBLISH <tag> <groups> <channel>`. A Linux-only publication needs no Windows signing run. Every run keeps the distribution gate, the UI lock, the per-group freeze pins, the owner-signed records, the privacy scan of exactly the files published, the release state of every installer (the one state the channel takes: a release candidate for `github-prerelease`, a release for `github-release`; `release_manifest.py stage --channel <channel>` and Gate 6, §3.2), and the post-publication comparison. A build run counts only if it is a completed, successful `workflow_dispatch` run of the group's workflow (`native-packaging.yml` for Linux, and for the windows group's hosted copies and x64 SBOM: the artifacts `third-party-sources` and `redevops-windows-2022` only, from which only role `source`/`source-index` and role `sbom` files are taken; its push builds are tag builds and are always refused) on `main` or `release/0.6.0`, the branches that change only through review and fast-forward (the Actions cache is per branch, so a run on another branch could restore a cache that branch saved; the release build workflows also run `setup-uv` with `enable-cache: false`, and the Windows signing workflows check the prebuild run's branch the same way), built the group's frozen commit, and that commit is reachable from a reviewed branch. Every group's source commit must be reachable from a reviewed branch and pinned in `freeze.json`. With `github-prerelease` the first group creates the prerelease and a later group adds its assets only while it is still a prerelease; with `github-release` the first group creates a draft (not a prerelease) and a later group adds its assets only while it is still a draft, which the owner publishes after the checks in §3.2. Either way a run refuses any asset name that is already there (a published asset is never replaced without the owner's decision) and a page of the other kind. The notarized DMG is staged by hand through the same gates: `python3 -I scripts/release/release_manifest.py validate --manifest packaging/release/manifests/<tag>.json --groups macos-dmg --tag <tag> --repo . --freeze packaging/signing/freeze.json --files <staged dir>` (the `macos-dmg` pin in `freeze.json` is required), then `privacy_scan.py stage --channel <channel>` (the channel of the release it goes to; for `github-release` it is uploaded to the draft, §3.2) with `--source-manifest packaging/release/manifests/<tag>.json --source-groups macos-dmg`, which also runs the source gate on the dmg ("Publishing what was signed"); the Store app and the snap go through their stores and are recorded in the manifest with their channel.

A group is `released` only after post-publication verification: the asset is downloaded from its channel (the GitHub release, the Snap Store revision), its sha256 equals the manifest's, and a basic operational journey passes on an install of that download (`published-artifacts-acceptance`, which writes `downloaded.json` with the downloaded and the installed file's sha256). Each installer's `post_publication.journey.installed_sha256` is that installed sha256 and must equal the manifest's. The manifest records that result per artifact; `validate` refuses `released` without it.

### Before the Azure login, and what runs after it

`sign-inner` and `sign-container` provision and check EVERYTHING before `azure/login`; after it they run the signing script and nothing that downloads, installs or unpacks (a test fails the PR if a fetch, install, unpack or extraction
step of any kind follows the login): the JDK (Temurin 21.0.5+11) and the jsign 7.6 jar are each downloaded and compared with a sha256 written in the workflow BEFORE they are unpacked; the Python venv (signify 0.9.3, olefile 0.47 and
their dependencies, including the Microsoft trust store `mscerts`) is installed with `pip install --require-hashes --only-binary=:all: --no-deps -r packaging/signing/signing-venv.lock` and then
`check_venv_matches_lock.py` shows it holds exactly the locked packages; the scope file is built from those pinned tools and `--dry-run` runs, all before the login. To change a pin: edit `signing-venv.in`, run
`uv pip compile packaging/signing/signing-venv.in --generate-hashes --universal --python-version 3.9 -o packaging/signing/signing-venv.lock`, and change the sha256 in the workflows with a reason in the commit; the tests
compare nothing but the shape (a hash for every wheel), so a reviewer reads the diff.

The repackaged containers are decided by a credential-free job, `verify-containers`, that runs between `repackage` and `sign-container` (one per architecture, on a Windows runner: `contents: read`, no environment, no `id-token`, no secret).
It runs `windows_container_verify.py`: the content check (`windows_container_check.py`: every payload inside the repackaged MSI and NSIS setup is byte for byte the file `sign-inner` signed, everything else is the qualified installers', the WebView2
installer is the recorded one) AND the comparison of the repackaged MSI's TABLES (custom actions, properties, registry, services, files, components, directories, sequences), summary and binary streams with the qualified MSI's
(`windows_msi_tables.py`, tables read by `msi_tables_dump.ps1`). Only when both pass it publishes `approved-containers.json`: the sha256 and name of each container, the prebuild manifest's sha256, the prebuild run, and the run id and workflow sha that
approved them. `sign-container` needs that job, and BEFORE the login it only downloads the list and re-hashes the files it is about to sign (`check_approved_containers.py`: two JSON documents and file hashes; it opens no archive and parses no
installer, so no archive reaches an extractor inside the job that holds the Azure token). It refuses any container that is not on the list, any list made against another manifest, prebuild run, workflow run or sha, any extra installer in the folder, and a manifest whose sha256 is not the one the owner-signed
pre-sign record names (the record's signature is verified in the step before): the chain owner-signed record, manifest, approved list, files to be signed has no gap.

### Limits that remain, named

* The Azure CLI is the runner image's own: its sha256 goes into the scope file and is recorded, not pinned by this workflow.
* The vcpkg ref and the OpenSSL port version of the arm64 build are recorded in its manifest (`toolchain_pins`), not pinned.
* The WebView2 offline installer is downloaded by the bundler from a moving Microsoft link; its hash is recorded and compared at every later stage, and a legitimate Microsoft update between the prebuild and the repackage stops the run before signing: repeat the prebuild.
* The NSIS setup's own installer script is not extractable by the 7-Zip build used: it is covered only by the manual verification `windows-nsis-script-person`, whose exact steps, criteria, record format and attestation are in `NSIS-MANUAL-VERIFICATION.md`.
* 7-Zip: the credentialed jobs run none. `verify-containers` and `verify-signed` install a hash-pinned 7-Zip 26.06 (checked before it runs) and use it for every extraction; its banner is recorded in `container-verify.json`. The prebuild still uses the Windows image's own
  7-Zip, on the installers it has just built itself, to record the WebView2 hash. The 7-Zip history after 24.08 matters to this use: 25.00 fixed a crash on malformed COM (Compound File) archives, which is the container format of an MSI (CVE-2025-53817), 26.00 and
  26.03 improved the Compound code, and 26.01 to 26.06 fixed vulnerabilities in the NTFS, UEFI, UDF, WIM, SquashFS, Ar and XZ handlers (none is the NSIS or CAB handler). A pin below 25.00 is a freeze blocker.
* The MSI comparison reads the top level of the MSI only (the table streams, `Binary.*`, `Icon.*`, the cabinets): a sub-storage or a `_Storages` stream makes it REFUSE, rather than claim to have compared it (the trial's MSI lists 49 flat entries). The sha256 of a cabinet's
  files is tied to the File rows by the member names (the bundler names the members with the File keys), and every MsiFileHash row is checked as the MD5 of the member it names.
* The signed MSI and NSIS are installed and tested by a separately dispatched acceptance run (below), not by the signing workflow.
* The Authenticode digest requires the certificate table to end exactly at the end of the file (real signtool output does); a signer that leaves trailing bytes after the table would be refused, fail-closed, at the first production run.

### The WebView2 installer, the MSI tables, and the NSIS script

* The bundler (`offlineInstaller`) downloads Microsoft's WebView2 offline installer at bundle time from a moving link, with no pinned hash. The prebuild records its sha256 inside each installer in the manifest (`webview2`);
  the container check and `verify-signed` compare it. If Microsoft publishes a new one between the prebuild and the repackage, the run stops BEFORE signing (not tampering, and not the qualified installer either): repeat the prebuild.
* `verify-signed` reads the signed MSI's tables with the Windows Installer COM object (`msi_tables_dump.ps1`) and compares them with the qualified MSI's (`windows_msi_tables.py`): every table, its columns and rows, the binary streams
  (the custom-action DLL, icons, the WebView2 installer) and the summary. It accounts for what a build and a signing legitimately change (the product and package codes, the random ids the bundler writes, the sizes of the signed
  payloads) and nothing else.
* NOT covered, and not claimed: the NSIS setup's own installer script (what it writes, runs and registers at install and uninstall time) is not extractable with the 7-Zip build used; the comparison of its files cannot see it. The
  release gate `windows-nsis-script-person` requires a PERSON (not the author of the build, not the holder of the release key) to install the signed setup and the qualified unsigned setup on a reverted virtual machine with a capture, compare what each does,
  uninstall, and record it in a signed record bound to the signed setup's sha256, the unsigned one's and the candidate commit: `NSIS-MANUAL-VERIFICATION.md` has the steps (S1 to S7), the 14 pass/fail criteria (C1 to C14), the record and what a failure blocks;
  `nsis_state_capture.ps1` and `nsis_state_diff.py` are the person's two tools (a state snapshot before and after, an objective diff against the declared footprint, and a self-test with known-bad fixtures that the person runs first and attaches); `nsis_manual_record.py` helps the person write, seal and check the record; the owner lists the person's key in `nsis-verifiers.allowed-signers` and signs a register of verifiers (`nsis-verifiers.register.json`, namespace `redevops-nsis-verifiers@v1`): both are empty until then, so every record is refused. The independence flags in the record are attestations the owner relies on; the gate cannot verify them.

### The signed installers are tested by a separately dispatched acceptance run

`verify-installed` installs and uninstalls the signed NSIS setup and proves the uninstaller (found through the product's own entry in the uninstall registry, not by searching Program Files): its signature verifies, it is the
Authenticode-equal qualified uninstaller, and it is byte for byte the file `sign-inner` signed. It writes `post-sign-installed/uninstaller-result.json` and `tested.json`; `verify-signed` writes `post-sign-qualification/post-sign-results.json`,
`signing-link.json` and `tested.json`. The other installed-artifact gates (launch, shutdown, upgrade, demo isolation, hostile documents, UI, uninstall) are NOT run by the signing workflow: they are the candidate acceptance run on the
signed bytes, dispatched on purpose:

    gh workflow run desktop-candidate-acceptance.yml --ref release/0.6.0 -f run_id=<any packaging run id> -f windows_source_run_id=<the signing run id> -f windows_source_artifact=signed-containers-final
    # the acceptance runs every variant of its matrix; only the two Windows ones matter here. Then, from the downloaded evidence of that run:
    python3 -I packaging/acceptance/gate_retention.py --scope ci --evidence <evidence> --only-variants 'windows-x64 (msi),windows-x64 (nsis exe)' \
        --artifacts '{"windows-x64 (msi)": "<sha256 of the signed msi>", "windows-x64 (nsis exe)": "<sha256 of the signed setup>"}' --out retention-windows.json

The release gate `windows-signed-acceptance` accepts that file only if its `evidence_record.candidate_artifacts` are exactly the two signed installers' hashes (the jobs record the sha256 of the installer they ran on, and `--artifacts` makes the
check fail on any other): a report of a run on the unsigned installers does not satisfy it. At release scope `gate_retention.py` is given `--post-sign-record packaging/signing/presign/postsign-record.json` and then requires the evidence files `signing-link.json` and `post-sign-results.json` to be the files that record names (their sha256 in
`windows_signing_link_sha256` and `windows_post_sign_results_sha256`), and the signing link to name the signed and the unsigned installers of this release (`--signed-artifacts`, `--artifacts`); without the record those two gates fail, and so does the NSIS manual verification and the release scope itself. The run verifies the record's owner signature (release key, `redevops-presign@v1`) and cross-checks `--signed-artifacts` and `--artifacts` against its `signed_links`. The report of that run (`--out release-gate-report.json`) is signed by the owner (`ssh-keygen -Y sign -n redevops-release-gate@v1`) and committed as `packaging/signing/presign/release-gate-report.json` (+ `.sig`); `release-publish` verifies it with `presign_record.py gate-report-check` against the same `postsign-record.json` it verifies with `presign_record.py verify`. An exceptions file, above the ci scope, is signed by the owner (`redevops-gate-exceptions@v1`) and each row names the candidate commit, the installer's sha256 and the exact check, or it applies to nothing.
The final release manifest is checked, by the person assembling it, with
`python3 -I packaging/signing/presign_record.py manifest-check --manifest <manifest.json> --record packaging/signing/presign/postsign-record.json` (no workflow runs it: `release-publish` publishes only the signed installers).
