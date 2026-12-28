#!/bin/sh
# Called by the `app` part of snap/snapcraft.yaml (override-build). Writes the list of Ubuntu packages the snap stages
# (snap/snapcraft.yaml `stage-packages` plus the dependencies snapcraft pulled in for them) into the snap itself, so the
# exact version and source package of every staged binary can be read from the built artifact:
#   usr/share/doc/railsapps/staged-packages.tsv
#   package <TAB> version <TAB> architecture <TAB> source package <TAB> source version
# Source of each: the Ubuntu archive for the snap's base (core24 = noble), pool/<component>/<prefix>/<source package>/.
# Copies the Apache-2.0 text the staged Docker packages' copyright files refer to (/usr/share/common-licenses/Apache-2.0)
# next to it, so the snap file itself carries it.
# Refuses a snap whose bundled Docker client is too old for current Docker daemons: Ubuntu's docker.io 29.x refuses
# clients below API 1.44, which made the bundled `docker` command fail (docs/release/SNAP_STORE.md). The Apps screen runs
# the compose plugin binary directly (main.rs `compose_cli`), so both docker.io and docker-compose-v2 have a floor.
# A staged package that packaging/sbom/bundle_prune.py removed whole (libjbig0 and the TIFF chain: none of its files is in the snap) is
# not shipped, so it is left out of the record; the optional third argument is bundle_prune.py's list of them, one package per line.
# Usage: record-staged-packages.sh <directory of the staged .debs> <part install dir> [<file of removed packages>]
set -eu
DEBS="$1"; INSTALL="$2"; REMOVED="${3:-}"
[ -z "$REMOVED" ] || [ -f "$REMOVED" ] || { echo "record-staged-packages: no list of removed packages at $REMOVED" >&2; exit 1; }
DOC="$INSTALL/usr/share/doc/railsapps"; OUT="$DOC/staged-packages.tsv"
set -- "$DEBS"/*.deb
[ -e "$1" ] || { echo "record-staged-packages: no staged .deb files in $DEBS" >&2; exit 1; }
mkdir -p "$DOC"
ROWS="$DOC/.staged-packages.rows"
: > "$ROWS"
for deb in "$@"; do        # a plain loop, not the left side of a pipe: a failing dpkg-deb stops the build (set -e)
  pkg="$(dpkg-deb -f "$deb" Package)"; ver="$(dpkg-deb -f "$deb" Version)"; arch="$(dpkg-deb -f "$deb" Architecture)"
  if [ -n "$REMOVED" ] && grep -qxF -- "$pkg" "$REMOVED"; then
    echo "record-staged-packages: $pkg $ver left out: removed from the snap (bundle_prune.py)" >&2; continue
  fi
  src="$(dpkg-deb -f "$deb" Source)"
  src_name="${src%% *}"; [ -n "$src_name" ] || src_name="$pkg"
  case "$src" in *"("*")"*) src_ver="${src#*(}"; src_ver="${src_ver%)*}" ;; *) src_ver="$ver" ;; esac
  printf '%s\t%s\t%s\t%s\t%s\n' "$pkg" "$ver" "$arch" "$src_name" "$src_ver" >> "$ROWS"
done
{ printf 'package\tversion\tarchitecture\tsource\tsource_version\n'; LC_ALL=C sort "$ROWS"; } > "$OUT"
rm -f "$ROWS"
chmod 644 "$OUT"
install -m644 /usr/share/common-licenses/Apache-2.0 "$DOC/Apache-2.0"
cat "$OUT"

# "<major> <minor>" of a staged package's upstream version (epoch and Debian revision dropped), or nothing
upstream() { awk -F '\t' -v p="$1" '$1 == p { v = $2; sub(/^[0-9]+:/, "", v); split(v, a, /[^0-9]+/); print a[1] + 0, a[2] + 0 }' "$OUT"; }
at_least() {   # <package> <major> <minor> <why>
  mm="$(upstream "$1")"
  [ -n "$mm" ] || { echo "record-staged-packages: $1 is not staged" >&2; exit 1; }
  set -- "$1" "$2" "$3" "$4" $mm
  if [ "$5" -lt "$2" ] || { [ "$5" -eq "$2" ] && [ "$6" -lt "$3" ]; }; then
    echo "record-staged-packages: staged $1 $5.$6 is older than $2.$3: $4" >&2; exit 1
  fi
}
at_least docker.io 25 0 "it speaks Docker API < 1.44, which current Docker daemons refuse"
at_least docker-compose-v2 2 40 "the oldest compose plugin qualified against Ubuntu 24.04's docker.io 29 daemon"
