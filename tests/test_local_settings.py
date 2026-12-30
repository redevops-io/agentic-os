"""Settings of the installed app for the one person at it (UIA-08), the folders allowed in the Store build's window (UIA-04), and the page a
browser gets for an address that is not one of the app's pages (UIA-22).

The Members, Security and Retention tabs said only "Managed by the operator of this deployment" on a single-person Mac app, where the
person is the operator. They now come from what the app's own process can see, and Retention's clear controls really delete.
"""
from __future__ import annotations

import os

import pytest

from agentic_os import desktop_folder_grants as dfg
from agentic_os.local_capability import _is_navigation
from tests._desktop_world import DesktopWorld


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
    from agentic_os.projects import local_settings
    monkeypatch.setattr(local_settings, "_process_sandboxed", lambda: False)
    dash = tmp_path / "state" / "authority" / "dashboards"
    dash.mkdir(parents=True)
    return DesktopWorld(tmp_path, monkeypatch, env={"AGENTIC_OS_CAPTURE_DB": str(tmp_path / "state" / "authority" / "capture.db"),
                                                    "AGENTIC_OS_DASHBOARDS_DIR": str(dash)})


def settings(w):
    r = w.get("/api/desktop/settings")
    assert r.status_code == 200, r.text
    return r.json()


def item(s, iid):
    return next((i for i in s["retention"]["items"] if i["id"] == iid), None)


def capture(w, text):
    r = w.post("/api/projects/main/capture", {"content": text, "source": "manual"})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_features_say_the_app_has_settings_and_how_it_is_named(w, monkeypatch):
    f = w.get("/api/desktop").json()
    assert f["settings"] is True and f["folders"] is True and f["app"] == {"name": "Agentic Apps", "store": False}
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    assert w.get("/api/desktop").json()["app"] == {"name": "rAIls Apps", "store": True}


def test_members_is_the_one_person_at_this_computer_and_counts_connected_agents(w):
    s = settings(w)
    m = s["members"]
    assert set(m["person"]) == {"full_name", "login"} and isinstance(m["person"]["login"], str)
    assert m["agents_active"] == 0 and "No agent is connected." in m["sentences"]
    assert "one person: you" in m["sentences"][0] and "nobody can be invited" in m["sentences"][1]
    assert "Managed by the operator" not in str(s)
    w.connect_agent()
    m = settings(w)["members"]
    assert m["agents_active"] == 1 and any(x.startswith("1 agent is connected") for x in m["sentences"])


def test_security_says_what_is_in_force_and_never_a_secret(w, monkeypatch):
    rows = {r["label"]: r for r in settings(w)["security"]["rows"]}
    assert rows["Who can connect"]["value"] == "Only this computer" and "127.0.0.1" in rows["Who can connect"]["detail"]
    assert "works once" in rows["Signing in"]["detail"] and "1 minute" in rows["Signing in"]["detail"] and "24 hours" in rows["Signing in"]["detail"]
    assert "App Sandbox" not in rows and "Access to your files" in rows                 # the default build is not sandboxed and does not say it is
    assert "Keys and passwords" not in rows                                              # the default build keeps no key store: nothing is claimed
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    from agentic_os.projects import local_settings
    monkeypatch.setattr(local_settings, "_process_sandboxed", lambda: True)          # what the kernel says of a sandboxed process
    rows = {r["label"]: r for r in settings(w)["security"]["rows"]}
    assert rows["App Sandbox"]["value"] == "On" and "Folders" in rows["App Sandbox"]["detail"]
    assert rows["Keys and passwords"]["value"] == "Not available"                         # no key arrived from the launcher in this test
    assert rows["Network"]["detail"].startswith("The app contacts no service on its own")


def test_retention_lists_what_is_kept_with_sizes_and_clears_notes_after_a_confirmation(w):
    capture(w, "Remind me to call the bank tomorrow")
    capture(w, "Investigate why the invoice is unpaid")
    s = settings(w)
    notes = item(s, "notes")
    assert notes["count"] == 2 and notes["count_words"] == "2 notes" and notes["bytes"] > 0 and notes["clear"]["here"] is True
    assert item(s, "records")["clear"] is None and "checked later" in item(s, "records")["kept_because"]
    assert item(s, "registrations")["clear"] is None
    assert item(s, "context")["clear"] == {"here": False, "section": "context", "words": "Open Your context, then Remove everything"}
    assert item(s, "agents")["clear"]["section"] == "agents"
    assert s["retention"]["total"]["bytes"] >= notes["bytes"]
    # a request that does not repeat the item is refused, and nothing is deleted
    assert w.post("/api/desktop/settings/clear", {"item": "notes"}).status_code == 422
    assert w.post("/api/desktop/settings/clear", {"item": "notes", "confirm": "records"}).status_code == 422
    assert w.post("/api/desktop/settings/clear", {"item": "records", "confirm": "records"}).status_code == 409
    assert item(settings(w), "notes")["count"] == 2
    r = w.post("/api/desktop/settings/clear", {"item": "notes", "confirm": "notes"})
    assert r.status_code == 200 and r.json()["removed"] == 2 and r.json()["said"] == "Deleted 2 notes and their reminders."
    assert item({"retention": r.json()["retention"]}, "notes")["count"] == 0
    # Today and the intake start again from an empty, usable file: not "your notes were lost"
    today = w.get("/api/projects/main/today").json()
    assert today["captures"]["state"] == "ok" and not [i for i in today["items"] if i.get("kind") == "reminder"]
    assert w.get("/api/projects/main/capture").json() == []
    capture(w, "Remind me to water the plants tomorrow")
    assert item(settings(w), "notes")["count"] == 1


def test_clearing_the_dashboard_history_deletes_the_recorded_figures_only(w):
    store = w.app.state.dashboards.store
    store.record_points("portfolio", [("projects", "main", 1.0, None)])
    s = settings(w)
    assert item(s, "dashboard_history")["count"] == 1
    r = w.post("/api/desktop/settings/clear", {"item": "dashboard_history", "confirm": "dashboard_history"})
    assert r.status_code == 200 and r.json()["removed"] == 1 and store.history_points() == 0


def test_the_routes_need_the_app_session_and_the_clear_needs_csrf(w):
    from fastapi.testclient import TestClient
    anon = TestClient(w.app, base_url=str(w.client.base_url), raise_server_exceptions=False)
    assert anon.get("/api/desktop/settings").status_code == 401
    assert anon.get("/api/desktop/folders").status_code == 401
    assert w.client.post("/api/desktop/settings/clear", json={"item": "notes", "confirm": "notes"}).status_code == 403   # no CSRF header


def test_folders_lists_the_folders_allowed_in_the_store_window_only_in_the_store_build(w, monkeypatch):
    assert w.get("/api/desktop/folders").json() == {"store": False, "granted": [], "app": {"name": "Agentic Apps", "store": False}}
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    d = w.folder("contracts", files={"a.md": "x"})
    monkeypatch.setattr(dfg.GRANTS, "_roots", (os.path.realpath(d),))
    got = w.get("/api/desktop/folders").json()
    assert got["store"] is True and got["granted"] == [os.path.realpath(d)]
    assert "the rAIls Apps window" in got["how"] and "Choose folder" in got["how"]


# ── an address that is not a page (UIA-22) ──────────────────────────────────────────────────────────────────────────
def test_a_navigation_to_an_address_that_is_not_a_page_gets_a_page_not_json(w):
    from fastapi.testclient import TestClient
    tab = TestClient(w.app, base_url=str(w.client.base_url), raise_server_exceptions=False)
    nav = {"Accept": "text/html,application/xhtml+xml", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none", "Sec-Fetch-Dest": "document"}
    r = tab.get("/files", headers=nav)
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    assert "There is no page at this address" in r.text and 'href="/"' in r.text and "files" not in r.text.split("<main>")[1]
    assert "script" not in r.text.lower() and "default-src 'none'" in r.headers["content-security-policy"]
    r = tab.get("/api/nope", headers=nav)
    assert r.status_code == 401 and "This address is not a page" in r.text
    # a page's own request for data (no navigation) still gets the JSON an API caller reads
    r = tab.get("/api/nope", headers={"Accept": "application/json", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 401 and r.json() == {"error": {"code": "auth_required", "message": "a local session is required"}}
    assert tab.post("/files", headers=nav).headers["content-type"] == "application/json"   # never for a request that changes something


def test_navigation_detection():
    assert _is_navigation({"sec-fetch-mode": ["navigate"]})
    assert not _is_navigation({"sec-fetch-mode": ["cors"], "accept": ["text/html"]})
    assert _is_navigation({"accept": ["text/html,*/*"]}) and not _is_navigation({"accept": ["application/json"]}) and not _is_navigation({})


# ── words a person reads (UIA-13, UIA-18, UIA-14) ───────────────────────────────────────────────────────────────────
def test_a_pasted_text_that_is_not_an_exported_application_is_said_in_words_not_field_names(tmp_path, monkeypatch):
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    r = w.post("/api/applications-import/review", {"bundle": {"schema": "x", "name": "Contracts helper"}})
    assert r.status_code == 422
    d = r.json()["detail"]
    assert d["detail"].startswith("Not brought over: this is not an application exported from this app")
    assert "from_tenant" not in d["detail"] and "content_sha256" not in d["detail"] and "from_tenant" in d["technical"]


def test_your_context_in_the_store_build_does_not_show_the_container_path_or_say_your_own_user_folder(w, monkeypatch):
    st = w.get("/api/context/state").json()
    assert st["storage_note"].startswith("Kept in your own user folder") and st["location"]
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    st = w.get("/api/context/state").json()
    assert st["location"] == ""
    assert st["storage_note"] == "Kept on this Mac, in the storage that macOS gives rAIls Apps alone, protected by macOS. It is not encrypted."


def test_the_portfolio_dashboard_does_not_contradict_itself_on_an_empty_installation(w):
    d = w.get("/api/dashboards/portfolio").json()
    assert "(s)" not in d["summary"] and "0 of 0" not in d["summary"]
    assert d["summary"].startswith("No project has reported health data yet; 0 critical or high findings;"), d["summary"]
    notes = {m["id"]: m["note"] for p in d["panels"] for m in p.get("metrics", [])}
    assert "0 of 0" not in notes["healthy"] and notes["healthy"].startswith("No project has reported")
    assert "QA dashboard" not in notes["coverage"] and notes["coverage"] == "No test results have been reported"


def test_security_names_the_key_store_that_actually_holds_the_key_on_each_platform(w, monkeypatch):
    """Settings > Security said "in your macOS Keychain" on every platform (Windows, the Linux deb and AppImage, the snap). It now names the
    store the launcher reported, and the strict snap's confinement (real-build audit of the 0.1.12 snap, SNAP-M2)."""
    from agentic_os import desktop_credentials as dc
    from agentic_os.projects import local_settings
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")                           # a build with a key store
    monkeypatch.setattr(local_settings, "_process_sandboxed", lambda: False)
    want = {"macos-keychain": "macOS Keychain", "windows-credential-manager": "Windows Credential Manager",
            "secret-service": "desktop's keyring (Secret Service)", "key-file": "a file that only your user account can read"}
    for kind, words in want.items():
        monkeypatch.setattr(dc.CREDENTIALS, "_store", object(), raising=False)
        monkeypatch.setattr(type(dc.CREDENTIALS), "available", property(lambda self: True))
        monkeypatch.setattr(dc.CREDENTIALS, "names", lambda: ["model/a"])
        monkeypatch.setattr(dc.CREDENTIALS, "_kind", kind, raising=False)
        row = {r["label"]: r for r in settings(w)["security"]["rows"]}["Keys and passwords"]
        assert words in row["detail"], (kind, row["detail"])
        others = [v for k, v in want.items() if k != kind and v not in words]
        assert not any(o in row["detail"] for o in others), (kind, row["detail"])
        assert row["tone"] == ("warn" if kind == "key-file" else "ok")


def test_a_strict_snap_says_what_it_can_read_its_folder_the_chosen_folders_and_drives_once_allowed(w, monkeypatch):
    """SNAP-B2: the snap reads its own folder, the folders chosen through the desktop's file chooser (portal), and removable drives once
    ``removable-media`` is connected; the row says that, and that the rest of the home folder is not readable."""
    from agentic_os import desktop_credentials as dc
    monkeypatch.setattr(dc, "snap_confined", lambda: True)
    monkeypatch.setenv("SNAP", "/snap/railsapps/x1")
    monkeypatch.setenv("SNAP_NAME", "railsapps")
    monkeypatch.delenv("SNAP_INSTANCE_NAME", raising=False)
    rows = {r["label"]: r for r in settings(w)["security"]["rows"]}
    row = rows["Access to your files"]
    assert row["value"] == "Its own folder and the folders you choose"
    assert "~/snap/railsapps" in row["detail"] and "Folders" in row["detail"] and "file chooser" in row["detail"]
    assert "snap connect railsapps:removable-media" in row["detail"] and "Other folders in your home" in row["detail"]
    assert "only its own folder" not in row["detail"] and "user account's permissions" not in row["detail"]
    monkeypatch.setattr(dc, "snap_confined", lambda: False)
    rows = {r["label"]: r for r in settings(w)["security"]["rows"]}
    assert rows["Access to your files"]["value"] == "Folders you register"


def test_retention_says_where_the_master_key_is_instead_of_nothing_kept_anywhere_else(w, monkeypatch):
    """Settings > Retention said "Nothing is kept anywhere else" although the master key of the encrypted keys is in the OS credential
    store (real-build audit, MI-7). It now names that store, or the key file, and says "anywhere else" only when it is true."""
    from agentic_os import desktop_credentials as dc
    first = settings(w)["retention"]["sentences"][0]                                # no store reported: the key's possible places
    assert "Nothing is kept anywhere else" not in first
    assert "except the key that unlocks the keys you gave it" in first and "Windows Credential Manager" in first
    want = {"macos-keychain": "your macOS Keychain", "windows-credential-manager": "Windows Credential Manager",
            "secret-service": "your desktop's keyring (Secret Service)"}
    for kind in [*want, "key-file"]:
        monkeypatch.setattr(dc.CREDENTIALS, "_store", object(), raising=False)
        monkeypatch.setattr(type(dc.CREDENTIALS), "available", property(lambda self: True))
        monkeypatch.setattr(dc.CREDENTIALS, "names", lambda: ["model/a"])
        monkeypatch.setattr(dc.CREDENTIALS, "_kind", kind, raising=False)
        first = settings(w)["retention"]["sentences"][0]
        if kind == "key-file":
            assert first.endswith("Nothing is kept anywhere else.") and "a file only your user account can read" in first, first
            assert not any(v in first for v in want.values()), first
        else:
            assert f"that key is in {want[kind]}, in an entry that belongs to this app." in first, (kind, first)
            assert "Nothing is kept anywhere else" not in first
            assert not any(v in first for k, v in want.items() if k != kind), (kind, first)
