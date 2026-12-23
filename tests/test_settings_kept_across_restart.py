"""Settings › Notifications are kept after a restart and an upgrade (DMG audit MJ-2, snap SNAP-m4).

"Notify me when something needs me" and the quiet hours were held only by the running process, so every quit, restart and upgrade put them
back to the defaults, and the page did not say so. They are now saved in the app's own per-user file, the durable intake beside the person's
notes (``$AGENTIC_OS_CAPTURE_DB``, which the packaged sidecar always sets: agentic_os/desktop_profile.py), and read back from it.

The acceptance test changes the settings through the app's own route, starts the runtime again (a new app over the same files, and a new
Python process), and reads them back. A file made by 0.1.11, which has no table for them, is opened, gets one, and keeps its notes; until
the person changes a setting, the defaults apply. A change that cannot be saved is refused and nothing changes.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from zoneinfo import ZoneInfo

import pytest

from agentic_os.capture import CaptureStore, CaptureStoreError
from agentic_os.today import DEFAULT_PREFS, Today, TodayError
from tests._desktop_world import DesktopWorld

PREFS = "/api/projects/main/today/notification-prefs"
NOTES = "/api/projects/main/today/notifications"
CHANGED = {"enabled": False, "quiet_start": 22, "quiet_end": 7, "tz_offset_minutes": -300}


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)
    (tmp_path / "state" / "authority").mkdir(parents=True)              # made by the packaged sidecar at start (agentic_os/desktop_profile.py)
    return DesktopWorld(tmp_path, monkeypatch, env={"AGENTIC_OS_CAPTURE_DB": str(tmp_path / "state" / "authority" / "capture.db")})


def prefs(w) -> dict:
    r = w.get(NOTES)
    assert r.status_code == 200, r.text
    return r.json()["prefs"]


def test_notification_settings_are_kept_after_the_app_restarts(w):
    assert prefs(w) == DEFAULT_PREFS                                     # a first start: nothing was saved, the defaults apply
    r = w.put(PREFS, {"enabled": False, "quiet_start": 22, "quiet_end": 7, "tz_offset_minutes": -300})
    assert r.status_code == 200, r.text
    assert r.json() == CHANGED
    w.restart()                                                          # a new app, gate and sign-in over the same per-user files
    assert prefs(w) == CHANGED
    r = w.put(PREFS, {"enabled": True, "tz_offset_minutes": -300})       # one setting changed: the others stay as they were saved
    assert r.status_code == 200, r.text
    w.restart()
    assert prefs(w) == {**CHANGED, "enabled": True}
    assert w.put(PREFS, {"clear_quiet": True, "tz_offset_minutes": -300}).status_code == 200
    w.restart()
    assert prefs(w) == {**CHANGED, "enabled": True, "quiet_start": None, "quiet_end": None}


_READER = textwrap.dedent("""
    import json, sys
    from fastapi.testclient import TestClient
    from agentic_os.local_capability import LocalCapability
    from agentic_os.projects_api import LiveProjectionProvider, create_app
    cap = LocalCapability(port=8787)
    c = TestClient(create_app(LiveProjectionProvider(), capability=cap), base_url="http://127.0.0.1:8787")
    j = c.post("/api/local/session", json={"code": cap.issue_launch_code()}).json()
    c.headers["X-Agentic-Session"] = j["session_token"]
    r = c.get("/api/projects/main/today/notifications")
    print(json.dumps({"status": r.status_code, "prefs": r.json().get("prefs")}))
""")


def test_notification_settings_are_read_back_by_a_new_process(w):
    """The runtime started again as a new Python process (no module state shared with the one that saved them)."""
    assert w.put(PREFS, CHANGED).status_code == 200
    env = {k: v for k, v in os.environ.items()}
    out = subprocess.run([sys.executable, "-c", _READER], env=env, capture_output=True, text=True, timeout=180,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert out.returncode == 0, out.stderr[-2000:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {"status": 200, "prefs": CHANGED}


def test_a_file_from_0_1_11_is_kept_and_starts_with_the_defaults(tmp_path):
    """0.1.11's capture.db has only the notes table. It is opened as it is: the notes stay, the settings table is added, nothing is saved
    for the settings until the person changes one, and an empty notes table is still a first start (no ``.used`` marker from a setting)."""
    path = str(tmp_path / "capture.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE captures (tenant TEXT NOT NULL, project TEXT NOT NULL, id TEXT NOT NULL, actor TEXT NOT NULL, "
               "updated REAL NOT NULL, doc TEXT NOT NULL, PRIMARY KEY (tenant, project, id))")
    db.commit()
    db.close()
    store = CaptureStore(path)
    assert store.load_prefs("t", "p") is None
    t = Today(tenant="t", project="p", sample_cases=False)
    t.capture_store = store
    assert t.notifications()["prefs"] == DEFAULT_PREFS
    t.set_notification_prefs(enabled=False)
    assert not os.path.exists(store.used_marker) and not store.lost()
    again = Today(tenant="t", project="p", sample_cases=False)
    again.capture_store = CaptureStore(path)
    assert again.notifications()["prefs"]["enabled"] is False
    other = Today(tenant="t", project="another", sample_cases=False)     # kept per tenant and project, like the notes
    other.capture_store = CaptureStore(path)
    assert other.notifications()["prefs"] == DEFAULT_PREFS


def test_clearing_the_notes_keeps_the_settings(tmp_path):
    path = str(tmp_path / "capture.db")
    store = CaptureStore(path)
    t = Today(tenant="t", project="p", sample_cases=False)
    t.capture_store = store
    t.set_notification_prefs(quiet_start=21, quiet_end=6)
    t.intake.capture("Remind me to call the bank tomorrow", tz="UTC")
    assert store.clear_all() == 1
    again = Today(tenant="t", project="p", sample_cases=False)
    again.capture_store = CaptureStore(path)
    assert (again.notifications()["prefs"]["quiet_start"], again.notifications()["prefs"]["quiet_end"]) == (21, 6)


def test_a_change_that_cannot_be_saved_is_refused_and_nothing_changes(tmp_path, monkeypatch):
    store = CaptureStore(str(tmp_path / "capture.db"))
    t = Today(tenant="t", project="p", sample_cases=False)
    t.capture_store = store

    def full(self, *a, **k):
        raise CaptureStoreError("the disk is full")
    monkeypatch.setattr(CaptureStore, "save_prefs", full)
    with pytest.raises(TodayError) as e:
        t.set_notification_prefs(enabled=False)
    assert e.value.status == 503 and "could not be saved, so nothing was changed: the disk is full" in e.value.detail
    assert t.notifications()["prefs"] == DEFAULT_PREFS


def test_saved_settings_that_cannot_be_read_are_not_overwritten(tmp_path, monkeypatch):
    path = str(tmp_path / "capture.db")
    first = Today(tenant="t", project="p", sample_cases=False)
    first.capture_store = CaptureStore(path)
    first.set_notification_prefs(enabled=False, quiet_start=22, quiet_end=7)

    def unreadable(self, *a, **k):
        raise CaptureStoreError("another program is holding the file locked")
    with monkeypatch.context() as m:
        m.setattr(CaptureStore, "load_prefs", unreadable)
        t = Today(tenant="t", project="p", sample_cases=False)
        t.capture_store = CaptureStore(path)
        with pytest.raises(TodayError) as e:
            t.set_notification_prefs(tz_offset_minutes=60)                # would have saved the defaults over the person's settings
        assert e.value.status == 503 and "cannot be read" in e.value.detail
        n = t.notifications()                                             # not known: never shown as the defaults, and nothing interrupts
        assert n["prefs_state"] == {"state": "unavailable", "reason": "another program is holding the file locked"}
        assert n["pending"] == []
    assert t.notifications()["prefs"]["quiet_start"] == 22                # read once the file can be read again
    assert CaptureStore(path).load_prefs("t", "p")["enabled"] is False


def test_the_ledger_made_while_the_notes_cannot_be_read_does_not_claim_a_saved_change():
    t = Today(tenant="t", project="p", sample_cases=False)
    t.store_state = {"state": "unavailable", "reason": "the file is damaged or is not a database"}
    with pytest.raises(TodayError) as e:
        t.set_notification_prefs(enabled=False)
    assert e.value.status == 503 and "the file is damaged" in e.value.detail
    n = t.notifications()
    assert n["prefs_state"]["state"] == "unavailable" and "the file is damaged" in n["prefs_state"]["reason"] and n["pending"] == []


def test_settings_that_are_known_say_so(tmp_path):
    t = Today(tenant="t", project="p", sample_cases=False)
    t.capture_store = CaptureStore(str(tmp_path / "capture.db"))
    assert t.notifications()["prefs_state"] == {"state": "ok", "reason": ""}


def test_a_settings_row_that_is_not_a_document_can_be_replaced(tmp_path):
    path = str(tmp_path / "capture.db")
    store = CaptureStore(path)
    store._db.execute("INSERT INTO today_prefs (tenant, project, updated, doc) VALUES ('t','p',0,'not json')")   # noqa: SLF001
    t = Today(tenant="t", project="p", sample_cases=False)
    t.capture_store = store
    assert t.notifications()["prefs"] == DEFAULT_PREFS and t.notifications()["prefs_state"]["state"] == "ok"
    t.set_notification_prefs(enabled=False)
    assert CaptureStore(path).load_prefs("t", "p")["enabled"] is False


def test_a_settings_table_that_could_not_be_made_at_open_is_made_by_the_first_save(tmp_path):
    path = str(tmp_path / "capture.db")
    store = CaptureStore(path)
    store._db.execute("DROP TABLE today_prefs")                                                            # noqa: SLF001
    assert store.load_prefs("t", "p") is None                              # never saved, not "cannot be read"
    store.save_prefs("t", "p", {"enabled": False}, 0.0)
    assert store.load_prefs("t", "p") == {"enabled": False}


def test_a_damaged_settings_row_falls_back_to_the_defaults_value_by_value(tmp_path):
    path = str(tmp_path / "capture.db")
    CaptureStore(path).save_prefs("t", "p", {"enabled": "no", "quiet_start": 25, "quiet_end": 3, "tz_offset_minutes": 60}, 0.0)
    t = Today(tenant="t", project="p", sample_cases=False)
    t.capture_store = CaptureStore(path)
    assert t.notifications()["prefs"] == {**DEFAULT_PREFS, "tz_offset_minutes": 60}


def test_a_settings_table_with_other_columns_is_not_ours_to_change(tmp_path):
    path = str(tmp_path / "capture.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE today_prefs (x TEXT)")
    db.commit()
    db.close()
    with pytest.raises(CaptureStoreError):
        CaptureStore(path)


# ── a reminder 0.1.11 set (MI-9) ────────────────────────────────────────────────────────────────────────
def test_a_reminder_0_1_11_set_in_utc_keeps_its_instant_and_says_it_was_set_in_utc(tmp_path, monkeypatch):
    """0.1.11 read "on Friday" as Friday 09:00 UTC and said so ("Reminder set for Fri, 25 Dec 2026 09:00 UTC"); it kept no zone. That
    instant is when the reminder comes due, in 0.1.11 and after the upgrade alike: the upgrade does not move it. It is now shown on the
    person's clock (04:00 EST), with a word that an earlier version set it in UTC, so that a person who meant 09:00 their time can set it
    again. A 0.1.11 reminder for a relative time is not marked."""
    monkeypatch.setenv("TZ", "America/New_York")
    import time as _t
    if not hasattr(_t, "tzset"):
        pytest.skip("the process zone cannot be changed here")
    _t.tzset()
    try:
        path = str(tmp_path / "capture.db")
        due = dt.datetime(2026, 12, 25, 9, 0, tzinfo=dt.timezone.utc).timestamp()
        rel = dt.datetime(2026, 12, 23, 14, 7, 31, tzinfo=dt.timezone.utc).timestamp()
        now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()

        def doc(cid, text, when):                                            # the shape 0.1.11 saved (no "tz" in the classification)
            return {"id": cid, "tenant_id": "t", "actor_id": "owner:local", "source": "manual", "content": text, "captured_at": now - 60,
                    "observed_at": now - 60, "dedup_key": cid, "status": "classified",
                    "classification": {"intent": "reminder", "confidence": 0.9, "due": when, "reminder_text": text, "entities": [],
                                       "topics": [], "reasons": [], "method": "rules (no model)"},
                    "suggested_action": {"kind": "reminder", "due": when}, "question": None, "linked_entity_refs": [],
                    "linked_project_id": None, "linked_mission_id": None, "evidence_refs": [],
                    "routing": {"kind": "reminder", "item_id": "x", "due": when, "in_today_now": False}, "version": 1, "events": []}
        store = CaptureStore(path)
        store.save("t", "p", doc("cap-old", "send the Globex quarterly report", due), now - 60)
        store.save("t", "p", doc("cap-rel", "check the oven", rel), now - 60)
        t = Today(tenant="t", project="p", sample_cases=False, clock=lambda: now)
        t.capture_store = CaptureStore(path)
        items = {i["user_title"]: i for i in t.feed()["items"] if i["kind"] == "reminder"}
        old = items["Reminder: send the Globex quarterly report"]
        assert old["deadline"] == due                                        # the same instant as 0.1.11 kept
        assert old["reason"] == ("Reminder for Fri 25 Dec, 04:00 EST. An earlier version of the app set this as 09:00 UTC. "
                                 "If you meant that hour on your own clock, mark it done and set it again.")
        assert "earlier version" not in items["Reminder: check the oven"]["reason"]
        monkeypatch.setenv("TZ", "Europe/London")                            # a clock that reads as UTC's in winter: nothing to say
        _t.tzset()
        again = Today(tenant="t", project="p", sample_cases=False, clock=lambda: now)
        again.capture_store = CaptureStore(path)
        (old_gmt,) = [i for i in again.feed()["items"] if i["user_title"] == "Reminder: send the Globex quarterly report"]
        assert old_gmt["reason"] == "Reminder for Fri 25 Dec, 09:00 GMT."
        monkeypatch.setenv("TZ", "America/New_York")
        _t.tzset()
        new = t.intake.capture("Remind me to call Jo on Friday", tz="America/New_York")   # made by this version: its zone is kept
        (mine,) = [i for i in t.feed()["items"] if i["user_title"] == "Reminder: call Jo on Friday"]
        assert new["classification"]["tz"] == "America/New_York" and mine["reason"] == "Reminder for Fri 25 Dec, 09:00 EST."
    finally:
        monkeypatch.delenv("TZ", raising=False)
        _t.tzset()
