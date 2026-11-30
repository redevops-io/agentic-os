"""Serve the Chatwoot SIMULATOR on loopback (FIXTURE only):  python sim_server.py <db> <port> <token>"""
import sys

from agentic_os.integration.chatwoot_sim import ChatwootSim, serve

db, port, token = sys.argv[1], int(sys.argv[2]), sys.argv[3]
sim = ChatwootSim(db, echo_returns="both")
sim.add_token(token)
srv, th = serve(sim, "127.0.0.1", port)
print(f"chatwoot simulator listening on 127.0.0.1:{srv.server_address[1]}", flush=True)
th.join()
