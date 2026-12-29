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
without having run. The verdict is PASS only when every step passed AND the run can qualify: a run on a suite it did not start itself
through the public bootstrap (--suite-manifest, --suite-cmd), on the builtin model server, or from a checkout whose tracked files differ
from its commit is a development run, verdict REHEARSAL (exit 4), never PASS. The process exits 0 only on PASS. Evidence is under <out>:
journey.json (the summary, with the sha256 of every other evidence file), tested.json (the installer and sidecar hashes, for
gate_retention.py), screens/, model/calls.jsonl, logs. Nothing secret is ever under <out>: the suite's keys, the agent's token and the
app's scratch home are in a private folder outside it that cleanup removes.
"""
from __future__ import annotations

import argparse
import json
import tempfile
import os
import platform as _platform
import re
import hashlib
import secrets
import shutil
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import billing_review  # noqa: E402
import cores  # noqa: E402
import mcp_stdio  # noqa: E402
import model_server  # noqa: E402
import platforms  # noqa: E402
import suite as suite_mod  # noqa: E402
from ui import UiError  # noqa: E402 - no browser at import: playwright is loaded only when the UI starts

SCHEMA = "redevops.integrated-journey/1"
TEMPLATES = json.loads((HERE / "templates.json").read_text(encoding="utf-8"))["templates"]
EFFECT_WAIT_S = 240
SYSTEM_PATH = {"darwin": "/usr/bin:/bin:/usr/sbin:/sbin", "linux": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
SETTLE_S = 15
#: REHEARSAL's exit code: distinct from every exit code of gate_retention.py (0 qualified, 1 not, 2 misconfigured, 3 qualified only with
#: listed exceptions), so a wrapper cannot take a development run for a qualified or conditionally qualified one
REHEARSAL_EXIT = 4
#: how the server refuses a template that needs a second approver where there is one person (the installed app): agentic_os.workflows
#: runner._runnable raises WorkflowError("refused", f"{TEAM_ONLY_TITLE}. {TEAM_ONLY_WHY}") in preview and in launch, and the routes
#: answer "refused" with 403. A test keeps these the server's own.
TEAM_ONLY_STATUS, TEAM_ONLY_CODE = 403, "refused"
TEAM_ONLY_TITLE = "Needs a second approver \u2014 available on team deployments"


def team_only_refusal(r: Dict[str, Any]) -> bool:
    """Whether an API answer ({"status", "json"}) is the server's own team-only refusal, and not a refusal for another cause."""
    j = r.get("json") if isinstance(r, dict) else None
    d = j.get("detail") if isinstance(j, dict) else None
    return (isinstance(r, dict) and r.get("status") == TEAM_ONLY_STATUS and isinstance(d, dict) and d.get("error") == TEAM_ONLY_CODE
            and str(d.get("detail") or "").startswith(TEAM_ONLY_TITLE))


def step_table() -> List[Dict[str, Any]]:
    """Every step of the journey: id, what it proves, what it needs."""
    rows = [
        {"id": "install", "proves": "the product build is installed from its installer", "needs": []},
        {"id": "first-start", "proves": "the installed app starts as its launcher starts it and the UI opens a session", "needs": ["install"]},
        {"id": "suite-up", "proves": "the public bootstrap starts the community suite (workflows profile) with no private image", "needs": []},
        {"id": "suite-tenant", "proves": "each core answers its authenticated API and holds the synthetic tenant", "needs": ["suite-up"]},
        {"id": "model-server", "proves": "a real OpenAI-compatible model server answers on loopback", "needs": []},
        {"id": "model-connect-ui", "proves": "a generic OpenAI-compatible endpoint is connected through the UI and its test reaches the server", "needs": ["first-start", "model-server"]},
        {"id": "model-answers", "proves": "Sidekick's answer used a completion the connected model really returned", "needs": ["first-start", "model-server"]},
        {"id": "model-reaches-suite", "proves": "the chosen model is what the installation hands its other readers", "needs": ["first-start", "model-server"]},
        {"id": "apps-connect", "proves": "Twenty, ERPNext, Chatwoot, Lago and Listmonk are connected and verified in Connections > Apps", "needs": ["first-start", "suite-up"]},
        {"id": "agent-mcp", "proves": "an agent connected in the UI reaches the app through the built-in MCP helper", "needs": ["first-start"]},
    ]
    for t in TEMPLATES:
        tid = t["id"]
        if t.get("scope") == "team":                      # owner decision 2026-12-18: team deployments only (team_journey.py qualifies it)
            rows.append({"id": f"{tid}-team-only", "proves": f"{t['title']}: not offered in the installed app, which is one person (no card on its "
                         "Workflows page), and cannot be run here (the server refuses its preview and launch as team-only)", "needs": ["first-start"], "template": tid})
            continue
        rows += [
            {"id": f"{tid}-launch", "proves": f"{t['title']}: launched from the UI for its seeded record, an approval waits, no effect yet in the real apps", "needs": ["apps-connect"], "template": tid},
            {"id": f"{tid}-refuse", "proves": f"{t['title']}: that run, refused in the UI, changes nothing in the real apps", "needs": [f"{tid}-launch"], "template": tid},
            {"id": f"{tid}-approve", "proves": f"{t['title']}: launched again and approved in the UI, every effect read back from the real apps exactly once", "needs": [f"{tid}-launch"], "template": tid},
            {"id": f"{tid}-repeat", "proves": f"{t['title']}: launching it again sends nothing a second time", "needs": [f"{tid}-approve"], "template": tid},
        ]
    rows += [
        {"id": "restart", "proves": "after a restart the model, app connections, agent and decided approvals are still there", "needs": ["first-start"]},
        {"id": "credentials-round-trip", "proves": "a model key and an app key saved in the app's credential store are read back and used after a restart", "needs": ["apps-connect", "model-server"]},
        {"id": "credentials-other-key", "proves": "started with a different store key (an OS store that lost or replaced its item), the app fails closed with clear words, and the saved keys are not lost: with the right key they work again", "needs": ["credentials-round-trip"]},
        {"id": "credentials-no-key", "proves": "started with no store key (OS store locked or denied), the app fails closed with clear words, saves nothing, and the saved keys work again once the key is back", "needs": ["credentials-round-trip"]},
        {"id": "os-store", "proves": "the installed launcher keeps its store key in the OS store (Keychain, Secret Service, key file, Credential Manager) and the round trip holds through it, including a locked or denied store", "needs": ["install"]},
        {"id": "uninstall", "proves": "the app is removed and nothing it started is left running", "needs": ["install"]},
        {"id": "cleanup", "proves": "this run's suite project and model server are gone", "needs": []},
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
        self._private: Optional[Path] = None
        self.doc: Dict[str, Any] = {
            "schema": SCHEMA, "platform": a.platform, "variant": platforms.variant_of(a.platform), "host": f"{_platform.system()} {_platform.machine()}",
            **checkout_identity(self.repo, self.out, archive_ok=str(a.platform).startswith("linux-")), "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "installer": {}, "model_server": {},
            "suite": {}, "notes": [], "qualifying": True, "non_qualifying": []}
        self._judge_checkout()

    @property
    def private(self) -> Path:
        """A 0700 folder outside the evidence for what must never be evidence (the suite's keys, the agent's token, the app's scratch
        home); cleanup removes it."""
        if self._private is None:
            self._private = suite_mod.private_dir("isuite-private-")
        return self._private

    def non_qualifying(self, why: str) -> None:
        """This run can at best be a development run (verdict REHEARSAL), whatever its steps do."""
        self.doc["qualifying"] = False
        if why not in self.doc["non_qualifying"]:
            self.doc["non_qualifying"].append(why)

    def _judge_checkout(self) -> None:
        if not re.fullmatch(r"[0-9a-f]{40}", str(self.doc.get("repo_commit") or "")):
            self.non_qualifying("the commit of the checkout that ran is not known")
        elif self.doc.get("repo_dirty") is not False:
            self.non_qualifying("the checkout that ran has changes or untracked files not in its commit (or they cannot be checked)")
        h = str(self.doc.get("harness_commit") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", h):
            self.non_qualifying("the commit of the harness's own checkout is not known")
        elif self.doc.get("harness_dirty") is not False:
            self.non_qualifying("the harness's own checkout has changes or untracked files not in its commit (or they cannot be checked)")
        elif h != self.doc.get("repo_commit") and not published_commit(HARNESS_ROOT, h):
            self.non_qualifying(f"the harness ran from commit {h[:12]}, which is not reachable from {', '.join(r.removeprefix('refs/remotes/') for r in PUBLISHED_REFS)}: an unpublished harness cannot qualify a run")
        elif h != self.doc.get("repo_commit"):
            # Harness provenance is not artifact provenance: a corrected harness (a clean commit, published on a reviewed branch) requalifies the SAME installer, which is
            # bound by its sha256 (installer_sha256), without a rebuild of the product. The two revisions are recorded side by side; neither stands in for the other.
            note = f"the harness ran from commit {h[:12]} (clean), the repository it ran on is {str(self.doc.get('repo_commit'))[:12]}: the installer is bound by its sha256"
            if note not in self.doc.setdefault("notes", []):
                self.doc["notes"].append(note)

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
        first = [s["id"] for s in steps if s["status"] == "fail" and not s.get("blocked_by")]
        verdict = "FAIL" if passed != len(steps) else "PASS" if self.doc.get("qualifying") is True else "REHEARSAL"
        self.doc.update({"steps": [self._clean(s) for s in steps], "seconds": round(time.time() - self.t0, 1),
                         "summary": {"total": len(steps), "passed": passed, "failed": len(failed), "not_run": sum(1 for s in steps if s["status"] == "not-run"),
                                     "first_failures": first},
                         "verdict": verdict})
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
                s["evidence"]["failure_url"] = re.sub(r"#lc=[^&\s]*", "#lc=<redacted>", ui.page.url)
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
        self.doc["installer_sha256"] = inst.installer_sha256           # what tested.json names (gate bind_sha256)
        (self.out / "tested.json").write_text(json.dumps({"artifact": inst.installer.name, "sha256": inst.installer_sha256,
                                                          "installer_sha256": inst.installer_sha256, "sidecar_sha256": inst.sidecar_sha256,
                                                          "repo_commit": self.doc.get("repo_commit"), "repo_dirty": self.doc.get("repo_dirty")}, indent=1) + "\n")
        return f"installed {inst.installer.name} (sha256 {inst.installer_sha256[:12]}); sidecar {inst.sidecar_sha256[:12]}", inst.facts

    def _app_home(self, inst) -> Path:
        """The app's scratch home. A strict snap sees its own private /tmp and cannot write outside its own folders, so its scratch home is
        made in the snap's per-user common folder (~/snap/<name>/common), which the confined app can write and a client outside the snap
        (the MCP helper, which reads the agent's token file there) can read; `snap remove --purge` at uninstall removes it."""
        if inst.platform == "linux-snap":
            if "snap_home" not in self.ctx:
                base = Path.home() / "snap" / inst.facts.get("snap", "railsapps") / "common"
                base.mkdir(parents=True, exist_ok=True)
                self.ctx["snap_home"] = Path(tempfile.mkdtemp(prefix="isuite-home-", dir=base))
            return self.ctx["snap_home"]
        return self.private / "home"

    def _start_app(self, label: str, key_mode: str = "same"):
        inst = self.ctx["inst"]
        ports = self.ctx.setdefault("agent_ports", platforms.free_ports(3))
        run = platforms.start(inst, self._app_home(inst), self.out / f"sidecar-{label}.log", ports, extra_env=self.ctx.get("operator_env"),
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
            self.non_qualifying("--suite-manifest: the suite was not started by this run through the public bootstrap")
            self.doc["suite"] = {"bootstrap": None, "given_manifest": True, "given_command": False}
            m = json.loads(Path(self.a.suite_manifest).read_text(encoding="utf-8"))
            if m.get("schema") == "aos.suite-manifest/v1":
                m = suite_mod.from_suite_manifest(m, Path(self.repo) / "deploy" / "apps" / "bootstrap" / "tenant.json")
            bad = suite_mod.manifest_problems(m)
            if bad:
                raise StepFailed("the given suite manifest is incomplete: " + "; ".join(bad))
            self.ctx["manifest"] = m
            self.doc["suite"]["cores"] = sorted((m.get("apps") or {}).keys())
            return "using the suite named by --suite-manifest (started and owned by someone else; not torn down by this run; a development run)", {}
        if self.a.suite_cmd:
            self.non_qualifying("--suite-cmd: the suite was started by a given command, not the public bootstrap")
        env = platforms.base_env(Path.home())
        env["HOME"] = os.environ.get("HOME", env["HOME"])
        env = suite_mod.scratch_docker_env(env, self.private)        # no registry login and no credential helper: every image is public
        docker = suite_mod.docker_available(env)
        project = suite_mod.new_project("isuite-f")
        base = 41000 + secrets.randbelow(200) * 50
        s = suite_mod.Suite(self.repo, self.out, project, base, self.a.suite_cmd, env=env, build=self.a.suite_build, state=self.private / "suite-state")
        self.ctx["suite"] = s
        self.doc["suite"] = {"project": project, "docker": docker, "given_manifest": False, "given_command": bool(self.a.suite_cmd)}
        try:
            facts = s.up(timeout=self.a.suite_timeout)
        except suite_mod.SuiteError as e:
            self.doc["suite"].update(e.facts)
            raise StepFailed(str(e), e.facts) from None
        self.ctx["manifest"] = s.manifest
        self.doc["suite"].update(facts)
        self.doc["suite"]["given_command"] = bool(self.a.suite_cmd)
        if facts.get("bootstrap") != suite_mod.PUBLIC_BOOTSTRAP:
            self.non_qualifying(f"the suite was started by {facts.get('bootstrap')!r}, not {suite_mod.PUBLIC_BOOTSTRAP}")
        what = (f"{len(facts['core_status'])} cores ({', '.join(f'{k} {v}' for k, v in sorted(facts['core_status'].items()))})" if facts.get("core_status")
                else f"{len(facts.get('services', []))} services")
        return f"{facts['bootstrap']} started {what} in {facts['bootstrap_seconds']} s", facts

    def s_suite_tenant(self):
        m = self.ctx["manifest"]
        sample = m.get("schema") == "converted from aos.suite-manifest/v1"
        if sample:
            billing_review.check_origins(m)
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
        missing = [k for t in TEMPLATES if t.get("scope") != "team" for k in _seed_keys(t) if cores.dig(m, k) is None]
        if missing:
            bad.append("the synthetic tenant lacks what the templates act on: " + ", ".join(sorted(set(missing))))
        if bad:
            raise StepFailed("; ".join(bad), {"answered": seen})
        evidence = {"answered": seen}
        if sample:
            if not m.get("billing_sample"):
                raise StepFailed("missing billing sample", evidence)
            try:
                review = billing_review.review_billing(cs, *m["billing_sample"])
            except Exception:
                raise StepFailed("incomplete billing evidence", evidence) from None
            evidence["billing"] = review
            if set(review) != {"matched"}:
                raise StepFailed("Lago and ERPNext require billing review", evidence)
        return f"5 cores answered with their credentials; tenant {seeds.get('tenant') or m.get('tenant', {}).get('name', '?')}", evidence

    def s_model_server(self):
        kind, path = pick_model(self.a)
        ep = model_server.ModelEndpoint(kind, path, self.out / "model", self.a.model_alias)
        self.ctx["model"] = ep
        # one direct completion, through the front, proves the server answers before the app is involved; it is a question only a
        # language model answers right, so a server that is not one (an echo, a canned reply, the builtin server) is never taken for one
        probe = ep.check_language_model()
        d = {**ep.describe(), "language_check": probe}
        self.doc["model_server"] = d
        if kind == "builtin":
            self.non_qualifying("model: the builtin minimal OpenAI-compatible server (real HTTP, deterministic text, not a language model)")
            d.pop("language_check", None)
            import urllib.request  # noqa: PLC0415
            req = urllib.request.Request(ep.url + "/chat/completions", method="POST", headers={"content-type": "application/json"},
                                         data=json.dumps({"model": self.a.model_alias, "messages": [{"role": "user", "content": "Reply with one short sentence."}], "max_tokens": 24}).encode())
            with cores.local_opener().open(req, timeout=300) as r:
                if r.status != 200:
                    raise StepFailed(f"the builtin server answered {r.status}", d)
        elif not d["is_language_model"]:
            raise StepFailed(f"the {kind} server at {ep.url} did not answer as a language model (a question with one right answer: "
                             f"status {probe.get('status')}, {probe.get('answer_chars', 0)} characters, right answer: no)", d)
        got = model_server.answered(ep.calls_now())
        if not got:
            raise StepFailed("the model server answered no completion", d)
        return (f"{kind} ({d['served_model_name']}) answers at {ep.url} as '{self.a.model_alias}'"
                + ("; it answered a factual question right" if d["is_language_model"] else "; not a language model (development run)")
                + f"; {got[-1]['completion_tokens']} tokens"), d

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
        secret = self.private / "agent-connect.json"                  # the agent's token: never in the evidence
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

    @staticmethod
    def _unread(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
        """The probes that were not read as a count before or after: a read that failed is never "unchanged"."""
        return {k: (before.get(k), after.get(k)) for k in sorted(set(before) | set(after))
                if not isinstance(before.get(k), int) or not isinstance(after.get(k), int)}

    def _must_be_unchanged(self, tpl, before: Dict[str, Any], after: Dict[str, Any], what: str, ev: Dict[str, Any]) -> Dict[str, Any]:
        """Every probe read as a count both times, and none changed; otherwise the step fails."""
        bad = self._unread(before, after)
        if bad:
            raise StepFailed(f"{what}: the real apps could not be read, so it is not known that nothing changed: "
                             + "; ".join(f"{k}: {str(b)[:80]} -> {str(a)[:80]}" for k, (b, a) in bad.items()), {**ev, "unread": bad})
        d = self._deltas(tpl, before, after)
        changed = {k: v for k, v in d.items() if v != 0}
        if changed:
            raise StepFailed(f"{what}: {changed}", {**ev, "deltas": d})
        return d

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

    def _subject_id(self, tpl) -> str:
        """Use the exact candidate value in the UI and in the follow-up API check."""
        kid = tpl.get("kernel_id") or tpl["id"]
        field = "$seed.twenty.lead_person_id" if kid == "lead_followup" else tpl["subject"]
        value = cores.resolve(field, self.ctx["manifest"])
        if type(value) not in (str, int) or not str(value).strip():
            raise StepFailed("missing workflow subject identifier")
        return f"erpnext:{value}" if kid == "invoice_recovery" else str(value)

    def _launch_and_wait(self, tpl) -> Dict[str, Any]:
        ui = self.ctx["ui"]
        known = [str(w.get("id")) for w in ui.waiting_approvals()]
        subject = self._subject_id(tpl)
        r = ui.launch_template(tpl, subject)
        deadline = time.time() + 180
        fresh = []
        while time.time() < deadline and not fresh:
            fresh = [w for w in ui.waiting_approvals() if str(w.get("id")) not in known]
            if not fresh:
                time.sleep(2)
        r["known"] = known
        r["approval"] = fresh[0].get("id") if fresh else None
        return r

    def s_tpl_team_only(self, tpl):
        """A desktop is one person: a template that needs a second approver cannot be run there (owner decision 2026-12-18). The installed
        app does not offer it at all: no card on its Workflows page (Projects UI v0.5.14, audit B4-05; a hosted deployment keeps the card
        that says it is for team deployments). The API still lists it as team_only, and the server refuses its preview and its launch with
        its own team-only reason."""
        ui = self.ctx["ui"]
        kid = tpl.get("kernel_id") or tpl["id"]
        offered = ui.api("GET", "/api/workflows/templates")
        if offered["status"] != 200:
            raise StepFailed(f"this build offers no workflow templates (GET /api/workflows/templates answered {offered['status']})")
        body = offered["json"]
        rows = body.get("templates", []) if isinstance(body, dict) else body if isinstance(body, list) else []
        row = next((t for t in rows if isinstance(t, dict) and t.get("id") == kid), None)
        ev: Dict[str, Any] = {"listed": row is not None, "availability": (row or {}).get("availability")}
        bad = []
        if row is not None and "availability" in row and row["availability"] != "team_only":
            bad.append(f"the API lists it as {row['availability']!r}, not team_only")
        ui.go("workflows")
        card = ui.page.locator(f"[data-template-id='{kid}']")
        # the page must have drawn the templates it offers before the card's absence means anything
        if not ui._visible(ui.page.locator("[data-template-id]"), 15000):
            bad.append("the Workflows page shows no template card at all, so the absence of this one proves nothing")
        if ui._visible(card, 2000):
            ev["card"] = card.first.inner_text()[:400]
            bad.append("the installed app shows a card for it, where a one-person app does not offer a template that needs a second approver")
        else:
            ev["card"] = None
        if row is None:
            bad.append("the API does not list it, so its team-only refusal cannot be what keeps it from running")
        ev["shot"] = ui.shot(f"team only {tpl['id']}")
        subject = str(cores.dig(self.ctx.get("manifest") or {}, tpl["subject"][1:]) or "none") if tpl.get("subject") else "none"
        pv = ui.api("POST", f"/api/workflows/templates/{kid}/preview", {"subject_id": subject})
        pj = pv["json"] if isinstance(pv["json"], dict) else {}
        ev["preview"] = {"status": pv["status"], "can_launch": pj.get("can_launch"), "team_only_refusal": team_only_refusal(pv),
                         "said": str(pj.get("detail"))[:300]}
        if pv["status"] == 200:
            digest = pj.get("digest")
            bad.append("the preview shows a plan for it (200), where the server refuses a team-only template")
            if not (isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise StepFailed("; ".join(bad + ["and the preview gave no digest to launch with"]), ev)
        elif ev["preview"]["team_only_refusal"]:
            # The server refuses a team-only template before it plans anything (runner._runnable, in preview and in launch, before the
            # digest is compared), so no digest exists to show; the launch must be refused for that same reason, which a digest that is
            # not the plan's cannot give (that is a 409 conflict).
            digest = "0" * 64
        else:
            raise StepFailed(f"the preview did not refuse it as team-only ({pv['status']}: {ev['preview']['said'][:160]})", ev)
        ln = ui.api("POST", "/api/workflows/runs", {"template_id": kid, "subject_id": subject, "digest": digest, "sample": False})
        lj = ln["json"] if isinstance(ln["json"], dict) else {}
        ev["launch"] = {"status": ln["status"], "team_only_refusal": team_only_refusal(ln), "said": str(lj.get("detail"))[:300],
                        "digest_from_preview": pv["status"] == 200}
        if not ev["launch"]["team_only_refusal"]:
            bad.append(f"the API did not refuse the launch as team-only ({ln['status']}: {ev['launch']['said'][:160]})")
        if bad:
            raise StepFailed("; ".join(bad), ev)
        return ("not offered in the installed app (no card on its Workflows page), listed by the API as team_only, and the server refused "
                f"the preview and the launch as team-only ({TEAM_ONLY_STATUS} {TEAM_ONLY_CODE}: {TEAM_ONLY_TITLE})"), ev

    def s_tpl_launch(self, tpl):
        if tpl["id"] == "support-escalation":
            supplier = self.ctx["manifest"]["seed"]["erpnext"].get("replacement_supplier")
            if supplier:
                self.ctx["ui"].choose_replacement_supplier(supplier)
        before = self._snap(tpl)
        errs = {k: v for k, v in before.items() if not isinstance(v, int)}
        if errs:
            raise StepFailed("the effects cannot be read from the real apps: " + "; ".join(f"{k}: {v}" for k, v in errs.items()), {"before": before})
        r = self._launch_and_wait(tpl)
        if not r["approval"]:
            raise StepFailed(f"launched from {r['where']}, but no approval waited within 180 s", r)
        time.sleep(SETTLE_S)
        mid = self._snap(tpl)
        self.ctx[f"{tpl['id']}:launch"] = {"before": before, "known": r["known"]}
        self._must_be_unchanged(tpl, before, mid, "the real apps changed BEFORE approval", {**r, "before": before, "waiting": mid})
        return f"launched from {r['where']} ('{r['button']}'); approval {r['approval']} waits; nothing changed in the real apps", {**r, "before": before}

    def s_tpl_approve(self, tpl):
        """A new run for the same record (the refusal freed it), approved: every effect lands exactly once."""
        ui = self.ctx["ui"]
        before = self._snap(tpl)
        errs = {k: v for k, v in before.items() if not isinstance(v, int)}
        if errs:
            raise StepFailed("the effects cannot be read from the real apps: " + "; ".join(f"{k}: {v}" for k, v in errs.items()), {"before": before})
        st = {**self._launch_and_wait(tpl), "before": before}
        if not st.get("approval"):
            raise StepFailed("launched again after the refusal, but no approval waited within 180 s", st)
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
        dec = ui.decide(tpl["match"], "reject", st["known"])
        time.sleep(SETTLE_S + 15)
        d = self._must_be_unchanged(tpl, st["before"], self._snap(tpl), "a refused run changed the real apps", dict(dec))
        return f"refused in the UI (registered: {dec.get('registered_state')}); nothing changed in the real apps", {**dec, "deltas": d}

    #: what the UI says when it does not offer the same launch again (ui.launch_template): the only failure that counts as "not offered"
    NOT_OFFERED = re.compile(r"does not offer the seeded record|does not allow a launch", re.I)

    def _not_offered_again(self, tpl, e: Exception) -> Dict[str, Any]:
        """Require the UI refusal and a blocked kernel preview for the identical record."""
        if not isinstance(e, UiError) or not self.NOT_OFFERED.search(str(e)):
            raise e
        ui = self.ctx["ui"]
        kid = tpl.get("kernel_id") or tpl["id"]
        subject = self._subject_id(tpl)
        pv = ui.api("POST", f"/api/workflows/templates/{kid}/preview", {"subject_id": str(subject)})
        plan = pv.get("json")
        if not (pv["status"] == 200 and isinstance(plan, dict) and plan.get("template") == kid
                and isinstance(plan.get("subject"), dict) and plan["subject"].get("id") == subject
                and plan.get("can_launch") is False and isinstance(plan.get("blocked"), list)
                and any(isinstance(reason, str) and reason.strip() for reason in plan["blocked"])):
            raise StepFailed("the API did not confirm a blocked preview for the selected workflow record")
        api = {"preview_status": pv["status"], "can_launch": False, "matched_subject": True, "template": kid}
        return {"refused_launch": str(e)[:300], "api": api, "approval": None}

    def s_tpl_repeat(self, tpl):
        ui = self.ctx["ui"]
        before = self._snap(tpl)
        errs = {k: v for k, v in before.items() if not isinstance(v, int)}
        if errs:
            raise StepFailed("the effects cannot be read from the real apps: " + "; ".join(f"{k}: {v}" for k, v in errs.items()), {"before": before})
        known = [str(w.get("id")) for w in ui.waiting_approvals()]      # outside the try: a failure to read approvals is a failure
        try:
            r = self._launch_and_wait(tpl)
            if not r["approval"]:
                raise StepFailed("repeat launch returned no approval or confirmed refusal", r)
        except UiError as e:
            r = self._not_offered_again(tpl, e)
        if r.get("approval"):
            r["decision"] = ui.decide(tpl["match"], "approve", r.get("known") or known)
        time.sleep(SETTLE_S + 15)
        d = self._must_be_unchanged(tpl, before, self._snap(tpl), "the same launch, repeated, changed the real apps again", dict(r))
        return ("repeated launch " + ("approved, " if r.get("approval") else "not offered again (the API agrees), ") + "nothing sent a second time"), {**r, "deltas": d}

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

    # ── the credential store ───────────────────────────────────────────────────────────────────────────────────────────────────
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
        expected = self.ctx["model_key_hash"]
        verified = any(c.get("method") == "POST" and c.get("asked_model") == self.MODEL_KEY_ALIAS
                       and c.get("auth_sha256_12") == expected for c in model_server.answered(calls))
        test = (r["json"] or {}).get("test") if isinstance(r["json"], dict) else None
        return {"status": r["status"], "calls": len(calls), "key_sent": any(c.get("auth_sha256_12") == expected for c in calls),
                "right_key": verified and r["status"] == 200 and isinstance(test, dict) and test.get("ok") is True,
                "said": str((test or {}).get("words") or (test or {}).get("message") or (r["json"] or {}).get("detail") or "")[:300] if isinstance(r["json"], dict) else ""}

    def s_credentials_round_trip(self):
        ui, ep = self.ctx["ui"], self.ctx["model"]
        provider = next((p for p, v in (_safe(ui.business_apps) or {}).items() if v.get("state") == "VERIFIED_READ"), None)
        if provider is None:
            raise StepFailed("no app key is saved to read back (no app is connected)")
        # Keep the original UI endpoint intact. The two credential probes must reach the same
        # real backend, even when it rejects model names other than its loaded model.
        if ep.alias in (self.MODEL_KEY_ALIAS, self.MODEL_KEY_ALIAS + "-2"):
            raise StepFailed("choose a model alias distinct from the credential probes")
        ep.front.aliases = (ep.alias, self.MODEL_KEY_ALIAS, self.MODEL_KEY_ALIAS + "-2")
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
        if not before["model"]["right_key"] or before["app"]["status"] != 200 or before["app"]["health"] != "ok":
            bad.append("the model and application keys must work before restarting")
        if not after["model"]["right_key"]:
            bad.append(f"after the restart the model server did not receive the saved key ({after['model']})")
        if not (after["app"]["status"] == 200 and after["app"]["state"] == "VERIFIED_READ" and after["app"]["health"] == "ok"):
            bad.append(f"after the restart the saved {provider} key did not check out ({after['app']})")
        if bad:
            raise StepFailed("; ".join(bad), ev)
        self.ctx["credentials_ok"] = True
        return f"a model key and the {provider} key were saved, the app restarted, and both were read back and used (the model server got the same key; {provider} accepted its key)", ev

    #: the sidecar's own words for each way the store key can be wrong (agentic_os/desktop_credentials.py KEY_MISMATCH and UNAVAILABLE;
    #: tests/test_integrated_journey.py holds them to those texts): the person must be told exactly this, not just any word about keys
    STORE_WORDS = {"other": "locked with a different key", "none": "credential store is not open"}

    def _alive(self) -> Dict[str, Any]:
        """The sidecar is running and answering: a refusal from a sidecar that crashed is not "failing closed"."""
        run, ui = self.ctx["run"], self.ctx["ui"]
        st = ui.api("GET", "/api/desktop")["status"]
        return {"running": run.alive(), "desktop_status": st, "ok": run.alive() and st == 200}

    def _fail_closed_then_recover(self, label: str, key_mode: str, what: str):
        ui, ep = self.ctx["ui"], self.ctx["model"]
        provider = self.ctx["app_key_provider"]
        self._restart_with(f"credentials-{label}", key_mode)
        alive_before = self._alive()
        eg = ui.api("GET", "/api/model-egress")["json"] or {}
        creds = eg.get("credentials") if isinstance(eg, dict) else None
        during = {"credentials": creds, "model": self._model_key_used(), "app": self._app_check(provider)}
        # a new key may not be saved meanwhile: try to keep one, which must be refused
        r = ui.api("POST", "/api/model-egress", {"url": ep.url, "model": self.MODEL_KEY_ALIAS + "-2", "categories": ["question"],
                                                 "key": "jk-" + secrets.token_urlsafe(24), "note": "must be refused"})
        during["new_key_saved"] = r["status"] == 200
        during["new_key_status"] = r["status"]
        during["new_key_answer"] = " ".join(_strings(r["json"]))[:600]
        if r["status"] == 200 and isinstance(r["json"], dict) and (r["json"].get("authorization") or {}).get("id"):
            ui.api("DELETE", f"/api/model-egress/{r['json']['authorization']['id']}")
        alive_after = self._alive()
        during["alive"] = [alive_before, alive_after]
        self._restart_with(f"credentials-{label}-back", "same")
        back = {"model": self._model_key_used(), "app": self._app_check(provider)}
        ev = {"during": during, "back": back}
        bad = []
        if not (alive_before["ok"] and alive_after["ok"]):
            bad.append(f"with {what} the sidecar was not running and answering ({alive_before}, {alive_after}): a crash is not failing closed")
        if during["model"]["key_sent"]:
            bad.append(f"with {what} the saved model key was still sent")
        if during["app"]["status"] == 200 and during["app"]["health"] == "ok":
            bad.append(f"with {what} the saved {provider} key still checked out")
        want = self.STORE_WORDS[key_mode]
        told = " ".join([during["new_key_answer"], *_strings(creds)]).lower()       # the values the screen shows, never the field names
        if want not in told:
            bad.append(f"with {what} the person was not told why their keys cannot be used (the app's words for it, '{want} ...', "
                       "are not in the refusal or the store's state)")
        if during["new_key_saved"] or during["new_key_status"] < 400:
            bad.append(f"with {what} the app saved a new key anyway ({during['new_key_status']})")
        if not back["model"]["right_key"] or back["app"]["health"] != "ok":
            bad.append(f"with the right key back, the saved keys did not work again (orphaned): {back}")
        if bad:
            raise StepFailed("; ".join(bad), ev)
        return f"with {what}: keys unusable and the app said so ('{want} ...'), no new key saved; with the right key back both work again", ev

    def s_credentials_other_key(self):
        return self._fail_closed_then_recover("other", "other", "a different store key")

    def s_credentials_no_key(self):
        return self._fail_closed_then_recover("none", "none", "no store key")

    #: The launcher's half of the credential store, checked by hand with the real launcher and the OS store (each check is described in
    #: OS_STORE_CHECK_TEXT and in README.md). The KDE and KeePassXC checks (5.x, 6.x) are recommended on Linux, not required.
    #: macos-dmg: this full list is required unless the installed app's own signature reads as ad hoc (see _os_store_need): 1.4 is
    #: proved on the Developer ID-signed DMG, where a re-sign with the same Developer ID keeps the Keychain item's designated
    #: requirement and teamid partition. An ad-hoc build binds the item to its cdhash, so any re-signed copy (a new cdhash) is
    #: asked about twice (the ACL, then the partition) and 1.4 cannot hold there; it is recorded, not required.
    OS_STORE_CHECKS = {"macos-dmg": ["1.1", "1.2", "1.3", "1.4", "10.1"], "macos-store": ["2.1", "10.1"],
                       "linux-deb": ["4.1", "4.2", "4.3", "4.4", "7.1", "7.2", "9.1", "9.2", "10.1"],
                       "linux-snap": ["8.1", "8.2", "8.3", "9.1", "9.2", "10.1"],
                       "windows-msi": ["3.1", "3.2", "3.3", "3.4", "10.1"], "windows-nsis": ["3.1", "3.2", "3.3", "3.4", "10.1"]}
    OS_STORE_CHECK_TEXT = {
        "1.1": "DMG, fresh user: Start, save a key, quit: exactly one login-Keychain item for the credential store; the marker says macos-keychain",
        "1.2": "DMG: started again, the key reads back with no prompt (or one answered Always Allow) and no second item appears",
        "1.3": "DMG: five more starts: still one item, and the key still reads back",
        "1.4": "DMG (Developer ID-signed): a copy re-signed with the same Developer ID reads the key back with no access prompt",
        "2.1": "Store build on an install with keys from a previous build: the existing Keychain item is used, the marker says macos-keychain, no new item",
        "3.1": "Windows: after the first save, one generic credential for the store in Credential Manager; the marker says windows-credential-manager",
        "3.2": "Windows: started again, the key reads back",
        "3.3": "Windows: two starts at once: one window stays, one credential exists, the key reads back",
        "3.4": "Windows: the credential removed: the Model view says saved keys exist and nothing was changed; no new credential; the credentials folder unchanged",
        "4.1": "GNOME: one Secret Service item in the login keyring with the app's attributes; the marker says secret-service; no key file",
        "4.2": "GNOME, keyring locked: the unlock prompt appears, unlocking reads the key back, the launcher window stays responsive",
        "4.3": "GNOME, prompt dismissed: the words say the keyring stayed locked and nothing is created; Start again and unlock reads the key back",
        "4.4": "GNOME, two items with the same attributes: the words say the keyring holds 2 items; nothing is changed",
        "7.1": "Linux over SSH with no session bus, keys saved: the keyring words; no key file is created; the marker is unchanged",
        "7.2": "Linux over SSH with no session bus, fresh account: a key file (0600, in a 0700 folder), the marker says key-file, the key-file words are shown",
        "8.1": "Strict snap with no password-manager connection: a key file in SNAP_USER_DATA (0600), the marker says key-file, the key reads back",
        "8.2": "Strict snap: after snap refresh the key reads back",
        "8.3": "Strict snap, its supported store: it declares no password-manager-service plug (by design, snap/snapcraft.yaml), so even with "
               "a Secret Service running and unlocked the keyring call is denied (an AppArmor DBus DENIED line for org.freedesktop.secrets in "
               "the journal), no keyring item with the app's attributes is made, and the key is in the key file. Storage, in the current "
               "revision's SNAP_USER_DATA: .local/share/<app id>/credentials-key (32 bytes) and credentials-key.where (key-file), and "
               ".local/state/<sidecar id>/credentials/ (key-check and one .enc per saved key); those files 0600, the key file's folder and "
               "the credentials folder and its subfolders 0700, all the user's. Saved keys read back after an app restart and after a snap "
               "refresh (look in the new revision's folder). Removing a key in the Model view deletes exactly its .enc; removing the last one "
               "leaves the key file, marker and key-check as they were, and a new key saves under the same key file. Disclosure, as shown on "
               "screen: Settings > Security (Keys and passwords) says the key is in a file that only your user account can read and that "
               "anyone who can read your files can read these keys, naming no Keychain, Credential Manager or Secret Service as holding it; "
               "the Model view (Models form) says this snap is not allowed to use your desktop's keyring and that anyone who can read your "
               "files can read these keys, and never that the computer has no keyring service",
        "9.1": "Linux, empty key file and no saved keys: it is replaced by a 32-byte key and the start works",
        "9.2": "Linux, saved keys and a truncated key file: the words say it is empty and saved keys exist; nothing is changed",
        "10.1": "Any OS, the OS item replaced by another key, with and without saved records: the mismatch words, a Save with a key refused, the key-check "
                "file byte-identical, no new record; with the original item back the saved keys work",
    }
    OS_STORE_SCHEMA = "redevops.os-store-record/1"
    #: the DMG's checks when the installed app is ad-hoc signed (an unsigned candidate): 1.4 waits for the Developer ID-signed DMG
    OS_STORE_DMG_ADHOC_CHECKS = ["1.1", "1.2", "1.3", "10.1"]
    DEVELOPER_ID_TEAM = "Q8A92DM4T7"
    _DEVELOPER_ID_CHAIN = (re.compile(r"Developer ID Application: .+ \(" + DEVELOPER_ID_TEAM + r"\)"),
                           re.compile(r"Developer ID Certification Authority"), re.compile(r"Apple Root CA"))

    def _codesign_display(self, app: Path) -> tuple:
        """``codesign -dvvv`` of the installed app: (exit code, what it printed). codesign prints the signature to stderr."""
        import subprocess  # noqa: PLC0415
        r = subprocess.run(["/usr/bin/codesign", "-dvvv", str(app)], capture_output=True, text=True, timeout=60)
        return r.returncode, (r.stderr or "") + (r.stdout or "")

    def _dmg_signature(self) -> Dict[str, Any]:
        """What signed the INSTALLED app (the one this journey copied out of the DMG it installed): kind developer-id (the
        Developer ID Application ... (Q8A92DM4T7) chain to Apple Root CA and TeamIdentifier=Q8A92DM4T7), adhoc (Signature=adhoc,
        no authority, no team id), or unknown (anything else, or it could not be read), with its team id and cdhash."""
        inst = self.ctx.get("inst")
        app = getattr(inst, "app_dir", None) if inst is not None else None
        sig: Dict[str, Any] = {"kind": "unknown", "team_id": None, "cdhash": None, "authority": [], "app": None, "why": ""}
        if not app or not Path(app).is_dir():
            sig["why"] = "the installed app is not known or not on disk: its signature could not be read"
            return sig
        sig["app"] = Path(app).name
        try:
            code, out = self._codesign_display(Path(app))
        except Exception as e:  # noqa: BLE001 - an unreadable signature requires 1.4
            sig["why"] = f"codesign -dvvv could not run: {type(e).__name__}: {e}"[:200]
            return sig
        lines = [ln.strip() for ln in str(out).splitlines()]
        field = lambda k: next((ln.split("=", 1)[1] for ln in lines if ln.startswith(k + "=")), None)  # noqa: E731
        sig["authority"] = [ln.split("=", 1)[1] for ln in lines if ln.startswith("Authority=")]
        sig["team_id"], sig["cdhash"] = field("TeamIdentifier"), field("CDHash")
        if code != 0:
            sig["why"] = f"codesign -dvvv exited {code}: the signature could not be read"
        elif not sig["cdhash"]:
            sig["why"] = "codesign -dvvv shows no CDHash"
        elif field("Signature") == "adhoc" and not sig["authority"] and sig["team_id"] == "not set":
            sig.update(kind="adhoc", why="Signature=adhoc, no authority, TeamIdentifier not set")
        elif (field("Signature") is None and sig["team_id"] == self.DEVELOPER_ID_TEAM and len(sig["authority"]) == len(self._DEVELOPER_ID_CHAIN)
              and all(rx.fullmatch(a) for rx, a in zip(self._DEVELOPER_ID_CHAIN, sig["authority"]))):
            sig.update(kind="developer-id", why=f"Authority=Developer ID Application ({self.DEVELOPER_ID_TEAM}) chain to Apple Root CA, "
                                                f"TeamIdentifier={self.DEVELOPER_ID_TEAM}")
        else:
            sig["why"] = (f"neither ad hoc nor the Developer ID ({self.DEVELOPER_ID_TEAM}) chain: Signature={field('Signature')}, "
                          f"TeamIdentifier={sig['team_id']}, Authority={sig['authority']}")[:300]
        return sig

    def _os_store_need(self) -> tuple:
        """The checks this platform's step requires, and why. On macos-dmg it is decided from the installed app's own signature:
        ad hoc requires OS_STORE_DMG_ADHOC_CHECKS; the Developer ID chain, or anything else, or an unreadable signature, requires the
        full list (1.4 included): it fails closed."""
        need = list(self.OS_STORE_CHECKS.get(self.a.platform, ["10.1"]))
        if self.a.platform != "macos-dmg":
            return need, {"basis": f"the {self.a.platform} list"}
        sig = self._dmg_signature()
        if sig["kind"] == "adhoc":
            need = list(self.OS_STORE_DMG_ADHOC_CHECKS)
            basis = "the installed app is ad-hoc signed: 1.4 is proved on the Developer ID-signed DMG, not on this build"
        elif sig["kind"] == "developer-id":
            basis = "the installed app is Developer ID-signed: 1.4 is required"
        else:
            basis = "the installed app's signature is neither ad hoc nor the Developer ID chain, or could not be read: 1.4 is required (fail closed)"
        return need, {"basis": basis, "signature": sig}

    def s_os_store(self):
        """The launcher's own half: the key in the OS store. It drives the real launcher window and the OS store (Keychain Access,
        Seahorse, Credential Manager), so it is done on a scratch user or VM and recorded there; this step judges that record:
        ``--os-store-record FILE`` = {"schema": "redevops.os-store-record/1", "scratch_system": true, "system": "<what it ran on>",
        "platform": "<this platform>", "installer_sha256": "<the sha256 of the installer this journey installed>", "checks": {"1.1":
        {"pass": true, "evidence": ["<file beside the record>", ...]}, ...}}. Every evidence file must exist beside the record; the
        record and each file are hashed into journey.json. It never opens an OS store itself, and never on a person's own account."""
        need, why = self._os_store_need()
        if not self.a.os_store_record:
            where = ("this is marked a scratch system (JOURNEY_OS_STORE_SCRATCH=1): do the OS store checks here and pass the record "
                     "with --os-store-record" if os.environ.get("JOURNEY_OS_STORE_SCRATCH") == "1"
                     else "not run here: the OS credential store is checked only on a scratch user or VM, never a person's own account")
            raise StepFailed(f"{where}; needed for {self.a.platform}: OS store checks {', '.join(need)} (README.md, The credential store)")
        path = Path(self.a.os_store_record).resolve()
        raw = path.read_bytes()
        rec = json.loads(raw)
        if not isinstance(rec, dict):
            raise StepFailed("the OS store record is not a JSON object")
        base = path.parent
        checks = rec.get("checks") if isinstance(rec.get("checks"), dict) else {}
        want_sha = (self.ctx.get("inst").installer_sha256 if self.ctx.get("inst") else "") or ""
        ev: Dict[str, Any] = {"record_sha256": hashlib.sha256(raw).hexdigest(), "system": rec.get("system"), "needed": need,
                              "required_because": why, "checks": {c: checks.get(c) for c in need}, "evidence_sha256": {}}
        # a check the record holds that this step does not require: kept with its own status, never part of the verdict
        extra: Dict[str, Any] = {}
        for c in sorted(k for k in checks if k not in need):
            v = checks.get(c)
            files = v.get("evidence") if isinstance(v, dict) and isinstance(v.get("evidence"), list) else []
            hashed = {}
            for f in files:
                fp = (base / str(f)).resolve()
                hashed[str(f)[:120]] = (platforms.sha256_file(fp) if str(fp).startswith(str(base) + os.sep) and fp.is_file() else None)
            extra[str(c)] = {"status": "recorded, not required", "pass": v.get("pass") if isinstance(v, dict) else None,
                             "evidence_sha256": hashed}
        ev["recorded_not_required"] = extra
        bad = []
        if rec.get("schema") != self.OS_STORE_SCHEMA:
            bad.append(f"its schema is {rec.get('schema')!r}, not {self.OS_STORE_SCHEMA}")
        if rec.get("scratch_system") is not True:
            bad.append("it does not record scratch_system: true (made on a scratch user or VM)")
        if not str(rec.get("system") or "").strip():
            bad.append("it does not say what system it was made on")
        if rec.get("platform") != self.a.platform:
            bad.append(f"it is a record of {rec.get('platform')!r}, not {self.a.platform}")
        if not want_sha or rec.get("installer_sha256") != want_sha:
            bad.append(f"it names installer {str(rec.get('installer_sha256'))[:12]}; this journey installed {want_sha[:12] or 'nothing known'}")
        missing = [c for c in need if not isinstance(checks.get(c), dict)]
        failed = [c for c in need if isinstance(checks.get(c), dict) and checks[c].get("pass") is not True]
        no_ev = []
        for c in need:
            files = checks.get(c, {}).get("evidence") if isinstance(checks.get(c), dict) else None
            if not isinstance(files, list) or not files:
                if c not in missing:
                    no_ev.append(c)
                continue
            for f in files:
                fp = (base / str(f)).resolve()
                if not str(fp).startswith(str(base) + os.sep) or not fp.is_file():
                    no_ev.append(f"{c} ({str(f)[:60]}: not a file beside the record)")
                    continue
                ev["evidence_sha256"][os.path.relpath(fp, base)] = platforms.sha256_file(fp)
        bad += ([f"not recorded: {', '.join(missing)}"] if missing else []) + ([f"failed: {', '.join(failed)}"] if failed else []) + \
               ([f"without evidence: {', '.join(no_ev)}"] if no_ev else [])
        self.doc["os_store_record"] = {k: ev[k] for k in ("record_sha256", "evidence_sha256", "needed", "required_because",
                                                          "recorded_not_required")}
        if bad:
            raise StepFailed("the OS store record: " + "; ".join(bad), ev)
        also = (f" ({', '.join(extra)} recorded, not required)" if extra else "")
        return f"OS store checks {', '.join(need)} passed on {rec.get('system')} for this installer ({want_sha[:12]}){also}", ev

    def s_uninstall(self):
        run = self.ctx.get("run")
        stopped = run.stop() if run and run.alive() else {"stopped_by": "not running"}
        self._close_ui()
        r = platforms.uninstall(self.ctx["inst"], self.out / "install")
        r["stopped"] = stopped
        bad = []
        if r.get("app_left"):
            bad.append("the application is still on disk")
        if r.get("scratch_container_left") is not False and self.a.platform == "macos-store":
            bad.append("the Store copy's scratch container is still there (or was not checked)")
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
        bad = []
        s = self.ctx.get("suite")
        if s is not None and not self.a.keep_suite:
            try:
                ev["suite"] = s.down()
            except Exception as e:  # noqa: BLE001 - the private folder is removed all the same, and the step fails
                ev["suite"] = {"error": f"{type(e).__name__}: {e}"[:300]}
                bad.append(f"the suite project {s.project} could not be removed: {type(e).__name__}")
        elif s is not None:
            ev["suite"] = f"kept running (--keep-suite): suite.sh --project {s.project} reset --yes removes it"
            bad.append(f"the suite project {s.project} was kept running (--keep-suite): this run did not clean up")
        if isinstance(ev.get("suite"), dict) and (ev["suite"].get("containers_left") or ev["suite"].get("volumes_left") or ev["suite"].get("keys_file_removed") is False):
            bad.append(f"left behind: {ev['suite'].get('containers_left')} container(s), {ev['suite'].get('volumes_left')} volume(s)"
                       + ("; the suite's keys file" if ev["suite"].get("keys_file_removed") is False else ""))
        if self._private is not None and not self.a.keep_suite:
            shutil.rmtree(self._private, ignore_errors=True)
            ev["private_folder_removed"] = not self._private.exists()
            if self._private.exists():
                bad.append(f"the private folder {self._private} (the agent's token, the app's scratch home) could not be removed")
        elif self._private is not None:
            ev["private_folder_kept"] = str(self._private)
        if bad:
            raise StepFailed("; ".join(bad), ev)
        return "suite project, model server, the agent's token and the app's scratch home removed", ev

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
                if t.get("scope") == "team":
                    self.run_step(f"{t['id']}-team-only", lambda t=t: self.s_tpl_team_only(t))
                    continue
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
            self.doc["evidence_sha256"] = evidence_hashes(self.out)
            self.write()
        print(json.dumps({**self.doc["summary"], "verdict": self.doc["verdict"], "non_qualifying": self.doc["non_qualifying"]}), flush=True)
        return exit_code(self.doc["verdict"])


def exit_code(verdict: str) -> int:
    """0 only for PASS; 4 for a development run whose steps all passed (REHEARSAL: never a qualifying result, and not gate_retention.py's
    3, "qualified only with listed exceptions"); 1 otherwise."""
    return {"PASS": 0, "REHEARSAL": REHEARSAL_EXIT}.get(verdict, 1)


def evidence_hashes(out: Path) -> Dict[str, str]:
    """The sha256 of every evidence file under <out> but journey.json itself (calls.jsonl, screenshots, logs, tested.json)."""
    hashes: Dict[str, str] = {}
    for p in sorted(out.rglob("*")):
        if p.is_file() and not p.is_symlink() and p.name not in ("journey.json", "journey.json.tmp"):
            hashes[p.relative_to(out).as_posix()] = platforms.sha256_file(p)
    return hashes


def _strings(v: Any) -> List[str]:
    """The string values in a JSON value (never its keys)."""
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [x for y in v.values() for x in _strings(y)]
    if isinstance(v, list):
        return [x for y in v for x in _strings(y)]
    return []


HARNESS_ROOT = HERE.parents[2]


def repo_identity(repo: Path, exclude: Sequence[Path] = (), archive_ok: bool = False) -> Dict[str, Any]:
    """The commit of the checkout that runs, and whether its files differ from it: a tracked file changed, or any untracked file that
    is not ignored (uv.lock aside, as the release build does; ``exclude``: this run's own evidence folder when it is inside the
    checkout). A copy that is not a git checkout is told them only when it is the archive run_linux_lima.sh copies into the Linux VM
    (``archive_ok``, a Linux platform, and JOURNEY_REPO_FROM_ARCHIVE=1): JOURNEY_REPO_COMMIT and JOURNEY_REPO_DIRTY (0 or 1), computed
    on the checkout the archive was made from. Anywhere else a copy whose git cannot be read has no known commit (it cannot qualify)."""
    commit = _git(repo, "rev-parse", "HEAD")
    if re.fullmatch(r"[0-9a-f]{40}", commit):
        import subprocess  # noqa: PLC0415
        top = _git(repo, "rev-parse", "--show-toplevel")
        skip = [":!uv.lock"]
        for e in exclude:
            try:
                skip.append(":(top,exclude)" + Path(e).resolve().relative_to(Path(top).resolve()).as_posix())
            except (ValueError, OSError):
                pass
        try:
            r = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all", "--", ".", *skip],
                               capture_output=True, text=True, timeout=60)
            dirty: Optional[bool] = bool(r.stdout.strip()) if r.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            dirty = None
        return {"repo_commit": commit, "repo_dirty": dirty, "repo_commit_from": "git"}
    if not (archive_ok and os.environ.get("JOURNEY_REPO_FROM_ARCHIVE") == "1"):
        return {"repo_commit": "", "repo_dirty": None, "repo_commit_from": "unknown (not a git checkout, and not the Linux VM's archive)"}
    given, flag = os.environ.get("JOURNEY_REPO_COMMIT", ""), os.environ.get("JOURNEY_REPO_DIRTY", "")
    return {"repo_commit": given if re.fullmatch(r"[0-9a-f]{40}", given) else "", "repo_dirty": {"0": False, "1": True}.get(flag),
            "repo_commit_from": "JOURNEY_REPO_COMMIT (an archive of that commit)"}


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


def checkout_identity(repo: Path, out: Path, archive_ok: bool = False) -> Dict[str, Any]:
    """repo_identity of the repository the journey runs on and of the harness's own checkout (this file's): a harness changed, or from
    another commit than the repository, cannot qualify a run."""
    rid = repo_identity(repo, (out,), archive_ok)
    if HARNESS_ROOT.resolve() == Path(repo).resolve():
        hid = {"harness_commit": rid["repo_commit"], "harness_dirty": rid["repo_dirty"], "harness_checkout": "the repository's own"}
    else:
        h = repo_identity(HARNESS_ROOT, (out,), archive_ok)
        hid = {"harness_commit": h["repo_commit"], "harness_dirty": h["repo_dirty"], "harness_checkout": "another checkout"}
    return {**rid, **hid}


#: the reviewed branches a harness commit other than the product's must be reachable from (the same rule as gate_retention.py and release_manifest.py)
#: fully qualified: a TAG named origin/main would be resolved before the remote branch (and checkouts fetch every tag)
PUBLISHED_REFS = ("refs/remotes/origin/main", "refs/remotes/origin/release/0.6.0")


def published_commit(repo: Path, commit: str) -> bool:
    import subprocess  # noqa: PLC0415
    for ref in PUBLISHED_REFS:
        try:
            if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, ref], capture_output=True, timeout=30).returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            return False
    return False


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


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--platform", choices=platforms.PLATFORMS, required=True)
    ap.add_argument("--installer", type=Path, required=True, help="the DMG, the assembled Store .app, the .deb, the .snap, the .msi or the NSIS setup")
    ap.add_argument("--out", type=Path, required=True, help="a NEW directory for the evidence")
    ap.add_argument("--repo", type=Path, help="the agentic-os checkout whose deploy/apps starts the suite (default: this one)")
    ap.add_argument("--model-server", choices=("auto", "mlx", "llama", "builtin", "url"), default="auto")
    ap.add_argument("--model-path", default="", help="mlx: a model directory already on disk; llama: a .gguf file already on disk; url: a loopback address of a model server already running")
    ap.add_argument("--model-alias", default="qwen2.5-0.5b-instruct", help="the model name the person types in the UI")
    ap.add_argument("--suite-cmd", default="", help="development only: the bootstrap command, if not the one deploy/apps provides ({project}, {state}, "
                    "{profile} are filled in); the run cannot qualify (verdict REHEARSAL at best)")
    ap.add_argument("--suite-manifest", default="", help="development only: use a suite someone else started (its manifest); this run neither starts nor "
                    "removes it, and cannot qualify (verdict REHEARSAL at best)")
    ap.add_argument("--suite-timeout", type=int, default=3600)
    ap.add_argument("--os-store-record", default="", help="the record of the OS store checks made on a scratch user or VM (JSON, redevops.os-store-record/1), judged by os-store")
    ap.add_argument("--suite-build", action="store_true", help="build the suite images from this checkout (suite.sh --build) instead of pulling them")
    ap.add_argument("--keep-suite", action="store_true", help="development only: leave this run's suite project (and the private folder with its keys) "
                    "at the end; the cleanup step then fails")
    ap.add_argument("--browser", default="chromium", choices=("chromium", "webkit", "firefox"))
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--only", default="", help="comma-separated step ids to run (the others are recorded as not run); for debugging, never for a gate")
    return ap


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    a = parser().parse_args(argv)
    a.only = [x for x in a.only.split(",") if x] if a.only else []
    return a


def main(argv: Optional[List[str]] = None) -> int:
    a = parse_args(argv)
    if a.out.exists() and any(a.out.iterdir()):
        print(f"{a.out} is not empty: use a new directory", file=sys.stderr)
        return 2
    return Journey(a).run()


if __name__ == "__main__":
    raise SystemExit(main())
