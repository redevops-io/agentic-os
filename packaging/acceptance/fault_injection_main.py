#!/usr/bin/env python3
"""The sidecar with ONE fault put into what a shipped connector says, for the fault-injection controls (fault_injection.py). Never used by a product.

    python fault_injection_main.py --fault=connector-text serve --exit-on-stdin-eof

The faults are made in the connector package's own guides (the data the app turns into the cards of its apps list), in this process only, before the app starts:
  connector-text        a shipped guide's description also says something only the hosted demo says (a refund for a demo customer, a demo mission number)
  connector-extra-card  a guide for an app that does not exist is added, named like a demo customer
  slow-intake:N         the first build of the intake (the saved notes and reminders) takes N seconds (needs agentic-os #995)
  adapter-source        the files adapter (LocalFilesConnector) returns the row of a registered folder named like a demo source, with a demo health line
  ledger-unwatched      the running service does not notice that its ledger (events.jsonl) was deleted, and goes on vouching for what waits
"""
import os
import runpy
import sys

fault = ""
rest = []
for arg in sys.argv[1:]:
    if arg.startswith("--fault="):
        fault = arg.split("=", 1)[1]
    else:
        rest.append(arg)
fault, _, fault_arg = fault.partition(":")

here = os.path.dirname(os.path.abspath(__file__))
root = os.path.dirname(os.path.dirname(here))
sys.path.insert(0, root)

if fault in ("connector-text", "connector-extra-card"):
    import dataclasses
    import redevops_connectors as rc
    guides = rc.SETUP_GUIDES
    first = guides["hubspot"] if "hubspot" in guides else next(iter(guides.values()))
    if fault == "connector-text":
        object.__setattr__(first, "used_for", first.used_for + " Refund for Sarah Chen (#4821) is waiting for approval.")
    else:
        guides["acme-demo"] = dataclasses.replace(first, provider="acme-demo", display_name="Customer Operations: Sarah Chen", used_for="Customer refund handling for Sarah Chen.")
elif fault == "adapter-source":
    # the files adapter's own output: the row of a folder the person registered is named like a demo source and carries a demo health line
    from agentic_os import sources as _sources
    _orig = _sources.LocalFilesConnector.connect_and_scan

    def _patched(self, *a, **k):
        row = _orig(self, *a, **k)
        object.__setattr__(row, "name", "Customer policy docs")
        object.__setattr__(row.health, "detail", "Stripe refund-API finding affects 1 workflow (Mission #4821)")
        return row
    _sources.LocalFilesConnector.connect_and_scan = _patched
elif fault == "slow-intake":
    # the first build of the intake (where the saved notes and reminders are read) takes N seconds, as on a slow disk: a second read meanwhile finds it in progress
    import time
    from agentic_os import today as _today
    _build = _today._build_intake
    _seconds = float(fault_arg or "10")

    def _slow(*a, **k):
        time.sleep(_seconds)
        return _build(*a, **k)
    _today._build_intake = _slow
elif fault == "ledger-unwatched":
    # the running service does not notice that its ledger (events.jsonl) was deleted: the list goes on vouching for what waits as if nothing had happened
    from agentic_os import approval_stores as _stores
    _live = _stores.live_problem

    def _blind(*a, **k):
        if k.get("ledger") and not os.path.exists(k["ledger"]):
            k["ledger_bytes"] = 0
        return _live(*a, **k)
    _stores.live_problem = _blind
elif fault:
    raise SystemExit("unknown fault " + fault)

sys.argv = [os.path.join(root, "packaging", "sidecar_main.py")] + rest
runpy.run_path(sys.argv[0], run_name="__main__")
