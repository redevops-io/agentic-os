#!/usr/bin/env bash
# Build the Licenses folder (THIRD_PARTY_NOTICES.txt, NOTICES_MISSING.*, product licence files) from the
# SBOM of the BUILT sidecar archive (pass 1) and stage it where the launcher bundle and the sidecar spec expect it
# (deploy/launcher/src-tauri/licenses). Wraps packaging/notices/build-licenses.sh (agent `licences`).
#
# Order of a full build (packaging/build-all.sh does this):
#   build-wheelhouse.sh -> build-sidecar.sh (pass 1) -> build-notices.sh -> build-sidecar.sh (pass 2, embeds Licenses:
#   REDEVOPS_LICENSES_DIR) -> stage-sidecar.sh -> build-launcher.sh (tauri-build needs licenses/ to exist) -> build-sbom.sh
# The component list does not change between sidecar pass 1 and 2 (only the embedded Licenses data files do).
#
# NOTICES_EXCLUDE (default: knowledge-frontier, excluded from the frozen sidecar: decision D-LIC-14) is passed
# to the generator. Needs network for `cargo fetch --locked` (crate sources for the licence texts).
set -euo pipefail
. "$(dirname "$0")/common.sh"
DIST="$PK/dist"; WH="$PK/wheelhouse"
TRIPLE="$(host_triple)"          # the real target of this build (common.sh), as build-launcher.sh and stage-sidecar.sh use
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
EXE=""; if [ "$OS" = windows ]; then EXE=".exe"; fi
# 1. pass-1 SBOM from the built sidecar (needs PyInstaller to read the archive: hash-locked tool venv)
uv venv --python "$PYTHON_VERSION" "$TMP/tools" >/dev/null; TPY="$(venv_py "$TMP/tools")"
uv pip install --python "$TPY" --require-hashes --no-deps -r "$LOCKS/build-tools-$OS.lock" >/dev/null
# SIDECAR_LAYOUT=onedir (Mac App Store build): the COLLECT directory is the archive (packaging/sbom/archive.py OnedirArchive)
SIDECAR_IN="$DIST/redevops-sidecar$EXE"; [ "${SIDECAR_LAYOUT:-onefile}" = onedir ] && SIDECAR_IN="$DIST/onedir/redevops-sidecar"
"$TPY" -I "$PK/sbom/generate_sbom.py" --sidecar "$SIDECAR_IN" --wheelhouse "$WH" --inventory-json "$DIST/inventory-env.json" \
    --build-manifest "$DIST/build-manifest.json" --git-pins "$PK/git-pins.json" \
    --cargo-manifest "$ROOT/deploy/launcher/src-tauri/Cargo.toml" --cargo-lock "$ROOT/deploy/launcher/src-tauri/Cargo.lock" \
    --cargo-target "$TRIPLE" --tauri-conf "$ROOT/deploy/launcher/src-tauri/tauri.conf.json" \
    --helper-cargo-manifest "$ROOT/deploy/mcp-helper/Cargo.toml" --helper-cargo-lock "$ROOT/deploy/mcp-helper/Cargo.lock" --out "$DIST/sbom-pass1"
# 2. site-packages of the shipped set (dist-info licence files) from the wheelhouse, offline and hash-checked
uv venv --python "$PYTHON_VERSION" "$TMP/site" >/dev/null; SPY="$(venv_py "$TMP/site")"
uv pip install --python "$SPY" --no-index --find-links "$WH" --require-hashes --no-deps -r "$(effective_lock)" >/dev/null
first_party_wheels "$TPY" "$WH"
# shellcheck disable=SC2086
uv pip install --python "$SPY" --no-index --find-links "$WH" --no-deps $FIRST >/dev/null
SITE="$("$SPY" -c 'import sysconfig;print(sysconfig.get_paths()["purelib"])' | strip_cr)"
# the build tools (setuptools, packaging, PyInstaller) are in the archive too: their dist-info is in the tools venv
TSITE="$("$TPY" -c 'import sysconfig;print(sysconfig.get_paths()["purelib"])' | strip_cr)"
# 3. crate sources for the licence texts: the launcher's crates from the cargo registry (cargo fetch --locked), and the
#    Rust crates the cryptography / pydantic_core wheels declare as statically linked, from crates.io (checksum-verified
#    against the SBOM or the sparse index; fetch_crate_sources.py). Both need the network.
cargo fetch --locked --manifest-path "$ROOT/deploy/launcher/src-tauri/Cargo.toml"
cargo fetch --locked --manifest-path "$ROOT/deploy/mcp-helper/Cargo.toml"     # the agent helper (standard library only today: fetches nothing)
CH="${CARGO_HOME:-$HOME/.cargo}"
CRATES=(); for d in "$CH"/registry/src/index.crates.io-*; do [ -d "$d" ] && CRATES+=(--crates-dir "$d"); done
EXCL=(); for x in ${NOTICES_EXCLUDE-knowledge-frontier}; do EXCL+=(--exclude "$x"); done
EXTRA="$PK/notices/out/crate-sources"
"$TPY" -I "$PK/notices/fetch_crate_sources.py" --sbom "$DIST/sbom-pass1/sbom.cdx.json" --out "$EXTRA" \
    ${CRATES[@]+"${CRATES[@]}"} ${EXCL[@]+"${EXCL[@]}"}
CRATES=(--crates-dir "$EXTRA" ${CRATES[@]+"${CRATES[@]}"})     # EXTRA first: its upstream licence texts win over a registry package with none
# 4. notices + staging (writes deploy/launcher/src-tauri/licenses). Linux: the Debian copyright files of the Ubuntu packages that
#    components.json names for an operating-system library the AppImage bundles (WebKitGTK) come from this machine's package database,
#    the same files finalize_appimage.py copies into the AppImage.
DPKG=(); if [ "$OS" = linux ]; then DPKG=(--dpkg-root /); fi
"$PK/notices/build-licenses.sh" --platform "$OS" --sbom "$DIST/sbom-pass1/sbom.cdx.json" --site-packages "$SITE" --site-packages "$TSITE" \
    ${CRATES[@]+"${CRATES[@]}"} ${EXCL[@]+"${EXCL[@]}"} ${DPKG[@]+"${DPKG[@]}"}
echo "Licenses staged in $ROOT/deploy/launcher/src-tauri/licenses (set REDEVOPS_LICENSES_DIR to that path for sidecar pass 2)"
