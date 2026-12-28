"""Test only; nothing here ships. The packaged sidecar entry with the start check of the approval records switched off: what a build without that
check does. It is the product that misbehaves, for tests of a gate that must be able to say so (packaging/acceptance/damaged_store_fixture.py).

usage: _unchecked_entry.py serve [--exit-on-stdin-eof]
"""
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [REPO, os.path.join(REPO, "packaging")]

from agentic_os import approval_stores  # noqa: E402

approval_stores.inspect_startup = lambda env, **kwargs: approval_stores.Findings()

import sidecar_main  # noqa: E402

sys.exit(sidecar_main.main(sys.argv[1:]))
