#!/usr/bin/env python3
"""The integrated journey: installation to cross-app workflow, on REAL application services with synthetic data, a REAL model server,
the INSTALLED product build, driven through its UI in a real browser. One command per platform:

    python3 packaging/acceptance/integrated_journey/journey.py --platform macos-dmg   --installer <app.dmg>        --out <new dir>
    python3 packaging/acceptance/integrated_journey/journey.py --platform macos-store --installer "<rAIls Apps.app>" --out <new dir>
    packaging/acceptance/integrated_journey/run_linux_lima.sh --deb <app.deb> --out <new dir>          (Linux, in a throwaway VM)
    packaging/acceptance/integrated_journey/run_windows.ps1 -Installer <setup.exe|.msi> -Out <new dir>  (Windows, signing VM)

What it does, in order (each a step with its own pass/fail, duration and evidence in <out>/journey.json):

  install              the product build is installed from its installer (platforms.py)
  first-start          the installed app starts as its launcher starts it and the UI opens a session from the one-time launch code
  suite-up             the community suite (Twenty, ERPNext, Chatwoot, Lago, Listmonk; profile `workflows`) is started by the PUBLIC
                       bootstrap in deploy/apps, under a compose project of this run only (suite.py)
  suite-tenant         each core answers its own authenticated API with the manifest's credentials and holds the synthetic tenant
  model-server         a real OpenAI-compatible server answers on loopback behind a recording front (model_server.py)
  model-connect-ui     the person connects that endpoint (base URL + model) through the UI and the screen's test reaches the server
  model-answers        Sidekick's answer in the UI was produced with a completion the model server really returned (tokens, text)
  model-reaches-suite  the chosen model is what the installation hands its other readers (runtime configuration, not a second setting)
  apps-connect         the five apps are connected and verified in Connections > Apps (by the suite manifest's import, or Connect & verify)
  agent-mcp            an AI agent is connected in Connections > Agents and reaches the app through the built-in MCP helper
  <template>-launch    each workflow template is launched from the UI; an approval waits; nothing changed yet in the real apps
  <template>-approve   the person approves it in the UI; every declared effect is read back from the real apps, exactly once
  <template>-refuse    another run, refused in the UI, changes nothing in the real apps
  <template>-repeat    the same launch again sends nothing a second time
  restart              the app is stopped and started again: the model, the app connections, the agent (its MCP access) and the
                       decided approvals are all still there
  uninstall            the app is removed and nothing it started is left running
  cleanup              the suite's containers and volumes (this run's project only) and the model server are gone

A step that cannot run because one it needs failed is recorded as failed with ``blocked_by``; nothing is ever recorded as passed
without having run. The process exits 0 only when every step passed. Evidence is under <out>: journey.json (the summary),
tested.json (the installer and sidecar hashes, for gate_retention.py), screens/, model/calls.jsonl, logs.
"""
from __future__ import annotations

import argparse
import json
import os
import platform as _platform
import re
import secrets
import shutil
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cores  # noqa: E402
import mcp_stdio  # noqa: E402
import model_server  # noqa: E402
import platforms  # noqa: E402
import suite as suite_mod  # noqa: E402

SCHEMA = "redevops.integrated-journey/1"
TEMPLATES = json.loads((HERE / "templates.json").read_text(encoding="utf-8"))["templates"]
EFFECT_WAIT_S = 240
SYSTEM_PATH = {"darwin": "/usr/bin:/bin:/usr/sbin:/sbin", "linux": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
SETTLE_S = 15


def step_table() -> List[Dict[str, Any]]:
    """Every step of the journey: id, what it proves, which workstream's work it exercises, what it needs."""
    rows = [
        {"id": "install", "proves": "the product build is installed from its installer", "workstream": "F", "needs": []},
        {"id": "first-start", "proves": "the installed app starts as its launcher starts it and the UI opens a session", "workstream": "F", "needs": ["install"]},
        {"id": "suite-up", "proves": "the public bootstrap starts the community suite (workflows profile) with no private image", "workstream": "A", "needs": []},
        {"id": "suite-tenant", "proves": "each core answers its authenticated API and holds the synthetic tenant", "workstream": "A", "needs": ["suite-up"]},
        {"id": "model-server", "proves": "a real OpenAI-compatible model server answers on loopback", "workstream": "F", "needs": []},
        {"id": "model-connect-ui", "proves": "a generic OpenAI-compatible endpoint is connected through the UI and its test reaches the server", "workstream": "B", "needs": ["first-start", "model-server"]},
        {"id": "model-answers", "proves": "Sidekick's answer used a completion the connected model really returned", "workstream": "B", "needs": ["first-start", "model-server"]},
        {"id": "model-reaches-suite", "proves": "the chosen model is what the installation hands its other readers", "workstream": "B", "needs": ["first-start", "model-server"]},
        {"id": "apps-connect", "proves": "Twenty, ERPNext, Chatwoot, Lago and Listmonk are connected and verified in Connections > Apps", "workstream": "B", "needs": ["first-start", "suite-up"]},
        {"id": "agent-mcp", "proves": "an agent connected in the UI reaches the app through the built-in MCP helper", "workstream": "C", "needs": ["first-start"]},
    ]
    for t in TEMPLATES:
        tid = t["id"]
        rows += [
            {"id": f"{tid}-launch", "proves": f"{t['title']}: launched from the UI for its seeded record, an approval waits, no effect yet in the real apps", "workstream": "D", "needs": ["apps-connect"], "template": tid},
            {"id": f"{tid}-refuse", "proves": f"{t['title']}: that run, refused in the UI, changes nothing in the real apps", "workstream": "D", "needs": [f"{tid}-launch"], "template": tid},
            {"id": f"{tid}-approve", "proves": f"{t['title']}: launched again and approved in the UI, every effect read back from the real apps exactly once", "workstream": "D", "needs": [f"{tid}-launch"], "template": tid},
            {"id": f"{tid}-repeat", "proves": f"{t['title']}: launching it again sends nothing a second time", "workstream": "D", "needs": [f"{tid}-approve"], "template": tid},
        ]
    rows += [
        {"id": "restart", "proves": "after a restart the model, app connections, agent and decided approvals are still there", "workstream": "B", "needs": ["first-start"]},
        {"id": "credentials-round-trip", "proves": "a model key and an app key saved in the app's credential store are read back and used after a restart", "workstream": "B", "needs": ["apps-connect", "model-server"]},
        {"id": "credentials-other-key", "proves": "started with a different store key (an OS store that lost or replaced its item), the app fails closed with clear words, and the saved keys are not lost: with the right key they work again", "workstream": "B", "needs": ["credentials-round-trip"]},
        {"id": "credentials-no-key", "proves": "started with no store key (OS store locked or denied), the app fails closed with clear words, saves nothing, and the saved keys work again once the key is back", "workstream": "B", "needs": ["credentials-round-trip"]},
        {"id": "os-store", "proves": "the installed launcher keeps its store key in the OS store (Keychain, Secret Service, key file, Credential Manager) and the round trip holds through it, including a locked or denied store", "workstream": "B", "needs": ["install"]},
        {"id": "uninstall", "proves": "the app is removed and nothing it started is left running", "workstream": "F", "needs": ["install"]},
        {"id": "cleanup", "proves": "this run's suite project and model server are gone", "workstream": "F", "needs": []},
    ]
    return rows


class StepFailed(Exception):
    def __init__(self, message: str, evidence: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.evidence = evidence or {}


class Journey:
    def __init__(self, a: argparse.Namespace):
        self.a = a
        self.out: Path = a.out.resolve()
        self.repo: Path = (a.repo or HERE.parents[2]).resolve()
        self.steps = {r["id"]: {**r, "status": "not-run"} for r in step_table()}
        self.order = [r["id"] for r in step_table()]
        self.ctx: Dict[str, Any] = {}
        self.t0 = time.time()
        self.doc: Dict[str, Any] = {
            "schema": SCHEMA, "platform": a.platform, "variant": platforms.variant_of(a.platform), "host": f"{_platform.system()} {_platform.machine()}",
            "repo_commit": _git(self.repo, "rev-parse", "HEAD"), "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "installer": {}, "model_server": {},
            "suite": {}, "notes": []}

    # ── bookkeeping ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def rel(self, p: Any) -> Any:
        if isinstance(p, str) and p.startswith(str(self.out)):
            return os.path.relpath(p, self.out)
        return p

    def _clean(self, v: Any) -> Any:
        if isinstance(v, dict):
            return {k: self._clean(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self._clean(x) for x in v]
        return self.rel(v)

    def write(self) -> None:
        steps = [self.steps[i] for i in self.order]
        passed = sum(1 for s in steps if s["status"] == "pass")
        failed = [s["id"] for s in steps if s["status"] == "fail"]
        by_ws: Dict[str, List[str]] = {}
        for s in steps:
            if s["status"] == "fail" and not s.get("blocked_by"):
                by_ws.setdefault(s["workstream"], []).append(s["id"])
        self.doc.update({"steps": [self._clean(s) for s in steps], "seconds": round(time.time() - self.t0, 1),
                         "summary": {"total": len(steps), "passed": passed, "failed": len(failed), "not_run": sum(1 for s in steps if s["status"] == "not-run"),
                                     "first_failures_by_workstream": by_ws},
                         "verdict": "PASS" if passed == len(steps) else "FAIL"})
        tmp = self.out / "journey.json.tmp"
        tmp.write_text(json.dumps(self.doc, indent=1) + "\n", encoding="utf-8")
        tmp.replace(self.out / "journey.json")

    def run_step(self, sid: str, fn: Callable[[], Any]) -> bool:
        s = self.steps[sid]
        blockers = [n for n in s["needs"] if self.steps[n]["status"] != "pass"]
        s["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if self.a.only and sid not in self.a.only and sid != "cleanup":
            s.update(status="fail", detail="not run: excluded by --only", seconds=0)
            self.write()
            return False
        if blockers:
            s.update(status="fail", blocked_by=blockers, seconds=0,
                     detail="not run: needs " + ", ".join(f"{b} ({self.steps[b]['status']})" for b in blockers))
            print(f"BLOCKED  {sid}: needs {', '.join(blockers)}", flush=True)
            self.write()
            return False
        t = time.time()
        try:
            res = fn()
            detail, ev = (res if isinstance(res, tuple) else (res, {}))
            s.update(status="pass", detail=str(detail)[:600], evidence=ev)
        except StepFailed as e:
            s.update(status="fail", detail=str(e)[:900], evidence=e.evidence)
        except Exception as e:  # noqa: BLE001 - a harness error is a failed step, said precisely
            s.update(status="fail", detail=f"{type(e).__name__}: {e}"[:900], evidence={"traceback": traceback.format_exc()[-1500:]})
        if s["status"] == "fail" and self.ctx.get("ui") is not None:
            ui = self.ctx["ui"]
            try:
                s.setdefault("evidence", {})["failure_screen"] = ui.shot(f"FAILED {sid}")
                s["evidence"]["failure_url"] = ui.page.url
                s["evidence"]["failure_text"] = re.sub(r"\s+", " ", ui.page.inner_text("body"))[:700]
            except Exception:  # noqa: BLE001 - the failure is recorded either way
                pass
        s["seconds"] = round(time.time() - t, 1)
        print(f"{s['status'].upper():8} {sid} ({s['seconds']} s): {str(s.get('detail', ''))[:220]}", flush=True)
        self.write()
        return s["status"] == "pass"

    # ── steps ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def s_install(self):
        inst = platforms.install(self.a.platform, self.a.installer, self.out / "install", self.repo)
        self.ctx["inst"] = inst
        self.doc["installer"] = {"name": inst.installer.name, "sha256": inst.installer_sha256, "sidecar_sha256": inst.sidecar_sha256, **inst.facts}
        (self.out / "tested.json").write_text(json.dumps({"artifact": inst.installer.name, "sha256": inst.installer_sha256,
                                                          "installer_sha256": inst.installer_sha256, "sidecar_sha256": inst.sidecar_sha256}, indent=1) + "\n")
        return f"installed {inst.installer.name} (sha256 {inst.installer_sha256[:12]}); sidecar {inst.sidecar_sha256[:12]}", inst.facts

    def _start_app(self, label: str, key_mode: str = "same"):
        inst = self.ctx["inst"]
        ports = self.ctx.setdefault("agent_ports", platforms.free_ports(3))
        run = platforms.start(inst, self.out / "home", self.out / f"sidecar-{label}.log", ports, extra_env=self.ctx.get("operator_env"),
                              key_mode=key_mode)
        self.ctx["run"] = run
        return run

    def s_first_start(self):
        run = self._start_app("first")
        ui = self.ctx.get("ui")
        if ui is None:
            try:
                import ui as ui_mod  # noqa: PLC0415
            except ImportError as e:
                raise StepFailed(f"the browser driver is not available ({e}); install playwright and its Chromium") from None
            ui = ui_mod.UI(self.out, browser=self.a.browser, headless=not self.a.headed)
            self.ctx["ui"] = ui
        said = ui.open(run.launch_url, run.origin)
        return f"started in {run.started_s} s at {run.origin}; {said}", {"shot": ui.shot("first start"), **run.facts}

    def s_suite_up(self):
        if self.a.suite_manifest:
            m = json.loads(Path(self.a.suite_manifest).read_text(encoding="utf-8"))
            if m.get("schema") == "aos.suite-manifest/v1":
                m = suite_mod.from_suite_manifest(m, Path(self.repo) / "deploy" / "apps" / "bootstrap" / "tenant.json")
            bad = suite_mod.manifest_problems(m)
            if bad:
                raise StepFailed("the given suite manifest is incomplete: " + "; ".join(bad))
            self.ctx["manifest"] = m
            self.doc["suite"] = {"given_manifest": True, "cores": sorted((m.get("apps") or {}).keys())}
            return "using the suite named by --suite-manifest (started and owned by someone else; not torn down by this run)", {}
        env = platforms.base_env(Path.home())
        env["HOME"] = os.environ.get("HOME", env["HOME"])
        docker = suite_mod.docker_available(env)
        project = f"isuite-f-{int(time.time()) % 100000}"
        base = 41000 + (int(time.time()) % 200) * 50
        s = suite_mod.Suite(self.repo, self.out, project, base, self.a.suite_cmd, env=env, build=self.a.suite_build)
        self.ctx["suite"] = s
        try:
            facts = s.up(timeout=self.a.suite_timeout)
        except suite_mod.SuiteError as e:
            self.doc["suite"] = {"project": project, "docker": docker, **e.facts}
            raise StepFailed(str(e), e.facts) from None
        self.ctx["manifest"] = s.manifest
        self.doc["suite"] = {"project": project, "docker": docker, **facts}
        what = (f"{len(facts['core_status'])} cores ({', '.join(f'{k} {v}' for k, v in sorted(facts['core_status'].items()))})" if facts.get("core_status")
                else f"{len(facts.get('services', []))} services")
        return f"{facts['bootstrap']} started {what} in {facts['bootstrap_seconds']} s", facts

    def s_suite_tenant(self):
        m = self.ctx["manifest"]
        cs = cores.clients(m)
        self.ctx["cores"] = cs
        seen, bad = {}, []
        for name in cores.REQUIRED_CORES:
            if name not in cs:
                bad.append(f"{name}: not in the manifest")
                continue
            try:
                seen[name] = cs[name].health()
            except Exception as e:  # noqa: BLE001
                bad.append(f"{name}: {e}")
        seeds = m.get("seed") or {}
        missing = [k for t in TEMPLATES for k in _seed_keys(t) if cores.dig(m, k) is None]
        if missing:
            bad.append("the synthetic tenant lacks what the templates act on: " + ", ".join(sorted(set(missing))))
        if bad:
            raise StepFailed("; ".join(bad), {"answered": seen})
        return f"5 cores answered with their credentials; tenant {seeds.get('tenant') or m.get('tenant', {}).get('name', '?')}", {"answered": seen}

    def s_model_server(self):
        kind, path = pick_model(self.a)
        ep = model_server.ModelEndpoint(kind, path, self.out / "model", self.a.model_alias)
        self.ctx["model"] = ep
        d = ep.describe()
        self.doc["model_server"] = d
        if kind == "builtin":
            self.doc["notes"].append("model: the builtin minimal OpenAI-compatible server (real HTTP, deterministic text, not a language model)")
        # one direct completion, through the front, proves the server answers before the app is involved
        import urllib.request  # noqa: PLC0415
        req = urllib.request.Request(ep.url + "/chat/completions", method="POST", headers={"content-type": "application/json"},
                                     data=json.dumps({"model": self.a.model_alias, "messages": [{"role": "user", "content": "Reply with one short sentence."}], "max_tokens": 24}).encode())
        with urllib.request.urlopen(req, timeout=300) as r:
            assert r.status == 200
        got = model_server.answered(ep.calls_now())
        if not got:
            raise StepFailed("the model server answered no completion", d)
        return f"{kind} ({d['served_model_name']}) answers at {ep.url} as '{self.a.model_alias}'; a direct completion returned {got[-1]['completion_tokens']} tokens", d

    def s_model_connect_ui(self):
        ui, ep = self.ctx["ui"], self.ctx["model"]
        n0 = len(ep.calls_now())
        r = ui.connect_model(ep.url, self.a.model_alias)
        mine = [e for e in r.get("endpoints") or [] if str(e.get("url", "")).rstrip("/") in (ep.url.rstrip("/"), ep.url.rstrip("/")[:-3])]
        calls = ep.calls_now()[n0:]
        if not mine:
            raise StepFailed(f"after '{r.get('way')}' the installation lists no endpoint at {ep.url}", r)
        self.ctx["model_registered"] = True
        if not calls:
            why = "the screen offers no test of the endpoint" if r.get("test_words") is None else f"the screen's test said '{r.get('test_words')}'"
            raise StepFailed(f"the endpoint is saved through '{r.get('way')}', but nothing reached the model server while connecting: {why} (a connect that does not verify the model)", r)
        r["calls_during_connect"] = len(calls)
        return f"connected through '{r.get('way')}'; the test said '{r.get('test_words')}'; {len(calls)} call(s) reached the server", r

    def s_model_answers(self):
        ui, ep = self.ctx["ui"], self.ctx["model"]
        if not self.ctx.get("model_registered"):
            raise StepFailed("no model endpoint was saved through the UI (model-connect-ui)")
        # questions the app cannot answer from its own records (an approvals question is answered by the app itself, by design)
        asked = []
        for q in ("Draft a two-sentence friendly follow-up note to a new lead who asked about our pricing.",
                  "In one sentence, how do I politely remind a customer about an overdue invoice?"):
            n0 = len(ep.calls_now())
            r = ui.ask_sidekick(q)
            got = model_server.answered(ep.calls_now()[n0:])
            asked.append({"question": q, "answered": r["answered"], "model_completions": len(got)})
            if got:
                break
        r["asked"] = asked
        r["model_completions"] = len(got)
        if not r["answered"]:
            raise StepFailed("Sidekick showed no answer", r)
        if not got:
            raise StepFailed("Sidekick answered, but no completion of the connected model was used (the answer came from somewhere else)", r)
        return f"Sidekick answered with {len(got)} completion(s) of the connected model ({sum(c.get('completion_tokens') or 0 for c in got)} tokens)", r

    def s_model_reaches_suite(self):
        ui, ep = self.ctx["ui"], self.ctx["model"]
        if not self.ctx.get("model_registered"):
            raise StepFailed("no model endpoint was saved through the UI (model-connect-ui)")
        base = ep.url.rstrip("/").rsplit("/v1", 1)[0]
        r = ui.api("GET", "/api/installation-config")                # the installation's one configuration (#1190)
        if r["status"] == 200 and isinstance(r["json"], dict):
            models = r["json"].get("models") or {}
            ours = [e for e in models.get("endpoints") or [] if isinstance(e, dict) and str(e.get("url", "")).rstrip("/").rsplit("/v1", 1)[0] == base]
            roles = models.get("roles") or {}
            ev = {"route": "/api/installation-config", "roles": roles, "serving": models.get("serving"),
                  "suite_env": sorted((r["json"].get("suite_env") or {}).keys()) if isinstance(r["json"].get("suite_env"), dict) else None}
            if not ours:
                raise StepFailed("/api/installation-config lists no endpoint at the connected model's address", ev)
            ids = {e.get("id") for e in ours}
            if roles.get("apps") not in ids:
                raise StepFailed("the installation configuration does not give the connected model to the apps and suite services "
                                 f"(roles.apps is {roles.get('apps')!r}; the apps role needs an endpoint authorized for app_state)", ev)
            return "the installation configuration gives the connected model to " + ", ".join(k for k, v in roles.items() if v in ids), ev
        tried = {"/api/installation-config": r["status"]}
        for route in ("/api/runtime-config", "/api/config/runtime", "/api/installation/config", "/api/model-config"):
            r = ui.api("GET", route)
            tried[route] = r["status"]
            if r["status"] == 200 and ep.url.rstrip("/").rsplit("/v1", 1)[0] in json.dumps(r["json"]):
                return f"{route} names the connected endpoint", {"route": route}
        raise StepFailed("no runtime configuration the installation hands its readers names the connected model (tried "
                         + ", ".join(f"{k} -> {v}" for k, v in tried.items()) + ")", {"tried": tried})

    def s_apps_connect(self):
        ui, m = self.ctx["ui"], self.ctx["manifest"]
        missing = [c for c in cores.REQUIRED_CORES if not isinstance((m.get("apps") or {}).get(c), dict)]
        if missing:
            raise StepFailed(f"the suite manifest has no {', '.join(missing)}: nothing to connect")
        before = ui.business_apps()
        done, bad = {}, []
        names = {"twenty": "Twenty", "erpnext": "ERPNext", "chatwoot": "Chatwoot", "lago": "Lago", "listmonk": "Listmonk"}
        for p in cores.REQUIRED_CORES:
            row = before.get(p)
            if row is None:
                bad.append(f"{p}: not offered on Connections > Apps")
                continue
            if row.get("state") == "VERIFIED_READ" and row.get("health") == "ok":
                done[p] = "already connected (imported)"
                continue
            try:
                r = ui.connect_app(p, str(row.get("display_name") or names[p]), (m.get("apps") or {}).get(p) or {}, cores._secret)
                done[p] = r
            except Exception as e:  # noqa: BLE001
                bad.append(f"{p}: {e}")
        after = ui.business_apps()
        for p in cores.REQUIRED_CORES:
            row = after.get(p) or {}
            if not (row.get("state") == "VERIFIED_READ" and row.get("health") == "ok") and not any(b.startswith(p + ":") for b in bad):
                said = done.get(p, {}).get("said") if isinstance(done.get(p), dict) else None
                bad.append(f"{p}: not verified after Connect & verify (state {row.get('state')}, screen said: {said})")
        ev = {"before": {k: v.get("state") for k, v in before.items()}, "after": {k: v.get("state") for k, v in after.items()}, "done": done,
              "shot": ui.shot("apps connected")}
        if bad:
            raise StepFailed("; ".join(bad), ev)
        return "all five connected and verified: " + ", ".join(f"{k} ({'imported' if isinstance(v, str) else 'Connect & verify'})" for k, v in done.items()), ev

    def s_agent_mcp(self):
        ui, run = self.ctx["ui"], self.ctx["run"]
        secret = self.out / ".agent-connect.json"
        r = ui.connect_agent("Journey agent", secret)
        self.ctx["agent"] = {"id": r["agent_id"], "secret": secret}
        ev = {**r, "mcp": self._mcp(secret, run)}
        return f"agent {r['agent_id']} connected in the UI; MCP through {ev['mcp']['command']}: {len(ev['mcp']['tools'])} tools, projects_list answered", ev

    def _mcp(self, secret: Path, run) -> Dict[str, Any]:
        doc = json.loads(secret.read_text(encoding="utf-8"))
        server = doc.get("mcp_server") or {}
        if not server.get("command"):
            raise StepFailed("the connect answer names no MCP server to start (no built-in helper in this build)")
        # the PATH an MCP client gives a server it starts on a fresh computer: the system's own, not this shell's (no Homebrew, no nvm)
        env = {"PATH": SYSTEM_PATH.get(sys.platform, os.environ.get("PATH", "")), "HOME": str(run.home), "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
               "RAILS_AGENT_PORTS": ",".join(map(str, run.agent_ports)), "AGENTIC_OS_AGENT_PORTS": ",".join(map(str, run.agent_ports))}
        env.update({k: str(v) for k, v in (server.get("env") or {}).items()})
        cmd = str(server["command"])
        if not os.path.isabs(cmd) and shutil.which(cmd, path=env["PATH"]) is None:
            raise StepFailed(f"the app tells the agent to start '{cmd}' ({' '.join(Path(str(x)).name for x in server.get('args') or [])}), which a fresh computer does not have "
                             f"on its system PATH ({env['PATH']}): this build has no built-in MCP helper", {"mcp_server_command": cmd})
        try:
            return mcp_stdio.exercise(shutil.which(cmd, path=env["PATH"]) or cmd, [str(x) for x in server.get("args") or []], env, self.out / "mcp-helper.stderr.txt")
        except (mcp_stdio.McpError, OSError) as e:
            raise StepFailed(f"MCP through {Path(str(server['command'])).name}: {e}") from None

    # templates
    def _effects(self, tpl: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The probes to read. Of an ``any_of``, the places this suite has: a suite without a mail catcher sends through Chatwoot only,
        and that is not an error. An effect none of whose places exists is kept, so that it reads as an error."""
        probes, have = [], self.ctx.get("cores") or {}
        for e in tpl["effects"]:
            parts = e.get("any_of") or [e]
            present = [p for p in parts if p.get("core") in have]
            probes += present if (e.get("any_of") and present) else parts
        return probes

    def _snap(self, tpl) -> Dict[str, Any]:
        return cores.snapshot(self._effects(tpl), self.ctx["cores"], self.ctx["manifest"])

    def _deltas(self, tpl, before, after) -> Dict[str, Any]:
        out = {}
        for e in tpl["effects"]:
            parts = e.get("any_of") or [e]
            vals = []
            for p in parts:
                b, a = before.get(p["id"]), after.get(p["id"])
                if isinstance(b, int) and isinstance(a, int):
                    vals.append(a - b)
            out[e["id"]] = sum(vals) if vals else None
        return out

    # ── the second person (a template with separation of duties) ─────────────────────────────────────────────────────────────
    def _second_approver(self) -> None:
        """What an operator does so that a month-end correction can run on this installation: turn corrections on, point the app at
        the bank's statement export, name a second person who approves for the tenant, and restart the app. The launching person
        then may not decide the run (by design); the second person decides with their own approver credential. The credential is
        random, held in memory for the journey, and never written to evidence; only the variable NAMES are recorded."""
        if self.ctx.get("approver_token"):
            return
        m = self.ctx.get("manifest") or {}
        pc = m.get("payment_corrections")
        bp = m.get("bank_payment") or {}
        if not isinstance(pc, dict) and bp.get("reference") and bp.get("amount_on_statement"):
            # the bank's own statement export for the seeded, mis-keyed payment (synthetic, from the suite's tenant file): the books
            # say one amount, the bank says the invoice's amount. The desktop app is tenant "local".
            folder = self.out / "statements" / "local"
            folder.mkdir(parents=True, exist_ok=True)
            day = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400 * int(bp.get("days_ago") or 0)))
            (folder / "statement.csv").write_text("date,amount,reference,description\n"
                                                  f"{day},{bp['amount_on_statement']},{bp['reference']},incoming transfer\n", encoding="utf-8")
            pc = {"tenant": "local", "statements_dir": str(self.out / "statements"), "written_by": "the journey, from the suite's tenant file"}
        if not isinstance(pc, dict) or not pc.get("tenant") or not pc.get("statements_dir"):
            raise StepFailed("the suite manifest has no payment_corrections {tenant, statements_dir}: a correction needs "
                             "AGENTIC_OS_PAYMENT_CORRECTIONS=1, the bank's statement export and a second approver for the tenant")
        tok = secrets.token_urlsafe(32)
        env = {"AGENTIC_OS_PAYMENT_CORRECTIONS": "1", "AGENTIC_OS_BANK_STATEMENTS_DIR": str(pc["statements_dir"]),
               "AGENTIC_OS_APPROVER_TOKENS": f"{pc['tenant']}={tok}"}
        if pc.get("tenant_limits"):
            env["AGENTIC_OS_TENANT_LIMITS"] = pc["tenant_limits"] if isinstance(pc["tenant_limits"], str) else json.dumps(pc["tenant_limits"])
        self.doc["operator_config"] = {"variables": sorted(env), "why": "payment corrections and a second approver for the tenant"}
        self.ctx["operator_env"] = env
        self.ctx["run"].stop()
        run = self._start_app("operator")
        self.ctx["ui"].open(run.launch_url, run.origin)
        self.ctx["approver_token"], self.ctx["approver_tenant"] = tok, str(pc["tenant"])

    def _as_approver(self, method: str, route: str, body: Any = None) -> Dict[str, Any]:
        req = urllib.request.Request(self.ctx["run"].origin + route, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"authorization": "Bearer " + self.ctx["approver_token"], "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return {"status": r.status, "json": json.loads(r.read() or b"null")}
        except urllib.error.HTTPError as e:
            try:
                doc = json.loads(e.read() or b"null")
            except ValueError:
                doc = None
            return {"status": e.code, "json": doc}

    def _writes_ids(self) -> List[str]:
        r = self._as_approver("GET", "/api/writes?limit=200")
        if r["status"] != 200:
            raise StepFailed(f"the second person cannot list the proposed changes (GET /api/writes answered {r['status']}: {r['json']})")
        return [str(x.get("request_id")) for x in (r["json"] or {}).get("requests") or [] if isinstance(x, dict)]

    def _second_person_decides(self, tpl, known_writes: Optional[List[str]], approve: bool) -> Dict[str, Any]:
        """The launching person is refused by the UI first (separation of duties), then the second person decides."""
        ui = self.ctx["ui"]
        st = self.ctx[f"{tpl['id']}:launch"]
        self_try: Dict[str, Any]
        try:
            self_try = {"launcher_decided": ui.decide(tpl["match"], "approve" if approve else "reject", st["known"])}
        except Exception as e:  # noqa: BLE001 - expected: the launching person may not decide their own correction
            self_try = {"launcher_refused": str(e)[:300]}
        if "launcher_decided" in self_try:
            raise StepFailed("the person who launched the correction decided it alone: it needs a different person", self_try)
        if known_writes is None:
            raise StepFailed("the launching person was refused, as required, but no second person can decide on this installation: "
                             + (self.ctx.get("second_person_problem") or "the proposed changes are not visible to them"), self_try)
        fresh = [i for i in self._writes_ids() if i not in known_writes]
        if not fresh:
            raise StepFailed("no proposed change of the run is visible to the second person", self_try)
        shown = self._as_approver("GET", f"/api/writes/{fresh[0]}")
        digest = (shown["json"] or {}).get("digest") if isinstance(shown["json"], dict) else None
        if shown["status"] != 200 or not digest:
            raise StepFailed(f"the second person cannot read the proposed change ({shown['status']})", self_try)
        dec = self._as_approver("POST", f"/api/writes/{fresh[0]}/decision", {"approved": approve, "digest": digest, "attested": True})
        if dec["status"] != 200:
            raise StepFailed(f"the second person's decision was refused ({dec['status']}: {str(dec['json'])[:300]})", self_try)
        return {**self_try, "request": fresh[0], "decided_by_second_person": True, "state": (dec["json"] or {}).get("state")}

    def _launch_and_wait(self, tpl) -> Dict[str, Any]:
        ui = self.ctx["ui"]
        if tpl.get("approver") == "second-person":
            self._second_approver()
        known = [str(w.get("id")) for w in ui.waiting_approvals()]
        known_writes: Optional[List[str]] = []
        if tpl.get("approver") == "second-person":
            try:
                known_writes = self._writes_ids()
            except StepFailed as e:                                   # recorded; the decision step fails on it with the app's words
                known_writes, self.ctx["second_person_problem"] = None, str(e)
        subject = cores.resolve(tpl["subject"], self.ctx["manifest"]) if tpl.get("subject") else ""
        r = ui.launch_template(tpl, "" if subject is None else str(subject))
        deadline = time.time() + 180
        fresh = []
        while time.time() < deadline and not fresh:
            fresh = [w for w in ui.waiting_approvals() if str(w.get("id")) not in known]
            if not fresh:
                time.sleep(2)
        r["known"] = known
        r["known_writes"] = known_writes
        r["approval"] = fresh[0].get("id") if fresh else None
        return r

    def s_tpl_launch(self, tpl):
        before = self._snap(tpl)
        errs = {k: v for k, v in before.items() if not isinstance(v, int)}
        if errs:
            raise StepFailed("the effects cannot be read from the real apps: " + "; ".join(f"{k}: {v}" for k, v in errs.items()), {"before": before})
        r = self._launch_and_wait(tpl)
        if not r["approval"]:
            raise StepFailed(f"launched from {r['where']}, but no approval waited within 180 s", r)
        time.sleep(SETTLE_S)
        mid = self._snap(tpl)
        d = self._deltas(tpl, before, mid)
        changed = {k: v for k, v in d.items() if v}
        self.ctx[f"{tpl['id']}:launch"] = {"before": before, "known": r["known"], "known_writes": r["known_writes"]}
        if changed:
            raise StepFailed(f"the real apps changed BEFORE approval: {changed}", {**r, "before": before, "waiting": mid})
        return f"launched from {r['where']} ('{r['button']}'); approval {r['approval']} waits; nothing changed in the real apps", {**r, "before": before}

    def s_tpl_approve(self, tpl):
        """A new run for the same record (the refusal freed it), approved: every effect lands exactly once."""
        ui = self.ctx["ui"]
        before = self._snap(tpl)
        st = {**self._launch_and_wait(tpl), "before": before}
        if not st.get("approval"):
            raise StepFailed("launched again after the refusal, but no approval waited within 180 s", st)
        if tpl.get("approver") == "second-person":
            self.ctx[f"{tpl['id']}:launch"] = {**self.ctx[f"{tpl['id']}:launch"], "known": st["known"]}
            r = self._second_person_decides(tpl, st["known_writes"], approve=True)
        else:
            r = ui.decide(tpl["match"], "approve", st["known"])
        want = {e["id"]: e["delta"] for e in tpl["effects"]}
        deadline = time.time() + EFFECT_WAIT_S
        d: Dict[str, Any] = {}
        while time.time() < deadline:
            d = self._deltas(tpl, st["before"], self._snap(tpl))
            if all((d.get(k) or 0) >= v for k, v in want.items()):
                break
            time.sleep(5)
        time.sleep(SETTLE_S)                                        # a second send arrives late: read again after the run settled
        after = self._snap(tpl)
        d = self._deltas(tpl, st["before"], after)
        self.ctx[f"{tpl['id']}:approved"] = after
        ev = {**r, "deltas": d, "want": want, "after": after}
        wrong = {k: (d.get(k), v) for k, v in want.items() if d.get(k) != v}
        if wrong:
            raise StepFailed("after approval the real apps show " + ", ".join(f"{k}: {got} (want {v})" for k, (got, v) in wrong.items()), ev)
        return "approved in the UI; read back: " + ", ".join(f"{k} +{v}" for k, v in d.items()), ev

    def s_tpl_refuse(self, tpl):
        """The run launched in the launch step is refused: nothing may change, and the record is free to run again."""
        ui = self.ctx["ui"]
        st = self.ctx[f"{tpl['id']}:launch"]
        if tpl.get("approver") == "second-person":
            dec = self._second_person_decides(tpl, st["known_writes"], approve=False)
        else:
            dec = ui.decide(tpl["match"], "reject", st["known"])
        time.sleep(SETTLE_S + 15)
        d = self._deltas(tpl, st["before"], self._snap(tpl))
        changed = {k: v for k, v in d.items() if v}
        ev = {**dec, "deltas": d}
        if changed:
            raise StepFailed(f"a refused run changed the real apps: {changed}", ev)
        return "refused in the UI; nothing changed in the real apps", ev

    def s_tpl_repeat(self, tpl):
        ui = self.ctx["ui"]
        before = self._snap(tpl)
        try:
            r = self._launch_and_wait(tpl)
        except Exception as e:  # noqa: BLE001 - a launch the UI refuses as already done is a pass, if it changed nothing
            r = {"refused_launch": str(e)[:300], "approval": None}
        if r.get("approval") and tpl.get("approver") == "second-person":
            self.ctx[f"{tpl['id']}:launch"] = {**self.ctx[f"{tpl['id']}:launch"], "known": r["known"]}
            try:
                r["decision"] = self._second_person_decides(tpl, r["known_writes"], approve=True)
            except StepFailed as e:                                   # a repeat the app refuses to perform is what is wanted
                r["decision"] = {"refused": str(e)[:300]}
        elif r.get("approval"):
            r["decision"] = ui.decide(tpl["match"], "approve", r["known"])
        time.sleep(SETTLE_S + 15)
        d = self._deltas(tpl, before, self._snap(tpl))
        changed = {k: v for k, v in d.items() if v}
        ev = {**r, "deltas": d}
        if changed:
            raise StepFailed(f"the same launch, repeated, changed the real apps again: {changed}", ev)
        return ("repeated launch " + ("approved, " if r.get("approval") else "not offered again, ") + "nothing sent a second time"), ev

    def s_restart(self):
        ui, run = self.ctx["ui"], self.ctx["run"]
        before = {"egress": ui.api("GET", "/api/model-egress")["json"], "apps": {k: v.get("state") for k, v in _safe(ui.business_apps).items()},
                  "agents": ui.api("GET", "/api/local-agents")["json"], "approvals": ui.api("GET", "/api/approvals")["json"]}
        stopped = run.stop()
        run2 = self._start_app("second")
        said = ui.open(run2.launch_url, run2.origin)
        after = {"egress": ui.api("GET", "/api/model-egress")["json"], "apps": {k: v.get("state") for k, v in _safe(ui.business_apps).items()},
                 "agents": ui.api("GET", "/api/local-agents")["json"], "approvals": ui.api("GET", "/api/approvals")["json"]}
        bad, kept = [], []
        urls = lambda d: sorted(str(e.get("url")) for e in ((d or {}).get("endpoints") or []))  # noqa: E731
        if not self.ctx.get("model_registered"):
            bad.append("the model connection was not checked (none was saved in model-connect-ui)")
        elif urls(before["egress"]) != urls(after["egress"]) or not urls(after["egress"]):
            bad.append(f"model endpoints {urls(before['egress'])} -> {urls(after['egress'])}")
        else:
            kept.append("model")
        lost = [k for k, v in before["apps"].items() if v == "VERIFIED_READ" and after["apps"].get(k) != "VERIFIED_READ"]
        if self.steps["apps-connect"]["status"] != "pass":
            bad.append("the app connections were not checked (apps-connect did not pass)")
        elif lost:
            bad.append(f"app connections lost: {lost}")
        else:
            kept.append("apps")
        if not self.ctx.get("agent"):
            bad.append("the agent was not checked (agent-mcp did not connect one)")
        else:
            auth = ui.api("GET", "/api/local-agents/authority")["json"] or {}
            states = {a.get("id"): a.get("state") for a in (auth.get("agents") or [])}
            listed = {a.get("id"): a for a in ((after["agents"] or {}).get("agents") or [])}
            aid = self.ctx["agent"]["id"]
            if aid not in listed or listed[aid].get("revoked_at") or states.get(aid) not in (None, "active"):
                bad.append(f"agent {aid} after restart: {'not listed' if aid not in listed else (states.get(aid) or 'revoked')}")
            else:
                try:
                    self._mcp(self.ctx["agent"]["secret"], run2)
                    kept.append("agent (MCP works)")
                except StepFailed as e:
                    bad.append(f"the agent's MCP access after restart: {e}")
        n_recent = lambda d: len((d or {}).get("recent") or [])  # noqa: E731
        if n_recent(after["approvals"]) < n_recent(before["approvals"]):
            bad.append(f"decided approvals {n_recent(before['approvals'])} -> {n_recent(after['approvals'])}")
        else:
            kept.append(f"{n_recent(after['approvals'])} decided approval(s)")
        ev = {"stopped": stopped, "restarted_in_s": run2.started_s, "kept": kept, "apps_after": after["apps"], "endpoints_after": urls(after["egress"]),
              "recent_approvals": [n_recent(before["approvals"]), n_recent(after["approvals"])], "shot": ui.shot("after restart")}
        if bad:
            raise StepFailed(f"restarted in {run2.started_s} s; kept: {', '.join(kept) or 'nothing checked'}; " + "; ".join(bad), ev)
        return f"stopped ({stopped.get('stopped_by')}), started again in {run2.started_s} s; kept: {', '.join(kept)}; {said}", ev

    # ── the credential store (#1187 review F1/F4) ──────────────────────────────────────────────────────────────────────────────
    MODEL_KEY_ALIAS = "journey-keyed"

    def _restart_with(self, label: str, key_mode: str):
        ui = self.ctx["ui"]
        stopped = self.ctx["run"].stop()
        run = self._start_app(label, key_mode)
        ui.open(run.launch_url, run.origin)
        return run, stopped

    def _app_check(self, provider: str) -> Dict[str, Any]:
        """Check a saved app key with the app again (the key is read from the store and sent to the real core)."""
        ui = self.ctx["ui"]
        r = ui.api("POST", f"/api/apps/{provider}/check")
        row = (_safe(ui.business_apps) or {}).get(provider) or {}
        detail = (r["json"] or {}).get("detail") if isinstance(r["json"], dict) else None
        return {"status": r["status"], "detail": str(detail)[:300] if detail else None, "state": row.get("state"), "health": row.get("health"),
                "verified": str(row.get("verified") or "")[:200]}

    def _model_key_used(self) -> Dict[str, Any]:
        """Test the keyed endpoint: did the model server receive exactly the key saved for it?"""
        ui, ep = self.ctx["ui"], self.ctx["model"]
        n0 = len(ep.calls_now())
        r = ui.api("POST", f"/api/model-egress/{self.ctx['keyed_endpoint']}/test")
        calls = ep.calls_now()[n0:]
        sent = [c.get("auth_sha256_12") for c in calls if c.get("method") == "POST"]
        test = (r["json"] or {}).get("test") if isinstance(r["json"], dict) else None
        return {"status": r["status"], "calls": len(calls), "key_sent": bool(sent and sent[-1]),
                "right_key": bool(sent) and sent[-1] == self.ctx["model_key_hash"],
                "said": str((test or {}).get("words") or (test or {}).get("message") or (r["json"] or {}).get("detail") or "")[:300] if isinstance(r["json"], dict) else ""}

    def s_credentials_round_trip(self):
        ui, ep = self.ctx["ui"], self.ctx["model"]
        provider = next((p for p, v in (_safe(ui.business_apps) or {}).items() if v.get("state") == "VERIFIED_READ"), None)
        if provider is None:
            raise StepFailed("no app key is saved to read back (no app is connected)")
        key = "jk-" + secrets.token_urlsafe(24)                     # a synthetic key the local model server ignores
        self.ctx["model_key_hash"] = model_server._sha(("Bearer " + key).encode())[:12]
        r = ui.api("POST", "/api/model-egress", {"url": ep.url, "model": self.MODEL_KEY_ALIAS, "categories": ["question"], "key": key,
                                                 "note": "integrated journey: credential store round trip"})
        auth = (r["json"] or {}).get("authorization") if isinstance(r["json"], dict) else None
        if r["status"] != 200 or not auth:
            raise StepFailed(f"the app did not keep a model key ({r['status']}: {str((r['json'] or {}).get('detail') if isinstance(r['json'], dict) else '')[:300]})")
        self.ctx["keyed_endpoint"], self.ctx["app_key_provider"] = auth.get("id"), provider
        before = {"model": self._model_key_used(), "app": self._app_check(provider)}
        run, stopped = self._restart_with("credentials-same", "same")
        after = {"model": self._model_key_used(), "app": self._app_check(provider)}
        ev = {"provider": provider, "before": before, "after": after, "restarted_in_s": run.started_s}
        bad = []
        if not after["model"]["right_key"]:
            bad.append(f"after the restart the model server did not receive the saved key ({after['model']})")
        if not (after["app"]["status"] == 200 and after["app"]["state"] == "VERIFIED_READ" and after["app"]["health"] == "ok"):
            bad.append(f"after the restart the saved {provider} key did not check out ({after['app']})")
        if bad:
            raise StepFailed("; ".join(bad), ev)
        self.ctx["credentials_ok"] = True
        return f"a model key and the {provider} key were saved, the app restarted, and both were read back and used (the model server got the same key; {provider} accepted its key)", ev

    def _fail_closed_then_recover(self, label: str, key_mode: str, what: str):
        ui, ep = self.ctx["ui"], self.ctx["model"]
        provider = self.ctx["app_key_provider"]
        self._restart_with(f"credentials-{label}", key_mode)
        eg = ui.api("GET", "/api/model-egress")["json"] or {}
        creds = eg.get("credentials") if isinstance(eg, dict) else None
        during = {"credentials": creds, "model": self._model_key_used(), "app": self._app_check(provider)}
        # a new key may not be saved meanwhile: try to keep one, which must be refused
        r = ui.api("POST", "/api/model-egress", {"url": ep.url, "model": self.MODEL_KEY_ALIAS + "-2", "categories": ["question"],
                                                 "key": "jk-" + secrets.token_urlsafe(24), "note": "must be refused"})
        during["new_key_saved"] = r["status"] == 200
        during["new_key_answer"] = str((r["json"] or {}).get("detail") if isinstance(r["json"], dict) else "")[:300]
        if r["status"] == 200 and isinstance(r["json"], dict) and (r["json"].get("authorization") or {}).get("id"):
            ui.api("DELETE", f"/api/model-egress/{r['json']['authorization']['id']}")
        self._restart_with(f"credentials-{label}-back", "same")
        back = {"model": self._model_key_used(), "app": self._app_check(provider)}
        ev = {"during": during, "back": back}
        bad = []
        if during["model"]["right_key"]:
            bad.append(f"with {what} the saved model key was still sent")
        if during["app"]["status"] == 200 and during["app"]["health"] == "ok":
            bad.append(f"with {what} the saved {provider} key still checked out")
        words = " ".join(str(x) for x in (during["model"]["said"], during["app"]["detail"], during["app"]["verified"], during["new_key_answer"],
                                          json.dumps(creds or {}))).lower()
        if not re.search(r"store|key|keychain|credential", words):
            bad.append(f"with {what} nothing told the person why their keys cannot be used")
        if during["new_key_saved"]:
            bad.append(f"with {what} the app saved a new key anyway")
        if not back["model"]["right_key"] or back["app"]["health"] != "ok":
            bad.append(f"with the right key back, the saved keys did not work again (orphaned): {back}")
        if bad:
            raise StepFailed("; ".join(bad), ev)
        return f"with {what}: keys unusable and said so, no new key saved; with the right key back both work again", ev

    def s_credentials_other_key(self):
        return self._fail_closed_then_recover("other", "other", "a different store key")

    def s_credentials_no_key(self):
        return self._fail_closed_then_recover("none", "none", "no store key")

    #: B's REAL_STORE_CHECKS.md, by number, that each platform's gate needs (the KDE and KeePassXC checks 5 and 6 are recommended on Linux)
    OS_STORE_CHECKS = {"macos-dmg": ["1.1", "1.2", "1.3", "1.4", "10.1"], "macos-store": ["2.1", "10.1"],
                       "linux-deb": ["4.1", "4.2", "4.3", "4.4", "7.1", "7.2", "9.1", "9.2", "10.1"],
                       "linux-snap": ["8.1", "8.2", "8.3", "9.1", "9.2", "10.1"],
                       "windows-msi": ["3.1", "3.2", "3.3", "3.4", "10.1"], "windows-nsis": ["3.1", "3.2", "3.3", "3.4", "10.1"]}

    def s_os_store(self):
        """The launcher's own half: the key in the OS store, B's REAL_STORE_CHECKS.md. It drives the real launcher window and the OS
        store (Keychain Access, Seahorse, Credential Manager), so it is done on a scratch user or VM and recorded there; this step
        judges that record: ``--os-store-record FILE`` = {"system": ..., "build": ..., "checks": {"1.1": {"pass": true,
        "evidence": [paths]}, ...}}. It never opens an OS store itself, and never on a person's own account."""
        need = self.OS_STORE_CHECKS.get(self.a.platform, ["10.1"])
        if not self.a.os_store_record:
            where = ("this is marked a scratch system (JOURNEY_OS_STORE_SCRATCH=1): do REAL_STORE_CHECKS.md here and pass the record "
                     "with --os-store-record" if os.environ.get("JOURNEY_OS_STORE_SCRATCH") == "1"
                     else "not run here: the OS credential store is checked only on a scratch user or VM, never a person's own account")
            raise StepFailed(f"{where}; needed for {self.a.platform}: checks {', '.join(need)} of integrated-suite B/REAL_STORE_CHECKS.md")
        rec = json.loads(Path(self.a.os_store_record).read_text(encoding="utf-8"))
        checks = rec.get("checks") or {}
        missing = [c for c in need if c not in checks]
        failed = [c for c in need if c in checks and checks[c].get("pass") is not True]
        no_ev = [c for c in need if c in checks and checks[c].get("pass") is True and not checks[c].get("evidence")]
        ev = {"record": str(self.a.os_store_record), "system": rec.get("system"), "build": rec.get("build"), "needed": need,
              "checks": {c: checks.get(c) for c in need}}
        if not str(rec.get("system") or "").strip() or "scratch" not in str(rec.get("system")).lower() and "vm" not in str(rec.get("system")).lower():
            raise StepFailed("the record does not say it was made on a scratch user or VM", ev)
        bad = ([f"not recorded: {', '.join(missing)}"] if missing else []) + ([f"failed: {', '.join(failed)}"] if failed else []) + \
              ([f"passed without evidence: {', '.join(no_ev)}"] if no_ev else [])
        if bad:
            raise StepFailed("REAL_STORE_CHECKS.md " + "; ".join(bad), ev)
        return f"REAL_STORE_CHECKS.md {', '.join(need)} passed on {rec.get('system')} ({rec.get('build')})", ev

    def s_uninstall(self):
        run = self.ctx.get("run")
        stopped = run.stop() if run and run.alive() else {"stopped_by": "not running"}
        self._close_ui()
        r = platforms.uninstall(self.ctx["inst"], self.out / "install")
        r["stopped"] = stopped
        bad = []
        if r.get("app_left"):
            bad.append("the application is still on disk")
        if r.get("running_after_removal"):
            bad.append(f"processes from it still run: {r['running_after_removal']}")
        if r.get("remove_exit") not in (None, 0):
            bad.append(f"the uninstaller exited {r['remove_exit']}")
        if bad:
            raise StepFailed("; ".join(bad), r)
        return "removed; nothing left running from it", r

    def s_cleanup(self):
        ev: Dict[str, Any] = {}
        self._close_ui()
        if self.ctx.get("run") and self.ctx["run"].alive():
            ev["app"] = self.ctx["run"].stop()
        if self.ctx.get("model"):
            self.ctx["model"].stop()
            ev["model_server"] = "stopped"
        s = self.ctx.get("suite")
        if s is not None and not self.a.keep_suite:
            ev["suite"] = s.down()
        elif s is not None:
            ev["suite"] = f"kept running (--keep-suite): docker compose -p {s.project} down -v removes it"
        secret = self.out / ".agent-connect.json"
        if secret.exists():
            secret.unlink()
        bad = []
        if isinstance(ev.get("suite"), dict) and (ev["suite"].get("containers_left") or ev["suite"].get("volumes_left")):
            bad.append(f"left behind: {ev['suite'].get('containers_left')} container(s), {ev['suite'].get('volumes_left')} volume(s)")
        if bad:
            raise StepFailed("; ".join(bad), ev)
        return "suite project, model server and the agent's connect answer removed", ev

    def _close_ui(self) -> None:
        ui = self.ctx.pop("ui", None)
        if ui is not None:
            self.doc["console_errors"] = ui.console_errors[:50]
            try:
                ui.close()
            except Exception:  # noqa: BLE001 - closing the browser never fails the run
                pass

    # ── run ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def run(self) -> int:
        self.out.mkdir(parents=True, exist_ok=True)
        self.write()
        try:
            self.run_step("install", self.s_install)
            self.run_step("first-start", self.s_first_start)
            self.run_step("suite-up", self.s_suite_up)
            self.run_step("suite-tenant", self.s_suite_tenant)
            self.run_step("model-server", self.s_model_server)
            self.run_step("model-connect-ui", self.s_model_connect_ui)
            self.run_step("model-answers", self.s_model_answers)
            self.run_step("model-reaches-suite", self.s_model_reaches_suite)
            self.run_step("apps-connect", self.s_apps_connect)
            self.run_step("agent-mcp", self.s_agent_mcp)
            for t in TEMPLATES:
                self.run_step(f"{t['id']}-launch", lambda t=t: self.s_tpl_launch(t))
                self.run_step(f"{t['id']}-refuse", lambda t=t: self.s_tpl_refuse(t))
                self.run_step(f"{t['id']}-approve", lambda t=t: self.s_tpl_approve(t))
                self.run_step(f"{t['id']}-repeat", lambda t=t: self.s_tpl_repeat(t))
            self.run_step("restart", self.s_restart)
            self.run_step("credentials-round-trip", self.s_credentials_round_trip)
            self.run_step("credentials-other-key", self.s_credentials_other_key)
            self.run_step("credentials-no-key", self.s_credentials_no_key)
            self.run_step("os-store", self.s_os_store)
            self.run_step("uninstall", self.s_uninstall)
        finally:
            self.run_step("cleanup", self.s_cleanup)
            self._close_ui()
            self.doc["finished"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self.write()
        print(json.dumps(self.doc["summary"]), flush=True)
        return 0 if self.doc["verdict"] == "PASS" else 1


def _safe(fn):
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return {}


def _seed_keys(tpl: Dict[str, Any]) -> List[str]:
    keys = []

    def walk(x):
        if isinstance(x, str) and x.startswith("$"):
            keys.append(x[1:])
        elif isinstance(x, list):
            for y in x:
                walk(y)
        elif isinstance(x, dict):
            for y in x.values():
                walk(y)
    for e in tpl["effects"]:
        walk(e)
    return keys


def _git(repo: Path, *args: str) -> str:
    import subprocess  # noqa: PLC0415
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def find_local_model() -> Optional[str]:
    """A small instruct model already on this computer (never downloaded by the journey)."""
    hub = Path.home() / ".cache" / "huggingface" / "hub"
    for name in ("models--Qwen--Qwen2.5-0.5B-Instruct", "models--Qwen--Qwen2.5-1.5B-Instruct", "models--HuggingFaceTB--SmolLM2-360M-Instruct"):
        snaps = sorted((hub / name / "snapshots").glob("*")) if (hub / name / "snapshots").is_dir() else []
        for s in snaps:
            if (s / "config.json").exists() and any(s.glob("*.safetensors")):
                return str(s)
    return None


def pick_model(a: argparse.Namespace):
    if a.model_server != "auto":
        return a.model_server, a.model_path
    mlx = shutil.which("mlx_lm.server") or (str(Path.home() / ".local" / "bin" / "mlx_lm.server") if (Path.home() / ".local" / "bin" / "mlx_lm.server").exists() else None)
    if sys.platform == "darwin" and _platform.machine() == "arm64" and mlx:
        p = a.model_path or find_local_model()
        if p:
            return "mlx", p
    if shutil.which("llama-server") and a.model_path.endswith(".gguf") and Path(a.model_path).is_file():
        return "llama", a.model_path
    return "builtin", ""


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--platform", choices=platforms.PLATFORMS, required=True)
    ap.add_argument("--installer", type=Path, required=True, help="the DMG, the assembled Store .app, the .deb, the .snap, the .msi or the NSIS setup")
    ap.add_argument("--out", type=Path, required=True, help="a NEW directory for the evidence")
    ap.add_argument("--repo", type=Path, help="the agentic-os checkout whose deploy/apps starts the suite (default: this one)")
    ap.add_argument("--model-server", choices=("auto", "mlx", "llama", "builtin", "url"), default="auto")
    ap.add_argument("--model-path", default="", help="mlx: a model directory already on disk; llama: a .gguf file already on disk; url: a loopback address of a model server already running")
    ap.add_argument("--model-alias", default="qwen2.5-0.5b-instruct", help="the model name the person types in the UI")
    ap.add_argument("--suite-cmd", default="", help="the bootstrap command, if not the one deploy/apps provides ({project}, {state}, {profile} are filled in)")
    ap.add_argument("--suite-manifest", default="", help="use a suite someone else started (its manifest); this run neither starts nor removes it")
    ap.add_argument("--suite-timeout", type=int, default=3600)
    ap.add_argument("--os-store-record", default="", help="the record of B's REAL_STORE_CHECKS.md made on a scratch user or VM (JSON), judged by os-store")
    ap.add_argument("--suite-build", action="store_true", help="build the suite images from this checkout (suite.sh --build) instead of pulling them")
    ap.add_argument("--keep-suite", action="store_true", help="leave this run's suite project running at the end (the cleanup step then fails)")
    ap.add_argument("--browser", default="chromium", choices=("chromium", "webkit", "firefox"))
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--only", default="", help="comma-separated step ids to run (the others are recorded as not run); for debugging, never for a gate")
    a = ap.parse_args(argv)
    a.only = [x for x in a.only.split(",") if x] if a.only else []
    if a.out.exists() and any(a.out.iterdir()):
        print(f"{a.out} is not empty: use a new directory", file=sys.stderr)
        return 2
    return Journey(a).run()


if __name__ == "__main__":
    raise SystemExit(main())
