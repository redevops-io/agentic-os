"""Child process for the crash and concurrency tests. ``python -m tests.outbound_child <root> <task> [...]``; it opens the SAME files as the parent.

tasks:  send <args.json> [die_at <point>]      one gateway call (``comms.send``); with ``die_at`` the process kills itself with SIGKILL at that point
        send_many <args.json> <n>              n calls with the same arguments, one after another (a retrying client)
Prints one JSON line with the call's status and receipt state, or nothing if it died.
"""
from __future__ import annotations

import json
import sys

from tests.outbound_world import World, die_at


def main(argv):
    root, task = argv[0], argv[1]
    if task == "send":
        args = json.load(open(argv[2]))
        hooks = die_at(argv[4]) if len(argv) > 3 and argv[3] == "die_at" else None
        w = World(root, hooks=hooks, fresh=False)
        r = w.send(args, protocol="child")
        print(json.dumps({"status": r.status.value, "state": (r.output or {}).get("state"), "code": (r.output or {}).get("code")}))
    elif task == "send_many":
        args = json.load(open(argv[2]))
        w = World(root, fresh=False)
        out = []
        for _ in range(int(argv[3])):
            r = w.send(args, protocol="child")
            out.append((r.status.value, (r.output or {}).get("state")))
        print(json.dumps(out))


if __name__ == "__main__":
    main(sys.argv[1:])
