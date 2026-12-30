#!/bin/bash
# click.sh OUT X Y [WAIT] [NAME]: click at screen X,Y with xdotool, wait WAIT seconds (2), then screenshot NAME if given.
set -eu
out=${1:?usage: click.sh OUT X Y [WAIT] [NAME]}; x=${2:?X}; y=${3:?Y}
[ -n "${UI_AUDIT_ENV:-}" ] && [ -f "$UI_AUDIT_ENV" ] && . "$UI_AUDIT_ENV"
xdotool mousemove "$x" "$y" sleep 0.2 click 1
sleep "${4:-2}"
if [ -n "${5:-}" ]; then "$(dirname "$0")/shot.sh" "$out" "$5" >/dev/null; fi
