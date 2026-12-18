#!/usr/bin/env bash
# Sign the assembled Mac App Store (.mas) app inside-out, wrap it in an installer package, and check both.
#
#   packaging/macos/sign-mas.sh <unsigned App.app> <out dir>
#
# The input is the unsigned app packaging/macos/build-mas.sh assembled; it is never changed: a copy in <out dir> is signed.
# MAS_MODE=adhoc (default): the ad-hoc identity `-`, no provisioning profile, no identifiers from a profile, an unsigned .pkg.
#     For local sandbox tests only; App Store Connect refuses it.
# MAS_MODE=real (the owner, at the Mac that holds the certificates):
#     MAS_APP_IDENTITY        "Apple Distribution: <team name> (<TEAM ID>)" (or the legacy "3rd Party Mac Developer Application: ...")
#     MAS_INSTALLER_IDENTITY  "3rd Party Mac Developer Installer: <team name> (<TEAM ID>)" (Mac Installer Distribution)
#     MAS_PROVISIONING_PROFILE  the Mac App Store Connect profile of the bundle identifier (.provisionprofile); embedded as
#                             Contents/embedded.provisionprofile; the application and team identifiers come from it
#   codesign and productbuild then use the login keychain's signing keys (macOS asks for the key's password).
# Optional: MAS_BUNDLE_ID (default io.redevops.agentic-apps.r0prime.mas), MAS_PKG_NAME.
#
# Order (inside-out, no --deep; packaging/macos/mas_bundle.py sign-plan): every library with NO entitlements, then the nested
# sidecar with app-sandbox + inherit and the MCP helper (rails-mcp, started by other applications) with its OWN sandbox
# (app-sandbox + network.client, no inherit), then the bundle with the app entitlements. Every file gets an explicit identifier (-i).
# The hardened runtime is not used (the Mac App Store does not require it; the App Sandbox is the requirement).
# Output: <out dir>/<App>.app (signed), <out dir>/<pkg>, <out dir>/entitlements/{app,sidecar,mcp-helper}.plist (as signed),
#         <out dir>/check.json (packaging/macos/mas_bundle.py check), <out dir>/SIGNING.txt (identities' names, digests).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; ROOT="$(cd "$HERE/../.." && pwd)"
STORE="$ROOT/packaging/stores/macos-mas"
SRC="${1:?usage: sign-mas.sh <unsigned App.app> <out dir>}"; OUT="${2:?usage: sign-mas.sh <unsigned App.app> <out dir>}"
MODE="${MAS_MODE:-adhoc}"
BUNDLE_ID="${MAS_BUNDLE_ID:-io.redevops.agentic-apps.r0prime.mas}"
PY="${MAS_PYTHON:-/usr/bin/python3}"
fail() { echo "ERROR: $*" >&2; exit 1; }
[ "$(uname -s)" = Darwin ] || fail "macOS only"
[ -d "$SRC/Contents/MacOS" ] || fail "$SRC is not an .app bundle"
case "$MODE" in
  adhoc)
    APP_ID="-"; INSTALLER_ID=""; PROFILE=""
    [ -z "${MAS_APP_IDENTITY:-}${MAS_INSTALLER_IDENTITY:-}${MAS_PROVISIONING_PROFILE:-}" ] \
      || fail "MAS_MODE=adhoc with a real identity or profile set: use MAS_MODE=real, or unset them" ;;
  real)
    APP_ID="${MAS_APP_IDENTITY:?MAS_MODE=real needs MAS_APP_IDENTITY}"
    INSTALLER_ID="${MAS_INSTALLER_IDENTITY:?MAS_MODE=real needs MAS_INSTALLER_IDENTITY}"
    PROFILE="${MAS_PROVISIONING_PROFILE:?MAS_MODE=real needs MAS_PROVISIONING_PROFILE}"
    [ "$APP_ID" != "-" ] || fail "MAS_MODE=real with the ad-hoc identity"
    case "$APP_ID" in "Developer ID"*) fail "a Developer ID identity cannot sign a Mac App Store build" ;; esac
    case "$INSTALLER_ID" in "Developer ID"*) fail "a Developer ID Installer identity cannot sign a Mac App Store package" ;; esac
    [ -f "$PROFILE" ] || fail "provisioning profile $PROFILE not found"
    "$PY" -I "$HERE/mas_bundle.py" profile "$PROFILE" --bundle-id "$BUNDLE_ID" ;;
  *) fail "MAS_MODE must be adhoc or real, not '$MODE'" ;;
esac

mkdir -p "$OUT/entitlements"
[ -z "$(ls -A "$OUT" | grep -v '^entitlements$' || true)" ] || fail "$OUT is not empty: use a new output directory per attempt"
NAME="$(basename "$SRC")"; APP="$OUT/$NAME"
ditto "$SRC" "$APP"                        # ditto keeps the symbolic links of the onedir layout
DIGEST_IN="$("$PY" -I "$HERE/mas_bundle.py" digest "$SRC")"

# entitlements as signed: app (+ identifiers from the profile in real mode), sidecar (app-sandbox + inherit), libraries none
ENT_APP="$OUT/entitlements/app.plist"; ENT_SIDE="$OUT/entitlements/sidecar.plist"
if [ "$MODE" = real ]; then
  "$PY" -I "$HERE/mas_bundle.py" entitlements --template "$STORE/app.entitlements.plist" --out "$ENT_APP" --profile "$PROFILE" --bundle-id "$BUNDLE_ID"
  # written with cat, not cp: a downloaded profile carries com.apple.quarantine and macOS cp propagates it, even with -X
  cat "$PROFILE" > "$APP/Contents/embedded.provisionprofile"
else
  "$PY" -I "$HERE/mas_bundle.py" entitlements --template "$STORE/app.entitlements.plist" --out "$ENT_APP"
fi
# App Store Connect refuses a package in which any file carries com.apple.quarantine (error 91109): ditto keeps the input's
# attributes, so clear it from every file, folder and symbolic link (-s) of the copy before signing; no attribute is not an error
xattr -drs com.apple.quarantine "$APP" || true
"$PY" -I "$HERE/mas_bundle.py" entitlements --template "$STORE/sidecar.entitlements.plist" --out "$ENT_SIDE"
ENT_HELPER="$OUT/entitlements/mcp-helper.plist"
"$PY" -I "$HERE/mas_bundle.py" entitlements --template "$STORE/mcp-helper.entitlements.plist" --out "$ENT_HELPER"
plutil -lint "$ENT_APP" "$ENT_SIDE" "$ENT_HELPER" >/dev/null

TS=(); [ "$MODE" = adhoc ] && TS=(--timestamp=none)
"$PY" -I "$HERE/mas_bundle.py" sign-plan "$APP" --bundle-id "$BUNDLE_ID" > "$OUT/sign-plan.txt"
n=0
while read -r role ident path; do
  case "$role" in
    library)    codesign --force --sign "$APP_ID" ${TS[@]+"${TS[@]}"} -i "$ident" "$APP/$path" ;;
    executable) codesign --force --sign "$APP_ID" ${TS[@]+"${TS[@]}"} -i "$ident" --entitlements "$ENT_SIDE" "$APP/$path" ;;
    helper)     codesign --force --sign "$APP_ID" ${TS[@]+"${TS[@]}"} -i "$ident" --entitlements "$ENT_HELPER" "$APP/$path" ;;
    main)       MAIN_IDENT="$ident"; continue ;;   # signed with the bundle, last
    *) fail "unknown role $role in the signing plan" ;;
  esac
  n=$((n + 1))
done < "$OUT/sign-plan.txt"
[ -n "${MAIN_IDENT:-}" ] || fail "no main executable in the signing plan"
codesign --force --sign "$APP_ID" ${TS[@]+"${TS[@]}"} -i "$MAIN_IDENT" --entitlements "$ENT_APP" "$APP"
echo "signed $n nested files and the bundle ($MODE)"
QUARANTINED="$(find "$APP" -xattrname com.apple.quarantine)"
[ -z "$QUARANTINED" ] || fail "com.apple.quarantine still set (App Store Connect error 91109) on: $QUARANTINED"

PKG="$OUT/${MAS_PKG_NAME:-$(basename "$NAME" .app).pkg}"
if [ "$MODE" = real ]; then
  productbuild --component "$APP" /Applications --sign "$INSTALLER_ID" "$PKG"
else
  productbuild --component "$APP" /Applications "$PKG"     # unsigned: ad-hoc mode never uses an installer identity
fi

set +e
"$PY" -I "$HERE/mas_bundle.py" check "$APP" --bundle-id "$BUNDLE_ID" --additions "$STORE/Info.plist.additions.plist" --signed \
  --app-entitlements "$ENT_APP" --sidecar-entitlements "$ENT_SIDE" --helper-entitlements "$ENT_HELPER" --mode "$MODE" --json "$OUT/check.json"
CHECK_RC=$?
PKGSIG="$(pkgutil --check-signature "$PKG" 2>&1)"; PKG_RC=$?
set -e
echo "$PKGSIG" | sed -n '1,6p'
if [ "$MODE" = real ]; then
  [ $PKG_RC -eq 0 ] && echo "$PKGSIG" | grep -q "Status: signed" || { echo "pkgutil: the package is not signed as expected"; CHECK_RC=1; }
fi
{
  echo "mode: $MODE"
  echo "bundle id: $BUNDLE_ID"
  echo "app identity: $APP_ID"
  echo "installer identity: ${INSTALLER_ID:-none (unsigned package)}"
  echo "provisioning profile: ${PROFILE:+$(basename "$PROFILE")}"
  echo "unsigned input tree digest: $DIGEST_IN"
  echo "signed app tree digest: $("$PY" -I "$HERE/mas_bundle.py" digest "$APP")"
  echo "pkg sha256: $(shasum -a 256 "$PKG" | cut -d' ' -f1)"
  echo "checks: $([ $CHECK_RC -eq 0 ] && echo passed || echo FAILED)"
} > "$OUT/SIGNING.txt"
cat "$OUT/SIGNING.txt"
[ $CHECK_RC -eq 0 ] || fail "checks failed (see $OUT/check.json)"
echo "OK: $PKG"
