"""What the real-kubectl tests may assume about the machine, said in three words that are never confused.

ABSENT      kubectl is not installed, or the kubeconfig has no context of that name: there is nothing to test against. A declared skip, with the reason.
UNAVAILABLE kubectl is installed and the context exists, but the cluster (or kubectl itself) does not answer correctly: the test environment is broken.
TIMED_OUT   a kubectl command did not finish within its bound: the environment is stalled.
READY       the cluster answered.

An ordinary suite may skip when the state is not READY, and says which state and why. A MANDATORY gate that needs the cluster (AOS_REQUIRE_K8S=1) never skips: every
state but READY makes its tests FAIL, with the state and the reason. A skip is never a pass. Standard library only."""
from __future__ import annotations

import os
import shutil
import subprocess
from typing import Callable, Optional, Tuple

ABSENT, UNAVAILABLE, TIMED_OUT, READY = "absent", "unavailable", "timed_out", "ready"
BOUND_SECONDS = 10.0


def cluster_state(context: str, run: Callable = subprocess.run, which: Callable = shutil.which, timeout: float = BOUND_SECONDS) -> Tuple[str, str]:
    """(state, reason) for the kubeconfig context ``context``."""
    if not which("kubectl"):
        return ABSENT, "kubectl is not installed"
    try:
        out = run(["kubectl", "config", "get-contexts", "-o", "name"], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return TIMED_OUT, f"`kubectl config get-contexts` did not finish within {timeout:g} s"
    except OSError as e:
        return UNAVAILABLE, f"kubectl could not be run: {e}"
    if out.returncode != 0:
        return UNAVAILABLE, f"`kubectl config get-contexts` failed ({out.returncode}): {(out.stderr or '').strip()[:160]}"
    if context not in out.stdout.splitlines():
        return ABSENT, f"the kubeconfig has no context {context!r}"
    try:
        probe = run(["kubectl", "--context", context, "get", "--raw", "/readyz"], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return TIMED_OUT, f"the cluster of context {context!r} did not answer within {timeout:g} s"
    except OSError as e:
        return UNAVAILABLE, f"kubectl could not be run: {e}"
    if probe.returncode != 0:
        return UNAVAILABLE, f"the cluster of context {context!r} does not answer: {(probe.stderr or probe.stdout or '').strip()[:160]}"
    return READY, "the cluster answered"


def decision(state: str, reason: str, required: bool) -> Tuple[str, Optional[str]]:
    """("run", None), ("skip", reason) or ("fail", reason). Required means a mandatory gate: it never skips."""
    if state == READY:
        return "run", None
    text = f"{state.upper()}: {reason}"
    return ("fail", text) if required else ("skip", text)


def required_by_environment(environ=None) -> bool:
    return (os.environ if environ is None else environ).get("AOS_REQUIRE_K8S") == "1"
