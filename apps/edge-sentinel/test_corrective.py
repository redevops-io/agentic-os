import importlib
import os
import secrets
import stat
import time

import pytest

from agentic_os.mission import authority_cli

c = importlib.import_module("edge-sentinel.corrective")


@pytest.fixture
def replica(tmp_path, monkeypatch):
    for k, v in dict(SENTINEL_STATE_DIR=str(tmp_path), AGENTIC_OS_PROFILE="production",
                     AGENTIC_OS_GATE_READS="1",
                     AGENTIC_OS_APPROVAL_SECRET=secrets.token_hex(32),
                     AGENTIC_OS_AUTHORITY_DB=str(tmp_path / "authority.db"),
                     AGENTIC_OS_REPLAY_DB=str(tmp_path / "replay.db")).items():
        monkeypatch.setenv(k, v)
    c.history_store.reset()
    directory = tmp_path / "empty"
    directory.mkdir()
    directory.chmod(0o755)
    target = "replica:" + str(directory.stat().st_ino)
    calls = []

    def invoke(verb):
        calls.append(verb)
        if verb == "restrict":
            os.chmod(directory, 0o700)
            return dict(applied=target)
        return dict(at=time.time_ns(), run=secrets.token_hex(16), profile=c.PROFILE, target=target,
                    mode="%04o" % stat.S_IMODE(directory.stat().st_mode), deployment="a"*64,
                    services={}, binds=7, healthy=True, host_denied=5)

    def grant(cap=None, actions=1):
        authority_cli.put_envelope(None, tenant=c.TENANT, principal_id="requester:" + c.TENANT,
                                   grants=[cap or c.capability_id(target)], usd=0, max_actions=actions,
                                   days=1, max_tier=1)

    yield lambda fn=invoke: c.tick(tmp_path, target, fn), grant, invoke, calls, directory
    c.history_store.reset()


def test_recovery_and_recurrence(replica):
    poll, grant, invoke, calls, directory = replica
    grant()
    assert poll() == "resolved"
    c.history_store.reset()
    assert poll() == "compliant"
    hs = c.history_store.get()
    assert poll(lambda v: dict(invoke(v), binds=6)) == "investigate"
    assert poll() == "compliant"
    assert poll() == "compliant"
    assert len(hs.rows("SELECT seq FROM history WHERE type='corrective.regression'")) == 3
    case = hs.list_cases()["items"][0]
    assert case["status"] == "RESOLVED"
    assert case["counts"]["actions"] == case["counts"]["decisions"] == 1
    assert hs.one("SELECT source FROM evidence WHERE kind='case_resolution'")["source"] == "directory-qa"
    record = hs.get_case(case["case_id"])["actions_detail"][0]
    assert record["verification"]["state"] == "verified"
    directory.chmod(0o755)
    assert poll() == "approval_required"
    assert calls.count("restrict") == 1
    assert len(hs.list_cases()["items"]) == 2


def test_retest_restarts_without_second_write(replica):
    poll, grant, invoke, calls, _ = replica
    grant()

    def interrupt(verb):
        if verb == "probe" and "restrict" in calls:
            raise TimeoutError
        return invoke(verb)

    with pytest.raises(TimeoutError):
        poll(interrupt)
    c.history_store.reset()
    assert poll(lambda v: dict(invoke(v), binds=6)) == "verification_failed"
    assert c.history_store.get().list_cases()["items"][0]["status"] == "INVESTIGATING"
    assert poll() == "resolved"
    assert calls.count("restrict") == 1


def test_wrong_grant(replica):
    poll, grant, _, calls, _ = replica
    grant("projects.secrets.other")
    assert poll() == "approval_required"
    assert "restrict" not in calls


def test_stale_qa_and_limit(replica):
    poll, grant, invoke, calls, directory = replica
    grant(actions=3)
    assert poll(lambda v: dict(invoke(v), at=0) if v == "probe" and "restrict" in calls else invoke(v)) == "verification_failed"
    assert poll() == "resolved"
    for status in ("resolved", "resolved", "approval_required", "approval_required"):
        directory.chmod(0o755)
        assert poll() == status
    assert calls.count("restrict") == 3
    assert stat.S_IMODE(directory.stat().st_mode) == 0o755


def test_directory_operator_requires_gate_when_permissions_enabled(monkeypatch):
    from agentic_os import app_gate
    monkeypatch.setenv("CR_PERMISSIONS", "1")
    monkeypatch.setattr(app_gate, "_GATES", {})
    monkeypatch.setattr(app_gate, "_PROCESS_AUTHORIZER", None)
    op = c.directory_operator("projects.secrets.restrict_test", "fixture", lambda _: pytest.fail("ungated write"))
    result = op.invoke("projects.secrets.restrict_test", {})
    assert result["status"] == "denied" and result["executed"] is False
