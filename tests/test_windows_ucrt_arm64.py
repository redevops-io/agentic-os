"""W-ARM-1: the Windows on Arm64 sidecar carries no Universal CRT copies; every other platform's archive is unchanged.

desktop 0.1.12 prebuild run 52016459056 (windows-11-arm) shipped ucrtbase.dll 10.0.26100.10248 and 39 api-ms-win-*.dll 10.0.26100.9457 that
PyInstaller found in the runner's own Windows installation (not the SDK's redistributable folder, which has no Arm64 forwarders), so the
source gate refused both Arm64 installers. packaging/tools/windows_ucrt.py drops them on win-arm64 only; the spec applies it.
"""
from __future__ import annotations

import importlib.util
import pkgutil
import sys
import sysconfig
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "packaging" / "tools" / "windows_ucrt.py"
SPEC = ROOT / "packaging" / "redevops-sidecar.spec"


def _tool():
    spec = importlib.util.spec_from_file_location("windows_ucrt_under_test", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# the Arm64 sidecar's Microsoft DLLs as run 52016459056 shipped them, plus the other kinds of entry an archive has
UCRT = ["ucrtbase.dll", "api-ms-win-core-file-l1-1-0.dll", "api-ms-win-crt-runtime-l1-1-0.dll", "API-MS-WIN-CRT-HEAP-L1-1-0.DLL",
        "api-ms-win-core-fibers-l1-1-1.dll", "sub/api-ms-win-crt-math-l1-1-0.dll"]
KEEP = ["VCRUNTIME140.dll", "python312.dll", "python3.dll", "sqlite3.dll", "_sqlite3.pyd", "libffi-8.dll", "cryptography/hazmat/bindings/_rust.pyd",
        "ucrtbased.dll", "my-api-ms-win-core-x.dll", "api-ms-win-core-file-l1-1-0.dll.manifest"]


def _toc(names):
    return [(n, f"C:/src/{n}", "BINARY") for n in names]


def test_the_arm64_build_drops_ucrtbase_and_every_api_set_forwarder_and_keeps_everything_else_in_order():
    t = _tool()
    entries = _toc(KEEP[:3] + UCRT[:2] + KEEP[3:] + UCRT[2:])
    out = t.drop_ucrt(entries, "win-arm64")
    assert [e[0] for e in out] == KEEP
    assert all(not t.is_ucrt(e[0]) for e in out)


@pytest.mark.parametrize("platform", ["win-amd64", "win32", "macosx-11.0-arm64", "linux-x86_64", "linux-aarch64", "", "WIN-ARM64"])
def test_every_other_platform_keeps_its_archive_byte_for_byte(platform):
    t = _tool()
    entries = _toc(UCRT + KEEP)
    assert t.drop_ucrt(entries, platform) is entries and entries == _toc(UCRT + KEEP)
    marker = object()                                         # not even iterated
    assert t.drop_ucrt(marker, platform) is marker


def test_names_are_matched_on_the_file_name_only_and_without_regard_to_case():
    t = _tool()
    assert all(t.is_ucrt(n) for n in UCRT)
    assert t.is_ucrt("C:\\Windows\\System32\\ucrtbase.dll") and t.is_ucrt("UCRTBASE.DLL")
    assert not any(t.is_ucrt(n) for n in KEEP)


def _exec_spec(monkeypatch, platform, names):
    """Run the real spec with PyInstaller stubbed, the build interpreter's platform set to `platform` and Analysis finding `names`."""
    made = {}

    class Analysis:
        def __init__(self, scripts, **kw):
            self.pure, self.scripts, self.datas = [], [], kw.get("datas", [])
            self.binaries = _toc(names)
            made["a"] = self

    hooks = types.ModuleType("PyInstaller.utils.hooks")
    hooks.collect_submodules = lambda name: ["agentic_os"] + [m.name for m in pkgutil.walk_packages([str(ROOT / "agentic_os")], "agentic_os.")] \
        if name == "agentic_os" else [name]
    hooks.collect_data_files = lambda name: []
    for k, v in {"PyInstaller": types.ModuleType("PyInstaller"), "PyInstaller.utils": types.ModuleType("PyInstaller.utils"),
                 "PyInstaller.utils.hooks": hooks}.items():
        monkeypatch.setitem(sys.modules, k, v)
    monkeypatch.setattr(sysconfig, "get_platform", lambda: platform)
    monkeypatch.setattr(sys, "path", list(sys.path))          # the spec inserts packaging/tools
    monkeypatch.delitem(sys.modules, "windows_ucrt", raising=False)
    exe = {}
    exec(compile(SPEC.read_text(encoding="utf-8"), "redevops-sidecar.spec", "exec"),
         {"Analysis": Analysis, "PYZ": lambda *a, **k: None, "EXE": lambda *a, **k: exe.setdefault("args", a), "SPECPATH": str(ROOT / "packaging"),
          "__name__": "spec"})
    return made["a"], exe["args"]


def test_the_spec_leaves_the_ucrt_out_of_the_arm64_onefile_archive(monkeypatch):
    monkeypatch.delenv("SIDECAR_LAYOUT", raising=False)
    monkeypatch.delenv("SIDECAR_FLAVOUR", raising=False)
    a, exe_args = _exec_spec(monkeypatch, "win-arm64", UCRT + KEEP)
    assert [e[0] for e in a.binaries] == KEEP
    assert exe_args[2] is a.binaries                          # EXE(pyz, a.scripts, a.binaries, ...) gets the filtered list


def test_the_spec_keeps_the_x64_archive_as_it_was(monkeypatch):
    monkeypatch.delenv("SIDECAR_LAYOUT", raising=False)
    monkeypatch.delenv("SIDECAR_FLAVOUR", raising=False)
    a, _ = _exec_spec(monkeypatch, "win-amd64", UCRT + KEEP)
    assert [e[0] for e in a.binaries] == UCRT + KEEP
