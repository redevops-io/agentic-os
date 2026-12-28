"""Kill points and mutants, installed by wrapping product classes at import time. No product file is edited (the same technique as
``tests/_crash_entry.py``). Runs inside the child process only.

A death is ``SIGKILL`` of the process itself, at the named step: nothing is flushed, closed or cleaned up. Before it, a marker file records
the point and the product source lines on the stack.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import threading

_SCOPE = os.sep + os.path.join("agentic_os", "mission") + os.sep
_tls = threading.local()


class Control:
    def __init__(self, spec: dict) -> None:
        self.run_dir = spec["run_dir"]
        self.kill = spec.get("kill") or {}
        self.window = spec.get("window") or {}
        self.armed = False
        self.hits = 0
        self.lines = 0
        self.in_window = False
        self.capabilities: dict[str, str] = {}          # node id -> capability, learned from events
        self.trace_path = os.path.join(self.run_dir, f"trace-{spec['index']}.jsonl")
        self.marker_path = os.path.join(self.run_dir, f"killed-{spec['index']}.json")
        self.lock = threading.Lock()

    # ── points ──────────────────────────────────────────────────────────────
    def matches(self, name: str, capability: str) -> bool:
        k = self.kill
        return bool(self.armed and k.get("point") == name and (not k.get("capability") or k["capability"] == capability))

    def point(self, name: str, capability: str = "") -> None:
        if not self.armed:
            return
        with self.lock:
            with open(self.trace_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"point": name, "capability": capability}) + "\n")
        if self.window:
            self._window(name, capability)
        if self.matches(name, capability):
            self.hits += 1
            if self.hits == int(self.kill.get("hit", 1)):
                self.die(name, capability)

    def die(self, name: str, capability: str, **extra) -> None:
        stack, frame = [], sys._getframe()
        while frame is not None and len(stack) < 6:
            path = frame.f_code.co_filename
            if _SCOPE in path:
                stack.append(f"{os.path.basename(path)}:{frame.f_lineno}:{frame.f_code.co_name}")
            frame = frame.f_back
        with open(self.marker_path, "w", encoding="utf-8") as fh:
            json.dump({"point": name, "capability": capability, "product_stack": stack, **extra}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.kill(os.getpid(), signal.SIGKILL)

    # ── a random point inside a named window: the k-th product line executed in it ────────────────────────
    def _window(self, name: str, capability: str) -> None:
        w = self.window
        if w.get("capability") and w["capability"] != capability:
            return
        if name == w["open"] and not self.in_window and self.lines == 0:
            self.in_window = True
            frame = sys._getframe()
            while frame is not None:                    # frames already running are traced too
                if _SCOPE in frame.f_code.co_filename:
                    frame.f_trace = self._line
                frame = frame.f_back
            sys.settrace(self._call)
        elif name == w["close"] and self.in_window:
            self.in_window = False
            sys.settrace(None)
            with open(os.path.join(self.run_dir, "window-lines.json"), "w", encoding="utf-8") as fh:
                json.dump({"lines": self.lines}, fh)

    def _call(self, frame, event, arg):
        return self._line if self.in_window and _SCOPE in frame.f_code.co_filename else None

    def _line(self, frame, event, arg):
        if not self.in_window:
            return None
        if event == "line":
            self.lines += 1
            if self.lines == self.window.get("line"):
                self.in_window = False
                sys.settrace(None)
                where = f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}:{frame.f_code.co_name}"
                self.die("window:line", self.window.get("capability", ""), line=self.lines, at=where)
        return self._line


def install(control: Control, run_dir: str) -> None:
    from agentic_os._platform import files
    from agentic_os.mission.authority import AuthorityGuard, SqliteLedger
    from agentic_os.mission.reconcile_jobs import ReconcileJobs
    from agentic_os.mission.store import EventStore

    log_path = os.path.join(run_dir, "state", "events.jsonl")

    def lease_capability(ledger, lease_id: str) -> str:
        record = ledger.lease_get(lease_id)
        return str(((record or {}).get("meta") or {}).get("capability") or "")

    reserve = SqliteLedger.reserve_lease

    def reserve_lease(self, lease_id, key, deltas, limits, rate=None, now=None, meta=None):
        capability = str((meta or {}).get("capability") or "")
        control.point("ledger.reserve_lease:before", capability)
        out = reserve(self, lease_id, key, deltas, limits, rate, now, meta)
        control.point("ledger.reserve_lease:after", capability)
        return out

    dispatch = SqliteLedger.lease_dispatch_once

    def lease_dispatch_once(self, lease_id):
        capability = lease_capability(self, lease_id)
        control.point("ledger.dispatch_once:before", capability)
        won = dispatch(self, lease_id)
        if won:
            control.point("ledger.dispatch_once:after", capability)
        return won

    annotate = SqliteLedger.lease_annotate

    def lease_annotate(self, lease_id, **fields):
        out = annotate(self, lease_id, **fields)
        if "dispatched_at" in fields:
            control.point("ledger.annotate_dispatch:after", lease_capability(self, lease_id))
        return out

    settle = SqliteLedger.lease_settle

    def lease_settle(self, lease_id, actual=None):
        capability = lease_capability(self, lease_id)
        control.point("ledger.settle:before", capability)
        out = settle(self, lease_id, actual)
        control.point("ledger.settle:after", capability)
        return out

    settle_dispatch = AuthorityGuard.resolve_dispatch

    def resolve_dispatch(self, binding, executed, fields, **kwargs):
        capability = lease_capability(self.ledger, binding[0])
        control.point("ledger.reconcile:before", capability)
        won = settle_dispatch(self, binding, executed, fields, **kwargs)
        if won:
            control.point("ledger.reconcile:after", capability)
        return won

    AuthorityGuard.resolve_dispatch = resolve_dispatch

    reconcile = SqliteLedger.lease_reconcile

    def lease_reconcile(self, lease_id, executed, actual=None):
        capability = lease_capability(self, lease_id)
        control.point("ledger.reconcile:before", capability)
        out = reconcile(self, lease_id, executed, actual)
        control.point("ledger.reconcile:after", capability)
        return out

    SqliteLedger.reserve_lease = reserve_lease
    SqliteLedger.lease_dispatch_once = lease_dispatch_once
    SqliteLedger.lease_annotate = lease_annotate
    SqliteLedger.lease_settle = lease_settle
    SqliteLedger.lease_reconcile = lease_reconcile

    append = EventStore.append

    def traced_append(self, type, mission_id, payload):
        if str(self._path or "") != log_path:
            return append(self, type, mission_id, payload)
        node = payload.get("node_id") or ""
        capability = payload.get("capability") or control.capabilities.get(node, "")
        if node and capability:
            control.capabilities[node] = capability
        prefix = f"log.append:{type}"
        control.point(f"{prefix}:before", capability)

        def run():
            return append(self, type, mission_id, payload)

        if control.matches(f"{prefix}:torn", capability):
            anchor = log_path + ".anchor"
            size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
            checkpoint = None
            if os.path.exists(anchor):
                with open(anchor, "rb") as fh:
                    checkpoint = fh.read()
            run()
            os.truncate(log_path, size + (os.path.getsize(log_path) - size) // 2)
            if checkpoint is not None:
                with open(anchor, "wb") as fh:
                    fh.write(checkpoint)
            elif os.path.exists(anchor):
                os.remove(anchor)
            control.point(f"{prefix}:torn", capability)
        if control.matches(f"{prefix}:unanchored", capability):
            self._write_anchor = lambda: control.point(f"{prefix}:unanchored", capability)   # reached once the record is flushed
        _tls.append = (prefix, capability)
        try:
            out = run()
        finally:
            _tls.append = None
        control.point(f"{prefix}:after", capability)
        return out

    EventStore.append = traced_append

    replace = files.replace_file

    def replace_file(src, dst, *args, **kwargs):
        current = getattr(_tls, "append", None)
        if current and str(dst) == log_path + ".anchor":
            control.point(f"{current[0]}:anchor_tmp_written", current[1])
        return replace(src, dst, *args, **kwargs)

    files.replace_file = replace_file

    resolve = ReconcileJobs.resolve

    def traced_resolve(self, job_id, owner, token, **kwargs):
        control.point("jobs.resolve:before")
        return resolve(self, job_id, owner, token, **kwargs)

    ReconcileJobs.resolve = traced_resolve


# ── negative controls: deliberate defects in the running runtime. Each one must be DETECTED by the judge ──────────────────────────────
def mutate(name: str) -> None:
    from agentic_os.mission.runtime import MissionRuntime

    # The runtime stops a restarted run from sending again, and stops a dispatch that holds no reservation, with several independent
    # checks. A negative control removes every one of them, so that the judge has a defect to see; a hold control removes one and the
    # run must still hold, which shows the others at work. These replace private methods: a renamed method leaves the line inert and the
    # control reports that it was not detected.
    if name == "no_lease_check":
        MissionRuntime._lease_of = lambda self, m, node_id: None
        MissionRuntime._unresolved_dispatch = lambda self, mission_id, node_id: None
        MissionRuntime._dispatch_reservation = lambda self, *args, **kwargs: ("unaccounted", None)
    elif name == "no_lease_no_log":
        MissionRuntime._lease_of = lambda self, m, node_id: None
        MissionRuntime._unresolved_dispatch = lambda self, mission_id, node_id: None
    elif name == "no_lease_no_refusal":
        MissionRuntime._lease_of = lambda self, m, node_id: None
        MissionRuntime._dispatch_reservation = lambda self, *args, **kwargs: ("unaccounted", None)
    elif name == "resend_on_unknown":
        def resend(self, m, plan, node):
            ent = self._lease_of(m, node.id)
            world = self._world(m.id)
            inputs = self._resolve_inputs(m, world, node)
            inputs["_exec_auth"] = {"lease_id": ent[0], "tenant": m.tenant, "mission_id": m.id, "node_id": node.id,
                                    "attempt": ent[3], "envelope_digest": ent[2]}
            self.store.append("NodeDispatched", m.id, {"node_id": node.id, "capability": node.capability})
            try:
                result = self._executor_for(m).run(node, inputs)
            except Exception as e:  # noqa: BLE001
                return self._fail_node(m, plan, world, node, e)
            return self._finish(m, plan, world, node, result)

        MissionRuntime._refuse_redispatch = resend
    elif name == "no_dispatch_authority_check":
        MissionRuntime._execution_refusal = lambda self, *args, **kwargs: None
        MissionRuntime._dispatch_reservation = lambda self, *args, **kwargs: ("unaccounted", None)
    else:
        raise ValueError(f"unknown mutant {name!r}")
