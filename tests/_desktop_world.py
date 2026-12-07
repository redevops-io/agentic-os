"""A desktop sidecar in miniature for tests of the user-context work: the real local-capability gate, the real routes, a synthetic home and a
synthetic per-user data directory, and a CHOSEN provider (the shipped sidecar runs ``LiveProjectionProvider``, which serves no fixtures; the
older helper in test_desktop_sources.py uses the sample provider and therefore could not see defects that only exist on the live one).

    w = DesktopWorld(tmp_path, monkeypatch)                  # live provider, like the packaged app
    w.register(folder)                                        # propose + confirm as the person
    agent = w.connect_agent(["projects.read", "sources.read"])
    agent.invoke("sources.search", query="pricing")
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from fastapi.testclient import TestClient

from agentic_os.local_capability import LocalCapability
from agentic_os.projects_api import LiveProjectionProvider, create_app

PORT = 8787
HOST = f"127.0.0.1:{PORT}"
BASE = f"http://{HOST}"
PROJECT = "main"          # the live provider's own default project id (PROJECTS_PROJECT_ID unset)

_SCRUB = ("AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_TENANT_TOKENS", "AGENTIC_OS_APPROVER_TOKENS", "PROJECTS_SOURCE_ROOTS", "AGENT_GATEWAY_TOKEN",
          "AGENT_GATEWAY_AGENTS_FILE", "APPROVAL_SECRET", "SIDEKICK_MODEL_BASE_URL", "SIDEKICK_MODEL_NAME", "SIDEKICK_MODEL_API_KEY",
          "PROJECTS_PROJECT_ID", "MISSION_PLANE_URL", "AGENTIC_OS_APPS", "AGENTIC_OS_WRITES_DIR", "AGENTIC_OS_USER_CONTEXT_DIR", "AGENTIC_OS_MODEL_EGRESS_FILE")


class Agent:
    """A connected local agent, calling the gateway with its own bearer token and no session (as the MCP bridge does)."""

    def __init__(self, world: "DesktopWorld", record: Any, token: str):
        self.world, self.record, self.token = world, record, token

    def invoke(self, capability: str, **arguments: Any) -> Dict[str, Any]:
        c = TestClient(self.world.app, base_url=BASE, raise_server_exceptions=False)
        r = c.post(f"/api/agent-gateway/capabilities/{capability}/invoke", json=arguments, headers={"Authorization": f"Bearer {self.token}"})
        try:
            return {"http": r.status_code, **r.json()}
        except ValueError:
            return {"http": r.status_code, "raw": r.text[:300]}


class DesktopWorld:
    def __init__(self, tmp_path: Path, monkeypatch, *, provider: Optional[Any] = None, env: Optional[Dict[str, str]] = None, apps: bool = False):
        self.tmp = tmp_path
        self.home = tmp_path / "home" / "alex"
        self.home.mkdir(parents=True)
        self.state = tmp_path / "state"
        self.audit_path = self.state / "audit" / "source-registrations.jsonl"
        self.agents_dir = tmp_path / "agents"
        self.context_dir = tmp_path / "userdata"
        for k in _SCRUB:
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("USERPROFILE", str(self.home))
        monkeypatch.setenv("AGENTIC_OS_SOURCES_AUDIT_PATH", str(self.audit_path))
        monkeypatch.setenv("AGENTIC_OS_LOCAL_AGENTS_DIR", str(self.agents_dir))
        monkeypatch.setenv("AGENTIC_OS_USER_CONTEXT_DIR", str(self.context_dir))
        if apps:
            monkeypatch.setenv("AGENTIC_OS_APPS", "1")
            monkeypatch.setenv("AGENTIC_OS_WRITES_DIR", str(tmp_path / "writes"))
        # document answers are off for people until their qualification passes (agentic_os/knowledge/facts.py); the tests qualify them, so they turn
        # them on unless a test asks for the shipped default (env={"AGENTIC_OS_DOCUMENT_ANSWERS": "0"})
        monkeypatch.setenv("AGENTIC_OS_DOCUMENT_ANSWERS", "1")
        # Context Runtime #117 (the authoritative decision per fact) is not released: these tests stand it in with runtime-contracts #55's
        # own producer functions (tests/_cr_decisions_standin.py). Production has none and withholds every answer.
        try:
            from agentic_os.knowledge import decision_adapter
            from tests._cr_decisions_standin import producer
            monkeypatch.setattr(decision_adapter, "PRODUCER", producer())
        except ImportError:                                     # no context-runtime / resolution contract here: answers are withheld
            pass
        for k, v in (env or {}).items():
            monkeypatch.setenv(k, v)
        self.mp = monkeypatch
        self._provider_arg = provider
        self.restart()

    def restart(self) -> None:
        """The app process starting again: a new app, a new gate and a new sign-in, over the same per-user files and environment."""
        self.cap = LocalCapability(port=PORT)
        self.provider = self._provider_arg if self._provider_arg is not None else LiveProjectionProvider()
        self.app = create_app(self.provider, capability=self.cap)
        backend = getattr(self.app.state, "fact_confirmations", None)
        if backend is not None and hasattr(backend, "_secret"):
            # the approvals layer's signing key, for this test installation only (never the machine's own approval secret)
            backend._secret = lambda: b"desktop-world-test-approval-key"
        self.client, self.csrf = self.session()

    # ── the person ────────────────────────────────────────────────────────────────────────────────────────
    def session(self):
        c = TestClient(self.app, base_url=BASE, raise_server_exceptions=False)
        r = c.post("/api/local/session", json={"code": self.cap.issue_launch_code()})
        assert r.status_code == 200, r.text
        j = r.json()
        c.headers["X-Agentic-Session"] = j["session_token"]
        return c, j["csrf_token"]

    def post(self, path: str, body: Any = None, client=None, csrf=None, **kw):
        return (client or self.client).post(path, json=body if body is not None else {}, headers={"X-Agentic-CSRF": csrf or self.csrf}, **kw)

    def put(self, path: str, body: Any, client=None, csrf=None):
        return (client or self.client).put(path, json=body, headers={"X-Agentic-CSRF": csrf or self.csrf})

    def delete(self, path: str, client=None, csrf=None):
        return (client or self.client).delete(path, headers={"X-Agentic-CSRF": csrf or self.csrf})

    def get(self, path: str, client=None, **kw):
        return (client or self.client).get(path, **kw)

    # ── folders ───────────────────────────────────────────────────────────────────────────────────────────
    def folder(self, name: str = "my-notes", files: Optional[Dict[str, Any]] = None) -> Path:
        d = self.tmp / name
        d.mkdir(parents=True, exist_ok=True)
        for fname, content in (files or {"readme.md": "# notes\n"}).items():
            p = d / fname
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content if isinstance(content, bytes) else str(content).encode("utf-8"))
        return d

    def register(self, folder: Path, client=None, csrf=None, project: str = PROJECT):
        r = self.post("/api/sources/propose", {"project_id": project, "text": f'use the files in "{folder}" as context'}, client, csrf)
        assert r.status_code == 200, r.text
        return self.post("/api/sources/confirm", {"project_id": project, "confirmed_by": "you", "sources": [{"kind": "files", "location": str(folder)}]}, client, csrf)

    def signout(self, client=None, csrf=None):
        return self.delete("/api/local/session", client, csrf)

    def remove(self, source_id: str, client=None, csrf=None, project: str = PROJECT):
        return self.post("/api/sources/remove", {"project_id": project, "source_id": source_id}, client, csrf)

    def listing(self, client=None, project: str = PROJECT):
        return self.get(f"/api/projects/{project}/sources", client).json()

    # ── agents ────────────────────────────────────────────────────────────────────────────────────────────
    def connect_agent(self, grants: Iterable[str] = ("projects.read", "sources.read")) -> Agent:
        from agentic_os.local_agents import LocalAgentStore
        store = LocalAgentStore(self.agents_dir)
        n = len(store.list())                                   # two agents cannot share a name: "test agent", "test agent 2", ...
        rec, path = store.connect("test agent" + (f" {n + 1}" if n else ""), grants=list(grants), client="generic")
        return Agent(self, rec, path.read_text().strip())

    def allow(self, agent: "Agent", source_ids: Optional[Iterable[str]] = None, client=None, csrf=None):
        """The person authorizes sources for an agent (default: every source this session has registered), as the app's screen does."""
        ids = list(source_ids) if source_ids is not None else [s["source_id"] for s in self.listing(client)]
        return self.put(f"/api/local-agents/{agent.record.id}/sources", {"source_ids": ids}, client, csrf)

    @property
    def app_store(self):
        return self.app.state.app_store

    def install_app(self, definition: Dict[str, Any]) -> Dict[str, Any]:
        return self.app_store.install("local", definition, by="test")

    @property
    def authority(self):
        return self.app.state.desktop_sources


def real_path(p: Path) -> str:
    return os.path.realpath(str(p))
