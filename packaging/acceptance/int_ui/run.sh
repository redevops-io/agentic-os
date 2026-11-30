#!/bin/bash
# One command: build the Projects UI from its branch and drive the integration screens in Chromium against the installed-style app (FIXTURE-TESTED: simulators).
#   packaging/acceptance/int_ui/run.sh [out dir]
# Needs: node, Playwright + axe-core under $PW_ROOT, Chromium for Playwright, the UI worktree below (npm ci done), W1_PYTHON and W1_RC.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
UI=${INT_UI_WORKTREE:-$HOME/projects/wt/redevops-projects-int-ui}
export W1_PYTHON=${W1_PYTHON:?set W1_PYTHON to an interpreter with the project dependencies}
export W1_RC=${W1_RC:?set W1_RC to a runtime-contracts checkout with the integration contracts}
export PW_ROOT=${PW_ROOT:-$HOME/projects/wt/uiroot}
OUT=${1:-$HOME/qualification/integrations-assessment/ui-workstream}
STAMP=$(date +%Y%m%d-%H%M%S); SCRATCH=${TMPDIR:-/private/tmp}/int-ui-$STAMP
mkdir -p "$SCRATCH" "$OUT"
( cd "$UI" && env -i HOME="$HOME" PATH=/usr/bin:/bin:/opt/homebrew/bin VITE_PROJECTS_API=/ npx vite build --outDir "$SCRATCH/ui" --emptyOutDir >/dev/null ) || { echo "UI build failed"; exit 3; }
rm -f "$OUT"/[0-9][0-9]-*.png "$OUT"/evidence.json
env -i HOME="$HOME" PATH=/usr/bin:/bin:/opt/homebrew/bin PW_ROOT="$PW_ROOT" W1_PYTHON="$W1_PYTHON" W1_RC="$W1_RC" TMPDIR="${TMPDIR:-/private/tmp}" LANG=en_US.UTF-8 \
  node "$HERE/int_ui.mjs" "$OUT" "$SCRATCH/run" "$SCRATCH/ui"
