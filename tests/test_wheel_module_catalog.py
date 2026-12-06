"""The built wheel carries the module catalog, and `agentic-os modules` works from an installed wheel.

0.8.0rc1 crashed on `agentic-os modules` after `pip install` (FileNotFoundError: .../site-packages/modules.yaml): the
catalog lived only at the repository root, which a wheel does not install. The root file stays the one source;
pyproject.toml force-includes it into the wheel as agentic_os/modules.yaml, and agentic_os/registry.py reads that copy
when it is there. These tests build a real wheel, install it into a fresh virtual environment (outside the checkout)
and run the console script.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "modules.yaml"


def _build_env() -> dict:
    env = dict(os.environ)
    env["AGENTIC_OS_SKIP_UI_FETCH"] = "1"  # the catalog does not depend on the Projects UI bundle
    return env


@pytest.fixture(scope="module")
def wheel(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("wheel")
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "build", "--wheel", "--out-dir", str(out), str(ROOT)]
    else:                                   # the CI environment installs with pip; a missing pip fails the build, never skips
        cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(out), str(ROOT)]
    r = subprocess.run(cmd, capture_output=True, text=True, env=_build_env(), timeout=600)
    if r.returncode != 0:
        pytest.fail(f"wheel build failed:\n{r.stdout}\n{r.stderr}")
    wheels = sorted(out.glob("agentic_os-*.whl"))
    assert len(wheels) == 1, wheels
    return wheels[0]


def test_wheel_contains_the_catalog_byte_for_byte(wheel):
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
        assert "agentic_os/modules.yaml" in names
        assert z.read("agentic_os/modules.yaml") == CATALOG.read_bytes()
        # one copy only: nothing lands at the top of site-packages
        assert "modules.yaml" not in names


def test_modules_command_works_from_an_installed_wheel(wheel, tmp_path):
    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    uv = shutil.which("uv")
    if uv:
        install = [uv, "pip", "install", "--no-deps", "--no-index", "--python", str(py), str(wheel)]
    else:
        install = [sys.executable, "-m", "pip", "--python", str(py), "install", "--no-deps", "--no-index", str(wheel)]
    r = subprocess.run(install, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    # The wheel is installed without its dependencies; this environment's site-packages supplies them, AFTER the new
    # venv's own site-packages. A .pth line only appends a directory (nested .pth files, such as an editable install's,
    # are not processed), so agentic_os resolves to the installed wheel and never to this checkout.
    purelib = Path(subprocess.run([str(py), "-c", "import sysconfig;print(sysconfig.get_paths()['purelib'])"],
                                  capture_output=True, text=True, check=True).stdout.strip())
    (purelib / "zz_host_deps.pth").write_text(sysconfig.get_paths()["purelib"] + "\n")

    work = tmp_path / "elsewhere"
    work.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENTIC_OS_", "PYTHON"))}
    env["AGENTIC_OS_HOME"] = str(work / "home")
    where = subprocess.run([str(py), "-c", "import agentic_os.registry as r;print(r.DEFAULT_CATALOG)"],
                           cwd=work, env=env, capture_output=True, text=True, timeout=120)
    assert where.returncode == 0, where.stderr
    assert Path(where.stdout.strip()) == purelib / "agentic_os" / "modules.yaml"

    script = venv / ("Scripts/agentic-os.exe" if os.name == "nt" else "bin/agentic-os")
    r = subprocess.run([str(script), "modules"], cwd=work, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    names = [m["name"] for m in yaml.safe_load(CATALOG.read_text(encoding="utf-8"))["modules"]]
    listed = [line.split()[0] for line in r.stdout.splitlines() if line.strip()]
    assert listed == names
