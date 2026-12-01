# VibeXGen packaging costs: measured (Phase 0, 2026-12-01)

Everything in sections 1 to 4 was **built and measured on one Apple Silicon Mac** (macOS, arm64) in throwaway directories with `env -i`. Nothing was signed, notarized, uploaded or published; no release file was touched. Section 5 says what could not be measured here and exactly what a CI run must record. Where a number is computed rather than measured it says so.

## 0. Method and what the numbers mean

| | |
|---|---|
| Source frozen | the VibeXGen application repository (private), `main` at the 2026-11-27 merge of the licensing PR (clean clone), built exactly as its `desktop-sidecar` workflow builds it: Node 22-class UI build, PyInstaller 6.22.3, CPython 3.12.15, spec unchanged |
| Variants built | (a) the existing spec, **onedir** (editor only); (b) the same spec as **onefile**; (c) the **operator** door (needs the AGPL + Commons Clause runtime extra, pinned to the commit the application pins today), onedir and onefile; (d) one **unified** onefile that starts either door (`serve` by default, `operator` as the first argument). (c) and (d) used throwaway specs outside the repository |
| Baseline | the published `Agentic.Apps.R0-prime_0.1.8_aarch64.dmg` from release `r0prime-v0.1.9` (a prerelease), sha256 `4dfc997614d81ed1a0757f14ea04f17a646ac5a321c35101cf1709143cb3d388` (verified), 43,541,376 bytes, UDZO, contains `agentic-r0prime` (10.0 MB) and `redevops-sidecar` (40.7 MB) in `Contents/MacOS` |
| Variant dmgs | the baseline `.app` was copied out of the read-only mounted image, the variant binary added (onefile: `Contents/MacOS`; onedir: `Contents/Resources`), and `hdiutil create -format UDZO -fs HFS+` run in a scratch directory. Unsigned. The signing script's rule that `Contents/MacOS` holds exactly two entries was **not** applied (it is a release file and was not touched): a real second binary changes that rule |
| Method bias | repacking the unmodified baseline gave **44,910,171** bytes, 1,368,795 more than the published image (signature data, compression settings). All deltas below are against this repack, not against the published file |
| Startup | time from `exec` to the first `GET /health` answering 200, 6 to 8 runs each, warm file cache, a fresh empty data directory each run, loopback, on a free port. Unsigned, so **no Gatekeeper first-launch scan**; cold-after-reboot start was not measured |

## 1. Frozen sidecar sizes (macOS arm64, measured)

| Variant | What it can do | On disk | Startup median | Resident memory after start |
|---|---|---|---|---|
| Editor, **onedir** (as the repository builds it today) | the editor and its API; no operator door | 30 MiB directory (a 6.7 MB launcher plus 24 MB `_internal`) | 0.198 s | 62 to 63 MB |
| Editor, **onefile** | the same | **16,787,072 bytes** | 0.425 s (first run 0.535 s) | about 65 MB |
| Operator, onedir | the `visual.*` operator and the asset download route, the runtime extra frozen in (363 `agentic_os` modules; `knowledge_frontier` not pulled in) | 45 MiB | 0.360 s | about 73 MB |
| Operator, **onefile** | the same | **23,939,952 bytes** | 0.647 s (first run 0.884 s) | about 75 MB |
| **Unified**, onefile | editor by default, operator with the first argument `operator` | **23,939,808 bytes** | 0.454 s (editor mode) | about 65 MB |

Findings from running the frozen result:

* The frozen editor starts and serves its UI with **no ffmpeg anywhere on the machine** (it says what is missing). The repository's own `smoke.py` passed against the onedir build (6 of 6 checks).
* The frozen operator started, registered its manifest, answered `/health` and `/capabilities`, and refused an unauthenticated `GET /assets/<id>/download` (401). It **listens on 0.0.0.0** (a firewall prompt on Windows and macOS, a LAN exposure in a desktop setting) and warns that approval replay protection is per process (`AGENTIC_OS_REPLAY_DB` unset): both must change for the native sidecar.
* Biggest items inside the operator build: CPython shared library 17 MB, `cryptography` 9.9 MB (OpenSSL linked in; pulled in by the runtime extra only), `pydantic_core` 4.3 MB, the `agentic_os` data files 1.3 MB, the application's own package 0.75 MB.
* Onefile unpacks to a temporary directory on every start: that is the extra 0.2 to 0.3 s, and the reason onefile needs a writable temp area and can attract antivirus scans on Windows (not measured here).

## 2. Delta to the signed macOS dmg (measured; unsigned variants)

Baseline for the deltas: the repack, 44,910,171 bytes. "Projected" adds the delta to the published 43,541,376 bytes and is **an estimate of a signed dmg, not a measurement of one**.

| Variant added to the app | dmg bytes | Delta | Delta as % of baseline | Projected signed dmg |
|---|---|---|---|---|
| none (repack of the baseline) | 44,910,171 | 0 | 0 | 43.5 MB (the published file) |
| editor, onefile | 61,633,279 | **+16,723,108** (16.7 MB) | +37.2% | about 60.3 MB |
| editor, onedir | 62,441,567 | +17,531,396 (17.5 MB) | +39.0% | about 61.1 MB |
| operator, onefile | 68,745,962 | +23,835,791 (23.8 MB) | +53.1% | about 67.4 MB |
| operator, onedir | 69,968,948 | +25,058,777 (25.1 MB) | +55.8% | about 68.6 MB |
| editor and operator as **two** onefiles | 85,470,590 | +40,560,419 (40.6 MB) | +90.3% | about 84.1 MB |
| **unified** onefile (both doors, one binary) | 68,745,786 | **+23,835,615** (23.8 MB) | +53.1% | about 67.4 MB |
| unified onefile **plus** an LGPL ffmpeg (section 3) | 84,053,651 | +39,143,480 (39.1 MB) | +87.2% | about 82.7 MB |

The `.app` itself (uncompressed) is 51,152 KB for the baseline; 74,532 KB with the unified onefile; 104,792 KB with the unified onefile and the LGPL ffmpeg.

Reading: the second binary costs about the size of the whole existing sidecar and more than half of the dmg again. Two separate binaries cost 17 MB more than one unified binary, because each carries its own CPython and the same pydantic and web-framework closure. The shipped sidecar's own SBOM already lists FastAPI, uvicorn, starlette, pydantic, httpx and `cryptography`, and does **not** list `psutil`, `python-multipart` or `opentelemetry-api` (read from the published `sbom-macos-arm64.cdx.json`, 426 components).

**Computed, not built: the in-process alternative.** Putting the shared core inside the existing sidecar (no second binary) would add the application package (about 0.28 MB gzipped, 1.1 MB raw), its built UI (0.5 MB raw), `psutil` (0.11 MB gzipped), `python-multipart` (0.03 MB) and `opentelemetry-api` (0.04 MB): **roughly 0.5 MB compressed**. It was not built into the real sidecar (that needs the hash-locked wheelhouse of the release line), so treat it as an estimate. Its versions would also have to work with the sidecar's locked versions (FastAPI 0.141.1 there, 0.165.0 here).

## 3. ffmpeg (measured for macOS arm64; the user-supplied default and an LGPL build)

| Fact | Result |
|---|---|
| The ffmpeg a Mac user gets from `brew install ffmpeg` (9.0.2 here) | **GPL v3** (`--enable-gpl --enable-version3 --enable-libx264`), VideoToolbox present, and **no `drawtext` and no `subtitles` filter**: text on video, the brand mark and the burned AI label are unavailable. `brew info` lists a separate `ffmpeg-full` formula (keg-only) as the heavier build; whether it has `drawtext` was not run |
| An LGPL build made with the repository's `build-lgpl.sh` (FFmpeg 9.1 from its checksummed tarball, `--disable-gpl --disable-nonfree`, FreeType, HarfBuzz, Fontconfig, FriBidi, libass, LAME, Opus, VideoToolbox, AudioToolbox) | reports "GNU Lesser General Public License"; H.264 encoders `h264_videotoolbox` (and `h264_vulkan`), no `libx264`; AAC native and `aac_at`; has `drawtext` |
| Size of that build | `ffmpeg` 24.3 MB (`ffprobe` the same, not needed); 12.0 MB gzipped alone |
| Is it shippable as built | **No.** It links 23 Homebrew libraries by absolute path (including libxcb and libX11, which a bundle should configure away). With those 16 non-X libraries copied beside it the bundle is 15.3 MB gzipped / about 32 MB raw, and the dmg grew by **15.3 MB** (table above). Relocating the libraries, re-signing every Mach-O and shipping their corresponding source were not done |
| Real use of the LGPL build | the application's W3 cross-app test that runs the **real operator handlers with a real ffmpeg** (generate with the fake image backend, export for Instagram with the label burned, hash the bytes, approve through the publishing path against a simulated Postiz) passed 9 of 9 with this build on `PATH`; with Homebrew's ffmpeg the same test **skips** because `drawtext` is missing |

## 4. Linux arm64 (measured in a Debian 12 container with CPython 3.12, linux/arm64)

| Variant | Size |
|---|---|
| Editor onedir | 39,472,550 bytes (17,923,194 bytes as a gzipped tar) |
| Editor onefile | 17,922,344 bytes |
| Unified onefile | 26,697,456 bytes |

For scale, the published 0.1.8 Linux arm64 artefacts are an AppImage of 125,811,208 bytes and a `.deb` of 51,863,878 bytes; the unified onefile is 51% of the `.deb`. Not measured: the installers themselves (a `.deb` or AppImage with the binary added), startup under a real desktop session, and x86-64.

## 5. What could not be measured here, and what a CI run must record

| Item | Why not here | What CI must record |
|---|---|---|
| **Windows** x64 (and arm64): sidecar size, installer growth, startup, the Microsoft runtime DLL copies, antivirus and SmartScreen behaviour of a PyInstaller onefile, Media Foundation H.264 availability | no Windows machine or VM was used | on `windows-latest` and a clean Windows 11 VM: onedir and onefile sizes; MSI and NSIS size with the binary added (the published ones are 336,920,576 and 339,433,024 bytes); `/health` time from a cold start; `ffmpeg -encoders` and an encode self-test with and without the Media Feature Pack (N editions); Defender scan result; the DLL list of the frozen directory against the existing pins-08 decision |
| **Linux x86-64** and the real `.deb` / AppImage growth | only arm64 in a container | the same numbers on `ubuntu-latest` and on an x86-64 container; installer sizes with the binary added (published: AppImage 132,999,672, deb 57,369,062) |
| **macOS signed and notarized** dmg | nothing may be signed or published in Phase 0 | the signed, notarized dmg size with the second binary, the entitlement it needs, and the notarization result (the signing script rejects a third entry in `Contents/MacOS` today) |
| The **existing `desktop-sidecar` workflow** | it uploads no artifact (the run API lists 0 artifacts on its latest runs) and its log prints no sizes, so there is **no CI size data to report**. It passed on all three operating systems on 2026-11-27 (job times: macOS 78 s, Linux 47 s, Windows 125 s) | add a step that prints `du` / `ls -l` of the frozen result and the onefile variant and the tarball size, and the startup time from `smoke.py`; upload nothing |
| Cold start after reboot, first launch after download (quarantine) | needs a signed, downloaded app | wall time from "open" in the launcher to the editor answering, on each OS |
| LGPL ffmpeg for Windows and Linux | no build here | the published third-party archives (BtbN, `master` tag `latest`): `linux64-lgpl` 59.0 MB, `linuxarm64-lgpl` 50.8 MB, `win64-lgpl` 179.5 MB static or 83.2 MB shared, `winarm64-lgpl` 126.9 MB static or 59.6 MB shared are archives of three programs each, so they overstate the cost of `ffmpeg` alone; CI must extract and size the one binary and its libraries, and record the build's configure line and licence report |
| Memory under a real render, GPU back ends, long jobs | the measurements above are an idle server | peak resident set and wall time for a 10 s 1080p export and a 60 s one, per OS and encoder |

## 6. Reproducing

All of it is a throwaway: a clean clone, `npm ci && npm run build` in `ui/`, a Python 3.12 virtualenv with the package and PyInstaller 6.22.3, `pyinstaller --clean --noconfirm packaging/desktop/vibexgen-sidecar.spec`, the same with a one-line spec change (`EXE(pyz, a.scripts, a.binaries, a.datas, [], ...)`) for onefile, and `hdiutil create -srcfolder <stage> -format UDZO -fs HFS+` for the dmgs. The raw outputs, logs and scripts are kept in a private workspace, not in this repository.
