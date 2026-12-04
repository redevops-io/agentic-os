"""A second server process for tests/test_compensation_undo_authority.py: it opens the same durable files, rebuilds the mission and has a
person's retry send the undo slowly. It writes ``sending`` as it starts the call and one line to the calls file per call that reaches the
operator. Run as ``python -m tests._undo_child <dir> <mission id> <dir for markers>``."""
from __future__ import annotations

import sys
import time
from pathlib import Path

from agentic_os.evidence_query.authz import StaticCeiling
from agentic_os.mission.authority import Grant
from tests._principals import authn
from tests.test_compensation_dispatch import World


def main(directory: str, mission_id: str, markers: str) -> int:
    marks = Path(markers)
    w = World(Path(directory), grants=(Grant("*"), Grant("compensate:*", max_calls=2)))

    def slow_undo(_):
        with open(marks / "calls", "a", encoding="utf-8") as fh:
            fh.write("undo\n")
        (marks / "sending").write_text("1")
        time.sleep(float((marks / "delay").read_text()))
        return {"undone": True, "executed": True}
    w.client._handlers["res.undo_a"] = slow_undo
    rt = w.boot()
    rt.rehydrate(mission_id)
    rt.grant_resume(mission_id, principal=authn("owner", tenant="acme"), ceiling=StaticCeiling({"evidence.acme"}), scope="acme")
    rt.compensation_intervention(mission_id, "retry", reason="try the undo again", principal=World.decider("child"))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:4]))
