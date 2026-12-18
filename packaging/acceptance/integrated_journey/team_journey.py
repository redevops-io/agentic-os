#!/usr/bin/env python3
"""The month-end payment correction on a team deployment: the release gate's half of template 4 that a one-person desktop cannot hold.

Owner decision 2026-12-18: the correction needs a second approver, so it is offered on team deployments only. The desktop gates
check that it is shown that way and cannot be run there (journey.py, ``month-end-payment-correction-team-only``); this script
qualifies it where it runs: the public Projects image with the public suite, two distinct people, real ERPNext.

  python packaging/acceptance/integrated_journey/team_journey.py --out DIR [--suite-build] [--projects-image REF]

Steps (each a row of journey.json, ``redevops.integrated-journey/1``, platform ``team-hosted``):

  suite-up                 the public suite (deploy/apps/suite.sh up workflows) under a compose project of this run only
  team-deployment          the suite's Projects service as a team runs it: governed writes and payment corrections on, the bank's
                           statement export, ERPNext connected, and two PEOPLE (AGENTIC_OS_PEOPLE, the credential-to-person
                           mapping separation of duties compares): robin holds the operator sign-in AND the admin token, sam holds the
                           tenant's approver credential (writes:decide in the tenant's limits); restarted healthy
  team-people              three credentials, two distinct people: each credential is admitted, nobody anonymous is; the correction is
                           offered to robin because another known person (sam) can decide it
  correction-launch        robin launches the correction (operator sign-in) for the seeded mis-keyed payment: an approval waits,
                           ERPNext unchanged
  correction-launcher-refused     robin's approval with the credential that launched it is refused; ERPNext unchanged
  correction-same-person-refused  robin's approval with his OTHER credential (the admin token) is refused: one person, two
                                  credentials; ERPNext unchanged
  correction-unmapped-refused     Projects restarted with sam's credential named for nobody: sam's approval is refused (fail closed);
                                  ERPNext unchanged; restarted with both people again
  correction-refuse        sam refuses that run: it stops, ERPNext unchanged, the payment is free to run again
  correction-approve       launched again by robin, approved (attested) by sam: the original Payment Entry is cancelled and one
                           amendment for the bank's amount is submitted, read back from ERPNext
  correction-repeat        launching it again changes nothing
  cleanup                  this run's suite project and its files are removed

Credentials: the suite's own (keys.env, referenced, never copied); the admin and approver tokens are random, kept in a 0600 env file of
this run that cleanup deletes. Evidence never holds a credential, only the credential kinds and the people's names.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cores  # noqa: E402
import journey  # noqa: E402
import suite as suite_mod  # noqa: E402
from journey import StepFailed  # noqa: E402

TEMPLATE = next(t for t in journey.TEMPLATES if t.get("scope") == "team")
KID = TEMPLATE.get("kernel_id") or TEMPLATE["id"]
PLATFORM = "team-hosted"


def step_table() -> List[Dict[str, Any]]:
    return [
        {"id": "suite-up", "proves": "the public suite starts under this run's compose project, with the Projects image", "workstream": "A", "needs": []},
        {"id": "team-deployment", "proves": "Projects runs as a team runs it: corrections on, the bank's statement export, ERPNext connected, two people mapped from three credentials", "workstream": "F", "needs": ["suite-up"]},
        {"id": "team-people", "proves": "three credentials, two distinct verified people; nobody anonymous admitted; the correction offered because another known person can decide", "workstream": "D", "needs": ["team-deployment"]},
        {"id": "correction-launch", "proves": "robin launches the correction for the seeded payment; an approval waits; ERPNext unchanged", "workstream": "D", "needs": ["team-people"]},
        {"id": "correction-launcher-refused", "proves": "the person who launched it cannot approve it with the credential he launched with; ERPNext unchanged", "workstream": "D", "needs": ["correction-launch"]},
        {"id": "correction-same-person-refused", "proves": "nor with his other credential (one person, two credentials); ERPNext unchanged", "workstream": "D", "needs": ["correction-launch"]},
        {"id": "correction-unmapped-refused", "proves": "a credential named for nobody cannot approve it (fail closed); ERPNext unchanged", "workstream": "D", "needs": ["correction-launch"]},
        {"id": "correction-refuse", "proves": "the second person refuses that run: it stops and ERPNext is unchanged", "workstream": "D", "needs": ["correction-launch"]},
        {"id": "correction-approve", "proves": "launched again and approved by the second person: original cancelled, one amendment submitted, read back from ERPNext", "workstream": "D", "needs": ["correction-refuse"]},
        {"id": "correction-repeat", "proves": "launching it again changes nothing in ERPNext", "workstream": "D", "needs": ["correction-approve"]},
        {"id": "cleanup", "proves": "this run's suite project and files are removed", "workstream": "F", "needs": []},
    ]


class TeamJourney(journey.Journey):
    def __init__(self, a: argparse.Namespace):  # noqa: D107 - the bookkeeping of journey.Journey, with this gate's steps
        self.a = a
        self.out = a.out.resolve()
        self.repo = (a.repo or HERE.parents[2]).resolve()
        self.steps = {r["id"]: {**r, "status": "not-run"} for r in step_table()}
        self.order = [r["id"] for r in step_table()]
        self.ctx: Dict[str, Any] = {}
        self.t0 = time.time()
        self.doc = {"schema": journey.SCHEMA, "platform": PLATFORM, "variant": "team (Projects image + suite)",
                    "host": f"{os.uname().sysname} {os.uname().machine}", "repo_commit": journey._git(self.repo, "rev-parse", "HEAD"),
                    "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "template": KID, "suite": {}, "notes": []}

    # ── HTTP as one of the two people ──────────────────────────────────────────────────────────────────────────────────────────
    def call(self, who: str, method: str, route: str, body: Any = None) -> Dict[str, Any]:
        hdr = {"content-type": "application/json"}
        if who != "anonymous":
            hdr["authorization"] = self.ctx["creds"][who]
        req = urllib.request.Request(self.ctx["projects"] + route, method=method, headers=hdr,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return {"status": r.status, "json": json.loads(r.read() or b"null")}
        except urllib.error.HTTPError as e:
            try:
                doc = json.loads(e.read() or b"null")
            except ValueError:
                doc = None
            return {"status": e.code, "json": doc}

    def erp(self) -> Dict[str, Any]:
        return cores.snapshot([p for e in TEMPLATE["effects"] for p in (e.get("any_of") or [e])], self.ctx["cores"], self.ctx["manifest"])

    def deltas(self, before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
        return {k: (after[k] - before[k]) if isinstance(before.get(k), int) and isinstance(after.get(k), int) else None for k in before}

    # ── steps ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def s_suite_up(self):
        project = f"isuite-ft-{os.getpid()}"
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "LANG", "TMPDIR")}
        base = 42000 + (os.getpid() % 500) * 20
        s = suite_mod.Suite(self.repo, self.out, project, base, env=env, build=self.a.suite_build)
        self.ctx["suite"] = s
        try:
            facts = s.up(timeout=self.a.suite_timeout)
        except suite_mod.SuiteError as e:
            self.doc["suite"] = {"project": project, **e.facts}
            raise StepFailed(str(e), e.facts) from None
        self.doc["suite"] = {"project": project, **{k: v for k, v in facts.items() if k != "ports"}}
        m = s.manifest
        self.ctx["manifest"], self.ctx["cores"] = m, cores.clients(m)
        raw = json.loads(s.manifest_path.read_text(encoding="utf-8"))
        self.ctx["raw_manifest"] = raw
        proj = next((x for x in raw.get("services") or [] if isinstance(x, dict) and x.get("id") == "projects"), None)
        if not proj:
            raise StepFailed("the suite manifest has no projects service: the team deployment is the Projects image of the suite", facts)
        self.ctx["projects"] = str(proj["url"]).rstrip("/")
        return f"{facts['bootstrap']} in {facts['bootstrap_seconds']} s; Projects at {self.ctx['projects']}", facts

    def s_team_deployment(self):
        s, raw, m = self.ctx["suite"], self.ctx["raw_manifest"], self.ctx["manifest"]
        keys = Path(str((raw.get("secrets") or {}).get("path")))
        tenant = str((raw.get("tenant") or {}).get("slug") or "summit-roofing")
        erp = next((x for x in raw.get("services") or [] if isinstance(x, dict) and x.get("id") == "erpnext"), {})
        fields = ((erp.get("connection") or {}).get("fields") or {})
        refs = {k: v.get("ref") for k, v in fields.items() if isinstance(v, dict)}
        bp = m.get("bank_payment") or {}
        if not (bp.get("reference") and bp.get("amount_on_statement")):
            raise StepFailed("the suite's tenant has no mis-keyed payment to correct (bootstrap/tenant.json)")
        team = self.out / "team"
        (team / "statements" / tenant).mkdir(parents=True, exist_ok=True)
        day = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400 * int(bp.get("days_ago") or 0)))
        (team / "statements" / tenant / "statement.csv").write_text(
            f"date,amount,reference,description\n{day},{bp['amount_on_statement']},{bp['reference']},incoming transfer\n", encoding="utf-8")
        approver, admin = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        env_file = team / "team.env"                                   # the admin and approver tokens: 0600, deleted at cleanup
        old = os.umask(0o077)
        try:
            env_file.write_text(f"TEAM_APPROVER_TOKEN={approver}\nTEAM_ADMIN_TOKEN={admin}\n", encoding="utf-8")
        finally:
            os.umask(old)
        self.ctx["env_file"], self.ctx["keys"], self.ctx["tenant"] = env_file, keys, tenant
        self.ctx["base_env"] = {
            "PROJECTS_TENANT": tenant, "AGENTIC_OS_PAYMENT_CORRECTIONS": "1", "AGENTIC_OS_BANK_STATEMENTS_DIR": "/statements",
            "AGENTIC_OS_TENANT_LIMITS": json.dumps({tenant: {"policy_refs": ["app:erpnext", "writes:decide", "egress:financial"]}}),
            "AGENTIC_OS_APPROVER_TOKENS": tenant + "=${TEAM_APPROVER_TOKEN:?}",
            "AGENTIC_OS_CONTROL_TOKEN": "${TEAM_ADMIN_TOKEN:?}",
            "AGENTIC_OS_WRITES_DIR": "/state/writes",
            "ERPNEXT_URL": str(erp.get("internal_url") or "http://erpnext-frontend:8080"),
            "ERPNEXT_API_KEY": "${" + str(refs.get("api_key") or "ERPNEXT_API_KEY") + ":?}",
            "ERPNEXT_API_SECRET": "${" + str(refs.get("api_secret") or "ERPNEXT_API_SECRET") + ":?}"}
        proj = next((x for x in raw.get("services") or [] if isinstance(x, dict) and x.get("id") == "projects"), {})
        basic = cores._keys_line(str(keys), str((proj.get("auth") or {}).get("ref") or "OUTREACH_BASIC_AUTH"))
        if ":" not in basic:
            raise StepFailed("the suite's operator sign-in is not a user:password pair")
        self.ctx["creds"] = {"operator": "Basic " + base64.b64encode(basic.encode()).decode(), "admin": "Bearer " + admin,
                             "approver": "Bearer " + approver}
        people = self.people()
        self._projects_up(people, "team-up")
        return (f"Projects restarted for tenant {tenant}: writes and corrections on, statement export for {bp['reference']}, "
                f"ERPNext connected, people {people}"), {"tenant": tenant, "image": self.a.projects_image or "the suite's pinned image",
                                                          "people": people, "variables": sorted(self.ctx["base_env"]) + ["AGENTIC_OS_PEOPLE"]}

    def people(self, *, unmapped_approver: bool = False) -> Dict[str, List[str]]:
        """AGENTIC_OS_PEOPLE: robin holds the operator sign-in and the admin token (one person, two credentials); sam the approver's."""
        out = {"robin": ["operator", "admin"], "sam": [f"approver:{self.ctx['tenant']}"]}
        if unmapped_approver:
            del out["sam"]                                             # sam's credential still decides, but names nobody
        return out

    def _projects_up(self, people: Dict[str, List[str]], log: str) -> None:
        """(Re)start the suite's Projects service with the team configuration and this mapping of people; its /state volume is kept."""
        s, team = self.ctx["suite"], self.out / "team"
        override = {"services": {"projects": {
            "environment": {**self.ctx["base_env"], "AGENTIC_OS_PEOPLE": json.dumps(people)},
            "volumes": [f"{team / 'statements'}:/statements:ro"],
            **({"image": self.a.projects_image} if self.a.projects_image else {})}}}
        ov = team / "compose.team.yml"
        ov.write_text(json.dumps(override, indent=1) + "\n", encoding="utf-8")   # JSON is YAML; the values are references, never keys
        files = ["-f", str(self.repo / "deploy" / "apps" / "compose.yml")]
        if self.a.suite_build and (self.repo / "deploy" / "apps" / "compose.build.yml").is_file():
            files += ["-f", str(self.repo / "deploy" / "apps" / "compose.build.yml")]   # the files suite.sh started the project with
        cmd = ["docker", "compose", "-p", s.project, "--env-file", str(self.ctx["keys"]), "--env-file", str(self.ctx["env_file"]), *files,
               "-f", str(ov), "--profile", "workflows", "up", "-d", "--no-deps", "projects"]
        r = subprocess.run(cmd, cwd=str(self.repo / "deploy" / "apps"), env=s.env, capture_output=True, text=True, timeout=900)
        (self.out / f"{log}.log").write_text((r.stdout or "") + (r.stderr or ""), encoding="utf-8")
        if r.returncode != 0:
            raise StepFailed(f"the Projects service did not restart with the team configuration (exit {r.returncode}; {log}.log)")
        time.sleep(5)                                                  # the old container may still answer for a moment
        deadline = time.time() + 300
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(self.ctx["projects"] + "/healthz", timeout=5) as h:
                    if h.status == 200:
                        return
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(3)
        raise StepFailed(f"Projects did not answer /healthz within 300 s after the restart ({log})")

    def s_team_people(self):
        seen = {w: self.call(w, "GET", "/api/writes?limit=5") for w in ("operator", "admin", "approver", "anonymous")}
        ev: Dict[str, Any] = {"admitted": {w: r["status"] for w, r in seen.items()}, "people": self.people()}
        bad = [f"{w} answered {r['status']}" for w, r in seen.items() if w != "anonymous" and r["status"] != 200]
        if seen["anonymous"]["status"] < 400:
            bad.append("an anonymous request was admitted")
        if len(set(self.ctx["creds"].values())) != len(self.ctx["creds"]):
            bad.append("two credentials are the same")
        subject = str(cores.resolve(TEMPLATE["subject"], self.ctx["manifest"]))
        t = self.call("operator", "GET", "/api/workflows/templates")
        row = next((x for x in ((t["json"] or {}).get("templates") or [] if isinstance(t["json"], dict) else []) if x.get("id") == KID), {})
        ev["listed"] = {k: row.get(k) for k in ("availability", "ready", "second_approver")}
        if row.get("availability") not in (None, "available"):
            bad.append(f"the team deployment does not offer the correction (availability {row.get('availability')})")
        p = self.call("operator", "POST", f"/api/workflows/templates/{KID}/preview", {"subject_id": subject})
        pj = p["json"] if isinstance(p["json"], dict) else {}
        ev["preview"] = {"status": p["status"], "can_launch": pj.get("can_launch"), "blocked": pj.get("blocked")}
        if not pj.get("can_launch"):
            bad.append(f"the correction is not offered to robin although sam can decide it ({p['status']}: {str(pj.get('blocked') or pj.get('detail'))[:300]})")
        if bad:
            raise StepFailed("; ".join(bad), ev)
        return "operator, admin and approver credentials admitted, anonymous refused; robin (operator, admin) and sam (approver) are two people; the correction is offered", ev

    def _launch(self) -> Dict[str, Any]:
        subject = str(cores.resolve(TEMPLATE["subject"], self.ctx["manifest"]))
        c = self.call("operator", "GET", f"/api/workflows/templates/{KID}/candidates")
        if c["status"] != 200:
            raise StepFailed(f"the operator cannot list the correction's candidates ({c['status']}: {str(c['json'])[:300]})")
        if subject not in {str(x.get("id")) for x in (c["json"] or {}).get("candidates") or []}:
            raise StepFailed(f"the seeded payment {subject} is not offered for correction", {"candidates": [x.get("id") for x in (c["json"] or {}).get("candidates") or []]})
        p = self.call("operator", "POST", f"/api/workflows/templates/{KID}/preview", {"subject_id": subject})
        pj = p["json"] if isinstance(p["json"], dict) else {}
        if p["status"] != 200 or not pj.get("can_launch"):
            raise StepFailed(f"the preview does not allow a launch ({p['status']}: {str(pj.get('blocked') or pj.get('detail') or pj)[:300]})")
        r = self.call("operator", "POST", "/api/workflows/runs", {"template_id": KID, "subject_id": subject, "digest": pj.get("digest"), "sample": False})
        run = r["json"] if isinstance(r["json"], dict) else {}
        return {"status": r["status"], "run": run, "subject": subject, "separation_of_duties": any(s.get("separation_of_duties") for s in pj.get("stages") or [])}

    def _request(self, run: Dict[str, Any]) -> str:
        """The governed-write request the run waits on (the correction is one stage, with separation of duties)."""
        st = next((x for x in run.get("stages") or [] if x.get("state") == "waiting_approval" and x.get("request_id")), None)
        return str(st["request_id"]) if st else ""

    def _state(self, rid: str) -> Any:
        r = self.call("approver", "GET", f"/api/writes/{rid}")
        return (r["json"] or {}).get("state") if isinstance(r["json"], dict) else r["status"]

    def _decide(self, who: str, rid: str, approve: bool) -> Dict[str, Any]:
        shown = self.call(who, "GET", f"/api/writes/{rid}")
        digest = (shown["json"] or {}).get("digest") if isinstance(shown["json"], dict) else None
        r = self.call(who, "POST", f"/api/writes/{rid}/decision", {"approved": approve, "digest": digest or "0" * 64, "attested": True})
        return {"status": r["status"], "shown": shown["status"],
                "said": str((r["json"] or {}).get("detail") if isinstance(r["json"], dict) else r["json"])[:300],
                "state": (r["json"] or {}).get("state") if isinstance(r["json"], dict) else None}

    def _refused(self, who: str, what: str) -> tuple:
        """``who`` tries to approve the waiting correction: it must be refused for separation of duties (not for a bad sign-in: a 401
        would prove nothing), the request must still wait, and ERPNext must be unchanged."""
        rid = self.ctx["request"]
        before = self._state(rid)
        dec = self._decide(who, rid, True)
        time.sleep(journey.SETTLE_S)
        after, d = self._state(rid), self.deltas(self.ctx["before"], self.erp())
        ev = {"credential": who, "decision": dec, "request_state": [before, after], "deltas": d}
        if dec["status"] < 400:
            raise StepFailed(f"{what} approved the correction ({dec['status']}: {dec['state']})", ev)
        if dec["status"] == 401 or dec["shown"] == 401:
            raise StepFailed(f"{what} was not signed in ({dec['status']}): the refusal says nothing about separation of duties", ev)
        if after != before:
            raise StepFailed(f"the request changed from {before} to {after} after {what}'s attempt", ev)
        if any(d.values()):
            raise StepFailed(f"ERPNext changed after {what}'s attempt: {d}", ev)
        return f"{what}: refused ({dec['status']}: {dec['said'][:160]}); the request still waits; ERPNext unchanged", ev

    def s_correction_launch(self):
        before = self.erp()
        errs = {k: v for k, v in before.items() if not isinstance(v, int)}
        if errs:
            raise StepFailed(f"ERPNext cannot be read: {errs}")
        l1 = self._launch()
        rid = self._request(l1["run"])
        time.sleep(journey.SETTLE_S)
        d = self.deltas(before, self.erp())
        ev = {"launch": {k: v for k, v in l1.items() if k != "run"}, "run_state": l1["run"].get("state"), "request": rid, "deltas": d}
        if l1["status"] != 200 or not rid:
            raise StepFailed(f"the launch did not leave an approval waiting ({l1['status']}: {str(l1['run'])[:300]})", ev)
        if any(d.values()):
            raise StepFailed(f"ERPNext changed before approval: {d}", ev)
        self.ctx["before"], self.ctx["request"], self.ctx["run"] = before, rid, l1["run"]
        return f"launched by robin (operator sign-in) for {l1['subject']}; approval {rid} waits (separation of duties: {l1['separation_of_duties']}); ERPNext unchanged", ev

    def s_correction_launcher_refused(self):
        return self._refused("operator", "robin, with the operator sign-in he launched with,")

    def s_correction_same_person_refused(self):
        return self._refused("admin", "robin, with his other credential (the admin token),")

    def s_correction_unmapped_refused(self):
        self._projects_up(self.people(unmapped_approver=True), "team-unmapped")
        try:
            detail, ev = self._refused("approver", "the approver credential named for nobody")
        finally:
            self._projects_up(self.people(), "team-remapped")          # both people again, for the rest of the journey
        return detail + "; restarted with both people", {**ev, "people_during": self.people(unmapped_approver=True)}

    def s_correction_refuse(self):
        dec = self._decide("approver", self.ctx["request"], False)
        time.sleep(journey.SETTLE_S)
        d = self.deltas(self.ctx["before"], self.erp())
        ev = {"decision": dec, "deltas": d}
        if dec["status"] != 200:
            raise StepFailed(f"the approver could not refuse ({dec['status']}: {dec['said']})", ev)
        if any(d.values()):
            raise StepFailed(f"a refused correction changed ERPNext: {d}", ev)
        return "refused by the approver; ERPNext unchanged", ev

    def s_correction_approve(self):
        before = self.erp()
        l2 = self._launch()
        rid = self._request(l2["run"])
        if l2["status"] != 200 or not rid:
            raise StepFailed(f"after the refusal the payment could not be launched again ({l2['status']}: {str(l2['run'])[:300]})")
        dec = self._decide("approver", rid, True)
        want = {e["id"]: e["delta"] for e in TEMPLATE["effects"]}
        deadline, d = time.time() + journey.EFFECT_WAIT_S, {}
        while time.time() < deadline:
            d = self.deltas(before, self.erp())
            if all((d.get(k) or 0) >= v for k, v in want.items()):
                break
            time.sleep(5)
        time.sleep(journey.SETTLE_S)
        after = self.erp()
        d = self.deltas(before, after)
        self.ctx["after_approve"] = after
        ev = {"decision": dec, "deltas": d, "want": want}
        if dec["status"] != 200:
            raise StepFailed(f"the approver's approval was refused ({dec['status']}: {dec['said']})", ev)
        wrong = {k: (d.get(k), v) for k, v in want.items() if d.get(k) != v}
        if wrong:
            raise StepFailed("after approval ERPNext shows " + ", ".join(f"{k}: {g} (want {v})" for k, (g, v) in wrong.items()), ev)
        return "approved by the second person; ERPNext: " + ", ".join(f"{k} +{v}" for k, v in d.items()), ev

    def s_correction_repeat(self):
        before = self.erp()
        try:
            l3 = self._launch()
            out: Dict[str, Any] = {"launch_status": l3["status"], "state": l3["run"].get("state")}
            rid = self._request(l3["run"])
            if rid:
                out["decision"] = self._decide("approver", rid, True)
        except StepFailed as e:                                        # refused as already corrected: wanted, if nothing changed
            out = {"refused": str(e)[:300]}
        time.sleep(journey.SETTLE_S + 15)
        d = self.deltas(before, self.erp())
        ev = {**out, "deltas": d}
        if any(d.values()):
            raise StepFailed(f"the repeated correction changed ERPNext again: {d}", ev)
        return "a repeated correction " + ("was refused" if "refused" in out else "changed nothing") + "; ERPNext unchanged", ev

    def s_cleanup(self):
        out: Dict[str, Any] = {}
        s = self.ctx.get("suite")
        if s is not None and not self.a.keep_suite:
            out = s.down()
        env_file = self.ctx.get("env_file")
        if env_file and Path(env_file).exists():
            Path(env_file).unlink()
        out["team_credentials_removed"] = not (env_file and Path(env_file).exists())
        if s is not None and not self.a.keep_suite and (out.get("containers_left") or out.get("volumes_left")):
            raise StepFailed(f"this run's suite project left {out.get('containers_left')} containers and {out.get('volumes_left')} volumes", out)
        return "suite project and the team credentials removed" if not self.a.keep_suite else "kept the suite (--keep-suite)", out

    def run(self) -> int:
        self.out.mkdir(parents=True, exist_ok=False)
        try:
            for sid in self.order[:-1]:
                self.run_step(sid, getattr(self, "s_" + sid.replace("-", "_")))
        finally:
            self.run_step("cleanup", self.s_cleanup)
        print(json.dumps(self.doc["summary"]))
        return 0 if self.doc["verdict"] == "PASS" else 1


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, required=True, help="a new evidence directory")
    ap.add_argument("--repo", type=Path, default=None, help="the checkout whose deploy/apps is the suite (default: this one)")
    ap.add_argument("--suite-build", action="store_true", help="build the suite images from the checkout (until they are published)")
    ap.add_argument("--suite-timeout", type=int, default=3600)
    ap.add_argument("--projects-image", default="", help="the Projects image to run (default: the one the suite's compose pins)")
    ap.add_argument("--keep-suite", action="store_true")
    a = ap.parse_args(argv)
    a.only = []
    return TeamJourney(a).run()


if __name__ == "__main__":
    sys.exit(main())
