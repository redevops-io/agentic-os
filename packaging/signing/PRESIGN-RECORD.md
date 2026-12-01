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

So the chosen design is only as strong as the protection of the branch that holds the workflows, the verifier and the public key (a protected `release/0.6.0` with required review of `.github/workflows`, `packaging/signing` and `packaging/acceptance`) and of the owner's key. The record cannot tell that the people who made the evidence did what the files say; independence of the black-box party is the party's own statement.

## What each enforcement point checks

`presign_record.py verify` exits non-zero, and the step stops, unless: the signature verifies with the release key under the namespace; the schema and stage are right; the record was produced by `gate_retention.py` at scope `presign`, by the version in this checkout, against this checkout's `required_gates.json`; the verdict is plain QUALIFIED; the commit and tree equal the ones being signed; the lock and UI hashes equal those of the commit; every mandatory gate of the repository's own list (rebuilt from that list, not read from the record) is satisfied, each with the evidence class the list declares, and every class has satisfied evidence and none blocking; `ui.override` is false everywhere and one UI was served; the independent black-box result is present and bound to the package digest rebuilt from the installer hashes; no listed invalid evidence is among the files; and the bytes being signed or published are the ones the record names.

- **macOS script** (`sign_and_notarize_r0prime_macos_v3.sh`, `--real`): needs `--presign-record` and `--presign-sig`; verified in `signing-common.sh` (`r0p_presign`) after the distribution gate and before any key is used, for the input dmg's sha256 and the scope's build commit.
- **Windows workflows** (x64 and arm64): the `guard` job verifies the record; `sign-inner` compares the unsigned inner files in `REQUESTS.sha256` with the qualified installers' inner files before the Azure login; `sign-container` verifies the record again. The tooling and record come from the dispatched ref, because the build commit predates them.
- **release-publish**: verifies the post-sign record against the signed installers it uploads.

## Consequences

- The Windows workflows rebuild the unsigned files from source. If a rebuilt inner file differs from the qualified one, signing refuses: a rebuild is a different artifact. The next release has to qualify the bytes it signs (take the qualified inner files as the signing input, or run the whole acceptance on the rebuilt ones and record those).
- The arm64 build is not one of the seven qualified variants. Unless the record names qualified `windows_arm64_inner` files, arm64 signing refuses.
- Re-making a record is needed whenever the commit, any installer, the UI bundle, the locks, the gate list or the verifier changes.
- Not covered here: the signing scripts' own scope files (they bind other hashes), and what the owner types at the terminal.
