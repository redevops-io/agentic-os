#!/bin/bash
# OWNER step, at the Mac that holds the Store certificates: sign the assembled Mac App Store build for real, wrap it in a signed
# installer package, validate it with App Store Connect and upload it. Nobody else runs this; an agent prepares the inputs.
#
#   packaging/macos/owner-sign-upload-mas.sh \
#     --app <unsigned .app from build-mas.sh --assemble-only> --digest <the sha256 in its APP-DIGEST.txt> \
#     --profile <Mac App Store Connect .provisionprofile> \
#     --app-identity "Apple Distribution: <team name> (<TEAM ID>)" \
#     --installer-identity "3rd Party Mac Developer Installer: <team name> (<TEAM ID>)" \
#     --api-key-id <KEY ID> --api-issuer <ISSUER ID> --p8 <path to AuthKey_<KEY ID>.p8> \
#     --out <a new directory> [--no-upload]
#
# What it does:
#   1. refuses a dirty checkout, an .app whose tree digest is not the one given, an output directory that is not new,
#      a key file readable by others or inside a git work tree;
#   2. packaging/macos/sign-mas.sh with MAS_MODE=real: inside-out codesign with the Apple Distribution identity (macOS asks
#      for the signing key's keychain password), the profile embedded, productbuild signed with the installer identity, and the
#      checks (codesign --verify --strict --deep, identifiers and entitlements per role, pkgutil --check-signature, Store keys);
#   3. xcrun altool --validate-app, then --upload-package --wait, authenticated with the App Store Connect API key
#      (--api-key/--api-issuer/--p8-file-path). Skipped with --no-upload.
# Never printed: the key file's content (it is only passed by path), the key ID and issuer ID (shown as "set").
set -euo pipefail
set +x
HERE="$(cd "$(dirname "$0")" && pwd)"; ROOT="$(cd "$HERE/../.." && pwd)"
fail() { echo "ERROR: $*" >&2; exit 1; }
APP=""; DIGEST=""; PROFILE=""; APP_IDENTITY=""; INSTALLER_IDENTITY=""; KEY_ID=""; ISSUER=""; P8=""; OUT=""; UPLOAD=1
while [ $# -gt 0 ]; do
  case "$1" in
    --app) APP="${2:?}"; shift 2 ;;
    --digest) DIGEST="${2:?}"; shift 2 ;;
    --profile) PROFILE="${2:?}"; shift 2 ;;
    --app-identity) APP_IDENTITY="${2:?}"; shift 2 ;;
    --installer-identity) INSTALLER_IDENTITY="${2:?}"; shift 2 ;;
    --api-key-id) KEY_ID="${2:?}"; shift 2 ;;
    --api-issuer) ISSUER="${2:?}"; shift 2 ;;
    --p8) P8="${2:?}"; shift 2 ;;
    --out) OUT="${2:?}"; shift 2 ;;
    --no-upload) UPLOAD=0; shift ;;
    *) fail "unknown argument $1 (see the header of $0)" ;;
  esac
done
for v in APP DIGEST PROFILE APP_IDENTITY INSTALLER_IDENTITY OUT; do [ -n "${!v}" ] || fail "--$(echo "$v" | tr 'A-Z_' 'a-z-') is required"; done
if [ "$UPLOAD" = 1 ]; then for v in KEY_ID ISSUER P8; do [ -n "${!v}" ] || fail "upload needs --api-key-id, --api-issuer and --p8 (or --no-upload)"; done; fi

echo "== 1. inputs"
[ -z "$(git -C "$ROOT" status --porcelain --untracked-files=no)" ] || fail "the checkout $ROOT has uncommitted changes"
echo "procedure commit: $(git -C "$ROOT" rev-parse HEAD)"
[[ "$DIGEST" =~ ^[0-9a-f]{64}$ ]] || fail "--digest is not a sha256"
[ "$(/usr/bin/python3 -I "$HERE/mas_bundle.py" digest "$APP")" = "$DIGEST" ] || fail "the .app's tree digest is not $DIGEST"
[ ! -e "$OUT" ] || fail "$OUT exists: use a new output directory per attempt"
/usr/bin/python3 -I "$HERE/mas_bundle.py" profile "$PROFILE" --bundle-id "${MAS_BUNDLE_ID:-io.redevops.agentic-apps.r0prime.mas}"
if [ "$UPLOAD" = 1 ]; then
  [ -f "$P8" ] || fail "the API key file was not found at the given path"
  case "$(basename "$P8")" in AuthKey_*.p8) ;; *) fail "the API key file is expected to be named AuthKey_<KEY ID>.p8" ;; esac
  [ "$(stat -f '%Lp' "$P8")" = 600 ] || [ "$(stat -f '%Lp' "$P8")" = 400 ] || fail "the API key file must be readable by you only (chmod 600)"
  ! git -C "$(dirname "$P8")" rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail "the API key file is inside a git work tree"
  echo "API key: id set, issuer set, key file given by path"
fi

echo "== 2. sign (Mac App Store identities) and package"
MAS_MODE=real MAS_APP_IDENTITY="$APP_IDENTITY" MAS_INSTALLER_IDENTITY="$INSTALLER_IDENTITY" MAS_PROVISIONING_PROFILE="$PROFILE" \
  "$HERE/sign-mas.sh" "$APP" "$OUT"
PKG="$(find "$OUT" -maxdepth 1 -name '*.pkg' | head -1)"
[ -f "$PKG" ] || fail "no package was written"
pkgutil --check-signature "$PKG"

if [ "$UPLOAD" = 0 ]; then echo "SIGNED (not uploaded): $PKG"; exit 0; fi
echo "== 3. validate and upload to App Store Connect"
AUTH=(--api-key "$KEY_ID" --api-issuer "$ISSUER" --p8-file-path "$P8")
xcrun altool --validate-app "$PKG" "${AUTH[@]}" --output-format normal
xcrun altool --upload-package "$PKG" "${AUTH[@]}" --wait --output-format normal
unset AUTH KEY_ID ISSUER P8
echo "UPLOADED: $PKG sha256 $(shasum -a 256 "$PKG" | cut -d' ' -f1) - the build appears in App Store Connect (TestFlight) after processing"
