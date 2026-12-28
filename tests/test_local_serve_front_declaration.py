"""``agentic-os-projects`` states "nothing forwards to me" only while its local capability gate is on.

With ``AGENTIC_OS_LOCAL_CAPABILITY=off`` the operator runs it behind a front of their own, which the server cannot know: it declares
nothing and route policies are enforced (agentic_os/app_kit/route_authz.py). What the operator states always wins."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

import pytest
import uvicorn

from agentic_os import local_serve
from agentic_os.app_kit import route_authz as ra
from tests.test_local_capability import ROOT, _clean_env, _http

LOOPBACK = {"server": ("127.0.0.1", 8787)}
OFF = {"AGENTIC_OS_LOCAL_CAPABILITY": "off"}


@pytest.fixture
def start(monkeypatch):
    """Run ``serve`` up to the point where it would serve, with a clean process environment; returns what it declared."""
    from agentic_os.secrets import bootstrap

    class NotServing:
        def __init__(self, config):
            pass

        def run(self, sockets=()):
            for s in sockets:
                s.close()

    monkeypatch.setattr(uvicorn, "Server", NotServing)
    monkeypatch.setattr(bootstrap, "ensure_secrets", lambda *a, **k: None)

    def run(**env):
        saved = dict(os.environ)
        try:
            for k in (ra.ENV_BEHIND_PROXY, ra.ENV_FORWARDED_ALLOW_IPS, ra.ENV_ENFORCE, "AGENTIC_OS_BIND_HOST", "HOST", "AGENTIC_OS_PROFILE",
                      "AGENTIC_OS_LOCAL_CAPABILITY", "AGENTIC_OS_HANDOFF", "AGENTIC_OS_LOCAL_AGENTS_DIR"):
                os.environ.pop(k, None)
            os.environ.update({"PROJECTS_PORT": "0", "PROJECTS_HOST": "127.0.0.1", **env})
            local_serve.serve()
            return os.environ.get(ra.ENV_BEHIND_PROXY), ra.enforces(LOOPBACK)
        finally:
            os.environ.clear()
            os.environ.update(saved)
    return run


def test_with_the_gate_off_nothing_is_declared_and_loopback_requests_are_enforced(start):
    assert start(**OFF) == (None, True)


def test_with_the_gate_on_the_server_declares_that_nothing_forwards_to_it(start):
    assert start() == ("0", False)


@pytest.mark.parametrize("gate", [{}, OFF], ids=["gate on", "gate off"])
@pytest.mark.parametrize("stated,enforced", [("0", False), ("1", True)])
def test_what_the_operator_states_wins(start, gate, stated, enforced):
    assert start(**gate, AGENTIC_OS_BEHIND_PROXY=stated) == (stated, enforced)


@pytest.mark.parametrize("stated,status", [(None, 401), ("0", 200)], ids=["undeclared", "operator states direct"])
def test_a_real_server_with_the_gate_off_refuses_an_anonymous_write_unless_the_operator_states_the_front(tmp_path, stated, status):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = _clean_env(PROJECTS_PORT=str(port), AGENTIC_OS_LOCAL_CAPABILITY="off", AGENTIC_OS_SKIP_UI_FETCH="1", HOME=str(tmp_path),
                     AGENTIC_OS_CAPTURE_DB=str(tmp_path / "capture.db"))
    for k in ("FORWARDED_ALLOW_IPS", "HOST"):
        env.pop(k, None)
    if stated is not None:
        env["AGENTIC_OS_BEHIND_PROXY"] = stated
    log = open(tmp_path / "server.log", "wb")
    p = subprocess.Popen([sys.executable, "-c", "from agentic_os.projects_api import main; main()"], env=env, cwd=str(ROOT),
                         stdout=log, stderr=log)
    try:
        url, end = f"http://127.0.0.1:{port}", time.time() + 60
        while True:
            assert p.poll() is None and time.time() < end, (tmp_path / "server.log").read_text()[-2000:]
            try:
                _http("GET", url + "/healthz")
                break
            except OSError:
                time.sleep(0.2)
        got, body, _ = _http("POST", url + "/api/projects/redevops/capture", body={"content": "a note"}, headers={"Origin": url})
        assert got == status, body
    finally:
        p.terminate()
        p.wait(timeout=20)
        log.close()
