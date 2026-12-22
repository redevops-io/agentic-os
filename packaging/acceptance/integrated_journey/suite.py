"""Start, find and stop the community suite (deploy/apps, profile ``workflows``) with the PUBLIC bootstrap, for the integrated journey.

What the journey needs from the bootstrap (the contract; the bootstrap's own pull request is where it is met):

  * a command in ``deploy/apps`` that, for one compose project name, generates the secrets, starts the ``workflows`` profile, waits until
    every core is healthy, creates the API credentials and seeds ONE synthetic tenant across the cores. The journey looks for, in order:
    ``--suite-cmd`` (given), ``deploy/apps/bootstrap.py``, ``deploy/apps/bootstrap.sh`` (``bootstrap.ps1`` on Windows), a ``bootstrap``
    target in ``deploy/apps/Makefile``. It passes ``--profile workflows --project <name> --state-dir <dir>`` and the same as environment
    variables (``SUITE_PROFILE``, ``COMPOSE_PROJECT_NAME``, ``SUITE_STATE_DIR``) plus ``SUITE_PORT_BASE``, a free range of loopback ports
    it may use, so the run never collides with another stack on the machine;
  * a manifest, ``<state-dir>/connection-manifest.json`` (or a path printed as ``{"manifest": "<path>"}`` on the last line of stdout), with,
    per core, ``base_url`` (loopback) and ``credentials`` (values or ``*_file`` paths), and ``seed`` (the synthetic tenant's ids the
    templates act on: see templates.json for the keys each template reads);
  * ``down`` with the same arguments, removing that project's containers and volumes and nothing else. Without it the journey runs
    ``docker compose -p <name> down -v`` for its own project.

Nothing here reads a credential's value except to pass it to the application it belongs to (cores.py); nothing is printed.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cores import REQUIRED_CORES

PROFILE = "workflows"
#: words that mark a private image (the public suite starts none; the bootstrap's own CI check is the authority, this is a second look)
PRIVATE_MARKERS = ("enterprise", "/staged-", "private")
#: the only bootstrap a qualifying run uses (deploy/apps/README.md); anything else (a given command, a given manifest) is a development run
PUBLIC_BOOTSTRAP = "deploy/apps/suite.sh up"
_REQUIRED_VAR = re.compile(r"\$\{([A-Z_][A-Z0-9_]*):\?")


def new_project(prefix: str) -> str:
    """A compose project name of this run only: the prefix and 8 random hex digits (never a name another run or stack may hold)."""
    return f"{prefix}-{secrets.token_hex(4)}"


def private_dir(prefix: str = "isuite-private-") -> Path:
    """A 0700 folder OUTSIDE the evidence for what must never be evidence: the suite's keys, the agent's token, the team tokens."""
    return Path(tempfile.mkdtemp(prefix=prefix))


def project_resources(project: str, env: Dict[str, str]) -> Dict[str, List[str]]:
    """Containers, volumes and networks labelled with this compose project. Raises SuiteError when Docker cannot be asked: a project
    whose resources cannot be listed is never taken to be empty."""
    lab = f"label=com.docker.compose.project={project}"
    out: Dict[str, List[str]] = {}
    for kind, argv in (("containers", ["docker", "ps", "-aq", "--filter", lab]), ("volumes", ["docker", "volume", "ls", "-q", "--filter", lab]),
                       ("networks", ["docker", "network", "ls", "-q", "--filter", lab])):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SuiteError(f"docker could not list the {kind} of project {project} ({type(e).__name__})") from None
        if r.returncode != 0:
            raise SuiteError(f"docker could not list the {kind} of project {project} (exit {r.returncode})")
        out[kind] = r.stdout.split()
    return out


def local_engine(host: str) -> str:
    """The socket path of a local Docker engine endpoint; SuiteError for anything else. The suite (dozens of containers and their
    pulls) only ever goes to an engine on this machine, through its unix socket (a named pipe on Windows), never to a remote one
    (ssh://, tcp://)."""
    import stat  # noqa: PLC0415
    if os.name == "nt" and host.startswith("npipe://"):
        return host
    if not host.startswith("unix://"):
        raise SuiteError(f"the Docker engine is {host.split('://', 1)[0] or host!r}://..., not a local unix:// socket: refusing to start the suite there")
    path = host[len("unix://"):]
    try:
        ok = stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        ok = False
    if not ok:
        raise SuiteError(f"the Docker engine's socket {path} is not a socket on this machine")
    return path


def scratch_docker_env(env: Dict[str, str], where: Path) -> Dict[str, str]:
    """The environment for docker and compose with a scratch DOCKER_CONFIG: no credential helper and no saved registry login (every image
    of the suite is public), the engine the person's own configuration points at named by DOCKER_HOST, and the CLI plugins (compose)
    linked from where the person's docker finds them. Raises SuiteError when docker compose does not work with it."""
    out = {k: v for k, v in env.items() if k != "DOCKER_CONTEXT"}   # a context lives in the person's config, which this one is not
    host = env.get("DOCKER_HOST", "")
    if not host:
        try:
            r = subprocess.run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], capture_output=True, text=True,
                               env=env, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SuiteError(f"docker context inspect could not run ({type(e).__name__}): the engine to use is not known") from None
        if r.returncode != 0 or not r.stdout.strip():
            raise SuiteError(f"docker context inspect named no engine (exit {r.returncode}): refusing to guess one")
        host = r.stdout.strip()
    local_engine(host)
    plugins: List[str] = []
    r = subprocess.run(["docker", "info", "--format", "{{range .ClientInfo.Plugins}}{{.Path}}\n{{end}}"], capture_output=True, text=True, env=env, timeout=60)
    if r.returncode == 0:
        plugins = [x.strip() for x in r.stdout.splitlines() if x.strip()]
    cfg = where / "docker-config"
    (cfg / "cli-plugins").mkdir(parents=True, exist_ok=True)
    os.chmod(cfg, 0o700)
    (cfg / "config.json").write_text(json.dumps({"auths": {}}) + "\n", encoding="utf-8")
    for pth in plugins:
        src = Path(pth)
        dst = cfg / "cli-plugins" / src.name
        if src.is_file() and not dst.exists():
            dst.symlink_to(src)
    out["DOCKER_CONFIG"] = str(cfg)
    out["DOCKER_HOST"] = host
    r = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True, env=out, timeout=60)
    if r.returncode != 0:
        raise SuiteError("docker compose does not run with a scratch DOCKER_CONFIG (no registry login, no credential helper): "
                         + (r.stderr.strip()[-200:] or f"exit {r.returncode}"))
    return out


class SuiteError(RuntimeError):
    def __init__(self, message: str, facts: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.facts = facts or {}


def compose_file(repo: Path) -> Path:
    return repo / "deploy" / "apps" / "compose.yml"


def bootstrap_command(repo: Path, explicit: str, project: str, state: Path, build: bool = False) -> Optional[Tuple[List[str], str]]:
    """(argv, how it was found) or None."""
    d = repo / "deploy" / "apps"
    args = ["--profile", PROFILE, "--project", project, "--state-dir", str(state)]
    if explicit:
        return (["/bin/sh", "-c", explicit.format(project=project, state=state, profile=PROFILE)] if os.name != "nt"
                else ["cmd", "/c", explicit.format(project=project, state=state, profile=PROFILE)]), "given with --suite-cmd"
    if (d / "suite.sh").is_file() and os.name != "nt":            # the public community suite's one command (deploy/apps/README.md)
        return ["bash", str(d / "suite.sh"), "--project", project, *(["--build"] if build else []), "up", PROFILE], "deploy/apps/suite.sh up"
    if (d / "bootstrap.py").is_file():
        return [shutil.which("python3") or "python3", str(d / "bootstrap.py"), "up", *args], "deploy/apps/bootstrap.py"
    if os.name == "nt" and (d / "bootstrap.ps1").is_file():
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(d / "bootstrap.ps1"), *args], "deploy/apps/bootstrap.ps1"
    if (d / "bootstrap.sh").is_file():
        return ["bash", str(d / "bootstrap.sh"), *args], "deploy/apps/bootstrap.sh"
    mk = d / "Makefile"
    if mk.is_file() and re.search(r"^bootstrap:", mk.read_text(encoding="utf-8"), re.M):
        return ["make", "-C", str(d), "bootstrap", f"PROFILE={PROFILE}", f"COMPOSE_PROJECT_NAME={project}", f"STATE_DIR={state}"], "deploy/apps/Makefile bootstrap"
    return None


def compose_facts(repo: Path, env: Dict[str, str]) -> Dict[str, Any]:
    """Which profiles compose.yml declares and which images the workflows profile would start (docker compose config). The settings the
    bootstrap generates (``${KEY:?}``) do not exist yet: they are given placeholder values for this look only, so that the images are
    always read. Raises SuiteError when they cannot be read: the private-image check is never silently skipped."""
    f = compose_file(repo)
    out: Dict[str, Any] = {"compose_file": str(f), "exists": f.is_file()}
    if not f.is_file():
        return out
    text = f.read_text(encoding="utf-8")
    placeholders = sorted({n for n in _REQUIRED_VAR.findall(text) if not env.get(n)})
    look = {**env, **{n: ("1" if n.endswith("_PORT") else "placeholder-for-config") for n in placeholders}}
    out["placeholders_for_config"] = len(placeholders)
    r = subprocess.run(["docker", "compose", "-f", str(f), "config", "--profiles"], capture_output=True, text=True, env=look, timeout=120)
    if r.returncode != 0:
        raise SuiteError("docker compose cannot read deploy/apps/compose.yml: " + (r.stderr.strip()[-300:] or f"exit {r.returncode}"), out)
    out["profiles"] = sorted(set(r.stdout.split()))
    if PROFILE in out["profiles"]:
        r2 = subprocess.run(["docker", "compose", "-f", str(f), "--profile", PROFILE, "config", "--format", "json"], capture_output=True, text=True, env=look, timeout=120)
        if r2.returncode != 0:
            raise SuiteError(f"docker compose cannot list the images of the {PROFILE} profile: " + (r2.stderr.strip()[-300:] or f"exit {r2.returncode}"), out)
        services = (json.loads(r2.stdout).get("services") or {})
        out["services"] = sorted(services)
        out["images"] = sorted({str(s.get("image", "")) for s in services.values() if s.get("image")})
        out["built_locally"] = sorted(k for k, s in services.items() if s.get("build") and not s.get("image"))
        out["private_images"] = [i for i in out["images"] if any(m in i.lower() for m in PRIVATE_MARKERS)]
    return out


def find_manifest(state: Path, stdout: str) -> Optional[Path]:
    for line in reversed([l for l in stdout.splitlines() if l.strip()][-5:]):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("manifest") and Path(d["manifest"]).is_file():
            return Path(d["manifest"])
    for name in ("connection-manifest.json",):
        p = state / name
        if p.is_file():
            return p
    return None


#: what each provider's setup fields are called in A's manifest, and what the read-back clients (cores.py) call them
_FIELD_NAMES = {"twenty": {"api_key": "api_key"}, "erpnext": {"api_key": "api_key", "api_secret": "api_secret"},
                "chatwoot": {"api_token": "api_access_token"}, "lago": {"api_key": "api_key"},
                "listmonk": {"api_user": "username", "api_token": "token"}}


def _invoice_total(account: Dict[str, Any], payment_ref: Any) -> Optional[float]:
    """The amount of the invoice a payment pays: what the bank received (the books keyed in another amount)."""
    for inv in account.get("invoices") or []:
        if (inv.get("payment") or {}).get("reference") == payment_ref:
            return sum(float(l.get("qty", 0)) * float(l.get("rate", 0)) for l in inv.get("lines") or [])
    return None


def from_suite_manifest(doc: Dict[str, Any], tenant_file: Optional[Path]) -> Dict[str, Any]:
    """``aos.suite-manifest/v1`` (deploy/apps/MANIFEST.md) as this harness reads a suite: per core the address and the credentials,
    where a secret stays a reference into the suite's keys file (read when a request is made, never copied), plus the seed ids the
    templates name. The lead, the overdue invoice, the urgent conversation and the mis-keyed payment are found in the tenant file."""
    keys = str((doc.get("secrets") or {}).get("path") or "")
    if (doc.get("secrets") or {}).get("store", "file") != "file":
        raise SuiteError(f"the suite manifest keeps its secrets in a '{doc['secrets'].get('store')}' store this harness does not read")
    apps: Dict[str, Any] = {}
    tenants: Dict[str, Any] = {}
    for svc in doc.get("services") or []:
        conn = svc.get("connection") if isinstance(svc, dict) else None
        if isinstance(svc, dict) and isinstance(svc.get("tenant"), dict):
            tenants[str(svc.get("id"))] = svc["tenant"]
        if not isinstance(conn, dict) or conn.get("provider") not in _FIELD_NAMES:
            continue
        prov, fields = conn["provider"], conn.get("fields") or {}
        creds: Dict[str, Any] = {"_keys_file": keys}
        cfg: Dict[str, Any] = {"base_url": str(fields.get("base_url") or svc.get("url") or ""), "status": svc.get("status"), "credentials": creds}
        for k, v in fields.items():
            if k == "base_url":
                continue
            if k == "account_id":
                cfg["account_id"] = v
                continue
            creds[k] = v                                             # the manifest's own name (what the app's connect form asks)
            if k in _FIELD_NAMES[prov]:
                creds[_FIELD_NAMES[prov][k]] = v                     # and the read-back client's name
        apps[prov] = cfg
    t = json.loads(tenant_file.read_text(encoding="utf-8")) if tenant_file and tenant_file.is_file() else {}
    accts = {a.get("key"): a for a in t.get("accounts") or [] if isinstance(a, dict)}
    lead = next((a for a in accts.values() if a.get("lead_only")), {})
    overdue = next((a for a in accts.values() for i in a.get("invoices") or [] if i.get("days_ago", 0) > i.get("terms_days", 0)), {})
    overdue_inv = next((i for i in overdue.get("invoices") or [] if i.get("days_ago", 0) > i.get("terms_days", 0)), {})
    urgent = next(((a, c) for a in accts.values() for c in a.get("conversations") or [] if c.get("priority") == "urgent"), ({}, {}))
    payer = next(((a, i["payment"]) for a in accts.values() for i in a.get("invoices") or [] if isinstance(i.get("payment"), dict)), ({}, {}))
    tw, erp, cw = tenants.get("twenty") or {}, tenants.get("erpnext") or {}, tenants.get("chatwoot") or {}
    seed = {
        "twenty": {"lead_person_id": (tw.get("person_ids") or {}).get(lead.get("key")), "lead_email": (lead.get("contact") or {}).get("email"),
                   "escalation_company_id": (tw.get("company_ids") or {}).get(urgent[0].get("key"))},
        "erpnext": {"company": erp.get("company"), "overdue_invoice": (erp.get("sales_invoice_ids") or {}).get(overdue_inv.get("ref")),
                    "overdue_customer_email": (overdue.get("contact") or {}).get("email"),
                    "escalation_customer": (erp.get("customers") or {}).get(urgent[0].get("key")),
                    "correction_payment_entry": (erp.get("payment_entry_ids") or {}).get(payer[1].get("reference"))},
        "chatwoot": {"urgent_conversation_id": (cw.get("conversation_ids") or {}).get(urgent[1].get("ref"))},
    }
    if erp.get("replacement_supplier"):
        seed["erpnext"]["replacement_supplier"] = erp["replacement_supplier"]
    out = {"schema": "converted from " + str(doc.get("schema")), "apps": apps, "seed": seed, "keys_file": keys,
           "tenant": doc.get("tenant"), "bank_payment": {"reference": payer[1].get("reference"), "amount_in_books": payer[1].get("amount"),
                                                         "days_ago": payer[1].get("days_ago"),
                                                         "amount_on_statement": _invoice_total(payer[0], payer[1].get("reference"))}}
    if "lago" in tenants and "erpnext" in tenants:
        out["billing_sample"] = ({"lago": tenants["lago"], "erpnext": tenants["erpnext"]}, t)
    return out


def manifest_problems(m: Dict[str, Any]) -> List[str]:
    out = []
    apps = m.get("apps") or {}
    for core in REQUIRED_CORES:
        a = apps.get(core)
        if not isinstance(a, dict):
            out.append(f"no {core} in apps")
            continue
        if not str(a.get("base_url", "")).startswith(("http://127.0.0.1:", "http://localhost:")):
            out.append(f"{core}.base_url is not a loopback address")
        if not isinstance(a.get("credentials"), dict) or not a["credentials"]:
            out.append(f"{core} has no credentials")
    if not isinstance(m.get("seed"), dict) or not m["seed"]:
        out.append("no seed (the synthetic tenant's ids)")
    return out


class Suite:
    def __init__(self, repo: Path, out: Path, project: str, port_base: int, explicit_cmd: str = "", env: Optional[Dict[str, str]] = None,
                 build: bool = False, state: Optional[Path] = None):
        if not re.fullmatch(r"isuite-[a-z0-9-]{1,40}", project):
            raise SuiteError("the compose project must be a unique isuite-* name (never another stack's)")
        self.repo, self.out, self.project, self.port_base, self.explicit = repo, out, project, port_base, explicit_cmd
        # the suite's state holds its keys (keys.env): never inside the evidence folder
        self.state = state if state is not None else private_dir("isuite-state-") / "suite-state"
        if str(self.state.resolve()).startswith(str(out.resolve()) + os.sep):
            raise SuiteError("the suite's state folder (its keys) must not be inside the evidence folder")
        self.env = dict(env or {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "LANG")})
        self.env.update({"COMPOSE_PROJECT_NAME": project, "SUITE_PROFILE": PROFILE, "SUITE_STATE_DIR": str(self.state), "SUITE_PORT_BASE": str(port_base)})
        self.build = build
        self.manifest_path: Optional[Path] = None
        self.manifest: Dict[str, Any] = {}
        self.how = ""
        self.started = False

    def up(self, timeout: int = 3600) -> Dict[str, Any]:
        found = project_resources(self.project, self.env)
        if any(found.values()):
            raise SuiteError(f"compose project {self.project} already has " + ", ".join(f"{len(v)} {k}" for k, v in found.items() if v)
                             + ": they are not this run's, so this run neither uses nor removes them", {"existing": {k: len(v) for k, v in found.items()}})
        cmd = bootstrap_command(self.repo, self.explicit, self.project, self.state, self.build)
        facts = compose_facts(self.repo, self.env)
        facts["bootstrap"] = cmd[1] if cmd else None
        facts["given_command"] = bool(self.explicit)
        facts["images_built_here"] = bool(self.build)
        problems = []
        if not facts.get("exists"):
            problems.append("deploy/apps/compose.yml does not exist")
        elif PROFILE not in facts.get("profiles", []):
            problems.append(f"deploy/apps/compose.yml has no '{PROFILE}' profile (profiles: {', '.join(facts.get('profiles') or []) or 'none'})")
        if facts.get("private_images"):
            problems.append(f"the {PROFILE} profile starts private images: {facts['private_images']}")
        if cmd is None:
            problems.append("no public bootstrap command (deploy/apps/bootstrap.py|.sh|.ps1 or a Makefile 'bootstrap' target)")
        if problems:
            raise SuiteError("; ".join(problems), facts)
        self.state.mkdir(parents=True, exist_ok=True)
        if cmd[1] == "deploy/apps/suite.sh up":
            # every published port of this project gets one of this run's own loopback ports (another stack may use the defaults);
            # suite.sh takes a setting named in .env.example from the environment on first up
            ex = self.repo / "deploy" / "apps" / ".env.example"
            names = re.findall(r"^([A-Z][A-Z0-9_]*_PORT)=", ex.read_text(encoding="utf-8"), re.M) if ex.is_file() else []
            for i, n in enumerate(sorted(set(names))):
                self.env[n] = str(self.port_base + i)
            facts["ports"] = {n: self.env[n] for n in sorted(set(names))}
        t0 = time.time()
        log = self.out / "suite-bootstrap.log"
        with log.open("w", encoding="utf-8") as lf:
            self.started = True
            r = subprocess.run(cmd[0], cwd=str(self.repo), env=self.env, stdout=subprocess.PIPE, stderr=lf, text=True, timeout=timeout)
            lf.write("\n--- stdout ---\n" + r.stdout)
        facts["bootstrap_seconds"] = round(time.time() - t0, 1)
        facts["bootstrap_exit"] = r.returncode
        if r.returncode != 0:
            raise SuiteError(f"the bootstrap ({cmd[1]}) exited {r.returncode} after {facts['bootstrap_seconds']} s (log: {log})", facts)
        mp = find_manifest(self.state, r.stdout)
        if mp is None:
            raise SuiteError(f"the bootstrap ({cmd[1]}) wrote no suite manifest ({self.state / 'connection-manifest.json'} or a {{\"manifest\": path}} line)", facts)
        self.manifest_path = mp
        self.manifest = json.loads(mp.read_text(encoding="utf-8"))
        if self.manifest.get("schema") == "aos.suite-manifest/v1":
            facts["manifest_schema"] = "aos.suite-manifest/v1"
            facts["core_status"] = {str(x.get("id")): x.get("status") for x in self.manifest.get("services") or [] if isinstance(x, dict) and x.get("kind") == "core"}
            self.manifest = from_suite_manifest(self.manifest, self.repo / "deploy" / "apps" / "bootstrap" / "tenant.json")
            missing = [f"seed.{c}.{k}" for c, d in self.manifest["seed"].items() for k, v in d.items() if v in (None, "")]
            if missing:
                facts["seed_missing"] = missing
        bad = manifest_problems(self.manifest)
        if bad:
            raise SuiteError("the suite manifest is incomplete: " + "; ".join(bad), facts)
        facts["manifest_sha256"] = hashlib.sha256(mp.read_bytes()).hexdigest()
        facts["cores"] = sorted((self.manifest.get("apps") or {}).keys())
        return facts

    def down(self) -> Dict[str, Any]:
        """Remove THIS project only. Returns what was done."""
        if not self.started:
            return {"done": "nothing was started"}
        cmd = bootstrap_command(self.repo, "", self.project, self.state)
        out: Dict[str, Any] = {}
        if cmd and cmd[1] in ("deploy/apps/bootstrap.py",):
            argv = [cmd[0][0], cmd[0][1], "down", *cmd[0][3:]]
            r = subprocess.run(argv, cwd=str(self.repo), env=self.env, capture_output=True, text=True, timeout=900)
            out["bootstrap_down_exit"] = r.returncode
        if cmd and cmd[1] == "deploy/apps/suite.sh up":
            r = subprocess.run(["bash", str(self.repo / "deploy" / "apps" / "suite.sh"), "--project", self.project, "reset", "--yes"],
                               cwd=str(self.repo), env=self.env, capture_output=True, text=True, timeout=900)
            out["suite_reset_exit"] = r.returncode
        r = subprocess.run(["docker", "compose", "-p", self.project, "down", "-v", "--remove-orphans"], cwd=str(self.out),
                           env=self.env, capture_output=True, text=True, timeout=900)
        out["compose_down_exit"] = r.returncode
        lab = f"label=com.docker.compose.project={self.project}"     # whatever is still labelled with THIS project, and nothing else
        ids = subprocess.run(["docker", "ps", "-aq", "--filter", lab], capture_output=True, text=True, env=self.env).stdout.split()
        if ids:
            subprocess.run(["docker", "rm", "-f", "-v", *ids], capture_output=True, text=True, env=self.env, timeout=300)
        for kind in ("volume", "network"):
            names = subprocess.run(["docker", kind, "ls", "-q", "--filter", lab], capture_output=True, text=True, env=self.env).stdout.split()
            if names:
                subprocess.run(["docker", kind, "rm", *names], capture_output=True, text=True, env=self.env, timeout=300)
        left = subprocess.run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={self.project}", "-q"], capture_output=True, text=True, env=self.env)
        out["containers_left"] = len(left.stdout.split())
        vols = subprocess.run(["docker", "volume", "ls", "--filter", f"label=com.docker.compose.project={self.project}", "-q"], capture_output=True, text=True, env=self.env)
        out["volumes_left"] = len(vols.stdout.split())
        keys = self.state / "keys.env"                                # the suite's secrets never stay in the evidence folder
        if keys.exists():
            keys.unlink()
        out["keys_file_removed"] = not keys.exists()
        return out


def docker_available(env: Dict[str, str]) -> str:
    try:
        r = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}} {{.OSType}}/{{.Architecture}}"], capture_output=True, text=True, env=env, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SuiteError(f"docker is not available: {type(e).__name__}") from None
    if r.returncode != 0:
        raise SuiteError("docker is not running: " + (r.stderr.strip()[-200:]))
    return r.stdout.strip() + f" on {platform.system()}"
