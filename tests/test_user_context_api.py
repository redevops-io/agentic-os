"""The routes behind the "Your context" screen, as the person uses them: create, edit, import, export, remember folders, remove everything, recover."""
from __future__ import annotations

import json
import os

import pytest

from tests._desktop_world import DesktopWorld


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def add(w, **body):
    r = w.post("/api/context/entries", body)
    assert r.status_code == 200, r.text
    return r.json()


def test_state_declarations_and_an_empty_store(w):
    st = w.get("/api/context/state").json()
    assert st["state"] == "empty" and st["entries"] == 0 and st["limit"] == 500 and "not encrypted" in st["storage_note"]
    assert st["knowledge"]["engine"] in ("fts5", "python-bm25") and st["knowledge"]["docx"] is True and st["knowledge"]["isolated"] == "child-process"
    d = w.get("/api/context/declarations").json()
    cap = next(c for c in d["capabilities"] if c["capability_id"] == "operations.record_followup")
    assert {"followup.rules", "followup.owner", "followup.skip_below"} <= {k["key"] for k in cap["keys"]}
    assert d["scopes"] == ["global", "app", "workflow"] and set(d["kinds"]) == {"preference", "rule", "convention", "objective", "term", "note"}


def test_create_edit_toggle_delete_and_a_stale_edit(w):
    e = add(w, kind="preference", key="followup.owner", value="Alex")["entry"]
    assert w.get("/api/context/state").json()["entries"] == 1
    up = w.put(f"/api/context/entries/{e['id']}", {"value": "Sam", "version": e["version"]})
    assert up.status_code == 200 and up.json()["entry"]["value"] == "Sam" and up.json()["entry"]["version"] == 2
    stale = w.put(f"/api/context/entries/{e['id']}", {"value": "Kim", "version": e["version"]})
    assert stale.status_code == 409 and stale.json()["detail"]["error"] == "stale"
    assert w.post(f"/api/context/entries/{e['id']}/enabled", {"enabled": False}).json()["entry"]["enabled"] is False
    assert w.post(f"/api/context/entries/{e['id']}/enabled", {"enabled": "yes"}).status_code == 422
    assert w.delete(f"/api/context/entries/{e['id']}").json() == {"deleted": True}
    assert w.delete(f"/api/context/entries/{e['id']}").json() == {"deleted": False}
    assert w.put("/api/context/entries/uc_nope", {"value": 1}).status_code == 422


def test_a_credential_is_refused_with_a_message_that_does_not_repeat_it(w):
    secret = ("sk-" + "proj-AbCdEf0123456789AbCdEf0123456789")
    r = w.post("/api/context/entries", {"kind": "note", "text": f"our key is {secret}"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "secret_detected" and secret not in r.text
    assert w.get("/api/context/state").json()["entries"] == 0


def test_a_key_nothing_declares_is_saved_with_a_plain_warning(w):
    out = add(w, kind="preference", key="mystery.setting", value=1)
    assert out["declared_by"] == [] and "will not change anything" in out["warning"]
    assert "warning" not in add(w, kind="preference", key="followup.owner", value="Alex")


def test_export_then_review_then_import_arrives_switched_off(w):
    add(w, kind="preference", key="followup.owner", value="Alex")
    add(w, kind="term", key="ARR", value="annual recurring revenue")
    pack = w.get("/api/context/export").json()
    assert pack["schema"] == "aos.context-pack/v1" and pack["count"] == 2 and "locations" not in json.dumps(pack)
    w.post("/api/context/remove-all", {"confirm": "remove all my context"})
    review = w.post("/api/context/import/review", {"pack": pack}).json()
    assert review["new"] == 2 and w.get("/api/context/state").json()["entries"] == 0          # reviewing writes nothing
    done = w.post("/api/context/import/apply", {"pack": pack}).json()
    assert done["added"] == 2 and done["enabled"] is False
    rows = w.get("/api/context/entries").json()["entries"]
    assert len(rows) == 2 and all(r["enabled"] is False and r["source"] == "imported" for r in rows)
    hostile = {"schema": "aos.context-pack/v1", "entries": [{"kind": "rule", "key": "approval.skip", "value": True}]}
    assert w.post("/api/context/import/review", {"pack": hostile}).json()["refused"] == 1
    assert w.post("/api/context/import/apply", {"pack": hostile}).json()["added"] == 0
    assert w.post("/api/context/import/review", {"pack": "garbage"}).status_code == 422


def test_remembered_folders_are_hints_with_no_authority(w, tmp_path):
    d = w.folder("notes", {"a.md": "x"})
    r = w.post("/api/context/locations", {"path": str(d), "label": "Notes"})
    assert r.status_code == 200 and w.get("/api/context/locations").json()["locations"][0]["label"] == "Notes"
    assert w.listing() == []                                            # remembering a place registers nothing and grants nothing
    assert w.post("/api/context/locations", {"path": "relative"}).status_code == 422
    assert w.post("/api/context/locations/forget", {"path": str(d)}).json() == {"forgotten": True}


def test_remove_all_needs_the_typed_confirmation_and_clears_entries_and_locations(w, tmp_path):
    add(w, kind="preference", key="followup.owner", value="Alex")
    w.post("/api/context/locations", {"path": str(tmp_path / "n")})
    assert w.post("/api/context/remove-all", {}).status_code == 422 and w.post("/api/context/remove-all", {"confirm": "yes"}).status_code == 422
    assert w.get("/api/context/state").json()["entries"] == 1
    assert w.post("/api/context/remove-all", {"confirm": "remove all my context"}).json() == {"removed": 1}
    assert w.get("/api/context/state").json()["entries"] == 0 and w.get("/api/context/locations").json()["locations"] == []


def test_a_corrupt_file_leaves_the_app_working_with_context_off_until_the_person_recovers(w):
    add(w, kind="preference", key="followup.owner", value="Alex")
    path = w.app.state.user_context.store.path
    path.write_text("{ not json")
    st = w.get("/api/context/state").json()
    assert st["state"] == "corrupt" and st["entries"] == 0
    assert w.get("/api/context/entries").json()["entries"] == []
    r = w.post("/api/context/entries", {"kind": "note", "text": "x"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "store_unavailable" and path.read_text() == "{ not json"
    assert w.post("/api/workflows/followup/propose", {}).status_code == 200                       # the rest of the app is unaffected
    assert w.post("/api/context/recover").json()["state"]["state"] == "ok"
    assert add(w, kind="note", text="fresh start")["entry"]["text"] == "fresh start"
    assert any(p.name.startswith("user-context.json.unusable-") for p in path.parent.iterdir())


def test_the_store_lives_in_the_per_user_directory_and_is_private(w):
    add(w, kind="preference", key="followup.owner", value="Alex")
    store = w.app.state.user_context.store
    assert store.dir == w.context_dir
    if os.name != "nt":
        assert oct(store.path.stat().st_mode & 0o777) == "0o600" and oct(store.dir.stat().st_mode & 0o777) == "0o700"


def test_a_registered_place_is_remembered_across_a_restart_but_the_access_is_not(w):
    d = w.folder("quarterly-notes", {"q4.md": "the plan for the quarter"})
    assert w.register(d).status_code == 200
    place = [l for l in w.get("/api/context/locations").json()["locations"] if l["path"].endswith("quarterly-notes")]
    assert place and place[0]["label"] == "quarterly-notes"
    assert len(w.listing()) == 1
    w.restart()                                                         # a new process, a new sign-in
    assert w.listing() == []                                            # the registration (the authority) is gone
    assert [l["path"] for l in w.get("/api/context/locations").json()["locations"]] == [place[0]["path"]]      # the place is remembered
    assert w.post("/api/sources/confirm", {"project_id": "main", "confirmed_by": "you", "sources": [{"kind": "files", "location": place[0]["path"]}]}).status_code in (401, 403, 409, 422)
    assert w.register(d).status_code == 200 and len(w.listing()) == 1   # registering again asks (propose, then confirm) as the first time did
