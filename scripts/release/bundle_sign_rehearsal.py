#!/usr/bin/env python3
"""Rehearses the bundle publish, sign and verify steps of .github/workflows/oci-redevops-ts.yml against a throwaway registry on loopback.
Nothing is published anywhere else.

The `run:` blocks are read from the workflow file and executed as written, with `bash -e` as GitHub runs them. What differs:

* ghcr.io/redevops-io is rewritten to the loopback registry, and every service image is a few-byte stub pushed there;
* `docker compose publish` gets the hidden --insecure-registry flag (the loopback registry speaks plain HTTP);
* `cosign` signs and verifies with a THROWAWAY key pair and no transparency log. The shim accepts a verify command only if it names
  --certificate-identity and --certificate-oidc-issuer, and replaces exactly those two with --key.

NOT covered: keyless signing (GitHub OIDC token, Fulcio certificate, Rekor entry), the identity match in `cosign verify`,
actions/attest-build-provenance, GHCR's own behaviour, the Projects image build and the smoke test.

The steps run with an empty HOME and Docker configuration and an allow-listed environment, so no credential reaches them.

    python3 -I scripts/release/bundle_sign_rehearsal.py

Needs docker with buildx, the Compose plugin version the workflow pins, cosign 3.x and PyYAML.
"""
from __future__ import annotations

import argparse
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
REGISTRY_IMAGE = "registry:2@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
PUBLIC_PREFIX = "ghcr.io/redevops-io"
IDENTITY = "https://github.com/redevops-io/agentic-os/.github/workflows/oci-redevops-ts.yml@refs/heads/main"
ISSUER = "https://token.actions.githubusercontent.com"

GUARD = "Check the confirmation and the tag"
OVERWRITE = "Refuse to overwrite an existing Projects bundle tag or bundle artifact tag"
PUBLISH = "Publish the bundle (docker compose publish --app)"
RESOLVE = "Resolve the published bundle artifact's digest"
SIGN = "Sign the bundle artifact by digest"
VERIFY = "Verify the bundle artifact's signature (exact workflow identity and issuer; a failure fails the run)"
RECORD = "Release record"
STEPS = (GUARD, OVERWRITE, PUBLISH, RESOLVE, SIGN, VERIFY, RECORD)   # in the order the workflow has them

DOCKER_SHIM = '''import os, sys
args = sys.argv[1:]
if args[:1] == ["compose"] and "publish" in args:
    args.insert(args.index("publish") + 1, "--insecure-registry")
os.execv({real!r}, [{real!r}] + args)
'''

COSIGN_SHIM = '''import json, os, sys
args = sys.argv[1:]
with open({log!r}, "a") as log:
    log.write(json.dumps(args) + "\\n")
keys = {keys!r}
command, rest = args[0], args[1:]
if any(a.startswith(("--key", "--insecure", "--certificate-identity-regexp", "--certificate-oidc-issuer-regexp")) for a in rest):
    sys.exit("rehearsal: the workflow's cosign command carries a flag it must not: " + " ".join(rest))
if command == "sign":
    new = ["sign", "--key", keys + "/cosign.key", "--signing-config", keys + "/signing-config.json", "--allow-http-registry"] + rest
elif command == "verify":
    for flag in ("--certificate-identity", "--certificate-oidc-issuer"):
        if rest.count(flag) != 1:
            sys.exit("rehearsal: the workflow's verify command does not name " + flag + " exactly once")
        at = rest.index(flag)
        del rest[at:at + 2]
    key = os.environ.get("REHEARSAL_VERIFY_KEY") or keys + "/cosign.pub"
    new = ["verify", "--key", key, "--insecure-ignore-tlog", "--allow-http-registry"] + rest
else:
    sys.exit("rehearsal: unexpected cosign command " + command)
os.execv({real!r}, [{real!r}] + new)
'''


class Failed(Exception):
    pass


def check(ok: bool, what: str, detail: str = "") -> None:
    if not ok:
        raise Failed(f"{what}\n{detail}".rstrip())
    print(f"PASS  {what}", flush=True)


# -- the loopback registry, spoken to directly (stubs and tampering) ---------------------------------------------------------------------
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
        accept = "application/vnd.oci.image.manifest.v1+json, application/vnd.oci.image.index.v1+json"
        response = self.request("GET", f"/v2/{repo}/manifests/{reference}", headers={"Accept": accept})
        return response.read(), response.headers["Content-Type"]

    def put_manifest(self, repo: str, reference: str, raw: bytes, media_type: str) -> str:
        self.request("PUT", f"/v2/{repo}/manifests/{reference}", raw, {"Content-Type": media_type})
        return "sha256:" + hashlib.sha256(raw).hexdigest()

    def stub_image(self, repo: str, tag: str) -> str:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            body = f"{repo}:{tag}".encode()
            info = tarfile.TarInfo("stub")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        layer = buffer.getvalue()
        config = json.dumps({"architecture": "amd64", "os": "linux", "config": {},
                             "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()]}}).encode()
        manifest = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "config": {"mediaType": "application/vnd.oci.image.config.v1+json", **self.blob(repo, config)},
                    "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar", **self.blob(repo, layer)}]}
        return self.put_manifest(repo, tag, json.dumps(manifest).encode(), manifest["mediaType"])


# -- the workflow's own steps -------------------------------------------------------------------------------------------------------------
class Workflow:
    def __init__(self, path: Path):
        self.text = path.read_text(encoding="utf-8")
        (job,) = yaml.safe_load(self.text)["jobs"].values()
        self.job_env = job.get("env") or {}
        names = [s.get("name") for s in job["steps"]]
        for name in STEPS:
            if names.count(name) != 1:
                raise Failed(f"the workflow does not have exactly one step named {name!r}")
        if [n for n in names if n in STEPS] != list(STEPS):
            raise Failed("the workflow's steps are not in the expected order")
        self.steps = {s["name"]: s for s in job["steps"] if s.get("name") in STEPS}
        for name, step in self.steps.items():
            if "if" in step or "continue-on-error" in step or "shell" in step:
                raise Failed(f"step {name!r} is conditional, may fail silently or changes the shell: the rehearsal would not mirror it")

    def pinned_compose(self) -> str:
        (version,) = set(re.findall(r"docker/compose/releases/download/v([0-9.]+)/", self.text))
        return version


class Runner:
    def __init__(self, workflow: Workflow, work: Path, env: dict, registry: Registry):
        self.workflow, self.work, self.env, self.registry = workflow, work, env, registry
        self.outputs: dict[str, dict[str, str]] = {}
        self.summary = work / "step-summary.md"

    def render(self, value: str, inputs: dict, env: dict) -> str:
        def expression(match: re.Match) -> str:
            name = match.group(1).strip()
            parts = name.split(".")
            if parts[0] == "inputs":
                return inputs[parts[1]]
            if parts[0] == "env":
                return env[parts[1]]
            if parts[0] == "steps" and parts[2] == "outputs":
                return self.outputs[parts[1]][parts[3]]
            raise Failed(f"the rehearsal does not know the expression {name!r}")
        rendered = re.sub(r"\$\{\{(.*?)\}\}", expression, str(value))
        rendered = rendered.replace(PUBLIC_PREFIX, f"{self.registry.address}/rehearsal")
        leftover = [line for line in rendered.splitlines() if "ghcr.io" in line and not line.lstrip().startswith("#")]
        if leftover:
            raise Failed(f"a public registry reference survived the rewrite: {leftover}")
        return rendered

    def run(self, name: str, *, tag: str, confirm: str | None = None, extra: dict | None = None) -> subprocess.CompletedProcess:
        step = self.workflow.steps[name]
        inputs = {"bundle_tag": tag, "confirm": f"PUBLISH {tag}" if confirm is None else confirm}
        env = dict(self.env)
        for key, value in self.workflow.job_env.items():
            env[key] = self.render(value, inputs, env)
        # the images compose.bundle.yml would otherwise take from the public registry
        env["EDGE_SENTINEL_IMAGE"] = f"{self.registry.address}/rehearsal/edge-sentinel"
        env["QA_IMAGE"] = f"{self.registry.address}/rehearsal/redevops-qa"
        for key, value in (step.get("env") or {}).items():
            env[key] = self.render(value, inputs, env)
        output = self.work / "github-output"
        output.write_text("")
        env.update({"GITHUB_REF": "refs/heads/main", "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(self.summary)})
        env.update(extra or {})
        script = self.work / "step.sh"
        script.write_text(self.render(step["run"], inputs, env))
        cwd = self.work / "workspace" / step.get("working-directory", ".")
        done = subprocess.run(["bash", "-e", str(script)], cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
        if done.returncode == 0 and step.get("id"):
            self.outputs[step["id"]] = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
        return done

    def passes(self, what: str, name: str, **kwargs) -> subprocess.CompletedProcess:
        done = self.run(name, **kwargs)
        check(done.returncode == 0, what, done.stdout + done.stderr)
        return done

    def fails(self, what: str, name: str, because: str, **kwargs) -> None:
        """A negative control: the step must exit non-zero, and for the stated reason."""
        done = self.run(name, **kwargs)
        said = done.stdout + done.stderr
        reason = next((line.strip() for line in said.splitlines() if re.search(because, line)), "")
        check(done.returncode != 0 and bool(reason), f"{what} (exit {done.returncode}: {reason[:200]})",
              f"expected a failure matching {because!r}; exit {done.returncode}\n{said}")


# -- the run ------------------------------------------------------------------------------------------------------------------------------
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
    compose, buildx = plugin("docker-compose", args.compose_plugin), plugin("docker-buildx", args.buildx_plugin)
    if not (docker and cosign and compose):
        raise Failed("docker, cosign and the Compose plugin are required")

    home, bin_dir, keys = work / "home", work / "bin", work / "keys"
    for directory in (home, bin_dir, keys / "wrong", home / "docker-config/cli-plugins", work / "workspace/deploy/combined"):
        directory.mkdir(parents=True)
    (home / "docker-config/cli-plugins/docker-compose").symlink_to(compose)
    if buildx:
        (home / "docker-config/cli-plugins/docker-buildx").symlink_to(buildx)
    env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(home), "DOCKER_CONFIG": str(home / "docker-config"),
           "DOCKER_HOST": docker_host(docker), "RUNNER_TEMP": str(work), "COSIGN_PASSWORD": secrets.token_hex(16), "LANG": "C.UTF-8"}

    def tool(*command: str, cwd: Path = work) -> str:
        done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
        if done.returncode:
            raise Failed(f"{' '.join(command)} failed\n{done.stdout}{done.stderr}")
        return done.stdout

    found = tool(docker, "compose", "version", "--short").strip().lstrip("v")
    check(found == workflow.pinned_compose(), f"Compose {found} is the version the workflow pins")
    signer = json.loads(tool(cosign, "version", "--json"))["gitVersion"]
    check(signer.startswith("v3."), f"cosign {signer} has the major version the workflow's installer installs (v3)")

    log = work / "cosign.log"
    for name, body in (("docker", DOCKER_SHIM.format(real=docker)), ("cosign", COSIGN_SHIM.format(real=cosign, keys=str(keys), log=str(log)))):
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
        scenario(Runner(workflow, work, env, registry), registry, work, tool, cosign, keys, log)
    finally:
        subprocess.run([docker, "rm", "-f", "-v", container], env=env, capture_output=True)   # this run's own container, by its name


def scenario(runner: Runner, registry: Registry, work: Path, tool, cosign: str, keys: Path, log: Path) -> None:
    address, repo = registry.address, "rehearsal/redevops-ts"
    tag, other_tag, short = "0.0.1", "0.0.2", "0123456789ab"
    runner.outputs["vars"] = {"short": short, "commit": short}
    for version in (tag, other_tag):
        built = registry.stub_image("rehearsal/redevops-projects", f"bundle-{version}-{short}")
    runner.outputs["build"] = {"digest": built}
    registry.stub_image("rehearsal/redevops-qa", str(runner.workflow.job_env["QA_IMAGE_TAG"]))
    registry.stub_image("rehearsal/edge-sentinel", str(runner.workflow.job_env["EDGE_SENTINEL_IMAGE_TAG"]))
    registry.stub_image("stub/crowdsec", "v1")
    source = (ROOT / COMPOSE).read_text(encoding="utf-8")
    source, replaced = re.subn(r"(?m)^(\s*image: )crowdsecurity/crowdsec:\S+$", rf"\g<1>{address}/stub/crowdsec:v1", source)
    check(replaced == 1, "one line of compose.bundle.yml rewritten: the CrowdSec image, to a stub")
    (runner.work / "workspace" / COMPOSE).write_text(source, encoding="utf-8")

    runner.passes("guard: a confirmed tag on main is accepted", GUARD, tag=tag)
    runner.fails("guard: a wrong confirmation is refused", GUARD, "confirmation does not match", tag=tag, confirm="PUBLISH 9.9.9")
    runner.fails("guard: a dispatch from another branch is refused", GUARD, "main only", tag=tag, extra={"GITHUB_REF": "refs/heads/other"})
    runner.passes("overwrite guard: a tag that does not exist is accepted", OVERWRITE, tag=tag)

    runner.passes("publish: the workflow's compose publish command, to the loopback registry", PUBLISH, tag=tag)
    runner.fails("overwrite guard: the published tag is refused", OVERWRITE, "already exists", tag=tag)
    runner.passes("resolve: the workflow's step reads the digest and accepts the manifest", RESOLVE, tag=tag)
    digest = runner.outputs["bundle"]["digest"]
    raw, media_type = registry.get_manifest(repo, tag)
    check(digest == "sha256:" + hashlib.sha256(raw).hexdigest(), f"the resolved digest is that of the tag's manifest ({digest})")
    pinned = [l for l in json.loads(raw)["layers"] if l["annotations"]["com.docker.compose.file"] == "image-digests.yaml"]
    images = re.findall(r"image:\s*(\S+)", registry.request("GET", f"/v2/{repo}/blobs/{pinned[0]['digest']}").read().decode())
    check(bool(images) and all(i.startswith(address + "/") and "@sha256:" in i for i in images),
          "every image in the artifact is pinned by digest, and all are loopback stubs", "\n".join(images))

    runner.fails("negative: the artifact does not verify before it is signed", VERIFY, "no signatures found", tag=tag)
    runner.passes("sign: the workflow's cosign sign command, with the throwaway key", SIGN, tag=tag)
    runner.passes("verify: the workflow's cosign verify command accepts the signed digest", VERIFY, tag=tag)
    commands = [json.loads(line) for line in log.read_text().splitlines()]
    signed, verified = [c for c in commands if c[0] == "sign"][-1], [c for c in commands if c[0] == "verify"][-1]
    check(signed[-1] == f"{address}/{repo}@{digest}", "the workflow signed by digest, not by tag", str(signed))
    check(verified == ["verify", f"{address}/{repo}@{digest}", "--certificate-identity", IDENTITY, "--certificate-oidc-issuer", ISSUER],
          "the workflow's verify command names that digest, the exact identity and the issuer", str(verified))
    runner.passes("record: the release record step runs", RECORD, tag=tag)
    check(f"{address}/{repo}@{digest}" in runner.summary.read_text(), "the release record names the signed digest")

    runner.fails("negative: another key does not verify the signature", VERIFY, "failed to verify signature: .*accepted signatures do not match",
                 tag=tag, extra={"REHEARSAL_VERIFY_KEY": str(keys / "wrong/cosign.pub")})

    # an unsigned artifact in the same repository as a signed one
    runner.passes("publish: a second version, left unsigned", PUBLISH, tag=other_tag)
    runner.passes("resolve: the second version", RESOLVE, tag=other_tag)
    check(runner.outputs["bundle"]["digest"] != digest, "the second version has its own digest")
    runner.fails("negative: the unsigned artifact does not verify", VERIFY, "no signatures found", tag=other_tag)

    # tampering: the same manifest with an altered compose file, put under the signed version's tag
    manifest = json.loads(raw)
    layer = next(l for l in manifest["layers"] if l["annotations"]["com.docker.compose.file"] == "compose.bundle.yml")
    altered = source.replace("no-new-privileges:true", "no-new-privileges:false").encode()
    check(altered != source.encode(), "the tampered compose file differs from the published one")
    layer.pop("data", None)
    layer.update(registry.blob(repo, altered))
    tampered = registry.put_manifest(repo, tag, json.dumps(manifest).encode(), media_type)
    runner.outputs.pop("bundle")
    runner.fails("negative: a tag that now names another compose file is not signed", RESOLVE, "nothing is signed", tag=tag)
    runner.outputs["bundle"] = {"digest": tampered}
    runner.fails("negative: the tampered artifact does not verify", VERIFY, "no signatures found", tag=tag)
    # the genuine signature, copied onto the tampered digest (cosign 3 keeps it under the sha256-<hex> referrers tag)
    signature, signature_type = registry.get_manifest(repo, digest.replace(":", "-"))
    registry.put_manifest(repo, tampered.replace(":", "-"), signature, signature_type)
    runner.fails("negative: the genuine signature replayed onto the tampered artifact does not verify", VERIFY,
                 "provided artifact digest does not match", tag=tag)
    runner.outputs["bundle"] = {"digest": digest}
    runner.passes("the signed digest still verifies after its tag was moved", VERIFY, tag=tag)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workflow", default=str(WORKFLOW))
    parser.add_argument("--cosign", help="cosign binary (default: the one on PATH)")
    parser.add_argument("--compose-plugin", help="docker-compose plugin binary (default: the Docker CLI plugin directories)")
    parser.add_argument("--buildx-plugin", help="docker-buildx plugin binary (default: the Docker CLI plugin directories)")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="bundle-rehearsal-") as work:
        try:
            rehearse(args, Path(work))
        except Failed as failure:
            print(f"FAIL  {failure}", file=sys.stderr)
            return 1
    print("rehearsal complete. Not covered here: keyless signing and the identity match, the provenance attestation, GHCR.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
