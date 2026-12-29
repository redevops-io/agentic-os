"""Independent QA process. Inspect metadata and deployed service access without reading any secret."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import time

STACK = Path("/projects/agentic-os-stack")
TARGET = STACK / "demo/projects-internal/secrets"
IDENTITY = tuple(map(int, Path(__file__).with_name("identity").read_text().strip().split(":")))
DEPLOYMENT = "4fbebd1533acbf17f154cfe0ee32845d839ab3d8d71f0e11bee646e282e8c226"
IMAGE = "ghcr.io/redevops-io/edge-sentinel@sha256:a2900c57637834738817992f64c496c6306b10637f14aeb56a4fa8faa506a459"
NAMES = ("approval_secret", "operator_password", "control_token", "crowdsec_machine_password", "crowdsec_bouncer_key")


def identity(st):
    if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino, st.st_uid, st.st_gid) != IDENTITY:
        raise ValueError("resource replacement requires investigation")
    return "projects-secrets:" + str(st.st_dev) + ":" + str(st.st_ino)


def check():
    before = TARGET.lstat()
    target = identity(before)
    deployment = hashlib.sha256((STACK / "scripts/deploy-projects.sh").read_bytes()).hexdigest()
    if deployment != DEPLOYMENT:
        raise ValueError("review changed deployment before correction")
    denied = binds = 0
    for name in NAMES:
        file = TARGET / name
        if not stat.S_ISREG(file.lstat().st_mode):
            raise ValueError("unexpected bind source")
        result = subprocess.run(["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups",
                                 "test", "-r", str(file)], timeout=5)
        if result.returncode not in (0, 1):
            raise RuntimeError("access probe failed")
        denied += result.returncode
    services = {}
    for svc, paths in (("edge-sentinel", dict(zip(NAMES, NAMES))),
                       ("projects", {"sentinel_token": "control_token", "approval_secret": "approval_secret"})):
        container = "projects-internal-" + svc + "-1"
        def inspect(template):
            return subprocess.check_output(["docker", "inspect", "--format", template, container],
                                           text=True, timeout=8).strip()
        mounts = {m["Destination"]: m for m in json.loads(inspect("{{json .Mounts}}"))}
        services[svc] = {"image": inspect("{{.Image}}"), "health": inspect("{{.State.Health.Status}}")}
        for dest, src in paths.items():
            path = "/run/secrets/" + dest
            m = mounts[path]
            if m["Source"] != str(TARGET / src) or m["RW"]:
                raise ValueError("unexpected mount")
            binds += subprocess.run(["docker", "exec", container, "test", "-r", path], timeout=8).returncode == 0
    if TARGET.lstat().st_ctime_ns != before.st_ctime_ns or identity(TARGET.lstat()) != target:
        raise ValueError("target changed during probe")
    return dict(run=secrets.token_hex(16), at=time.time_ns(), ctime=before.st_ctime_ns, profile="projects.directory-access.v1",
                target=target, mode="%04o" % stat.S_IMODE(before.st_mode), deployment=deployment,
                services=services, host_denied=denied, binds=binds,
                healthy=all(s["health"] == "healthy" for s in services.values()))


if __name__ == "__main__":
    print(json.dumps(check()))
