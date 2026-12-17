#!/usr/bin/env bash
# Build the Mac App Store (.mas) app of the desktop launcher: onedir sidecar (Store flavour) + launcher (cargo feature mas) +
# Store metadata, then sign it (packaging/macos/sign-mas.sh) and wrap it in an installer package.
#
#   packaging/macos/build-mas.sh --build-number <N> [--out <dir>] [--skip-wheelhouse] [--assemble-only]
#
#   --build-number   CFBundleVersion of this upload; must be higher than every build uploaded for the same version
#   --out            output directory (default packaging/dist/mas); must not exist or be empty
#   --skip-wheelhouse  reuse packaging/wheelhouse (build-sidecar.sh checks it against WHEELS.sha256)
#   --assemble-only  stop after the unsigned assembled app (the owner signs it with sign-mas.sh in MAS_MODE=real)
#
# Steps (macOS arm64 only; the pinned toolchain of packaging/toolchain.env):
#   1. build-wheelhouse.sh                                         (unless --skip-wheelhouse)
#   2. SIDECAR_LAYOUT=onedir SIDECAR_FLAVOUR=mas build-sidecar.sh  pass 1 -> build-notices.sh -> pass 2 (embeds Licenses)
#   3. stage-sidecar.sh (onedir) -> build-launcher.sh with LAUNCHER_CONFIG=tauri.mas.conf.json, LAUNCHER_BUNDLES=app, no ad-hoc seal;
#      the MCP helper deploy/mcp-helper (cargo build --locked, arm64, the app's minimum macOS, its own embedded Info.plist)
#   4. a copy of the bundler's .app in <out>/unsigned/: embed-onedir-sidecar.sh, Contents/MacOS/rails-mcp, the Store keys merged into Info.plist
#      (packaging/stores/macos-mas/Info.plist.additions.plist + the build number), PrivacyInfo.xcprivacy in Contents/Resources,
#      the static checks (mas_bundle.py check), the tree digest in <out>/unsigned/APP-DIGEST.txt
#   5. sign-mas.sh <out>/unsigned/<App>.app <out>/signed-<mode>  (MAS_MODE, default adhoc; see sign-mas.sh)   (unless --assemble-only)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; ROOT="$(cd "$HERE/../.." && pwd)"; PK="$ROOT/packaging"
STORE="$PK/stores/macos-mas"; SRC_TAURI="$ROOT/deploy/launcher/src-tauri"
BUNDLE_ID="${MAS_BUNDLE_ID:-io.redevops.agentic-apps.r0prime.mas}"
PY="${MAS_PYTHON:-/usr/bin/python3}"
fail() { echo "ERROR: $*" >&2; exit 1; }
BUILD_NUMBER=""; OUT="$PK/dist/mas"; SKIP_WH=0; ASSEMBLE_ONLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --build-number) BUILD_NUMBER="${2:?}"; shift 2 ;;
    --out) OUT="${2:?}"; shift 2 ;;
    --skip-wheelhouse) SKIP_WH=1; shift ;;
    --assemble-only) ASSEMBLE_ONLY=1; shift ;;
    *) fail "unknown argument $1 (see the header of $0)" ;;
  esac
done
[ -n "$BUILD_NUMBER" ] || fail "--build-number is required (CFBundleVersion, increasing per upload)"
[ "$(uname -s)" = Darwin ] && [ "$(uname -m)" = arm64 ] || fail "the Mac App Store build is built on an Apple-silicon Mac (arm64 only)"
[ ! -e "$OUT" ] || [ -z "$(ls -A "$OUT")" ] || fail "$OUT is not empty: use a new output directory per build"
[ "$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["identifier"])' "$SRC_TAURI/tauri.mas.conf.json")" = "$BUNDLE_ID" ] \
  || fail "tauri.mas.conf.json does not build $BUNDLE_ID"
mkdir -p "$OUT"
step() { echo; echo "== $*"; }

export SIDECAR_LAYOUT=onedir SIDECAR_FLAVOUR=mas
if [ "$SKIP_WH" = 0 ]; then step "wheelhouse"; "$PK/build-wheelhouse.sh"; fi
step "sidecar pass 1 (onedir, Store flavour)"; "$PK/build-sidecar.sh"
step "notices"; "$PK/build-notices.sh"
step "sidecar pass 2 (embeds Licenses)"; REDEVOPS_LICENSES_DIR="$SRC_TAURI/licenses" "$PK/build-sidecar.sh"
step "stage"; "$PK/stage-sidecar.sh"
step "launcher (cargo feature mas, .app only, unsigned)"
env -u LAUNCHER_ADHOC_SIGN LAUNCHER_BUNDLES=app LAUNCHER_CONFIG="$SRC_TAURI/tauri.mas.conf.json" "$PK/build-launcher.sh"

# The MCP helper MCP clients start (Agents, Connect): deploy/mcp-helper, standard library only, its committed Cargo.lock enforced,
# built for the app's minimum macOS. Signed by sign-mas.sh with its own sandbox (packaging/stores/macos-mas/mcp-helper.entitlements.plist).
step "mcp helper (deploy/mcp-helper)"
HELPER_SRC="$ROOT/deploy/mcp-helper"
MINOS="$("$PY" -I -c 'import plistlib,sys;print(plistlib.load(open(sys.argv[1],"rb"))["LSMinimumSystemVersion"])' "$STORE/Info.plist.additions.plist")"
HELPER_TARGET="${CARGO_TARGET_DIR:-$HELPER_SRC/target}"
# its own Info.plist (CFBundleIdentifier <bundle id>.rails-mcp), embedded by deploy/mcp-helper/build.rs: without it macOS cannot
# set up the helper's sandbox when an MCP client starts it, and stops it at launch
HELPER_PLIST="$(cd "$OUT" && pwd)/helper-Info.plist"
case "$HELPER_PLIST" in *,*) fail "the output directory must not contain a comma (the helper plist path goes to the linker)" ;; esac
"$PY" -I "$HERE/mas_bundle.py" helper-plist --bundle-id "$BUNDLE_ID" --out "$HELPER_PLIST"
(cd "$HELPER_SRC" && MACOSX_DEPLOYMENT_TARGET="$MINOS" CARGO_TARGET_DIR="$HELPER_TARGET" RAILS_MCP_INFO_PLIST="$HELPER_PLIST" \
  RUSTFLAGS="--remap-path-prefix=${CARGO_HOME:-$HOME/.cargo}=/cargo-home --remap-path-prefix=$ROOT=/src" \
  cargo build --release --locked --target aarch64-apple-darwin)
HELPER_BIN="$HELPER_TARGET/aarch64-apple-darwin/release/rails-mcp"
[ -f "$HELPER_BIN" ] || fail "the MCP helper was not built ($HELPER_BIN)"

step "assemble"
TARGET="${CARGO_TARGET_DIR:-$SRC_TAURI/target}"
PRODUCT="$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["productName"])' "$SRC_TAURI/tauri.mas.conf.json")"
BUILT="$TARGET/release/bundle/macos/$PRODUCT.app"
[ -d "$BUILT" ] || fail "the bundler did not write $BUILT"
U="$OUT/unsigned"; mkdir -p "$U"; APP="$U/$PRODUCT.app"
ditto "$BUILT" "$APP"
"$HERE/embed-onedir-sidecar.sh" "$APP"
[ ! -e "$APP/Contents/MacOS/rails-mcp" ] || fail "Contents/MacOS/rails-mcp already exists in the bundle"
install -m 0755 "$HELPER_BIN" "$APP/Contents/MacOS/rails-mcp"
"$PY" -I "$HERE/mas_bundle.py" info "$APP" --additions "$STORE/Info.plist.additions.plist" --build-number "$BUILD_NUMBER" --bundle-id "$BUNDLE_ID"
[ ! -e "$APP/Contents/Resources/PrivacyInfo.xcprivacy" ] || fail "Contents/Resources/PrivacyInfo.xcprivacy already exists in the bundle"
cp "$STORE/PrivacyInfo.xcprivacy" "$APP/Contents/Resources/PrivacyInfo.xcprivacy"
plutil -lint "$APP/Contents/Info.plist" "$APP/Contents/Resources/PrivacyInfo.xcprivacy" >/dev/null
"$PY" -I "$HERE/mas_bundle.py" check "$APP" --bundle-id "$BUNDLE_ID" --additions "$STORE/Info.plist.additions.plist" --json "$U/check-unsigned.json"
"$PY" -I "$HERE/mas_bundle.py" digest "$APP" > "$U/APP-DIGEST.txt"
{
  echo "app: $PRODUCT.app"; echo "bundle id: $BUNDLE_ID"; echo "build number: $BUILD_NUMBER"
  echo "commit: $(git -C "$ROOT" rev-parse HEAD)$(git -C "$ROOT" diff --quiet HEAD -- . ':!uv.lock' || echo ' (dirty tree)')"
  echo "tree digest: $(cat "$U/APP-DIGEST.txt")"
} > "$U/BUILD.txt"
cat "$U/BUILD.txt"
[ "$ASSEMBLE_ONLY" = 1 ] && { echo "assembled (unsigned): $APP"; exit 0; }

step "sign (${MAS_MODE:-adhoc})"
"$HERE/sign-mas.sh" "$APP" "$OUT/signed-${MAS_MODE:-adhoc}"
