"""The real-service harness (``packaging/acceptance/real_services/``) is safe to run on a host that other sessions use: what it starts is its own, pinned and on loopback,
and what it removes is only its own. These tests read the files; they start nothing and need no Docker. (The harness itself is run by ``run.sh``.)
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import yaml

H = Path(__file__).resolve().parents[1] / "packaging" / "acceptance" / "real_services"


@pytest.mark.parametrize("name", ["compose.twenty.yml", "compose.chatwoot.yml"])
def test_every_image_is_pinned_by_digest_every_port_is_on_loopback_and_the_network_is_the_harness_own(name):
    doc = yaml.safe_load((H / name).read_text())
    for svc, spec in doc["services"].items():
        assert re.search(r"@sha256:[0-9a-f]{64}$", spec["image"]), f"{svc}: image not pinned by digest"
        assert "container_name" not in spec and not spec.get("privileged") and "network_mode" not in spec, svc
        assert spec.get("networks") == ["aosreal_net"], svc
        for port in spec.get("ports", []):
            host_port = int(str(port).split(":")[1].replace("${AOSREAL_TWENTY_PORT}", "18700").replace("${AOSREAL_CHATWOOT_PORT}", "18700"))
            assert str(port).startswith("127.0.0.1:") and host_port >= 18700, f"{svc}: {port}"
        for vol in spec.get("volumes", []):
            assert not str(vol).startswith(("/", "~", ".")), f"{svc}: a bind mount of the host ({vol}) is not allowed"
    assert doc["networks"]["aosreal_net"] == {"external": True, "name": "aosreal_net"}


def test_the_runner_only_ever_removes_its_own_project_and_never_uses_a_broad_command():
    sh = (H / "run.sh").read_text()
    code = "\n".join(l for l in sh.splitlines() if not l.lstrip().startswith("#"))
    for forbidden in ("prune", "docker rm", "docker stop", "docker kill", "docker restart", "pkill", "killall", "docker system", "docker volume rm", "ps -aq | xargs", "rm -rf /"):
        assert forbidden not in code, forbidden
    assert code.count("compose -p aosreal") >= 4 and "compose -p " not in code.replace("compose -p aosreal", "")
    assert "down -v" in code and "docker network rm aosreal_net" in code
    assert "docker_others_before" in code and "docker_others_after" in code           # the other sessions' containers are recorded before and after and compared
    assert "if docker network inspect aosreal_net" in code                             # an existing network of that name is not reused


def test_docker_exec_in_the_harness_is_refused_for_a_container_that_is_not_in_project_aosreal(monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("real_common", H / "common.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    calls = []
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: calls.append(a) or type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    with pytest.raises(RuntimeError):
        mod.sh(["docker", "exec", "constr-erp-db-1", "psql"])
    with pytest.raises(RuntimeError):
        mod.sh(["docker", "exec", "econ-chatwoot-rails-1", "rails"])
    mod.sh(["docker", "exec", "aosreal-tw-db-1", "psql"])
    assert len(calls) == 1


def test_the_harness_python_parses_and_holds_no_credential_literal():
    for f in H.glob("*.py"):
        ast.parse(f.read_text())
    for f in list(H.glob("*")):
        if f.suffix in (".py", ".sh", ".yml", ".rb"):
            text = f.read_text()
            assert not re.search(r"eyJ[A-Za-z0-9_-]{20,}", text), f"{f.name}: a token-like literal"
            assert not re.search(r"(?i)(password|secret|token)\s*[:=]\s*[\"'][A-Za-z0-9+/_-]{24,}[\"']", text), f"{f.name}: a credential-like literal"
