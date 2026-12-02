"""k8s_guard: absent, unavailable and timed out are three different conditions, each reported as itself; a mandatory gate fails on all three and never skips."""
from __future__ import annotations

import importlib
import subprocess
from types import SimpleNamespace

import pytest

g = importlib.import_module("deploy-scan.k8s_guard")
CTX = "kind-deploy-scan-test"


def ran(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def runner(*answers):
    """A fake subprocess.run answering in turn; an exception in the list is raised."""
    it = iter(answers)

    def run(cmd, **kw):
        a = next(it)
        if isinstance(a, BaseException):
            raise a
        return a
    return run


def timeout():
    return subprocess.TimeoutExpired(["kubectl"], 10)


here = lambda name: "/usr/bin/kubectl"      # noqa: E731
nowhere = lambda name: None            # noqa: E731


def test_no_kubectl_is_absent():
    assert g.cluster_state(CTX, which=nowhere)[0] == g.ABSENT


def test_a_kubeconfig_without_the_context_is_absent():
    state, reason = g.cluster_state(CTX, runner(ran(stdout="docker-desktop\nminikube\n")), here)
    assert state == g.ABSENT and CTX in reason


def test_a_kubectl_that_fails_or_cannot_run_is_unavailable_not_absent():
    assert g.cluster_state(CTX, runner(ran(1, stderr="error: invalid configuration")), here)[0] == g.UNAVAILABLE
    assert g.cluster_state(CTX, runner(OSError("exec format error")), here)[0] == g.UNAVAILABLE


def test_a_cluster_that_does_not_answer_is_unavailable():
    state, reason = g.cluster_state(CTX, runner(ran(stdout=CTX + "\n"), ran(1, stderr="connection refused")), here)
    assert state == g.UNAVAILABLE and "connection refused" in reason


def test_a_command_that_exceeds_its_bound_is_timed_out_whichever_command_it_was():
    state, reason = g.cluster_state(CTX, runner(timeout()), here)
    assert state == g.TIMED_OUT and "get-contexts" in reason
    state, reason = g.cluster_state(CTX, runner(ran(stdout=CTX + "\n"), timeout()), here)
    assert state == g.TIMED_OUT and "did not answer within" in reason


def test_a_cluster_that_answers_is_ready():
    assert g.cluster_state(CTX, runner(ran(stdout=CTX + "\n"), ran(0, stdout="ok")), here)[0] == g.READY


def test_the_three_conditions_are_reported_distinctly_and_an_ordinary_suite_skips_on_each():
    texts = {s: g.decision(s, "why", False) for s in (g.ABSENT, g.UNAVAILABLE, g.TIMED_OUT)}
    assert {a for a, _ in texts.values()} == {"skip"}
    assert texts[g.ABSENT][1].startswith("ABSENT: ") and texts[g.UNAVAILABLE][1].startswith("UNAVAILABLE: ") and texts[g.TIMED_OUT][1].startswith("TIMED_OUT: ")
    assert g.decision(g.READY, "ok", False) == ("run", None)


@pytest.mark.parametrize("state", [g.ABSENT, g.UNAVAILABLE, g.TIMED_OUT])
def test_a_mandatory_gate_fails_on_every_state_but_ready_and_never_skips(state):
    action, text = g.decision(state, "why", True)
    assert action == "fail" and text.startswith(state.upper() + ": ")
    assert g.decision(g.READY, "ok", True) == ("run", None)


def test_the_gate_is_mandatory_only_when_the_environment_says_so():
    assert g.required_by_environment({"AOS_REQUIRE_K8S": "1"}) and not g.required_by_environment({}) and not g.required_by_environment({"AOS_REQUIRE_K8S": "0"})


def test_a_timeout_at_collection_no_longer_raises():
    """The failure that started this: kubectl timed out at import time and aborted every per-app suite of a CI run."""
    assert g.cluster_state(CTX, runner(timeout()), here)[0] == g.TIMED_OUT
