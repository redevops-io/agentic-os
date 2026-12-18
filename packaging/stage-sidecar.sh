#!/usr/bin/env bash
# Place the frozen sidecar where Tauri's `externalBin` expects it: a per-target-triple name under
# deploy/launcher/src-tauri/binaries/. Run after build-sidecar.sh, before `cargo tauri build`.
#
# SIDECAR_LAYOUT=onedir (macOS, Mac App Store flavour only; the default onefile path at the end is unchanged):
#   * the COLLECT executable packaging/dist/onedir/redevops-sidecar/redevops-sidecar becomes the externalBin, so Tauri still
#     places it at Contents/MacOS/redevops-sidecar and the launcher still finds it beside itself (main.rs `sidecar()`);
#   * Contents/Frameworks and Contents/Resources of the BUNDLE layout (packaging/dist/onedir/redevops-sidecar.app) are copied,
#     symlinks preserved, to deploy/launcher/src-tauri/sidecar-onedir/. After `cargo tauri build`,
#     packaging/macos/embed-onedir-sidecar.sh merges them into the launcher .app (the post-bundle step).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$ROOT/deploy/launcher/src-tauri/binaries"
TRIPLE="$(rustc -Vv | sed -n 's/host: //p')"
mkdir -p "$DEST"
if [ "${SIDECAR_LAYOUT:-onefile}" = onedir ]; then
  [ "$(uname -s)" = Darwin ] || { echo "SIDECAR_LAYOUT=onedir is staged for the macOS Mac App Store flavour only"; exit 1; }
  ONEDIR="$ROOT/packaging/dist/onedir"
  SRC="$ONEDIR/redevops-sidecar/redevops-sidecar"
  LAYOUT="$ONEDIR/redevops-sidecar.app/Contents"
  [ -f "$SRC" ] && [ -d "$LAYOUT/Frameworks" ] && [ -d "$LAYOUT/Resources" ] \
    || { echo "onedir sidecar missing — run SIDECAR_LAYOUT=onedir packaging/build-sidecar.sh first"; exit 1; }
  TREE="$ROOT/deploy/launcher/src-tauri/sidecar-onedir"
  rm -rf "$TREE"; mkdir -p "$TREE"
  ditto "$LAYOUT/Frameworks" "$TREE/Frameworks"
  ditto "$LAYOUT/Resources" "$TREE/Resources"
  rm -f "$TREE/Resources/icon-windowed.icns"   # BUNDLE's default icon: not the launcher's, not shipped
  cp "$SRC" "$DEST/redevops-sidecar-$TRIPLE"
  chmod +x "$DEST/redevops-sidecar-$TRIPLE"
  # the post-bundle step refuses an .app whose Contents/MacOS/redevops-sidecar is not this executable
  shasum -a 256 "$DEST/redevops-sidecar-$TRIPLE" | cut -d' ' -f1 > "$TREE/EXECUTABLE.sha256"
  echo "staged (onedir): binaries/redevops-sidecar-$TRIPLE + sidecar-onedir/{Frameworks,Resources}"
  exit 0
fi
SRC="$ROOT/packaging/dist/redevops-sidecar"
EXT=""
[ -f "$SRC.exe" ] && { SRC="$SRC.exe"; EXT=".exe"; }
[ -f "$SRC" ] || { echo "sidecar missing — run packaging/build-sidecar.sh first"; exit 1; }
cp "$SRC" "$DEST/redevops-sidecar-$TRIPLE$EXT"
chmod +x "$DEST/redevops-sidecar-$TRIPLE$EXT" || true
echo "staged: binaries/redevops-sidecar-$TRIPLE$EXT"
