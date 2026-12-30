#!/bin/bash
# shot.sh OUT NAME: a screenshot of the whole screen (what the user sees) -> OUT/shots/NAME.png. Needs ImageMagick (import).
# In a session.sh session, source OUT/session.env first (or set UI_AUDIT_ENV to it).
set -eu
out=${1:?usage: shot.sh OUT NAME}; name=${2:?NAME}
[ -n "${UI_AUDIT_ENV:-}" ] && [ -f "$UI_AUDIT_ENV" ] && . "$UI_AUDIT_ENV"
mkdir -p "$out/shots"
import -window root "$out/shots/$name.png"
echo "$out/shots/$name.png"
