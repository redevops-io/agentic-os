# Releasing agentic-os

This is the checklist for cutting a release. It exists because three things drifted apart:

| Where | State when this was written |
|---|---|
| `pyproject.toml` `version` | `0.2.4` |
| Latest git tag | `v0.3.27` |
| GitHub "Latest release" object | `v0.3.7` (stale) |

Git tags are pushed more often than GitHub Release objects are created, and `pyproject.toml` was not bumped
alongside them. Downstream repos pin `agentic-os` by git tag (`@v0.3.x`), so the tag is the source of truth;
the package metadata and the GitHub Release should follow it at release time.

Re-verify the drift before you start:

```bash
grep -m1 '^version' pyproject.toml
git fetch --tags && git tag --sort=-v:refname | head -3
gh release list --repo redevops-io/agentic-os --limit 5
```

## Branches

`main` is the only development branch. **Every change lands on `main` through a pull request**: features, fixes, version
bumps, freeze pins, and fixes made while a desktop release is in progress.

`release/0.6.0` is the branch the desktop signing and publication workflows run from. **It only ever fast-forwards from
`main`**, to a commit that is already on `main`. It takes no pull request, no merge, no cherry-pick, no commit of its own and
no force push. There is no freeze-time exception.

```bash
git fetch origin
C="$(git rev-parse origin/main)"                          # or an earlier commit on main
git merge-base --is-ancestor "$C" origin/main             # it is on main
git merge-base --is-ancestor origin/release/0.6.0 "$C"    # and this is a fast-forward
git push origin "$C:refs/heads/release/0.6.0"             # never with --force
```

A fix needed during a release therefore brings with it everything merged to `main` before it. When that is not acceptable,
hold other merges to `main` until the release is done.

## The release script

**Cut and verify kernel releases with `scripts/cut_release.py`**, run with the kernel's Python environment (it also needs
`git`, `gh`, `node` and `npm`). Do not run the publishing commands by hand: v0.4.24 was published with a browser archive
that did not load, because a failing check was piped into `tail`.

**A release is of one commit contained in main**, named by its id; everything after the tag is built from the tag, which
does not move. **Nobody holds merges** while a release is cut: what is not in the commit ships next time, and a later merge
does not cancel the commit's checks.

```bash
C="$(git rev-parse origin/main)"     # the merge commit of the release PR, taken right after merging it
python3 scripts/cut_release.py candidate vX.Y.Z --commit $C                  # integration-checks on exactly that commit (branch rc/vX.Y.Z)
python3 scripts/cut_release.py check     vX.Y.Z --commit $C                  # it is this version and every run on it passed
python3 scripts/cut_release.py publish   vX.Y.Z --commit $C --notes NOTES.md # build, probe, tag, DRAFT, re-download, check, publish, images
python3 scripts/cut_release.py verify    vX.Y.Z                              # the published assets: run before deploying from a release
```

A release candidate uses the tag `vX.Y.ZrcN` and the package version `X.Y.ZrcN`. The script publishes it as a pre-release and
leaves "Latest" where it is. `KERNEL_REF` and `apps/infra/requirements.txt` keep the last published final release.

`NOTES.md` is written by hand and is published as the release text, so scan it first, with the private denylist set
(`PRIVACY_DENYLIST_FILE=<file> python3 scripts/release/privacy_scan.py scan --require-denylist NOTES.md`). That step is a
procedure: `cut_release.py publish` does not run it. Never use GitHub's generated notes (`--generate-notes`,
`generate_release_notes`): they name the pull-request authors and are written after any scan.

The scanner allows nothing by name. Its only exceptions are the exact, hash-pinned ones in the module text of
`scripts/release/privacy_scan.py` ("EXACT PINS"), each approved one by one and reviewed by a fixed date. PX-5 was
owner-approved 2026-12-09 (coordinator relay), like PX-3. It covers the authorship paragraph of the context-runtime v0.7.1
licence, in the redevops-projects image and in the desktop 0.1.10 notices file
(`Licenses/THIRD_PARTY_NOTICES.txt`, the seven frozen files by sha256: five installers and the two 0.1.10 snaps). The amendment
approved 2026-12-15, within the existing decision and with no licence change, adds the seven desktop 0.1.11 notices files (build commit
8cf9e4eb, context-runtime v0.7.4, the same paragraph) by sha256, and the dependency's own
`context_runtime-0.7.4.dist-info/licenses/LICENSE.md`, which the 0.1.11 sidecar bundles, by its sha256 and path ending, inside desktop
installers only. Any other copy of the same identity is still refused. The amendment of 2026-12-22 is within the existing decision, with
no licence change. It moves only the redevops-projects image path to `context_runtime-0.7.5.dist-info`: the kernel pins context-runtime v0.7.5,
whose licence files are byte for byte the v0.7.4 files. The owner-approved amendment of the same day adds the seven desktop 0.1.12 notices files (build commit
0c419c17, context-runtime v0.7.5, the same paragraph) by sha256, and the bundled `context_runtime-0.7.5.dist-info/licenses/LICENSE.md`,
byte for byte the v0.7.4 file, by its sha256 and path ending, inside desktop installers only. It covers those release artifacts and the
dependency version only: no relicensing, no change of distribution rights, no additional bundled dependency and no Enterprise activation.
PX-6 is owner decision W1-b (option A, 2026-12-30). It approves the authorship paragraph as context-runtime v0.7.5 publishes it
in its `LICENSE.md` (public at that tag). It is a fourth hash of that one paragraph, used like the three wordings of this repository's own
`LICENSE.md`, but narrower. It matches only the whole paragraph by its sha256, and only in licence and notices files: a published
`LICENSE`, `LICENSE.md`, `LICENSE.txt`, `THIRD_PARTY_NOTICES.txt` or `THIRD_PARTY_NOTICES.md`, or such a file inside a desktop installer, for example
`Licenses/THIRD_PARTY_NOTICES.txt` and the sidecar's copy of it. It hides the paragraph from the identity rules only. It expires on
PINS_REVIEW_BY (1 March 2027) like every exact pin. It never applies to release notes, evidence, checksum lists, manifests, SBOMs, images
or any other member of an installer. Installer bytes, licence texts and contributor terms are unchanged. The decision does not authorize
relicensing or broader privacy exceptions.

After publication, the privacy watch can pass an asset only through an owner-signed acceptance record, which names the asset by
sha256 with its exact findings (owner decision 2026-12-26, Option A). Records are inactive until the owner signs one. The owner's
steps are in [release/PRIVACY_ACCEPTANCE.md](release/PRIVACY_ACCEPTANCE.md).

`publish` makes the release public only after the assets downloaded back from the draft match their checksum, hold what
the tagged source builds and run in WebAssembly Python. It then builds and signs the images and waits for success. If the
image run fails after publication, fix the cause and run `images vX.Y.Z` (the build is of the tag).
The checklist below covers preparing the version (steps 1 to 3); the script replaces steps 4 to 6.

## Checklist

Before the release is announced: link [UPGRADING.md](UPGRADING.md) at the top of the release notes and copy its "Do these first" list
there.

1. Start from an up-to-date `main`. `integration-checks` (the Support, Billing and Outreach apps against real, throwaway
   Chatwoot, Lago and Twenty instances; the unit tests use stand-ins and cannot show it) must pass on the commit being
   released: `cut_release.py candidate` runs it there. A failure is a release blocker for the app it names.
2. Pick the next version `X.Y.Z` (the tag will be `vX.Y.Z`; it must be greater than the latest existing tag).
3. In a release PR, set `version = "X.Y.Z"` in `pyproject.toml` so it equals the tag you are about to create.
   In the same PR set `ARG KERNEL_REF=vX.Y.Z` in every `apps/*/Dockerfile` and the pin in
   `apps/infra/requirements.txt` (`tests/test_app_dockerfiles.py` enforces they equal the pyproject version).
   Merge it.
   Between releases `main` carries the next version as `X.Y.Z.devN` (also in `agentic_os.__version__` and the two
   `uv.lock` files), never the number of a published release: pip skips an install whose version it already has. A
   development version is not tagged, and `KERNEL_REF` and `apps/infra/requirements.txt` keep the last published tag.
4. Release the merge commit with the script above (`candidate`, `check`, `publish`). It tags, creates the release as a
   draft, checks the downloaded assets, publishes and builds the images from the tag. Pushing a `v*` tag also starts
   `.github/workflows/native-packaging.yml`, an unsigned build of the installers kept as workflow artifacts: it creates no
   release and publishes nothing.
5. If the script stops, fix the cause and run the same command again: an existing tag at that commit is reused, never moved.
6. `cut_release.py verify vX.Y.Z` before deploying from the release.
7. Bump the `agentic-os` tag pins in downstream repos separately, via their own PRs.

## Desktop releases (branch `release/0.6.0`, tags `r0prime-vX.Y.Z`)

A desktop release page must carry, besides the installers:

- `release-manifest.json`, `release-manifest.json.sig` and `release-signing-key.pub` (the owner signs the manifest);
- one CycloneDX SBOM per platform and architecture shipped: `sbom-macos-arm64.cdx.json`, `sbom-windows-x64.cdx.json`,
  `sbom-linux-amd64.cdx.json`, `sbom-linux-arm64.cdx.json`. Each `native-packaging` leg uploads its SBOM as an artifact of
  that name. Put them under `<evidence>/sbom/` before building the manifest: `scripts/release/verify_signed.py
  release-manifest` (on the release branch) refuses a platform without its SBOM and lists each SBOM's sha256 in the
  manifest, so the one signature covers them. In the per-artifact manifest (`packaging/release/manifests/<tag>.json`) the
  windows group takes its SBOM from the `native-packaging` run's `redevops-windows-2022` artifact, because the Windows signing
  run does not carry it. Only role `sbom` may come from that artifact (`release_manifest.SBOM_WORKFLOWS`), and the run is
  checked like a Linux build run.

**The GitHub Release: prerelease or release.** `release-publish` (from `release/0.6.0`) takes a required `channel` input, and the
typed confirmation names it: `PUBLISH <release_tag> <groups> <channel>`.

- `github-prerelease` publishes a prerelease. Every installer must be a release candidate.
- `github-release` publishes a release. Every installer must carry the release state `release` (owner decision D1). The first
  group creates the release as a draft at the run's commit, not as a prerelease. A later group is added only while the release
  is still a draft. Nothing is public until the owner publishes the draft by hand, outside the workflow.

One page never mixes the two: a `github-release` run refuses a prerelease page, and a `github-prerelease` run refuses a draft or
a release. Every other gate is the same for both channels, and no existing asset is ever replaced. The notarized DMG is staged
by hand with `privacy_scan.py stage --channel <channel>` and, for a release, uploaded to the draft. Before publishing the draft,
the owner checks that every GitHub group is on it and runs `release_state.py check --channel github-release` on every asset. The
exact commands are in `packaging/signing/SIGNING-PROCEDURE-R0PRIME.md` §3.2.

**The desktop set on GHCR.** The whole signed set is also an OCI artifact on `ghcr.io/redevops-io/agentic-apps-desktop`, one tag per
platform, in the layout of the `0.6.1-*` tags:

| Tag | Files |
|---|---|
| `<app version>-macos-arm64` | the notarized DMG and `sbom-macos-arm64.cdx.json` |
| `<app version>-windows-x64` | the signed MSI and setup.exe and `sbom-windows-x64.cdx.json` |
| `<app version>-windows-arm64` | the signed arm64 MSI and setup.exe, the arm64 signing run's `EVIDENCE-windows-arm64.txt` and `release-manifest.windows-arm64.json` (no SBOM yet) |
| `<app version>-linux-amd64` | the deb, the AppImage and `sbom-linux-amd64.cdx.json` |
| `<app version>-linux-arm64` | the deb, the AppImage and `sbom-linux-arm64.cdx.json` |
| `<app version>-manifest` | `release-manifest.json`, `.sig` and `release-signing-key.pub` |

Every platform tag also carries those three manifest files. Snaps are not pushed: the Snap Store distributes them. The tags are
public and add-only, and none is ever overwritten.

The macOS, Windows x64 and Linux tags mirror the published GitHub Release byte for byte. The workflow downloads each file that
the owner-signed `release-manifest.json` names under `platforms` and `sbom` from the release, and refuses if one is missing or
differs. The Windows on Arm installers are never files of the release page. They come from the arm64 signing run.
The `windows-arm64` tag carries every file `release_manifest.py stage --channel ghcr` stages for that group: the two installers,
the signing run's evidence (`EVIDENCE-windows-arm64.txt`, role `evidence` in the per-artifact manifest, the arm64 counterpart of
`EVIDENCE-windows.txt` on the release page) and the group's slice of the per-artifact manifest. They are privacy-scanned with the
rest of the tag before the push. The release page's own evidence files are read for the release-state check and are not pushed.

1. Qualify the arm64 installers. Dispatch `desktop-candidate-acceptance.yml` with `windows_arm64_source_run_id` (the arm64
   prebuild or signing run) and `windows_arm64_source_artifact`. Its `arm64-retention` job fails unless every gate that runs on
   windows-x64 ran and passed on both arm64 variants. The seven-variant `retention` job and `required_gates.json` do not change.
2. Before signing the release manifest, put the arm64 signing run's `signed-containers-final` under
   `<evidence>/signed/windows-arm64-container`. `verify_signed.py release-manifest` then names the arm64 installers under
   `ghcr_artifacts.windows-arm64`, outside `platforms`.
3. Give the per-artifact manifest `packaging/release/manifests/<tag>.json` a `windows-arm64` group. Its channel is `ghcr` and
   its build is the arm64 signing run. Each installer needs the same qualification records as any installer, the real-build
   audit included. The other groups keep their channel: GHCR is only a mirror of them.
4. Publish the GitHub Release as usual (`release-publish`, above). The GHCR mirror reads the published release, so for a
   `github-release` publication the owner must have published the draft first. Then dispatch `oci-desktop-release.yml` from `release/0.6.0` with
   `release_tag`, `arm64_signing_run_id` and the confirmation `PUBLISH OCI <release_tag> desktop <arm64_signing_run_id>`.
   It runs in the `release` environment and verifies every tag before it pushes any:
   - the freeze, the distribution and UI gates, and the arm64 group's manifest and run;
   - the owner's signature;
   - every file of the release;
   - the source gate and release state of every installer;
   - the privacy scan;
   - that no existing tag differs.
   It then pushes the absent tags with a pinned `oras` and reads every tag back anonymously.

**Platform and version, before the push and on the read-back.** Each platform tag names its platform, os and architecture in its
manifest annotations (`io.redevops.desktop.platform`, `.os`, `.architecture`; OCI names `darwin`, `windows`, `linux`, `amd64`,
`arm64`). Each installer layer carries its own os, architecture and the evidence they were read from. They are read from the
installer's own bytes (`scripts/release/installer_arch.py`), never from its name:

| Format | What is read |
|---|---|
| MSI | the Summary Information Template (`x64;...`, `Arm64;...`) and the PE machine of the launcher and the sidecar inside it |
| NSIS setup.exe | the PE machine of the launcher and the sidecar inside it (the NSIS stub itself is x86 for every target) |
| deb | the control file's `Architecture` and the ELF machine of the launcher and the sidecar |
| AppImage | the ELF machine of the AppImage runtime and of the launcher and the sidecar in its squashfs |
| DMG | the Mach-O CPU type of the app's launcher and sidecar |

A tag whose installer is of another platform refuses the publication. `oci_desktop_artifact.py versions` refuses unless one
version holds everywhere: the tag prefix, `product.version` of the release's group manifest, every installer file name, and the
`app_version` that `deploy/compat/releases.json` pairs with the release tag. That entry's `manifest_sha256` must also be the
signed `release-manifest.json`, and its `build_commit` that file's `release_commit`. After the push, the read-back checks
the digest, the layout, the manifest and layer annotations, the architectures read again from the public bytes, and the
versions again.

The package must grant this repository's Actions write access.

After publishing, run the check of the published release and wait for it:

```bash
gh workflow run published-artifacts-acceptance.yml --ref main -f release_tag=r0prime-vX.Y.Z
```

**The integrated journey is a required gate.** A desktop candidate is not qualified until the integrated journey has passed on the
frozen candidate. The Store build is not submitted until the journey has passed on the assembled app that is uploaded. That is the
`.app` from `build-mas.sh --assemble-only` whose tree digest is in its `APP-DIGEST.txt`, the digest `owner-sign-upload-mas.sh` checks
before it signs and uploads. The journey runs a sandboxed copy of that app under a scratch bundle id. Every file of the copy is
compared with the assembled app, and the copy may differ only in these ways:

- the main executable is the sandbox check host that run compiled, so the launcher window itself is not driven on the Store build;
- `Info.plist` has the scratch bundle id, and no other key differs;
- the MCP helper is the given helper with only its embedded bundle id set to the scratch id;
- the code signatures are ad hoc: `CodeResources` only in the signature folders codesign writes. Every other Mach-O file is the
  same once its signature is taken out, with nothing after it.

The Mach-O comparisons are made with the code signature taken out. Every file keeps its mode, and no file may be setuid or setgid.

The journey goes from the installer to cross-app work:

- installed from the installer;
- the community suite started by the public bootstrap, with one synthetic tenant;
- a real model connected in the UI;
- the five apps and an MCP agent connected;
- the three one-person workflow templates run, approved and read back from the real applications, with a refused run and a repeated
  launch that change nothing;
- the fourth template, the month-end payment correction, which needs a second approver: not offered in the installed app (no card on
  its Workflows page) and no way to run it on the desktop (the server refuses its preview and its launch with its own team-only reason);
- a restart;
- the removal.

It runs on four platforms:

| Gate | Platform | Command |
|---|---|---|
| `integrated-journey-macos-dmg` | macOS, DMG | `journey.py --platform macos-dmg` |
| `integrated-journey-macos-store` | macOS, the Store build as assembled for upload | `journey.py --platform macos-store` |
| `integrated-journey-linux-deb` | Linux, deb | `run_linux_lima.sh --deb` |
| `integrated-journey-linux-snap` | Linux, strict snap | `run_linux_lima.sh --snap` |

The month-end payment correction needs a second approver, so it is offered on team deployments only. It has its own required gate,
run on a team deployment: the public Projects image with the public suite, and two distinct, verified people. The people come from the
deployment's credential-to-person mapping (`AGENTIC_OS_PEOPLE`), never from credential names.

| Gate | Deployment | Command |
|---|---|---|
| `integrated-journey-team-template4` | the public suite's Projects service, configured as a team runs it | `team_journey.py --out <new dir>` |

It checks that:

- the person who launched the correction cannot approve it, with that credential or with another one he holds. Each refusal must be
  the server's separation-of-duties refusal, never a failed sign-in or a wrong digest;
- a credential the mapping names for nobody cannot approve it (fail closed);
- the second person approves it, and the cancelled original and its amendment are read back from ERPNext;
- a refused run and a repeated launch change nothing.

`gate_retention.py --scope qualification` (and every later scope) requires each run's `journey.json`, with every step passed and
the verdict `PASS`, and its `tested.json`. A run is `PASS` only when it qualifies:

- the suite was started by that run through `deploy/apps/suite.sh up`;
- the model server answered as a language model;
- the checkout was its commit, and so was the harness's own checkout (no changed tracked file, no untracked file);
- for the team run, the Projects image was the one `deploy/apps/compose.yml` pins by digest.

Run each qualifying journey from a clean worktree of the candidate commit (`git worktree add --detach <dir> <sha>`, then run
from it). An untracked file or a harness from another checkout makes the run a development run. A run on a given suite or on the
builtin model is a development run too: verdict `REHEARSAL`, exit 4, which is not `gate_retention.py`'s
exit 3 ("qualified only with the listed exceptions"). `--keep-suite` fails the run's cleanup. Each run's `tested.json` names the
bytes it ran: the installer, or the Projects image for the team run. At presign and release, the snap run must name the candidate
`.snap`, given to `gate_retention.py` as `--journey-artifacts FILE`, a JSON file `{"linux-arm64 (snap)": "<sha256>"}`, the same way the deb run
must name the frozen deb. Every hand-run gate of one platform
must have started the same sidecar. Each run goes in the manual evidence folder named after its gate. The Windows run on the signing
VM follows the runbook in [`packaging/acceptance/integrated_journey/README.md`](../packaging/acceptance/integrated_journey/README.md);
it does not block a release. The `integrated-journey` workflow runs the Linux journey nightly in CI. That run is a progress signal;
the hand-run evidence is what qualifies a candidate. The workflow takes its commit from the packaging run: the nightly uses the newest
successful `native-packaging` run dispatched on `main` (none: it fails and says so), and a candidate run names its packaging run and
commit (`gh workflow run integrated-journey.yml --ref <branch> -f packaging_run_id=<id> -f candidate_sha=<commit>`; `--ref` selects
the workflow definition, so use a branch that has these inputs). It checks out that commit, builds the suite images from it and
installs that run's amd64 deb, whose version must equal the checkout's; it never substitutes another run. `native-packaging` runs
only when dispatched or on a `v*` tag, so the nightly retests the same `main` commit until someone dispatches `native-packaging` on
`main` again (and fails, saying so, if no such run exists).

**Sidekick model qualification.** The CI journey's model (Qwen2.5-0.5B on llama.cpp, 8,192 tokens) shows that Sidekick reaches a
small-context model and fits its prompt; it is not evidence of answer quality. Before a release that changes Sidekick, run
`python -m qualification.sidekick.qualify_models` against at least one hosted provider and one local model (for example the
team's vLLM server and an oMLX endpoint) and keep its JSON with the release evidence. Hosted providers run only in the
`sidekick-model-qualification` workflow, in the protected `model-qualification` environment that holds `XAI_API_KEY` and
`KIMI_API_KEY` (each run needs the owner's approval there; the keys are never copied to a workstation). A provider whose key is
missing is reported as not run, never as passed.

**Version identities.** The desktop app's version and its release tag are different numbers: app 0.1.4 is published under
the tag `r0prime-v0.1.5` (app 0.1.1 under `v0.6.1`). Neither can be derived from the other. `deploy/compat/releases.json` is
the machine-readable pairing: for each desktop release its app version, release tag, build commit, signed-manifest hash,
kernel line and Projects UI; for each bundle its kernel, Projects image, UI, redevops-qa and Edge Sentinel versions. Add the
new entry (and mark the previous one `superseded`) in the same PR that bumps a pin: `tests/test_release_compat.py` fails
when the file and `deploy/combined/.env.bundle.example` disagree, and the published-release check fails a tag that has no
entry or whose manifest differs.

Its `supply chain` job (`packaging/acceptance/release_assets_check.py`) fails when the signed manifest, a listed installer
or an SBOM is missing or differs. Do not point the download page at a release until this run is green.

## Known stale state (to be fixed by the next release)

- The GitHub "Latest release" is `v0.3.7`; tags `v0.3.8` through `v0.3.27` have no Release object.
  Creating the next release with `--latest` fixes the badge. Backfilling the intermediate tags is optional
  (write a notes file by hand, scan it as above, then `gh release create vA.B.C --verify-tag --notes-file NOTES.md --latest=false`;
  not `--generate-notes`, which names the pull-request authors).
- `pyproject.toml` is at `0.2.4`. Releasing the next version per the checklist above brings it in line.
