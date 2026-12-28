"""Test only; nothing here ships. The packaged sidecar entry with one injected process death at a chosen step of writing the approval records.
The death is ``os._exit``: as with a kill, nothing is flushed, closed or cleaned up.

``TEST_CRASH_PLAN`` names a JSON file ``{"arm": <path>, "log": <path>, "at": "" | "<n>:<mode>"}``. Steps are counted only while the arm file
exists. A step is one durable write: an append to the approval ledger (``writes/events.jsonl``), a write of a request's row (``insert``,
``claim``, ``finish``), or the installation of an application, which is the execution. With ``at`` empty each step is logged, one per line.
Modes: ``before`` (die before step n), ``after`` (right after it), and for a ledger append ``torn`` (half of the record written, the
checkpoint not moved) and ``unanchored`` (the record durable, the checkpoint not moved).

usage: _crash_entry.py serve [--exit-on-stdin-eof]
"""
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [REPO, os.path.join(REPO, "packaging")]

with open(os.environ["TEST_CRASH_PLAN"], encoding="utf-8") as _fh:
    PLAN = json.load(_fh)
DIED = 77
_count = [0]


def step(name, run, **partial):
    if not os.path.exists(PLAN["arm"]):
        return run()
    _count[0] += 1
    if not PLAN["at"]:
        with open(PLAN["log"], "a", encoding="utf-8") as fh:
            fh.write(name + "\n")
        return run()
    number, mode = PLAN["at"].split(":")
    if _count[0] != int(number):
        return run()
    if mode == "before":
        os._exit(DIED)
    if mode in partial:
        partial[mode]()
    else:
        assert mode == "after", (mode, name)
        run()
    os._exit(DIED)


from agentic_os.mission.store import EventStore  # noqa: E402

_append = EventStore.append


def append(self, type, mission_id, payload):
    path = str(self._path or "")
    if os.path.basename(path) != "events.jsonl" or os.path.basename(os.path.dirname(path)) != "writes":
        return _append(self, type, mission_id, payload)

    def run():
        return _append(self, type, mission_id, payload)

    def torn():
        anchor = path + ".anchor"
        size = os.path.getsize(path) if os.path.exists(path) else 0
        checkpoint = None
        if os.path.exists(anchor):
            with open(anchor, "rb") as fh:
                checkpoint = fh.read()
        run()
        os.truncate(path, size + (os.path.getsize(path) - size) // 2)
        if checkpoint is None:
            if os.path.exists(anchor):
                os.remove(anchor)
        else:
            with open(anchor, "wb") as fh:
                fh.write(checkpoint)

    def unanchored():
        self._write_anchor = lambda: os._exit(DIED)            # reached only after the record is written and flushed
        run()
    return step(f"ledger {type}", run, torn=torn, unanchored=unanchored)


EventStore.append = append

from agentic_os.governed_writes.service import _SerialDb  # noqa: E402

_execute = _SerialDb.execute
ROW_WRITES = {"INSERT INTO requests(": "insert", "UPDATE requests SET state=?, approver=?": "claim",
              "UPDATE requests SET state=?, finished=?": "finish"}


def execute(self, sql, parameters=()):
    kind = next((k for start, k in ROW_WRITES.items() if sql.startswith(start)), None)
    if kind is None:
        return _execute(self, sql, parameters)
    return step(f"list {kind}", lambda: _execute(self, sql, parameters))


_SerialDb.execute = execute

from agentic_os.app_definitions import AppStore  # noqa: E402

_install = AppStore.install


def install(self, *args, **kwargs):
    return step("execute install", lambda: _install(self, *args, **kwargs))


AppStore.install = install

import sidecar_main  # noqa: E402

sys.exit(sidecar_main.main(sys.argv[1:]))
