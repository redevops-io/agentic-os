<!-- TEMPLATE-ONLY:BEGIN
Template of the SOURCE-OFFER.md that every build ships in its Licenses folder (next to LICENSE, LICENSING.md and
THIRD_PARTY_NOTICES.txt). Everything between TEMPLATE-ONLY:BEGIN and TEMPLATE-ONLY:END is removed from the generated file.

How the file is produced: packaging/notices/build-licenses.sh runs
  python3 -I packaging/sbom/generate_source_offer.py --sbom <SBOM of the built sidecar> --platform <macos|windows|linux>
      --out packaging/notices/out/SOURCE-OFFER.md [--build-manifest packaging/dist/build-manifest.json]
      [--flavour mas] [--host-packages auto (Linux)]
and packaging/notices/stage_licenses.py stages the result with the other licence files (LICENSES-MANIFEST.json lists it).

Inputs: the SBOM of the built artifact, packaging/git-pins.json (first-party tags/commits), packaging/ui-bundle-source.json,
packaging/source-offer/third-party-sources.json (upstream sdist / crate / tarball URLs and hashes; refresh with
packaging/tools/collect_source_refs.py) and packaging/source-offer/installer-components.json (files the installer tools
add: NSIS and WiX on Windows; what the Linux bundlers add and this file does not list).

Wording rule: the APPROVED markers are replaced by the exact bytes of the owner-approved texts in docs/legal/approved/, and only
when their sha256 matches the slot_texts entry of packaging/distribution-gate.json; the generator refuses otherwise. No other
legal wording is written here: everything else is a generated fact (names, versions, places, hashes). The generator also refuses
to write a file that still contains a bracketed placeholder or an unfilled marker.
TEMPLATE-ONLY:END -->
# Source code of <!-- GENERATED:product -->

## Source offer

<!-- APPROVED:LEGAL.SOURCE_OFFER -->

<!-- GENERATED:approved-text-facts -->

## Licence

<!-- APPROVED:LEGAL.LICENCE_STATEMENT -->

## Build identity

<!-- GENERATED:build-inputs -->

## 1. First-party code (corresponding source)

<!-- GENERATED:first-party -->

## 2. Third-party components shipped inside the sidecar and the launcher

The declared licences below come from package metadata; they are listed, not verified.

<!-- GENERATED:third-party -->

## 3. Parts added by the installer tools

<!-- GENERATED:installer -->

## 4. Shipped components for which no corresponding source is named in this file

<!-- GENERATED:no-source -->

## 5. Rebuilding from the pinned inputs

1. `git clone https://github.com/redevops-io/agentic-os && git checkout <!-- GENERATED:commit -->`
2. Toolchain: the versions in `packaging/toolchain.env` of that commit (CPython, PyInstaller, Rust, tauri-cli, uv).
3. <!-- GENERATED:rebuild --> (Python wheels are installed with `--require-hashes`, the launcher is built with `cargo --locked`).
4. `./packaging/build-sbom.sh` regenerates and verifies the component list; `./packaging/verify-reproducible.sh`
   reports which outputs are byte-identical across two clean builds.
