"""Run the calendar simulator (``calendar_sim``) as a process: a Google- and Graph-shaped calendar on loopback, with the harness routes of the demonstration
(``/_sim/...``: what the owner does in their own calendar app). FIXTURE only; never a real provider.

    python -m agentic_os.integration.calendar_sim_server <db file> <port> <credential> [<credential> ...]
"""
from __future__ import annotations

import sys

from . import calendar_sim


def main(argv) -> int:
    db, port, creds = argv[0], int(argv[1]), argv[2:]
    cal = calendar_sim.CalendarSim(db)
    for c in creds:
        cal.add_credential(c, "demo")
    srv, th = calendar_sim.serve(cal, "127.0.0.1", port)
    print(f"calendar simulator listening on 127.0.0.1:{srv.server_address[1]}", flush=True)
    th.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
