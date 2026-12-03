#!/bin/bash
# The sidecar entry point for the W1 demonstration. The demo starts it with a minimal environment, so the locations come from the environment the driver
# passes (W1_WORKTREE: this checkout; W1_RC: a runtime-contracts checkout that carries runtime_contracts.integration and .business; W1_PYTHON: an interpreter
# with the project's dependencies). There are no defaults: a demonstration that guesses where its code is shows the wrong code.
: "${W1_WORKTREE:?set W1_WORKTREE to this checkout}" "${W1_RC:?set W1_RC to a runtime-contracts checkout with the integration contracts}" "${W1_PYTHON:?set W1_PYTHON}"
export PYTHONPATH="$W1_WORKTREE:$W1_RC"
exec "$W1_PYTHON" "$W1_WORKTREE/packaging/sidecar_main.py" "$@"
