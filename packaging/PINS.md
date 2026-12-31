# Pins of the Agentic Apps native build

What is pinned, where, why, and how to regenerate it. Purpose and implementation only; no claim beyond
what a check in this repository shows. Evidence levels: OBSERVED / STATIC / INFERRED / UNVERIFIED.

## What a rebuild is made of

| Input | Pin | Where | Enforced by |
|---|---|---|---|
| CPython | exactly 3.12.10 | `toolchain.env` `PYTHON_VERSION` | `common.sh assert_python` (fails on any other interpreter); CI `actions/setup-python` |
| Third-party Python wheels (21) | exact versions + sha256 of every published file, per OS | `locks/requirements-{macos,windows,linux}.lock` | `pip download/install --require-hashes` |
| First-party Python (4) | git tag object AND peeled commit | `git-pins.json`; `pyproject.toml` pins the tag (pip's VCS syntax takes one ref) | `tools/build_git_wheels.py` clones the tag and fails unless tag object and commit match, removes committed build dirs, builds with the hash-locked backend, compares every built `.py` with `git show <commit>:<path>` |
| Build backends | pip 26.2.1, setuptools 84.0.0, wheel 0.48.0, hatchling 1.32.3 (+ its deps) | `locks/build-backends-<os>.lock`, `locks/pip.lock` | `uv pip install --require-hashes`, then `--no-build-isolation` (no backend is fetched at build time) |
| PyInstaller | 6.22.3, pyinstaller-hooks-contrib 2026.7, altgraph 0.17.5, packaging 26.3, setuptools 84.0.0 (+ macholib 1.16.4 on macOS; pefile 2024.8.26 + pywin32-ctypes 0.2.3 on Windows) | `locks/build-tools-<os>.lock` | `--require-hashes`; `build-sidecar.sh` asserts `pyinstaller --version` |
| Rust | 1.98.1 | `toolchain.env`, `deploy/launcher/rust-toolchain.toml` | `build-launcher.sh` asserts `rustc`; CI installs exactly it |
| tauri-cli | 2.11.4 | `toolchain.env` | `build-launcher.sh` asserts the version; CI `cargo install tauri-cli --version 2.11.4 --locked` |
| Rust crates | 427 rows | `deploy/launcher/src-tauri/Cargo.lock` | `cargo tauri build -- --locked` |
| uv | 0.12.16 (the frozen run used 0.12.16) | `toolchain.env`, CI `setup-uv` | CI; recorded in the build manifest |
| Node | none: no Node step exists (UI is vendored, launcher page is static) | `toolchain.env` | - |
| GitHub Actions | commit SHAs | `.github/workflows/native-packaging.yml` | `tests/test_packaging_pins.py` |
| Runner images | `macos-15` (`macos-14` was retired on 2026-11-02), `windows-2022`, `ubuntu-24.04`, `ubuntu-24.04-arm` (by NAME) | workflow | the image VERSION still floats: recorded in `build-manifest.json` (`runner.env.ImageVersion`) |

`verify-pins.py` checks pyproject <-> git-pins <-> requirements.in <-> locks <-> toolchain.env <-> the frozen CI wheel list <-> Cargo.lock.
`tests/test_packaging_pins.py` (offline) asserts the same and that the scripts and workflow use the pins.

## certifi: a DELIBERATE deviation from the frozen v0.3.2 wheel set (decision pins-16)

The 21 third-party wheels equal the frozen CI wheel set **except certifi**: frozen 2026.7.22, now **2026.10.19**.
Why: GHSA-6q48-6c7w-9gw2 / PYSEC-2026-4320 (2026-10-20): certifi before 2026.10.18 bundles the `emSign ECC Root CA - G3` root, and
eight eMudhra intermediate CAs chaining to it have compromised keys; the sidecar's outbound TLS (httpx and the connectors) trusts the certifi
bundle. The advisory says: upgrade to 2026.10.19 or later (2026.10.18 removed all emSign roots; 2026.10.19 restored the unaffected
ones; the ECC G3 root is gone in both). The locks of 2026-09-18 predate the advisory.
How: `toolchain.env` `LOCK_EXCLUDE_NEWER_CERTIFI=2026-10-21T00:00:00Z` (certifi only; every other package keeps `LOCK_EXCLUDE_NEWER`
2026-09-18T14:00Z) selects the newest certifi published at least about two weeks before 2026-11-04 (2026.10.19, uploaded 2026-10-20;
2026.10.23 was too new), and `lock-constraints.in` (`certifi>=2026.10.18`) makes the resolver fail instead of falling back below the fixing
release. `regen-python-locks.sh` passes both (`--exclude-newer-package`, `-c`). The regeneration changed exactly certifi (version, two
hashes, the `via -c` comment) in the three `requirements-<os>.lock` files and the universal `requirements.lock`; the build-tools and
build-backends locks changed in a header comment only.
Enforcement: `verify-pins.py` asserts "the 21 pins equal the frozen CI wheels EXCEPT the documented deviation set {certifi}" and pins each deviation to
its recorded version (>= its fixing release); a drift of any other package, or of certifi to another version, fails
(`tests/test_packaging_pins.py::test_the_deviation_set_is_exactly_certifi_and_drift_elsewhere_still_fails`). The frozen evidence list is unchanged.
Not changed: the first-party pins (runtime-contracts v0.3.4, redevops-connectors v0.1.0, knowledge-frontier v0.1.0); `uv.lock` at the repository
root is a stale developer lock that no build reads (regenerating it rewrites it wholesale) and still names certifi 2026.7.22.
OSV check (read-only API, 2026-11-04) of all 21 pinned macOS wheels with certifi 2026.10.19: no advisory for any of them.
Consequence for the reproducibility claim: this build is NOT a byte-for-byte rebuild of the frozen v0.3.2 wheel set; the shipped `cacert.pem`
differs (and the notices/SBOM name certifi 2026.10.19).
Compatibility check (owner decision 6, 2026-11-04): `packaging/tools/certifi_chain_compat.py` compared the frozen bundle (2026.7.22) with the shipped one
(2026.10.19, the bytes extracted from the candidate sidecar) over 3,665 hosts (every product and documented host, 1,994 top-ranked, 1,498 `.in`, emSign and
major-CA candidates): no host validates with the old bundle and fails with the new one; the only difference between the bundles is `emSign ECC Root CA - G3`, and no
tested chain ends in it. Result, host table and limits: `packaging/evidence/certifi-chain-compat-2026-11-04.md`. certifi 2026.10.19 is retained.

## pypdf 7.2.0: the ONE documented addition, and a deliberate soak-rule deviation (decision pins-17)

pypdf is not in the frozen v0.3.2 wheel set (it ships the text of the PDFs a person registers; `verify-pins.py` ADDITIONS). It was first pinned at 6.19.0, the newest
release under the global 2026-09-18 cut-off. A security review of 2026-11-30 (hostile-input corpus of about 110 files, run through the product's isolated extractor
on 6.19.0, 6.21.4 and 7.2.0, plus the GitHub advisory list for `py-pdf/pypdf`) found:

* 86 published GHSA records for pypdf; **32 affect 6.19.0**, of which 18 are fixed by 6.21.4 (the last 6.x) and **14 are fixed only in 7.x** (7.0.0: 5, 7.0.1: 1, 7.1.1: 5,
  7.2.0: 3); **none affects 7.2.0**. All are medium except one low (GHSA-mwj3-fpmc-hjcv). By effect: memory growth 19, infinite loop 5, long runtime 4, time and memory 2,
  input validation 1, information exposure 1. Roughly half are in code the product does not reach (text extraction only: no outlines, page labels, embedded files, forms, XFA, images).
* Scanners lag: at query time OSV and the PyPI `vulnerabilities` field listed 18 advisories for 6.19.0 and none for 6.21.4, while 14 published advisories still applied to 6.21.4.
* On 6.19.0 a 72 KB PDF drove the extraction child to 5.7 GB in 20 s (stopped only by the wall clock) and a 70 KB xref-stream file took 13 to 20 s at 1.1 GB; 6.21.4 and 7.2.0
  refuse both in about 1 s below 0.45 GB. 6.21.4 and 7.2.0 behaved identically on every one of the inputs for boundedness.

**Chosen: `pypdf==7.2.0`** (wheel `5edb9b03...8405b1`, sdist `b2c637b6...a9ed110`, hashes checked against the PyPI JSON and a `pip download`; released 2026-11-26 15:38Z).
**Fallback: `pypdf==6.21.4`** (2026-10-28; wheel `33e4fb41...66255c`, sdist `c8817e3f...bc2163`): set `pypdf>=6.21.4` in `lock-constraints.in`, `LOCK_EXCLUDE_NEWER_PYPDF=2026-10-29T00:00:00Z`, pin it in
`pyproject.toml`, `requirements.in`, `verify-pins.py`, the tests and regenerate.
**Deviation from the soak rule** used for certifi (pins-16: "the newest release at least about two weeks old"): 7.2.0 is four days old at the date of this pin. Taken on purpose, because
every published advisory affects an older version and 7.1.0, the newest release that satisfies the rule, still lacks 8 of the 14 fixes of the 7.x line. 7.0.0 is a breaking release (it drops Python 3.9
and `cryptography<43`; the product runs 3.12 with cryptography 50.0.1, and the repository's 50 extraction and isolation tests passed unchanged on 6.19.0, 6.21.4 and 7.2.0).
How: `toolchain.env` `LOCK_EXCLUDE_NEWER_PYPDF=2026-11-27T00:00:00Z` (pypdf only; every other package keeps `LOCK_EXCLUDE_NEWER` 2026-09-18T14:00Z), `lock-constraints.in` (`pypdf>=7.2.0`, so the
resolver fails rather than falling back), `regen-python-locks.sh` passes `--exclude-newer-package "pypdf=..."`. The regeneration changed exactly the pypdf block (version, two hashes, the
`via -c` comment) and the header comment of the three `requirements-<os>.lock` files and the universal `requirements.lock`; the six build-tools and build-backends locks changed in the
header comment only (the Linux build-tools header also moved from uv 0.13.6 to 0.13.9, the version that ran). `uv.lock` and `integrations/voice-pipecat/uv.lock` changed in the pypdf entries only.
Enforcement: `verify-pins.py` pins the addition to 7.2.0 and refuses a lock below its `min_version`; `tests/test_packaging_pins.py::test_pypdf_is_7_2_0_everywhere_with_its_own_cutoff_and_constraint`.
The pin alone is not the control: the extraction child also has a memory cap on every OS and the indexer a per-scan budget of stopped children
(`agentic_os/knowledge/child_memory.py`, `isolated.KillBudget`; `tests/test_knowledge_hostile_inputs.py`), because about 2 GB / 20 s remains possible with any version and upstream does not treat slowness as a vulnerability.
Not done here: install proof of the three per-OS locks on Windows and Linux, and the frozen `extract-text` run on all three OSes (XP-1).

## idna 3.20 / uvicorn 0.53.0 versus the old lock (3.19 / 0.52.4)

The committed `packaging/requirements.lock` was the `pip freeze` OUTPUT of `build-wheelhouse.sh`, rewritten in the CI
workspace on every build and never the input. It lagged what was built: the frozen CI run (35353188692, 2026-09-18) installed
idna 3.20 and uvicorn 0.53.0 (CI logs; confirmed inside the shipped archive's PYZ by the audit). The new locks are inputs,
generated with `uv pip compile --generate-hashes --exclude-newer 2026-09-18T14:00:00Z`; that cut-off makes the resolver
reproduce the 21 third-party wheels of ALL THREE CI legs exactly (macOS, Windows and Linux lists in
`evidence/frozen-ci-wheels.json`; `verify-pins.py` compares them). **Chosen: idna 3.20, uvicorn 0.53.0** (what the frozen run built; no reason to move). knowledge-frontier 0.1.0 (absent from the old lock) is built from its git pin.
PyPI check of 2026-11-04: all 63 wheel files of the three legs still exist and none is yanked or removed.

## runtime-contracts v0.3.4 and the stale `build/lib`

The tag commits a `build/lib/` tree (15 files of older code). setuptools skips copying a source file when the build output is
not older, so a build from a tarball/zip (equal mtimes) packages the OLD files. Reproduced here (OBSERVED): a `git archive`
copy with equal mtimes gave a wheel with 5 of 47 `.py` files stale (`runtime_contracts/__init__.py`, `models/__init__.py`,
`capability.py`, `intent.py`, `investigation.py`); a fresh `git clone` happened to be correct (the frozen CI build was correct
by that luck). `build_git_wheels.py` does not depend on mtimes: it deletes `build/` and `*.egg-info` in the verified clone and
then checks the wheel against the commit. `tests/test_packaging_pins.py` covers the detector. The pin itself (v0.3.4) is unchanged.

## Interpreter identity (honest statement)

The frozen CI legs did not use `actions/setup-python` and not uv's python-build-standalone: macOS ran the runner image's
python.org framework (`/usr/local/bin/python3.12`, 3.12.10), Windows the image's `C:\hostedtoolcache\windows\Python\3.12.10`
(Linux: the system `/usr/bin/python3.12`, 3.12.3). The pinned workflow installs exactly 3.12.10 with `actions/setup-python` and
`UV_PYTHON_PREFERENCE=only-system`. Local check builds (this Mac) use uv's python-build-standalone 3.12.10. The manifest records
the interpreter path, build string and executable sha256 of whichever was used. Whether `actions/setup-python` on macos-14
installs the same binary as the frozen `/usr/local/bin/python3.12` is UNVERIFIED (decision pins-06).

## Build manifest

`packaging/dist/build-manifest.json` (written by `build-wheelhouse.sh`, `build-sidecar.sh`, `build-launcher.sh`): schema
`redevops.build-manifest/1`: git commit/tree/dirty-file count; sha256 of every pin, lock, script and tool that steers the
build; interpreter identity + build venv distribution versions; rustc/cargo/tauri-cli/uv versions; runner platform and the
whitelisted `ImageOS`/`ImageVersion`/`GITHUB_*` variables (never the environment); the 25 wheels with sha256; the
first-party clones (tag object, commit, SOURCE_DATE_EPOCH, removed build dirs); artifact hashes; stage durations.

## Regenerating

| Need | Command | Network |
|---|---|---|
| Python locks (per-OS + `packaging/requirements.lock`, the universal lock the notices tooling reads) | `packaging/regen-python-locks.sh` | PyPI |
| Cargo.lock (after any Cargo.toml change, e.g. a new Windows dependency) | `packaging/regen-cargo-lock.sh` | crates.io |
| Third-party source references | `python -I packaging/tools/collect_source_refs.py --sbom packaging/dist/sbom/sbom.cdx.json --out packaging/source-offer/third-party-sources.json --existing packaging/source-offer/third-party-sources.json` | PyPI, npm, python.org, GitHub |
| Check | `python -I packaging/verify-pins.py`; `python -m pytest tests/test_packaging_pins.py tests/test_packaging_sbom.py` | none |

`regen-cargo-lock.sh` keeps every already-pinned row and resolves only new crates to "latest compatible today"; it prints what
changed so a reviewer can see the delta. The 343 rows recovered from the CI logs are in `cargo-targets/ci-locked-rows-recovered.txt`.

## SBOM and source references

`build-sbom.sh` builds the CycloneDX 1.5 SBOM from the BUILT sidecar archive (PKG entries and PYZ modules attributed to
distributions via wheel metadata and the stdlib list), reads OpenSSL version banners from the shipped binaries (including the
second OpenSSL statically linked into `cryptography`), Microsoft DLL version resources, UI bundle banners (React 18.3.1), the certifi
bundle, the wheels' own embedded SBOMs (cryptography/pydantic_core Rust crates, upstream-declared) and the launcher crate graph
from Cargo.lock. Licences are DECLARED values; what cannot be enumerated (DuckDB, libyaml, libffi, CPython extension contents)
is an explicit `redevops:limitation:*` entry. `verify_sbom.py` re-derives the expected components from the archive and fails on
any unlisted or mismatched one; run against the frozen v0.3.2 listings it reproduces the audit's gaps (see the pins report).
`generate_source_offer.py` + `SOURCE-OFFER.md` record where the corresponding source of each component can be obtained.

## Reproducibility (what the check shows, nothing more)

`verify-reproducible.sh` builds the same committed tree twice in clean clones (fresh wheelhouse, fresh venvs, empty
`CARGO_TARGET_DIR`) and compares; `build-all.sh` is the sequence it builds. Results on one Mac (arm64, uv's python-build-standalone
3.12.10, Rust 1.98.1, tauri-cli 2.11.4), release build of the launcher `.app` only (no dmg):

| run (OBSERVED, 2026-11-04) | wheelhouse | sidecar | launcher | app tree | SBOM |
|---|---|---|---|---|---|
| same checkout path, same CARGO_HOME | 25/25 wheels identical | whole file identical (63 PKG entries, 1088 PYZ modules, all identical) | identical | 12/12 files identical | byte-identical |
| different checkout paths + different CARGO_HOME (equal-length), launcher WITHOUT `--remap-path-prefix` | identical | identical | DIFFERENT: 7064 bytes: the embedded CARGO_HOME path (324 strings) + LC_UUID (16) + ad-hoc code signature (892); after replacing the path the remaining differences are LC_UUID and the signature only | `agentic-apps` differs | differs (it records the launcher's SHA-256) |
| same, WITH `--remap-path-prefix` (the default in `build-launcher.sh`) | identical | identical | identical | 12/12 identical | byte-identical |

Difference classes found: (1) build paths embedded by rustc (CARGO_HOME registry paths, checkout dir) -> removed by remapping;
(2) Mach-O LC_UUID and the ad-hoc linker signature, which follow any content change. PyInstaller output was identical with
`SOURCE_DATE_EPOCH` (commit time) and `PYTHONHASHSEED=1` set; first-party wheels were identical with `SOURCE_DATE_EPOCH`.
Durations: wheelhouse 7-9 s, sidecar freeze 15-16 s (twice per build: notices pass), launcher 21-23 s (release, crates already
downloaded; first fetch adds the download), whole build 68-69 s.

Not shown, therefore not claimed: identity across hosts, runner image versions, interpreters (python.org framework / hostedtoolcache
vs standalone: the PKG layer differs, decision pins-06), Rust/Xcode SDK versions, the dmg (not run: it drives Finder), Windows (the path
remap is POSIX-only; UNVERIFIED), or code-signed output (signing changes bytes by design). The frozen v0.3.2 launcher embeds
`/Users/runner/.cargo/...`; a CI rebuild with the remap embeds `/cargo-home/...` instead. No claim of reproducible releases is made.

## First-party pins on the converged trunk (0.6.0-rc1 line, 2026-11-06)

The trunk is built from `origin/main`, so the first-party pins are main's, not the RC line's: runtime-contracts **v0.3.14** (tag object
`73ff21c2`, commit `80e727d8`; the first tag without the stale committed `build/lib`, so `committed_build_dirs` is empty), discovery-runtime
**v0.1.19** (new first-party wheel; tag object `5c25b79d`, commit `b49f66c6`; its only dependency is runtime-contracts) and knowledge-frontier
**v0.2.0** (tag object `189029f4`, commit `057258ae`). redevops-connectors stays v0.1.0. The tag objects and commits were read with
`git ls-remote` on 2026-11-06 and agree with the commits recorded by pip for the installed test environment. No new third-party wheel is
introduced (discovery-runtime, runtime-contracts (pyyaml) and knowledge-frontier add none beyond what the 21 locked wheels cover).
**Not done here:** the wheelhouse build (`build_git_wheels.py`) and the SBOM/notices regeneration for these three pins have not been
re-run on the trunk; the licence status of discovery-runtime and knowledge-frontier v0.2.0 is not decided (D-LIC items stay OPEN). The earlier
sections above describe the RC line's pins and are historical for the first-party rows.

## The Projects UI: a pinned artifact, built locally, unpublished (converged trunk, 2026-11-06)

`agentic_os/projects_ui/` is a build OUTPUT (git-ignored; only the neutral `hero.jpg` is tracked). It is produced from ONE pinned artifact:
`packaging/projects_ui.lock.json` = sha256 + source commit + where to read it. `scripts/fetch_projects_ui.py` verifies the sha256 BEFORE
anything is extracted (and rejects any member that would leave the destination); the wheel build hook (`hatch_build.py`) runs it, so
`pip install -e .`, `pip wheel .` (wheelhouse, sidecar) and `docker build -f Dockerfile.projects .` all get the same bytes, offline.

| Field | Value |
|---|---|
| artifact | `packaging/ui-artifacts/projects-ui-root-ea9e53e5-nohero.tgz`, 123,862 bytes, sha256 `b4a7d83c...534d` (checked into the repository; `local_path`); the superseded `projects-ui-root-ea9e53e5.tgz` (sha256 `b202abc5...7b73`, the same build output plus the hero image) is kept as history, not shipped |
| `url` | empty: no release of `redevops-projects` has been published for it. A later publication fills it in; nothing else changes |
| source commit | `ea9e53e56b4cbaa1afb22404a6468695e49c24fa` (tree `7eb444ff...`; branch `ui/source-errors` of a LOCAL clone, from `ui/focus-fix` `9a1788b1`, from `ui/event-summaries` `5751e9e5`, from `ui/partly-sample` `312a811a`, from `ui/runtime-mode` `2f24719e`, from `ui/evidence-tracing` `ee958a01`; `source_commit_published: false`), public base `5114b560...`, and it merges the public release `v0.2.0` (`84f17fce...`) |
| contents | `index.html`, `assets/index-76LJRJ18.js` (400,961 bytes), `assets/index-BzggwPVV.css` (build output) + the neutral `hero.jpg` of this repository |
| recipe | clean `git archive` of the source commit; `env -i`, node v24.22.2, npm 11.19.1, `npm ci`, `VITE_PROJECTS_API=/ npm run build -- --base=/`; pack with `scripts/make_projects_ui_artifact.py` (sorted members, fixed mtime, gzip mtime 0) |
| reproduced | three builds, each in its own throwaway HOME, TMPDIR and npm cache, gave identical `index.html`, JavaScript and CSS; three consecutive packs are byte-identical. The archive bytes depend on the zlib in use, so the portable invariant is the per-member hash list (`bundle_files`); the archive hash is what is pinned |
| `previous_pin` | chain: `local+9a1788b1` (`packaging/ui-artifacts/projects-ui-root-9a1788b1.tgz`, sha256 `a463cfec...37cd`: before connecting, proposing and removing a source said anything when refused), then `local+5751e9e5` (`packaging/ui-artifacts/projects-ui-root-5751e9e5.tgz`, sha256 `eccf1596...5a31`: before the focus fix), then `local+312a811a` (`packaging/ui-artifacts/projects-ui-root-312a811a.tgz`, sha256 `5639c828...1005`: the same views without the flags), then `local+2f24719e` (`packaging/ui-artifacts/projects-ui-root-2f24719e.tgz`, sha256 `ff5224fa...fd341`: the same views without the Partly sample chip), then `local+ee958a01` (`packaging/ui-artifacts/projects-ui-root-ee958a01.tgz`, sha256 `cc2abd7c...6769a`: the same views with the Sample chip taken from a build flag), then `local+2fdef7f5` (`packaging/ui-artifacts/projects-ui-root-2fdef7f5.tgz`, sha256 `a5b5ef13...3654`), then the public `v0.2.0` asset (sha256 `a84b7ce4...`). Every local artifact is kept in the repository. Going back is a lock edit |

This is NOT a source offer and not a publication: `packaging/ui-bundle-source.json` keeps the provenance (decisions pins-04, pins-10 and
D-LIC-12 stay OPEN, the distribution gate is unchanged and still refuses). **What the artifact is:** the Today-first views of `v0.2.0`
(Today, quick capture, batch triage, notifications, routing, deployment-inspection and social-intelligence cards) together with the accessibility
series (UIA-01..12), the application-directory tab, and the mission drill-down (whose data source, Sample chip included, is what the RUNNING SERVER reports at `GET /api/ui-config`: there is no build flag, one artifact serves a sample and a runtime-backed deployment; a runtime server whose provider-backed pages are still sample gets a "Partly sample" chip with a keyboard-reachable explanation) (Summary, Tasks, Evidence with Inspect, Timeline, Graph, World State,
EXPLAIN, Replay; read-only). **What it shows on the desktop:** the sidecar serves the sample provider, which has no drill-down routes; the
drill-down views therefore show the sample mission detail labelled as sample and say that no recorded history is available. Recorded data appears only
when a server that mounts the drill-down router (`agentic_os/drilldown`, not yet mounted by `projects_api.create_app`) answers. The npm lock file
differs from the base by one line (the package `license` field); no dependency was added.
Tests:
`tests/test_projects_ui_pin.py` (12), `tests/test_fetch_projects_ui.py`, `tests/test_ui_bundle_source_record.py`.

## Build fixes after the 0.6.0-rc1 native qualification

* **The first-party wheel list has one source.** `packaging/git-pins.json` (plus `agentic-os`, built from the checkout) defines it; `packaging/tools/first_party.py` derives it. `build-wheelhouse.sh`, `build-sidecar.sh` and `build-notices.sh` call `first_party_wheels` (`common.sh`) instead of a hand-written glob, and the SBOM, source-offer, source-refs and build-comparison tools read the same set. A pin without a wheel, a wheel without a pin or a missing locked wheel stops the build with the package named. (rc1 listed four names while the pins built five, so `pip check` failed in step 4.) Test: `tests/test_first_party_wheels.py`.
* **The About record and the build manifest record the pinned Projects UI.** `generate_about.py` reads the files from the `agentic_os` wheel in `packaging/wheelhouse` (the bytes that ship), compares each with `packaging/projects_ui.lock.json` and fails the build on any difference; `ui_bundle.pin` carries the version, artifact sha256, source commit and the published flag, and `build-manifest.json` has the same under `projects_ui`. Test: `tests/test_about_ui_pin.py`.
* **`site` stays out of the frozen sidecar.** The spec excludes it (`SITE_NOT_FROZEN`); `trusted_import` imports it under `try/except ImportError`. `packaging/probes/` freezes a probe with the sidecar's own spec to show `trusted_import` refusing planted packages inside the PyInstaller runtime. Tests: `tests/test_trusted_import_frozen_safe.py`, opt-in `tests/test_frozen_trusted_import.py`.
* **The sidecar does not depend on where the build interpreter is installed.** `packaging/tools/normalise_sysconfigdata.py` (called from the spec) replaces the interpreter prefix inside `_sysconfigdata__<platform>`. Test: `tests/test_sidecar_sysconfigdata_normalised.py`.
* **A bad `PROJECTS_DRILLDOWN_*` configuration prints one line.** `agentic_os/projects_entry.py` is the entry of `serve` and `agentic-os-projects`. Test: `tests/test_projects_entry_refusal.py`.

## redevops-connectors v0.1.2 (2026-12-15)

redevops-connectors moves to **v0.1.2** (tag object `cc6b8573`, commit `ad871eb8`). It is the interim commit pin
`1c1d01f6` (the PR #30 merge commit, see the INTERIM section below) with the version set to 0.1.2. The Stripe payout reads, the QuickBooks,
Shopify, Xero and HubSpot deal-to-cash adapters and the HubSpot user-level OAuth client are now carried by a release tag, so
`packaging/tools/build_git_wheels.py`, which clones by tag, can build it. v0.1.1 (v0.1.0 plus the licence files) is not an ancestor of
main, hence 0.1.2. No dependencies (stdlib-only core), so `uv.lock` and `integrations/voice-pipecat/uv.lock` change only the version and the
source lines.

D-LIC-2, re-checked at the new tag: the licence is unchanged (AGPL-3.0-or-later with the Commons Clause, as `pyproject.toml` declares).
`LICENSE` (sha256 `0d96a4ff…`) and `LICENSE-COMMONS-CLAUSE` (`17d3339f…`) are byte for byte the v0.1.1 files. `LICENSE.md` (`30b110a2…` at
v0.1.1, `c0cd2c81…` at v0.1.2) differs only in its closing note, which no longer says the licence intent is pending confirmation by the
owner. Nothing here changes a licence.

## context-runtime v0.7.5 and redevops-rag v0.4.1: the optional Docling worker (2026-12-22)

context-runtime moves to **v0.7.5** (tag object `34fac492`, commit `00264022`, tree `157a4d23`). That is the tested Docling candidate `d9b4bad`
(context-runtime #154 to #157) plus the version and release notes (#158). The wheel built from the tag holds the same 240 files as the
candidate's tested wheel. Only `context_runtime/__init__.py` (the version string), `METADATA` and `RECORD` differ. #157 adds
`context_runtime.ingest.docling`, the client of a separately supervised Granite Docling worker. The kernel imports it only when the person sets
up a worker (`agentic_os/knowledge/scan_pages.py`). The client is standard library only, and the sidecar spec collects it. No model, Docling,
MLX or Torch is installed or shipped. The dependencies are unchanged, so both `uv.lock` files change only the version and the source lines.

The optional `rag` extra moves to **redevops-rag v0.4.1** (tag object `71d7e344`, commit `132c54e9`: structured Docling layout over v0.4.0,
redevops-rag #36 and #37). The wheel built from the tag is byte for byte the tested candidate's wheel (sha256 `3b075c63…`). Its package version
is still 0.2.0, as at v0.4.0. It is not shipped: the sidecar spec excludes `redevops_rag`, and no image installs the `rag` extra.

D-LIC-2, re-checked at the new tag: the licence is unchanged. `LICENSE.md` (`3c094c32…`, 3168 bytes, paragraph `96e690d3…` at 2506, 590),
`LICENSE` (`0d96a4ff…`) and `LICENSE-COMMONS-CLAUSE` (`19f3499c…`) in the 0.7.5 wheel are byte for byte the 0.7.4 files. PX-5 (a): the
`redevops-projects` image entry's member path moves to `context_runtime-0.7.5.dist-info`, within the existing decision. PX-5 (b) and (c)
are unchanged: they describe the published 0.1.10 and 0.1.11 installers. A desktop 0.1.12 installer needs an owner-approved amendment naming
its files by sha256 before its privacy scan can pass.

## context-runtime v0.7.4: learning integrity (2026-12-15)

context-runtime moves to **v0.7.4** (tag object `a23049ee`, commit `1a221f5d`; the commit also carries context-runtime #123, which changes only `.github/`). It replaces the interim commit pin
`c72dc90a` (main after #134, see the INTERIM section below), so the provider data-use enforcement and the governed MCP client hooks are now
carried by a release tag. On top of `c72dc90a` it adds the learning-integrity fixes A1 to A6 and their follow-ups (context-runtime #143 to #151):
exact chat propensities, read-only inspection, one kill switch for every learning path, versioned and approved learned state, scoped evidence
with one outcome per decision, and the optimizer's ranking. In its control plane `CR_LEARNING_FROZEN` unset means frozen and
`CR_FROZEN_POLICY` unset means `default`. Nothing here turns learning or decision logging on.

`context_runtime.contracts`, which the sidecar ships, and `context_runtime.policy` are unchanged from `c72dc90a`. The dependencies are
unchanged, so `uv.lock` and `integrations/voice-pipecat/uv.lock` change only the version and the source lines.

PX-5 (a): the `redevops-projects` image entry's member path moves from `context_runtime-0.7.3.dist-info` to `context_runtime-0.7.4.dist-info`.
This stays within the existing decision. The three licence files in the 0.7.4 wheel (`LICENSE.md`, `LICENSE`, `LICENSE-COMMONS-CLAUSE`) are byte
for byte the 0.7.3 files (`LICENSE.md` sha256 `3c094c32…`, 3168 bytes, paragraph sha256 `96e690d3…` at offset 2506, length 590), and the wheel
declares the same licence. Nothing else in the pin changes, including its review date. PX-5 (b), the seven desktop 0.1.10 notices files, is
unchanged.

## context-runtime v0.7.3: off-policy estimates and decision logging (2026-12-12)

context-runtime moves to **v0.7.3** (tag object `e76d480c`, commit `817f9a4a`). It is v0.7.2 with two changes in the online plan
selector:
- off-policy estimates use only rows whose logged probability can be trusted, and `OutcomeEvent.p` is `None` when it is not known
  (context-runtime #130);
- decision logging for the selector, off by default (#129).

Choices are unchanged, and the learning selector and decision logging both stay off unless configured; nothing here turns either on.
`context_runtime.contracts`, which the sidecar ships, is unchanged. Its dependencies are unchanged, so `uv.lock` and
`integrations/voice-pipecat/uv.lock` change only the version and the source line.

PX-5 (a) is amended with the owner's approval of 2026-12-12: the `redevops-projects` image entry's member path moves from
`context_runtime-0.7.1.dist-info` to `context_runtime-0.7.3.dist-info`. The licence file is byte for byte the one PX-5 pins (same sha256,
size, offset, length and paragraph sha256), and nothing else in the pin changes, including its review date. This supersedes the 0.7.2
request, which was never applied. PX-5 (b), the seven desktop 0.1.10 notices files, is unchanged: a new desktop candidate is reviewed when
it is built. The D-A4 public baseline stays the measurement taken at v0.7.1.

## INTERIM: redevops-connectors d6c7fb6d and context-runtime c72dc90a (2026-12-12)

Two commit pins, marked `unreleased` in `git-pins.json` (as runtime-contracts #55 and context-runtime #117 were on 2026-12-08): `verify-pins.py`
prints a WARNING for each, and with `RELEASE_PINS=1` it refuses them, so no release can carry them. No tag was created for them (tagging a
release is a separate decision); both move to the tags that carry them before any release or installer.

* **redevops-connectors `d6c7fb6dcf73005f21e48b7ad3e37765e915e499`**, main after #29 (was v0.1.1, tag object `04d39844`, commit `4358493c`): the Stripe
  payout reads and the QuickBooks, Shopify, Xero and HubSpot deal-to-cash adapters. main still reports version **0.1.0** (v0.1.1 is v0.1.0 plus the
  licence files and is not an ancestor of main), so the locked version goes back from 0.1.1 to 0.1.0; nothing in this repository requires 0.1.1. main
  carries its own licence files (LICENSE.md is worded differently from v0.1.1's), so the D-LIC-2 statement made for v0.1.1 is to be re-checked at the tag
  that replaces this pin. No dependencies (stdlib-only core).
* **context-runtime `c72dc90aebe418770872a202e9b01a58f64f6213`**, main after #134 (was v0.7.3, tag object `e76d480c`, commit `817f9a4a`, pinned on main by #1117): the provider
  data-use enforcement (`context_runtime.policy.data_use` and `data_use_guard`: model egress, learning and chat-memory gates) and the governed MCP
  client hooks that `agentic_os/integrations/business/data_use.py` and the governed MCP bridge call. It reports version **0.7.3** like the `v0.7.3` tag, but that tag
  (commit `817f9a4a`) is an earlier commit without this work, so the pin is the commit, not the tag. Dependencies unchanged (pyyaml; agent-harness
  only through the `agents` extra), so `uv.lock` and `integrations/voice-pipecat/uv.lock` change only versions and source lines. The licence file is
  unchanged from v0.7.3, and the version string is the one PX-5 (a) was amended for (`context_runtime-0.7.3.dist-info`, see the v0.7.3 section).

**Update (2026-12-15):** both interim pins are replaced by release tags: context-runtime `c72dc90a` by v0.7.4, and redevops-connectors
`1c1d01f6` (below) by v0.1.2 (see those sections). No interim pin remains.

**Update (HubSpot user-level authorization):** the redevops-connectors pin moves from `d6c7fb6d` to `1c1d01f6f868bd9d9b74dd8c9940a4d61c034e29`, the merge commit of
redevops-connectors PR #30 (main after #29 plus the HubSpot user-level OAuth client and its stateful fake: `providers/hubspot_auth.py`, `hubspot_fake.py`).
It is an interim commit pin (immutable full SHA, merged to connectors main), replaced by a release tag before any release. Stdlib-only, so `uv.lock` and `integrations/voice-pipecat/uv.lock` change
only the rev strings (`uv lock --check` verifies).

`packaging/tools/build_git_wheels.py` clones by tag, so it refuses an `unreleased` pin (empty tag): an interim pin cannot go through the native
wheelhouse build, which is the intended effect. The data-use engine file `agentic_os/integrations/business/data_use.py` is a byte-identical copy of
`context_runtime/policy/data_use.py` pinned by sha256; `.gitattributes` marks it `-text` so a Windows checkout (core.autocrlf) cannot change its bytes.

## context-runtime v0.7.2: the online selector's logged probabilities (2026-12-11)

context-runtime moves to **v0.7.2** (tag object `fc873d14`, commit `12075261`). It is v0.7.1 with one fix in the online plan selector
(context-runtime #126): `BanditOptimizer` now logs the probability with which it actually served each plan (1-ε for the greedy plan,
ε/(m-1) for each other eligible plan, summed per arm), and the learning kill switch stops its exploration as well as its learning. Choices
are unchanged and the learning selector stays off by default; `context_runtime.contracts`, which the sidecar ships, is unchanged. Its
dependencies are unchanged, so `uv.lock` and `integrations/voice-pipecat/uv.lock` change only the version and the source line.

The licence file is byte for byte the one PX-5 pins (same sha256, size and paragraph), but PX-5 names context-runtime v0.7.1: (a) by the
image member path `context_runtime-0.7.1.dist-info/licenses/LICENSE.md`, (b) by the seven frozen desktop 0.1.10 notices files. Its own
review clause is triggered by this pin. Before the next `redevops-projects` image or desktop installer is published, the exception for
v0.7.2 (the same file and paragraph under `context_runtime-0.7.2.dist-info`, and the new build's notices files) needs the owner's
approval like PX-5; nothing in `scripts/release/privacy_scan.py` is changed here. The D-A4 public baseline stays the measurement taken
at v0.7.1.

## context-runtime v0.7.1: agent-harness is not a shipped dependency (2026-12-08)

context-runtime moves to **v0.7.1** (tag object `0ed4c5c0`, commit `a5169ba8`). It is v0.7.0 with agent-harness moved from its base
dependencies to its optional `agents` extra (context-runtime #122). The 0.7.0 wheel declared agent-harness as a base requirement, while
the wheelhouse (by design, see the context-runtime note in `git-pins.json`) did not build it. So `pip check` in `build-wheelhouse.sh` step 4
and in `build-sidecar.sh` failed: "context-runtime 0.7.0 requires agent-harness, which is not installed". With 0.7.1 the `projects` extra,
which ships, installs context-runtime without `agents`, and `pip check` passes. The `dev` extra installs `context-runtime[agents]`, because
the kernel's app-gate, tool-action and permissions tests exercise Context Runtime's tool layer. That is the only edge that keeps
agent-harness in `uv.lock`. `tests/test_wheelhouse_covers_the_lock.py` walks `uv.lock` for agentic-os with the built extras on each OS
and fails when a distribution in the closure is neither in `locks/requirements-<os>.lock` nor in `git-pins.json` (and the reverse).

## runtime-contracts v0.3.20, discovery-runtime v0.1.31 and context-runtime v0.7.0 (2026-12-08)

runtime-contracts moves to **v0.3.20** (tag object `5724d576`, commit `2066732a`; no committed `build/` or `dist/`): it carries the resolution
contract (FactDecision, the `aos.resolution-response/v1` envelope, `present` with the required `confirmation_verifier`, binding v3, the strict
free-text rule, lifecycle meaning derived from the evidence). discovery-runtime moves to **v0.1.31** (tag object `ed663fb8`, commit `619f6079`),
which changes only its runtime-contracts pin (v0.3.20) and version strings. context-runtime moves to **v0.7.0** (tag object `fa3d1fed`, commit
`22610d44`): resolution responses, the confirmation API and the published versions (`VERIFIER_VERSION` verifier-qc, extractor-qd, linker-qc,
resolver-qb); it pins runtime-contracts v0.3.20 itself. No first-party pin is a commit pin.

## runtime-contracts v0.3.19, discovery-runtime v0.1.23 and context-runtime v0.6.0 (2026-12-06)

`pyproject.toml`, `uv.lock`, `integrations/voice-pipecat/uv.lock`, `git-pins.json` and `.github/workflows/native-core.yml` move runtime-contracts from
**v0.3.17** to **v0.3.19** (tag object `25a994b9`, commit `d5543a73`): it carries the contract-facts contracts (`runtime_contracts.graph`) and the
`secrets_local` changes (random grant ids and handles, a namespace-scoped env store, a registry that refuses a silent overwrite;
`tests/test_runtime_contracts_0319_credentials.py`). discovery-runtime moves to **v0.1.23** (tag object `22c2f78a`, commit `e4bf0bd4`: v0.1.22 plus the
v0.3.19 pin and version strings only), because it pins runtime-contracts exactly. context-runtime **v0.6.0** (tag object `415b3a64`, commit `833cf7e8`)
is new, in the `projects` extra with the marker `python_version >= '3.12'` (owner decision D-A2): it owns contract-fact extraction and resolution, which
`agentic_os/knowledge/facts.py` consumes. Its base dependency agent-harness (pinned by commit in its own pyproject) is resolved in `uv.lock` and not built
into the wheelhouse: the sidecar does not import it. `verify-pins.py` accepts that one environment marker on a git dependency.

## runtime-contracts v0.3.17 and discovery-runtime v0.1.21 (branch `candidate/0.6.0-rc2-contracts-0.3.17`, 2026-11-10)

`pyproject.toml`, `uv.lock`, `git-pins.json` and `.github/workflows/native-core.yml` move runtime-contracts from **v0.3.14** to **v0.3.17**
(tag object `977f5532`, commit `f465e501`, tree `239dae0a`; no committed `build/` or `dist/`; `committed_build_dirs` stays empty) and discovery-runtime
from **v0.1.19** to **v0.1.21** (tag object `043117dc`, commit `3856bca7`; based on v0.1.19, so its licence files are byte-identical to v0.1.19's). discovery-runtime requires its runtime-contracts exactly: v0.1.19 and v0.1.20 require
v0.3.14, so v0.1.21 (which changes only that pin and the version strings of v0.1.19) is what resolves with v0.3.17. The tag
object above is the one published for discovery-runtime v0.1.21 (checked against the remote). knowledge-frontier
v0.2.0, redevops-connectors v0.1.0 and redevops-rag v0.4.0 do not depend on runtime-contracts and keep their pins.

The behaviour that matters at run time arrived in runtime-contracts v0.3.15: a credential request is denied (`TENANT_MISMATCH`, `AUTHORITY_MISMATCH`, `AUTHORITY_EXPIRED`)
unless its tenant equals the authority principal's tenant, its secret namespace equals that tenant, the authority id matches and the authority has not expired.
`agentic_os/secrets/resolve.py::read_secret` states where its tenant comes from (the `tenant` argument, else `REDEVOPS_LOCAL_TENANT`, else the namespace of the
reference for the single-user desktop). Tests: `tests/test_read_secret_tenant.py`, `tests/test_credential_gate_shipped_paths.py`.
The wheelhouse, SBOM and notices are not regenerated here and every native artifact must be rebuilt from this pin.

## 2026-11-11: sibling licence tags (T1 / D-LIC-2)
`redevops-connectors` v0.1.0 -> **v0.1.1** (tag object `04d398445d6169f8ebd9807ea68dfd439afb90cf`, commit `4358493c8c58c75bc7dd2c29bd12df7be5eccb0f`) and `knowledge-frontier` v0.2.0 -> **v0.2.1**
(tag object `d2b52a08f7917dd8d3f18ba9e332d78d7546a339`, commit `ed224d73d4ab65c14f1f205b1a957f6cc8eb0967`). Each is the previously pinned tree plus the licence files only (LICENSE, LICENSE-COMMONS-CLAUSE, LICENSE.md, the
`license` metadata, a README line, the patch version): no code changed (`git diff v0.1.0 v0.1.1` and `git diff v0.2.0 v0.2.1` list those files). The tags were created in local clones and pushed ONLY to the workspace
mirrors (`xrepo/repos/*.git`); nothing was pushed to GitHub, no published tag was rewritten. The pinned URLs name GitHub, so a build from these pins needs the two tags pushed first (publication step, pins-04).
Licence note: the v0.1.0 and v0.2.0 pyprojects declared plain AGPL-3.0-or-later; the new tags apply the family licence (AGPL-3.0-or-later with the Commons Clause) that the owner stated for D-LIC-2 in the signed release approval.

## 2026-11-11: the hero image is removed (D-LIC-8, option c)
The pinned Projects UI artifact is repacked WITHOUT `hero.jpg`: `projects-ui-root-ea9e53e5-nohero.tgz` (sha256 `b4a7d83ce14967b3e4541f64380c7b1cb15fcfceb7e19fea149a3391d480534d`). `index.html`, the JavaScript and the CSS are byte-identical to the superseded
artifact (same sha256 each); only the image member is gone. `agentic_os/projects_ui/hero.jpg` and `scripts/make_neutral_hero.py` are deleted from the repository; the API sample no longer carries a preview path; the smoke check now asserts that
`/hero.jpg` is not served as an image. Known effect: the built UI keeps one sample item whose picture path is `/hero.jpg`, which cannot load. `docs/legal/ARTWORK_PROVENANCE.md` records the facts.

## 2026-11-19: Projects UI re-pinned to a published public commit (pins-04, pins-10)
The local redevops-projects clone that held the `ea9e53e5` source chain (and every ancestor back through `9a1788b1`/`5751e9e5`/`312a811a`/`2f24719e`/`ee958a01`/`2fdef7f5`) was lost in the 2026-11-07 scratchpad wipe; an exhaustive search of this
machine (every `.git` directory, `git fsck --unreachable --dangling`, every reflog) found no surviving copy, so that work cannot be republished or rebuilt from source. Per the owner's 2026-11-19 decision, the pin now builds instead from
**Re-pinned 2026-12-08 (contract figures)** to `3e353e80cae1b14d9c146a1aa8f61cb21b4f874c` (redevops-projects release v0.5.8, signed tag object `5cf656067db92515f6486c8d4e2b272a173fdff4`; artifact `projects-ui-root-3e353e80.tgz`, sha256 `743080770ad33ded2b13177fb6098ebe00cc18d3e6215e86e8f918e7b5d1a790`): contract figures in document answers show their status from the server's checked decisions and verdict, a withheld figure says in plain words whether it is not supported yet or needs checking, and a person can confirm or reject a model's proposed figure after reviewing its evidence (redevops-projects #58 and the conformance pack #61, agentic-os #1070; the build output is byte-identical to v0.5.7's). Three identical clean builds from a clean `git archive` of the tag, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.23.0, npm 11.21.3); every member is byte-identical to the published release asset (`5074af3fdc373ee667b61dbcb343a474fb7c9db5b4267ec1a133a1249701cab0`, equal to SHA256SUMS and GitHub's digest), which additionally carries hero.jpg. The v0.5.6 pin is kept as `pin_f2d238df`.

**Re-pinned 2026-12-08 (whole-answer withhold reasons)** to `cd7848a1f70d37dde9c716a3811d1b91378e7e20` (redevops-projects release v0.5.9, annotated tag object `07f99523c4945c903a3ba9c06cc407ed65b10d13`; artifact `projects-ui-root-cd7848a1.tgz`, sha256 `f27d919002d98c24b428343e7cf26c1430425b82265b8adee603c835983ea0f8`): a whole document answer withheld before any figure is checked says the server's reason instead of 'its record is malformed', and for `not_indexed` lists each file that was not read, why, and what to do (redevops-projects #67; agentic-os desktop candidate acceptance). Three identical clean builds from a clean `git archive` of the merge commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.23.0, npm 11.21.3); every member is byte-identical to the published release asset (`b050bffebb5213eeb13997654832cede3c46d3aa887f23a122824986899d8a21`, equal to SHA256SUMS and GitHub's digest), which additionally carries hero.jpg. The v0.5.8 pin is kept as `pin_3e353e80`.

**Re-pinned 2026-12-09 (a changed document or a timeout said as that)** to `f96ef7e6c5e0cc203db0951975a9d1452b3bd43e` (redevops-projects release v0.5.10, annotated unsigned tag object `b428f28e0196b48a265a7567fcb9927d95a59a42`; artifact `projects-ui-root-f96ef7e6.tgz`, sha256 `7f5f481f33abf2a9c4b77ac256ec06aa2fbb3a96f55b8f42ae2d2947fbac10ee`): a whole document answer withheld before any check whose reply has no envelope (`resolution` null) says the server's reason in the server's words (`words`) and its recovery (`recovery`) on the card and in the answer; v0.5.9 showed 'its record is malformed' for a changed document (`not_processed`) or a timeout because it checked the envelope before the verdict. The unread-files box says this folder/these folders and a file/files by count (backlog item 20). redevops-projects #68; agentic-os #1088. Three identical clean builds from a clean `git archive` of the merge commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.23.0, npm 11.21.3); every member is byte-identical to the published release asset (`867123d041a241930e67ce8179d86172b2c628c466bc3381538298342a7648b7`, equal to SHA256SUMS and GitHub's digest), which additionally carries hero.jpg. The v0.5.9 pin is kept as `pin_cd7848a1`.

**Re-pinned 2026-12-17 (the installed app's screens for the Mac App Store build)** to `23a678bacd9f3a89c4974018c57c1bb6e4928b21` (redevops-projects release v0.5.12, annotated unsigned tag object `d9a56cc210cd4c71a20cb1a165efd3587986dbb3`; artifact `projects-ui-root-23a678ba.tgz`, sha256 `48edb377d333b97eb1e7924e05716449bf55680f18a6fbbb52b08f45a90092fb`): Apps Connect & verify sends the key and shows what the server checked, and the Apps screen reads the desktop app's connect info beside the shipped catalogue (redevops-projects #71, #75); Agents shows the client settings once for the Store build and Settings, Authority shows the real agent grants (#72); the model screens show and change the real configuration (#73); the installed app has its own name, Settings with real content, allowed folders, local-time reminders and plain words (#74); Agents folds the bare web address under 'Advanced: a web address instead of the helper', last, with the app's warning, and shows why none is offered (#77); permission ids are never broken mid-word, Sidekick's first lines are plain, and Your context and Inspection say what is true (#78). v0.5.11 was released but never pinned here. The npm lock differs from v0.5.10 only in the package's own version. Three identical clean builds from a clean `git archive` of the merge commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.23.0, npm 11.21.3); every member is byte-identical to the published release asset (`3308d7ec92cd3dab9aaf60063781170a43e9ea10432b64b1798ca9e73f7fc58c`, equal to SHA256SUMS and GitHub's digest), which additionally carries hero.jpg. The v0.5.10 pin is kept as `pin_f96ef7e6`.

**Re-pinned 2026-12-19 (the Workflows screen and the setup checklist)** to `12a54986b8cd3ce39dadfff52c1acaa44f31d1fa` (redevops-projects release v0.5.13, annotated unsigned tag object `86711f6bb7ca017b25ffc21a3bdeb590f181f812`; artifact `projects-ui-root-12a54986.tgz`, sha256 `51f3d62f43db19b76a3f7efb5f105580e836be4c8d1a72cb27fc517904fb9fda`): Automations > Workflows offers ready-to-run workflow templates, each saying what it does, the apps it needs, whether a model is used and whether another person must approve it, with Run with sample data and Run, a preview of what the run read and will ask for, and the run followed to its end with its approvals on the Approvals screen (redevops-projects #83); Settings > Models is the one model screen, with key entry, the model list, detection and a test (#81); a Set up card on Today and Summary ticks five setup steps from what the app answers, with Summary links, Apps grouped by what feeds a dashboard, a Dashboards explainer link and the Sidekick time zone (#82); the copyright holder and Licensor are named ReDevOps.io (#84). The npm lock differs from v0.5.12 only in the package's own version. Three identical clean builds from a clean `git archive` of the merge commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.23.0, npm 11.21.3); every member is byte-identical to the published release asset (`d6e1990e1aee466190223503d249ec4951592dd103721d803406bb133a57df69`, equal to SHA256SUMS and GitHub's digest), which additionally carries hero.jpg. The v0.5.12 pin is kept as `pin_23a678ba`.

**Re-pinned 2026-12-22 (Workflows says why a template cannot run; Sidekick's own clock)** to `c2b8430f6f440eb6d650accb58b05c0db98448c7` (redevops-projects release v0.5.14, signed tag object `69dfaf44d399355907aeceb7655b5ba6701eedfc`, whose OpenPGP signature verifies locally and which GitHub shows as unverified; artifact `projects-ui-root-c2b8430f.tgz`, sha256 `9ba6ab8c03162d475db4ad6e7eee7ce64fbc0c1adf48f00af494789da29db2cb`): Workflows says why a template cannot run and what its sample data needs, and the installed app shows no tenant sentence and no team-only template; the setup checklist's workflow step is optional; Sidekick's note under an answer uses the app's own clock (read_at_words) (redevops-projects #86). It exists for desktop 0.1.12 and Mac App Store build 5 (Store build 4 UI audit B4-05 and NEW-2). The npm lock differs from v0.5.13 only in the package's own version. Three identical clean builds from a clean `git archive` of the merge commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3); every member is byte-identical to the published release asset (`eecb894f9fc1b463735c5ea526b07e07844cf223309ec8a6d49d1380d6bf834c`, equal to SHA256SUMS and GitHub's digest), which additionally carries hero.jpg (unchanged). The v0.5.13 pin is kept as `pin_12a54986`.

**Re-pinned 2026-12-22 (the Workflows read limit)** to `6a3d1d521a4c51fa326c55cf4036c1dd9aa33655` (redevops-projects release v0.5.15, signed tag object `0e588d1e126c5b62e385d18ffbe9fecce8048768`, whose OpenPGP signature verifies locally and which GitHub shows as unverified; artifact `projects-ui-root-6a3d1d52.tgz`, sha256 `7a040f5823230cd0a7c41f6a8c5c9a195922e7f3673b3def8df173577595e628`): on Automations > Workflows a read of the templates, the runs and a run gives up after 15 seconds, like every other read of the app, and only the read of a record's candidates, which come from the business apps themselves, waits 30 seconds (redevops-projects #88). For desktop 0.1.12 and Mac App Store build 5. The npm lock differs from v0.5.14 only in the package's own version. Three identical clean builds from a clean `git archive` of the merge commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3); every member is byte-identical to the published release asset (`beb71b4accb1ff52a2013957bfa92c245eadca8a4142c14e9899c06ab65d1b67`, equal to SHA256SUMS and GitHub's digest), which additionally carries hero.jpg (unchanged). The v0.5.14 pin is kept as `pin_c2b8430f`.

**Re-pinned 2026-12-23 (agent connections after an update)** to `d4b0d9d76ca3cc58b0a24409507e92c7eca17b3d` (the redevops-projects v0.5.16 release commit, the merge of release PR #91 on public main; artifact `projects-ui-root-d4b0d9d7.tgz`, sha256 `5f629148996e6fecd383bd36d183e8c5f916530f3940fdaff957b113f6c83d75`): the Agents screen says Connected only on the app's evidence and offers new settings or Reconnect when an agent cannot reach the app (release audit SNAP-M1, with agentic-os #1245); the Connect card says how each build keeps the token (BB-4, a regression from 0.1.11); the folder example path matches the platform (redevops-projects #90). For desktop 0.1.12. The npm lock differs from v0.5.15 only in the package's own version. Three identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3). The signed tag v0.5.16 (tag object `ba46054e`, OpenPGP, verifies locally with the owner's key) was pushed on 2026-12-23; every member of the artifact is byte-identical to the published release asset `projects-ui-root.tgz` (`2d3c47d1a9b1cb957919763ccc23d33503e83eaa036a99eacabcfda9ee66f73e`, equal to SHA256SUMS and GitHub's digest), which additionally carries hero.jpg. The v0.5.15 pin is kept as `pin_6a3d1d52`.

**Re-pinned 2026-12-23 (the closed key store on Models)** to `e1bb46b539fd4f2bc84b1b94fbcaa457c0389092` (the redevops-projects v0.5.17 release commit, the merge of version PR #94 on public main; artifact `projects-ui-root-e1bb46b5.tgz`, sha256 `808eb1e555459b33245c2ef94394ed9ce02bbce9a8c89c8d0454706cbb7771be`): Settings > Models says why keys cannot be kept on this computer and what opens the key store, and offers the variable-name field only where it can work; a saved variable name that cannot reach the app is said so and not sent again (release audit MJ-5, redevops-projects #92, with agentic-os #1254); an item clicked as Today first shows stays selected (redevops-projects #93). For the desktop 0.1.12 rebuilds. The npm lock differs from v0.5.16 only in the package's own version. Three identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3). The tag exists since 2026-12-24: signed tag object 57569fc6 (an OpenPGP signature that verifies locally with key 11C046D98A29731FBD9ABB006A3D9F54633A32E6), and every member of this artifact is byte-identical to the published release asset projects-ui-root.tgz (sha256 438d248c9f37c87d855d72536b04616737c29e827d538479c27ba07a6eb7fb7f, equal to SHA256SUMS and GitHub's digest), which additionally carries hero.jpg (sha256 f9ca27b5b7c5268964f49b23f008ae2775ab108ee6dcc50ba44a9b1115c2b788, unchanged), as for v0.5.16. The v0.5.16 pin is kept as `pin_d4b0d9d7`.

**Re-pinned 2026-12-25 (what could not be read, owner decision D6)** to `5fc0370109ac0e7337cbc689d002716d21d7af06` (the redevops-projects v0.5.18 release commit, the merge of version PR #97 on public main; artifact `projects-ui-root-5fc03701.tgz`, sha256 `dc0230cce565541af7e893449342aecade0d2eb8a8d5d48c60b553c5093d0463`): Sidekick says which contract figures something the app could not read withholds, and why, with what was searched in full, what was not read or not searched and the access fix, and which figures are let through although something was not read and why (owner decision D6, redevops-projects #96, with agentic-os #1268); Settings > Models shows an environment-configured address as the app says, and Authorize moves its key into the store (W-4, redevops-projects #95). For the desktop 0.1.12 rebuilds. The npm lock differs from v0.5.17 only in the package's own version. Three identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache under env -i (node v24.24.0, npm 11.21.3); the same procedure rebuilt the v0.5.17 artifact byte for byte. v0.5.18 was never tagged; v0.5.19 (below) replaces it. The v0.5.17 pin is kept as `pin_e1bb46b5`.

**Re-pinned 2026-12-25 (the figures D6 lets through)** to `86f19cd7a7661fd8518cd83d069763ca94fd9365` (the redevops-projects v0.5.19 release commit, the merge of version PR #99 on public main; artifact `projects-ui-root-86f19cd7.tgz`, sha256 `4813151e2f85017717391a27367a4a635b2648221fc62a277ded22ee988b4bd0`): beside a figure withheld for what the app could not read, the figures D6 lets through are shown with their values, from the response envelope cut down to them (redevops-projects #98, with agentic-os #1274), and figures are named with their contract where something was not read; an envelope that still carries a withheld figure withholds every figure. Ships together with agentic-os #1274. v0.5.18 (5fc03701) was never tagged; v0.5.19 replaces it. For the desktop 0.1.12 rebuilds. The npm lock differs from v0.5.18 only in the package's own version. Two identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3). The tag exists since 2026-12-25: signed tag object 60a2ef3314a01198172ab328931e8a2dcf30dcd5 on 86f19cd7 (an OpenPGP signature that verifies locally with the release key 11C046D98A29731FBD9ABB006A3D9F54633A32E6); its published release asset projects-ui-root.tgz (sha256 ce9d232ca6cf2dbfa2e5bac69a8c1a296cbda835b2d18aa7cc3e2bb11d25953e, matching the release's SHA256SUMS) holds these four files byte for byte, plus hero.jpg (sha256 f9ca27b5b7c5268964f49b23f008ae2775ab108ee6dcc50ba44a9b1115c2b788), as the earlier release assets do. The v0.5.18 pin is kept as `pin_5fc03701`.

**Re-pinned 2026-12-31 (B8-01 model status, a missing key while the credential store is closed)** to `12d43f5128edcb94d670caf6859fc46c656f5a9a` (the redevops-projects v0.5.27 release commit, the merge of PR #114 on public main; artifact `projects-ui-root-12d43f51.tgz`, sha256 `b75d19f350264e656502ee82e0d04999913a007e4f2e34c7ce1afc825038fb3b`): on top of v0.5.26, redevops-projects #114: with the credential store closed, the key line of a saved key whose file is gone says "Key: missing. It can be typed again under API key once the app's credential store is open, then Authorize this address again." (the API key field is shown only while the store is open), for the core's N-FD1 fix that reports such a key as missing. For the desktop 0.1.12 rebuild. v0.5.26 (`4517ae03`) was never tagged; v0.5.27 replaces it. The npm lock differs from v0.5.26 only in the package's own version. Two identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3). The release tag v0.5.27 is not cut yet: it awaits the owner's signature. The v0.5.26 pin is kept as `pin_4517ae03`.

**Re-pinned 2026-12-31 (B8-01 model status, key line of a row that cannot answer)** to `4517ae03b75f9e645abb720228bffa1710c0cf99` (the redevops-projects v0.5.26 release commit, the merge of version PR #113 on public main; artifact `projects-ui-root-4517ae03.tgz`, sha256 `5bcd196c497e17820ca992245fa01479df8463ef20dabe1ff7ee4df875143d61`): on top of v0.5.25, redevops-projects #112: on a row that cannot answer for another reason too (its address must be confirmed again, or its key may not be sent to its plain-http address), the key line of a saved key that cannot be read now says only that it is not removed, and no longer promises that it is used once the credential store opens. For the desktop 0.1.12 rebuild. v0.5.25 (`a24ad721`) was never tagged; v0.5.26 replaces it. The npm lock differs from v0.5.25 only in the package's own version. Two identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3). The release tag v0.5.26 is not cut yet: it awaits the owner's signature. The v0.5.25 pin is kept as `pin_a24ad721`.

**Re-pinned 2026-12-31 (B8-01 model status, saved key not removed)** to `a24ad7211560f625cb41d1b6169975359d53cba0` (the redevops-projects v0.5.25 release commit, the merge of version PR #111 on public main; artifact `projects-ui-root-a24ad721.tgz`, sha256 `fa5a6857337037fa79a88a1becd898c3d76edef07ef27940f6699df365114886`): on top of v0.5.24, redevops-projects #110: the key line of a saved key that cannot be read now says it is not removed and is used without being entered again once the app's credential store opens again, and no longer claims that nothing needs to be entered again (not true when the app's item in the computer's secret store was removed or replaced). For the desktop 0.1.12 rebuild. v0.5.24 (`1458a5d7`) was never tagged; v0.5.25 replaces it. The npm lock differs from v0.5.24 only in the package's own version. Two identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3). The release tag v0.5.25 is not cut yet: it awaits the owner's signature. The v0.5.24 pin is kept as `pin_1458a5d7`.

**Re-pinned 2026-12-31 (B8-01 model status, wording)** to `1458a5d70f86b9f552745236421e63bb54d96005` (the redevops-projects v0.5.24 release commit, the merge of version PR #109 on public main; artifact `projects-ui-root-1458a5d7.tgz`, sha256 `eaa9c9312aa8683d87e044ee977cabae8944fc129aba9d87581f99f62824cee5`): on top of v0.5.23, redevops-projects #108: while the credential store is closed, Settings › Models says "New keys cannot be saved right now." (not that keys cannot be kept), and Save anyway after removing a key says the address was kept. Ships together with agentic-os #1342. For the desktop 0.1.12 rebuild. v0.5.23 (`a89f3d72`) was never tagged; v0.5.24 replaces it. The npm lock differs from v0.5.23 only in the package's own version. Two identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3). The release tag v0.5.24 is not cut yet: it awaits the owner's signature. The v0.5.23 pin is kept as `pin_a89f3d72`.

**Re-pinned 2026-12-31 (B8-01 model status, refresh)** to `a89f3d728f7c391f8cfce07db60235cb1f890aac` (the redevops-projects v0.5.23 release commit, the merge of version PR #107 on public main; artifact `projects-ui-root-a89f3d72.tgz`, sha256 `7835898360ec35a251e23d488fd4e9c5881bdbe26457e0292e0d18b6dc498141`): on top of v0.5.22, redevops-projects #106: the model status refreshes when the credential store opens again (on focus, and every 5 s while the store is closed and the page is visible), Summary shows one pill per problem (cannot answer now, key missing, needs your confirmation), and the Set up card says when a model needs confirming. Ships together with agentic-os #1338 and #1340. For the desktop 0.1.12 rebuild. v0.5.22 (`47ad422f`) was never tagged; v0.5.23 replaces it. The npm lock differs from v0.5.22 only in the package's own version. Two identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3). The release tag v0.5.23 is not cut yet: it awaits the owner's signature. The v0.5.22 pin is kept as `pin_47ad422f`.

**Re-pinned 2026-12-30 (B8-01 model status)** to `47ad422f7f39a6fe17af3d30e0f87dc5775e27ef` (the redevops-projects v0.5.22 release commit, the merge of version PR #105 on public main; artifact `projects-ui-root-47ad422f.tgz`, sha256 `b6198e9a16e2d3ca772f6b40b1dbdd44dedb9abc07d6238e6cdc6d18500d367b`): the UI half of the B8-01 model-status fix (redevops-projects #104): a configured model is shown as Selected rather than In use while its availability is not established, a key store that is locked, denied or cancelled is shown as not readable rather than as a missing key, and Confirm again keeps the saved key reference. Ships together with agentic-os #1338, the server half. For the desktop 0.1.12 rebuild. On top of v0.5.21 (`136ca358`, signed tag object `c77d616e`); the npm lock differs from v0.5.21 only in the package's own version. Two identical clean builds from a clean `git archive` of the commit, each in its own throwaway HOME, TMPDIR and npm cache (env -i, node v24.24.0, npm 11.21.3); the same procedure rebuilt the v0.5.21 pin byte for byte. The release tag v0.5.22 is not cut yet: it awaits the owner's signature. The v0.5.21 pin is kept as `pin_136ca358`.

**Re-pinned 2026-12-06 (twins on the Agents screen)** to `f2d238dfe99de7d000b19315eaa29bef7c335945` (redevops-projects release v0.5.6, signed tag object `786cfbcba2ab897996a9b211bf21bab0303c80c7`; artifact `projects-ui-root-f2d238df.tgz`, sha256 `cac861a1168e498867cdc3c68e63f6f9b3ce55397997b515ad1634d87a09dc20`): the Agents screen names each agent by the `label` the app sends, so two agents whose names read the same are shown with their ids, also on Revoke (agentic-os 0.8.0rc2 qualification D-1; redevops-projects PRs #56 and #57). Three identical clean builds from a clean `git archive` of the tag, each in its own throwaway HOME, TMPDIR and npm cache, node v24.23.0 and npm 11.21.3. The published release asset `projects-ui-root.tgz` (sha256 `632d8c4890b21c9df6bdacb347249b7e2975e801c899a21628f04ee333ce0518`, equal to its `SHA256SUMS` line and to GitHub's digest) is the raw CI tar; every member is byte-identical, file by file, to the pinned artifact (`index.html` `fe732828dc2813ec5b9ba41cacec76db85173a63956bbaac26de5bba1ed57442`, `assets/index-DCezlgJq.js` `938782d5dac4c7c45d471e0628e08c3fcb77c44d8fc191498bba9fb1d19eb16d`, `assets/index-BY8O0d_U.css` and `assets/mockDashboards-Lw4QGbeP.js` unchanged from v0.5.5), and the asset additionally carries `hero.jpg`, which the pack recipe drops (D-LIC-8 option c). The npm lock differs from v0.5.5 only in the package's own version. The v0.5.5 pin is kept in the lock as `pin_90168453`.

**Re-pinned 2026-12-02 (screens follow what waits)** to `9016845382528bb6b395ee4af217af3863fc9525` (redevops-projects release v0.5.5; artifact `projects-ui-root-90168453.tgz`, sha256 `bcadaadf38ae94c83d638418e097d572ad0973ae4e1923bee9709aae20886be6`, three identical clean builds from a clean `git archive` of the tag, each in its own throwaway HOME, TMPDIR and npm cache, node v24.23.0 and npm 11.21.3; the v0.5.4 pin recorded v24.22.3 and 11.19.1 and the output is identical regardless, because every member matches what the release CI built with its own toolchain). The published release asset `projects-ui-root.tgz` (sha256 `97a7ba25f30206d5297f3550487f525529351f6935da46d6c65bba75227ca0dc`, equal to its `SHA256SUMS` line, itself `e8afee70f671a194b797c9793727a9210b9fdbccee9df2a9f9f86075f7669d55`, and to GitHub's digest) is the raw CI tar, so its whole-archive hash differs from the pinned artifact by design; every member is byte-identical, file by file, to the same member of the asset (`index.html` `ec62bf812711056112f8f389ef9a217f6fdc67ea33ec7141a040387464b1a2cd`, `assets/index-CYJgyQC5.js` `59bc34af376a04c616ca39614573a35d8cbde00025f88c01846bf90a8efa57e6`, `assets/index-BY8O0d_U.css` `4c7e800664822b98dd66d648bab9d19e1d881faec05a2f88be4e0cb9a0b60855`, `assets/mockDashboards-Lw4QGbeP.js` `6959df5eb1bdc38bbd3eb77e354093ab5c9e11ae514ad1298d96f21215245e08`), and the asset additionally carries `hero.jpg` (sha256 `f9ca27b5b7c5268964f49b23f008ae2775ab108ee6dcc50ba44a9b1115c2b788`, identical to `public/hero.jpg` in the tag), which the pack recipe drops (D-LIC-8 option c). The archive is not claimed to equal the asset. The tag object `e78af5dea0ba693a8e750c53879695cfa98d8c7c` resolves to the commit; the tree is `bd2d1dec1bcbca396a7a6522157136c36c428423`; the comparison with v0.5.4 is 63 files, the UI patch of PR #53, the 0.5.5 version bump (#54) and one new dev-only test dependency (axe-core 4.14.1, not in the bundle): screens left open follow what waits, failure states on every screen, approval records that cannot be trusted, Sidekick quotations (U1 to U3 of agentic-os #989) and the loading and unavailable states of the saved notes. Earlier: **Re-pinned 2026-12-01 (desktop 0.1.9)** to `11e94dab75fcdf6c5a784edaff5836f1ef6db3bf` (redevops-projects release v0.5.4; artifact `projects-ui-root-11e94dab.tgz`, sha256 `e9ba8b0c7bb3128b3a1a8c620f79cdc79cad4682858e8a03edd8c079d0f1eb93`, built identically twice, equal to the published release asset, which this pin was checked against again: asset = `SHA256SUMS` = GitHub's digest = the release record; the tag object resolves to the commit; the tree is `e573db0d38bbaca2b1736e81fca179bfcc754f95`; the comparison with v0.5.3 is 19 files, the UI patch of PRs #51 and #52 and the two version files): plain wording on the screens and an honest Inspection screen, found by the independent retest of the desktop 0.1.8 and 0.1.7 builds. Earlier: **re-pinned 2026-11-30 (demo-isolation fix)** to `e4a672f6e328b64fe1a33a643f5b66bc84bb3965` (redevops-projects release v0.5.3; artifact `projects-ui-root-e4a672f6.tgz`, sha256 `785568fec2f69947e20a0c9781ba50b2f885a204e1d07433391d1d32c22fa368`, three identical clean builds, equal to the published release asset): honest labels on an installation with no data source (no suggested-action buttons or 'live' chip on Work > Social, 'not connected' on Deployment health); found by the real-browser demo-isolation sweep. Earlier: **re-pinned 2026-11-30 (release candidate)** to `aa8fe878239b592a5ee44784d31c369db48d6732` (redevops-projects release v0.5.2; artifact `projects-ui-root-aa8fe878.tgz`, sha256 `57ae6be25407e67c4c2b0bc8adb872ea333b75a9dd53b8c4e57f7de1f89d22c8`, three identical clean builds, equal to the published release asset): every answer says what it is (quoted from your documents, a model's reading that is not verified, or worked out by the app from your records and rules), the person chooses which documents each connected agent may read, and no horizontal scroll at 400 px. Driven in a real browser against the real backend (`packaging/acceptance/context_ui.mjs`, 29/29 incl. 400 px on every screen). Earlier: **re-pinned 2026-11-30 (fixes after qualification)** to `a9314fab84611648f8f81066a935a814e2f6189c` (redevops-projects release v0.5.1; artifact `projects-ui-root-a9314fab.tgz`, sha256 `68731a9b1bf2580d174f6b166e29db2e752d52e5caa6715ea8f6e2afd9c4642d`, three identical clean builds). Earlier: **re-pinned 2026-11-30 (desktop 0.1.8)** to `b76ce26088bea698f1596085dbaf40a1e246f5b9` (redevops-projects release v0.5.0; artifact `projects-ui-root-b76ce260.tgz`, sha256 `06808bcf620a175c3b53b2c31cbc2290469e30ba48361e3b9172f9413d19c7f4`): "Your context", the screens for what Sidekick knows about how a person works, their remembered folders and the model addresses they authorize, plus citations and follow-up cards in Sidekick (offered only where the app answers `/api/desktop` with `context: true`). Reproduced three times (identical archives); byte-identical, file by file, to the release asset `projects-ui-root.tgz` of v0.5.0 (sha256 `e6c9a5b7966b4b6641c9a60c9f09d013ce5d9221aa37e63b16db0304f0c7f72f`), which additionally carries `hero.jpg`. The npm lock differs from the previous pin only in the package's own version. The release was driven in a real browser against the real backend with an accessibility scan of every screen (`packaging/acceptance/context_ui.mjs`).

**Re-pinned 2026-11-27 (desktop 0.1.7)** to `616f50697504a6fa948accd607b6c7ca3a851a2c` (redevops-projects release v0.4.0; artifact `projects-ui-root-616f5069.tgz`, sha256 `829e6e4b1b6535c7b3b07473d28943ec19bbbba32ec254b3a72cd47b2c0dde92`): the installed app's screens for approvals, connected agents and applications. Reproduced three times (identical archives); byte-identical, file by file, to the release asset `projects-ui-root.tgz` of v0.4.0 (sha256 `c3bb133ecaa27960d233c78ff7033e8a0161ff2424094e3ddf6a289aad3c432a`), which additionally carries `hero.jpg`. The npm lock differs from the previous pin only in the package's own version.

**Re-pinned 2026-11-25 (desktop 0.1.5)** to `5ad1ebbca673fa25f5fcec5a56a125ff20d517be` (redevops-projects release v0.3.9; artifact `projects-ui-root-5ad1ebbc.tgz`, sha256 `9e0fd6bd630401228f8278008d37f8a27adaef57e488a157af1d7c35b21ae437`): unavailable dashboards explain themselves. The build output is byte-identical, file by file, to the release asset `projects-ui-root.tgz` of v0.3.9 (sha256 `71328177a5340edea0dc4a48421221024e9306407b877c522451a3a216e7083c`), which additionally carries `hero.jpg`. The UI's npm lock is no longer byte-identical to the v0.2.0 base: one dev-only package was added for the portable dashboards page (pyodide 0.27.7, MPL-2.0); the five production packages are unchanged and no pyodide code is in this artifact (`tests/test_projects_ui_pin.py` checks the artifact for it).

**Re-pinned 2026-11-25** to `33c1a3e096cb7c5e36a204f1f18fb39b95f3ffdd` (redevops-projects release v0.3.2; artifact `projects-ui-root-33c1a3e0.tgz`, sha256 `9ead221b939bb51f4e2fe69162cf450f658b78b7107de95bf6734c347bee0c80`): the Dashboards section. The build output is byte-identical, file by file, to the release asset `projects-ui-root.tgz` (sha256 `13f9be92…cb9a74`), which additionally carries `hero.jpg`. The bundle now has a code-split chunk (`assets/mockDashboards-*.js`), loaded by the entry script.

**Re-pinned 2026-11-24** to `e6032e8ea31ce9f0024c4b77de61722da670be29` (artifact `projects-ui-root-e6032e8e.tgz`, sha256 `af481612d94a5879d6a87abba29c1a9dda61911a47695110723dcef4bd93a7d1`): PRs #28 and #29 on top of the pin described next, built once with the same recipe. The text below describes the 2026-11-19 pin.

`redevops-io/redevops-projects`'s own public `main` tip, commit `2bbb98113cf44f0bb97cb3fc61930ae4ff6b555c` (two commits past the v0.2.0 base this repository had built on): `projects-ui-root-2bbb9811.tgz` (sha256
`55711fbd9c68dd97988d2fe1f6e557ae2d1abbab917dbc3c7380dbb2f27f86ab`), reproduced byte-identical across three clean builds. `packaging/projects_ui.lock.json`'s `source_commit_published` is now **true**: the pinned source is a real, public
commit, executing pins-04's already-DECIDED option (a) ("publish the commit") for this component. This resolves the UI-source portion of pins-04 and pins-10 by fact, not by a new decision; D-LIC-12 (which AGPL section 6 option to use for the
Corresponding Source) is untouched and stays OPEN. Known, accepted regression: this re-pin drops every feature that only existed in the lost local commits (the accessibility series UIA-01..12, the mission drill-down views, the server-driven
"Partly sample" chip, the fixed-wording connect/propose/remove-source flows) — none of that work is on the public repository, so none of it ships until it is redone and, this time, actually pushed. The superseded local-only chain's artifacts
are kept in the repository as history (`packaging/projects_ui.lock.json`'s `previous_pin`).
Tests: `tests/test_projects_ui_pin.py`, `tests/test_ui_bundle_source_record.py`, `tests/test_fetch_projects_ui.py`.
