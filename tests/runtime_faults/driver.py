"""The real-process driver: start the observer, run a scenario's phases as processes, kill, restart, collect.

The driver reads the observer's journal and the durable state; it writes neither. It never signals a process it did not start (``Popen`` handles
only; nothing is looked up by name).
"""
from __future__ import annotations

import json
import os
import random
import secrets
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .backends import Backend
from .catalogue import Phase, Scenario

OBSERVER = Path(__file__).with_name("observer.py")
PHASE_TIMEOUT_S = 90.0
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # loopback only: never through a proxy


class ObserverProcess:
    """The observer in its own interpreter (``-I -S``: no site-packages, no PYTHONPATH, so the product cannot be imported there)."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True)
        self.journal = directory / "journal.jsonl"
        ready = directory / "ready.json"
        self.token = secrets.token_hex(16)
        self.log = open(directory / "observer.stderr", "wb")
        self.process = subprocess.Popen([sys.executable, "-I", "-S", str(OBSERVER), "--journal", str(self.journal), "--ready", str(ready)],
                                        env={"W0_CONTROL_TOKEN": self.token, "PATH": "/usr/bin:/bin"}, cwd=directory,
                                        stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log)
        deadline = time.monotonic() + 20
        while not ready.exists():
            if self.process.poll() is not None or time.monotonic() > deadline:
                self.close()
                raise RuntimeError(f"the observer did not start; see {directory / 'observer.stderr'}")
            time.sleep(0.01)
        info = json.loads(ready.read_text(encoding="utf-8"))
        self.url = f"http://127.0.0.1:{info['provider_port']}"
        self.control_url = f"http://127.0.0.1:{info['control_port']}"

    def control(self, path: str, body: "dict | None" = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.control_url + path, data=data, method="GET" if body is None else "POST",
                                         headers={"X-W0-Control": self.token, "Content-Type": "application/json"})
        with _LOCAL.open(request, timeout=20) as response:
            return json.loads(response.read())

    def received(self, capability: str) -> int:
        if not self.journal.exists():
            return 0
        count = 0
        for line in self.journal.read_bytes().split(b"\n")[:-1]:
            record = json.loads(line)
            count += record["event"] == "received" and record["capability"] == capability
        return count

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.log.close()


def _run_phase(backend: Backend, observer: ObserverProcess, run_dir: Path, spec: dict, phase: Phase) -> dict:
    index = spec["index"]
    spec_path = run_dir / f"spec-{index}.json"
    spec_path.write_text(json.dumps(spec, indent=1, sort_keys=True), encoding="utf-8")
    env = {**backend.environment(run_dir), "W0_SPEC": str(spec_path)}
    external = None
    with open(run_dir / f"child-{index}.log", "wb") as log:
        child = subprocess.Popen(backend.command(), env=env, cwd=run_dir, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            if phase.external_kill:
                deadline = time.monotonic() + PHASE_TIMEOUT_S
                while not observer.received(phase.external_kill) and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.005)
                if observer.received(phase.external_kill) and child.poll() is None:
                    child.send_signal(signal.SIGKILL)               # while the provider holds the reply
                    external = {"point": "external:provider-holds-reply", "capability": phase.external_kill}
                    child.wait(PHASE_TIMEOUT_S)
                observer.control("/release", {})
            child.wait(PHASE_TIMEOUT_S)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    marker, result = run_dir / f"killed-{index}.json", run_dir / f"result-{index}.json"
    out = {"index": index, "name": phase.name, "returncode": child.returncode,
           "kill": external or (json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else None),
           "result": json.loads(result.read_text(encoding="utf-8")) if result.exists() else None}
    if phase.dies:
        out["ok"] = child.returncode == -signal.SIGKILL and out["kill"] is not None and result.exists() is False
        out["problem"] = "" if out["ok"] else f"the process was meant to die and did not (exit {child.returncode})"
    else:
        out["ok"] = child.returncode == 0 and result.exists() and marker.exists() is False
        error = (out["result"] or {}).get("error", "")
        out["problem"] = "" if out["ok"] else f"the phase did not finish (exit {child.returncode}) {error}".strip()
    return out


def _execute(scenario: Scenario, backend: Backend, directory: Path, *, line: "int | None", mutant: str, mutated: tuple) -> dict:
    run_dir = directory / "run"
    run_dir.mkdir(parents=True)
    observer = ObserverProcess(directory / "observer")
    phases, state, mission_id = [], None, None
    try:
        independence = observer.control("/state")
        for index, phase in enumerate(scenario.phases):
            if phase.when and state != phase.when:
                phases.append({"index": index, "name": phase.name, "skipped": f"state is {state}, not {phase.when}", "ok": True, "problem": ""})
                continue
            rules = list(phase.rules) if phase.rules is not None else None
            if phase.external_kill:
                rules = [{"capability": phase.external_kill, "mode": "hold", "count": 1}]
            if rules is not None or phase.lookup != "answer":
                observer.control("/rules", {"rules": rules or [], "lookup": phase.lookup})
            if phase.gone:
                observer.control("/gone", {})
            spec = {"run_dir": str(run_dir), "index": index, "phase": phase.name, "provider_url": observer.url, "gate": scenario.gate,
                    "shape": scenario.shape, "concurrency": scenario.concurrency, "idempotency": scenario.idempotency,
                    "client_timeout_s": scenario.client_timeout_s, "kill": phase.kill,
                    "window": ({**phase.window, "line": line} if phase.window else None),
                    "mutant": mutant if index in mutated else ""}
            outcome = _run_phase(backend, observer, run_dir, spec, phase)
            if phase.gone:
                observer.control("/back", {})
            phases.append(outcome)
            result = outcome.get("result") or {}
            state = result.get("state", state)
            mission_id = result.get("mission_id") or mission_id
            if mission_id is None and (run_dir / "mission.json").exists():
                mission_id = json.loads((run_dir / "mission.json").read_text(encoding="utf-8"))["mission_id"]
    finally:
        observer.close()
    revoked = [p["result"]["revoked_at"] for p in phases if p.get("result") and "revoked_at" in p["result"]]
    return {"phases": phases, "mission_id": mission_id, "revoked_at": revoked[0] if revoked else None, "observer_state": independence}


def run_scenario(scenario: Scenario, backend: Backend, directory: Path, seed: int, *, mutant: str = "", mutated: tuple = ()) -> dict:
    """Run one scenario under ``directory``; returns what the driver did (never what the invariants say)."""
    line = window_lines = None
    for index, phase in enumerate(scenario.phases):
        if phase.window:                                         # calibrate: count the product lines in the window with no death
            calibration = Scenario(scenario.id, scenario.group, "calibration", scenario.phases[:index + 1], scenario.gate,
                                   shape=scenario.shape, concurrency=scenario.concurrency, idempotency=scenario.idempotency)
            _execute(calibration, backend, directory / "calibration", line=None, mutant="", mutated=())
            counted = directory / "calibration" / "run" / "window-lines.json"
            if not counted.exists():
                raise RuntimeError(f"{scenario.id}: the calibration run never closed the window")
            window_lines = json.loads(counted.read_text(encoding="utf-8"))["lines"]
            line = random.Random(f"{seed}:{scenario.id}").randrange(1, window_lines + 1)
            break
    meta = _execute(scenario, backend, directory, line=line, mutant=mutant, mutated=mutated)
    if line is not None:
        meta["window"] = {"lines": window_lines, "line": line}
    meta.update(scenario=scenario.to_dict(), seed=seed, mutant=mutant, mutated_phases=list(mutated), backend=backend.name)
    (directory / "run-meta.json").write_text(json.dumps(meta, indent=1, sort_keys=True), encoding="utf-8")
    return meta


def posix_only() -> None:
    if os.name != "posix":
        raise RuntimeError("this harness needs SIGKILL: POSIX only")
