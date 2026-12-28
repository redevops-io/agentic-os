"""The static files answer 404 for a path that cannot name a file, never a 500, and never anything outside the served directory.

Found in the 0.1.9 candidate acceptance: a request no route claimed (``/api/projects/main/today/approval%3Awrites%2Fmission_x``) fell through to Starlette's
``StaticFiles``, which gave the path to the operating system; on Windows a ``:`` in a component is WinError 123 (``OSError``), not caught, so a 500.

Three layers: the path checks and the error handling on their own (every OS, the same answers); the paths through a real server socket on the packaged sidecar;
and the exceptions that must NOT be turned into a 404 (a failure of a valid lookup is a 500 and is logged). tests.yml runs this file natively on Windows too.
"""
from __future__ import annotations

import asyncio
import errno
import http.client
import logging
import os
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from agentic_os import safe_static
from agentic_os.safe_static import SafeStaticFiles, is_path_error, unsafe_request_path

SECRET = "TOP-SECRET-OUTSIDE"


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("static")
    ui = root / "ui"
    (ui / "assets" / "sub").mkdir(parents=True)
    (ui / "index.html").write_text("<!doctype html><title>x</title>")
    (ui / "assets" / "app-12345678.js").write_text("console.log(1)")
    (ui / "assets" / "sub" / "x.css").write_text("a{}")
    (ui / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    (ui / "weird name.txt").write_text("w")
    (root / "secret.txt").write_text(SECRET)
    (root / "outside").mkdir()
    (root / "outside" / "inner.txt").write_text(SECRET)
    linked = False
    try:
        os.symlink(root / "secret.txt", ui / "link.txt")
        os.symlink(root / "outside", ui / "linkdir", target_is_directory=True)
        linked = True
    except (OSError, NotImplementedError):
        pass                                                      # Windows without the privilege: the symlink cases are skipped, the others run
    return root, ui, linked


def asgi_get(app, raw_path: str):
    """What a server hands the app for ``raw_path`` (it decodes it once), without a client that tidies the path first. Exceptions propagate."""
    out = {}

    async def run():
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http", "path": unquote(raw_path), "raw_path": raw_path.encode(),
                 "root_path": "", "query_string": b"", "headers": [(b"host", b"127.0.0.1")], "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 1)}
        sent = []

        given = []

        async def receive():
            if not given:
                given.append(True)
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()          # a client that stays connected: a response that listens for a disconnect waits, it does not spin (it did, on Windows)

        async def send(message):
            sent.append(message)
        await app(scope, receive, send)
        out["status"] = next(m["status"] for m in sent if m["type"] == "http.response.start")
        out["body"] = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    asyncio.run(run())
    return out["status"], out["body"]


def app_for(ui, html=True):
    return Starlette(routes=[Mount("/", SafeStaticFiles(directory=str(ui), html=html), name="ui")])


# ── what is served, unchanged ─────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", ["/", "/index.html", "/assets/app-12345678.js", "/assets/sub/x.css", "/favicon.ico", "/weird%20name.txt", "/assets/sub/"[:-1] + "/x.css"])
def test_ordinary_files_are_served_as_before(tree, path):
    status, body = asgi_get(app_for(tree[1]), path)
    assert status == 200 and body and SECRET.encode() not in body, path


def test_an_unknown_file_is_a_404_as_before(tree):
    for path in ("/nope", "/assets/nope.js", "/api/nope", "/assets/sub/nope/x"):
        assert asgi_get(app_for(tree[1], html=False), path)[0] == 404, path


# ── paths that cannot name a file ─────────────────────────────────────────────────────────────────────────────
NOT_A_FILE = [
    # encoded separators and traversal, single and double encoded
    "/%2e%2e/secret.txt", "/..%2fsecret.txt", "/..%2Fsecret.txt", "/assets/..%2f..%2fsecret.txt", "/assets/%2e%2e%2f%2e%2e%2fsecret.txt", "/assets/../../secret.txt", "/../secret.txt",
    "/%252e%252e/secret.txt", "/..%255csecret.txt", "/assets/%2e%2e/%2e%2e/secret.txt", "/%2e%2e%5csecret.txt", "/..%5csecret.txt", "/assets%5c..%5c..%5csecret.txt",
    "/%2fsecret.txt", "/%2f%2fetc%2fpasswd", "/%5cWindows%5cwin.ini",
    # colons, drive letters, alternate data streams
    "/approval:writes:mission_x", "/approval%3Awrites%2Fmission_x", "/approval%3Awrites%3Amission_x", "/C:/Windows/win.ini", "/c%3A/x", "/C%3A%5CWindows%5Cwin.ini", "/c:/",
    "/assets/app-12345678.js:stream", "/index.html::$DATA", "/assets/C:/x", "/a:b",
    # backslashes, UNC
    "/assets%5capp-12345678.js", "/assets\\app-12345678.js", "//host/share/x", "/%5c%5chost%5cshare%5cx", "/\\\\host\\share", "///etc/passwd",
    # NUL, over-long, malformed encodings, non-UTF-8
    "/a%00b", "/assets/app-12345678.js%00.png", "/%00", "/" + "a" * 5000, "/" + "/".join(["a" * 200] * 20), "/assets/%", "/assets/%zz", "/assets/%2", "/%c0%ae%c0%ae/secret.txt", "/%ff%fe", "/assets/%e0%80%af",
]


@pytest.mark.parametrize("path", NOT_A_FILE)
def test_a_path_that_cannot_name_a_file_is_a_404_never_an_error_and_never_a_file_outside(tree, path):
    status, body = asgi_get(app_for(tree[1]), path)
    assert status == 404 and SECRET.encode() not in body, (path, status)


def test_a_symlink_inside_the_directory_that_points_outside_is_not_served(tree):
    root, ui, linked = tree
    if not linked:
        pytest.skip("this host cannot create symlinks")
    for path in ("/link.txt", "/linkdir/inner.txt", "/linkdir/"):
        status, body = asgi_get(app_for(ui), path)
        assert status == 404 and SECRET.encode() not in body, (path, status)


def test_what_is_resolved_is_always_inside_the_directory(tree):
    root, ui, _ = tree
    files = SafeStaticFiles(directory=str(ui), html=True)
    real = os.path.realpath(ui)
    for path in ("index.html", "assets/app-12345678.js", "assets/sub/x.css", "weird name.txt", "assets", ""):
        full, st = files.lookup_path(path)
        assert st is not None and os.path.commonpath([os.path.realpath(full), real]) == real, path
    for path in NOT_A_FILE:
        raw = unquote(path)
        if unsafe_request_path(raw):
            continue                                     # refused on the request path itself, before any lookup (a backslash is a separator to Windows, so only that layer can tell)
        full, st = files.lookup_path(raw.lstrip("/"))
        assert st is None, path


def test_the_request_path_check_is_the_same_on_every_operating_system():
    for bad in ("/a\x00", "/a\\b", "/../a", "/a/../b", "/c:/x", "/a/b:c", "/" + "x" * 1025, "/approval:writes:x"):
        assert unsafe_request_path(bad), bad
    for good in ("/", "/index.html", "/assets/index-AbC12345.js", "/assets/sub/x.css", "/weird name.txt", "/.well-known/x", "/a.b/c-d_e"):
        assert not unsafe_request_path(good), good


# ── errors: only "this is not a path" is a 404 ────────────────────────────────────────────────────────────────
class WinLike(OSError):
    def __init__(self, winerror, errno_=None):
        super().__init__(errno_, "simulated")
        self.winerror = winerror


@pytest.mark.parametrize("exc", [OSError(errno.EINVAL, "x"), OSError(errno.ENOENT, "x"), OSError(errno.ENOTDIR, "x"), OSError(errno.ENAMETOOLONG, "x"), ValueError("embedded null byte"),
                                 WinLike(123, errno.EINVAL), WinLike(161), WinLike(206), WinLike(267), WinLike(3), WinLike(2)])
def test_the_errors_that_mean_this_is_not_a_path_are_recognised(exc):
    assert is_path_error(exc)


@pytest.mark.parametrize("exc", [OSError(errno.EIO, "disk"), OSError(errno.ENOSPC, "x"), OSError(errno.EMFILE, "x"), PermissionError(errno.EACCES, "x"), WinLike(5, errno.EACCES),
                                 WinLike(32), RuntimeError("boom"), MemoryError(), KeyError("k")])
def test_other_errors_are_not_path_errors(exc):
    assert not is_path_error(exc)


@pytest.mark.parametrize("exc", [OSError(errno.EINVAL, "x"), WinLike(123, errno.EINVAL), WinLike(161), WinLike(206), ValueError("embedded null byte"), OSError(errno.ENAMETOOLONG, "x")])
def test_a_path_error_from_the_lookup_is_a_404(tree, monkeypatch, exc):
    def boom(self, path):
        raise exc
    monkeypatch.setattr(safe_static.StaticFiles, "lookup_path", boom)
    r = TestClient(app_for(tree[1]), raise_server_exceptions=False).get("/anything")
    assert r.status_code == 404


@pytest.mark.parametrize("exc", [OSError(errno.EIO, "disk error"), RuntimeError("boom"), OSError(errno.ENOSPC, "full")])
def test_an_unexpected_error_is_still_a_500_and_is_logged_not_disguised_as_a_404(tree, monkeypatch, caplog, exc):
    def boom(self, path):
        raise exc
    monkeypatch.setattr(safe_static.StaticFiles, "lookup_path", boom)
    with caplog.at_level(logging.ERROR, logger="agentic_os.safe_static"):
        r = TestClient(app_for(tree[1]), raise_server_exceptions=False).get("/index.html")
    assert r.status_code == 500
    assert any("static file lookup failed" in rec.message and type(exc).__name__ in rec.message for rec in caplog.records)


def test_an_error_reading_a_valid_file_is_a_500_not_a_404(tree, monkeypatch):
    real_stat = os.stat

    def bad(path, *a, **k):
        if str(path).endswith("app-12345678.js"):
            raise OSError(errno.EIO, "input/output error")
        return real_stat(path, *a, **k)
    monkeypatch.setattr(os, "stat", bad)
    r = TestClient(app_for(tree[1]), raise_server_exceptions=False).get("/assets/app-12345678.js")
    assert r.status_code == 500


def test_a_file_the_process_may_not_read_keeps_the_answer_it_always_had(tree, monkeypatch):
    def denied(self, path):
        raise PermissionError(errno.EACCES, "denied")
    monkeypatch.setattr(safe_static.StaticFiles, "lookup_path", denied)
    assert TestClient(app_for(tree[1]), raise_server_exceptions=False).get("/index.html").status_code == 401        # Starlette's own answer for a permission error


def test_the_defect_itself_plain_staticfiles_turns_the_operating_systems_refusal_into_a_500(tree, monkeypatch):
    """The negative control: Starlette's own StaticFiles, given what Windows says for ``approval:writes/x`` (WinError 123 is an OSError with EINVAL), is a 500."""
    from fastapi.staticfiles import StaticFiles
    # Inject at the lookup boundary. Windows path normalization can return
    # "missing" before os.stat is ever reached on newer runtimes.
    attempts = []

    def refuse(self, path):
        attempts.append(path)
        raise WinLike(123, errno.EINVAL)

    monkeypatch.setattr(StaticFiles, "lookup_path", refuse)
    plain = Starlette(routes=[Mount("/", StaticFiles(directory=str(tree[1]), html=True))])
    fixed = app_for(tree[1])
    assert TestClient(plain, raise_server_exceptions=False).get("/approval:writes:mission_x").status_code == 500
    assert attempts == ["approval:writes:mission_x"]
    attempts.clear()
    assert TestClient(fixed, raise_server_exceptions=False).get("/approval:writes:mission_x").status_code == 404
    assert attempts == []


def test_the_apps_ui_mount_is_the_safe_static_files_not_starlettes(tree, monkeypatch):
    """The wiring itself: the application's UI mount must be a SafeStaticFiles (a path with a colon on Windows reached Starlette's own StaticFiles and was a 500)."""
    from agentic_os.projects_api import SampleProjectionProvider, create_app
    monkeypatch.setenv("PROJECTS_UI_DIR", str(tree[1]))
    app = create_app(SampleProjectionProvider())
    mount = next(r for r in app.routes if getattr(r, "name", "") == "projects-ui")
    assert isinstance(mount.app, SafeStaticFiles)
    status, _ = asgi_get(app, "/approval%3Awrites%2Fmission_x")
    assert status == 404
