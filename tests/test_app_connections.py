"""Apps -> Connect & verify in the desktop app is real (UIA-03 of the Mac App Store UI audit): the submitted credential is checked with the
app itself, stored through the credential broker only when the app accepted it, kept across restarts, removable, and never echoed.

Every provider here is a FAKE server on the loopback interface. The connector adapters keep their real provider addresses; the test
transport sends each of those requests to the fake instead (``LoopbackTransport``), after the production guard has seen the real
HTTPS address. No real third-party credential or endpoint is used. The credential store is the production EncryptedFileSecretStore with a
random key in a temporary directory (no Keychain).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("redevops_connectors")

from agentic_os import app_connections as ac  # noqa: E402
from agentic_os.secrets import EncryptedFileSecretStore, ProductionCredentialBroker  # noqa: E402

GOOD = "xoxb-1111-loopback-accepted-token"
BAD = "xoxb-2222-loopback-refused-token"
TWENTY_KEY = "twenty-loopback-key-0001"


class Fake:
    """One loopback HTTP server that plays several providers, keyed by the provider host in the first path segment."""

    def __init__(self):
        self.calls = []
        self.accept = {GOOD}
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401 - quiet
                pass

            def _send(self, status, obj):
                body = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                u = urlsplit(self.path)
                auth = self.headers.get("Authorization", "")
                fake.calls.append({"method": "GET", "path": u.path, "auth": auth, "query": parse_qs(u.query)})
                if u.path == "/slack.com/api/auth.test":
                    tok = auth.removeprefix("Bearer ")
                    if tok in fake.accept:
                        return self._send(200, {"ok": True, "team_id": "T0LOOP", "url": "https://loopback-team.slack.example/"})
                    return self._send(200, {"ok": False, "error": "invalid_auth"})
                if u.path == "/api.stripe.com/v1/balance":
                    return self._send(200 if auth == "Bearer sk_test_loopback" else 401, {"livemode": False} if auth == "Bearer sk_test_loopback"
                                      else {"error": {"message": f"Invalid API Key provided: {auth[7:]}", "type": "invalid_request_error"}})
                if u.path == "/rest/companies":
                    return self._send(200 if auth == f"Bearer {TWENTY_KEY}" else 401, {"data": {"companies": []}})
                if u.path == "/rest/opportunities":
                    return self._send(200 if auth == f"Bearer {TWENTY_KEY}" else 401,
                                      {"data": {"opportunities": [{"id": "o1", "name": "Loopback deal", "stage": "WON", "amount": {"amountMicros": 5000000, "currencyCode": "EUR"},
                                                                   "createdAt": "2026-12-01T00:00:00Z", "companyId": "c1"}]}})
                if u.path == "/api/method/frappe.auth.get_logged_user":
                    return self._send(200, {"message": "reader@example.invalid"}) if auth == "token k:s" else self._send(401, {})
                if u.path == "/api/lists":
                    ok = auth == "Basic " + base64.b64encode(b"api:tok").decode()
                    return self._send(200 if ok else 403, {"data": {"results": []}})
                return self._send(404, {"error": "no route"})

            def do_POST(self):
                u = urlsplit(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                fake.calls.append({"method": "POST", "path": u.path, "auth": self.headers.get("Authorization", ""), "body": body})
                if u.path == "/api/auth/login":
                    d = json.loads(body or b"{}")
                    return self._send(200, {"token": "sess"}) if d.get("password") == "pw" else self._send(401, {"message": "bad"})
                return self._send(404, {})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class LoopbackTransport:
    """Sends a request meant for ``https://<provider host>/...`` to the fake on loopback, as ``/<provider host>/...``."""

    def __init__(self, fake: Fake, inner):
        self.fake, self.inner, self.seen = fake, inner, []

    def request(self, method, url, *, headers=None, body=None, timeout=30.0):
        self.seen.append(url)
        u = urlsplit(url)
        target = f"{self.fake.base}/{u.hostname}{u.path}" + (f"?{u.query}" if u.query else "") if u.scheme == "https" else url
        return self.inner.request(method, target, headers=headers, body=body, timeout=timeout)


@pytest.fixture
def fake():
    f = Fake()
    yield f
    f.close()


class Env:
    def __init__(self, tmp: Path, fake: Fake, *, store=True):
        from redevops_connectors import UrllibTransport
        self.tmp, self.fake = tmp, fake
        self.secret_root = tmp / "secrets"
        self.records = tmp / "state" / "app-connections.json"
        self.key = os.urandom(32)
        self.has_store = store
        self.transport = LoopbackTransport(fake, UrllibTransport())

    def credentials(self):
        if not self.has_store:
            return None
        store = EncryptedFileSecretStore(str(self.secret_root), key=self.key)
        return store, ProductionCredentialBroker(store)

    def service(self):
        return ac.build_desktop_connections(records_path=str(self.records), credentials=self.credentials, transport_factory=lambda: self.transport)


@pytest.fixture
def env(tmp_path, fake):
    return Env(tmp_path, fake)


def _files(root: Path):
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


# ── inventory ────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_every_provider_the_plugin_lists_is_either_checked_for_real_or_not_offered():
    from redevops_connectors import SETUP_GUIDES
    offered, not_offered = set(ac.OFFERED_CONNECTORS), set(ac.NOT_OFFERED)
    assert not offered & not_offered
    assert set(SETUP_GUIDES) == offered | not_offered, "a new connector must be classified: a real check here, or a stated reason it is not offered"
    specs = {s.provider for s in ac.connector_specs(lambda: None)}
    assert specs == offered
    for pid in offered:            # each offered one has an adapter whose connect() makes an authenticated call
        assert ac.connector_check(pid, lambda: None) is not None


# ── connect, verify, store ──────────────────────────────────────────────────────────────────────────────────────────────
def test_an_accepted_token_is_checked_with_the_app_then_stored_encrypted_and_listed_as_connected(env, fake):
    svc = env.service()
    out = svc.connect("slack", {"access_token": GOOD})
    assert out["connected"] is True and out["verified"] is True
    assert out["account_ref"] == "T0LOOP"
    assert "Connected to Slack" in out["detail"] and GOOD not in json.dumps(out)
    # the check really went to the app, with the token, over the guarded HTTPS address
    assert env.transport.seen == ["https://slack.com/api/auth.test"]
    assert fake.calls[-1]["auth"] == f"Bearer {GOOD}"
    # stored through the store, encrypted: the file exists and does not contain the token
    files = _files(env.secret_root)
    assert len(files) == 1 and GOOD.encode() not in files[0].read_bytes()
    assert oct(files[0].stat().st_mode & 0o777) == "0o600"
    # the record holds no secret
    rec = env.records.read_text()
    assert GOOD not in rec and json.loads(rec)["apps"]["slack"]["account"] == "T0LOOP"
    assert oct(env.records.stat().st_mode & 0o777) == "0o600"
    row = next(r for r in svc.rows() if r["provider"] == "slack")
    assert row["state"] == "VERIFIED_READ" and row["health"] == "ok" and row["verified"].startswith("Checked with Slack")
    assert row["can_disconnect"] and "Nothing in this version reads from Slack" in row["what_it_does"]
    # the generic note says, before connecting, what a connection does in this version (no app named: the cards are the shipped catalogue)
    info = svc.connect_info()
    assert "What a connection does in this version" in info["connector_note"] and "encrypted on this computer" in info["storage_note"]
    assert GOOD not in json.dumps(svc.rows())


def test_a_refused_token_is_not_stored_and_the_person_is_told_why_in_plain_words(env, fake):
    svc = env.service()
    out = svc.connect("slack", {"access_token": BAD})
    assert out["connected"] is False and out["state"] == "NOT_CONNECTED"
    assert "Slack did not accept the Bot User OAuth Token" in out["detail"] and "invalid_auth" in out["detail"]
    assert "rotation token" in out["detail"]            # the guide's own fix for this error
    assert "Nothing was saved" in out["detail"] and BAD not in out["detail"]
    assert _files(env.secret_root) == [] and not env.records.exists()
    assert next(r for r in svc.rows() if r["provider"] == "slack")["state"] == "NOT_CONNECTED"


def test_a_provider_error_that_echoes_the_key_never_reaches_the_screen(env, fake):
    svc = env.service()
    out = svc.connect("stripe", {"api_key": "sk_test_wrong_loopback_value"})
    assert out["connected"] is False and "sk_test_wrong_loopback_value" not in json.dumps(out)
    assert svc.connect("stripe", {"api_key": "sk_test_loopback"})["connected"] is True


def test_the_connection_survives_a_restart_and_the_key_is_read_back_through_the_broker(env, fake):
    env.service().connect("slack", {"access_token": GOOD})
    again = env.service()                               # a new process: the same records file, the same store
    assert again.has("slack")
    assert again.fields("slack") == {"access_token": GOOD}
    assert next(r for r in again.rows() if r["provider"] == "slack")["state"] == "VERIFIED_READ"


def test_disconnect_deletes_the_stored_key_and_the_record(env, fake):
    svc = env.service()
    svc.connect("slack", {"access_token": GOOD})
    out = svc.disconnect("slack")
    assert out["connected"] is False and "deleted" in out["detail"]
    assert _files(env.secret_root) == []
    assert "slack" not in json.loads(env.records.read_text())["apps"]
    assert env.service().has("slack") is False


def test_the_launcher_and_the_browser_see_each_others_changes_and_never_undo_them(env, fake):
    """Store build 4 audits (NEW-D1, B4-03): the launcher's Apps view and the running app are two processes on one records file. The
    running app read it once: it did not see what the launcher connected or disconnected, and its next save brought back a connection
    the launcher had removed (with no key)."""
    browser = env.service()                              # the running app
    heard = []
    browser.add_listener(heard.append)
    launcher = env.service()                             # the launcher's Apps view, another process
    launcher.connect("slack", {"access_token": GOOD})
    assert browser.has("slack") and "slack" in heard     # seen at once, and the listeners (dashboards) are told
    browser.check("slack")
    launcher_again = env.service()
    launcher_again.disconnect("slack")
    with pytest.raises(ac.ConnectionsError) as gone:     # removed elsewhere: a check here does not bring it back
        browser.check("slack")
    assert gone.value.status == 404
    assert "slack" not in json.loads(env.records.read_text())["apps"] and browser.has("slack") is False
    assert not any(r["provider"] == "slack" and r.get("connected") for r in browser.rows())


def test_check_again_uses_the_stored_key_and_reports_a_revoked_one(env, fake):
    svc = env.service()
    svc.connect("slack", {"access_token": GOOD})
    assert svc.check("slack")["verified"] is True
    fake.accept.clear()                                 # the workspace revoked the token
    out = svc.check("slack")
    assert out["verified"] is False and out["connected"] is True and "did not accept" in out["detail"]
    row = next(r for r in svc.rows() if r["provider"] == "slack")
    assert row["health"] == "bad" and "failed" in row["verified"]


def test_without_a_secure_store_nothing_is_checked_or_saved(tmp_path, fake):
    e = Env(tmp_path, fake, store=False)
    svc = e.service()
    with pytest.raises(ac.ConnectionsError) as ex:
        svc.connect("slack", {"access_token": GOOD})
    assert ex.value.status == 409 and "nothing was checked or saved" in ex.value.text
    assert fake.calls == [] and not e.records.exists()


def test_the_store_build_keeps_app_keys_in_its_own_credential_store(tmp_path, fake, monkeypatch):
    """The Mac App Store build: the key goes into the desktop credential store the launcher opened (a random key here, no Keychain)."""
    from agentic_os import desktop_credentials as dc
    creds = dc.DesktopCredentials(root=str(tmp_path / "credentials"))
    monkeypatch.setattr(dc, "CREDENTIALS", creds)
    monkeypatch.delenv("REDEVOPS_SECRET_BACKEND", raising=False)
    ac.set_credentials_provider(None)
    e = Env(tmp_path, fake)

    def service():
        return ac.build_desktop_connections(records_path=str(e.records), transport_factory=lambda: e.transport)

    assert ac.configured_credentials() is None                      # no key from the launcher yet: nothing is checked or saved
    with pytest.raises(ac.ConnectionsError):
        service().connect("slack", {"access_token": GOOD})
    assert fake.calls == []
    assert creds.open(os.urandom(32))                               # the launcher's stdin record arrives after the server started
    svc = service()
    assert svc.connect("slack", {"access_token": GOOD})["connected"] is True
    assert creds.names() == ["apps/slack"]
    kept = [p for p in _files(tmp_path / "credentials") if p.suffix == ".enc"]          # beside it: the store's key check value
    assert len(kept) == 1 and GOOD.encode() not in kept[0].read_bytes()
    again = service()                                               # a restart with the same Keychain key
    assert again.has("slack") and again.fields("slack") == {"access_token": GOOD}
    assert again.check("slack")["verified"] is True
    assert again.disconnect("slack")["connected"] is False
    assert creds.names() == [] and [p.name for p in _files(tmp_path / "credentials")] == ["key-check"]      # no key, only the check value


def test_a_development_store_is_never_used_for_app_credentials(monkeypatch):
    ac.set_credentials_provider(None)
    for backend in ("", "env", "file"):
        monkeypatch.setenv("REDEVOPS_SECRET_BACKEND", backend)
        assert ac.configured_credentials() is None


@pytest.mark.parametrize("fields, why", [
    ({"api_key": "k", "base_url": "http://192.0.2.10:3000"}, "https://"),         # cleartext to another machine
    ({"api_key": "k", "base_url": "ftp://example.invalid"}, "web address"),
    ({"api_key": "k", "base_url": "https://user:pw@example.invalid"}, "user name"),
])
def test_a_key_is_never_sent_in_clear_to_another_machine(env, fake, fields, why):
    with pytest.raises(ac.ConnectionsError) as ex:
        env.service().connect("whatsapp_waha", fields)
    assert ex.value.status == 422 and why in ex.value.text
    assert fake.calls == []


def test_the_guard_refuses_a_cleartext_address_even_inside_an_adapter():
    class Inner:
        def request(self, *a, **k):
            raise AssertionError("must not be reached")
    with pytest.raises(ac.InsecureAddress):
        ac.GuardedTransport(Inner()).request("GET", "http://192.0.2.10/api")


def test_an_unreachable_app_is_said_plainly(env):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                            # nothing listens there
    out = env.service().connect("whatsapp_waha", {"api_key": "k", "base_url": f"http://127.0.0.1:{port}"})
    assert out["connected"] is False and "could not reach" in out["detail"] and _files(env.secret_root) == []


def test_missing_fields_and_unknown_apps_are_refused_before_anything_is_sent(env, fake):
    svc = env.service()
    with pytest.raises(ac.ConnectionsError) as ex:
        svc.connect("slack", {})
    assert ex.value.status == 422 and "Bot User OAuth Token" in ex.value.text
    with pytest.raises(ac.ConnectionsError) as ex:
        svc.connect("gmail", {"access_token": "x"})
    assert ex.value.status == 404
    with pytest.raises(ac.ConnectionsError):
        svc.connect("slack", {"access_token": "a\nb"})
    assert fake.calls == []


def test_no_secret_reaches_a_log(env, fake, caplog):
    caplog.set_level(logging.DEBUG)
    svc = env.service()
    svc.connect("slack", {"access_token": BAD})
    svc.connect("slack", {"access_token": GOOD})
    svc.check("slack")
    svc.disconnect("slack")
    assert GOOD not in caplog.text and BAD not in caplog.text


# ── business applications feed the dashboards ─────────────────────────────────────────────────────────────────────────
def test_a_connected_business_app_feeds_its_dashboard_and_disconnecting_removes_it(env, fake, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "development")
    monkeypatch.setenv("AGENTIC_OS_DASHBOARDS_DIR", str(tmp_path / "dash"))
    for k in ("AGENTIC_OS_DASHBOARDS", "AGENTIC_OS_DASHBOARDS_DEFAULT_FILE", "TWENTY_BASE_URL", "TWENTY_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    from agentic_os.dashboards.service import DashboardService
    from agentic_os.projects_api import LiveProjectionProvider
    svc = env.service()
    dash = DashboardService(LiveProjectionProvider())
    dash.attach_connections(svc)
    acc = dash.access("local-owner")

    def revenue_hidden():
        return next((e for e in dash.catalog(acc)["not_connected"] if e["id"] == "revenue"), None)

    hidden = revenue_hidden()
    twenty = next(n for n in hidden["needs"] if n["id"] == "twenty")
    assert twenty["connect_app"] == "twenty" and twenty["remedy"].startswith("open Connections, then Apps")
    out = svc.connect("twenty", {"base_url": fake.base, "api_key": TWENTY_KEY})
    assert out["connected"] is True
    assert revenue_hidden() is None
    assert any(d["id"] == "revenue" for d in dash.catalog(acc)["dashboards"])
    client = svc.dashboard_client("twenty")
    assert client.base_url == fake.base and client.api_key == TWENTY_KEY
    svc.disconnect("twenty")
    assert revenue_hidden() is not None


def test_a_bare_status_code_is_said_in_words(env, fake):
    """Build-3 audit: a refused key whose app said only its status code read "(it said: http 401)"."""
    out = env.service().connect("twenty", {"base_url": fake.base, "api_key": "wrong"})
    assert out["connected"] is False and "http 401" not in out["detail"], out["detail"]
    assert "(it said: the key was not accepted, error 401)" in out["detail"], out["detail"]
    assert ac._status_words("http 503") == "the app is not available for now, error 503"
    assert ac._status_words("http 418") == "error 418"
    assert ac._status_words("invalid_auth") == "invalid_auth"


def test_business_checks_use_the_apps_own_authenticated_calls(env, fake):
    svc = env.service()
    assert svc.connect("twenty", {"base_url": fake.base, "api_key": "wrong"})["connected"] is False
    assert svc.connect("erpnext", {"base_url": fake.base, "api_key": "k", "api_secret": "s"})["account_ref"] == "reader@example.invalid"
    assert svc.connect("listmonk", {"base_url": fake.base, "api_user": "api", "api_token": "tok"})["connected"] is True
    assert svc.connect("umami", {"base_url": fake.base, "username": "u", "password": "nope"})["connected"] is False
    assert svc.connect("umami", {"base_url": fake.base, "username": "u", "password": "pw"})["connected"] is True


def test_the_address_is_shown_as_typed_and_only_secrets_are_hidden(env, fake):
    out = env.service().connect("twenty", {"base_url": fake.base, "api_key": TWENTY_KEY})
    assert out["connected"] is True and out["account_ref"] == fake.base and fake.base in out["detail"]
    assert "«hidden»" not in out["detail"] and TWENTY_KEY not in json.dumps(out)


def test_the_store_name_keeps_its_spelling_at_the_start_of_a_sentence(monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    assert ac._Product() == "rAIls Apps"
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION")
    assert ac._Product() == "This app"


def test_the_desktop_dashboards_explainer_has_no_operator_instructions(env, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "development")
    monkeypatch.setenv("AGENTIC_OS_DASHBOARDS_DIR", str(tmp_path / "dash"))
    monkeypatch.setenv("AGENTIC_OS_DASHBOARDS_DEFAULT_FILE", str(tmp_path / "dash" / "dashboards.yaml"))
    from agentic_os.dashboards.service import DashboardService
    from agentic_os.projects_api import LiveProjectionProvider
    dash = DashboardService(LiveProjectionProvider())
    dash.attach_connections(env.service())
    hidden = dash.catalog(dash.access("local-owner"))["not_connected"]
    assert len(hidden) >= 5
    text = json.dumps(hidden)
    for word in ("AGENTIC_OS_PRODUCTS", "POST /api", "dashboards.yaml", "dashboards file", "MISSION_PLANE", "environment", "restart",
                 "PROJECTS_INSPECTION_TARGET", "SIM_RUNS_DIR", "registry", "_API_KEY",
                 # build-3 audit: a dashboard only a separate server product can feed is not listed in the desktop app at all
                 "server product", "ReDevOps", "deployment"):
        assert word not in text, word
    for e in hidden:
        assert e.get("why") and e.get("needs")
        assert any(n.get("can_enable") for n in e["needs"]), e["id"]      # every entry listed can be enabled here
        for n in e["needs"]:
            assert n["remedy"], n
    from agentic_os.dashboards.service import DEFINITIONS, NotFound, parse_filters
    cat = dash.catalog(dash.access("local-owner"))
    listed = {e["id"] for e in hidden} | {d["id"] for d in cat["dashboards"]} | {d["id"] for d in cat["needs_financial_grant"]}
    only_server = {df.id for df in DEFINITIONS if set(df.needs_any) <= {"qa", "qa_ingest", "sentinel", "ai_usage", "sim_runs"}}
    assert only_server == {"qa", "security", "ai_costs", "self_improvement"}, only_server
    assert not listed & only_server, listed & only_server
    for did in only_server:                                   # not served either: asked for directly, it is not a dashboard of this app
        with pytest.raises(NotFound):
            dash.build(did, parse_filters({}, now=time.time()), dash.access("local-owner"))
    # the local owner may report test results to the app: then the QA dashboard is listed and served as before
    dash.store.ingest_qa({"project": "demo", "suite": "unit", "run_id": "r1", "platform": "macos",
                          "results": [{"test_id": "t1", "status": "passed"}]}, by="user:local-owner", now=time.time())
    dash.cache.invalidate()
    cat = dash.catalog(dash.access("local-owner"))
    assert "qa" in {d["id"] for d in cat["dashboards"]}, cat["dashboards"]
    assert dash.build("qa", parse_filters({}, now=time.time()), dash.access("local-owner")) is not None


def test_the_hosted_dashboards_keep_the_operator_remedies(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "development")
    monkeypatch.setenv("AGENTIC_OS_DASHBOARDS_DIR", str(tmp_path / "dash"))
    from agentic_os.dashboards.service import DashboardService
    from agentic_os.projects_api import LiveProjectionProvider
    dash = DashboardService(LiveProjectionProvider())
    text = json.dumps(dash.catalog(dash.access("local-owner"))["not_connected"])
    assert "AGENTIC_OS_PRODUCTS" in text


# ── the HTTP routes behind the desktop gate ──────────────────────────────────────────────────────────────────────────────
def _desktop(tmp_path, monkeypatch, env):
    from fastapi.testclient import TestClient
    from agentic_os.local_capability import LocalCapability
    from agentic_os.projects_api import LiveProjectionProvider, create_app
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENTIC_OS_SOURCES_AUDIT_PATH", str(tmp_path / "audit" / "a.jsonl"))
    monkeypatch.setenv("AGENTIC_OS_DASHBOARDS_DIR", str(tmp_path / "dash"))
    svc = env.service()
    monkeypatch.setattr(ac, "build_desktop_connections", lambda **k: svc)
    cap = LocalCapability(port=8787)
    app = create_app(LiveProjectionProvider(), capability=cap)
    c = TestClient(app, base_url="http://127.0.0.1:8787", raise_server_exceptions=False)
    j = c.post("/api/local/session", json={"code": cap.issue_launch_code()}).json()
    c.headers["X-Agentic-Session"] = j["session_token"]
    c.headers["X-Agentic-CSRF"] = j["csrf_token"]
    return c


def test_the_apps_list_serves_only_shipped_guide_cards_until_an_app_is_connected(env, fake, tmp_path, monkeypatch):
    """The demo-isolation gate (packaging/acceptance/demo_isolation.py) allows a real installation's apps list only the shipped connector catalogue:
    every card that is not connected is exactly its shipped guide. The business applications and the notes are served beside it, naming no connector app."""
    from tests._demo_isolation_support import di
    c = _desktop(tmp_path, monkeypatch, env)
    guides = di.shipped_guide_rows()
    apps = c.get("/api/projects/main/apps").json()
    assert apps and all(di.is_shipped_card(a, guides) for a in apps)
    assert di.catalogue_problems("/api/projects/main/apps", 200, apps, guides) == []
    info = c.get("/api/apps/connect-info").json()
    assert {a["provider"] for a in info["business_apps"]} == {"twenty", "erpnext", "chatwoot", "lago", "umami", "listmonk"}
    named = json.dumps({k: v for k, v in info.items() if k != "business_apps"}).lower()
    assert not [g for g in guides.values() if g["display_name"].lower() in named]
    c.post("/api/apps/slack/connect", json={"fields": {"access_token": GOOD}})
    slack = next(a for a in c.get("/api/projects/main/apps").json() if a["provider"] == "slack")
    assert slack["state"] == "VERIFIED_READ" and not di.is_shipped_card(slack, guides)       # the person's own connection


def test_the_available_list_puts_what_feeds_a_dashboard_first_and_says_what_is_connect_only(env, fake, tmp_path, monkeypatch):
    """Audit TF-5: the applications that feed a dashboard come first; the connectors nothing reads are under an honest heading. The same in
    both editions; the headings name no connector app (the demo-isolation rule above)."""
    from tests._demo_isolation_support import di
    svc = env.service()
    kinds = [r["provider"] for r in svc.rows()]
    business = {"twenty", "erpnext", "chatwoot", "lago", "umami", "listmonk"}
    assert set(kinds[: len(business)]) == business                          # the business applications first
    catalogue = [r["provider"] for r in svc.catalogue_rows()]
    assert catalogue[0] == "postiz" and sorted(catalogue) == sorted(ac.OFFERED_CONNECTORS)   # the one connector a dashboard reads leads
    info = svc.connect_info()
    assert info["groups"]["feeds"]["title"] == "Feeds a dashboard"
    assert info["groups"]["connect_only"]["title"] == "Connect only: nothing in this version reads from it yet"
    assert "do not change" in info["groups"]["connect_only"]["note"]
    guides = di.shipped_guide_rows()
    named = json.dumps(info["groups"]).lower()
    assert not [g for g in guides.values() if g["display_name"].lower() in named]
    # the address field says that an app on this computer is accepted, and it is
    twenty = next(r for r in svc.rows() if r["provider"] == "twenty")
    label = next(f["label"] for f in twenty["credential_fields"] if f["name"] == "base_url")
    assert label == "Address (https://… or http://localhost:PORT)"
    assert not ac.address_problem("http://localhost:3010") and not ac.address_problem("http://127.0.0.1:3010")
    assert ac.address_problem("http://crm.example.com")


def test_the_dashboards_say_where_to_connect_an_app_that_runs_on_this_computer():
    """Audit TF-6: the remedy names the rail's Connections, and an app may run on this computer (for example in Docker)."""
    from agentic_os.dashboards.sources import NOT_CONNECTED, desktop_need
    need = desktop_need("twenty", NOT_CONNECTED, "")
    assert need["remedy"].startswith("open Connections, then Apps, then Available, then Twenty CRM")
    assert "on this computer (for example in Docker) or on a server" in need["remedy"] and "over the internet" not in need["remedy"]
    assert desktop_need("context_sources", NOT_CONNECTED, "")["remedy"].startswith("open Connections, then Data sources, then Add source")


def test_the_sample_provider_keeps_its_sample_apps(env, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from agentic_os.local_capability import LocalCapability
    from agentic_os.projects_api import SampleProjectionProvider, create_app
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "development")
    app = create_app(SampleProjectionProvider(), capability=LocalCapability(port=8787))
    assert app.state.app_connections is None


def test_the_routes_connect_list_check_and_disconnect_for_real(env, fake, tmp_path, monkeypatch):
    c = _desktop(tmp_path, monkeypatch, env)
    apps = c.get("/api/projects/main/apps").json()
    providers = {a["provider"] for a in apps} | {a["provider"] for a in c.get("/api/apps/connect-info").json()["business_apps"]}
    assert {"slack", "stripe", "twenty", "erpnext"} <= providers and not providers & set(ac.NOT_OFFERED)
    r = c.post("/api/apps/slack/connect", json={"fields": {"access_token": BAD}})
    assert r.status_code == 200 and r.json()["connected"] is False
    r = c.post("/api/apps/slack/connect", json={"fields": {"access_token": GOOD}})
    assert r.status_code == 200 and r.json()["connected"] is True
    slack = next(a for a in c.get("/api/projects/main/apps").json() if a["provider"] == "slack")
    assert slack["state"] == "VERIFIED_READ" and GOOD not in json.dumps(slack)
    assert c.post("/api/apps/slack/check").json()["verified"] is True
    assert any("Slack connected" in e["text"] for e in c.get("/api/projects/main/activity").json())
    assert c.post("/api/apps/slack/disconnect").json()["connected"] is False
    assert next(a for a in c.get("/api/projects/main/apps").json() if a["provider"] == "slack")["state"] == "NOT_CONNECTED"
    r = c.post("/api/apps/slack/connect", json={})
    assert r.status_code == 422 and "Fill in" in r.json()["detail"]
    assert c.post("/api/apps/gmail/connect", json={"fields": {"access_token": "x"}}).status_code == 404
    assert c.post("/api/apps/slack/connect/start").status_code == 409          # never the simulated connect


def test_the_routes_need_the_desktop_session(env, fake, tmp_path, monkeypatch):
    c = _desktop(tmp_path, monkeypatch, env)
    del c.headers["X-Agentic-Session"]
    assert c.post("/api/apps/slack/connect", json={"fields": {"access_token": GOOD}}).status_code in (401, 403)
    assert fake.calls == []
