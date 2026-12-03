"""The native backend, driver side: the Mission Runtime of this tree in a child process (``native_child.py``)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from . import StatePaths

REPO = Path(__file__).resolve().parents[3]

#: every point at which the child can be made to die, by name. ``<Type>`` is an event type of the mission log.
KILL_POINTS = {
    "ledger.reserve_lease:before": "no reservation yet",
    "ledger.reserve_lease:after": "reserved, not marked dispatched",
    "ledger.dispatch_once:before": "reserved, about to be marked dispatched",
    "ledger.dispatch_once:after": "reservation DISPATCHED, nothing else recorded",
    "ledger.annotate_dispatch:after": "reservation DISPATCHED and annotated, NodeDispatched not appended",
    "log.append:<Type>:before": "the event is not written",
    "log.append:<Type>:torn": "half of the record written, anchor not moved",
    "log.append:<Type>:unanchored": "record written and flushed, anchor not started",
    "log.append:<Type>:anchor_tmp_written": "record durable, new anchor written to its temporary file, not renamed",
    "log.append:<Type>:after": "record and anchor written",
    "operator.invoke:before": "about to send the request",
    "operator.invoke:after": "the provider's reply is in memory, nothing recorded",
    "ledger.settle:before": "reply handled, reservation not settled",
    "ledger.settle:after": "reservation SETTLED, success not yet in the log",
    "ledger.reconcile:before": "reconciliation decided, ledger not moved",
    "ledger.reconcile:after": "ledger moved by reconciliation, log not yet",
    "probe:before_lookup": "reconciliation probe about to ask the provider",
    "probe:after_lookup": "the provider answered the probe, nothing recorded",
    "jobs.resolve:before": "mission reconciled, reconcile job still claimed",
}


class NativeBackend:
    name = "native"
    version = "1"
    kill_points = KILL_POINTS

    def command(self) -> list[str]:
        return [sys.executable, str(Path(__file__).with_name("native_child.py"))]

    def environment(self, run_dir: Path) -> dict[str, str]:
        """An allowlist: no credential, no approval secret and nothing else from the caller reaches the child."""
        home, tmp = run_dir / "home", run_dir / "tmp"
        home.mkdir(exist_ok=True)
        tmp.mkdir(exist_ok=True)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(tmp), "LANG": "C.UTF-8", "PYTHONPATH": str(REPO),
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "no_proxy": "127.0.0.1,localhost", "NO_PROXY": "127.0.0.1,localhost",
               "AGENTIC_OS_PROFILE": "production",
               "AGENTIC_OS_AUTHORITY_DB": str(self.state_paths(run_dir).ledger_db.with_suffix("")),
               "AGENTIC_OS_REPLAY_DB": str(run_dir / "state" / "replay.db")}
        if os.environ.get("SYSTEMROOT"):
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        return env

    def state_paths(self, run_dir: Path) -> StatePaths:
        state = run_dir / "state"
        return StatePaths(event_log=state / "events.jsonl", ledger_db=state / "authority.db.usage")
