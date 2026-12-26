# Snap Store packaging of Agentic Apps R0-prime (`railsapps`)

Purpose: say exactly what the Snap Store package is, what the store restricts, which parts of the app need which interface, and
which steps only the owner can take with the real Snap Store account. Passing a snap build or the store review tools is not a
release and not a statement that anything is cleared.

## Store status and grade

* Name: `railsapps`, registered by the owner (section 7).
* Published (2026-12-16): version `0.1.11` (desktop release `r0prime-v0.1.12`) on **stable, candidate, beta and edge**, `amd64`
  revision 9 and `arm64` revision 10 on every channel (edge was closed on 2026-12-25 and now follows beta). The revisions were uploaded to edge by `.github/workflows/snap-railsapps.yml`
  (from the build run that produced the tested snaps, no rebuild) and promoted with `snapcraft release railsapps <rev>
  beta,candidate,stable` when the desktop release became the current one. Before promotion the Store revisions were installed from
  edge on GitHub-hosted ubuntu-24.04 and ubuntu-24.04-arm (the launcher window paints; only the known AppArmor denials for
  `/proc/zoneinfo`, DMI, ACPI and the cgroup memory file) and refreshed over the Store's 0.1.10 in an arm64 VM (the Apps screen lists
  the apps; `$SNAP_USER_COMMON/apps/.env` kept byte for byte, mode 0600). Earlier: `0.1.10` (revisions 7/8, 2026-12-10), `0.1.7` on
  edge only (revisions 5/6, 2026-11-30, `grade: devel`).
* Grade: `snap/snapcraft.yaml` has `grade: stable` (owner decision 2026-12-06, "Switch to stable"), pinned by
  `tests/test_snap_packaging.py`. The grade only decides which channels the Store accepts a revision on; the Store refuses a
  `devel` revision on candidate and stable. The first revision built after this change is the first one that can be promoted.
* Promotion (owner decision 2026-12-25: the progression is candidate -> stable; edge is closed): the workflow uploads to
  candidate and nothing else. Moving a candidate revision to stable is the owner's own
  `snapcraft release railsapps <revision> stable`, once per architecture (each architecture has its own revision), after the
  real-build audit of exactly that revision, and after `python3 -I packaging/release_state.py check --channel snap-stable` passes on
  it. Stable follows the desktop GA promotion, with the owner's go. That check is unchanged and takes only a `release` build.
  Owner decision S1 (2026-12-26): candidate takes a `release-candidate` or a `release` snap, so candidate may carry a
  Release-labelled revision awaiting its real-build audit; only that exact revision is promoted to stable, never a rebuild. The
  workflow's `release_state` input (default `release-candidate`) chooses which one is built; a `release` is built only from a
  `release/*` branch (`release_state.py check-build`) and must pass `check --channel snap-stable` in the build job as well as
  `check --channel snap-candidate` there and before the upload. A `release-candidate` revision on candidate never passes the stable
  check, so it is never promoted (packaging/signing/SIGNING-PROCEDURE-R0PRIME.md, "The release state the build says it is").
  Desktop 0.1.12 ships this way: a full Release, on the GitHub release and on candidate, then the same audited revision to stable.
  Revisions 1-12 were
  uploaded to edge under the earlier edge-first progression, before the source gate; the 0.1.12 edge test revisions 11 and 12
  were withdrawn when edge was closed and must not be released to any channel. Every existing gate stays: the confirmation phrase, the branch check, the `release` environment, the privacy gate,
  the release-state check, the source gate and the sha256 checks.
* Where the change takes effect: `snap-railsapps` is dispatched from `release/0.6.0`, so it runs that branch's copy of the
  workflow and of `scripts/release/source_gate.py`. Candidate uploads and the source gate below apply from the first dispatch
  after `release/0.6.0` is fast-forwarded to a `main` commit that has them (the release owner does that). **Until then, do not
  dispatch `snap-railsapps` with a publish (`build_only` false):** the older copy on that branch uploads to edge, which would
  reopen the closed channel, and has no source gate.
* Re-publishing without a rebuild (2026-12-09): the workflow's optional `from_run` input names an earlier `snap-railsapps` run on
  `release/0.6.0` whose two build jobs passed. The publish job then takes that run's snaps instead of building new ones, and
  the privacy gate scans them here before upload. A rebuild changes the notices file (it names the SBOM sha256, which follows
  the build commit and the sidecar bytes), so the exact PX-5 notices pins match only the snaps they were taken from.

## Source availability before every upload

Owner decision 2026-12-25: no snap is put in front of the public, on **every channel** (edge, beta and candidate as much as stable,
and any branch such as `candidate/x`), before its exact-version sources are published. A missing source refuses the upload; nothing
is distributed first and backfilled later.

* One upload path. The `publish` job of `.github/workflows/snap-railsapps.yml` is the only way a `railsapps` revision reaches the
  Store, for a fresh build and for `from_run` (re-publishing the snaps of an earlier build run) alike: both put the snaps in the
  same directory before the first gate. The workflow has no channel input; the upload is to the literal `candidate`, so no input
  can choose an experimental channel that skips a gate. `snap-railsapps-metadata.yml` pushes listing text only
  (`snapcraft upload-metadata`), never a revision.
* What the source gate checks (`scripts/release/source_gate.py snap-sources-published`), on the snaps about to be uploaded:
  1. the GitHub Release named by `release_tag` is a published release (not a draft) of this repository, and this repository is
     public;
  2. that release carries, as assets with these sha256, the operating-system inventory of each snap's exact bytes, the source
     index and every exact-version source file the index lists (put there first by `release-publish`, group `snap`);
  3. each inventory matches its snap file for file, and each snap's Licenses folder has a complete `SOURCE-OFFER.md` naming the
     build commit, `THIRD_PARTY_NOTICES.txt` and an empty `NOTICES_MISSING.json`;
  4. every first-party address each snap's `SOURCE-OFFER.md` gives (`git clone <url> && git checkout <commit>`: agentic-os at the
     build commit, the pinned first-party repositories, the Projects UI source) works as written for anyone: at upload time an
     anonymous clone of `<url>` (every branch and tag, no credentials) holds `<commit>`. A commit only in a fork, on a deleted
     branch, or in a private repository fails; so does a `git clone` line spelled any other way.
  5. every third-party component each snap's `SOURCE-OFFER.md` names has its source at the exact version, at the address the
     offer gives or the registry's own address for that version (`scripts/release/third_party_sources.py`): PyPI lists the
     offered sdist with the offered sha256 and serves it; the crates.io index lists the crate version with the offered checksum
     and static.crates.io serves the `.crate`; the npm registry names the offered tarball and integrity; Launchpad publishes the
     exact Ubuntu source version and serves its files; any other https address is served, and downloaded and hashed when the
     offer gives a sha256 or integrity value (one is required there). A component named without a source (section 4 of the
     offer, including any statement there that is not one of the inventory statements the snap and AppImage gates check), a
     row whose address is of another project or version, a digest that differs or cannot be read, or an address that is not
     served refuses; nothing is substituted. The requests are anonymous, retried with backoff, time-limited (20 minutes for
     the whole check), 8 at once by default and never more than 16; the JSON report (each component, address, HTTP status, the
     registry's digest next to the offered one) is kept as the run's `third-party-sources-report` artifact, refusal or not.
  6. owner ruling 2026-12-26 (host exact copies): every copyleft or source-obligation component the offer lists (MPL, LGPL, GPL,
     EPL, CPL, MS-RL and the like: the checker and the generator share one expression) also has its exact source hosted on the
     GitHub Release. The offer names that copy in section 2, "Exact source copies hosted with this version": the file and its
     sha256. For an npm tarball it gives the integrity. For an Ubuntu source package it names every file the archive publishes
     for that version. The gate refuses if the offer names no copy, if the digests are not those of the verified upstream file,
     or if the release has no asset with that sha256. The report lists each copy under `hosted_copies`, and `upstream_only`
     must be empty.
  Only when every check passes does it write the sha256 list of the snaps it passed; the upload step uploads exactly the files in
  that list, after checking they are the bytes the privacy gate scanned and that no other `.snap` is in the directory.
* What it does not check: the parts the SBOM itself says it cannot enumerate (the `L-...` limits in section 4 of the offer,
  for example the libraries CPython's extension modules or the DuckDB extension link statically) have no row and so no source
  to check; the report lists them under `not_enumerated`. The exact Ubuntu sources of the staged packages are the ones
  mirrored onto the GitHub Release.
* How the hosted copies are made. The generator (`packaging/sbom/generate_source_offer.py`) writes the table when it writes the offer.
  A crate is named `N-V.crate`, with the checksum from Cargo.lock. A PyPI sdist or a pinned file is named by its upstream file name;
  a GitHub tag archive is named `repo-tag.ext`. An Ubuntu source package is named by every file Launchpad publishes for that exact
  version. On Linux this needs Launchpad: when it cannot be read, the offer is left unfinished and the build fails.
  `scripts/release/third_party_copies.py stage` then downloads each named file anonymously from upstream. It keeps the file only if
  its digest is the one the offer gives, and adds it to the group's source index:
  * snap (`snap-railsapps` job `snap-sources`) and AppImage (`native-packaging` job `appimage-sources`): merged into the one Ubuntu
    source index, as origin `registry` packages next to the Ubuntu ones;
  * deb, dmg and Windows (`native-packaging` job `third-party-copies`): `<group>-third-party-sources-index.json`, all in the
    `third-party-sources` artifact.
  `ubuntu_sources.py verify --online` checks each copy against the registry's own record: crates.io's index checksum, PyPI's sha256,
  the npm integrity, or the sha256 that `installer-components.json` pins. Only checked upstream bytes skip the release privacy scan.
  In the manifest, a group lists its index with role `source-index` and each copy with role `source`. The windows group may take
  the `third-party-sources` artifact, and nothing else, from `native-packaging.yml` (`release_manifest.COPIES_WORKFLOWS`).
* Microsoft runtime rows (owner ruling 2026-12-26): the Visual C++ runtime DLLs, `ucrtbase.dll`, the UCRT API-set forwarders and
  the WebView2 runtime are proprietary redistributables. They are distributed under Microsoft's redistribution terms (the
  notices merged in #1263) and carry no source obligation. The offer states this, and the check accepts such a row (reason
  `vendor-binary-only`, result `proprietary-redistributable`) only when it names an exact version and every installer that ships
  it has its notice in `THIRD_PARTY_NOTICES.txt`; otherwise the row still refuses. The WebView2 row names no version (tauri-bundler
  downloads its installer at bundle time), so it still refuses (next release).
* Which licence applies (`THIRD_PARTY_NOTICES.txt`, "Licence that applies here"):
  * r-efi: MIT, one of its three offered licences;
  * self_cell: Apache-2.0, not the GPL-2.0-only alternative;
  * the GCC runtime libraries: GPL-3.0-or-later with the GCC Runtime Library Exception 3.1;
  * the PyInstaller bootloader and runtime modules: GPL-2.0-or-later with the Bootloader Exception.
* The other installers: `release_manifest.py validate --files` and `source-check` can run the same check (`--third-party-check`,
  `--third-party-report`; the hosted copies are checked against the groups' staged source files and the Microsoft rows against the
  installers' notices), but `release-publish` and the hand-staging paths do not require it in this release. Owner ruling
  2026-12-26: it is required from the next release, by setting `THIRD_PARTY_CHECK_REQUIRED = True` in
  `scripts/release/release_manifest.py` (the one switch). Run against the 0.1.12 installers
  built from main (2026-12-26), it refused every installer for `scheduler` (fixed, below) and for the OpenSSL C library's crates.io
  address (fixed in #1282), and the Windows installers also for: the Microsoft runtime DLLs and the WebView2 runtime (reason
  `vendor-binary-only`; ruled on 2026-12-26, above), SQLite and libffi (shipped without a version the SBOM can read, reason
  `version-unknown`), and the NSIS, nsis_tauri_utils, WiX and CPython rows (fixed, below). The Mac App Store upload
  (`packaging/macos/owner-sign-upload-mas.sh`) has no source check at all.
* Why a component has no source: section 4 rows are reported with a stable `reason` (`vendor-binary-only`, `version-unknown`,
  `no-source`) and summed up in the report's `no_source_by_reason`. An owner ruling about one class is applied by its reason code
  (`vendor-binary-only`: above); every other reason refuses. `vendor-binary-only` is given only to the Microsoft runtime DLLs, the API-set forwarders and
  the WebView2 bullet, written as the generator writes them.
* npm versions come from the UI's lock: the SBOM reads which npm packages the minified Projects UI bundle carries from their banners,
  and takes each one's exact version, registry tarball and integrity from the `package-lock.json` of the pinned UI source commit,
  vendored byte for byte (`packaging/ui-bundle-source.json` `package_lock_path`; replace it on every re-pin, a test checks its sha256
  and git blob). It does so only when the shipped UI files are the recorded ones; a banner that disagrees with the lock, a package
  the lock does not hold, or one it holds at two versions fails the SBOM step. scheduler is offered as 0.23.2 this way.
* The installer tools' parts (section 3: NSIS, nsis_tauri_utils, WiX) are offered with one https address and the sha256 of the file
  served there (`packaging/source-offer/installer-components.json`). A GitHub tag archive must carry the version in its tag, or be
  listed in `TAG_VERSIONS` of `third_party_sources.py` with the version upstream's release of that tag gives (WiX `wix3141rtm` is
  3.14.1).
* Manual uploads are not allowed. No `snapcraft upload` (or `push`) by hand, from another workflow, from a script, or to another
  channel: those would skip the gates. `tests/test_snap_upload_paths_gated.py` fails if another Store write appears in this
  repository. The owner's own `snapcraft release` is allowed only for a revision that a gated run of this workflow uploaded
  (the upload log of that run names the revision); releasing any other revision (revisions 1-12 predate the gate) to any channel is not allowed.
* Order of a release: build only (`build_only: true`), qualify the snap group, `release-publish` with group `snap` (the inventories,
  the index and the sources go on the GitHub Release), then `snap-railsapps` with `from_run` and `release_tag` (the gate passes,
  the same bytes go to candidate). The header of `snap-railsapps.yml` gives the details.

Status of the evidence: section 6 was built and run in a disposable Ubuntu 24.04 LTS **aarch64** VM (Lima, Apple Virtualization).
Both architectures are now built by `.github/workflows/snap-railsapps.yml`, and the `amd64` revision was run on real hardware
(section 6, update of 2026-11-19).

## 1. What the snap contains

`snap/snapcraft.yaml` (core24, `confinement: strict`, `grade: stable`):

* one part, `app`, that runs the same pinned pipeline as the `.deb` (`packaging/build-wheelhouse.sh`, `build-sidecar.sh`,
  `build-notices.sh`, `build-sidecar.sh` again with the Licenses folder, `stage-sidecar.sh`, `build-launcher.sh` with
  `LAUNCHER_BUNDLES=deb`) from `snap/local/build-payload.sh`, under an `env -i` allowlist, then unpacks that `.deb` with `dpkg-deb -x`.
  The snap therefore carries the same launcher binary, the same frozen sidecar and the same `Licenses/` folder as the `.deb`
  of the same build; there is no second recipe to keep in step. Toolchain versions come from `packaging/toolchain.env`
  (uv 0.12.16, Rust 1.98.1, tauri-cli 2.11.4, CPython 3.12.10) and are installed into the part's build directory, not the host.
* `bin/agentic-apps-snap` (from `snap/local/agentic-apps-snap`): sets `AGENTIC_OS_HOME` and `REDEVOPS_SECRET_DIR` to directories
  under `$SNAP_USER_COMMON` and runs the launcher. No permission is requested by it.
* `snap/gui/` desktop file and icon (the icon is the existing neutral temporary artwork).
* stage packages: `libwebkit2gtk-4.1-0`, `libayatana-appindicator3-1`; GTK comes from the `gnome` extension (`xdg-utils` is no longer staged: its `xdg-open` shadowed the base's snap-aware one, SNAP-B1)
  (content snap `gnome-46-2404`).

## 2. Confinement and interfaces

| Interface | Why | Store handling |
|---|---|---|
| `network` | the control plane calls hosted-model and connector APIs the user configures; the launcher's legacy-listener probe uses loopback | auto-connect, no review |
| `network-bind` | the sidecar listens on `127.0.0.1` (the loopback-only local UI and API) | auto-connect, no review |
| `desktop`, `desktop-legacy`, `gsettings`, `opengl`, `wayland`, `x11` | added by the `gnome` extension for the GTK/WebKit launcher window; `desktop` is also how the launcher reaches the XDG Desktop Portals (FileChooser, Documents) for the folders the user chooses | auto-connect, no review |
| `removable-media` | USB drives and other external storage (`/media`, `/run/media`, `/mnt`) for documents the user registers (owner decision 2026-12-23, release finding SNAP-B2; section 2.1) | **not** auto-connected (snapd's default for this interface; no auto-connection is requested from the Store). The user runs `snap connect railsapps:removable-media` or turns it on in their desktop's app permissions |

Deliberately **not** requested: `home`, `system-files`, `ssh-keys`, `password-manager-service`, `process-control`, classic
confinement (`docker` is O-SNAP-2, below). `snap connections` in the test VM is reproduced in section 6.

### 2.1 The user's documents (owner decision 2026-12-23, release finding SNAP-B2)

Strict confinement stays. Before this decision the snap could read no folder of the user's home or removable media, yet a typed
folder was registered as healthy with 0 files, and while it was registered every document answer failed ("your documents or your
access changed twice"). Now:

| Resource | Mechanism |
|---|---|
| Folders the user chooses | the launcher's Folders view, "Choose folder…": the desktop's file chooser through the XDG Desktop Portal (`org.freedesktop.portal.FileChooser`, `directory: true`). The document portal exports each folder to the snap at `/run/user/<uid>/doc/<id>/<name>`; the launcher learns where it is on disk (`Documents.GetHostPaths`) and tells the sidecar both places on the tether pipe (`deploy/launcher/src-tauri/src/portal_folders.rs`, `agentic_os/desktop_folder_grants.py`). The person types the folder as they know it |
| Keeping that access | the document portal's own permission store keeps it across restarts and reboots until the user removes it (their desktop's settings, or `flatpak permission-remove documents <id> snap.railsapps`). This is why `home` is not requested |
| USB drives, external storage | the optional `removable-media` plug, or a folder on the drive chosen through the portal |
| The app's own storage | unchanged (`$SNAP_USER_COMMON`, section 4) |
| System files, other users' data | denied (no interface) |

Every build, the snap included, verifies a folder as the sidecar's own process before it reports anything (`agentic_os/folder_access.py`): it
lists the folder and reads a file in it. A folder it cannot read is refused (`not_readable`) with the reason and the remedy the build allows
(choose it in the Folders view; the exact `snap connect` command for a drive; the operating system's permissions elsewhere). Access that
is lost later (the portal permission removed, `snap disconnect`) is found at the next read: the folder is listed as an error with that
explanation, it is not searched, and it does not hold up answers from the folders that are still readable
(`docs/DESKTOP_SOURCE_REGISTRATION.md`, "Verifying access").

Store review: `removable-media` is a reserved-for-manual-connection interface; declaring it needs no Store grant, but an
auto-connection request would need one and is deliberately not made. The portal path adds no interface beyond the `gnome`
extension's `desktop`.

### What breaks under strict confinement, and the options (owner decisions)

The launcher has three optional buttons (Enable / Disable / Remove local containers) that run `docker compose` of the HOST
(`deploy/launcher/src-tauri/src/main.rs`: `advanced_docker_up/down/purge`). They run only on a user click and are not needed for the
native default. Inside a strict snap there is no `docker` binary and no docker socket, so they fail closed with
"failed to launch" (no silent fallback, nothing requests Docker access).

* **O-SNAP-1 (recommended default for a first store listing): strict, no docker interface.** The advanced container tier is not
  available from the snap; the native control plane works. Nothing to approve.
* **O-SNAP-2: strict plus the `docker` interface.** The snapd `docker` plug gives access to the host's Docker daemon socket, which is
  root-equivalent on the host. It is not auto-connected and requires a store super-privileged / manual-review grant with a
  justification; the user would also have to run `snap connect agentic-apps-r0-prime:docker`. The snap would still need a docker
  CLI inside it (it has none) and `docker compose` project files outside the snap. Do not apply without the owner's decision on
  whether the advanced tier justifies a root-equivalent interface.
* **O-SNAP-3: classic confinement.** Needs a store manual review and a written justification (the store accepts classic only for
  categories such as IDEs/compilers or tools that need arbitrary host access; a governed AI control plane is not one of the usual
  categories). A classic snap has the user's full privileges and no sandbox. It would also change what "the package touches" on
  Linux for the whole product. Not recommended; not applied.
* **O-SNAP-4: do not offer the advanced tier in the snap at all.** The three buttons can be hidden when running under snap
  (`SNAP` set). That is a launcher UI change on the frozen line and is not made here.

* **O-SNAP-5: the WebView problem (section 6, SNAP-D1).** If the investigation shows that WebKitGTK's process sandbox (bubblewrap,
  unavailable inside a strict snap) is the cause, the usual snap workaround is to turn that sandbox off for the launcher window
  (`WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS=1` in the wrapper) and rely on snap confinement instead. That weakens a control of the
  launcher (the window loads only the static launcher page under a `default-src 'none'` CSP, and the sidecar origin is never loaded
  into it), so it is an owner decision and is **not applied**; `tests/test_snap_packaging.py` fails if it is added silently. The
  alternative is a `browser-support` plug with `allow-sandbox`, which is a wider, store-approved interface and also not applied.

### Other store-relevant behaviours of this app

* Opening the UI (SNAP-B1, `docs/LOCAL_API_SECURITY.md` 4.3 and 4.3.1): the launcher hands the loopback URL, which carries only a
  non-secret sign-in transaction id, to
  `/usr/bin/snapctl user-open`; snapd's user session agent opens it with the host's default browser. Until 0.1.12 it handed
  `xdg-open` the path of a redirect page under `$SNAP_USER_COMMON/.cache`, which the Firefox snap may not read ("Access to the file
  was denied"), and without a desktop portal the staged `xdg-open` aborted. The window now says "opened in your browser" only when
  the opener reported success; otherwise it shows the app's plain address. The strict snap cannot read `/proc/net/tcp` (AppArmor,
  measured), so the sidecar cannot confirm that the browser's connection is the user's own: every sign-in from the snap waits for
  the person to type the code the page shows into the launcher window. `network-observe` would remove that step; it is not plugged.
* The sidecar is a PyInstaller one-file executable: on every start it unpacks about 80 MB into `TMPDIR` (inside a snap, the
  snap-private `/tmp`) and removes it on a clean exit. A force-kill of the bootloader leaks that directory until the private `/tmp`
  is cleared (same as on the `.deb`). The unpacked libraries are executed from `/tmp`, which strict confinement allows.
* Loopback: the control plane binds `127.0.0.1` only. The `network-bind` plug does not widen that.
* The app's own containment backend (`agentic_os/mission/membrane.py`, rlimits in a child process) is unrelated to snap
  confinement and runs inside it; section 6 records whether anything is denied by AppArmor/seccomp.

## 3. Updates: snapd refresh versus the app's own upgrade expectations

* The app has **no self-updater** (no updater plugin; the launcher capability file grants only the app's own commands). Updating is
  done by the package manager: for the snap, snapd refreshes automatically (several times a day, per channel). The store does not let
  a snap opt out of automatic refresh; the user can only hold or schedule refreshes.
* A refresh swaps the whole squashfs revision. The sidecar from the previous revision keeps running until its launcher exits;
  with snapd refresh-app-awareness the refresh of a snap with running apps is deferred and the user is notified. Nothing in the app
  needs to cooperate; the launcher tether (the sidecar exits when the launcher closes) already stops both together.
* Data survives a refresh only if it is in a writable area that snapd carries over (section 4). The wrapper puts the app's
  home-relative stores under `$SNAP_USER_COMMON` for that reason.
* Rollback (`snap revert`) restores `$SNAP_USER_DATA` of the older revision but **not** `$SNAP_USER_COMMON`; a data-format change
  between revisions would therefore need a migration plan before the first public revision. Not designed here.
* The `.deb` upgrade is tested separately in the Linux report (0.1.1 to 0.1.2 over a running app: data preserved, running processes
  keep the replaced binaries until restarted).

## 4. Writable areas

| Location | Owner | Use here |
|---|---|---|
| `$SNAP` | read-only squashfs | launcher, sidecar, `Licenses/` |
| `$SNAP_USER_DATA` (= `$HOME` inside the snap) | per user, per revision, copied by snapd on refresh | launcher WebView storage, cache, the private redirect page |
| `$SNAP_USER_COMMON` | per user, shared by all revisions | `agentic-os/` and `secrets/` (set by the wrapper) |
| `$SNAP_DATA` / `$SNAP_COMMON` | system-wide | unused |
| `/tmp` | private to the snap | sidecar extraction directory |

The snap cannot read or write the user's real home directory (except the folders the user chose through the desktop's file chooser,
section 2.1), removable media (until the user connects `removable-media`), `/var/run/docker.sock`, other users' data, or run `sudo`.

## 5. Architectures and build

* `platforms: amd64, arm64`. Only arm64 was built (native, destructive mode, in the Lima VM). The amd64 build must be made on an
  amd64 builder (Launchpad snap builds, or an `ubuntu-24.04` runner); it will need `packaging/locks/*-linux.lock` for x86_64 (the
  hash lists cover both architectures' wheels; they resolved for aarch64 here) and the x86_64 `cargo-targets/compiled-crates-linux.txt`
  that `build-notices.sh` already assumes (`x86_64-unknown-linux-gnu`).
* The build needs network access for PyPI, GitHub (git pins, uv, tauri-cli's crates, python-build-standalone) and crates.io. Launchpad
  snap builds allow network access by default; a restricted-network builder would need a mirror of those inputs.
* Cross-architecture: the sidecar and launcher are architecture-specific. There is no universal snap.

## 6. Results in the Lima VM (Ubuntu 24.04.5, aarch64)

Build: `sudo snapcraft pack --destructive-mode` (snapcraft 9.2.1, snapd 2.77.1) in a clean clone of branch `rel/linux`, about 14
minutes with a warm network. Result `agentic-apps-r0-prime_0.1.1_arm64.snap`, 117,575,680 bytes, sha256
`a964f72703a902bf2ca8f66fe2fc4c919e58d767c253fd029579b2c89f9abb4f`, version 0.1.1, grade devel, strict. Three attempts were needed;
each failure was a packaging defect fixed in a commit (pip 24.0 leaking in from snapcraft's own environment, git "dubious
ownership" under `--destructive-mode` as root; both in `snap/local/build-payload.sh`). snapcraft lint: only "unused library"
warnings for stage-package libraries.

Install: `snap install --dangerous` works; snapd pulled the content snaps `gnome-46-2404`, `gpu-2404` (mesa-2404) and
`gtk-common-themes` from the store as plug providers (network needed at install). `snap connections agentic-apps-r0-prime`:
`network`, `network-bind`, `desktop`, `desktop-legacy`, `gsettings`, `opengl`, `wayland`, `x11` and the five content plugs; nothing
else, nothing disconnected, nothing needing a manual connect.

Store review tools (`review-tools` 0.48, `review-tools.snap-review`): **pass**; JSON: 0 errors, 0 warnings, 40 info entries,
0 `manual_review` entries (sections `package.v2_squashfs`, `snap.v2_declaration`, `snap.v2_functional`, `snap.v2_lint`,
`snap.v2_security`). The output is `agentic-apps-r0-prime_0.1.1_arm64.snap: pass`. This is the local tool only; the store may apply
more checks at upload.

Control plane inside the strict snap (`snap run --shell`, the sidecar is the one in the snap): serves `127.0.0.1:8787`
only (`ss`), `GET /` 200, `/api/projects` 401 without a session, launch-code exchange works, `bootstrap` prints the same device
report as the `.deb`, SIGTERM of the bootloader leaves nothing running. Confinement is real: `touch /etc/x` denied, no
`/var/run/docker.sock`, the real home directory is not visible, `docker` is not present. The wrapper's data directories were created
under `$SNAP_USER_COMMON` with mode 700. AppArmor/seccomp denials seen while running: `/proc/zoneinfo`, cgroup memory files, DMI
chassis files, the accessibility bus (`org.a11y.Bus`), `sched_setaffinity` and `setpriority` (EPERM): all benign for this app.

Offline (nftables drops every non-loopback packet of one group, the snap runs with that group): loopback `GET /` 200, an external
request fails, the rule counted the dropped packets. (A netns could not be used: `snap run` needs the user's systemd cgroup,
"cannot find tracking cgroup".)

**Blocking finding SNAP-D1: the launcher window is blank under strict confinement in this VM.** `snap run agentic-apps-r0-prime`
under Xvfb opens the 560x640 window after about 30 s, but the WebView never paints the launcher page (flat #fafafa) and "Start &
open" does nothing, so the snap cannot start the control plane from its own GUI. The same launcher from the `.deb` and the AppImage
renders and works in the same VM. Not implicated: AppArmor/seccomp (no denial for the WebKit processes), library versions
(the launcher and the helper processes load the same libwebkit2gtk 2.52 from the snap), compositing/DMA-BUF/GPU
(`WEBKIT_DISABLE_COMPOSITING_MODE`, `WEBKIT_DISABLE_DMABUF_RENDERER`, `WEBKIT_SKIA_ENABLE_CPU_RENDERING`, `LIBGL_ALWAYS_SOFTWARE`
changed nothing). Not tested, because it would weaken a control: disabling WebKit's process sandbox
(`WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS`); `bwrap` itself cannot run inside the snap ("Can't read /proc/sys/kernel/overflowuid").
Root cause is open. Possible next steps, none applied: run the snap on a real GPU desktop (Wayland and X11) to separate a VM-only
rendering problem from a confinement one; try WebKitGTK from the `gnome-46-2404` content snap only (drop the stage-packaged copy);
ask in the snapcraft forum whether WebKitGTK 2.5x needs an interface for the sandbox. The snap is **not shippable** until this is
resolved; the structure, the build, the interface set, the review tools and the control plane are fine.

**UPDATE 2026-11-19: does NOT reproduce on real amd64 hardware.** `railsapps` `0.1.1` (the published `amd64` revision, built by
`.github/workflows/snap-railsapps.yml`) was installed `--dangerous` on a real Ubuntu 24.04 LXC container on bare-metal Proxmox
(x86_64, unprivileged, `fuse`+`nesting` features; no Apple Virtualization layer, no nested VM) and run under Xvfb exactly as the
VM test above. The result is the opposite of SNAP-D1: `WebKitNetworkProcess` and `WebKitWebProcess` both start (the VM test's
suspicion that `bwrap` cannot spawn them at all does not hold here), no AppArmor/seccomp denial in `journalctl -k`, and a
screenshot of the Xvfb framebuffer shows the launcher page fully painted - title, both description lines, all three buttons.
Clicking "Start & open" (via `xdotool`) started the sidecar for real (`redevops-sidecar serve --exit-on-stdin-eof`, two
processes) and the launcher's own status line correctly reported `Running at http://127.0.0.1:<port> - opened in your browser`;
`curl` against that port from inside the container got `GET / -> 200` and `GET /api/projects -> 401` (unauthenticated correctly
refused), matching every other platform's smoke test. The `arm64` revision was not re-tested this way (no arm64 host was
available for this check; the CI build/review-tools/install-remove smoke test passed for both architectures, but neither
exercises the GUI). Reading the two results together, the most likely explanation is that SNAP-D1 was specific to the original
Lima VM's Apple Virtualization Framework rendering path for a nested aarch64 Linux guest, not a property of strict confinement,
WebKitGTK's sandbox, or the snap packaging itself - but this is not proven for `arm64`, only for `amd64` on real hardware. The
snap is not re-classified as shippable on this evidence alone: a real GUI test on `arm64` hardware (or at least a
non-Apple-Virtualization arm64 VM) is the next step before upgrading this finding further. (The grade moved to `stable` on
2026-12-06 by owner decision; that changes which channels accept a revision, not this finding.)

Uninstall (`snap remove`): processes gone, desktop file removed, `~/snap/agentic-apps-r0-prime` removed and an automatic snapshot of
its data saved (`snap saved`; `snap forget` deletes it, `snap remove --purge` skips it). Left on the system: the content snaps
(`gnome-46-2404`, `gnome-46-2404-sdk`, `gtk-common-themes`, `mesa-2404`: shared, hundreds of MB), `/var/lib/snapd/sequence/agentic-apps-r0-prime.json`,
and the snap-private `/tmp/snap-private-tmp/snap.agentic-apps-r0-prime` directory until reboot.

The amd64 snap, the Wayland session, a real GPU, `snap refresh` from a store channel, `snap revert`, and the store-side checks are
**not tested**.

## 7. What only the owner can do (real Snap Store account; nothing here was attempted)

1. Create or use the Ubuntu One account for the publisher and enable two-factor authentication.
2. Register the snap name (`snapcraft register <name>`). **UPDATE 2026-11-19: done** — the owner reserved `railsapps` under the
   `arybach` Snap Store account; `snap/snapcraft.yaml`'s `name:` and its one `apps:` key now read `railsapps` (the section 6 run
   below still used the earlier placeholder, `agentic-apps-r0-prime`, and is left as the historical record of that run).
3. Request publisher verification if wanted.
4. Create store credentials (`snapcraft login` / exported credentials) in a place only the owner controls; no agent receives them.
5. Decide O-SNAP-1 to O-SNAP-5 (section 2), including any store request for a non-default interface.
6. Fill the store listing: title, summary, description, contact, website, issues and source links, category, screenshots, privacy
   policy URL if any, and the **licence field**. The family licence ("source-available (family licence: AGPL-3.0-or-later with the
   Commons Clause)") has no SPDX identifier; `snapcraft.yaml` leaves `license:` unset on purpose, and the listing must not call the
   product open source. Decision D-LIC-1 in `packaging/distribution-gate.json` stays OPEN.
7. Resolve the distribution gate before any non-private build: every distribution-blocking decision in `packaging/distribution-gate.json`
   is OPEN (18 of the 21 decisions block distribution, all OPEN; D-LIC-13 includes the missing licence texts for libgcc_s, libstdc++ and the
   system WebKitGTK that the Linux build reports in `NOTICES_MISSING.md`) and `REDEVOPS_DISTRIBUTION_BUILD` builds are refused while any is OPEN.
8. Upload (`snapcraft upload`) and answer store review. **UPDATE: uploads run from `.github/workflows/snap-railsapps.yml` only
   (edge from 0.1.7 on 2026-11-30 to 0.1.12; candidate from 2026-12-25, progression candidate -> stable); `grade: stable` is set
   (2026-12-06). A manual upload is not allowed (section "Source availability before every upload").** Stable promotion is the
   owner's `snapcraft release` per architecture, after the real-build audit; stable only after the desktop GA promotion, with the owner's go. The store review tools run automatically on upload; manual review is triggered by privileged interfaces, classic
   confinement or a name claim.
9. Own the update cadence: every push to a tracked channel is delivered to users automatically.
10. Signing: the Snap Store signs the delivered snap itself. This does not replace the platform signing decisions for the other
    packages and does not make the `.deb`/AppImage trustworthy outside the store.

The output in section 6 is from the local review tools only; the Store's own upload checks apply to the edge revisions listed in
"Store status and grade".

## 8. The Apps screen: checkable business-apps install (O-SNAP-2, applied 2026-11-20)

The owner decided, for the Snap specifically (cloud/remote deployments use a different path and were explicitly out of
scope): add the `docker` plug and let the launcher's new "Apps" screen drive `docker compose` against
`deploy/apps/compose.yml`'s profiled services (six domain agents, one Compose profile each — see that file's own
"PROFILES" header comment). `snap/snapcraft.yaml`'s `plugs:` is now `[network, network-bind, docker]`.

**What changed, and why, confirmed by building and running the real snap in a bare-metal Ubuntu 24.04 LXC container
(not simulated):**

* `docker` grants socket access only (confirmed again: strict confinement cannot exec a host binary at all) — a Docker
  CLI and the `docker compose` plugin are bundled INTO the snap as exact-pinned `stage-packages`
  (`docker.io=24.0.7-0ubuntu4`, `docker-compose-v2=2.24.6+ds1-0ubuntu2`, chosen and verified by downloading the real
  `.deb`s from the noble archive and listing their contents — not guessed; superseded 2026-12-25, see the last update
  below: its `docker` command was too old for Ubuntu 24.04's current docker.io daemon). `dockerd` itself is dropped via `prime`
  (this snap never runs its own daemon; it only ever talks to the HOST's via the `docker` interface's socket).
* **Real bug found and fixed**: `docker compose ...` is not discovered as a subcommand inside the snap's confinement
  at all — reproduced exactly (`unknown shorthand flag: 'f' in -f`, because `compose` itself was never recognised).
  Fixed by invoking the bundled plugin binary directly (`$SNAP/usr/libexec/docker/cli-plugins/docker-compose`), which
  takes identical arguments; confirmed fixed in the same confined environment.
* **Real bug found and fixed**: `deploy/apps/compose.yml` has two required-with-no-default secrets
  (`TWENTY_APP_SECRET`, `POSTIZ_JWT_SECRET`); Compose refuses to interpolate the file at all without them (breaks
  even a plain `ps`, not just `up`) — reproduced exactly in the real launcher window. There is no terminal here for
  the usual `cp .env.example .env && edit` flow, so the launcher now generates both once into
  `$SNAP_USER_COMMON/apps/.env` (writable, kept across snap revisions), the same pattern
  `deploy/combined/bundle-bootstrap.sh` already uses for that bundle's own credentials.
* **Correction of an earlier claim in this same change**: bundling `docker` does **not** make the pre-existing
  "Advanced · local containers" buttons (`deploy/sidekick-devops`, a different, unrelated bundle) work under the
  snap. They hit the same subcommand-discovery problem (never fixed for them, only the new Apps commands were), and
  separately `deploy/sidekick-devops/` was never staged into the snap at all. `docker_available()` does return true
  now, so those buttons are visible per the existing UI gate — clicking them still fails, for both reasons. Not fixed
  here; said so plainly in `snapcraft.yaml`'s own comment rather than leaving the earlier, untested claim standing.
* **Verified end-to-end, up to the point a real Docker daemon is required**: installed the rebuilt snap for real,
  launched the actual GUI under Xvfb, clicked "Apps", watched it correctly generate the `.env`, correctly interpolate
  the compose file, correctly resolve the bundled compose plugin binary, and correctly reach Docker's own real error —
  `Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?` — because this
  test container has no Docker daemon at all (confirmed separately: no `docker` package installed at the system
  level, no `/var/run/docker.sock`) and the `docker` interface has no slot to connect to without one. This is the
  correct, expected failure for this test environment, not a defect; a full live "containers actually start" test
  needs a host with a real Docker daemon, which was not available for this round.
* The Store's own local `review-tools` (same tool as section 6) still reports 0 errors and 0 `manual_review` entries
  against the rebuilt snap — the privileged-interface review trigger is a server-side determination at real upload,
  not something the local tool simulates.

**Still true, unchanged by this work**: `docker` is a snapd "super-privileged" interface, not auto-connected — a real
user (including the owner) needs a Store manual-review grant before `snap connect railsapps:docker` can succeed. This
is an external dependency with its own timeline, the same shape as the Microsoft Partner Center account.

**Update 2026-12-11: the profile and the revenue agent's state.** Since 2026-12-03 the agent and console images refuse
to start with an empty `AGENTIC_OS_PROFILE` (exit 64: a profile is never assumed). `deploy/apps/compose.yml` passed it
through empty and `.env.example` had no line for it, so the first agent image published after that change (revenue,
2026-12-11) could not start from this screen's settings. The compose file now requires the value (`${AGENTIC_OS_PROFILE:?...}`,
so Compose refuses to render without it, like the two secrets above), `.env.example` carries an empty
`AGENTIC_OS_PROFILE=` line, and the launcher writes `AGENTIC_OS_PROFILE=development` into the generated `.env`. An
`.env` generated by an earlier launcher has no such line; the launcher adds it once on the next Apps call and never
changes a value the user set. `development` because `production` also needs an approval secret and durable stores
for every agent, which this screen does not provision. The revenue agent now keeps its suppression list, send ledger
and approvals on a named volume (`revenue_state`, at `/data/outreach-state`, with the approval replay store beside
them), so an image update no longer loses them. A refused image pull now says that the agent images are private and
need `docker login ghcr.io` with an account that has read access. Verified: unit tests for the `.env` handling, a
`docker compose config` render with and without the profile, and boot tests of a revenue image built from the same
source (empty profile exits 64; development serves `/health`; the state survives replacing the container). Not
verified: a real snap run with a Docker daemon, which section 8 above still lacks.

**Update 2026-12-11, later: first end-to-end run with a Docker daemon.** Ubuntu 24.04 (arm64 VM), the Docker snap,
`sudo snap connect railsapps:docker docker:docker-daemon` (accepted for the Store-installed revision too), the user in
the `docker` group. First the released 0.1.10 from the Store, then a snap built from the fix branch installed over it.

* **Blocker in the released 0.1.10, fixed:** the Apps screen could not even list apps. Compose requires seven generated
  values (three database passwords, the approval secret, the operator sign-in, the profile, two app secrets) and the
  launcher wrote two. It now writes all of them (one table, `APPS_REQUIRED_ENV`, checked against compose.yml by a test).
  Upgrading kept the two existing secrets, added the rest, and the file is now 0600.
* **Blocker, fixed:** the always-on Projects service mounts `./dashboards.yaml`, which was not staged into the snap, so
  `up` failed on the read-only snap after the revenue agent had started. Staged now; a test checks every relative mount.
* **Blocker, documented:** the snap's bundled Docker client keeps its own registry login under the snap's home, so a
  `docker login` outside the app is not used ("no basic auth credentials"). Signing in through the app works:
  `snap run --shell railsapps -c 'docker login ghcr.io'`; the login is carried to the next revision. The refused-pull
  message says so.
* **Host setup, documented:** the Docker snap's socket is root-only until the user is in a `docker` group.
* **Passed:** Apply started the revenue profile (Caddy, Projects healthy, console, revenue agent, Twenty and its
  database and Redis); the status was read back correctly, also after closing and reopening the app; unticking stopped
  only the revenue agent; ticking it again started it; its suppression list, approval and manual-send record (8 state
  files) were byte-identical across the stop and restart. Profile `development`, sending disabled, shadow mode on.
* **Not the real thing in this run:** the private images came from a throwaway registry with its own password, not
  from GHCR (using the owner's GitHub credential in the test VM was not authorised), and the console image was a
  placeholder (no arm64 console image was at hand). Pulling from GHCR goes through the same client-side login.

**Update 2026-12-25: the bundled Docker client and current Ubuntu daemons.** Ubuntu's docker.io daemon is now 29.1.3 in
noble-updates and jammy-updates (Launchpad, 2026-12-25), and it refuses clients below Docker API 1.44 (Docker 25.0). The snap bundled docker.io
24.0.7 (API 1.43) and docker-compose-v2 2.24.6 from the noble release pocket. Checked in an Ubuntu 24.04 arm64 VM, with
the published 0.1.12 snap and then a snap built from the fix with `snapcraft pack --destructive-mode`, both installed
with `--dangerous`, `snap connect railsapps:docker` to the system slot, and the user in the `docker` group:

* **Published 0.1.12 against docker.io 29.1.3:** the bundled `docker` command fails ("client version 1.43 is too old.
  Minimum supported API version is 1.44") for everything that talks to the daemon, including `docker login` from the
  snap's shell, the sign-in path for private images documented on 2026-12-11. `docker logout` only edits the local login
  file and worked.
  The Apps screen itself listed the apps and started Security & Compliance, because it runs the compose plugin binary,
  and compose 2.24.6 negotiated an accepted API version.
* **Fix:** `docker.io` and `docker-compose-v2` are staged unpinned, from noble-updates. They were docker.io
  29.1.3-0ubuntu3~24.04.2 and docker-compose-v2 2.40.3+ds1-0ubuntu1~24.04.1 in this build. An exact pin from an updates
  pocket stops building at Ubuntu's next update, because the pocket keeps only its newest version.
  `snap/local/record-staged-packages.sh` refuses a build below docker.io 25.0 and compose 2.40. It also writes every
  staged package, with its exact version and source package, to `usr/share/doc/railsapps/staged-packages.tsv` in the
  snap, and copies the Apache-2.0 text there. docker.io's `copyright` and `NOTICE` are no longer pruned.
  Since 2026-12-26 the record lists only what ships: the gnome extension's gpu-2404 cleanup (a part that runs after every
  part, at prime) deletes every file of about 39 staged packages (libsensors5, the Mesa, X11 and Wayland libraries,
  libicu74, libxml2), which the mesa-2404 content snap provides. `packaging/sbom/prime_record.py` runs that same cleanup
  script on a copy of the prime directory in the app part's override-prime and takes those packages out of the record and
  their notice copies out of the snap; the record's first line says so, and the inventory then refuses a row that ships no
  file as well as a shipped package without a row.
* **Fixed snap against docker.io 29.1.3:** `docker version` reports client and server at API 1.52. The Apps screen read
  the running state, stopped the unticked app and started it again.
* **Fixed snap against docker.io 24.0.7** (downgraded in the same VM): the Apps screen listed the apps and started
  Security & Compliance. The bundled `docker` command 29.x does not negotiate below API 1.44, so `docker version` and
  `docker login` from the snap's shell fail there with Docker's own message ("client version 1.52 is too new. Maximum
  supported API version is 1.43"). That affects only daemons older than Docker 25 (2024-01); the Apps screen does not
  use that command.
* **SNAP-m3:** when Docker refuses, the Apps screen now puts the remedy first in plain words, with Docker's own text
  after it. Seen in the VM: with the daemon stopped, it says to start Docker; without membership of the `docker` group,
  it says to connect the docker permission and join the group. When the docker interface is not connected at all, the
  screen keeps its existing explanation and offers no Apply.

Evidence (screenshots and logs) is kept with the release qualification records, not in this repository.
