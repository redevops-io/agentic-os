# Pre-sign qualification record

Purpose. Nothing is signed, and nothing signed is published, unless a record says that the exact candidate (commit, tree, installers, UI bundle, dependency locks) passed every mandatory gate, including an independent black-box run, before signing. The record is checked by code in three places, and each refuses on its own.

## What the record is

`redevops.presign-record/1`, made by `packaging/acceptance/gate_retention.py --scope presign ... --record-out` (only a plain QUALIFIED report at that scope makes one). It holds:

- the candidate: commit, tree, sha256 of `packaging/projects_ui.lock.json` and of the UI bundle it pins, of `packaging/requirements.lock`, `uv.lock` and `packaging/toolchain.env`;
- the seven frozen unsigned installers, by variant, with sha256; the unsigned inner Windows files (`windows_inner`, and `windows_arm64_inner` when the arm64 build is qualified);
- the gates satisfied, each with its evidence class; the verdict; no blocking finding and no listed exception;
- the UI the evidence ran on (`ui.override` false on every variant, one fingerprint);
- the independent black-box result: its package digest, its sha256 and the installers it names;
- the sha256 of every result file read, and how many invalidated files the list holds.

A post-sign record (`stage: postsign`) is the same body plus `signed_links` (unsigned sha256 to signed sha256, per variant) and the sha256 of the pre-sign record it extends. `presign_record.py link` makes it; it refuses a link that does not start from the qualified installer.

## Where it lives and how it is authenticated

The record and its signature are committed with the re-pin change, at `packaging/signing/presign/presign-record.json` (+ `.sig`) and, after signing, `postsign-record.json` (+ `.sig`). The signature is an SSH signature (`ssh-keygen -Y sign -n redevops-presign@v1`) by the release key whose public half is `packaging/signing/release-signing-key.pub`; the verifier pins its fingerprint. The owner signs; no workflow and no agent holds the key. The namespace differs from the manifest's, so a signature of the manifest cannot be reused as a record.

Options considered:

| Option | Protects against | Does not protect against |
|---|---|---|
| A record committed in the re-pin change, its sha256 pinned in the workflow | a stale or wrong-commit record; accidental edits | anyone who can push to the branch changes the record and the pin together |
| An SSH-signed record (chosen) | any change to the record by someone without the owner's key; a record for another purpose (namespace) | a person with write access to an unprotected branch can still change the verifier, the workflow and the public key together; and a key holder can sign a bad record |
| A keyless CI attestation of the retention run | a record not produced by that workflow | the evidence it summarizes still includes hand-run and person steps; it ties the record to a runner, not to a person's decision |

**Branch protection today: none.** `release/0.6.0` is not protected (no rules; the only ruleset, for `main`, is disabled). So, as it stands, enforcement is only as strong as write access to that branch: anyone who can push there can change the verifier, the workflows, the public key and the record together. The design is as strong as (a) a protected `release/0.6.0` with required review of `.github/workflows`, `packaging/signing` and `packaging/acceptance`, once the owner decides that, and (b) the owner's key, which no workflow or agent holds. The record cannot tell that the people who made the evidence did what the files say; the independence of the black-box party is the party's own statement.

## What each enforcement point checks

`presign_record.py verify` exits non-zero, and the step stops, unless: the signature verifies with the release key under the namespace; the schema and stage are right; the record was produced by `gate_retention.py` at scope `presign`, by the version in this checkout, against this checkout's `required_gates.json`; the verdict is plain QUALIFIED; the commit and tree equal the ones being signed; the lock and UI hashes equal those of the commit; every mandatory gate of the repository's own list (rebuilt from that list, not read from the record) is satisfied, each with the evidence class the list declares, and every class has satisfied evidence and none blocking; `ui.override` is false everywhere and one UI was served; the independent black-box result is present and bound to the package digest rebuilt from the installer hashes; no listed invalid evidence is among the files; and the bytes being signed or published are the ones the record names.

- **macOS script** (`sign_and_notarize_r0prime_macos_v3.sh`, `--real`): needs `--presign-record` and `--presign-sig`; verified in `signing-common.sh` (`r0p_presign`) after the distribution gate and before any key is used, for the input dmg's sha256 and the scope's build commit.
- **Windows workflows** (x64 and arm64): the `guard` job verifies the record; `sign-inner` compares the unsigned inner files in `REQUESTS.sha256` with the qualified installers' inner files before the Azure login; `sign-container` verifies the record again. The tooling and record come from the dispatched ref, because the build commit predates them.
- **release-publish**: verifies the post-sign record against the signed installers it uploads.

## The owner's commands

1. Make the record (anyone; it only reads evidence): `python3 -I packaging/acceptance/gate_retention.py --scope presign --evidence EVIDENCE --manual MANUAL --artifacts frozen.json --journey-artifacts journey-snap.json --repo . --candidate-commit COMMIT --candidate-tree TREE [--windows-inner inner.json] --record-out presign-record.json`. It refuses unless the report is plain QUALIFIED. `journey-snap.json` is `{"linux-arm64 (snap)": "<sha256>"}`, the candidate snap the integrated journey ran on (it is not one of the candidate variants).
2. Review it, then sign it (this is the owner's step; the release key stays in the owner's ssh-agent):
   `ssh-add <release private key>` (the passphrase is asked there), then `packaging/signing/presign/sign_presign_record.sh --record presign-record.json`.
   The script prints what the record says (commit, tree, verdict, the seven installer hashes, the gates and classes, the black-box digests), asks the owner to TYPE the record's sha256, checks that the agent holds the release key, signs once in namespace `redevops-presign@v1`, and verifies the signature exactly as a signing step will. It signs nothing else and commits nothing.
3. Commit `presign-record.json` and `presign-record.json.sig` to `packaging/signing/presign/` with the re-pin change.
4. After signing: `presign_record.py link --record presign-record.json --links links.json --out postsign-record.json` (the unsigned and signed sha256 of each installer), then sign it the same way and commit it as `postsign-record.json` (+ `.sig`) before `release-publish` is dispatched.

A dry run with a throwaway key (no agent, no release key) is `packaging/signing/presign/sign_presign_record.sh --record R --private-key K --pubkey K.pub --fingerprint SHA256:... --confirm-sha256 HEX`; `tests/test_presign_record.py::test_the_owners_signing_command_signs_a_record_with_a_throwaway_key_end_to_end` runs it, shows the signature accepted by the verifier, the same record refused after an edit, nothing signed when the typed digest is wrong, and the release fingerprint not accepted for a throwaway key.

## macOS: the DMG that qualifies is the DMG that is signed

The script is given a copy of the frozen unsigned DMG X (`--input-dmg`, `--expected-sha256 X`); the record names X; the scope file names X (`input_dmg_sha256`); the three must agree, and the record's commit and tree must be the scope's build commit. A DMG rebuilt from the same commit has another sha256 and is refused: the 0.1.10 flow (qualified `9b549765`, signed `49c707b2`, a rebuild made after the first signing attempt failed) would have been refused at that step, which is the point.

If signing fails after the ledger has recorded the DMG:
- Failure before anything was signed or sent (as the first 0.1.10 attempt: the timestamp was refused after a long wait, nothing signed, nothing sent to Apple): the ledger entry is spent. The owner may re-run with `--allow-reuse` (the reuse is recorded in the ledger). The bytes are unchanged, so the record is still valid and nothing is re-qualified.
- Failure after a signature or a notarization submission, or any other change to the bytes: discard the outputs, rebuild the DMG from the same commit (a new sha256 Y), and re-qualify Y: run the candidate acceptance's macOS job and the real-model, MCP and macOS-only hand-run gates on Y; have the black-box party re-run the macOS cases on Y and issue a new result bound to the new package digest (the digest covers all seven hashes, so the result is re-issued as a whole, with the six unchanged variants carried over); make a new record with `--artifacts` holding Y; the owner signs it. The evidence of the other six variants stays valid while it still names its own bytes.

## Windows: a rebuild is a different artifact

The Windows workflows today build the unsigned files themselves (round 1) and sign those. The inner files they build are not byte-comparable with the ones in the qualified installers (the launcher embeds build-specific data; the sidecar's package metadata and SBOM hash differ), so the inner-file check above refuses every run until the signing input is the qualified build. Options, with costs:

| Option | What it is | Cost | Covers the rebuilt container? |
|---|---|---|---|
| (a) Sign the qualified build (recommended) | A new workflow `windows-prebuild-r0prime.yml` runs round 1 once, without signing, and uploads the unsigned installers and the round-1 state. The acceptance and the black-box party test those installers. The signing workflow stops building: it takes `prebuild_run_id`, checks the run is a successful prebuild at BUILD_COMMIT, downloads its round-1 state and signs exactly those inner files. | Move one job into a new file and add one input; the Windows candidate acceptance reads the prebuild artifact instead of the packaging run's Windows installers; the signing procedure's section on round 1 changes (collect is no longer part of the signing run); a new independent review of the changed signing workflow. No new build technology. | The containers are rebuilt around the signed inner files from the same round-1 state, so they are not the qualified bytes. The post-sign record links each signed installer to the qualified unsigned one, and the evidence for the signed bytes is the release-scope gates on them (published-artifacts acceptance, Gate S) plus a content comparison of the file lists (everything identical except the signed inner files and container metadata). |
| (b) Make the Windows build reproducible | Fixed timestamps, path remapping, PyInstaller and WiX/NSIS reproducibility, so a second build is byte-identical. | Large and uncertain: three toolchains, the sidecar's SBOM hash and package metadata change per build; needs repeated-build evidence. | It would let the signing run rebuild and still match. Not recommended as the first step. |
| (c) Keep the rebuild, qualify it | The signing run's round 1 becomes a pre-sign build that is itself accepted before signing. | Same as (a), because to be the bytes that get signed they must be the ones that were built once. | As (a). |
| (d) Compare, not require, the inner files | Weaken the check to the file list. | Not an option: it is the "a rebuild is equivalent" rule the owner withdrew. | |

Decision: (a), now implemented (the owner approved it for x64 and arm64). The change is in the workflows themselves (see `SIGNING-PROCEDURE-R0PRIME.md`, "Windows: prebuild, signing and post-signing qualification", and `WINDOWS-SIGNING-REVIEW-BRIEF.md`): the signing workflow loses its `collect` job, gains the `prebuild_run_id` input and a guard step that checks the named run, and its two downloads of `round1-state` take `run-id`. The record's `windows_inner` is then the prebuild's `REQUESTS.sha256`, which the sign-inner step already compares. The arm64 workflow needs the same change and its own qualification (it is not one of the seven variants). Tested without signing anything: both workflow files parse; the record, inner-file and dispatch-checkout steps are still before the Azure login in `sign-inner`; the structural tests of this record pass. Not testable here: a Windows run of the prebuild (it assumes the bundler produces the unsigned installers in collect mode) and the acceptance on its output.

## Consequences

- The Windows workflows rebuild the unsigned files from source. If a rebuilt inner file differs from the qualified one, signing refuses: a rebuild is a different artifact. The next release has to qualify the bytes it signs (take the qualified inner files as the signing input, or run the whole acceptance on the rebuilt ones and record those).
- The arm64 build is not one of the seven qualified variants. Unless the record names qualified `windows_arm64_inner` files, arm64 signing refuses.
- The arm64 build has its own pre-sign record (`presign-record-arm64.json`, schema `redevops.presign-record-arm64/2`): its commit, installers, payloads and prebuild, plus the checks that can run on the
  unsigned bytes (`presign_record.ARM64_PRESIGN`: MSI platform Arm64, launchers and sidecar PE machine 0xAA64), made by `windows_arm64_store_track.py presign`. The rows that need the signed files
  (Authenticode, the signed content, the install smoke on a `windows-11-arm` runner) are made by the signing run's `install-smoke` job, which fails if any is not passed; the Store upload takes only a
  run whose `arm64-store-track` results have every row passed. (Schema `/1` required all six rows before signing, which no run could produce; it is refused.)
- Re-making a record is needed whenever the commit, any installer, the UI bundle, the locks, the gate list or the verifier changes.
- Not covered here: the signing scripts' own scope files (they bind other hashes), and what the owner types at the terminal.
