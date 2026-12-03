"""The amendment-closure modules are part of the frozen sidecar: every submodule of ``agentic_os`` is collected by the spec, none is excluded, they are reached by a STATIC import from ``projects_api`` (the
only place that uses them), and they add no data file and no third-party dependency. When a built sidecar is available (``REDEVOPS_FROZEN_SIDECAR``) the real archive must list them."""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest

from tests.test_sidecar_includes_products import _spec_kwargs

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "agentic_os"
MODS = ("agentic_os.knowledge.amendments", "agentic_os.knowledge.units", "agentic_os.knowledge.dependencies", "agentic_os.knowledge.closure_decision", "agentic_os.knowledge.recompute")


def test_the_spec_collects_the_modules_and_excludes_none():
    a = _spec_kwargs()
    for m in MODS:
        assert m in a["hiddenimports"], m
        assert not any(m == e or m.startswith(e + ".") for e in a["excludes"]), m


def test_projects_api_reaches_them_by_a_static_import():
    tree = ast.parse((PKG / "projects_api.py").read_text(encoding="utf-8"))
    imported = {(n.module, a.name) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module for a in n.names}
    assert ("agentic_os.knowledge", "dependencies") in imported
    dep = ast.parse((PKG / "knowledge" / "dependencies.py").read_text(encoding="utf-8"))
    assert any(isinstance(n, ast.ImportFrom) and n.module == "closure_decision" for n in ast.walk(dep))
    cd = ast.parse((PKG / "knowledge" / "closure_decision.py").read_text(encoding="utf-8"))
    assert any(isinstance(n, ast.ImportFrom) and n.module is None and any(a.name == "amendments" for a in n.names) for n in ast.walk(cd))        # and the decision reaches the extractor by one too


def test_the_modules_use_no_dynamic_import_no_data_file_and_only_the_standard_library_and_the_application():
    std = set(sys.stdlib_module_names)
    for name in ("amendments", "units", "dependencies", "closure_decision"):
        src = (PKG / "knowledge" / f"{name}.py").read_text(encoding="utf-8")
        assert "import importlib" not in src and "__import__(" not in src and "open(" not in src
        names = set()
        for n in ast.walk(ast.parse(src)):
            if isinstance(n, ast.Import):
                names |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                names.add(n.module.split(".")[0])
        assert names - std - {"agentic_os"} == set(), name


@pytest.mark.skipif(not os.environ.get("REDEVOPS_FROZEN_SIDECAR"), reason="needs a built sidecar (REDEVOPS_FROZEN_SIDECAR)")
def test_the_built_sidecar_archive_lists_the_modules():
    sys.path.insert(0, str(ROOT / "packaging"))
    from sbom.archive import ExecutableArchive          # noqa: PLC0415
    names = set(ExecutableArchive(Path(os.environ["REDEVOPS_FROZEN_SIDECAR"])).pyz)
    assert [m for m in MODS if m not in names] == []
