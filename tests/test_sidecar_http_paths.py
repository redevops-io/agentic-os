"""The packaged sidecar over a real socket: the Today detail of an approval, the static files and the paths that cannot name a file.

The sidecar is started as the launcher starts it (``packaging/sidecar_main.py serve``) in a throwaway profile with a small UI directory of its own, the person signs in with
the one-time launch code, and every request is written on the wire as given (``http.client`` sends the path untouched, so ``%2F`` reaches the server as ``%2F``).
"""
from __future__ import annotations

import http.client
import json
from urllib.parse import quote, urlsplit

import pytest

from tests.test_desktop_actions import Desktop, definition, propose

ALL_APPS = ["apps.use", "apps.records.read", "apps.records.write", "apps.install"]


@pytest.fixture(scope="module")
def sidecar(tmp_path_factory):
    ui = tmp_path_factory.mktemp("ui")
    (ui / "assets").mkdir()
    (ui / "index.html").write_text("<!doctype html><html><head><title>t</title></head><body>app</body></html>")
    (ui / "assets" / "index-AbCd1234.js").write_text("console.log('ui')")
    (ui / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    d = Desktop(tmp_path_factory.mktemp("home"))
    d.env["PROJECTS_UI_DIR"] = str(ui)
    d.start()
    try:
        yield d
    finally:
        d.stop()


def raw(d, path, headers=None, method="GET", body=None):
    u = urlsplit(d.url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=20)
    try:
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        return r.status, dict(r.getheaders()), data
    finally:
        c.close()


def person(d, path, **kw):
    return raw(d, path, headers={"x-agentic-session": d.session["x-agentic-session"], **kw.pop("headers", {})}, **kw)


def logtail(d, n=2500):
    """What the sidecar itself said (its stderr), for a failure message."""
    try:
        return "\n--- sidecar log ---\n" + (d.home / f"serve-{d.runs}.log").read_text(errors="replace")[-n:]
    except OSError:
        return ""


def j(data):
    try:
        return json.loads(data)
    except ValueError:
        return None


def test_the_ui_and_its_assets_and_unknown_paths_are_as_they_were(sidecar):
    s, h, b = raw(sidecar, "/")
    assert s == 200 and b"app" in b
    for path in ("/assets/index-AbCd1234.js", "/favicon.ico"):
        s, h, b = person(sidecar, path)
        assert s == 200 and b, path
    s, h, b = person(sidecar, "/assets/index-AbCd1234.js")
    assert "immutable" in h.get("Cache-Control", "") or "immutable" in h.get("cache-control", "")
    s, h, b = person(sidecar, "/api/no-such-thing")
    assert s == 404
    s, h, b = person(sidecar, "/nope.html")
    assert s == 404
    assert raw(sidecar, "/about/")[0] == 200


BAD_PATHS = ["/%2e%2e/%2e%2e/etc/passwd", "/..%2f..%2fsecret", "/assets/..%5c..%5csecret", "/%252e%252e/x", "/C:/Windows/win.ini", "/c%3A%5Cx", "//host/share/x", "/%5c%5chost%5cshare",
             "/a%00b", "/" + "a" * 5000, "/assets/%", "/assets/%zz", "/approval:writes:mission_x", "/approval%3Awrites%2Fmission_x", "/index.html::$DATA", "/assets/index-AbCd1234.js:s",
             "/api/projects/main/today/approval%3Awrites%2Fmission_x", "/api/projects/main/today/approval:writes/mission_x"]


@pytest.mark.parametrize("path", BAD_PATHS)
def test_a_path_that_cannot_name_a_file_is_a_404_on_the_wire(sidecar, path):
    s, h, b = person(sidecar, path)
    assert s == 404, (path[:80], s, b[:200], logtail(sidecar))
    assert b"root:" not in b and b"[fonts]" not in b


@pytest.mark.parametrize("path", BAD_PATHS)
def test_and_the_same_path_without_a_session_is_refused_not_served(sidecar, path):
    s, h, b = raw(sidecar, path)
    assert s in (400, 401, 403, 404), (path, s)


def test_the_detail_of_a_waiting_approval_over_the_wire_is_the_authoritative_card(sidecar):
    d = sidecar
    _agent, token = d.connect("detail test", ALL_APPS)
    asked = propose(d, token, "detail-000001", app_id="detail-app", name="Detail app")
    status, listing = d.person("/api/approvals")
    assert status == 200 and len(listing["waiting"]) == 1
    card = listing["waiting"][0]
    assert card["id"] == asked["request_id"] and card["item_id"] == f"approval:writes:{asked['request_id']}" and "/" not in card["item_id"]
    s, h, b = person(d, "/api/projects/main/today")
    feed = j(b)
    assert s == 200 and feed["counts"]["needs_action"] == 1
    item = feed["items"][0]
    assert card["item_id"] in item["source_refs"]
    for ident in (item["id"], card["item_id"], quote(card["item_id"], safe="")):
        s, h, b = person(d, "/api/projects/main/today/" + (ident if "%" in ident else quote(ident, safe="")))
        got = j(b)
        assert s == 200, (ident, s, b[:200])
        for k in ("ref", "id", "source", "title", "state", "requires_dismissal", "item_id"):
            assert got["approval"][k] == card[k], (ident, k)
    # the old slash form is a plain 404 (it used to reach the static files: a 500 on Windows)
    s, h, b = person(d, "/api/projects/main/today/approval%3Awrites%2F" + asked["request_id"])
    assert s == 404 and j(b) is not None, (s, b[:200], logtail(d))
    # a project this installation does not have, and an unknown item
    assert person(d, "/api/projects/customer-ops/today/" + quote(card["item_id"], safe=""))[0] == 404
    assert person(d, "/api/projects/main/today/approval%3Awrites%3Amission_ffffffffffff")[0] == 404


def test_unauthorized_callers_get_one_answer_for_a_real_id_and_a_made_up_one(sidecar):
    d = sidecar
    _a, token = d.connect("snoop", ["projects.read", "missions.read"])
    status, listing = d.person("/api/approvals")
    real = listing["waiting"][0]["item_id"] if listing["waiting"] else "approval:writes:mission_000000000001"
    fake = "approval:writes:mission_ffffffffffff"
    for who, headers in {"no session": {}, "an agent token": {"Authorization": "Bearer " + token}, "a forged session": {"x-agentic-session": "z" * 43}, "a tenant bearer": {"Authorization": "Bearer requester:acme"}}.items():
        a = raw(d, "/api/projects/main/today/" + quote(real, safe=""), headers=headers)
        b = raw(d, "/api/projects/main/today/" + quote(fake, safe=""), headers=headers)
        assert a[0] in (401, 403) and (a[0], a[2]) == (b[0], b[2]), who
