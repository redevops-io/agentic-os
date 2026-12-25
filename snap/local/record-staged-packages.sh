#!/bin/sh
# Called by the `app` part of snap/snapcraft.yaml (override-build). Writes the list of Ubuntu packages the snap stages
# (snap/snapcraft.yaml `stage-packages` plus the dependencies snapcraft pulled in for them) into the snap itself, so the
# exact version and source package of every staged binary can be read from the built artifact:
#   usr/share/doc/railsapps/staged-packages.tsv   package <TAB> version <TAB> architecture <TAB> source package
# Source of each: the Ubuntu archive for the snap's base (core24 = noble), pool/<component>/<prefix>/<source package>/.
# Also refuses to build a snap whose bundled Docker client is too old for current Docker daemons: Ubuntu 24.04's docker.io
# 29.x refuses clients below API 1.44 (Docker 25.0), which made the Apps screen fail (docs/release/SNAP_STORE.md).
# Usage: record-staged-packages.sh <directory of the staged .debs> <part install dir>
set -eu
DEBS="$1"; INSTALL="$2"
OUT="$INSTALL/usr/share/doc/railsapps/staged-packages.tsv"
set -- "$DEBS"/*.deb
[ -e "$1" ] || { echo "record-staged-packages: no staged .deb files in $DEBS" >&2; exit 1; }
mkdir -p "$(dirname "$OUT")"
{
  printf 'package\tversion\tarchitecture\tsource\n'
  for deb in "$@"; do
    pkg="$(dpkg-deb -f "$deb" Package)"; ver="$(dpkg-deb -f "$deb" Version)"; arch="$(dpkg-deb -f "$deb" Architecture)"
    src="$(dpkg-deb -f "$deb" Source)"; [ -n "$src" ] || src="$pkg"
    printf '%s\t%s\t%s\t%s\n' "$pkg" "$ver" "$arch" "$src"
  done | LC_ALL=C sort
} > "$OUT"
chmod 644 "$OUT"
cat "$OUT"
docker_ver="$(awk -F '\t' '$1 == "docker.io" { print $2 }' "$OUT")"
[ -n "$docker_ver" ] || { echo "record-staged-packages: docker.io is not staged" >&2; exit 1; }
major="${docker_ver%%.*}"; major="${major#*:}"
[ "$major" -ge 25 ] || { echo "record-staged-packages: staged docker.io $docker_ver speaks API < 1.44; current Docker daemons refuse it" >&2; exit 1; }
awk -F '\t' '$1 == "docker-compose-v2" { found = 1 } END { exit !found }' "$OUT" \
  || { echo "record-staged-packages: docker-compose-v2 is not staged" >&2; exit 1; }
