"""The sidecar of the real-service run as its own process, so that the harness can kill -9 it by its own pid in the middle of a post.

    python real_w3_child.py <w1 dir> <w3 dir> <postiz base url> <vibexgen url> <effect id>

It builds W1 and W3 from the two directories (the same files the harness wrote) and runs the approved effect once. Nothing here is a test; it has no output of interest.
"""
import os
import sys

from agentic_os.integration import w1_service, w3_service

root, w3dir, _pz, _vx, effect_id = sys.argv[1:6]
svc = w1_service.W1Service(root, w1_service.load_config(root))
mount = w3_service.W3Mount(svc, w3dir, w3_service.load_config(w3dir))
mount.service.execute(effect_id)
