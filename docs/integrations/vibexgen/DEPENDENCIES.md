# VibeXGen dependency inventory (Phase 0, 2026-12-01)

Read from throwaway environments, not guessed: `pip-licenses` in two virtualenvs (core, and core plus the runtime extra), `uv pip compile --python-platform` for the three desktop platforms, `license-checker` on the UI's production tree, the published 0.1.8 macOS SBOM, and the frozen results of `PACKAGING_COSTS.md`. Licence strings are **as the packages declare them**; nothing here is a legal reading. Versions are what resolved on 2026-11-30.

Flags: **[GPL]** GPL-family, **[LGPL]**, **[AGPL]**, **[CC]** Commons Clause, **[MPL]**.

## 1. Runtime Python packages of the editor (the `vibexgen` door)

21 packages resolve on every desktop platform (macOS arm64, Windows x64, Linux x86-64: the same names and versions; the platform wheels differ for `pydantic-core` and `psutil`).

| Package | Version | Declared licence | Notes |
|---|---|---|---|
| fastapi | 0.165.0 | MIT | the shipped 0.1.8 sidecar has 0.141.1 |
| starlette | 1.10.0 | BSD-3-Clause | shipped sidecar: 1.6.0 |
| uvicorn | 0.55.0 | BSD-3-Clause | shipped: 0.53.0 (the application's own generated notices file lists 0.54.0, so it is regenerated per build) |
| pydantic / pydantic-core | 2.14.4 / 2.50.5 | MIT | C extension (Rust), per platform; shipped: 2.13.5 / 2.46.5 |
| httpx, httpcore, h11, anyio, idna, certifi | 0.29.0, 1.0.9, 0.16.0, 4.16.0, 3.20, 2026.11.20 | BSD-3, BSD-3, MIT, MIT, BSD-3, **[MPL]** MPL-2.0 (`certifi`) | `certifi` is MPL-2.0: unmodified, source named in the notices; already a decided item in the desktop gate (D-LIC-4) |
| click, typing-extensions, typing-inspection, annotated-types, annotated-doc | 8.5.1, 4.16.0, 0.4.5, 0.8.0, 0.0.7 | BSD-3, PSF-2.0, MIT, MIT, MIT | |
| **psutil** | 7.2.2 | BSD-3-Clause | C extension per platform (memory guard reads free memory). **Not** in the shipped sidecar |
| **python-multipart** | 0.0.34 | Apache-2.0 | uploads. **Not** in the shipped sidecar |
| **opentelemetry-api** | 1.45.2 | Apache-2.0 | arrives through FastAPI 0.165. Not in the shipped sidecar |

CPython 3.12 (PSF-2.0) comes with the freeze; the application requires Python 3.11 or later.

## 2. The operator door: the runtime extra

`pip install ".[runtime]"` brings the ReDevOps runtime pinned to a **commit** (`72184f9b...`, which is v0.4.30, as the application pins it today) and, through it:

| Package | Version | Declared licence | Notes |
|---|---|---|---|
| agentic-os | 0.4.30 | **[AGPL] [CC]** AGPL-3.0-or-later WITH Commons-Clause | the operator SDK, the app kit; 363 of its modules end up in a frozen operator |
| runtime-contracts | 0.3.14 (git `80e727d`) | **[AGPL] [CC]** | the desktop release line pins v0.3.17; the integration branches pin v0.3.18. Three different pins in three places (section 5) |
| discovery-runtime | 0.1.19 (git `b49f66c`) | **[AGPL] [CC]** | in the frozen operator (8 modules) |
| knowledge-frontier | 0.2.0 (git `057258a`) | **[AGPL]** plain AGPL-3.0-or-later, no Commons Clause | installed but **not** pulled into the frozen operator; the desktop gate removed it from the main sidecar (D-LIC-14) |
| cryptography | 50.0.2 | Apache-2.0 OR BSD-3-Clause | OpenSSL linked in; 9.9 MB of the frozen operator |
| cffi / pycparser | 2.1.1 / 3.12 | MIT-0 / BSD-3 | |
| PyYAML | 6.0.4 | MIT | |

Without the extra the application is the editor only. Whether the unified binary may carry the extra is licence decision L-02 in `LICENSING_REGISTER.md`.

## 3. Build-time and test-time (not shipped, but they shape the artefact)

| Tool | Version | Licence | Notes |
|---|---|---|---|
| PyInstaller | 6.22.3 | GPL-2.0-or-later **with the Bootloader Exception** **[GPL]** | the bootloader is in the shipped binary; the exception permits any licence for the frozen app. Already a decided item for the main sidecar (D-LIC-6) |
| pyinstaller-hooks-contrib | 2026.10 | Apache-2.0; GPL-2.0 (some hooks) | |
| altgraph, macholib | 0.17.5, 1.16.4 | MIT | macOS builds |
| setuptools, packaging | 84.2.1, 26.4 | MIT, Apache-2.0 OR BSD-2 | the main sidecar excludes setuptools (D-LIC-17); the editor spec does not need to |
| pip-licenses, prettytable, wcwidth | 5.5.5, 3.19.0, 0.9.5 | MIT, BSD-3, MIT | inventory only |
| Node | 22 in CI (24.22.3 here) | MIT | UI build |
| imageio-ffmpeg | extra only | its wheel carries a **GPL** ffmpeg **[GPL]** | `dev` and `bundled-ffmpeg` extras only; the desktop spec excludes it and its smoke test fails if any ffmpeg is in the bundle |
| pytest, Pillow | dev | MIT, HPND | tests |

## 4. The editor UI (built into 0.5 MB of static files)

Production dependencies resolve to **141 packages** by `license-checker` (MIT 121, ISC 14, Apache-2.0 3, BSD-3-Clause 2, plus the project itself, which declares nothing): React 18.3, `@xyflow/react` 12 (React Flow, MIT) and its d3 modules (ISC), Radix UI primitives, `lucide-react` (ISC), `class-variance-authority` and `ts-interface-checker` and `didyoumean` (Apache-2.0), Tailwind (build time). The build output is hash-named JavaScript (469 kB, 152 kB gzipped) and CSS (37 kB). The rAIls Apps UI (a separate public repository) uses React 18 only and no component library, so the editor does not share a component base with it today.

## 5. Pins that do not agree (a Phase 1 blocker, found by installing)

| Where | runtime-contracts | discovery-runtime | knowledge-frontier |
|---|---|---|---|
| the application's runtime extra (agentic-os at v0.4.30) | v0.3.14 (git `80e727d`) | v0.1.19 | v0.2.0 |
| agentic-os `main` | v0.3.14 | v0.1.19 | v0.2.0 |
| agentic-os `release/0.6.0` (desktop 0.1.9) | v0.3.17 | v0.1.21 | v0.2.1 |
| the W3 and integration branches | v0.3.18 | **v0.1.22, which does not exist as a tag on the public repository** (its tags run to v0.1.21 on the 0.1 line) | v0.2.1 |

Installing the W3 branch as written fails (`couldn't find remote ref refs/tags/v0.1.22`); the W3 tests were run here with the three libraries installed without dependency resolution (contracts v0.3.18, discovery v0.1.21). The pin has to be resolved before the integration stack can be qualified or released.

## 6. ffmpeg, per platform

VibeXGen runs ffmpeg as a **separate program** (it never links it). It needs these filters: `drawtext` and `subtitles` (brand mark, titles, the burned AI label), plus the usual scale, pad, crop, fade, xfade, concat, setpts, atempo, amix and similar; and an H.264 encoder from this list, tried in order and tested on 0.1 s of video before use: `libx264`, `h264_videotoolbox`, `h264_mf`, `libopenh264`. Writes H.264 and AAC in MP4, MP3, WAV, PNG.

| Platform | Typical user-supplied ffmpeg | H.264 encoder | `drawtext` | Notes |
|---|---|---|---|---|
| macOS | Homebrew `ffmpeg` (**GPL**, libx264, VideoToolbox): measured to **lack `drawtext` and `subtitles`** on this machine | libx264 or VideoToolbox | **no** | `ffmpeg-full` is a separate keg-only formula (not run); the LGPL build from the repository script has it |
| Windows | a user-installed build (Gyan, BtbN, others) | `h264_mf` (Media Foundation; absent on N editions without the Media Feature Pack), `libx264` in GPL builds, `libopenh264` | build-dependent | system fonts at `C:\Windows\Fonts` |
| Linux | the distribution's `ffmpeg` package | `libx264` (Debian's build is GPL, as the repository's Dockerfile says; other distributions were not checked) or `libopenh264` | usually yes (distribution builds enable FreeType) | needs a font (DejaVu or Liberation) in the usual directories, or `VIBEXGEN_FONT` |

Discovery order today: `VIBEXGEN_FFMPEG`, an `ffmpeg` beside a frozen sidecar, `ffmpeg` on `PATH`, then `imageio-ffmpeg` if installed. The editor opens and reports what is missing; a request that needs a missing feature says how to provide it.

Libraries of an LGPL build and their licences (from the repository's own FFmpeg notes, and the 23 libraries the measured build linked): FFmpeg libraries LGPL-2.1+ (LGPL-3 for BtbN's builds), FreeType (FTL or GPL-2), HarfBuzz (MIT), Fontconfig (MIT-like), FriBidi (LGPL-2.1+), libass (ISC), LAME (LGPL-2+), Opus (BSD-3), GLib (LGPL-2.1+), mpg123 (LGPL-2.1), pcre2 (BSD), libpng (libpng licence), xz (public domain/0BSD), plus system frameworks on macOS.

## 7. Fonts

No font is bundled. The label and brand mark use the first font found in the operating system's usual places: Helvetica or Arial on macOS, Arial or Segoe UI on Windows, DejaVu, Liberation or FreeSans on Linux, or `VIBEXGEN_FONT`. So the same label renders differently per OS and fails on a Linux machine with none of them. A bundled open font (DejaVu Sans Bold, Bitstream Vera licence; or an OFL font) would make the burned label identical everywhere and costs well under 1 MB (decision L-12).

## 8. Models and weights

None is bundled and none is required. Backends are configured by environment: a local server (mlx-serve, Apple Silicon), a private-network GPU cluster, a hosted provider (fal.ai), a language model for planning. Licences of the models people connect are recorded in `LICENSING_REGISTER.md` (L-06): the default research image model is non-commercial; the commercially usable alternatives are listed but not measured.

## 9. What each addition puts in a signed installer

| Addition | macOS arm64 (measured) | Linux arm64 (measured) | Windows | New things to notice, sign and offer source for |
|---|---|---|---|---|
| Editor sidecar, onefile | +16.7 MB dmg | 17.9 MB binary | not measured | one more Mach-O / `.exe` / ELF; the application's AGPL+CC source; PyInstaller bootloader notice; 20 third-party notices |
| Unified sidecar (editor and operator), onefile | +23.8 MB | 26.7 MB | not measured | the above plus `agentic_os` (subset), `runtime-contracts`, `discovery-runtime`, `cryptography` (OpenSSL), PyYAML |
| An LGPL ffmpeg | +15.3 MB (non-relocatable measured build) | not built | not built | a third-party program and about 15 libraries to sign on macOS, their notices, the corresponding source of the exact binary and each LGPL library, the build recipe |
| A bundled font | under 1 MB (computed) | same | same | a font licence notice |
| In-process mounting into the existing sidecar instead of a second binary | about +0.5 MB (computed, not built) | same | same | no new binary to sign; `psutil`, `python-multipart`, `opentelemetry-api` added to the hash-locked wheelhouse and the SBOM |

## 10. Docker (the `media` profile and the existing operator image)

The repository has two Dockerfiles for the operator. Base `python:3.12-slim-bookworm`; installs Debian's `ffmpeg` (**GPL**) and `fonts-dejavu-core`, `git` only to fetch the runtime extra; runs as a non-root user; port 8250. The Dockerfile itself says the image must not be published without meeting the GPL's terms for that ffmpeg. The Compose profiles of the existing Apps screen pin third-party images by digest (Postiz, Twenty, Metabase); a VibeXGen image would be the first first-party one in the `content` or a new `media` profile.
