"""Fleet orchestrator — deploy modules and run their agents.

The Fleet ties the pieces together: it brings modules up (via their own compose files),
gives each module its declared agents, and dispatches agent work through the cost-aware
`Router`. Any action a module marks `approval_required` is routed to `Context` as a pending
approval instead of being executed directly.

Deployment here shells out to the module's own `docker compose` (each redevops.io module
ships one). It is intentionally thin: agentic-os orchestrates modules, it does not
re-implement them.
"""

from __future__ import annotations

import shutil
import os
import subprocess
import uuid
import threading
from dataclasses import dataclass, field
from pathlib import Path

from ._platform.child_env import child_environment
from .context import Approval, Context
from .registry import Module, Registry
from .router import Router, Task


#: what `git clone` of a public repository may need from this process: proxies and certificate authorities (no credential)
_GIT_NETWORK_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "SSL_CERT_FILE",
                      "SSL_CERT_DIR", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH")


@dataclass
class ModuleStatus:
    name: str
    deployed: bool
    agents: tuple[str, ...]
    detail: str = ""


class Fleet:
    def __init__(self, registry: Registry, router: Router, context: Context,
                 workdir: str | Path = ".agentic-os/modules", *, authority=None, authority_key: str = "fleet",
                 tenant: str = ""):
        from agentic_os.mission.profile import assert_authority
        assert_authority(authority, where="Fleet")       # production: agent work needs a durable authority guard
        # mission-authority/v1: agent work (incl. detached background jobs) is checked against the owner's envelope
        # (`authority_key`) as capability ``fleet.<module>.<action>``; unset in development, required in production.
        self.authority = authority
        self.authority_key = authority_key
        self.tenant = tenant or os.environ.get("AGENTIC_OS_TENANT", "default")
        self.registry = registry
        self.router = router
        self.context = context
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        # Hermes 0.17 background subagents: job_id -> {status,module,action,result}.
        self.jobs: dict[str, dict] = {}

    # --- lifecycle -----------------------------------------------------------
    def up(self, *names: str) -> list[ModuleStatus]:
        return [self._deploy(self.registry.get(n)) for n in (names or self.registry.names)]

    def down(self, *names: str) -> list[ModuleStatus]:
        out = []
        for n in (names or self.registry.names):
            m = self.registry.get(n)
            if m.deploy == "compose":
                self._compose(m, "down")
            out.append(ModuleStatus(m.name, deployed=False, agents=m.agents, detail="stopped"))
        return out

    def status(self) -> list[ModuleStatus]:
        out = []
        for m in self.registry:
            deployed = (self.workdir / m.name).exists() if m.deploy == "compose" else True
            out.append(ModuleStatus(m.name, deployed=deployed, agents=m.agents))
        return out

    def _deploy(self, m: Module) -> ModuleStatus:
        if m.deploy == "tool":
            return ModuleStatus(m.name, deployed=True, agents=m.agents, detail="tool (no service)")
        if not shutil.which("docker"):
            return ModuleStatus(m.name, deployed=False, agents=m.agents, detail="docker not available")
        path = self._ensure_checkout(m)
        self._compose(m, "up", "-d", cwd=path)
        return ModuleStatus(m.name, deployed=True, agents=m.agents, detail=f"compose up @ {path}")

    def _ensure_checkout(self, m: Module) -> Path:
        # In-monorepo apps have no separate repo url — their source lives at <monorepo>/<m.path>; only a
        # module with a real GitHub url (external repo) is cloned into the workdir.
        if m.path:
            return (Path(__file__).resolve().parent.parent / m.path)
        path = self.workdir / m.name
        if not path.exists() and m.url and shutil.which("git"):
            # a public module repository: no credential of this process is needed (a user's git credential helper is
            # still found through HOME); proxy and CA settings pass by name, and git never prompts
            env = child_environment(passthrough=_GIT_NETWORK_NAMES, extra={"GIT_TERMINAL_PROMPT": "0"})
            subprocess.run(["git", "clone", "--depth", "1", m.url, str(path)], check=False,
                           capture_output=True, env=env)
        return path

    def _compose(self, m: Module, *args: str, cwd: Path | None = None) -> None:
        if shutil.which("docker"):
            # compose interpolates the module's compose file from its environment, so it keeps this process's; the
            # managed platform secrets are never in that environment (secrets.bootstrap) and are given to it by name
            from agentic_os.secrets.bootstrap import managed_environment  # noqa: PLC0415
            compose_env = dict(os.environ)
            for name, value in managed_environment().items():
                compose_env.setdefault(name, value)
            subprocess.run(["docker", "compose", *args], cwd=str(cwd or self.workdir / m.name),
                           check=False, capture_output=True, env=compose_env)

    # --- agent work ----------------------------------------------------------
    def dispatch(self, module_name: str, agent: str, action: str, prompt: str,
                 capability: str = "reason", background: bool = False) -> Approval | str | dict:
        """Run one agent action. If the action needs approval, record it and stop short of
        executing; otherwise route the work to the cheapest capable model and return its output.

        With ``background=True`` (Hermes 0.17 background subagents), a non-approval action is
        launched as a detached job that returns immediately with ``{"job_id","status":"running"}``;
        the result lands in ``self.jobs[job_id]`` and a chat notification fires on completion."""
        m = self.registry.get(module_name)
        if agent not in m.agents:
            raise ValueError(f"module {module_name} has no agent {agent!r} (agents: {m.agents})")
        if m.needs_approval(action):
            return self.context.request_approval(
                module=module_name, action=action,
                summary=f"{agent} wants to {action}", payload={"prompt": prompt})
        lease = ""
        if self.authority is not None:
            from agentic_os.mission.authority import Action, Verdict
            res = self.authority.authorize(self.authority_key, self.tenant, Action(
                capability=f"fleet.{module_name}.{action}", arguments={"agent": agent}, risk_tier=1,
                side_effecting=False), lease_id=f"fleet:{module_name}:{action}:{uuid.uuid4().hex}",
                lease_meta={"kind": "fleet", "module": module_name, "action": action, "agent": agent})
            if res.verdict is Verdict.DENY:
                raise PermissionError(f"authority:{res.rule}: {res.reason}")
            if res.verdict is Verdict.ESCALATE:           # past a limit the owner set: a human decides
                return self.context.request_approval(
                    module=module_name, action=action,
                    summary=f"{agent} wants to {action} (authority: {res.rule})", payload={"prompt": prompt})
            lease = res.lease_id
        task = Task(prompt=prompt, capability=capability, system=self._system_prompt(m, agent))
        if background:
            return self._dispatch_background(m, action, task, lease)
        if lease:
            self.authority.dispatched(lease)
            try:
                text = self.router.run(task).text
            except BaseException:
                self.authority.reconcile(lease, executed=False)   # a model call that raised changed nothing outside
                raise
            self.authority.settle(lease)
            return text
        return self.router.run(task).text

    def _dispatch_background(self, m: Module, action: str, task: Task, lease: str = "") -> dict:
        job_id = f"job-{len(self.jobs) + 1:05d}"
        self.jobs[job_id] = {"status": "running", "module": m.name, "action": action, "result": None}
        notifier = getattr(self.context, "notifier", None)

        def _worker() -> None:
            try:
                if lease:
                    self.authority.dispatched(lease)
                text = self.router.run(task).text
                self.jobs[job_id].update(status="done", result=text)
                if lease:
                    self.authority.settle(lease)
                note = f"✅ background done · {m.name}: {action}"
            except Exception as e:  # noqa: BLE001
                if lease:
                    self.authority.reconcile(lease, executed=False)
                self.jobs[job_id].update(status="error", result=str(e))
                note = f"⚠ background failed · {m.name}: {action}: {e}"
            if notifier is not None:
                try:
                    notifier.send(note)
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=_worker, name=f"bg-{job_id}", daemon=True).start()
        return {"job_id": job_id, "status": "running", "module": m.name, "action": action}

    def job(self, job_id: str) -> dict | None:
        return self.jobs.get(job_id)

    def _system_prompt(self, m: Module, agent: str) -> str:
        biz = self.context.profile().get("name", "the business")
        return (f"You are the {agent} agent for the '{m.name}' module of {biz}'s Agentic Business OS. "
                f"You handle: {m.pain}. Act safely; never take irreversible action without approval.")
