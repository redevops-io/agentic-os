#!/bin/bash
# install_dmg.sh DMG SHA256 OUT [--verify-only]: check the DMG is the audited bytes, then install it the way a user does, keeping what macOS saw.
#
# 1. The DMG's sha256 must be SHA256 (refused otherwise: an audit binds the exact signed and notarized file).
# 2. If the DMG has no quarantine attribute (it was not downloaded by a browser in this account), the attribute a browser sets is added, so the
#    first open goes through Gatekeeper as a download does. Prefer downloading it with Safari in the audited account: that is the real path.
# 3. The DMG is opened in Finder (the user sees its window); the app is copied to /Applications with ditto, which keeps the quarantine attribute,
#    as a Finder drag does. Codesign, Gatekeeper (spctl) and notarization-ticket verdicts are written to OUT/install.txt. A real drag in the
#    DMG window (drive.sh drag) is the closer path; run this script with --verify-only after it to record the verdicts without copying.
# The first launch is left to the auditor: double-click the app in /Applications (or `open -a`), and record the dialogs Gatekeeper shows.
set -euo pipefail
dmg=${1:?usage: install_dmg.sh DMG SHA256 OUT [--verify-only]}; want=${2:?SHA256}; out=${3:?OUT}; mode=${4:-}
mkdir -p "$out"
log="$out/install.txt"
got=$(shasum -a 256 "$dmg" | awk '{print $1}')
echo "dmg: $(basename "$dmg")  sha256 $got" | tee "$log"
[ "$got" = "$want" ] || { echo "REFUSED: sha256 $got is not the audited $want" | tee -a "$log"; exit 1; }
if ! xattr -p com.apple.quarantine "$dmg" >/dev/null 2>&1; then
  xattr -w com.apple.quarantine "0083;$(printf '%x' "$(date +%s)");Safari;" "$dmg"
  echo "quarantine: added (the DMG was not downloaded by a browser in this account)" | tee -a "$log"
else
  echo "quarantine: $(xattr -p com.apple.quarantine "$dmg")" | tee -a "$log"
fi
mnt=$(hdiutil attach "$dmg" -nobrowse -readonly | awk -F'\t' '/\/Volumes\// {print $NF; exit}')
echo "mounted: $mnt" | tee -a "$log"
app=$(find "$mnt" -maxdepth 1 -name '*.app' | head -1)
[ -n "$app" ] || { echo "REFUSED: no .app in the DMG" | tee -a "$log"; hdiutil detach "$mnt" -quiet; exit 1; }
dest="/Applications/$(basename "$app")"
if [ "$mode" = --verify-only ]; then
  [ -d "$dest" ] || { echo "REFUSED: --verify-only, but $dest is not installed" | tee -a "$log"; hdiutil detach "$mnt" -quiet; exit 1; }
  diff -rq "$app" "$dest" >/dev/null && echo "installed copy: identical to the DMG's app" | tee -a "$log" || echo "installed copy: DIFFERS from the DMG's app" | tee -a "$log"
else
  open "$mnt" || true
  [ ! -e "$dest" ] || echo "note: $dest exists and is replaced (an upgrade: record what the app said about it)" | tee -a "$log"
  ditto "$app" "$dest"
  xattr -w com.apple.quarantine "$(xattr -p com.apple.quarantine "$dmg")" "$dest" 2>/dev/null || true
fi
{
  echo "--- codesign"; codesign -dv --verbose=2 "$dest" 2>&1 | grep -E '^(Identifier|Authority|TeamIdentifier|Timestamp|Runtime Version|Notarization)' || true
  echo "--- codesign --verify"; codesign --verify --deep --strict "$dest" 2>&1 && echo ok
  echo "--- spctl"; spctl --assess --type execute -vv "$dest" 2>&1 || true
  echo "--- DMG signature and stapled ticket"; codesign -dv --verbose=2 "$dmg" 2>&1 | grep -E '^(Authority|TeamIdentifier|Timestamp|Notarization Ticket)' || true
  echo "--- spctl (DMG)"; spctl --assess --type open --context context:primary-signature -vv "$dmg" 2>&1 || true
  # stapler is part of the developer tools: on a clean Mac /usr/bin/stapler and xcrun only open the "install the command line developer tools"
  # dialog, so it runs only when the tools are installed. codesign above reads the DMG's stapled ticket without them.
  if xcode-select -p >/dev/null 2>&1; then echo "--- stapler (app)"; xcrun stapler validate "$dest" 2>&1 || true
  else echo "--- stapler: skipped (no developer tools; see the DMG's Notarization Ticket line above)"; fi
  echo "--- sw_vers"; sw_vers
} >> "$log"
hdiutil detach "$mnt" -quiet || true
echo "installed: $dest (first launch: by the auditor, through Finder)" | tee -a "$log"
echo "quarantine on the installed app: $(xattr -p com.apple.quarantine "$dest" 2>/dev/null || echo none)" | tee -a "$log"
