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
import time
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentic_os import cli
from agentic_os.agent_gateway import AgentGateway, EventStoreAuditSink, GatewayRequest, GatewayStatus, HandlerResult, build_write_registry
from agentic_os.agent_gateway.gateway import _key_ref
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


BAD_KEYS = ["poison-\ud800-1", "\udfff", "k" * 257, {"a": 1}, ["x"]]


@pytest.mark.parametrize("profile", ["development", "production"])
@pytest.mark.parametrize("key", BAD_KEYS, ids=range(len(BAD_KEYS)))
def test_a_key_that_cannot_be_recorded_is_refused_before_acting_and_blocks_nobody(tmp_path, monkeypatch, profile, key):
    sink = EventStoreAuditSink.from_path(str(tmp_path / "audit.jsonl"))
    gw, crm, send = gateway(sink)
    monkeypatch.setenv("AGENTIC_OS_PROFILE", profile)                  # no authority store: nothing else refuses it
    out = send(key)
    expected = "gateway_error" if key == "k" * 257 else "invalid_arguments: $.idempotency_key: expected valid text"
    assert out.client_view()["error"] == expected and crm.sent == 0
    assert send("good-0001").ok and crm.sent == 1
    refused, done = [e.payload for e in sink.events()]                 # the refusal is in the log too
    assert refused["request_id"] == out.request_id and done["idempotency_key"] == "good-0001"


def test_an_unknown_capability_with_an_unwritable_name_is_recorded_and_blocks_nobody(tmp_path):
    sink = EventStoreAuditSink.from_path(str(tmp_path / "audit.jsonl"))
    gw, crm, send = gateway(sink)
    who, _ = _p(("crm.write",))
    for name in ("no.such\ud800", "x" * 5000, {"a": 1}):
        assert not gw.invoke(GatewayRequest(who, name, {})).ok
    assert send().ok and len(sink.events()) == 4 and max(len(e.payload["capability"]) for e in sink.events()) < 300


def test_a_held_record_that_can_never_be_written_as_it_is_gets_a_form_that_can(tmp_path, caplog):
    """What a connected application returned is in the record too: no check of the caller's input covers it."""
    sink = EventStoreAuditSink.from_path(str(tmp_path / "audit.jsonl"))
    gw, crm, send = gateway(sink)
    real_record, down = sink.record, {"on": True}

    def record(event):
        if down["on"]:
            raise OSError("no space left on device")
        return real_record(event)
    sink.record = record
    done = send("first-0001")
    assert done.ok and crm.sent == 1
    assert done.request_id in caplog.text and "crm.request_outreach_send" in caplog.text, "the server's log has the whole record"
    assert "first-0001" not in caplog.text and _key_ref("first-0001") in caplog.text, "the key as a digest only"
    sink._kept[0] = replace(sink._kept[0], evidence_refs=("wamid-\ud800", object()))
    down["on"] = False
    assert send("second-0001").ok and crm.sent == 2
    held = sink.events()[0].payload
    assert held["request_id"] == done.request_id and held["status"] == "ok" and held["escaped"] and held["idempotency_key"] == "first-0001"
    assert EventStore(str(tmp_path / "audit.jsonl")).check_integrity().ok


def test_the_servers_log_line_of_a_held_record_shows_the_key_as_a_digest_and_no_arguments(tmp_path, caplog):
    sink = EventStoreAuditSink.from_path(str(tmp_path / "audit.jsonl"))
    gw, crm, send = gateway(sink)
    sink._store.append = lambda *a, **k: (_ for _ in ()).throw(OSError("no space left on device"))
    key = "jane.doe@example.com-order-4711"
    done = send(key)
    assert done.ok and crm.sent == 1
    line = next(r.getMessage() for r in caplog.records if "audit record could not be written" in r.getMessage())
    assert done.request_id in line and _key_ref(key) in line
    assert "jane.doe" not in line and "4711" not in line and "example.com" not in line
    assert sink._kept[0].idempotency_key == key, "the record that is written later keeps the key"


@pytest.mark.parametrize("who, key", [
    ("tenant None", "key-0001"), ("client id None", "key-0001"), ("plain", uuid.UUID(int=7)), ("plain", b"key-0001"), ("plain", 12345)])
def test_an_embedder_with_no_tenant_or_client_id_or_a_uuid_or_bytes_key_is_served_and_recorded(tmp_path, who, key):
    sink = EventStoreAuditSink.from_path(str(tmp_path / "audit.jsonl"))
    gp, authorize = _p(("crm.write",))
    if who == "tenant None":
        gp = replace(gp, principal=replace(gp.principal, tenant=None))
    elif who == "client id None":
        gp = replace(gp, client_id=None)
    crm = _Crm()
    gw = AgentGateway(registry=build_write_registry(crm=crm), authorize=authorize, approvals=_Approve(), audit=sink)
    call = GatewayRequest(gp, "crm.request_outreach_send", {"contact": "T", "body": "x"}, idempotency_key=key)
    first, again = gw.invoke(call), gw.invoke(call)
    assert first.ok and again.ok and crm.sent == 1, (first.error, again.error)
    assert again.request_id == first.request_id, "the same key replays"
    assert sink.events()[0].payload["idempotency_key"] == (key.decode() if isinstance(key, bytes) else str(key))


def test_a_bytes_key_is_its_utf8_text_and_bytes_that_are_not_utf8_are_refused_before_acting(tmp_path):
    sink = EventStoreAuditSink.from_path(str(tmp_path / "audit.jsonl"))
    gw, crm, send = gateway(sink)
    first, again = send(b"order-\xc3\xa9-0001"), send("order-\u00e9-0001")
    assert first.ok and again.ok and crm.sent == 1 and again.request_id == first.request_id, "b'k' and 'k' are one key"
    other = send("b'order-\\xc3\\xa9-0001'")                   # the Python repr of those bytes is another key
    assert other.ok and crm.sent == 2
    bad = send(b"order-\xff-0001")
    assert bad.client_view()["error"] == "invalid_arguments: $.idempotency_key: expected valid text" and crm.sent == 2


@pytest.mark.parametrize("where", ["budget", "annotate"])
def test_a_key_is_free_again_when_nothing_was_sent_and_the_reservation_could_not_be_returned(tmp_path, where):
    from tests.test_gateway_resend_guard import KEY, AuthorityGuard, MemoryEnvelopeStore, MemoryLedger, grant, request
    from tests.test_gateway_resend_guard import gateway as guarded
    store, sent, full = MemoryEnvelopeStore(), [], {"on": True}
    grant(store, time.time())
    guard = AuthorityGuard(store, MemoryLedger())

    def disk(real):
        def call(*a, **kw):
            if full["on"]:
                raise OSError("database or disk is full")
            return real(*a, **kw)
        return call
    for name in ("release", "reconcile", "settle", *(["annotate"] if where == "annotate" else [])):
        setattr(guard, name, disk(getattr(guard, name)))

    class Budget:
        check = staticmethod(disk(lambda *_: (True, "", ()))) if where == "budget" else staticmethod(lambda *_: (True, "", ()))
    gw = guarded(guard, lambda r, e: sent.append(1) or HandlerResult(ok=True, output={}), budget=Budget())
    gw.authority_key = lambda gp: KEY
    assert gw.invoke(request()).error == "gateway_error" and not sent
    full["on"] = False
    assert gw.invoke(request()).ok and sent == [1]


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


@pytest.mark.parametrize("error", ["OperationalError", "ProgrammingError"])
def test_a_database_drivers_own_message_is_never_repeated(monkeypatch, error):
    from agentic_os.mission import service

    def driver(_path):
        raise type(error, (Exception,), {})("could not translate host name \"synthetic-secret@db\" to address")
    monkeypatch.setattr(service, "build_event_store", driver)
    with pytest.raises(service.EventLogUnavailable) as said:
        service.build_pilot_runtime()
    assert error in str(said.value) and "synthetic-secret" not in str(said.value)
    assert said.value.__cause__ is None and said.value.__suppress_context__, "nor in a traceback"


def test_the_runtime_image_has_the_drivers_of_the_backends_it_documents():
    steps = "\n".join(line for line in (REPO / "Dockerfile").read_text().splitlines() if not line.startswith("#"))
    assert re.search(r"apt-get install [^\n]* libpq5\b", steps) and re.search(r"pip install [^\n]*\[duckdb\][^\n]*'psycopg>=3", steps)
