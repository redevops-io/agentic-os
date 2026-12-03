"""Run the provider simulator (``sim``) as a process: a Twenty-shaped CRM and a message endpoint on loopback. FIXTURE only; never a real provider.

    python -m agentic_os.integration.sim_server <db file> <port> <credential> [<credential> ...]
"""
from __future__ import annotations

import sys
import threading

from . import sim


def main(argv) -> int:
    db, port, creds = argv[0], int(argv[1]), argv[2:]
    backend = sim.SimBackend(db)
    for c in creds:
        backend.add_credential(c, "demo")
    srv, th = sim.serve(backend, "127.0.0.1", port)
    print(f"simulator listening on 127.0.0.1:{srv.server_address[1]}", flush=True)
    th.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
