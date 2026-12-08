"""Every runtime dependency the shipped sidecar resolves is an input of the wheelhouse. Offline, no build.

build-wheelhouse.sh installs exactly three inputs with --no-deps: the third-party wheels of packaging/locks/requirements-<os>.lock,
the first-party wheels of packaging/git-pins.json and agentic-os itself; then it runs `pip check`. A distribution that the
lock's runtime closure needs and neither input provides is found only there, on a release runner: context-runtime 0.7.0 declared
agent-harness as a base dependency, and the desktop 0.1.10 sidecar build failed `pip check` with
"context-runtime 0.7.0 requires agent-harness, which is not installed".

This walks uv.lock instead: agentic-os with the built extras (verify-pins.BUILT_EXTRAS), every dependency whose marker holds on
the OS (CPython at toolchain.env's PYTHON_VERSION), and the extras each edge asks for. uv records the dependencies of every
git-pinned first-party package from that package's own metadata, so the walk covers the git-pinned wheels' Requires-Dist too.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.markers import Marker

ROOT = Path(__file__).resolve().parent.parent
PK = ROOT / "packaging"
sys.path.insert(0, str(PK / "tools"))

import first_party as fp  # noqa: E402

_spec = importlib.util.spec_from_file_location("verify_pins", PK / "verify-pins.py")
verify_pins = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify_pins)

PYTHON = re.search(r"^PYTHON_VERSION=(\S+)$", (PK / "toolchain.env").read_text(encoding="utf-8"), re.M).group(1)
ENVIRONMENTS = {
    "macos": {"sys_platform": "darwin", "platform_system": "Darwin", "platform_machine": "arm64", "os_name": "posix"},
    "linux": {"sys_platform": "linux", "platform_system": "Linux", "platform_machine": "x86_64", "os_name": "posix"},
    "windows": {"sys_platform": "win32", "platform_system": "Windows", "platform_machine": "AMD64", "os_name": "nt"},
}


def environment(os_name: str) -> dict[str, str]:
    return {"python_version": ".".join(PYTHON.split(".")[:2]), "python_full_version": PYTHON, "implementation_name": "cpython",
            "platform_python_implementation": "CPython", "implementation_version": PYTHON, "platform_release": "",
            "platform_version": "", "extra": "", **ENVIRONMENTS[os_name]}


def runtime_closure(lock: dict, root: str, extras: list[str], env: dict[str, str]) -> dict[str, str]:
    """``{distribution: the distribution that requires it}`` for ``root[extras]`` on ``env``, from a parsed uv.lock."""
    packages: dict[str, list[dict]] = {}
    for p in lock.get("package", []):
        packages.setdefault(fp.norm(p["name"]), []).append(p)
    needed: dict[str, str] = {fp.norm(root): ""}
    todo = [(fp.norm(root), tuple(extras))]
    seen: set[tuple[str, str | None]] = set()
    while todo:
        name, wanted = todo.pop()
        for extra in (None, *wanted):
            if (name, extra) in seen:
                continue
            seen.add((name, extra))
            for entry in packages.get(name, []):
                deps = entry.get("dependencies", []) if extra is None else entry.get("optional-dependencies", {}).get(extra, [])
                for dep in deps:
                    if "marker" in dep and not Marker(dep["marker"]).evaluate(env):
                        continue
                    child = fp.norm(dep["name"])
                    needed.setdefault(child, name)
                    todo.append((child, tuple(dep.get("extra", []))))
    return needed


def covered(os_name: str) -> frozenset[str]:
    """What build-wheelhouse.sh puts in the wheelhouse for ``os_name``: the requirements lock, the git pins and agentic-os."""
    return (fp.lock_names(PK / "locks" / f"requirements-{os_name}.lock") | fp.first_party_names(PK / "git-pins.json")
            | {"agentic-os"})


def uncovered(lock: dict, os_name: str, have: frozenset[str]) -> dict[str, str]:
    closure = runtime_closure(lock, "agentic-os", verify_pins.BUILT_EXTRAS, environment(os_name))
    return {name: parent for name, parent in sorted(closure.items()) if name not in have}


@pytest.fixture(scope="module")
def lock() -> dict:
    return tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))


@pytest.mark.parametrize("os_name", sorted(ENVIRONMENTS))
def test_every_runtime_dependency_of_the_lock_is_a_wheelhouse_input(lock, os_name):
    missing = uncovered(lock, os_name, covered(os_name))
    assert not missing, (
        f"{os_name}: the shipped closure in uv.lock needs distributions that neither packaging/locks/requirements-{os_name}.lock nor "
        f"packaging/git-pins.json provides, so build-wheelhouse.sh's pip check fails: "
        + ", ".join(f"{n} (required by {p})" for n, p in missing.items()))


@pytest.mark.parametrize("os_name", sorted(ENVIRONMENTS))
def test_every_wheelhouse_input_is_in_the_runtime_closure(lock, os_name):
    """The other direction: a pinned wheel nothing requires is a component shipped for no reason (and a licence to account for)."""
    closure = runtime_closure(lock, "agentic-os", verify_pins.BUILT_EXTRAS, environment(os_name))
    assert covered(os_name) - set(closure) == set(), sorted(covered(os_name) - set(closure))


def test_the_walk_follows_git_packages_and_the_extras_an_edge_asks_for():
    """The case that broke 0.1.10, and the fix: a git-pinned package whose metadata needs a distribution nobody pinned is
    reported with the package that needs it; the same dependency behind an extra nobody asks for is not."""
    def lock_of(cr_deps: dict) -> dict:
        return {"package": [
            {"name": "agentic-os", "dependencies": [{"name": "pyyaml"}],
             "optional-dependencies": {"projects": [{"name": "context-runtime", "marker": "python_full_version >= '3.12'"}],
                                       "dev": [{"name": "context-runtime", "extra": ["agents"]}]}},
            {"name": "context-runtime", "source": {"git": "https://example.invalid/cr.git?rev=v1#" + "0" * 40}, **cr_deps},
            {"name": "agent-harness", "dependencies": []},
            {"name": "pyyaml"},
            {"name": "colorama"},
        ]}
    have = frozenset({"agentic-os", "context-runtime", "pyyaml"})
    base_dep = lock_of({"dependencies": [{"name": "agent-harness"}, {"name": "pyyaml"}]})
    assert uncovered(base_dep, "linux", have) == {"agent-harness": "context-runtime"}
    optional = lock_of({"dependencies": [{"name": "pyyaml"}, {"name": "colorama", "marker": "sys_platform == 'win32'"}],
                        "optional-dependencies": {"agents": [{"name": "agent-harness"}]}})
    assert uncovered(optional, "linux", have) == {}
    assert uncovered(optional, "windows", have) == {"colorama": "context-runtime"}
    closure = runtime_closure(optional, "agentic-os", ["dev"], environment("linux"))
    assert closure["agent-harness"] == "context-runtime"                # an edge that asks for [agents] gets it


def test_the_built_extras_and_python_are_the_ones_the_scripts_use():
    for script in ("build-wheelhouse.sh", "build-sidecar.sh"):
        text = (PK / script).read_text(encoding="utf-8")
        assert re.search(r'^EXTRAS="%s"' % re.escape(",".join(verify_pins.BUILT_EXTRAS)), text, re.M), script
    assert json.loads((PK / "git-pins.json").read_text(encoding="utf-8"))["dependencies"]
