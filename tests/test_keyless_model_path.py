"""While the credential store is not open, the Models page says so, says what to do, and offers only a way to give a key that works (DMG audit MJ-5).

The audit: with the Keychain refusing (or a cancelled prompt), Settings › Models asked for the NAME of an environment variable, which an app opened
from Finder never receives (and the launcher's allowlist would drop: deploy/launcher/src-tauri/src/sidecar_env.rs), and a 401 then said "Add the
key." on a page that had no key field. Now:

* ``credentials`` says why no key can be kept (desktop_credentials.UNAVAILABLE), what to do (``remedy``, per platform), and whether a named
  variable can reach this app (``env_keys``, with ``env_words``): not in an installed macOS build; in a server, a command, and the Linux and
  Windows builds started from where the variable is set;
* "The server asks for a key" is followed by where a key can be given now, never "Add the key." on a page with no key field;
* an installed build refuses to save an endpoint whose named variable is not set for it (it never would be in that run), with the reason.
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentic_os import desktop_credentials as dc
from agentic_os.model_egress import ADD_KEY, ModelEgress
from agentic_os.user_context.model import ContextError

KEY = "sk-test-keyless-path-0001"


class KeyedServer:
    """An OpenAI-compatible server that answers only with its key (401 without it)."""

    def __init__(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _ok(self) -> bool:
                return self.headers.get("Authorization") == f"Bearer {KEY}"

            def do_GET(self):
                if not self._ok():
                    return self._send(401, {"error": {"message": "missing key"}})
                self._send(200, {"object": "list", "data": [{"id": "m", "object": "model"}]})

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", 0)))
                if not self._ok():
                    return self._send(401, {"error": {"message": "missing key"}})
                self._send(200, {"choices": [{"message": {"content": "ready"}}]})

            def _send(self, code, doc):
                raw = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def srv():
    s = KeyedServer()
    yield s
    s.close()


def egress(tmp_path, *, packaged: bool, store_open: bool = False, env=None):
    creds = dc.DesktopCredentials(root=str(tmp_path / "credentials"))
    if packaged:
        creds.expect_launcher()                                   # an installed app: its launcher hands over the key
    if store_open:
        assert creds.open(bytes(range(1, 33)), "macos-keychain")
    environ = {"AGENTIC_OS_PACKAGED": "1", **(env or {})}         # a server image is a packaged build too: that alone is not a desktop
    return ModelEgress(tmp_path / "egress", environ=environ, credentials=creds, in_boundary=lambda u: True)


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_a_closed_store_says_why_and_what_to_do_on_each_desktop(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    cs = egress(tmp_path, packaged=True).credentials_state()
    assert cs["available"] is False and cs["words"] == dc.UNAVAILABLE
    assert cs["remedy"] == dc.unavailable_remedy(platform) and "Start & open" in cs["remedy"]
    assert cs["env_keys"] is (platform != "darwin")                       # Finder, the Dock and the App Store give an app no shell variables
    if platform == "darwin":
        assert "Always Allow" in cs["remedy"] and "does not receive variables set in a shell" in cs["env_words"]
    else:
        assert "AGENTIC_OS_SIDECAR_ENV" in cs["env_words"]


def test_an_open_store_and_a_server_say_nothing_new(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    opened = egress(tmp_path / "a", packaged=True, store_open=True).credentials_state()
    assert opened["available"] is True and "remedy" not in opened and "env_keys" not in opened
    server = egress(tmp_path / "b", packaged=False).credentials_state()      # a source checkout or a server: no launcher, no keychain to retry
    assert "remedy" not in server and server["env_keys"] is True and "started with" in server["env_words"]


def test_a_key_mismatch_keeps_its_own_words_and_gets_no_second_remedy(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    e = egress(tmp_path, packaged=True)
    e.credentials._mismatch, e.credentials._words = True, dc.KEY_MISMATCH                     # noqa: SLF001
    cs = e.credentials_state()
    assert cs["problem"] == "key_mismatch" and cs["words"] == dc.KEY_MISMATCH and "remedy" not in cs


def test_the_401_on_an_installed_mac_says_why_no_key_can_be_given_and_what_to_do(tmp_path, monkeypatch, srv):
    monkeypatch.setattr(sys, "platform", "darwin")
    e = egress(tmp_path, packaged=True)
    listed = e.list_models(url=srv.url)
    assert listed["ok"] is False and ADD_KEY not in listed["words"]
    assert listed["words"].startswith("The server asks for a key (HTTP 401). This app cannot keep a key right now")
    assert "Always Allow" in listed["words"]
    checked = e.check_before_save(srv.url, model="m")
    assert checked["ok"] is False and ADD_KEY not in checked["words"] and "Always Allow" in checked["words"]


def test_the_401_with_an_open_store_points_at_the_key_field(tmp_path, monkeypatch, srv):
    monkeypatch.setattr(sys, "platform", "darwin")
    e = egress(tmp_path, packaged=True, store_open=True)
    assert e.list_models(url=srv.url)["words"] == "The server asks for a key (HTTP 401). Enter its key in the API key field, then try again."
    assert e.list_models(url=srv.url, key=KEY)["ok"] is True
    a = e.authorize(srv.url, categories=["question"], model="m", key=KEY)
    assert e.test(a.id)["ok"] is True


def test_on_linux_and_windows_a_named_variable_set_for_the_app_works(tmp_path, monkeypatch, srv):
    """The shell-started AppImage, deb or snap, and Windows user variables: the variable reaches the app (and the launcher passes it on), so the
    name is offered and works; a name that is not set is refused with how to set it, never saved as if a key would be sent."""
    monkeypatch.setattr(sys, "platform", "linux")
    e = egress(tmp_path, packaged=True, env={"QA_MODEL_KEY": KEY})
    assert e.list_models(url=srv.url)["words"].startswith("The server asks for a key (HTTP 401). Name the environment variable that holds its key")
    assert e.check_before_save(srv.url, model="m", key_env="QA_MODEL_KEY")["ok"] is True
    a = e.authorize(srv.url, categories=["question"], model="m", key_env="QA_MODEL_KEY")
    assert e.test(a.id)["ok"] is True
    checked = e.check_before_save(srv.url, model="m", key_env="QA_OTHER_KEY")
    assert "No key was sent: the variable QA_OTHER_KEY is not set for this app." in checked["words"]
    with pytest.raises(ContextError) as refused:
        e.authorize(srv.url, categories=["question"], model="m", key_env="QA_OTHER_KEY")
    assert refused.value.code == "key_env_unset" and "AGENTIC_OS_SIDECAR_ENV" in refused.value.message


def test_on_an_installed_mac_a_variable_that_is_not_set_is_refused_with_the_reason(tmp_path, monkeypatch, srv):
    monkeypatch.setattr(sys, "platform", "darwin")
    e = egress(tmp_path, packaged=True)
    with pytest.raises(ContextError) as refused:
        e.authorize(srv.url, categories=["question"], model="m", key_env="QA_MODEL_KEY")
    assert refused.value.code == "key_env_unset"
    assert "not set for this app" in refused.value.message and "does not receive variables set in a shell" in refused.value.message
    assert e.list() == []


def test_a_server_keeps_saving_a_variable_it_will_be_started_with(tmp_path, srv):
    """Not an installed build: a server or command reads the variable at the moment of use, from the environment it is started with."""
    e = egress(tmp_path, packaged=False)
    a = e.authorize(srv.url, categories=["question"], model="m", key_env="LATER_MODEL_KEY")
    assert a.key_env == "LATER_MODEL_KEY"
    assert "the variable LATER_MODEL_KEY is not set for this app" in e.test(a.id)["words"]


def test_a_kept_key_that_cannot_be_read_while_the_store_is_closed_does_not_say_enter_it_again(tmp_path, monkeypatch, srv):
    monkeypatch.setattr(sys, "platform", "darwin")
    first = egress(tmp_path, packaged=True, store_open=True)
    a = first.authorize(srv.url, categories=["question"], model="m", key=KEY)
    closed = egress(tmp_path, packaged=True)                               # the next start: the keychain refused
    out = closed.test(a.id)
    assert out["ok"] is False and "Enter the key again" not in out["words"]
    # the store's reason, then one remedy (B8-01 N-D8)
    assert out["words"] == ("The key kept for this address cannot be read now: " + dc.UNAVAILABLE_REASON + " "
                            + dc.unavailable_remedy("darwin").replace("To keep a key:", "To read the saved key:", 1)) and "Always Allow" in out["words"]
    assert "Enter the key again" not in closed.list_models(auth_id=a.id)["words"]


def test_settings_security_says_the_store_is_closed_and_what_to_do_in_every_installed_build(tmp_path, monkeypatch):
    """Settings › Security said "Not available" only in the Store build; the DMG, Windows and Linux builds said nothing about a closed store."""
    from tests._desktop_world import DesktopWorld
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    from agentic_os.projects import local_settings
    monkeypatch.setattr(local_settings, "_process_sandboxed", lambda: False)
    monkeypatch.setattr(dc.CREDENTIALS, "launcher", True)                 # started by the launcher, and no key arrived
    w = DesktopWorld(tmp_path, monkeypatch)
    rows = {r["label"]: r for r in w.get("/api/desktop/settings").json()["security"]["rows"]}
    row = rows["Keys and passwords"]
    assert row["value"] == "Not available" and dc.unavailable_remedy("darwin") in row["detail"]
    assert row["detail"].endswith("Nothing you entered before is removed: once the store opens again, it is used without being entered again.")
    # a key that arrived and was refused (another key): its own words, never "did not arrive" or "press Start & open"
    monkeypatch.setattr(dc.CREDENTIALS, "_mismatch", True)
    monkeypatch.setattr(dc.CREDENTIALS, "_words", dc.KEY_MISMATCH)
    row = {r["label"]: r for r in w.get("/api/desktop/settings").json()["security"]["rows"]}["Keys and passwords"]
    assert dc.KEY_MISMATCH in row["detail"] and "did not arrive" not in row["detail"] and "Start & open" not in row["detail"]


def test_a_server_image_is_not_a_desktop(tmp_path, monkeypatch, srv):
    """AGENTIC_OS_PACKAGED=1 is set in the server images too: without a launcher handing over a key, no desktop words and no refusal."""
    monkeypatch.setattr(sys, "platform", "linux")
    e = egress(tmp_path, packaged=False)
    cs = e.credentials_state()
    assert "remedy" not in cs and cs["env_keys"] is True and "Start & open" not in cs["env_words"]
    assert e.authorize(srv.url, categories=["question"], model="m", key_env="LATER_KEY").key_env == "LATER_KEY"


def test_the_strict_snap_gets_no_keyring_advice(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(dc, "snap_confined", lambda: True)
    assert dc.unavailable_remedy() == dc.UNAVAILABLE_REMEDY["snap"] and "keyring" not in dc.unavailable_remedy()


def test_the_launchers_model_view_is_pointed_at_its_own_key_field_never_a_variable(tmp_path, monkeypatch, srv):
    """The launcher's Model view has an API key field and no variable name field: its 401 words never ask for a variable."""
    from agentic_os import desktop_model_cli as cli
    monkeypatch.setattr(sys, "platform", "linux")
    creds = dc.DesktopCredentials(root=str(tmp_path / "credentials"))
    eg = ModelEgress(tmp_path / "egress", environ={}, credentials=creds, in_boundary=lambda u: True)
    out = cli.handle({"op": "models", "url": srv.url}, egress=eg, credentials=creds)
    assert out["ok"] is False and "environment variable" not in out["words"] and "cannot keep a key right now" in out["words"]
    creds2 = dc.DesktopCredentials(root=str(tmp_path / "c2"))
    eg2 = ModelEgress(tmp_path / "egress2", environ={}, credentials=creds2, in_boundary=lambda u: True)
    import base64
    out = cli.handle({"op": "models", "url": srv.url, "credentials_key": base64.urlsafe_b64encode(bytes(range(1, 33))).rstrip(b"=").decode()},
                     egress=eg2, credentials=creds2)
    assert out["words"] == "The server asks for a key (HTTP 401). Enter its key in the API key field, then try again."


def test_a_key_handed_over_after_a_keyless_start_opens_the_store_without_a_restart(tmp_path, monkeypatch, srv):
    """Linux audit M1 (B5-03): the keyring was locked at Start (no key record came), the person unlocked it and pressed Start & open again;
    the launcher then sends the key record on the same stdin pipe, and the running app opens its store with it: kept keys work again."""
    import base64
    import json as _json

    from agentic_os import desktop_folder_grants as dfg
    monkeypatch.setattr(sys, "platform", "linux")
    store_key = bytes(range(1, 33))
    first = egress(tmp_path, packaged=True, store_open=True)                  # an earlier run kept a key
    a = first.authorize(srv.url, categories=["question"], model="m", key=KEY)
    creds = dc.DesktopCredentials(root=str(tmp_path / "credentials"))         # this run: started keyless
    creds.expect_launcher()
    running = ModelEgress(tmp_path / "egress", environ={}, credentials=creds, in_boundary=lambda u: True)
    assert running.credentials_state()["available"] is False and running.test(a.id)["ok"] is False
    line = _json.dumps({"credentials_key": base64.urlsafe_b64encode(store_key).rstrip(b"=").decode(),
                        "credentials_store": "secret-service"}).encode() + b"\n"
    chunks = [line, b""]                                                       # the later record, then the launcher's EOF at quit
    dfg.read_records(lambda n: chunks.pop(0), on_line=lambda ln: dc.feed(ln, creds))
    assert running.credentials_state()["available"] is True and running.credentials_state()["store"] == "secret-service"
    assert running.test(a.id)["ok"] is True
