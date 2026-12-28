#!/usr/bin/env python3
"""Rehearses the publish job of .github/workflows/oci-redevops-ts.yml (stage, sign, verify, smoke test, promote) against a throwaway
registry on loopback. Nothing is published anywhere else, and no container of the bundle is created or removed.

The job's steps are read from the workflow file and run in its order, `run:` blocks as written with `bash -e` as GitHub runs them,
stopping at the first failure. What differs:

* ghcr.io/redevops-io is rewritten to the loopback registry; every service image is a few-byte stub pushed there;
* the Projects image build is not run: a stub two-platform index is pushed under the tags the build step names;
* `git` answers the "Build inputs" step with fixed values; `docker compose publish` gets the hidden --insecure-registry flag;
* `cosign` signs and verifies with a THROWAWAY key pair and no transparency log. The shim accepts a verify command only if it names
  --certificate-identity and --certificate-oidc-issuer, and replaces exactly those two with --key;
* the privacy gate gets a synthetic denylist;
* stub images cannot run, so a STAND-IN for bundle-bootstrap.sh loads the staged artifact the smoke step names (real Compose, by digest)
  and lists its images. The docker shim passes only `buildx` and `compose publish|config|version` to Docker: `compose down` is checked by
  loading the same files and is then NOT run, and every other command is refused, so a stack on this machine cannot be touched.
Failures are injected only through the shims and the stand-in.

NOT covered: keyless signing (GitHub OIDC token, Fulcio certificate, Rekor entry), the identity match in `cosign verify`,
actions/attest-build-provenance, GHCR's own behaviour and credentials, the image build and its privacy gate, and what the smoke test
checks: bundle-bootstrap.sh starting the products.

The steps run with an empty HOME and Docker configuration and an allow-listed environment, so no credential reaches them.

    python3 -I scripts/release/bundle_sign_rehearsal.py

Needs docker with buildx, the Compose and crane versions the workflow pins, cosign 3.x and PyYAML.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/oci-redevops-ts.yml"
COMPOSE = "deploy/combined/compose.bundle.yml"
SCRIPTS = ("scripts/release/privacy_scan.py", "scripts/release/bundle_tags.py")
REGISTRY_IMAGE = "registry:2@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
PUBLIC_PREFIX = "ghcr.io/redevops-io"
IDENTITY = "https://github.com/redevops-io/agentic-os/.github/workflows/oci-redevops-ts.yml@refs/heads/main"
ISSUER = "https://token.actions.githubusercontent.com"
PROJECTS, BUNDLE = "rehearsal/redevops-projects", "rehearsal/redevops-ts"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
SHORT = COMMIT[:12]
MANIFEST, INDEX = "application/vnd.oci.image.manifest.v1+json", "application/vnd.oci.image.index.v1+json"

GUARD = "Check the confirmation and the tag"
OVERWRITE = "Refuse to overwrite an existing Projects bundle tag or bundle artifact tag"
BUILD = "Build and push the Projects image (linux/amd64, linux/arm64; SBOM and max provenance attached by BuildKit)"
SIGN_IMAGE = "Sign the Projects image by digest (index and every per-architecture manifest)"
VERIFY_IMAGE = "Verify the Projects image's signature (exact workflow identity and issuer; a failure fails the run)"
RENDER = "Render the image-digests override exactly as the publish will write it"
PRIVACY = "Privacy gate - no personal or secret data in the compose application about to be published"
PUBLISH = "Publish the bundle (docker compose publish --app)"
RESOLVE = "Resolve the published bundle artifact's digest"
SIGN = "Sign the bundle artifact by digest"
VERIFY = "Verify the bundle artifact's signature (exact workflow identity and issuer; a failure fails the run)"
PROMOTE = "Refuse to overwrite, then promote the verified digests to the version tags"
SMOKE = "Smoke test the staged bundle by digest (bundle-bootstrap.sh), before any version tag exists"
POST = "Verify the version tags resolve to the signed digests, and the signatures again"
RECORD = "Release record"
STEPS = (GUARD, OVERWRITE, BUILD, SIGN_IMAGE, VERIFY_IMAGE, RENDER, PRIVACY, PUBLISH, RESOLVE, SIGN, VERIFY, SMOKE, PROMOTE, POST,
         RECORD)

#: steps of the job that are not run here, by the start of their name, and actions that are not run here
NOT_REHEARSED = ("Install the Compose CLI plugin", "Install crane", "Privacy gate 2 of 3", "Privacy gate 3 of 3",
                 "Vulnerability scan report", "Post-condition")
SKIPPED_ACTIONS = ("actions/checkout@", "docker/setup-qemu-action@", "docker/setup-buildx-action@", "docker/login-action@",
                   "sigstore/cosign-installer@", "actions/attest-build-provenance@", "actions/upload-artifact@")

SHIMS = {
    "git": '''import sys
args = sys.argv[1:]
if args == ["rev-parse", "HEAD"]:
    print({commit!r})
elif args[:3] == ["log", "-1", "--format=%ct"]:
    print("0")
else:
    sys.exit("rehearsal: unexpected git command")
''',
    "docker": '''import os, subprocess, sys
args = sys.argv[1:]
if args[:1] == ["buildx"]:
    os.execv({docker!r}, [{docker!r}] + args)
if args[:1] != ["compose"]:
    sys.exit("rehearsal: refusing to run against the local Docker daemon: docker " + " ".join(args[:2]))
at, takes_value = 1, ("-f", "--project-directory", "--env-file", "--profile")
while at < len(args) and args[at].startswith("-"):
    at += 2 if args[at] in takes_value else 1
command = args[at] if at < len(args) else ""
remote = [a for a in args[:at] if a.startswith("oci://")]
if remote:                                                       # the loopback registry speaks plain HTTP
    args[1:1] = ["--insecure-registry", remote[0][len("oci://"):].split("/")[0]]
    at += 2
if command == "publish":
    args.insert(at + 1, "--insecure-registry")
elif command == "down":
    loads = subprocess.call([{docker!r}] + args[:at] + ["config", "--quiet"])
    with open({downs!r}, "a") as log:
        log.write(" ".join(sys.argv[1:]) + "\\n")
    sys.exit(loads)                                              # nothing was started, and nothing is removed
elif command not in ("config", "version"):
    sys.exit("rehearsal: refusing to run against the local Docker daemon: compose " + command)
os.execv({docker!r}, [{docker!r}] + args)
''',
    "cosign": '''import json, os, sys
args = sys.argv[1:]
with open({log!r}, "a") as log:
    log.write(json.dumps(args) + "\\n")
keys = {keys!r}
command, rest = args[0], args[1:]
if any(a.startswith(("--key", "--insecure", "--certificate-identity-regexp", "--certificate-oidc-issuer-regexp")) for a in rest):
    sys.exit("rehearsal: the workflow's cosign command carries a flag it must not: " + " ".join(rest))
fail = os.environ.get("REHEARSAL_COSIGN_FAIL")
if command == "sign":
    if fail and any(fail in a for a in rest):
        sys.exit("rehearsal: injected signing failure")
    new = ["sign", "--key", keys + "/cosign.key", "--signing-config", keys + "/signing-config.json", "--allow-http-registry"] + rest
elif command == "verify":
    for flag in ("--certificate-identity", "--certificate-oidc-issuer"):
        if rest.count(flag) != 1:
            sys.exit("rehearsal: the workflow's verify command does not name " + flag + " exactly once")
        at = rest.index(flag)
        del rest[at:at + 2]
    wrong = os.environ.get("REHEARSAL_WRONG_KEY_FOR")
    key = keys + ("/wrong/cosign.pub" if wrong and any(wrong in a for a in rest) else "/cosign.pub")
    new = ["verify", "--key", key, "--insecure-ignore-tlog", "--allow-http-registry"] + rest
else:
    sys.exit("rehearsal: unexpected cosign command " + command)
os.execv({cosign!r}, [{cosign!r}] + new)
''',
    "crane": '''import os, sys
from pathlib import Path
args = sys.argv[1:]
fail = os.environ.get("REHEARSAL_CRANE_FAIL")
if fail and args[:1] == ["tag"]:
    target, counter = fail.split("|")
    left = int(Path(counter).read_text())
    if left and args[1].split("@")[0] + ":" + args[2] == target:
        Path(counter).write_text(str(left - 1))
        sys.exit("rehearsal: injected failure of the tag write")
os.execv({crane!r}, [{crane!r}] + args)
''',
}


#: what runs in place of deploy/combined/bundle-bootstrap.sh: stub images cannot start
STAND_IN = '''#!/bin/sh
set -eu
cd "$(dirname "$0")"
[ -n "${BUNDLE_COMPOSE:-}" ] || { echo "rehearsal: the smoke step does not name the compose command to use"; exit 1; }
# as the real script does before its first compose call: every empty credential gets a value
sed 's/^\\([A-Z_]*\\)=$/\\1=rehearsal-placeholder/' .env.bundle > .env.bundle.new && mv .env.bundle.new .env.bundle
{ echo "$BUNDLE_COMPOSE"; $BUNDLE_COMPOSE config --images; } > "$REHEARSAL_SMOKE_RECORD"
if [ -n "${REHEARSAL_SMOKE_FAIL:-}" ]; then
  echo "FAIL  products did not all become ready (rehearsal: injected smoke failure)" >&2
  exit 1
fi
'''


class Failed(Exception):
    pass


def check(ok: bool, what: str, detail: str = "") -> None:
    if not ok:
        raise Failed(f"{what}\n{detail}".rstrip())
    print(f"PASS  {what}", flush=True)


# -- the loopback registry, spoken to directly (stubs, tampering, looking) ---------------------------------------------------------------
class Registry:
    def __init__(self, address: str):
        if not re.fullmatch(r"127\.0\.0\.1:\d+", address):
            raise Failed(f"refusing a registry that is not on loopback: {address}")
        self.address = address
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method: str, url: str, data: bytes | None = None, headers: dict | None = None):
        if url.startswith("/"):
            url = f"http://{self.address}{url}"
        if not url.startswith(f"http://{self.address}/"):
            raise Failed(f"refusing a request off the loopback registry: {url}")
        return self.opener.open(urllib.request.Request(url, data=data, method=method, headers=headers or {}), timeout=30)

    def blob(self, repo: str, data: bytes) -> dict:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        location = self.request("POST", f"/v2/{repo}/blobs/uploads/").headers["Location"]
        location += ("&" if "?" in location else "?") + "digest=" + digest
        self.request("PUT", location, data, {"Content-Type": "application/octet-stream"})
        return {"digest": digest, "size": len(data)}

    def get_manifest(self, repo: str, reference: str) -> tuple[bytes, str]:
        response = self.request("GET", f"/v2/{repo}/manifests/{reference}", headers={"Accept": f"{MANIFEST}, {INDEX}"})
        return response.read(), response.headers["Content-Type"]

    def digest(self, repo: str, reference: str) -> str | None:
        try:
            raw, _ = self.get_manifest(repo, reference)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise
        return "sha256:" + hashlib.sha256(raw).hexdigest()

    def put_manifest(self, repo: str, reference: str, raw: bytes, media_type: str) -> str:
        self.request("PUT", f"/v2/{repo}/manifests/{reference}", raw, {"Content-Type": media_type})
        return "sha256:" + hashlib.sha256(raw).hexdigest()

    def stub_image(self, repo: str, tag: str, architecture: str = "amd64") -> tuple[str, int]:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            body = f"{repo}:{tag}:{architecture}".encode()
            info = tarfile.TarInfo("stub")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        layer = buffer.getvalue()
        config = json.dumps({"architecture": architecture, "os": "linux", "config": {},
                             "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()]}}).encode()
        raw = json.dumps({"schemaVersion": 2, "mediaType": MANIFEST,
                          "config": {"mediaType": "application/vnd.oci.image.config.v1+json", **self.blob(repo, config)},
                          "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar", **self.blob(repo, layer)}]}).encode()
        return self.put_manifest(repo, tag, raw, MANIFEST), len(raw)

    def stub_index(self, repo: str, tag: str) -> str:
        """A two-platform index under `tag`, as the Projects build pushes one."""
        children = []
        for architecture in ("amd64", "arm64"):
            digest, size = self.stub_image(repo, f"{tag}-{architecture}", architecture)
            children.append({"mediaType": MANIFEST, "digest": digest, "size": size, "platform": {"os": "linux", "architecture": architecture}})
        raw = json.dumps({"schemaVersion": 2, "mediaType": INDEX, "manifests": children}).encode()
        return self.put_manifest(repo, tag, raw, INDEX)


# -- the workflow's own job ---------------------------------------------------------------------------------------------------------------
class Workflow:
    def __init__(self, path: Path):
        self.text = path.read_text(encoding="utf-8")
        job = yaml.safe_load(self.text)["jobs"]["publish"]        # `qualify` (read-only, checks the commit before approval) is not rehearsed
        self.job_env = job.get("env") or {}
        self.job_steps = job["steps"]
        names = [s.get("name") for s in self.job_steps]
        for name in STEPS:
            if names.count(name) != 1:
                raise Failed(f"the workflow does not have exactly one step named {name!r}")
        if [n for n in names if n in STEPS] != list(STEPS):
            raise Failed("the workflow's steps are not in the expected order")
        self.steps = {s["name"]: s for s in self.job_steps if s.get("name") in STEPS}
        for step in self.job_steps:
            tolerated = str(step.get("name", "")).startswith("Vulnerability scan report")
            if "if" in step or "shell" in step or (step.get("continue-on-error") and not tolerated):
                raise Failed(f"step {step.get('name') or step.get('uses')!r} is conditional, may fail silently or changes the shell")

    def pinned(self, project: str) -> str:
        (version,) = set(re.findall(project + r"/releases/download/v([0-9.]+)/", self.text))
        return version


class Job:
    """One dispatch: its own workspace, outputs and faults. run() goes on from where the last call stopped."""

    def __init__(self, harness: "Harness", version: str, attempt: int = 1):
        self.harness, self.version = harness, version
        harness.jobs += 1
        self.run_id = str(1000 + harness.jobs)
        self.attempt = str(attempt)
        self.directory = harness.work / "jobs" / self.run_id
        self.workspace, self.temp = self.directory / "workspace", self.directory / "runner-temp"
        for directory in (self.workspace / "deploy/combined", self.workspace / "scripts/release", self.temp):
            directory.mkdir(parents=True)
        (self.workspace / COMPOSE).write_text(harness.compose, encoding="utf-8")
        shutil.copyfile(ROOT / "deploy/combined/.env.bundle.example", self.workspace / "deploy/combined/.env.bundle.example")
        bootstrap = self.workspace / "deploy/combined/bundle-bootstrap.sh"
        bootstrap.write_text(STAND_IN, encoding="utf-8")
        bootstrap.chmod(0o755)
        self.smoke_record = self.directory / "smoke-record"
        for script in SCRIPTS:
            shutil.copyfile(ROOT / script, self.workspace / script)
        self.outputs: dict[str, dict[str, str]] = {}
        self.denylist = f"Synthetic Person {secrets.token_hex(8)}"
        self.faults: dict[str, str] = {}
        self.summary = self.directory / "step-summary.md"
        self.done = 0                                           # steps of the job already passed
        self.failed_at: str | None = None
        self.said = ""

    def render(self, value, env: dict) -> str:
        inputs = {"bundle_tag": self.version, "confirm": f"PUBLISH {self.version}"}

        def expression(match: re.Match) -> str:
            name = match.group(1).strip()
            parts = name.split(".")
            if parts[0] == "inputs":
                return inputs[parts[1]]
            if parts[0] == "env":
                return env[parts[1]]
            if parts[0] == "steps" and parts[2] == "outputs":
                return self.outputs[parts[1]][parts[3]]
            if name == "needs.qualify.outputs.sha":
                return COMMIT
            if name == "runner.temp":
                return str(self.temp)
            if name == "secrets.PRIVACY_DENYLIST":
                return "b64:" + base64.b64encode(self.denylist.encode()).decode() if self.denylist else ""
            if name == "vars.PRIVACY_PUBLIC_EMAILS":
                return ""
            raise Failed(f"the rehearsal does not know the expression {name!r}")
        rendered = re.sub(r"\$\{\{(.*?)\}\}", expression, str(value))
        rendered = rendered.replace(PUBLIC_PREFIX, f"{self.harness.registry.address}/rehearsal")
        leftover = [line for line in rendered.splitlines() if "ghcr.io" in line and not line.lstrip().startswith("#")]
        if leftover:
            raise Failed(f"a public registry reference survived the rewrite: {leftover}")
        return rendered

    def environment(self, step: dict) -> dict:
        env = dict(self.harness.env)
        env.update({"GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ID": self.run_id, "GITHUB_RUN_ATTEMPT": self.attempt,
                    "GITHUB_ACTIONS": "true", "RUNNER_TEMP": str(self.temp), "REHEARSAL_SMOKE_RECORD": str(self.smoke_record)})
        for key, value in self.harness.workflow.job_env.items():
            env[key] = self.render(value, env)
        # the images compose.bundle.yml would otherwise take from the public registry
        env["EDGE_SENTINEL_IMAGE"] = f"{self.harness.registry.address}/rehearsal/edge-sentinel"
        env["QA_IMAGE"] = f"{self.harness.registry.address}/rehearsal/redevops-qa"
        for key, value in (step.get("env") or {}).items():
            env[key] = self.render(value, env)
        return env

    def shell(self, step: dict, extra: dict | None = None) -> subprocess.CompletedProcess:
        env = self.environment(step)
        output = self.directory / "github-output"
        output.write_text("")
        env.update({"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(self.summary)})
        env.update(self.faults)
        env.update(extra or {})
        script = self.directory / "step.sh"
        script.write_text(self.render(step["run"], env))
        cwd = self.workspace / step.get("working-directory", ".")
        done = subprocess.run(["bash", "-e", str(script)], cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
        if done.returncode == 0 and step.get("id"):
            self.outputs[step["id"]] = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
        return done

    def one(self, name: str, extra: dict | None = None) -> subprocess.CompletedProcess:
        """A single named step, outside the sequence."""
        return self.shell(self.harness.workflow.steps[name], extra)

    def build(self, step: dict) -> None:
        if "type=image,push=true" not in step["with"]["outputs"]:
            return                                              # the local build the image privacy gate reads
        env = self.environment(step)
        digests = set()
        for tag in self.render(step["with"]["tags"], env).split():
            repo, name = tag.split("/", 1)[1].rsplit(":", 1)
            digests.add(self.harness.registry.stub_index(repo, name))
        (digest,) = digests
        self.outputs[step["id"]] = {"digest": digest}

    def run(self, until: str | None = None) -> bool:
        """The job's steps in order, as GitHub runs them: the first failure ends it. `until`: stop before that step."""
        steps = self.harness.workflow.job_steps
        self.failed_at, self.said = None, ""
        while self.done < len(steps):
            step = steps[self.done]
            name, uses = str(step.get("name", "")), str(step.get("uses", ""))
            if until and name == until:
                return True
            if uses.startswith("docker/build-push-action@"):
                self.build(step)
            elif uses:
                if not uses.startswith(SKIPPED_ACTIONS):
                    raise Failed(f"the rehearsal does not know the action {uses}")
            elif not name.startswith(NOT_REHEARSED):
                done = self.shell(step)
                if done.returncode:
                    self.failed_at, self.said = name, done.stdout + done.stderr
                    return False
            self.done += 1
        return True

    # -- what the registry holds for this job ----------------------------------------------------------------------------------------
    def staging(self) -> str:
        return self.outputs["vars"]["staging"]

    def version_tags(self) -> list[tuple[str, str]]:
        return [(PROJECTS, f"bundle-{self.version}-{SHORT}"), (PROJECTS, f"bundle-{self.version}"), (BUNDLE, self.version)]

    def held(self) -> list[str | None]:
        return [self.harness.registry.digest(repo, tag) for repo, tag in self.version_tags()]

    def signed(self) -> list[str]:
        image, bundle = self.outputs["build"]["digest"], self.outputs["bundle"]["digest"]
        return [image, image, bundle]


class Harness:
    def __init__(self, workflow: Workflow, work: Path, env: dict, registry: Registry, compose: str, keys: Path, log: Path):
        self.workflow, self.work, self.env, self.registry, self.compose = workflow, work, env, registry, compose
        self.keys, self.log, self.jobs = keys, log, 0
        self.downs = work / "compose-down.log"

    def job(self, version: str, attempt: int = 1) -> Job:
        return Job(self, version, attempt)

    def succeeds(self, what: str, job: Job, until: str | None = None) -> None:
        check(job.run(until), what, f"failed at {job.failed_at!r}\n{job.said}")

    def stops(self, what: str, job: Job, at: str, because) -> None:
        """A negative control: the job must fail, at that step, for the stated reason (a pattern, or a function of the finished job that
        gives one: what the privacy gate prints for a file depends on the bytes the job wrote)."""
        passed = job.run()
        because = because(job) if callable(because) else because
        reason = next((line.strip() for line in job.said.splitlines() if re.search(because, line)), "")
        check(not passed and job.failed_at == at and bool(reason), f"{what} (stopped at {at!r}: {reason[:170]})",
              f"expected a failure at {at!r} matching {because!r}; failed at {job.failed_at!r}\n{job.said}")

    def refuses(self, what: str, done: subprocess.CompletedProcess, because: str) -> None:
        said = done.stdout + done.stderr
        reason = next((line.strip() for line in said.splitlines() if re.search(because, line)), "")
        check(done.returncode != 0 and bool(reason), f"{what} (exit {done.returncode}: {reason[:170]})",
              f"expected a failure matching {because!r}; exit {done.returncode}\n{said}")

    def tags(self, repo: str) -> set[str]:
        try:
            return set(json.load(self.registry.request("GET", f"/v2/{repo}/tags/list")).get("tags") or [])
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return set()
            raise

    def injected_tag_failure(self, job: Job, target: str, times: int) -> None:
        counter = job.directory / "crane-failures"
        counter.write_text(str(times))
        job.faults["REHEARSAL_CRANE_FAIL"] = f"{self.registry.address}/{target}|{counter}"

    def foreign(self, repo: str, tag: str) -> str:
        return self.registry.stub_image(repo, tag, "someone-else")[0]


# -- the run ------------------------------------------------------------------------------------------------------------------------------
def scenarios(h: Harness) -> None:
    registry = h.registry

    # guards
    job = h.job("0.0.1")
    check(job.one(GUARD).returncode == 0, "guard: a confirmed tag on main is accepted")
    h.refuses("guard: a wrong confirmation is refused", job.one(GUARD, {"CONFIRM": "PUBLISH 9.9.9"}), "confirmation does not match")
    h.refuses("guard: a dispatch from another branch is refused", job.one(GUARD, {"GITHUB_REF": "refs/heads/other"}), "main only")

    # the whole job
    h.succeeds("happy path: signed and verified, up to the smoke test", job, until=SMOKE)
    check(job.held() == [None, None, None] and not job.smoke_record.exists(), "happy path: no version tag when the smoke test starts")
    h.succeeds("happy path: the smoke test passes, right before promotion", job, until=PROMOTE)
    check(job.held() == [None, None, None], "happy path: no version tag before promotion")
    by_digest = f"{registry.address}/{BUNDLE}@{job.outputs['bundle']['digest']}"
    used, *listed = job.smoke_record.read_text().splitlines()
    check(used == f"docker compose -f oci://{by_digest} --project-directory . --env-file .env.bundle",
          "the smoke test's compose command names the staged bundle by the verified digest", used)
    check(f"{registry.address}/{PROJECTS}@{job.outputs['build']['digest']}" in listed,
          "what it loaded pins the Projects image digest that was signed", "\n".join(listed))
    check(h.downs.read_text().splitlines()[-1] == f"compose -f oci://{by_digest} --project-directory . --env-file .env.bundle down -v",
          "its teardown names the same digest (and was not run here)", h.downs.read_text())
    staged = (registry.digest(PROJECTS, job.staging()), registry.digest(BUNDLE, job.staging()))
    h.succeeds("happy path: promotion, the check after it and the release record", job)
    check(job.held() == job.signed(), "promotion kept the digests: every version tag holds the digest that was signed")
    check(staged == (job.outputs["build"]["digest"], job.outputs["bundle"]["digest"]), "the staged digests are the signed ones")
    digest, image = job.outputs["bundle"]["digest"], job.outputs["build"]["digest"]
    raw, media_type = registry.get_manifest(BUNDLE, job.version)
    layers = {l["annotations"]["com.docker.compose.file"]: l["digest"] for l in json.loads(raw)["layers"]}
    override = registry.request("GET", f"/v2/{BUNDLE}/blobs/{layers['image-digests.yaml']}").read().decode()
    images = re.findall(r"image:\s*(\S+)", override)
    check(bool(images) and all(i.startswith(registry.address + "/") and "@sha256:" in i for i in images),
          "every image in the artifact is pinned by digest, and all are loopback stubs", override)
    check(f"{registry.address}/{PROJECTS}@{image}" in images, "the artifact pins the Projects image digest that was signed and promoted")
    commands = [json.loads(line) for line in h.log.read_text().splitlines()]
    refs = {f"{registry.address}/{PROJECTS}@{image}", f"{registry.address}/{BUNDLE}@{digest}"}
    check({c[-1] for c in commands if c[0] == "sign"} == refs, "the workflow signed both by digest, never by tag", str(commands))
    verifies = [c for c in commands if c[0] == "verify"]
    check(all(c[1] in refs and c[2:] == ["--certificate-identity", IDENTITY, "--certificate-oidc-issuer", ISSUER] for c in verifies)
          and len(verifies) == 4, "every verify command names a signed digest, the exact identity and the issuer (before and after promotion)",
          str(verifies))
    record = job.summary.read_text()
    check(f"{registry.address}/{BUNDLE}@{digest}" in record and job.staging() in record,
          "the release record names the signed digest and the staging tags")

    # the version tag moved after promotion: the check that follows the promotion notices
    other = h.foreign(BUNDLE, "somebody-elses")
    foreign_raw, foreign_type = registry.get_manifest(BUNDLE, "somebody-elses")
    registry.put_manifest(BUNDLE, job.version, foreign_raw, foreign_type)
    h.refuses("negative: a version tag that does not hold the signed digest fails the check after promotion", job.one(POST),
              "not to the signed")
    registry.put_manifest(BUNDLE, job.version, raw, media_type)

    # the same version again
    before = (h.tags(PROJECTS), h.tags(BUNDLE), job.held())
    h.stops("negative: dispatching a published version again is refused before anything is pushed", h.job(job.version, attempt=2),
            OVERWRITE, "already exists; tags are never moved")
    check(before == (h.tags(PROJECTS), h.tags(BUNDLE), job.held()), "the refused dispatch changed nothing")

    # signing fails
    job = h.job("0.0.2")
    job.faults["REHEARSAL_COSIGN_FAIL"] = f"{BUNDLE}@"
    h.stops("negative: signing the bundle fails", job, SIGN, "injected signing failure")
    check(job.held() == [None, None, None], "failed bundle signature: no version tag exists")
    check(job.staging() in h.tags(BUNDLE) and job.staging() in h.tags(PROJECTS), "what was staged is left, under the staging tags")
    job.faults.clear()
    h.refuses("negative: the staged, unsigned artifact does not verify", job.one(VERIFY), "no signatures found")

    job = h.job("0.0.3")
    job.faults["REHEARSAL_COSIGN_FAIL"] = f"{PROJECTS}@"
    h.stops("negative: signing the Projects image fails", job, SIGN_IMAGE, "injected signing failure")
    check(job.held() == [None, None, None] and job.staging() not in h.tags(BUNDLE), "failed image signature: no version tag, no artifact")

    # verification fails
    job = h.job("0.0.4")
    job.faults["REHEARSAL_WRONG_KEY_FOR"] = f"{BUNDLE}@"
    h.stops("negative: the bundle's signature does not verify (another key)", job, VERIFY, "accepted signatures do not match")
    check(job.held() == [None, None, None], "failed bundle verification: no version tag exists")
    retry = h.job("0.0.4", attempt=2)
    h.succeeds("retry: the same version publishes after a failure before promotion; leftover staging tags do not block it", retry)
    check(retry.held() == retry.signed() and retry.staging() != job.staging(), "retry: version tags on the retry's own signed digests")

    job = h.job("0.0.5")
    job.faults["REHEARSAL_WRONG_KEY_FOR"] = f"{PROJECTS}@"
    h.stops("negative: the image's signature does not verify (another key)", job, VERIFY_IMAGE, "accepted signatures do not match")
    check(job.held() == [None, None, None] and job.staging() not in h.tags(BUNDLE), "failed image verification: no version tag, no artifact")

    # the smoke test fails on a bundle that is signed and verified
    job = h.job("0.0.12")
    job.faults["REHEARSAL_SMOKE_FAIL"] = "1"
    h.stops("negative: the smoke test of the staged bundle fails", job, SMOKE, "injected smoke failure")
    check(job.held() == [None, None, None], "failed smoke test: no version tag exists")
    check(job.staging() in h.tags(BUNDLE) and job.staging() in h.tags(PROJECTS) and not job.summary.exists(),
          "failed smoke test: only the staging tags exist, and no release record")
    retry = h.job("0.0.12", attempt=2)
    h.succeeds("retry: the same version is dispatched again after a failed smoke test", retry)
    check(retry.held() == retry.signed(), "retry after a failed smoke test: version tags on the retry's own signed digests")

    # the privacy gate
    def gate_label(path: Path) -> str:
        """How the privacy gate prints this file with the denylist loaded: sha256:<16 hex> of its bytes."""
        if not path.is_file():
            return "(the file the gate scanned is gone: " + re.escape(path.name) + ")"
        return re.escape("sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()[:16])

    def refused_by_the_gate(job: Job, what: str, because) -> None:
        h.stops(f"negative: privacy gate, {what}", job, PRIVACY, because)
        check(job.held() == [None, None, None] and job.staging() not in h.tags(BUNDLE), f"privacy gate, {what}: no artifact was published")

    def plant(job: Job, comment: str) -> None:
        (job.workspace / COMPOSE).write_text(h.compose + comment, encoding="utf-8")          # this job's own copy, rewritten whole

    job = h.job("0.0.6")
    job.denylist = f"Rehearsal Person {secrets.token_hex(6)}"
    plant(job, f"# maintainer: {job.denylist}\n")
    # with the denylist loaded the gate prints a file by a label of its bytes, never its name (privacy_scan.asset_labels): the label of
    # this job's compose file, and not of the override, says which file the finding is in
    refused_by_the_gate(job, "a denylisted name in compose.bundle.yml", lambda j: rf"FINDING identity\.denylist\s+{gate_label(j.workspace / COMPOSE)}!")
    check(job.denylist not in job.said, "the gate's output does not repeat the denylisted term")
    check("compose.bundle.yml" not in job.said.split("FINDING", 1)[-1], "the gate's findings do not name the file")
    job = h.job("0.0.6", attempt=2)
    plant(job, "# token: ghp_" + secrets.token_hex(18) + "\n")
    refused_by_the_gate(job, "a token shape in compose.bundle.yml", r"FINDING secret\.github-token")
    job = h.job("0.0.6", attempt=3)
    h.succeeds("privacy gate: reached with a clean compose file", job, until=PRIVACY)
    job.denylist = job.outputs["build"]["digest"].split(":", 1)[1]          # a value that is only in the generated override
    refused_by_the_gate(job, "a denylisted value in the image-digests override",
                        lambda j: rf"FINDING identity\.denylist\s+{gate_label(j.temp / 'bundle-gate' / 'image-digests.yaml')}!")
    job = h.job("0.0.6", attempt=4)
    job.denylist = ""
    refused_by_the_gate(job, "no denylist supplied", "no private denylist")

    # the staged artifact is replaced before it is signed
    job = h.job("0.0.7")
    h.succeeds("tamper: the job up to the digest resolution", job, until=RESOLVE)
    raw, media_type = registry.get_manifest(BUNDLE, job.staging())
    altered_file = (job.workspace / COMPOSE).read_bytes().replace(b"no-new-privileges:true", b"no-new-privileges:false")
    check(altered_file != (job.workspace / COMPOSE).read_bytes(), "the tampered compose file differs from the published one")
    altered = json.loads(raw)
    layer = next(l for l in altered["layers"] if l["annotations"]["com.docker.compose.file"] == "compose.bundle.yml")
    layer.pop("data", None)
    layer.update(registry.blob(BUNDLE, altered_file))
    tampered = registry.put_manifest(BUNDLE, job.staging(), json.dumps(altered).encode(), media_type)
    h.refuses("negative: a staging tag that now names another compose file is not signed", job.one(RESOLVE), "nothing is signed")
    extra = json.loads(raw)
    extra["layers"].append({"mediaType": "application/vnd.docker.compose.file+yaml", **registry.blob(BUNDLE, b"services: {}\n"),
                            "annotations": {"com.docker.compose.file": "unscanned.yaml"}})
    registry.put_manifest(BUNDLE, job.staging(), json.dumps(extra).encode(), media_type)
    h.refuses("negative: an artifact with a file the privacy gate did not scan is not signed", job.one(RESOLVE), "nothing is signed")
    registry.put_manifest(BUNDLE, job.staging(), raw, media_type)
    h.succeeds("tamper: the genuine artifact is then signed and verified", job, until=PROMOTE)
    genuine = job.outputs["bundle"]["digest"]
    job.outputs["bundle"] = {"digest": tampered}
    h.refuses("negative: the tampered artifact does not verify", job.one(VERIFY), "no signatures found")
    signature, signature_type = registry.get_manifest(BUNDLE, genuine.replace(":", "-"))     # cosign 3 keeps it under this referrers tag
    registry.put_manifest(BUNDLE, tampered.replace(":", "-"), signature, signature_type)
    h.refuses("negative: the genuine signature replayed onto the tampered artifact does not verify", job.one(VERIFY),
              "provided artifact digest does not match")

    # a version tag appears between staging and promotion
    for version, which in (("0.0.8", 2), ("0.0.9", 1)):
        job = h.job(version)
        h.succeeds(f"race {version}: staged, signed and verified", job, until=PROMOTE)
        repo, tag = job.version_tags()[which]
        theirs = h.foreign(repo, tag)
        h.stops(f"negative: {repo.split('/')[1]}:{tag} appears between staging and promotion", job, PROMOTE,
                "already exists with another digest")
        expected = [None, None, None]
        expected[which] = theirs
        check(job.held() == expected, "the foreign tag is untouched and no other version tag was written")

    # promotion is interrupted
    job = h.job("0.0.10")
    h.injected_tag_failure(job, f"{BUNDLE}:0.0.10", 99)
    h.stops("negative: promotion is interrupted at the bundle's version tag", job, PROMOTE, "promotion of .* failed after 3 attempts")
    image = job.outputs["build"]["digest"]
    check(job.held() == [image, image, None], "interrupted: only the image tags exist, on the verified digest; no bundle version tag")
    job.faults.clear()
    h.refuses("interrupted: the check after promotion would fail too", job.one(POST), "not to the signed")
    h.stops("negative: the interrupted version is refused when dispatched again", h.job("0.0.10", attempt=2), OVERWRITE,
            "already exists; tags are never moved")
    check(job.held() == [image, image, None], "interrupted: the retry changed no tag")
    job = h.job("0.0.11")
    h.injected_tag_failure(job, f"{BUNDLE}:0.0.11", 1)
    h.succeeds("interrupted: one failed tag write is retried within the step; the next version publishes", job)
    check(job.held() == job.signed() and (job.directory / "crane-failures").read_text() == "0", "the injected failure happened once")


def plugin(name: str, given: str | None) -> Path | None:
    home = Path(os.environ.get("HOME", "/nonexistent"))
    candidates = [given] if given else [home / ".docker/cli-plugins" / name,
                                        Path("/usr/libexec/docker/cli-plugins") / name, Path("/usr/local/lib/docker/cli-plugins") / name]
    return next((Path(c).resolve() for c in candidates if c and Path(c).is_file()), None)


def docker_host(docker: str) -> str:
    if os.environ.get("DOCKER_HOST"):
        return os.environ["DOCKER_HOST"]
    done = subprocess.run([docker, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def rehearse(args: argparse.Namespace, work: Path) -> None:
    workflow = Workflow(Path(args.workflow))
    docker, cosign = shutil.which("docker"), args.cosign or shutil.which("cosign")
    crane = args.crane or shutil.which("crane")
    compose, buildx = plugin("docker-compose", args.compose_plugin), plugin("docker-buildx", args.buildx_plugin)
    if not (docker and cosign and crane and compose):
        raise Failed("docker, cosign, crane and the Compose plugin are required")

    home, bin_dir, keys = work / "home", work / "bin", work / "keys"
    for directory in (bin_dir, keys / "wrong", home / "docker-config/cli-plugins"):
        directory.mkdir(parents=True)
    (home / "docker-config/cli-plugins/docker-compose").symlink_to(compose)
    if buildx:
        (home / "docker-config/cli-plugins/docker-buildx").symlink_to(buildx)
    env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(home), "DOCKER_CONFIG": str(home / "docker-config"),
           "DOCKER_HOST": docker_host(docker), "COSIGN_PASSWORD": secrets.token_hex(16), "LANG": "C.UTF-8",
           # a second guard beside the docker shim: never the bundle's own default project name
           "COMPOSE_PROJECT_NAME": f"aos-rehearsal-{secrets.token_hex(6)}"}

    def tool(*command: str, cwd: Path = work) -> str:
        done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
        if done.returncode:
            raise Failed(f"{' '.join(command)} failed\n{done.stdout}{done.stderr}")
        return done.stdout

    found = tool(docker, "compose", "version", "--short").strip().lstrip("v")
    check(found == workflow.pinned("docker/compose"), f"Compose {found} is the version the workflow pins")
    found = tool(crane, "version").strip().lstrip("v")
    check(found == workflow.pinned("google/go-containerregistry"), f"crane {found} is the version the workflow pins")
    signer = json.loads(tool(cosign, "version", "--json"))["gitVersion"]
    check(signer.startswith("v3."), f"cosign {signer} has the major version the workflow's installer installs (v3)")

    log = work / "cosign.log"
    values = {"commit": COMMIT, "docker": docker, "cosign": cosign, "crane": crane, "keys": str(keys), "log": str(log),
              "downs": str(work / "compose-down.log")}
    for name, body in SHIMS.items():
        for key, value in values.items():
            body = body.replace("{%s!r}" % key, repr(value))
        (bin_dir / name).write_text(f"#!{sys.executable}\n{body}")
        (bin_dir / name).chmod(0o755)
    tool(cosign, "generate-key-pair", cwd=keys)
    tool(cosign, "generate-key-pair", cwd=keys / "wrong")
    tool(cosign, "signing-config", "create", "--out", str(keys / "signing-config.json"))

    container = f"aos-bundle-rehearsal-{os.getpid()}-{secrets.token_hex(4)}"
    tool(docker, "run", "-d", "--name", container, "-p", "127.0.0.1:0:5000", REGISTRY_IMAGE)
    try:
        registry = Registry(tool(docker, "port", container, "5000/tcp").split()[0])
        for _ in range(100):
            try:
                registry.request("GET", "/v2/")
                break
            except (urllib.error.URLError, OSError):
                time.sleep(0.1)
        registry.stub_image("rehearsal/redevops-qa", str(workflow.job_env["QA_IMAGE_TAG"]))
        registry.stub_image("rehearsal/edge-sentinel", str(workflow.job_env["EDGE_SENTINEL_IMAGE_TAG"]))
        registry.stub_image("stub/crowdsec", "v1")
        source = (ROOT / COMPOSE).read_text(encoding="utf-8")
        source, replaced = re.subn(r"(?m)^(\s*image: )crowdsecurity/crowdsec:\S+$", rf"\g<1>{registry.address}/stub/crowdsec:v1", source)
        check(replaced == 1, "one line of compose.bundle.yml rewritten: the CrowdSec image, to a stub")
        scenarios(Harness(workflow, work, env, registry, source, keys, log))
    finally:
        subprocess.run([docker, "rm", "-f", "-v", container], env=env, capture_output=True)   # this run's own container, by its name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workflow", default=str(WORKFLOW))
    parser.add_argument("--cosign", help="cosign binary (default: the one on PATH)")
    parser.add_argument("--crane", help="crane binary (default: the one on PATH)")
    parser.add_argument("--compose-plugin", help="docker-compose plugin binary (default: the Docker CLI plugin directories)")
    parser.add_argument("--buildx-plugin", help="docker-buildx plugin binary (default: the Docker CLI plugin directories)")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="bundle-rehearsal-") as work:
        try:
            rehearse(args, Path(work))
        except Failed as failure:
            print(f"FAIL  {failure}", file=sys.stderr)
            return 1
    print("rehearsal complete. Not covered here: keyless signing and the identity match, the provenance attestation, GHCR, the image build.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
