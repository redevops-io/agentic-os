# VibeXGen licensing decision register (Phase 0, 2026-12-01)

Engineering record, not legal advice. It says nothing is cleared. Each entry: question, options, recommendation, evidence, who decides, what it blocks. "Decided" below means the state of the desktop release line's `packaging/distribution-gate.json` as read on `release/0.6.0` at the 0.1.9 merge: every one of its 21 entries (D-LIC-1 to 18, pins-03, pins-04, pins-08) is recorded `DECIDED` in the gate data, the ones that name counsel through the owner-without-counsel record; a distribution build additionally needs the signatures the gate checks, which this register does not assume exist. The gate has no entry for VibeXGen yet; entries L-01 to L-03 and L-07 to L-09 would become new gate entries.

Standing facts the entries rest on:

* VibeXGen (the application repository, private) is **AGPL-3.0-or-later with the Commons Clause**, owner decision 2026-11-27; the core, the runtime contracts and the Projects UI repositories carry the same family licence files.
* No model weights and no ffmpeg are in any artefact today; the frozen editor excludes both and a smoke test enforces it.
* The Docker operator image installs Debian's GPL ffmpeg and says it is not to be published.
* The live-publisher repository `social-media` has a `pyproject` that says MIT and **no licence file**; the W3 notes say "no licence file".

## Register

### L-01 Source offer for AGPL + Commons Clause object code built from private repositories
* **Question.** If a desktop installer, a sidecar or an image built from the private VibeXGen repository is distributed, how is the Corresponding Source offered (AGPL section 6), and must the repository be public?
* **Options.** (a) Publish the repository (or only a product-source repository) and tag the exact commit; offer from the same release page (6(d)), as the desktop gate already decided for the core (D-LIC-12 option o, pins-04: the release commit must exist publicly). (b) Attach a source archive and a written offer to every release (6(a) or 6(b)); the repository stays private. (c) Distribute no object code: the Docker profile is built on the user's machine from a source archive, and the native sidecar waits.
* **Recommendation.** (b) for Phase 1 and (a) as the end state. A mechanism was prepared and dry-run (not published): `git archive` of the exact commit with a SHA-256 (18.9 MB for the 2026-11-27 commit), a hash-locked requirements file with the pinned git commits of the three runtime libraries (431 hash lines), and the build recipe, listed from the same generator that already writes `SOURCE-OFFER.md` for the main sidecar (`generate_source_offer.py` over the SBOM, `git-pins.json` and `third-party-sources.json`). **Do not publish the repository as it stands:** it holds a large body of audit and operational material (most of its size) that is not product source and must be separated first; the private `REUSE_MAP.md` gives the counts. A product-source repository or a filtered export is a precondition of (a).
* **Evidence.** The gate's D-LIC-12 and pins-04 entries; `packaging/SOURCE-OFFER.md` (a template); the application's `LICENSING.md` (its obligations table); the archive dry run.
* **Who decides.** Owner, with counsel as the gate names it. **Blocks.** Any distribution of a VibeXGen binary or image (Phase 1 published image, Phase 2). Does not block local builds and the developer `media` profile.

### L-02 The runtime extra (agentic_os) and its exact pin
* **Question.** May the VibeXGen operator or unified sidecar carry the AGPL + Commons Clause runtime, and pinned to what?
* **Options.** (a) Pin by full commit SHA to the qualified agentic-os release commit of the feature release, with the runtime-contracts tag that commit uses, in `pyproject` and in a hash-locked file, and move both together. (b) Keep today's pin (v0.4.30, `72184f9b...`). (c) Remove the dependency from the unified binary: the shared core serves the asset contract itself and only the Docker operator imports the runtime.
* **Recommendation.** (a), and (c) in the native sidecar (the asset contract and the lifecycle need no runtime import; the runtime's local-capability code is the only candidate to reuse and can be vendored by a pinned import). One reading in the family licence: one licensor, the same terms, so no inter-licence combination question between VibeXGen and the core (the application's own statement); the Commons Clause beside plain-AGPL siblings is D-LIC-3 (decided without counsel).
* **Evidence.** Pins disagree (`DEPENDENCIES.md` section 5): v0.4.30 pulls contracts v0.3.14; `release/0.6.0` uses v0.3.17; the integration branches use v0.3.18 and a discovery-runtime tag that does not exist. The application's `pyproject` explains why a commit and not a tag (the tag predates enforcement of `approval_required` at `/invoke`).
* **Who decides.** Owner (engineering and licence reading). **Blocks.** A reproducible Phase 1 build and every later gate.

### L-03 Commons Clause beside plain-AGPL parts in one VibeXGen distribution
* **Question.** D-LIC-3 for the desktop covers the core and its siblings. Does it extend to VibeXGen, `knowledge-frontier` (plain AGPL), the Projects UI (the repository's licence files are AGPL-3.0 with the Commons Clause file present; the hosting site reports AGPL-3.0), and Postiz (AGPL-3.0, a separate service)?
* **Options.** (a) Extend D-LIC-3 by an addendum naming VibeXGen. (b) Keep VibeXGen out of any binary that contains plain-AGPL code. (c) Counsel review first.
* **Recommendation.** (a) by addendum, because the unified binary does not contain `knowledge-frontier` (measured) and Postiz stays a separate service. **Who.** Owner and counsel. **Blocks.** Distribution.

### L-04 ffmpeg posture for the first release: user-supplied
* **Question.** What does the product do about ffmpeg now?
* **Options.** (a) The user supplies it; the app discovers it and checks it (path, version, `-L` licence report, an H.264 encoder that works, `drawtext`, `subtitles`) and says what is missing. (b) Bundle an LGPL build (L-05). (c) Download one at first run (needs a network component the launcher does not have).
* **Recommendation.** (a). Running a user's GPL ffmpeg as a separate program is the user's choice and a normal aggregation; the product must not recommend or ship a GPL build. Make the capability check a first-run screen and a hard gate before label-bearing exports.
* **Evidence (measured).** Homebrew's default `ffmpeg` (GPL v3) has **no `drawtext` and no `subtitles`**, so an ordinary Mac install cannot burn the AI label or the brand mark; the editor reports it, and the application's real-VibeXGen W3 test skips for that reason. The LGPL build made from the repository script has `drawtext` and passes the test.
* **Who.** Owner. **Blocks.** Nothing in Phase 1 (Docker builds its own); product copy about "works out of the box".

### L-05 Bundled LGPL ffmpeg (a separate investigation)
* **Question.** Can the installer carry an LGPL ffmpeg, and what must that distribution do?
* **What an LGPL distribution requires** (the application's `docs/FFMPEG.md` and the licence): configure without `--enable-gpl`, `--enable-nonfree` and, for LGPL-2.1, without `--enable-version3`; keep ffmpeg a separate executable or shared libraries the user can replace (no terms forbidding replacement or reverse engineering to debug it); ship the licence texts and notices (FFmpeg, FreeType, HarfBuzz, Fontconfig, FriBidi, libass, LAME, Opus, any libraries linked); offer the Corresponding Source of the **exact binary** (tarball, patches, configure line, build scripts) and of each LGPL library inside it, from the same place or by a three-year written offer; for LGPL-3 builds (BtbN's), also the installation-information terms.
* **Recipes per platform.** macOS: the repository's `build-lgpl.sh` (measured here: FFmpeg 9.1, 24.3 MB, 15 libraries to carry, +15.3 MB in the dmg; not relocatable, so a shippable build needs its own library set and a re-sign of every Mach-O). Linux: BtbN's `lgpl` and `lgpl-shared` archives (published, checksum-pinned in the application's CI) or the same script with OpenH264 development files (not exercised). Windows: BtbN's `win64-lgpl` (static or shared; published 83 to 179 MB archives). A distribution built by BtbN is third-party: the obligations are for exactly that binary.
* **H.264 and AAC patents.** A copyright licence grants none. macOS VideoToolbox and Windows Media Foundation use the operating system's encoder. Cisco's OpenH264 grant covers Cisco's own downloaded binary, not one we compile or embed. FFmpeg's native AAC encoder is not covered by anything here. For counsel.
* **Options.** (a) defer; (b) bundle per platform with the above; (c) a signed component download. **Recommendation.** (a) for the first feature release; run the investigation to a measured Windows and Linux result in CI before deciding (the sizes are in `PACKAGING_COSTS.md`). **Who.** Owner and counsel. **Blocks.** Only the bundle.

### L-06 Model licences
* **Question.** Which models may the product name, default to, or let a user connect, and what does it record?
* **Facts.** None is bundled. Default research image model (Qwen-Image-2.1 with Lightning): Qwen Research Licence, non-commercial: never a default. Video: Open-Sora v2 code is Apache-2.0 but its video autoencoder carries a Tencent community licence (territory terms unverified); LTX-2.x community licence (revenue threshold); MiniMax H3 excludes the US, EU, UK and South Korea (the app refuses to start it without a territory statement); HunyuanImage 3.0 excludes the EU, UK and South Korea. Commercially usable candidates (Qwen-Image-2512, FLUX.2 klein 4B, Z-Image-Turbo, GLM-Image) are listed and **not measured**. FLUX.2 klein 9B and dev are non-commercial, SD 3.5 is free under US$1M revenue; these were accepted by the owner for internal use on 2026-10-26.
* **Options.** (a) No model named in the product; a user-supplied backend with the existing licence gate; (b) one commercially usable default after it is run and measured; (c) hosted providers only.
* **Recommendation.** (a) for the first feature release, plus recording in every generated asset's provenance the model name, revision and licence identifier and the gate that was accepted. About-page text: owner decision in the style of D-LIC-10. **Who.** Owner (counsel for commercial redistribution of outputs). **Blocks.** A default model and any "includes image generation" claim.

### L-07 Third-party notices, SBOM and per-item evidence for a new binary
* **Question.** What must accompany the VibeXGen binary?
* **Recommendation.** The same mechanism as the main sidecar: a CycloneDX SBOM per operating system from the built artefact, the generated third-party notices (the application has `notices.py` and `third_party_notices.py`; their lists differ from the resolved versions, so generate per build), a hash-locked wheelhouse (`--require-hashes`), the unexercised-components rule (D-LIC-17: for example `cryptography` and `opentelemetry-api` must be shown to be used or excluded), and an extension of pins-08 (the Microsoft runtime DLLs again in a second frozen directory). **Who.** Owner. **Blocks.** Distribution.

### L-08 Signing identity for a second binary
* **Question.** Which identity and entitlements sign a second Mach-O, `.exe` and ELF?
* **Facts.** macOS signing is inside-out with the sidecar on `--options runtime` and one entitlement (`disable-library-validation`) with exit criteria; the script asserts two entries in `Contents/MacOS` and no other executable; Windows roles are assigned by file name; the authorization scope file pins the script's hash. A PyInstaller onefile unpacks and loads its own libraries, so the same entitlement question is asked again.
* **Options.** (a) The same Developer ID and Azure identities, a new role, a re-issued authorization scope (the owner's SSH release key stays the owner's); (b) in-process mounting (no second binary, L-02/plan decision N2).
* **Recommendation.** Decide architecture first; if a second binary, (a). Nothing is signed in Phase 0. **Who.** Owner. **Blocks.** Phase 2 distribution.

### L-09 Docker image publication
* **Question.** Can a VibeXGen operator image be published (GHCR, the `media` profile)?
* **Facts.** It contains AGPL+CC code (L-01) and Debian's GPL ffmpeg, which its Dockerfile says not to publish. A host's ffmpeg cannot be mounted into a Linux container from macOS or Windows.
* **Options.** (a) **No distribution:** the `media` profile builds the image on the user's machine from a source archive (Debian's ffmpeg is then obtained by the user's own `apt`), as the development and qualification environment; (b) publish an image with an LGPL ffmpeg and the L-05 obligations; (c) publish without ffmpeg and require a user-built layer.
* **Recommendation.** (a) for Phase 1; (b) later. Publication follows the existing private-OCI staging rules (cosign, SBOM, attestation; `image.source` never set) and L-01. **Who.** Owner. **Blocks.** Any published image.

### L-10 Trademark and branding
* **Question.** What may the product put on user content and say about third parties?
* **Facts.** The exporter can burn a mark ("by vibexgen.io" or "by redevops.io") into the user's media (a watermark), default "by vibexgen.io"; the owner of the marks and any registration were not examined. FFmpeg, Postiz, Twenty, TikTok, YouTube, Meta/Instagram, Qwen, FLUX are third-party names; platform branding rules were not read.
* **Options.** Default off for the user's own media with an opt-in; keep the default for the project's own content only; nominative use only for third-party names with a "not affiliated" line. **Recommendation.** Default **off** in the desktop product (the AI label is a different thing and stays mandatory for AI-made files); the owner records who holds the marks. **Who.** Owner (counsel). **Blocks.** About text and store listing.

### L-11 The `social-media` repository (the live publisher)
* **Question.** What may be reused from it?
* **Facts.** Its metadata says MIT, no licence file exists, and `/publish` posts with no authentication from environment tokens. The W3 notes record that no test and no product path may call it.
* **Recommendation.** Reuse its **structure** only: the module split (config, one module per platform, generation, a thin service) and its provider list as a design reference for new boundary adapters. Copy no code until the owner records its licence (the owner is the sole author on the evidence read; confirm). **Who.** Owner. **Blocks.** Direct TikTok and YouTube adapters.

### L-12 Fonts
* **Recommendation.** Bundle one open font (DejaVu Sans Bold or an OFL font) for the label and mark, with its notice, so the label is identical on every OS; keep `VIBEXGEN_FONT`. **Who.** Owner. **Blocks.** A deterministic label verification (plan WP1.2).

### L-13 Reusing the "Story Runtime" and scene-graph work
* **Facts.** It lives in a repository licensed MIT (`ffmpeg-mcp-aws`), on unmerged branches; the production-only incremental-edit layer is **not in git** at all; the blog article's scene-graph claim is not backed by anything recoverable (section on the benchmark in `REUSE_MAP.md`).
* **Options.** Vendor the pure core into the application after the split PRs land; or leave it. **Recommendation.** Do not vendor or advertise it in the first feature release; never describe incremental editing as a shipped capability until the recovered code and a test exist. A relicence of MIT code into AGPL+CC needs the contributors listed. **Who.** Owner. **Blocks.** Any "edit one scene and keep the rest" claim.

### L-14 Platform terms and AI-content marking
* **Question.** What do TikTok, YouTube, Meta, LinkedIn and X require for API publishing and for AI-generated content, and which laws apply to marking it?
* **Facts.** The W3 rules file marks every platform figure `unverified` and the notes record that none of the provider terms were read; the product burns a visible label and does not set the platforms' own disclosure toggles; machine-readable marking (for example C2PA) is not implemented. Obligations on synthetic-media marking differ by jurisdiction.
* **Recommendation.** Read the terms and the rules before any direct adapter ships; add a machine-readable provenance mark as a plan item; counsel on jurisdictional marking. **Who.** Owner and counsel. **Blocks.** Direct publishers, "compliant" wording.

### L-15 Postiz and other separate services
* Postiz is AGPL-3.0 and is called as a separate service, never bundled, as the W3 notes and `PROVIDER_RESTRICTIONS.md` say; the `content` profile pins its image by digest. No change; recorded so the register is complete. **Blocks.** Nothing.

## Summary of what the owner must decide
L-01 source offer and which repository (blocks distribution), L-02 the pin (blocks Phase 1 reproducibility), L-03 the D-LIC-3 addendum, L-04 and L-05 ffmpeg, L-06 models, L-07 notices and SBOM, L-08 the second binary and its signing, L-09 the image, L-10 the default watermark, L-11 the licence of `social-media`, L-12 the font, L-13 the Story Runtime claim, L-14 platform terms and marking.
