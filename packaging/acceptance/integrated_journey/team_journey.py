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

Each refusal must carry the server's own separation-of-duties refusal (HTTP 403, error ``refused``, the words "(separation of duties)"
of agentic_os/governed_writes), be attempted only after that credential read the waiting request with its digest (HTTP 200), and leave
the request ``pending`` and its run stage ``waiting_approval``; a refusal for anything else (a bad sign-in, no right to decide, a wrong
digest) fails the step. The positive control: the approver's credential, refused while it was named for nobody, approves the second run
(correction-approve) once it is named for sam again. Every ERPNext read must be a count before and after: an unreadable ERPNext fails
the step, never "unchanged".

tested.json names the bytes that ran: the Projects image of the running container, by its image id (sha256), with its repository digests.

Credentials: the suite's own (keys.env, referenced, never copied); the admin and approver tokens are random, kept in a 0600 env file in a
private folder outside the evidence that cleanup deletes. Evidence never holds a credential, only the credential kinds and the people's
names.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cores  # noqa: E402
import journey  # noqa: E402
import suite as suite_mod  # noqa: E402
from journey import StepFailed  # noqa: E402

TEMPLATE = next(t for t in journey.TEMPLATES if t.get("scope") == "team")
#: how the server words a separation-of-duties refusal (agentic_os/governed_writes/service.py and people.py): HTTP 403, error "refused"
SOD_STATUS, SOD_CODE, SOD_WORDS = 403, "refused", "(separation of duties)"
_HEX64 = re.compile(r"[0-9a-f]{64}")


class NotOffered(StepFailed):
    """The server does not offer the correction for the seeded payment (not a candidate, or its preview does not allow a launch)."""


def server_error(doc: Any) -> Dict[str, str]:
    """The error code and words of a refusal, as the server's HTTPException carries them ({"detail": {"error", "detail"}})."""
    d = doc.get("detail") if isinstance(doc, dict) else None
    if isinstance(d, dict):
        return {"error": str(d.get("error") or ""), "detail": str(d.get("detail") or "")}
    if isinstance(doc, dict):
        return {"error": str(doc.get("error") or ""), "detail": str(d or "")}
    return {"error": "", "detail": ""}
KID = TEMPLATE.get("kernel_id") or TEMPLATE["id"]
PLATFORM = "team-hosted"


def step_table() -> List[Dict[str, Any]]:
    return [
        {"id": "suite-up", "proves": "the public suite starts under this run's compose project, with the Projects image", "needs": []},
        {"id": "team-deployment", "proves": "Projects runs as a team runs it: corrections on, the bank's statement export, ERPNext connected, two people mapped from three credentials", "needs": ["suite-up"]},
        {"id": "team-people", "proves": "three credentials, two distinct verified people; nobody anonymous admitted; the correction offered because another known person can decide", "needs": ["team-deployment"]},
        {"id": "correction-launch", "proves": "robin launches the correction for the seeded payment; an approval waits; ERPNext unchanged", "needs": ["team-people"]},
        {"id": "correction-launcher-refused", "proves": "the person who launched it cannot approve it with the credential he launched with; ERPNext unchanged", "needs": ["correction-launch"]},
        {"id": "correction-same-person-refused", "proves": "nor with his other credential (one person, two credentials); ERPNext unchanged", "needs": ["correction-launch"]},
        {"id": "correction-unmapped-refused", "proves": "a credential named for nobody cannot approve it (fail closed); ERPNext unchanged", "needs": ["correction-launch"]},
        {"id": "correction-refuse", "proves": "the second person refuses that run: it stops and ERPNext is unchanged", "needs": ["correction-launch"]},
        {"id": "correction-approve", "proves": "launched again and approved by the second person: original cancelled, one amendment submitted, read back from ERPNext", "needs": ["correction-refuse"]},
        {"id": "correction-repeat", "proves": "launching it again changes nothing in ERPNext", "needs": ["correction-approve"]},
        {"id": "cleanup", "proves": "this run's suite project and files are removed", "needs": []},
    ]


def compose_pin(repo: Path) -> str:
    """The Projects image deploy/apps/compose.yml pins (<repository>@sha256:<64 hex>), or "" when it pins none by digest."""
    try:
        text = (repo / "deploy" / "apps" / "compose.yml").read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"^  projects:[ \t]*\n((?:(?:    .*|[ \t]*|#.*)\n)*)", text, re.M)
    im = re.search(r"^    image:[ \t]*(\S+)", m.group(1), re.M) if m else None
    ref = im.group(1) if im else ""
    return ref if re.fullmatch(r"[a-z0-9./_-]+@sha256:[0-9a-f]{64}", ref) else ""


def seed_team_bank(suite, client, tenant, day):
    """Only the disposable Compose project's own ERP. Do not retry an ambiguous insert."""
    if (tenant.get("synthetic") is not True or tenant.get("slug") != "summit-roofing"
            or tenant.get("currency") != "USD" or not suite.project.startswith("isuite-ft-")):
        raise StepFailed("bank fixture needs the synthetic Summit team suite")
    cid = subprocess.check_output(["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={suite.project}",
                                   "--filter", "label=com.docker.compose.service=erpnext-frontend"],
                                  env=suite.env, text=True, timeout=15).split()
    if len(cid) != 1:
        raise StepFailed("expected one ERP frontend in the test project")
    mapped = subprocess.check_output(["docker", "port", cid[0], "8080/tcp"], env=suite.env, text=True, timeout=15).strip()
    if not re.fullmatch(r"127[.]0[.]0[.]1:[0-9]+", mapped) or client.base != "http://" + mapped:
        raise StepFailed("ERP address does not match the test project")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)

    def exchange(path, data, key):
        request = urllib.request.Request(client.base + path, data=data,
                                         headers={"Content-Type": "application/json", **client.headers()})
        try:
            with opener.open(request, timeout=30) as reply:
                return json.load(reply)[key]
        except urllib.error.HTTPError as err:
            raise StepFailed(f"fixture {path} returned HTTP {err.code}") from None

    def post(path, body, key):
        return exchange(path, json.dumps(body).encode(), key)

    def accounts_for(filters):
        path = "/api/resource/Account?" + urllib.parse.urlencode({"filters": json.dumps(filters)})
        return exchange(path, None, "data")

    # The seeded Payment Entry is the books side only. Reconciliation also reads
    # Bank Transaction independently of the statement supplied to the approver.
    accounts = accounts_for([
        ["company", "=", tenant["name"]], ["account_type", "=", "Bank"], ["is_group", "=", 0]])
    if not accounts:
        parents = accounts_for([
            ["company", "=", tenant["name"]], ["account_name", "=", "Bank Accounts"], ["is_group", "=", 1]])
        if len(parents) != 1:
            raise StepFailed("the synthetic chart has no unique Bank Accounts group")
        accounts = [post("/api/resource/Account", {"account_name": "Summit Test Checking", "account_type": "Bank",
                         "parent_account": parents[0]["name"], "company": tenant["name"]}, "data")]
    if len(accounts) != 1:
        raise StepFailed(f"expected one Summit bank ledger, found {len(accounts)}")
    bank = post("/api/resource/Bank", {"bank_name": "Summit Test Bank"}, "data")
    account = post("/api/resource/Bank%20Account", {"account_name": "Summit Test", "bank": bank["name"],
                   "is_company_account": 1, "account": accounts[0]["name"], "company": tenant["name"]}, "data")
    row = post("/api/resource/Bank%20Transaction", {"bank_account": account["name"], "date": day, "deposit": 2400,
               "currency": "USD", "reference_number": "SUITE-PAY-3001", "description": "incoming transfer"}, "data")
    submitted = post("/api/method/frappe.client.submit", {"doc": row}, "message")
    if submitted.get("docstatus") != 1 or submitted.get("deposit") != 2400:
        raise StepFailed("test bank deposit was not submitted")


class TeamJourney(journey.Journey):
    def __init__(self, a: argparse.Namespace):  # noqa: D107 - the bookkeeping of journey.Journey, with this gate's steps
        self.a = a
        self.out = a.out.resolve()
        self.repo = (a.repo or HERE.parents[2]).resolve()
        self.steps = {r["id"]: {**r, "status": "not-run"} for r in step_table()}
        self.order = [r["id"] for r in step_table()]
        self.ctx: Dict[str, Any] = {}
        self.t0 = time.time()
        self._private: Optional[Path] = None
        self.doc = {"schema": journey.SCHEMA, "platform": PLATFORM, "variant": "team (Projects image + suite)",
                    "host": f"{os.uname().sysname} {os.uname().machine}", **journey.checkout_identity(self.repo, self.out, archive_ok=False),
                    "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "template": KID, "suite": {}, "notes": [],
                    "qualifying": True, "non_qualifying": []}
        self._judge_checkout()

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

    def unchanged(self, before: Dict[str, Any], after: Dict[str, Any], what: str, ev: Dict[str, Any]) -> Dict[str, Any]:
        """ERPNext read as a count both times and nothing changed; an unreadable ERPNext fails, it is never "unchanged"."""
        bad = journey.Journey._unread(before, after)
        if bad:
            raise StepFailed(f"{what}: ERPNext could not be read, so it is not known that nothing changed: "
                             + "; ".join(f"{k}: {str(b)[:80]} -> {str(a)[:80]}" for k, (b, a) in bad.items()), {**ev, "unread": bad})
        d = self.deltas(before, after)
        if any(v != 0 for v in d.values()):
            raise StepFailed(f"{what}: {d}", {**ev, "deltas": d})
        return d

    # ── steps ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def s_suite_up(self):
        project = suite_mod.new_project("isuite-ft")
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "LANG", "TMPDIR")}
        env = suite_mod.scratch_docker_env(env, self.private)         # no registry login and no credential helper: every image is public
        base = 42000 + secrets.randbelow(500) * 20
        s = suite_mod.Suite(self.repo, self.out, project, base, env=env, build=self.a.suite_build, state=self.private / "suite-state")
        self.ctx["suite"] = s
        self.doc["suite"] = {"project": project, "given_manifest": False, "given_command": False}
        try:
            facts = s.up(timeout=self.a.suite_timeout)
        except suite_mod.SuiteError as e:
            self.doc["suite"].update(e.facts)
            raise StepFailed(str(e), e.facts) from None
        self.doc["suite"].update({k: v for k, v in facts.items() if k != "ports"})
        if facts.get("bootstrap") != suite_mod.PUBLIC_BOOTSTRAP:
            self.non_qualifying(f"the suite was started by {facts.get('bootstrap')!r}, not {suite_mod.PUBLIC_BOOTSTRAP}")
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
        if tenant != "summit-roofing" or bp.get("reference") != "SUITE-PAY-3001" or bp.get("days_ago") != 5:
            raise StepFailed("the suite payment does not match the independent Summit bank fixture")
        team = self.out / "team"
        (team / "statements" / tenant).mkdir(parents=True, exist_ok=True)
        # The bank fixture is independent of the invoice total and of the observed payment.
        # Its unrelated final transaction covers the settlement window through today.
        now = time.time()
        day = time.strftime("%Y-%m-%d", time.gmtime(now - 86400 * 5))
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        seed_team_bank(s, self.ctx["cores"]["erpnext"], raw["tenant"], day)
        (team / "statements" / tenant / "statement.csv").write_text(
            f"date,amount,reference,description\n{day},2400.00,SUITE-PAY-3001,incoming transfer\n"
            f"{today},17.00,INTEREST-OTHER,interest credit\n", encoding="utf-8")
        approver, admin = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        env_file = self.private / "team.env"                          # the admin and approver tokens: 0600, outside the evidence, deleted at cleanup
        old = os.umask(0o077)
        try:
            env_file.write_text(f"TEAM_APPROVER_TOKEN={approver}\nTEAM_ADMIN_TOKEN={admin}\n", encoding="utf-8")
        finally:
            os.umask(old)
        self.ctx["env_file"], self.ctx["keys"], self.ctx["tenant"] = env_file, keys, tenant
        # Projects mounts human workflow and write routes alongside the scoped gateway.
        # An empty registry selects that deployment mode without issuing any agent token.
        (team / "agents.json").write_text(json.dumps({"schema": "aos.agent-gateway.agents/v1", "agents": []}),
                                          encoding="utf-8")
        self.ctx["base_env"] = {
            "AGENT_GATEWAY_AGENTS_FILE": "/run/team-agents.json",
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
        img = self.doc["projects_image"]
        return (f"Projects restarted for tenant {tenant}: writes and corrections on, statement export for {bp['reference']}, "
                f"ERPNext connected, people {people}; image {img['ref']} ({img['id'][:19]})"), {
                    "tenant": tenant, "image": img, "people": people, "variables": sorted(self.ctx["base_env"]) + ["AGENTIC_OS_PEOPLE"]}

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
            "volumes": [f"{team / 'statements'}:/statements:ro", f"{team / 'agents.json'}:/run/team-agents.json:ro"],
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
                        self._bind_image()
                        return
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(3)
        raise StepFailed(f"Projects did not answer /healthz within 300 s after the restart ({log})")

    def _bind_image(self) -> None:
        """The Projects image the running container was made from, by its image id: written to tested.json the first time, and the same
        on every restart (a restart onto other bytes fails)."""
        s = self.ctx["suite"]
        lab = ["--filter", f"label=com.docker.compose.project={s.project}", "--filter", "label=com.docker.compose.service=projects"]
        ids = subprocess.run(["docker", "ps", "-q", *lab], capture_output=True, text=True, env=s.env, timeout=60).stdout.split()
        if len(ids) != 1:
            raise StepFailed(f"expected one running Projects container of project {s.project}, found {len(ids)}")
        fmt = "{{.Image}}\t{{.Config.Image}}"
        r = subprocess.run(["docker", "inspect", "--format", fmt, ids[0]], capture_output=True, text=True, env=s.env, timeout=60)
        image_id, ref = (r.stdout.strip().split("\t") + [""])[:2] if r.returncode == 0 else ("", "")
        hexid = image_id.split(":", 1)[1] if image_id.startswith("sha256:") else ""
        if not _HEX64.fullmatch(hexid):
            raise StepFailed(f"the Projects container's image cannot be named (docker inspect exit {r.returncode})")
        d = subprocess.run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id], capture_output=True, text=True,
                           env=s.env, timeout=60)
        try:
            digests = sorted(json.loads(d.stdout or "null") or []) if d.returncode == 0 else []
        except ValueError:
            digests = []
        pin = compose_pin(self.repo)
        img = {"ref": ref, "id": image_id, "repo_digests": digests, "compose_pin": pin, "is_compose_pin": bool(pin) and pin in digests}
        if not img["is_compose_pin"]:
            self.non_qualifying(f"the Projects image that ran ({ref or image_id[:19]}) is not the one deploy/apps/compose.yml pins by digest "
                                f"({pin or 'no pin found'})")
        known = self.doc.get("projects_image")
        if known and known.get("id") != image_id:
            raise StepFailed(f"Projects restarted on another image ({image_id[:19]}) than the one this run named ({known['id'][:19]})")
        if not known:
            self.doc["projects_image"], self.doc["projects_image_sha256"] = img, hexid
            (self.out / "tested.json").write_text(json.dumps({"artifact": ref, "sha256": hexid, "image_id": image_id, "repo_digests": digests,
                                                              "repo_commit": self.doc.get("repo_commit"), "repo_dirty": self.doc.get("repo_dirty")},
                                                             indent=1) + "\n", encoding="utf-8")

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
        if subject not in {str(x.get("id")) for x in (c["json"] or {}).get("candidates") or [] if isinstance(x, dict)}:
            raise NotOffered(f"the seeded payment {subject} is not offered for correction", {"candidates": [x.get("id") for x in (c["json"] or {}).get("candidates") or [] if isinstance(x, dict)]})
        p = self.call("operator", "POST", f"/api/workflows/templates/{KID}/preview", {"subject_id": subject})
        pj = p["json"] if isinstance(p["json"], dict) else {}
        if p["status"] == 200 and pj.get("can_launch") is False:
            raise NotOffered(f"the preview does not allow a launch ({str(pj.get('blocked') or pj.get('detail') or pj)[:300]})")
        if p["status"] != 200 or pj.get("can_launch") is not True:
            raise StepFailed(f"the preview could not be read ({p['status']}: {str(pj.get('blocked') or pj.get('detail') or pj)[:300]})")
        r = self.call("operator", "POST", "/api/workflows/runs", {"template_id": KID, "subject_id": subject, "digest": pj.get("digest"), "sample": False})
        run = r["json"] if isinstance(r["json"], dict) else {}
        return {"status": r["status"], "run": run, "subject": subject, "separation_of_duties": any(s.get("separation_of_duties") for s in pj.get("stages") or [])}

    def _request(self, run: Dict[str, Any]) -> str:
        """The governed-write request the run waits on (the correction is one stage, with separation of duties)."""
        st = next((x for x in run.get("stages") or [] if x.get("state") == "waiting_approval" and x.get("request_id")), None)
        return str(st["request_id"]) if st else ""

    def _states(self, rid: str) -> Dict[str, Any]:
        """The governed-write request's state (as the approver reads it) and its workflow stage's state (as the operator reads the run)."""
        r = self.call("approver", "GET", f"/api/writes/{rid}")
        req = (r["json"] or {}).get("state") if r["status"] == 200 and isinstance(r["json"], dict) else f"unread ({r['status']})"
        run_id = str((self.ctx.get("run") or {}).get("run_id") or "")
        g = self.call("operator", "GET", f"/api/workflows/runs/{run_id}") if run_id else {"status": 0, "json": None}
        stage = next((x.get("state") for x in ((g["json"] or {}).get("stages") or [] if g["status"] == 200 and isinstance(g["json"], dict) else [])
                      if isinstance(x, dict) and str(x.get("request_id")) == rid), None)
        return {"request": req, "stage": stage if stage is not None else f"unread ({g['status']})"}

    WAITING = {"request": "pending", "stage": "waiting_approval"}

    def _shown(self, who: str, rid: str) -> Dict[str, Any]:
        """``who`` reads the waiting request: HTTP 200 and its 64-hex digest, or the step fails (a refusal of a credential that cannot
        even read the request, or of a wrong digest, says nothing about separation of duties)."""
        shown = self.call(who, "GET", f"/api/writes/{rid}")
        digest = (shown["json"] or {}).get("digest") if isinstance(shown["json"], dict) else None
        if shown["status"] != 200 or not isinstance(digest, str) or not _HEX64.fullmatch(digest):
            raise StepFailed(f"the {who} credential could not read the waiting request with its digest ({shown['status']})",
                             {"credential": who, "shown": shown["status"]})
        return {"status": 200, "digest": digest}

    def _decide(self, who: str, rid: str, approve: bool) -> Dict[str, Any]:
        shown = self._shown(who, rid)
        r = self.call(who, "POST", f"/api/writes/{rid}/decision", {"approved": approve, "digest": shown["digest"], "attested": True})
        err = server_error(r["json"]) if r["status"] >= 400 else {"error": "", "detail": ""}
        return {"status": r["status"], "shown": shown["status"], "error": err["error"], "said": err["detail"][:300],
                "state": (r["json"] or {}).get("state") if isinstance(r["json"], dict) else None}

    def _refused(self, who: str, what: str) -> tuple:
        """``who`` tries to approve the waiting correction: it must be refused FOR SEPARATION OF DUTIES (the server's 403 ``refused``
        with its "(separation of duties)" words; a bad sign-in, a missing right or a wrong digest proves nothing), after a 200 read
        of the request with its digest, the request must wait before and after, and ERPNext must be read unchanged."""
        rid = self.ctx["request"]
        before = self._states(rid)
        ev: Dict[str, Any] = {"credential": who, "request_state": [before]}
        if before != self.WAITING:
            raise StepFailed(f"before {what}'s attempt the request is not waiting ({before})", ev)
        dec = self._decide(who, rid, True)
        time.sleep(journey.SETTLE_S)
        after = self._states(rid)
        ev.update(decision=dec, request_state=[before, after])
        if dec["status"] < 400:
            raise StepFailed(f"{what} approved the correction ({dec['status']}: {dec['state']})", ev)
        if not (dec["status"] == SOD_STATUS and dec["error"] == SOD_CODE and SOD_WORDS in dec["said"]):
            raise StepFailed(f"{what} was refused, but not for separation of duties ({dec['status']} {dec['error']}: {dec['said'][:200]})", ev)
        if after != self.WAITING:
            raise StepFailed(f"after {what}'s attempt the request is not waiting ({after})", ev)
        d = self.unchanged(self.ctx["before"], self.erp(), f"ERPNext changed after {what}'s attempt", ev)
        return f"{what}: refused for separation of duties ({dec['status']}: {dec['said'][:160]}); the request still waits; ERPNext unchanged", {**ev, "deltas": d}

    def s_correction_launch(self):
        before = self.erp()
        errs = {k: v for k, v in before.items() if not isinstance(v, int)}
        if errs:
            raise StepFailed(f"ERPNext cannot be read: {errs}")
        l1 = self._launch()
        rid = self._request(l1["run"])
        time.sleep(journey.SETTLE_S)
        ev = {"launch": {k: v for k, v in l1.items() if k != "run"}, "run_state": l1["run"].get("state"), "request": rid}
        if l1["status"] != 200 or not rid:
            raise StepFailed(f"the launch did not leave an approval waiting ({l1['status']}: {str(l1['run'])[:300]})", ev)
        d = self.unchanged(before, self.erp(), "ERPNext changed before approval", ev)
        ev["deltas"] = d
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
        return detail + "; restarted with both people", {**ev, "people_during": self.people(unmapped_approver=True),
                                                         "approver_reads_after_remap": self._shown("approver", self.ctx["request"])["status"]}

    def s_correction_refuse(self):
        rid = self.ctx["request"]
        dec = self._decide("approver", rid, False)
        time.sleep(journey.SETTLE_S)
        st = self._states(rid)
        ev = {"decision": dec, "request_state": st}
        if dec["status"] != 200:
            raise StepFailed(f"the approver could not refuse ({dec['status']}: {dec['said']})", ev)
        if st["request"] != "rejected":
            raise StepFailed(f"after the refusal the request is {st['request']!r}, not rejected", ev)
        ev["deltas"] = self.unchanged(self.ctx["before"], self.erp(), "a refused correction changed ERPNext", ev)
        return "refused by the approver (the request is rejected); ERPNext unchanged", ev

    def _confirmed_amendment(self):
        """Check the submitted amount and lineage directly, independently of the action receipt."""
        payment = cores.resolve(TEMPLATE["subject"], self.ctx["manifest"])
        fields = ["name", "docstatus", "amended_from", "reference_no", "paid_amount", "received_amount",
                  "paid_from_account_currency", "paid_to_account_currency"]
        rows = self.ctx["cores"]["erpnext"].ok("/api/resource/Payment%20Entry", {
            "filters": json.dumps([["amended_from", "=", payment]]), "fields": json.dumps(fields),
            "limit_page_length": 2}).get("data")
        if not isinstance(rows, list) or len(rows) != 1:
            raise StepFailed("ERPNext does not show exactly one amendment of the seeded payment")
        row = rows[0]
        if not (row.get("name") and row["name"] != payment and row.get("docstatus") == 1
                and row.get("amended_from") == payment and row.get("reference_no") == "SUITE-PAY-3001"
                and row.get("paid_amount") == row.get("received_amount") == 2400
                and row.get("paid_from_account_currency") == row.get("paid_to_account_currency") == "USD"):
            raise StepFailed("ERPNext amendment does not match the bank reference, amount and currency")
        return row["name"]

    def s_correction_approve(self):
        before = self.erp()
        errs = {k: v for k, v in before.items() if not isinstance(v, int)}
        if errs:
            raise StepFailed(f"ERPNext cannot be read: {errs}")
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
        ev = {"decision": dec, "deltas": d, "want": want,
              "positive_control": "the approver credential refused while it was named for nobody approves this separate request once named for sam"}
        if dec["status"] != 200:
            raise StepFailed(f"the approver's approval was refused ({dec['status']}: {dec['said']})", ev)
        wrong = {k: (d.get(k), v) for k, v in want.items() if d.get(k) != v}
        if wrong:
            raise StepFailed("after approval ERPNext shows " + ", ".join(f"{k}: {g} (want {v})" for k, (g, v) in wrong.items()), ev)
        self.ctx["confirmed_amendment"] = self._confirmed_amendment()
        ev["amendment_verified"] = True
        return "approved by the second person; ERPNext: " + ", ".join(f"{k} +{v}" for k, v in d.items()), ev

    def s_correction_repeat(self):
        before = self.erp()
        errs = {k: v for k, v in before.items() if not isinstance(v, int)}
        if errs:
            raise StepFailed(f"ERPNext cannot be read: {errs}")
        try:
            l3 = self._launch()
            out: Dict[str, Any] = {"launch_status": l3["status"], "state": l3["run"].get("state")}
            rid = self._request(l3["run"])
            if rid:
                out["decision"] = self._decide("approver", rid, True)
        except NotOffered as e:                                        # the server no longer offers it (already corrected): wanted, if nothing changed
            out = {"refused": str(e)[:300]}
        time.sleep(journey.SETTLE_S + 15)
        d = self.unchanged(before, self.erp(), "the repeated correction changed ERPNext again", out)
        if self._confirmed_amendment() != self.ctx["confirmed_amendment"]:
            raise StepFailed("the repeated correction replaced the verified ERPNext amendment")
        return "a repeated correction " + ("was not offered" if "refused" in out else "changed nothing") + "; ERPNext unchanged", {**out, "deltas": d}

    def s_cleanup(self):
        out: Dict[str, Any] = {}
        bad = []
        s = self.ctx.get("suite")
        if s is not None and not self.a.keep_suite:
            try:
                out = s.down()
            except Exception as e:  # noqa: BLE001 - the private folder is removed all the same, and the step fails
                out = {"error": f"{type(e).__name__}: {e}"[:300]}
                bad.append(f"the suite project {s.project} could not be removed: {type(e).__name__}")
            if out.get("containers_left") or out.get("volumes_left") or out.get("keys_file_removed") is False:
                bad.append(f"this run's suite project left {out.get('containers_left')} containers and {out.get('volumes_left')} volumes")
        elif s is not None:
            out["suite"] = f"kept running (--keep-suite): suite.sh --project {s.project} reset --yes removes it"
            bad.append(f"the suite project {s.project} was kept running (--keep-suite): this run did not clean up")
        env_file = self.ctx.get("env_file")
        if env_file and Path(env_file).exists():
            Path(env_file).unlink()
        out["team_credentials_removed"] = not (env_file and Path(env_file).exists())
        if self._private is not None and not self.a.keep_suite:
            import shutil  # noqa: PLC0415
            shutil.rmtree(self._private, ignore_errors=True)
            out["private_folder_removed"] = not self._private.exists()
            if self._private.exists():
                bad.append(f"the private folder {self._private} could not be removed")
        if bad:
            raise StepFailed("; ".join(bad), out)
        return "suite project and the team credentials removed", out

    def run(self) -> int:
        self.out.mkdir(parents=True, exist_ok=False)
        try:
            for sid in self.order[:-1]:
                self.run_step(sid, getattr(self, "s_" + sid.replace("-", "_")))
        finally:
            self.run_step("cleanup", self.s_cleanup)
            self.doc["finished"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self.doc["evidence_sha256"] = journey.evidence_hashes(self.out)
            self.write()
        print(json.dumps({**self.doc["summary"], "verdict": self.doc["verdict"], "non_qualifying": self.doc["non_qualifying"]}))
        return journey.exit_code(self.doc["verdict"])


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, required=True, help="a new evidence directory")
    ap.add_argument("--repo", type=Path, default=None, help="the checkout whose deploy/apps is the suite (default: this one)")
    ap.add_argument("--suite-build", action="store_true", help="build the suite images from the checkout (until they are published)")
    ap.add_argument("--suite-timeout", type=int, default=3600)
    ap.add_argument("--projects-image", default="", help="development only: run another Projects image; the run qualifies only if it is "
                                                        "the one deploy/apps/compose.yml pins by digest")
    ap.add_argument("--keep-suite", action="store_true", help="development only: leave the suite project (and the private folder with its keys); cleanup then fails")
    return ap


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    a = parser().parse_args(argv)
    a.only = []
    return a


def main(argv: Optional[List[str]] = None) -> int:
    return TeamJourney(parse_args(argv)).run()


if __name__ == "__main__":
    sys.exit(main())
