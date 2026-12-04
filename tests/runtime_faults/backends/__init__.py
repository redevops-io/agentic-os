"""The adapter seam for the runtime under test.

A backend says how one *phase* of a scenario is run in an operating-system process of its own: start a mission, approve a gate, recover after a
restart, reconcile, revoke. Everything else (the observer, the kills, the judge, the evidence) is the same for every backend. The mission log and
the authority ledger stay the record of authority and effect for any backend, so the judge reads those, never an engine's own history.

Only ``native`` (the Mission Runtime as it ships) is implemented. A later backend adds a module here and registers it in ``BACKENDS``; it must
honour the same spec file, the same named kill points it claims in ``kill_points`` and the same result file.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol


@dataclass(frozen=True)
class StatePaths:
    """Where one run's durable state lives (the judge reads copies of these)."""

    event_log: Path
    ledger_db: Path


class Backend(Protocol):
    name: str
    version: str
    kill_points: Mapping[str, str]           # point name (or pattern) -> what a death there means

    def command(self) -> list[str]:
        """argv of the child process; the phase spec is the JSON file named by ``W0_SPEC``."""

    def environment(self, run_dir: Path) -> dict[str, str]:
        """The COMPLETE environment of the child: an allowlist, never a copy of the caller's."""

    def state_paths(self, run_dir: Path) -> StatePaths: ...


def get(name: str) -> Backend:
    from . import native
    backends = {native.NativeBackend.name: native.NativeBackend}
    if name not in backends:
        raise ValueError(f"unknown backend {name!r}; implemented: {sorted(backends)}")
    return backends[name]()
