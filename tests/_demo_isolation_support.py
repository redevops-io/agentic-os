"""Shared set-up of the demo-isolation tests (tests/test_demo_isolation_*.py): the sweep itself lives in packaging/acceptance/demo_isolation.py so the same code runs
against an installed artifact. Everything here is cached per test process: the sentinels are derived once, each install state is built once and stopped at the end."""
from __future__ import annotations

import atexit
import importlib.util
import shutil
import sys
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Tuple

REPO = Path(__file__).resolve().parent.parent
ENTRY = REPO / "packaging" / "sidecar_main.py"
COMMAND = [sys.executable, str(ENTRY)]

_spec = importlib.util.spec_from_file_location("demo_isolation", REPO / "packaging" / "acceptance" / "demo_isolation.py")
di = importlib.util.module_from_spec(_spec)
sys.modules["demo_isolation"] = di
_spec.loader.exec_module(di)

_ROOT = tempfile.mkdtemp(prefix="demoiso-test-")
_LIVE: List[object] = []


@atexit.register
def _cleanup() -> None:
    for ins in _LIVE:
        try:
            ins.stop()
        except Exception:      # noqa: BLE001
            pass
    shutil.rmtree(_ROOT, ignore_errors=True)


def root() -> str:
    return _ROOT


@lru_cache(maxsize=None)
def sentinels() -> Tuple["di.Sentinels", Dict[str, List[str]], dict]:
    """(sentinels, sample identifiers by list, counts): derived from the sample provider, never typed in."""
    return di.derive_sentinels(COMMAND, tempfile.mkdtemp(prefix="derive-", dir=_ROOT), str(REPO))


@lru_cache(maxsize=None)
def state(name: str):
    """One install in a named state, kept running for the process (stopped at exit). Tests that change it use :func:`fresh`."""
    ins = di.build_state(name, tempfile.mkdtemp(prefix=name + "-", dir=_ROOT), COMMAND, str(REPO))
    _LIVE.append(ins)
    return ins


def fresh(name: str):
    ins = di.build_state(name, tempfile.mkdtemp(prefix=name + "-fresh-", dir=_ROOT), COMMAND, str(REPO))
    _LIVE.append(ins)
    return ins
