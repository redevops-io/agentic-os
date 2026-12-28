"""A connect that fails part-way leaves no agent behind, or says that it may have: never "not connected" while a credential or an authority
survives. Every failure is injected at the step it can really happen (Windows refuses a replace while another handle has the file open);
after each, the agents directory is searched for anything left of the credential, the temporary copies included.

The last test runs the app over its socket: the person's POST /api/local-agents gets the 500 with those words."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from agentic_os import local_agents as L
from agentic_os.mission.authority import SqliteEnvelopeStore


@pytest.fixture()
def env(tmp_path):
    return {"AGENTIC_OS_LOCAL_AGENTS_DIR": str(tmp_path / "agents"), "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db")}


def _left(env) -> list:
    """Every file under the agents directory that holds token material or is a temporary copy."""
    out = []
    for p in Path(env["AGENTIC_OS_LOCAL_AGENTS_DIR"]).rglob("*"):
        if p.is_file() and p.parent.name != "bridge" and (".tmp" in p.name or p.suffix == ".token" or L.TOKEN_PREFIX in p.read_text(errors="replace")):
            out.append(p.name)
    return out


def _state(env, agent_id):
    store = L.LocalAgentStore(env["AGENTIC_OS_LOCAL_AGENTS_DIR"])
    rows = [r for r in store.list() if r.id == agent_id]
    db = env["AGENTIC_OS_AUTHORITY_DB"]
    revoked = SqliteEnvelopeStore(db).is_revoked(L.envelope_key(agent_id)) if Path(db).exists() else None
    return rows, revoked


def _not_connected(env, e: L.ConnectFailed):
    assert e.may_be_connected is False and str(e).startswith("the agent was not connected")
    rows, revoked = _state(env, e.agent_id) if e.agent_id else ([], None)
    assert not any(r.active for r in rows), rows
    assert revoked in (True, None)
    assert _left(env) == []


@pytest.mark.parametrize("step", ["authority", "bridge_config", "gateway"])
def test_a_failure_after_the_record_takes_everything_back_and_says_not_connected(env, monkeypatch, step):
    def boom(*a, **k):
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")
    target = {"authority": "issue_authority", "bridge_config": "installed_bridge", "gateway": "discover_gateway"}[step]
    monkeypatch.setattr(L, target, boom)
    with pytest.raises(L.ConnectFailed) as got:
        L.connect_agent("Gemini CLI", env=env)
    _not_connected(env, got.value)
    monkeypatch.undo()
    again = L.connect_agent("Gemini CLI", env=env)                       # the same name connects at the next try
    assert again["agent"]["active"] and Path(again["token_file"]).is_file() and again["mcp_server"]["args"]


def test_a_failed_token_write_removes_the_record_and_leaves_no_token_anywhere(env, monkeypatch):
    real = L._replace

    def refuse_token(src, dst):
        if Path(dst).suffix == ".token":
            raise PermissionError(13, "sharing violation")
        return real(src, dst)
    monkeypatch.setattr(L, "_replace", refuse_token)
    with pytest.raises(L.ConnectFailed) as got:
        L.connect_agent("Gemini CLI", env=env)
    _not_connected(env, got.value)
    assert L.LocalAgentStore(env["AGENTIC_OS_LOCAL_AGENTS_DIR"]).list() == []     # never handed a credential: not listed at all


def test_a_failed_save_stores_nothing_and_says_not_connected(env, monkeypatch):
    L.connect_agent("first", env=env)
    before = (Path(env["AGENTIC_OS_LOCAL_AGENTS_DIR"]) / "agents.json").read_bytes()
    monkeypatch.setattr(L, "_replace", lambda src, dst: (_ for _ in ()).throw(PermissionError(13, "sharing violation")))
    with pytest.raises(L.ConnectFailed) as got:
        L.connect_agent("second", env=env)
    assert got.value.may_be_connected is False and str(got.value).startswith("the agent was not connected")
    assert (Path(env["AGENTIC_OS_LOCAL_AGENTS_DIR"]) / "agents.json").read_bytes() == before
    assert [p for p in _left(env) if ".tmp" in p] == []


def test_when_taking_back_fails_too_the_words_say_it_may_still_be_connected_and_how_to_disconnect(env, monkeypatch):
    monkeypatch.setattr(L, "installed_bridge", lambda d: (_ for _ in ()).throw(PermissionError(13, "sharing violation")))
    monkeypatch.setattr(L.LocalAgentStore, "revoke", lambda self, i: (_ for _ in ()).throw(PermissionError(13, "sharing violation")))
    monkeypatch.setattr(L, "_RETRY_DELAYS", (0.001, 0.001))
    with pytest.raises(L.ConnectFailed) as got:
        L.connect_agent("Gemini CLI", env=env)
    e = got.value
    assert e.may_be_connected is True and e.agent_id.startswith("agent-")
    words = str(e)
    assert "not connected" not in words and "may still be connected" in words
    assert e.agent_id in words and "'Gemini CLI'" in words and "Connections > Agents" in words and "Revoke" in words
    assert f"agent disconnect {e.agent_id}" in words
    rows, _ = _state(env, e.agent_id)
    assert rows and rows[0].active                                       # it really may be: the words are true


def test_on_windows_a_replace_or_a_read_refused_for_a_moment_is_retried_and_then_the_first_error_is_raised(tmp_path, monkeypatch):
    monkeypatch.setattr(L, "_WINDOWS", True)
    calls = {"n": 0}
    real_replace = os.replace

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(13, f"busy {calls['n']}")
        return real_replace(src, dst)
    monkeypatch.setattr(L.os, "replace", flaky)
    L._write_private(tmp_path / "f.json", "x")
    assert (tmp_path / "f.json").read_text() == "x" and calls["n"] == 3

    calls["n"] = -100                                                    # refused every time
    t = time.monotonic()
    with pytest.raises(PermissionError) as got:
        L._write_private(tmp_path / "g.json", "y")
    assert time.monotonic() - t < 1.0 and "busy -99" in str(got.value)  # bounded, and the FIRST error
    assert sorted(p.name for p in tmp_path.iterdir()) == ["f.json"]     # the temporary copy is gone

    monkeypatch.setattr(L.os, "replace", real_replace)
    store = L.LocalAgentStore(tmp_path / "agents")
    store.connect("reader test")
    reads = {"n": 0}
    real_read = Path.read_text

    def flaky_read(self, *a, **k):
        if self.name == "agents.json":
            reads["n"] += 1
            if reads["n"] <= 2:
                raise PermissionError(13, "being replaced")
        return real_read(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", flaky_read)
    assert [r.name for r in store.list()] == ["reader test"]           # a read during a replace is not an error


def test_elsewhere_a_permission_error_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(L, "_WINDOWS", False)
    monkeypatch.setattr(L.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError(13, "denied")))
    t = time.monotonic()
    with pytest.raises(PermissionError):
        L._write_private(tmp_path / "f.json", "x")
    assert time.monotonic() - t < 0.05 and list(tmp_path.iterdir()) == []


def test_concurrent_connects_and_gateway_calls_lose_no_agent(env):
    store = L.LocalAgentStore(env["AGENTIC_OS_LOCAL_AGENTS_DIR"])
    first = L.connect_agent("first", env=env)
    token = Path(first["token_file"]).read_text().strip()
    errors: list = []

    def connect(i):
        try:
            L.connect_agent(f"agent {i}", env=env)
        except Exception as e:                                           # noqa: BLE001
            errors.append(e)

    def use():
        for _ in range(30):
            store._clock = lambda: time.time() + 120                     # every call records a new last use: a write of agents.json
            store.verify(token)
    threads = [threading.Thread(target=connect, args=(i,)) for i in range(12)] + [threading.Thread(target=use) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    names = sorted(r.name for r in store.list() if r.active)
    assert names == sorted(["first"] + [f"agent {i}" for i in range(12)])
    assert [p for p in _left(env) if ".tmp" in p] == []


SITECUSTOMIZE = '''
import os
if os.environ.get("TEST_CONNECT_FAULT"):
    import agentic_os.local_agents as L
    def _boom(*a, **k):
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")
    L.installed_bridge = _boom
    if os.environ["TEST_CONNECT_FAULT"] == "bridge+undo":
        L.LocalAgentStore.revoke = lambda self, i: _boom()
        L._RETRY_DELAYS = (0.001,)
'''


@pytest.mark.parametrize("fault", ["bridge", "bridge+undo"])
def test_the_person_is_told_over_the_socket_what_happened(tmp_path, fault):
    from tests.test_desktop_actions import Desktop
    inject = tmp_path / "inject"
    inject.mkdir()
    (inject / "sitecustomize.py").write_text(SITECUSTOMIZE)
    d = Desktop(tmp_path / "home")
    d.env["PYTHONPATH"] = f"{inject}{os.pathsep}{d.env['PYTHONPATH']}"
    d.env["TEST_CONNECT_FAULT"] = fault
    d.start()
    try:
        status, out = d.person("/api/local-agents", "POST", {"name": "test agent", "grants": ["apps.use"], "days": 30})
        assert status == 500, out
        detail = out["detail"]
        assert detail["error"] == "connect_failed"
        listed = d.person("/api/local-agents")[1]["agents"]
        active = [a for a in listed if a["active"]]
        if fault == "bridge":
            assert detail["may_be_connected"] is False and detail["detail"].startswith("the agent was not connected") and not active
            assert not any(p.suffix == ".token" or ".tmp" in p.name for p in d.agents_dir.rglob("*"))
        else:
            assert detail["may_be_connected"] is True and "may still be connected" in detail["detail"]
            assert [a["id"] for a in active] == [detail["agent_id"]] and detail["agent_id"] in detail["detail"]
    finally:
        d.stop()
