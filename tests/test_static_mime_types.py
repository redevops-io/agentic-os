"""Static files are served when the system's ``mime.types`` files cannot be read (the Mac App Store sandbox), with fixed UI types.

TestFlight build 1.0 (1) showed a blank page: ``GET /`` was 200 but every ``/assets/*`` script and stylesheet was a 500. Starlette's
``FileResponse`` calls ``mimetypes.guess_type``, whose first call runs ``mimetypes.init()``; that reads ``/etc/apache2/mime.types``
(it exists, so ``os.path.isfile`` passes) and the App Sandbox refused the open: ``PermissionError``. ``init()`` keeps no database after
the failure, so every call raised again. These tests stand in for the sandbox with a ``knownfiles`` entry that cannot be read; the
sandboxed run of the real Store build is ``tests/test_mas_sandbox_full_ui.py``.
"""
from __future__ import annotations

import logging
import mimetypes
import os
import stat
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles
from starlette.testclient import TestClient

from agentic_os import mime_types, safe_static
from agentic_os.safe_static import SafeStaticFiles

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def ui(tmp_path):
    d = tmp_path / "ui"
    (d / "assets").mkdir(parents=True)
    (d / "index.html").write_text("<!doctype html><title>x</title><script type=module src=/assets/index-QTk5x2Hp.js></script>")
    (d / "assets" / "index-QTk5x2Hp.js").write_text("export const x = 1;\n")
    (d / "assets" / "index-BNaO1ErR.css").write_text("a{}\n")
    (d / "assets" / "chunk-Lw4QGbeP.mjs").write_text("export {};\n")
    (d / "assets" / "logo.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    (d / "assets" / "f.woff2").write_bytes(b"wOF2")
    return d


@pytest.fixture
def fresh_mimetypes(monkeypatch):
    """A process whose ``mimetypes`` was never initialised, and whose ensure_mime_types() never ran; everything is restored after."""
    for name in ("inited", "_db", "knownfiles", "types_map", "common_types", "suffix_map", "encodings_map"):
        monkeypatch.setattr(mimetypes, name, getattr(mimetypes, name))
    monkeypatch.setattr(mimetypes, "inited", False)
    monkeypatch.setattr(mimetypes, "_db", None)
    monkeypatch.setattr(mime_types, "_DONE", False)
    return monkeypatch


def _unreadable(tmp_path: Path, monkeypatch, body: str = "text/plain js css\n") -> Path:
    """A mime.types file that exists (``os.path.isfile`` is true) and cannot be opened, as in the sandbox."""
    f = tmp_path / "mime.types"
    f.write_text(body)
    os.chmod(f, 0)
    if os.access(f, os.R_OK):                             # root, or Windows (no POSIX modes): refuse the open the way the sandbox does
        real_open = open

        def refuse(file, *a, **k):
            if os.fspath(file) == os.fspath(f):
                raise PermissionError(1, "Operation not permitted", os.fspath(f))
            return real_open(file, *a, **k)
        monkeypatch.setattr(mimetypes, "open", refuse, raising=False)
    return f


@pytest.fixture
def denied(tmp_path, fresh_mimetypes):
    f = _unreadable(tmp_path, fresh_mimetypes)
    fresh_mimetypes.setattr(mimetypes, "knownfiles", [os.fspath(f)])
    yield f
    os.chmod(f, stat.S_IRUSR | stat.S_IWUSR)


def test_the_defect_itself_an_unreadable_mime_types_file_makes_every_static_file_a_500(ui, denied):
    """Negative control, without the fix: Starlette's StaticFiles, and every later guess_type call, fail the same way."""
    plain = Starlette(routes=[Mount("/", StaticFiles(directory=str(ui), html=True))])
    c = TestClient(plain, raise_server_exceptions=False)
    assert c.get("/assets/index-QTk5x2Hp.js").status_code == 500
    assert c.get("/assets/index-BNaO1ErR.css").status_code == 500           # not only the first: init() kept no database
    with pytest.raises(PermissionError):
        mimetypes.guess_type("x.js")


def test_with_the_fix_the_ui_files_are_served_with_their_types(ui, denied, caplog):
    with caplog.at_level(logging.WARNING, logger="agentic_os.mime_types"):
        app = Starlette(routes=[Mount("/", SafeStaticFiles(directory=str(ui), html=True))])
    assert any("mime.types" in r.message and "PermissionError" in r.message for r in caplog.records)
    assert mimetypes.knownfiles == []
    c = TestClient(app, raise_server_exceptions=False)
    for path, ctype in (("/assets/index-QTk5x2Hp.js", "text/javascript"), ("/assets/chunk-Lw4QGbeP.mjs", "text/javascript"),
                        ("/assets/index-BNaO1ErR.css", "text/css"), ("/assets/logo.svg", "image/svg+xml"),
                        ("/assets/f.woff2", "font/woff2"), ("/", "text/html"), ("/index.html", "text/html")):
        r = c.get(path)
        assert r.status_code == 200, (path, r.status_code)
        assert r.headers["content-type"].split(";")[0] == ctype, (path, r.headers["content-type"])


def test_ensure_falls_back_once_and_keeps_pythons_own_table(denied):
    assert mime_types.ensure_mime_types() == "built-in"
    assert mime_types.ensure_mime_types() == "already"
    assert mimetypes.guess_type("a.pdf")[0] == "application/pdf"            # Python's built-in table, not only the UI types
    assert mimetypes.guess_type("a.js")[0] == "text/javascript"
    assert mimetypes.guess_type("a.ico")[0] == "image/vnd.microsoft.icon"
    assert mimetypes.guess_type("a.json")[0] == "application/json"
    assert mimetypes.guess_type("a.png")[0] == "image/png"


def test_a_readable_host_table_still_counts_but_cannot_change_the_ui_types(tmp_path, fresh_mimetypes):
    """A host file (or the Windows registry) that maps .js or .css to text/plain would make the browser refuse the bundle."""
    f = tmp_path / "mime.types"
    f.write_text("text/plain js mjs css\napplication/x-example-test exampletestext\n")
    fresh_mimetypes.setattr(mimetypes, "knownfiles", [os.fspath(f)])
    assert mime_types.ensure_mime_types() == "system"
    assert mimetypes.guess_type("a.exampletestext")[0] == "application/x-example-test"
    assert mimetypes.guess_type("a.js")[0] == "text/javascript"
    assert mimetypes.guess_type("a.mjs")[0] == "text/javascript"
    assert mimetypes.guess_type("a.css")[0] == "text/css"


def test_any_500_from_the_static_files_is_logged_with_its_exception_class(ui, fresh_mimetypes, caplog):
    def boom(self, *a, **k):
        raise PermissionError(1, "Operation not permitted", "/etc/apache2/mime.types")
    app = Starlette(routes=[Mount("/", SafeStaticFiles(directory=str(ui), html=True))])
    fresh_mimetypes.setattr(safe_static.StaticFiles, "file_response", boom)
    with caplog.at_level(logging.ERROR, logger="agentic_os.safe_static"):
        r = TestClient(app, raise_server_exceptions=False).get("/assets/index-QTk5x2Hp.js")
    assert r.status_code == 500
    hits = [r.message for r in caplog.records if "static file response failed" in r.message]
    assert len(hits) == 1 and "PermissionError" in hits[0] and "/assets/index-QTk5x2Hp.js" in hits[0], hits


def test_a_logged_lookup_failure_is_not_logged_twice(ui, fresh_mimetypes, caplog):
    def boom(self, path):
        raise OSError(5, "input/output error")
    app = Starlette(routes=[Mount("/", SafeStaticFiles(directory=str(ui), html=True))])
    fresh_mimetypes.setattr(safe_static.StaticFiles, "lookup_path", boom)
    with caplog.at_level(logging.ERROR, logger="agentic_os.safe_static"):
        assert TestClient(app, raise_server_exceptions=False).get("/index.html").status_code == 500
    msgs = [r.message for r in caplog.records]
    assert sum("static file lookup failed" in m for m in msgs) == 1 and not any("static file response failed" in m for m in msgs), msgs


def test_the_server_entry_makes_the_types_ready_before_it_builds_the_app():
    """Both the frozen sidecar (packaging/sidecar_main.py: ``serve``) and ``agentic-os-projects`` start in projects_entry.main."""
    src = (ROOT / "agentic_os" / "projects_entry.py").read_text(encoding="utf-8")
    body = src.split("def main() -> int:")[1]
    assert body.index("ensure_mime_types()") < body.index("from .projects_api import main as serve")
    assert "from agentic_os.projects_entry import main as serve" in (ROOT / "packaging" / "sidecar_main.py").read_text(encoding="utf-8")
