#!/bin/bash
# The sidecar entry point for the W2 demonstration. The demo starts it with a minimal environment, so the locations come from the environment the driver
# passes (W2_WORKTREE: this checkout; W2_RC: a runtime-contracts checkout that carries runtime_contracts.integration and .business; W2_PYTHON: an interpreter
# with the project's dependencies). There are no defaults: a demonstration that guesses where its code is shows the wrong code.
: "${W2_WORKTREE:?set W2_WORKTREE to this checkout}" "${W2_RC:?set W2_RC to a runtime-contracts checkout with the integration contracts}" "${W2_PYTHON:?set W2_PYTHON}"
export PYTHONPATH="$W2_WORKTREE:$W2_RC"
exec "$W2_PYTHON" "$W2_WORKTREE/packaging/sidecar_main.py" "$@"
