"""Drive the Chatwoot SIMULATOR's state from outside its process (the demonstration's stand-in for 'a customer writes' and 'a person answers in the dashboard').

    python sim_ctl.py <sim db> open  <channel> <name> <phone-or-email> [source_id]          -> {"conversation": N}
    python sim_ctl.py <sim db> say   <conversation> <text> [age_hours]                      -> {"deliveries": [{"body": ..., "headers": {...}}]}   (signed with the demo secret)
    python sim_ctl.py <sim db> agent <conversation> <text>                                  -> {"deliveries": [...]}
    python sim_ctl.py <sim db> fault <mode>                                                  -> {}
    python sim_ctl.py <sim db> state                                                         -> messages, assignments, status
FIXTURE only. Nothing here talks to a network.
"""
import json
import sys
import time

from agentic_os.integration.chatwoot_sim import ChatwootSim

SECRET = "demo-chatwoot-secret-0001"
db, cmd, *a = sys.argv[1:]
sim = ChatwootSim(db, echo_returns="both")
out: dict = {}
if cmd == "open":
    channel, name, ident = a[0], a[1], a[2]
    kw = {"phone": ident, "source_id": ident.lstrip("+")} if channel == "whatsapp" else {"email": ident, "source_id": ident} if channel == "email" else {"source_id": ident}
    if len(a) > 3:
        kw["source_id"] = a[3]
    out["conversation"] = sim.open_conversation(channel=channel, name=name, **kw)
elif cmd in ("say", "agent"):
    cid, text = int(a[0]), a[1]
    if cmd == "say":
        sim.inbound(cid, text, at=time.time() - (float(a[2]) * 3600 if len(a) > 2 else 0))
    else:
        sim.agent_reply(cid, text)
    out["deliveries"] = [{"body": b.decode(), "headers": h} for b, h in sim.drain(SECRET)]
elif cmd == "drain":
    out["deliveries"] = [{"body": b.decode(), "headers": h} for b, h in sim.drain(SECRET)]
elif cmd == "fault":
    sim.arm_fault(a[0])
elif cmd == "state":
    cs = {}
    for m in sim.messages():
        cs.setdefault(m["conversation_id"], []).append({"type": m["message_type"], "private": bool(m["private"]), "content": m["content"]})
    out["messages"] = cs
    out["conversations"] = {c: {"status": sim.conversation(c)["status"], "assignee_id": sim.conversation(c)["assignee_id"]} for c in cs}
    out["attempts"] = len(sim.attempts())
print(json.dumps(out))
