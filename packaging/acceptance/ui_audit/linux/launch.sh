#!/bin/bash
# launch.sh OUT [LAUNCH]: start the app as a user does and wait for its window.
#   LAUNCH a .desktop file (default: the deb's entry, found by name) -> started through the desktop's opener (gtk-launch, exo-open or gio launch)
#   LAUNCH an .AppImage                                              -> run directly, with its own runtime
# Then the window "Agentic Apps R0-prime" (UI_AUDIT_TITLE) is raised and un-maximized, its geometry is printed, and a screenshot is taken.
# Press its buttons with window.py (WebDriver, by text), or click.sh at the geometry printed here.
set -eu
out=${1:?usage: launch.sh OUT [LAUNCH]}
here=$(cd "$(dirname "$0")" && pwd)
[ -n "${UI_AUDIT_ENV:-}" ] && [ -f "$UI_AUDIT_ENV" ] && . "$UI_AUDIT_ENV"
title=${UI_AUDIT_TITLE:-Agentic Apps R0-prime}
launch=${2:-$(grep -l "^Name=$title" /usr/share/applications/*.desktop 2>/dev/null | head -1)}
[ -n "$launch" ] || { echo "no desktop entry named $title: give LAUNCH"; exit 1; }
mkdir -p "$out"
if ! wmctrl -l | grep -q "$title\$"; then
  case "$launch" in
    *.desktop)
      id=$(basename "$launch" .desktop)
      if command -v gtk-launch >/dev/null; then (setsid gtk-launch "$id" >/dev/null 2>&1 &)
      elif command -v exo-open >/dev/null; then (setsid exo-open "$launch" >/dev/null 2>&1 &)
      else (setsid gio launch "$launch" >/dev/null 2>&1 &); fi ;;
    *) (setsid "$launch" >> "$out/app-stdout.log" 2>&1 &) ;;
  esac
fi
for _ in $(seq 1 60); do wmctrl -l | grep -q "$title\$" && break; sleep 0.5; done
wmctrl -l | grep -q "$title\$" || { echo "no window titled $title after 30 s"; exit 1; }
sleep 2
wmctrl -r "$title" -b remove,maximized_vert,maximized_horz || true
wmctrl -a "$title"
wmctrl -lG | awk -v t="$title" 'index($0, t) { print "window geometry (x y w h):", $3, $4, $5, $6; exit }'
"$here/shot.sh" "$out" "launch-$(date +%H%M%S)"
