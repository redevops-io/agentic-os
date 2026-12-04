"""What a server upgraded from v0.4.34 does with the logs that version left: a hash chain and no checkpoint.

* An agent's call is never carried out and then reported as failed because its audit record could not be written.
* A server that does not start names, in one message, commands that exist where it runs.
* An event backend that cannot be opened is in the log and in /health.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentic_os import cli
from agentic_os.agent_gateway import AgentGateway, EventStoreAuditSink, GatewayRequest, GatewayStatus, build_write_registry
from agentic_os.mission.integrity import LogIntegrityError
from agentic_os.mission.store import EventStore
from tests.test_agent_gateway_writes import _Approve, _Crm, _p
from tests.test_ledger_checkpoint import propose, stop, world  # noqa: F401 - world is a fixture

REPO = Path(__file__).resolve().parent.parent


def old_log(path: Path) -> Path:
    """A chain of records and no checkpoint, as v0.4.34 wrote it."""
    store = EventStore(str(path))
    for n in range(3):
        store.append("agent_gateway.call", "agent-gateway", {"n": n})
    store.close()
    Path(str(path) + ".anchor").unlink()
    return path


def child(code: str, **env: str) -> subprocess.CompletedProcess:
    keep = ("PATH", "SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "TMPDIR", "LANG", "HOME", "USERPROFILE")
    return subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=180,
                          env={**{k: os.environ[k] for k in keep if k in os.environ}, "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1",
                               "PROJECTS_PORT": "0", **env})


# ── the agent gateway's audit log ───────────────────────────────────────────────────────────────────────────────
def gateway(audit) -> "tuple[AgentGateway, _Crm, object]":
    who, authorize = _p(("crm.write",))
    crm = _Crm()
    gw = AgentGateway(registry=build_write_registry(crm=crm), authorize=authorize, approvals=_Approve(), audit=audit)
    return gw, crm, lambda key="send-0001": gw.invoke(GatewayRequest(who, "crm.request_outreach_send", {"contact": "T", "body": "x"},
                                                                      idempotency_key=key))


def test_an_old_audit_log_stops_the_start_until_it_is_adopted_and_is_not_changed_by_it(tmp_path, capsys):
    log = old_log(tmp_path / "gateway-audit.jsonl")
    before = log.read_bytes()
    with pytest.raises(LogIntegrityError) as refused:
        EventStoreAuditSink.from_path(str(log))
    assert log.read_bytes() == before and sorted(p.name for p in tmp_path.iterdir()) == [log.name]
    command = f"agentic-os ledger adopt-checkpoint --log {log}"
    assert command in str(refused.value)
    del refused                                                        # the refused store said that this process uses the log

    args = ["ledger", "adopt-checkpoint", "--log", str(log)]
    assert cli.main(args) == 2
    digest = re.search(r"[0-9a-f]{64}", capsys.readouterr().out).group()
    assert cli.main([*args, "--confirm", digest, "--by", "Test"]) == 0
    gw, crm, send = gateway(EventStoreAuditSink.from_path(str(log)))
    assert send().ok and crm.sent == 1


def test_a_call_that_cannot_be_recorded_is_refused_before_it_acts_and_the_same_key_works_afterwards(tmp_path):
    log = tmp_path / "audit.jsonl"
    gw, crm, send = gateway(EventStoreAuditSink.from_path(str(log)))
    assert send("first-0001").ok and crm.sent == 1
    anchor = Path(str(log) + ".anchor")
    saved = anchor.read_bytes()
    anchor.unlink()
    for _ in range(2):
        out = send("second-0001")
        assert out.status is GatewayStatus.ERROR and out.client_view()["error"].startswith("audit_unavailable: nothing was done")
    assert crm.sent == 1 and not anchor.exists()
    anchor.write_bytes(saved)
    assert send("second-0001").ok and send("second-0001").ok and crm.sent == 2


def test_a_call_that_acted_is_never_reported_as_failed_and_its_record_is_written_before_anything_else_runs(tmp_path):
    sink = EventStoreAuditSink.from_path(str(tmp_path / "audit.jsonl"))
    gw, crm, send = gateway(sink)
    real, broken = sink._store.append, {"on": True}

    def append(*a, **kw):
        if broken["on"]:
            raise OSError("no space left on device")
        return real(*a, **kw)
    sink._store.append = append
    done = send("only-0001")                                           # the disk filled after the check and before the record
    assert done.status is GatewayStatus.OK and crm.sent == 1
    assert send("only-0001").status is GatewayStatus.ERROR and send("other-0001").status is GatewayStatus.ERROR
    assert crm.sent == 1
    broken["on"] = False
    again = send("only-0001")
    assert again.ok and again.request_id == done.request_id and crm.sent == 1
    assert [e.payload["request_id"] for e in sink.events()][0] == done.request_id


@pytest.mark.parametrize("anchor_there", [True, False])
def test_healthz_says_that_agents_calls_are_refused(monkeypatch, tmp_path, anchor_there):
    from agentic_os.projects_api import SampleProjectionProvider, create_app
    log = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AGENT_GATEWAY_TOKEN", "agw-synthetic-token-for-tests-only")
    monkeypatch.setenv("AGENT_GATEWAY_AUDIT_PATH", str(log))
    c = TestClient(create_app(SampleProjectionProvider()))
    c.post("/api/agent-gateway/capabilities/projects.list/invoke", headers={"Authorization": "Bearer agw-synthetic-token-for-tests-only"}, json={})
    if not anchor_there:
        Path(str(log) + ".anchor").unlink()
    assert c.get("/healthz").status_code == (200 if anchor_there else 503)


# ── a Projects server that does not start ───────────────────────────────────────────────────────────────────────
def test_a_server_with_old_logs_names_every_command_at_once_and_they_exist_here(world, tmp_path):
    writes = world.tmp / "writes"
    assert propose(world, "old-app")["status"] == "ok"
    stop(world)
    (writes / "events.jsonl.anchor").unlink()
    log = old_log(tmp_path / "gateway-audit.jsonl")
    env = {"AGENTIC_OS_PACKAGED": "1", "AGENTIC_OS_PROFILE": "development", "AGENTIC_OS_WRITES_DIR": str(writes),
           "AGENT_GATEWAY_AUDIT_PATH": str(log)}
    out = child("import sys; from agentic_os.projects_entry import main; sys.exit(main())", **env)
    assert out.returncode == 1, out.stderr
    assert "redevops-sidecar" not in out.stderr and "press Start" not in out.stderr and "Quit the app" not in out.stderr
    commands = re.findall(r"agentic-os (ledger adopt-checkpoint --(?:writes-dir|log) [^\n(;]+?)(?= \(|;|\n)", out.stderr)
    assert {c.split()[2] for c in commands} == {"--writes-dir", "--log"}, out.stderr
    for command in commands:
        shown = child(f"import sys; from agentic_os.cli import main; sys.exit(main({shlex.split(command, posix=os.name != 'nt')!r}))")
        assert shown.returncode == 2 and "Nothing was changed" in shown.stdout, shown.stdout + shown.stderr
        # the command it gives for the next step names the same log
        assert re.search(re.escape(" ".join(command.split()[1:3])) + r" \S+ --confirm", shown.stdout), shown.stdout


def test_only_the_audit_log_is_old(tmp_path):
    log = old_log(tmp_path / "gateway-audit.jsonl")
    out = child("import sys; from agentic_os.projects_entry import main; sys.exit(main())", AGENTIC_OS_PACKAGED="1",
                AGENTIC_OS_PROFILE="development", AGENT_GATEWAY_AUDIT_PATH=str(log), AGENT_GATEWAY_TOKEN="agw-synthetic-token-for-tests-only")
    assert out.returncode == 1 and f"--log {log}" in out.stderr and "Traceback" not in out.stderr, out.stderr


# ── an event backend that cannot be opened ──────────────────────────────────────────────────────────────────────
HEALTH = ("from fastapi.testclient import TestClient; from agentic_os.control_plane import app; c = TestClient(app); r = c.get('/health'); "
          "import json; print(json.dumps([r.status_code, r.json(), c.get('/missions').status_code]))")


@pytest.mark.parametrize("env", [
    {"MISSION_EVENT_BACKEND": "postgres", "MISSION_EVENT_DSN": "postgresql://missions:synthetic-secret@127.0.0.1:1/missions?connect_timeout=2"},
    {"MISSION_EVENT_BACKEND": "nonsense"}])
def test_an_event_backend_that_cannot_be_opened_is_in_the_log_and_in_health(tmp_path, env):
    out = child(HEALTH, AGENTIC_OS_PROFILE="development", AGENTIC_OS_HOME=str(tmp_path), PERMISSIONS_DIR=str(tmp_path / "p"),
                PERMISSIONS_ALLOW_GENERATED_KEY_DEV="1", **env)
    assert out.returncode == 0, out.stderr
    status, body, missions = json.loads(out.stdout.splitlines()[-1])
    assert (status, body["status"], missions) == (503, "unhealthy", 404)
    assert "the mission event log could not be opened" in out.stderr and "synthetic-secret" not in out.stdout + out.stderr


def test_the_runtime_image_has_the_drivers_of_the_backends_it_documents():
    steps = "\n".join(line for line in (REPO / "Dockerfile").read_text().splitlines() if not line.startswith("#"))
    assert re.search(r"apt-get install [^\n]* libpq5\b", steps) and re.search(r"pip install [^\n]*\[duckdb\][^\n]*'psycopg>=3", steps)
