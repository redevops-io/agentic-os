# Residual findings in the published v0.6.1 images

Status record for the findings that the published container images carry and how they are tracked. Purpose and
procedure only; the release notes of `v0.6.1` link here for the container-images section.

Images: `ghcr.io/redevops-io/redevops-runtime:0.6.1` (index `sha256:9d5cb6aef88a136eae8d0bfac3b92ca9edc06c972026ceb07d0e0a6abcacf32e`)
and `ghcr.io/redevops-io/redevops-projects:0.6.1` (index `sha256:616633b471afb3fe222f2766f9f7cdebed9b9c4c5174bd0b9b8e1a68d356f971`),
amd64 and arm64, built by `.github/workflows/oci-release.yml` from tag `v0.6.1`. Published digests and tags are never changed;
an updated image gets a new tag.

## R-1: zlib1g (two HIGH findings with a Debian fix)

| Field | Value |
|---|---|
| Package | `zlib1g`, source package `zlib` (Debian 13 "trixie") |
| Installed in the images | `1:1.3.dfsg+really1.3.1-1+b1` |
| Fixed in Debian | `1:1.3.dfsg+really1.3.1-1+deb13u1` (trixie-security, DSA-6613-1, announced 2026-11-07) |
| CVEs | CVE-2026-76844 (heap buffer overflow in `gz_write()` after a failed `write()`), CVE-2026-85091 (heap buffer overflow in `gz_vacate()` with non-blocking `gzwrite()`); both HIGH in Trivy; both are in the `gz*` file API |
| Pinned base | `python:3.12-slim@sha256:4840d514c583a4d3d8cad3940e68dee6f0f6f3635c12fcd0a3d74c21a5b93a54` |
| Current base index (checked 2026-11-13) | `python:3.12-slim` = `sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b` (image created 2026-11-05, Python 3.12.16, on `debian:trixie-slim` `sha256:7378260c...`); still `1:1.3.dfsg+really1.3.1-1+b1`, so re-pinning does not help |
| Debian base | `debian:trixie-slim` newest dated tag `trixie-20261104-slim` (before the DSA); still `+b1` |
| Status | patched base available since 2026-11-28 (checked 2026-11-29); no image has been rebuilt; see "Re-check 2026-11-29" below |
| Owner | Alex |
| Next action | the patched base is available: decide whether to build a new tag (`0.6.2` or the next release) and from which ref; the build and verification steps are under "When a patched base is available" |
| Public statement | the v0.6.1 release notes: "We will evaluate and publish updated images when a suitable patched base becomes available." No date is promised |

Evidence of the 2026-11-13 re-check: Debian security tracker pages for `zlib`, CVE-2026-76844, CVE-2026-85091 and DSA-6613-1;
`docker-library/python` and Docker Hub tag metadata (`python:3.12-slim` last pushed 2026-11-05); Trivy 0.76.2 on both
base digests and on the four published image/architecture pairs (0 CRITICAL, 49 HIGH per image of which 2 have a fix: the two
zlib1g findings).

### Re-check procedure

```bash
# 1. Debian: is the fixed version still the newest in trixie?
curl -s https://security-tracker.debian.org/tracker/source-package/zlib | sed 's/<[^>]*>//g' | grep -E 'trixie|CVE-2026-(76844|85091)'

# 2. What does the current base carry?
docker buildx imagetools inspect python:3.12-slim | sed -n 1,4p
docker run --rm python:3.12-slim dpkg-query -W -f '${Package} ${Version}\n' zlib1g
dpkg --compare-versions "$(docker run --rm python:3.12-slim dpkg-query -W -f '${Version}' zlib1g)" ge '1:1.3.dfsg+really1.3.1-1+deb13u1' && echo "PATCHED BASE AVAILABLE"

# 3. Scanner view of the base (DIGEST = the index digest printed by step 2)
DIGEST=sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
trivy image --scanners vuln --severity HIGH,CRITICAL "python:3.12-slim@$DIGEST" | grep -A3 zlib1g
```

The workflow `.github/workflows/base-image-zlib-check.yml` on `main` runs step 2 every Monday. It reports only: it never builds,
tags or publishes. It stays green while the base is unpatched and fails (which notifies the maintainers) when the base carries the
fixed version.

### When a patched base is available

Record it here (digest, date) first. Rebuilding is a separate decision: it needs a new tag (never a retag of `0.6.1`), the
`oci-release.yml` dispatch from a ref that carries the new base digest, and the same verification as `0.6.1` (cosign by digest,
`gh attestation verify`, a smoke run, a Trivy comparison). Pin the base by digest in `Dockerfile` and `Dockerfile.projects`.

### Re-check 2026-11-29

| Check | Result |
|---|---|
| Debian tracker, `zlib` | trixie `1:1.3.dfsg+really1.3.1-1+deb13u1` (fixed); CVE-2026-85091 listed under resolved issues |
| `python:3.12-slim` index | `sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` (last pushed 2026-11-28; amd64 `sha256:4a68d3169325...`, arm64 `sha256:d85015f061f0...`), Python 3.12.16, Debian 13.8 |
| `zlib1g` installed in that base | `1:1.3.dfsg+really1.3.1-1+deb13u1` (the fixed version) |
| Trivy 0.76.2 on that index digest, HIGH and CRITICAL | 0 CRITICAL, 54 HIGH; no `zlib1g` finding; one finding has a Debian fix: `libzstd1`, CVE-2026-124851, fixed in `1.5.7+dfsg-1+deb13u1` |

R-1 is therefore closed for the base image. The published `0.6.1` images are unchanged (published digests and tags are never changed) and still carry the two zlib1g findings until a new tag is built. Whether to build one, under which tag and from which ref, is open; the base's remaining `libzstd1` fix is a reason to look again at the base just before that build.

### R-1 outcome: the 0.6.2 maintenance release (2026-11-29)

| Item | Value |
|---|---|
| Images | `ghcr.io/redevops-io/redevops-runtime:0.6.2` = index `sha256:7c3172de311aae30427aed60f95a35f29db66a9b429acff65faf707322066a2c`; `ghcr.io/redevops-io/redevops-projects:0.6.2` = index `sha256:19fbe5915b66c7500ff072c1883b10ec6ec64d761424ab08dd10741af85ba672` (amd64 and arm64) |
| Source | tag `v0.6.2`, commit `439df37e5e6afe6c27319f72fbe1dd7029a13e29`: the `v0.6.1` commit plus the base re-pin, the 0.6.1 PyPI dependency constraints and the rehearsal-script fix. Nothing else (the release workflow refuses any other change) |
| Published by | `oci-maintenance-release.yml` from `main`, approved through the `maintenance-release` environment by the owner; signed keyless by digest (index and each architecture manifest) under that workflow's identity; build-provenance attestation attached |
| Base | `python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` (pushed 2026-11-28); `zlib1g 1:1.3.dfsg+really1.3.1-1+deb13u1` |
| Equivalence with 0.6.1 | the installed Python packages are identical (25 and 26 lines); every file of the installed `agentic_os` package is byte-identical (checked by the workflow before anything was pushed) |
| 0.6.1 | `0.6.1` tags and digests unchanged; those images still carry the zlib1g findings |
| Scan (Trivy 0.76.2, same database, 2026-11-29) | 0.6.1: 55 HIGH, 0 CRITICAL; 0.6.2: 54 HIGH, 0 CRITICAL, in both images. Resolved: `zlib1g` CVE-2026-85091. New findings: none |

**Remaining, and why.** `libzstd1 1.5.7+dfsg-1`, `CVE-2026-124851` (HIGH): Debian trixie-security has `1.5.7+dfsg-1+deb13u1`, but `python:3.12-slim` (checked 2026-11-29 22:57 UTC, digest unchanged since 2026-11-28) does not carry it yet, so the 0.6.2 images do not either. It was the only fixable finding left; the build was not delayed for it. The other 53 HIGH findings in each image have no Debian fix (R-2). Next action: when the base ships the fixed `libzstd1`, decide on a further maintenance release the same way; until then the weekly base check (`base-image-zlib-check.yml` on `main`) is the reminder.

Evidence: the release run's summary, `~/qualification/oci-0.6.2-release-evidence/` (signatures, attestation, anonymous pull, smoke runs on both architectures, package comparison, scan comparison) and the local rehearsal of the unmodified script (`oci-0.6.2-rehearsal-tracked`); mirrored to `/Volumes/backup/oci-0.6.2-release-evidence-20261129/`.

## R-2: HIGH findings without an upstream fix

47 of the 49 HIGH findings per image have no fixed version in Debian 13 (`bsdutils`, `login`, `mount`, `util-linux`,
`libblkid1`, `libmount1`, `libsmartcols1`, `libuuid1`, `liblastlog2-2`, `libsqlite3-0`, `libacl1`, `libncursesw6`, `libtinfo6`,
`ncurses-base`, `ncurses-bin`, `libsystemd0`, `libudev1`, `perl-base`). They are the same in both images and both architectures
and are carried by the base. Nothing can be applied until Debian ships fixes; they are re-evaluated together with R-1.

## Change log

| Date | Change |
|---|---|
| 2026-11-13 | Record created; v0.6.1 release notes updated to the evaluate-and-publish wording; base checked, still unpatched |
| 2026-11-29 | Base re-checked: `python:3.12-slim` `sha256:5b5fe805...` carries the fixed zlib1g; no rebuild done |
| 2026-11-29 | 0.6.2 maintenance release published and verified: zlib1g resolved, libzstd1 remains (base not yet patched); see "R-1 outcome" |
