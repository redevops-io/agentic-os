#!/bin/bash
# One command: build the Projects UI from its branch and drive W2 through the installed-style app in Chromium (FIXTURE-TESTED: a Chatwoot simulator on loopback).
#   packaging/acceptance/w2_demo/run.sh [out dir]
# Needs: node, Playwright + axe-core under $PW_ROOT, Chromium for Playwright, the UI worktree below (npm ci done; it is only READ and built, never edited), W2_PYTHON and W2_RC.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
WT=$(cd "$HERE/../../.." && pwd)
UI=${W2_UI_WORKTREE:-$HOME/projects/wt/redevops-projects-int-ui}
export W2_PYTHON=${W2_PYTHON:?set W2_PYTHON to an interpreter with the project dependencies}
export W2_RC=${W2_RC:?set W2_RC to a runtime-contracts checkout with the integration contracts}
export PW_ROOT=${PW_ROOT:-$HOME/projects/wt/uiroot}
OUT=${1:-$HOME/qualification/integrations-assessment/w2-demo}
STAMP=$(date +%Y%m%d-%H%M%S); SCRATCH=${TMPDIR:-/private/tmp}/w2-demo-$STAMP
mkdir -p "$SCRATCH" "$OUT"
( cd "$UI" && env -i HOME="$HOME" PATH=/usr/bin:/bin:/opt/homebrew/bin VITE_PROJECTS_API=/ npx vite build --outDir "$SCRATCH/ui" --emptyOutDir >/dev/null ) || { echo "UI build failed"; exit 3; }
( cd "$UI" && git rev-parse HEAD ) > "$OUT/ui-pin.txt" 2>/dev/null
rm -f "$OUT"/[0-9][0-9]-*.png "$OUT"/evidence.json
cd "$WT" && env -i HOME="$HOME" PATH=/usr/bin:/bin:/opt/homebrew/bin PW_ROOT="$PW_ROOT" W2_PYTHON="$W2_PYTHON" W2_RC="$W2_RC" TMPDIR="${TMPDIR:-/private/tmp}" LANG=en_US.UTF-8 \
  node "$HERE/w2_demo.mjs" "$OUT" "$SCRATCH/run" "$SCRATCH/ui"
