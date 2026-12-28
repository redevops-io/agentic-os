#!/usr/bin/env bash
# Post-bundle step of the Mac App Store flavour: merge the staged onedir sidecar into a built launcher .app.
#
#   packaging/macos/embed-onedir-sidecar.sh <path/to/App.app> [<staged tree>]
#
# Order: SIDECAR_LAYOUT=onedir packaging/build-sidecar.sh -> SIDECAR_LAYOUT=onedir packaging/stage-sidecar.sh ->
#        packaging/build-launcher.sh (no LAUNCHER_ADHOC_SIGN: this step changes the bundle, the MAS signing runs after it) ->
#        this script -> inside-out signing (packaging/macos/macho_sign_order.py lists the files).
#
# Layout (the one PyInstaller's BUNDLE writes, which its bootloader expects): the executable stays at
# Contents/MacOS/redevops-sidecar (Tauri's externalBin, unchanged); its Mach-O libraries go to Contents/Frameworks and its data
# to Contents/Resources, cross-linked by relative symlinks. A bootloader in X.app/Contents/MacOS uses X.app/Contents/Frameworks
# as its home (sys._MEIPASS), so nothing is unpacked at run time and nothing lives outside the signed bundle.
#
# Refuses: an .app whose Contents/MacOS/redevops-sidecar is not the staged onedir executable; any name that already exists in
# the .app (except Resources/Licenses when its content is identical: the launcher bundles the same folder the sidecar embeds,
# packaging/build-launcher.sh checks that); a symbolic link that resolves outside the bundle. Signs nothing.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
APP="${1:?usage: embed-onedir-sidecar.sh <App.app> [<staged tree>]}"
TREE="${2:-$ROOT/deploy/launcher/src-tauri/sidecar-onedir}"
C="$APP/Contents"
fail() { echo "ERROR: $*" >&2; exit 1; }
[ -d "$C/MacOS" ] || fail "$APP is not an .app bundle"
[ -d "$TREE/Frameworks" ] && [ -d "$TREE/Resources" ] && [ -f "$TREE/EXECUTABLE.sha256" ] \
  || fail "$TREE is not a staged onedir sidecar: run SIDECAR_LAYOUT=onedir packaging/stage-sidecar.sh"
EXE="$C/MacOS/redevops-sidecar"
[ -f "$EXE" ] || fail "$EXE missing: the launcher was not built with the staged sidecar (externalBin)"
[ "$(shasum -a 256 "$EXE" | cut -d' ' -f1)" = "$(tr -d ' \r\n' < "$TREE/EXECUTABLE.sha256")" ] \
  || fail "$EXE is not the staged onedir executable (a onefile sidecar, or a bundle signed after staging)"
mkdir -p "$C/Frameworks" "$C/Resources"
copied=0
for part in Frameworks Resources; do
  for src in "$TREE/$part"/* "$TREE/$part"/.[!.]*; do
    [ -e "$src" ] || [ -L "$src" ] || continue
    name="$(basename "$src")"; dst="$C/$part/$name"
    if [ -e "$dst" ] || [ -L "$dst" ]; then
      if [ "$part/$name" = Resources/Licenses ] && [ ! -L "$src" ] && [ ! -L "$dst" ] && diff -r -q "$src" "$dst" >/dev/null; then
        continue   # the same Licenses folder, already bundled by the launcher
      fi
      fail "$part/$name already exists in $APP and differs from the sidecar's (refusing to overwrite)"
    fi
    cp -R -P "$src" "$dst"
    copied=$((copied + 1))
  done
done
# every symbolic link in the bundle must resolve to a file or directory inside it
APPREAL="$(cd "$APP" && pwd -P)"
while IFS= read -r -d '' link; do
  target="$(cd "$(dirname "$link")" && cd "$(dirname "$(readlink "$link")")" 2>/dev/null && pwd -P)" || fail "dangling symlink $link"
  [ -e "$link" ] || fail "dangling symlink $link"
  case "$target/" in "$APPREAL"/*) ;; *) fail "symlink $link resolves outside the bundle ($target)" ;; esac
done < <(find "$C" -type l -print0)
echo "embedded the onedir sidecar into $APP ($copied top-level entries in Contents/Frameworks and Contents/Resources)"
