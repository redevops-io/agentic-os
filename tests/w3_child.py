"""Child process for the W3 crash tests. ``python -m tests.w3_child <root> <task> <args.json> [die_at <point>]``: opens the SAME files as the parent, recreates the same synthetic file
(deterministic), and makes one gateway call; with ``die_at`` the process kills itself with SIGKILL at that point of the outbox. Prints one JSON line, or nothing if it died."""
from __future__ import annotations

import json
import sys

from tests.outbound_world import die_at
from tests.w3_world import W3World


def main(argv):
    root, task, path = argv[0], argv[1], argv[2]
    hooks = die_at(argv[4]) if len(argv) > 3 and argv[3] == "die_at" else None
    w = W3World(root, hooks=hooks, fresh=False)
    w.asset("a1")                                                       # the same file as the parent's (id and bytes are derived from the name)
    args = json.load(open(path))
    r = w.publish(task, args, protocol="child")
    print(json.dumps({"status": r.status.value, "state": (r.output or {}).get("state"), "code": (r.output or {}).get("code")}))


if __name__ == "__main__":
    main(sys.argv[1:])
