#!/usr/bin/env bash
# Generate and verify the shipped-component SBOM (CycloneDX 1.5) from the BUILT artifacts.
# Run after build-sidecar.sh and build-launcher.sh. Reads packaging/dist/redevops-sidecar (SIDECAR_LAYOUT=onedir:
# the directory packaging/dist/onedir/redevops-sidecar), the
# wheelhouse, the freeze-venv inventory, the launcher binary + Cargo.lock graph, the agent helper (rails-mcp) + its Cargo.lock graph; writes
# packaging/dist/sbom/{sbom.cdx.json,archive-attribution.json,sbom-inputs.json,sbom-verify.txt}.
# Exits non-zero if the verifier finds an unlisted component.
set -euo pipefail
. "$(dirname "$0")/common.sh"
DIST="$PK/dist"
TARGET="${CARGO_TARGET_DIR:-$ROOT/deploy/launcher/src-tauri/target}"
LBIN="$TARGET/release/$(identity main_binary_name)"; [ -f "$LBIN.exe" ] && LBIN="$LBIN.exe"
TRIPLE="$(host_triple)"          # the real target of this build (common.sh), as build-launcher.sh and stage-sidecar.sh use
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
# PyInstaller (hash-locked) is needed to read the executable's archive
uv venv --python "$PYTHON_VERSION" "$TMP/sbomvenv" >/dev/null
SPY="$(venv_py "$TMP/sbomvenv")"
uv pip install --python "$SPY" --require-hashes --no-deps -r "$LOCKS/build-tools-$OS.lock" >/dev/null
EXE=""; if [ "$OS" = windows ]; then EXE=".exe"; fi
SIDECAR="$DIST/redevops-sidecar$EXE"
# SIDECAR_LAYOUT=onedir (Mac App Store flavour): the COLLECT directory (its executable + contents directory) is the archive
[ "${SIDECAR_LAYOUT:-onefile}" = onedir ] && SIDECAR="$DIST/onedir/redevops-sidecar"
ARGS=(--sidecar "$SIDECAR" --wheelhouse "$PK/wheelhouse"
      --inventory-json "$DIST/inventory-env.json" --build-manifest "$DIST/build-manifest.json" --git-pins "$PK/git-pins.json"
      --cargo-manifest "$ROOT/deploy/launcher/src-tauri/Cargo.toml" --cargo-lock "$ROOT/deploy/launcher/src-tauri/Cargo.lock"
      --cargo-target "$TRIPLE" --tauri-conf "$ROOT/deploy/launcher/src-tauri/tauri.conf.json")
[ -f "$LBIN" ] && ARGS+=(--launcher-bin "$LBIN")
# the agent MCP helper rails-mcp ships next to the launcher in every build (Tauri externalBin, staged by stage-sidecar.sh): listed with its own crate graph
ARGS+=(--helper-cargo-manifest "$ROOT/deploy/mcp-helper/Cargo.toml" --helper-cargo-lock "$ROOT/deploy/mcp-helper/Cargo.lock")
HBIN="$ROOT/deploy/launcher/src-tauri/binaries/rails-mcp-$TRIPLE$EXE"
if [ -f "$HBIN" ]; then
  ARGS+=(--helper-bin "$HBIN")
elif [ "${SIDECAR_LAYOUT:-onefile}" != onedir ]; then
  # every onefile build ships the staged helper, so the SBOM must hash it: a missing file is a broken build, not an SBOM without it
  echo "ERROR: the agent helper $HBIN is missing: run packaging/stage-sidecar.sh (it builds and stages rails-mcp) first"; exit 1
fi
"$SPY" -I "$PK/sbom/generate_sbom.py" "${ARGS[@]}" --out "$DIST/sbom"
"$SPY" -I "$PK/sbom/verify_sbom.py" --sbom "$DIST/sbom/sbom.cdx.json" "${ARGS[@]}" | tee "$DIST/sbom/sbom-verify.txt"
