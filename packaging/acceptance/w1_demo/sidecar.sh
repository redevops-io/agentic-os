#!/bin/bash
# The sidecar entry point of the I-4 worktree for the W1 demonstration (absolute paths: the demo starts it with a minimal environment).
R=/Users/arybach/projects/wt/aos-int-i4
RC=/Users/arybach/projects/wt/rc-int-i2
V=/Users/arybach/projects/wt/aos-user-context/.venv
export PYTHONPATH=$R:$RC
exec $V/bin/python $R/packaging/sidecar_main.py "$@"
