"""A key that cannot be written is said on screen, never dropped (Windows real-build audit W-2).

The audit: the first keyed Authorize on a Windows machine whose antivirus could not reach its cloud lookup ran its test (the server saw both calls
with the key), then saved nothing: the store's folder was made, no key file appeared, and no words said so. The second Authorize saved. The
write of a new file under such a scan can be held for many seconds, and Windows then refuses the rename of the temporary file (a sharing
violation, PermissionError) after ``files.replace_file``'s one second of retries. That error was not a ContextError: the route answered a bare 500
and the page could only say "The app answered with error 500.", with nothing about the key.

Now a held or refused first write is retried for a few seconds (the scan usually ends), and a write that still fails, or a settings file whose lock
stays held, answers with words that say the key was not kept, that nothing was authorized, and to press Authorize again (the page keeps the typed
key held for that). Nothing is half-saved: no authorization names a key that is not kept. These tests fake the slow and refused first writes on
the key-file store the Windows build uses (its master key is in Credential Manager; the keys are files).
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agentic_os import desktop_credentials as dc
from agentic_os import model_egress as me
from agentic_os.model_egress import ModelEgress
from agentic_os.user_context.model import ContextError

KEY = "sk-test-w2-first-write-0001"
STORE_KEY = bytes(range(7, 39))


class KeyedServer:
    def __init__(self):
        self.calls = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, doc):
                raw = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.calls.append(("GET", self.headers.get("Authorization")))
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self._send(401, {"error": {"message": "missing key"}})
                self._send(200, {"object": "list", "data": [{"id": "m", "object": "model"}]})

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", 0)))
                outer.calls.append(("POST", self.headers.get("Authorization")))
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self._send(401, {"error": {"message": "missing key"}})
                self._send(200, {"choices": [{"message": {"content": "ready"}}]})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def srv():
    s = KeyedServer()
    yield s
    s.close()


def sharing_violation() -> PermissionError:
    e = PermissionError(13, "The process cannot access the file because it is being used by another process")
    e.winerror = 32                                               # ERROR_SHARING_VIOLATION, as an antivirus scan holding the new file gives
    return e


class SlowFirstWrites:
    """The real key-file store, whose first ``fails`` writes wait ``delay`` seconds and are then refused, as a scan that holds the new file."""

    def __init__(self, store, *, fails: int, delay: float = 0.05):
        self.store, self.fails, self.delay, self.attempts = store, fails, delay, 0

    def put(self, **kw):
        self.attempts += 1
        time.sleep(self.delay)
        if self.attempts <= self.fails:
            raise sharing_violation()
        return self.store.put(**kw)

    def __getattr__(self, name):
        return getattr(self.store, name)


@pytest.fixture
def creds(tmp_path):
    c = dc.DesktopCredentials(str(tmp_path / "credentials"))
    assert c.open(STORE_KEY, "windows-credential-manager")
    return c


def slow(creds, fails: int, delay: float = 0.05) -> SlowFirstWrites:
    s = SlowFirstWrites(creds._store, fails=fails, delay=delay)
    creds._store = s
    return s


def key_files(tmp_path: Path):
    return sorted(p.name for p in (tmp_path / "credentials").rglob("*.enc"))


@pytest.fixture(autouse=True)
def quick_retries(monkeypatch):
    monkeypatch.setattr(me, "WRITE_WAITS_S", (0.01, 0.02, 0.04))


def test_a_first_write_held_by_a_scan_is_retried_and_the_key_is_kept(tmp_path, creds, srv):
    s = slow(creds, fails=2)
    eg = ModelEgress(tmp_path / "egress", credentials=creds, in_boundary=lambda u: True)
    a = eg.authorize(srv.url, categories=["question"], key=KEY)
    assert s.attempts == 3 and a.key_stored is True
    assert key_files(tmp_path) == [f"{a.id}.enc"] and eg.list()[0].id == a.id
    assert creds.get(me.credential_name(a.id)) == KEY


def test_a_write_that_stays_refused_says_the_key_was_not_kept_and_saves_nothing(tmp_path, creds, srv):
    s = slow(creds, fails=99)
    eg = ModelEgress(tmp_path / "egress", credentials=creds, in_boundary=lambda u: True)
    with pytest.raises(ContextError) as ei:
        eg.authorize(srv.url, categories=["question"], key=KEY)
    e = ei.value
    assert e.code == "key_not_kept" and s.attempts == 4
    assert "key was not kept" in e.message and "Nothing was authorized" in e.message and "Authorize again" in e.message
    assert "another program" in e.message and KEY not in e.message
    assert eg.list() == [] and key_files(tmp_path) == []


def test_the_browser_route_answers_with_those_words_not_a_bare_500(tmp_path, monkeypatch, creds, srv):
    monkeypatch.setattr(dc, "CREDENTIALS", creds)
    import agentic_os.projects_api as pa
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    from tests._desktop_world import DesktopWorld
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    s = slow(creds, fails=99)
    r = w.post("/api/model-egress", {"url": srv.url, "model": "m", "categories": ["question"], "key": KEY})
    assert [c for c in srv.calls if c[1] == f"Bearer {KEY}"], "the test ran with the key, as in the audit"
    assert r.status_code == 503, r.text
    d = r.json()["detail"]
    assert d["error"] == "key_not_kept" and "Authorize again" in d["detail"] and KEY not in r.text
    assert w.get("/api/model-egress").json()["endpoints"] == []
    s.fails = 0                                                   # the scan ended: Authorize again saves
    r2 = w.post("/api/model-egress", {"url": srv.url, "model": "m", "categories": ["question"], "key": KEY})
    assert r2.status_code == 200 and r2.json()["authorization"]["key_stored"] is True


def test_a_settings_lock_that_stays_held_says_nothing_was_changed(tmp_path, creds, srv, monkeypatch):
    from agentic_os._platform import locks
    eg = ModelEgress(tmp_path / "egress", credentials=creds, in_boundary=lambda u: True)

    def held(*a, **k):
        raise locks.LockTimeout("the lock stayed held for 10 s")
    monkeypatch.setattr(locks, "file_lock", held)
    with pytest.raises(ContextError) as ei:
        eg.authorize(srv.url, categories=["question"], key=KEY)
    assert ei.value.code == "store_busy" and "nothing was changed" in ei.value.message.lower() and key_files(tmp_path) == []


def test_a_slow_first_write_that_succeeds_is_not_cut_short(tmp_path, creds, srv):
    s = slow(creds, fails=0, delay=0.6)                           # longer than replace_file's own retries, shorter than any page wait
    eg = ModelEgress(tmp_path / "egress", credentials=creds, in_boundary=lambda u: True)
    a = eg.authorize(srv.url, categories=["question"], key=KEY)
    assert s.attempts == 1 and a.key_stored and key_files(tmp_path) == [f"{a.id}.enc"]


# ── W-4: an address configured through the environment (an upgrade from 0.1.11) ────────────────────────────────────────────
def env_world(tmp_path, monkeypatch, creds, srv, key_var="REDEVOPS_LLM_API_KEY"):
    monkeypatch.setattr(dc, "CREDENTIALS", creds)
    monkeypatch.setenv("REDEVOPS_LLM_BASE_URL", srv.url + "/v1")
    monkeypatch.setenv("REDEVOPS_LLM_MODEL", "m")
    monkeypatch.setenv(key_var, KEY)
    import agentic_os.projects_api as pa
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    from tests._desktop_world import DesktopWorld
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def test_an_environment_address_names_its_model_and_key_variable_never_the_key(tmp_path, monkeypatch, creds, srv):
    w = env_world(tmp_path, monkeypatch, creds, srv)
    r = w.get("/api/model-egress")
    (e,) = r.json()["environment"]
    assert e["url"] == srv.url and e["model"] == "m" and e["key_env"] == "REDEVOPS_LLM_API_KEY" and KEY not in r.text
    assert e["state"].startswith("configured, not authorized") and "moves a copy of it into this app's encrypted store" in e["key_env_words"]


def test_authorize_moves_the_environment_key_into_the_store_and_says_the_variable_may_be_removed(tmp_path, monkeypatch, creds, srv):
    import os
    w = env_world(tmp_path, monkeypatch, creds, srv)
    r = w.post("/api/model-egress", {"url": srv.url, "model": "m", "categories": ["question"], "key_from_env": "REDEVOPS_LLM_API_KEY"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["authorization"]["key_stored"] is True and KEY not in r.text
    words = body["moved_from_env"]["words"]
    assert "no longer needs REDEVOPS_LLM_API_KEY" in words and "you can remove it if nothing else of yours uses it" in words
    assert "has not changed your environment variables" in words
    assert os.environ["REDEVOPS_LLM_API_KEY"] == KEY                                   # never removed by the app
    assert creds.get(me.credential_name(body["authorization"]["id"])) == KEY
    (e,) = w.get("/api/model-egress").json()["environment"]
    assert e["state"] == "authorized" and "no longer needs the variable REDEVOPS_LLM_API_KEY" in e["key_env_words"]


@pytest.mark.parametrize("over", [{"key_from_env": "PATH"}, {"key_from_env": "OPENAI_API_KEY"}, {"url": "http://127.0.0.1:9"},
                                  {"key": "sk-other"}])
def test_only_the_key_variable_of_that_environment_address_can_be_moved(tmp_path, monkeypatch, creds, srv, over):
    w = env_world(tmp_path, monkeypatch, creds, srv)
    body = {"url": srv.url, "model": "m", "categories": ["question"], "key_from_env": "REDEVOPS_LLM_API_KEY", **over}
    r = w.post("/api/model-egress", body)
    assert r.status_code == 422 and r.json()["detail"]["error"] in ("bad_key_env", "bad_key") and KEY not in r.text
    assert w.get("/api/model-egress").json()["endpoints"] == []


def test_the_older_key_name_of_the_family_is_found_too(tmp_path, monkeypatch, creds, srv):
    monkeypatch.delenv("REDEVOPS_LLM_API_KEY", raising=False)
    w = env_world(tmp_path, monkeypatch, creds, srv, key_var="OPENAI_API_KEY")
    (e,) = w.get("/api/model-egress").json()["environment"]
    assert e["key_env"] == "OPENAI_API_KEY"


def test_a_keyless_placeholder_is_not_skipped_for_another_key_variable(tmp_path, monkeypatch, creds, srv):
    # review of #1262: REDEVOPS_LLM_API_KEY=EMPTY marks a keyless server; an OPENAI_API_KEY set for other tools is never offered to it
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-key-of-other-tools")
    w = env_world(tmp_path, monkeypatch, creds, srv)
    monkeypatch.setenv("REDEVOPS_LLM_API_KEY", "EMPTY")
    (e,) = w.get("/api/model-egress").json()["environment"]
    assert e["key_env"] == "" and "key_env_words" not in e
    r = w.post("/api/model-egress", {"url": srv.url, "model": "m", "categories": ["question"], "key_from_env": "OPENAI_API_KEY"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_key_env"
    assert not [c for c in srv.calls if c[1] and "sk-real-key-of-other-tools" in c[1]]


def test_a_held_settings_file_is_retried_then_said_never_a_bare_500(tmp_path, creds, srv, monkeypatch):
    eg = ModelEgress(tmp_path / "egress", credentials=creds, in_boundary=lambda u: True)
    real, tries = eg._write, []

    def held_write(rows):
        tries.append(1)
        raise sharing_violation()
    monkeypatch.setattr(eg, "_write", held_write)
    with pytest.raises(ContextError) as ei:
        eg.authorize(srv.url, categories=["question"], key=KEY)
    assert ei.value.code == "settings_not_saved" and len(tries) == 4 and "Authorize again" in ei.value.message
    assert key_files(tmp_path) == []                             # the key written first was taken back
    monkeypatch.setattr(eg, "_write", real)
    assert eg.authorize(srv.url, categories=["question"], key=KEY).key_stored


def test_a_posix_permission_problem_is_not_waited_for_and_not_blamed_on_a_scan(tmp_path, creds, srv):
    s = slow(creds, fails=0)
    def refused(**kw):
        s.attempts += 1
        raise PermissionError(13, "Permission denied")
    s.put = refused
    eg = ModelEgress(tmp_path / "egress", credentials=creds, in_boundary=lambda u: True)
    with pytest.raises(ContextError) as ei:
        eg.authorize(srv.url, categories=["question"], key=KEY)
    assert s.attempts == 1 and "could not be written" in ei.value.message and "antivirus" not in ei.value.message


def test_a_key_from_env_that_is_not_a_name_is_refused(tmp_path, monkeypatch, creds, srv):
    w = env_world(tmp_path, monkeypatch, creds, srv)
    r = w.post("/api/model-egress", {"url": srv.url, "model": "m", "categories": ["question"], "key_from_env": True})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "bad_key_env"


def test_a_held_settings_file_on_revoke_is_retried_then_said_and_nothing_is_revoked(tmp_path, monkeypatch, creds, srv):
    monkeypatch.setattr(dc, "CREDENTIALS", creds)
    import agentic_os.projects_api as pa
    monkeypatch.setattr(pa, "_SIDEKICK", None)
    monkeypatch.setattr(pa, "_SIDEKICK_TRIED", False)
    from tests._desktop_world import DesktopWorld
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    a = w.post("/api/model-egress", {"url": srv.url, "model": "m", "categories": ["question"], "key": KEY}).json()["authorization"]
    eg = w.app.state.user_context.egress
    tries = []

    def held_write(rows):
        tries.append(1)
        raise sharing_violation()
    monkeypatch.setattr(eg, "_write", held_write)
    r = w.delete(f"/api/model-egress/{a['id']}")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "settings_not_saved" and len(tries) == 4
    assert "Nothing was revoked" in r.json()["detail"]["detail"] and "Revoke again" in r.json()["detail"]["detail"]
    assert key_files(tmp_path) == [f"{a['id']}.enc"]                    # the key is still kept for the address that is still authorized
