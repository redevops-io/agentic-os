#!/usr/bin/env bash
# What run_linux_lima.sh copies of a checkout into the VM, and whether that checkout is its commit:
#
#   checkout_state.sh dirty   REPO   prints 1 when a tracked file differs from HEAD, any untracked file that is not ignored exists
#                                    (uv.lock aside) or git status cannot be read, else 0
#   checkout_state.sh overlay REPO   prints, NUL-separated, the TRACKED files under packaging/acceptance/integrated_journey and
#                                    deploy/apps that exist in the working tree: never an ignored or untracked file (deploy/apps/.suite/
#                                    holds a suite's keys), and it refuses outright if a listed path is a suite state folder or a keys file
set -euo pipefail
MODE="${1:-}"; REPO="${2:-}"
[ -n "$REPO" ] && [ -d "$REPO" ] || { echo "usage: $0 dirty|overlay REPO" >&2; exit 2; }
case "$MODE" in
  dirty)                                                     # a status that cannot be read is not a clean checkout
    st="$(git -C "$REPO" status --porcelain --untracked-files=all -- . ':!uv.lock' 2>/dev/null)" || { echo 1; exit 0; }
    if [ -n "$st" ]; then echo 1; else echo 0; fi ;;
  overlay)
    git -C "$REPO" ls-files -z --cached -- packaging/acceptance/integrated_journey deploy/apps | while IFS= read -r -d '' f; do
      case "/$f" in
        */.suite/*|*/keys.env|*/keys.env.*) echo "refusing to copy $f: a suite's state or keys never leave this machine" >&2; exit 3 ;;
      esac
      if [ -f "$REPO/$f" ] && [ ! -L "$REPO/$f" ]; then printf '%s\0' "$f"; fi
    done ;;
  *) echo "usage: $0 dirty|overlay REPO" >&2; exit 2 ;;
esac
