"""The documents capability report must not import pypdf (black-box B03, build 399fd4c1): on Windows the first import loads cryptography's native
libraries and took about 17 s, which the first /api/context/state, and so the Context view, waited on."""
from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _fake_pypdf(root: Path) -> Path:
    """A stand-in pypdf (version 7.2.0, with its metadata) whose import is recorded, as the real one's import of cryptography would be."""
    pkg = root / "pypdf"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("import sys\nsys.modules['pypdf_was_imported'] = sys\n__version__ = '7.2.0'\n", encoding="utf-8")
    meta = root / "pypdf-7.2.0.dist-info"
    meta.mkdir()
    (meta / "METADATA").write_text("Metadata-Version: 2.1\nName: pypdf\nVersion: 7.2.0\n", encoding="utf-8")
    return root


def _fresh(code: str, extra_path: Path) -> dict:
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": f"{extra_path}{__import__('os').pathsep}{REPO}", "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=120, env=env)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_the_report_says_pdf_is_bundled_without_importing_pypdf(tmp_path):
    r = _fresh("import json, sys\nfrom agentic_os.knowledge import capabilities as c\nr = c.report()\n"
               "print(json.dumps({'pdf': r['pdf'], 'pypdf': r['pypdf'], 'imported': 'pypdf_was_imported' in sys.modules or 'pypdf' in sys.modules,"
               " 'crypto_loaded': any(m == 'cryptography' or m.startswith('cryptography.') for m in sys.modules)}))", _fake_pypdf(tmp_path / "site"))
    assert r == {"pdf": True, "pypdf": "7.2.0", "imported": False, "crypto_loaded": False}, r


def test_with_the_real_pypdf_installed_nothing_of_it_or_cryptography_is_loaded():
    if importlib.util.find_spec("pypdf") is None:                       # CI installs it (test_required_test_dependencies); a bare local venv may not
        return
    r = _fresh("import json, sys\nfrom agentic_os.knowledge import capabilities as c\nr = c.report()\n"
               "print(json.dumps({'pdf': r['pdf'], 'loaded': sorted(m for m in sys.modules if m.split('.')[0] in ('pypdf', 'cryptography'))}))", REPO)
    assert r == {"pdf": True, "loaded": []}, r


def test_an_already_imported_pypdf_gives_its_own_version(monkeypatch):
    from agentic_os.knowledge import capabilities as c

    class Fake:
        __version__ = "9.9.9"
    monkeypatch.setitem(sys.modules, "pypdf", Fake())
    assert c._pypdf_present() == (True, "9.9.9")


def test_pypdf_marked_absent_or_not_found_is_reported_absent(monkeypatch):
    from agentic_os.knowledge import capabilities as c
    monkeypatch.setitem(sys.modules, "pypdf", None)                    # `import pypdf` would raise ImportError
    assert c._pypdf_present() == (False, "")
    assert c.report()["pdf"] is False
    monkeypatch.delitem(sys.modules, "pypdf")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "pypdf" else importlib.machinery.PathFinder.find_spec(name))
    assert c._pypdf_present() == (False, "")


def test_a_frozen_build_without_pypdf_metadata_still_reports_pdf(monkeypatch):
    import importlib.metadata as md
    from agentic_os.knowledge import capabilities as c
    monkeypatch.delitem(sys.modules, "pypdf", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: object() if name == "pypdf" else importlib.machinery.PathFinder.find_spec(name))

    def missing(name):
        raise md.PackageNotFoundError(name)
    monkeypatch.setattr(md, "version", missing)
    assert c._pypdf_present() == (True, "")
