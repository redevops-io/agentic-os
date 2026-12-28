"""The Agents screen says "Connected" only on evidence, and an update never leaves an agent silently broken (release audit SNAP-M1).

The audit: after `snap refresh` 0.1.11 -> 0.1.12, an agent connected under 0.1.11 got "the rAIls app is not running on this machine" while the
app ran, because 0.1.11 had given its client the revision's own folder (~/snap/railsapps/10/...), and the screen still said "Connected", from
the record alone. Now each agent's ``health`` comes from evidence: a request with its token since this run of the app started, its token
file, and whether the paths its client was given still lead to this app. An agent whose settings lead elsewhere is offered the new settings
(same token, same name and permissions); one whose token file is gone is offered Reconnect (a new token in the same file).
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from agentic_os import local_agents as L

REPO = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name == "nt", reason="snap layouts (revision folders and the `current` link) are Linux only")
REL = Path(".local") / "state" / "io.redevops.agentic-apps" / "authority" / "agents"


@pytest.fixture(autouse=True)
def _not_the_store_build(monkeypatch):
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION", raising=False)


class Snap:
    """A user's ~/snap/railsapps with revision folders, the `current` link and the installed revisions' snap.yaml, as snapd lays them out."""

    def __init__(self, tmp: Path, monkeypatch):
        self.home = tmp / "home" / "u" / "snap" / "railsapps"
        self.mount = tmp / "snap-mount"
        monkeypatch.setattr(L, "SNAP_MOUNT", self.mount)

    def install(self, rev: str, version: str) -> None:
        meta = self.mount / "railsapps" / rev / "meta"
        meta.mkdir(parents=True, exist_ok=True)
        (meta / "snap.yaml").write_text(f"name: railsapps\nversion: '{version}'\nconfinement: strict\n")
        if not (self.home / rev).exists():
            (self.home / rev).mkdir(parents=True)
        self._current(rev)

    def refresh(self, old: str, new: str, version: str) -> None:
        """snapd's refresh: the old revision folder is copied to the new one, `current` moves; the old folder stays (retained revision)."""
        shutil.copytree(self.home / old, self.home / new, symlinks=True)
        self.install(new, version)

    def remove_revision(self, rev: str) -> None:
        shutil.rmtree(self.home / rev)
        shutil.rmtree(self.mount / "railsapps" / rev)

    def _current(self, rev: str) -> None:
        cur = self.home / "current"
        if cur.is_symlink():
            cur.unlink()
        os.symlink(rev, cur)

    def env(self, rev: str) -> dict:
        data = self.home / rev
        return {"SNAP": f"/snap/railsapps/{rev}", "SNAP_USER_DATA": str(data), "SNAP_INSTANCE_NAME": "railsapps", "SNAP_NAME": "railsapps",
                "SNAP_REVISION": rev, "AGENTIC_OS_LOCAL_AGENTS_DIR": str(data / REL), "AGENTIC_OS_AUTHORITY_DB": str(data / "authority.db")}

    def store(self, rev: str) -> L.LocalAgentStore:
        return L.LocalAgentStore(self.home / rev / REL)


def _health(store, env, since):
    return {a["id"]: a["health"] for a in L.agents_listing(store, env=env, since=since)}


# ── the audit's case: 0.1.11 in a snap, then a refresh ────────────────────────────────────────────────────────────────────────

@posix_only
def test_snap_m1_an_agent_connected_under_0_1_11_is_told_to_copy_new_settings_after_a_refresh(tmp_path, monkeypatch):
    snap = Snap(tmp_path, monkeypatch)
    snap.install("10", "0.1.11")
    rec, token_path = snap.store("10").connect("qa-agent-0111", grants=["projects.read"], client="claude-desktop")   # 0.1.11 kept no paths
    token = token_path.read_text().strip()
    snap.refresh("10", "12", "0.1.13")
    env = snap.env("12")
    store = snap.store("12")
    assert store.verify(token, touch=False) is not None                                     # the credential itself came across

    started = time.time()
    h = _health(store, env, started)[rec.id]
    assert h["state"] == "needs_settings" and h["action"] == "copy_settings"                # never "connected" from the record alone
    assert "revision 10" in h["detail"] and "not running" in h["detail"] and "keeps its name, permissions and token" in h["detail"]
    settings = json.loads(h["setup"][0]["text"])["mcpServers"]["rails"]
    current = str(snap.home / "current" / REL)
    assert settings["env"]["RAILS_TOKEN_FILE"] == f"{current}/tokens/{rec.id}.token"          # through `current`: survives the next refresh
    assert settings["env"]["RAILS_AGENTS_DIR"] == current
    assert token not in json.dumps(h)                                                       # the settings name the file, never the token
    # what was inferred is kept, so the agent is still flagged after revision 10 and its folder are gone
    kept = next(r for r in store.list() if r.id == rec.id).settings
    assert kept["agents_dir"] == str(snap.home / "10" / REL) and kept["inferred"] == "snap revision 10"
    snap.remove_revision("10")
    assert _health(store, env, started)[rec.id]["state"] == "needs_settings"


@posix_only
def test_snap_m1_the_start_of_the_app_records_the_inferred_paths_before_a_later_refresh_removes_their_evidence(tmp_path, monkeypatch):
    snap = Snap(tmp_path, monkeypatch)
    snap.install("10", "0.1.11")
    rec, _ = snap.store("10").connect("old", grants=["projects.read"])
    snap.refresh("10", "12", "0.1.13")
    assert L.migrate_agent_settings(snap.home / "12" / REL, snap.env("12")) == 1
    assert L.migrate_agent_settings(snap.home / "12" / REL, snap.env("12")) == 0           # once
    snap.refresh("12", "13", "0.1.14")
    snap.remove_revision("10")                                                              # snapd keeps two revisions
    h = _health(snap.store("13"), snap.env("13"), time.time())[rec.id]
    assert h["state"] == "needs_settings" and "revision 10" in h["detail"]
    serve = (REPO / "agentic_os" / "local_serve.py").read_text()
    assert "migrate_agent_settings(agents_dir, dict(env))" in serve


@posix_only
def test_snap_m1_once_the_new_settings_work_the_agent_is_connected_and_stays_so_after_the_next_refresh(tmp_path, monkeypatch):
    snap = Snap(tmp_path, monkeypatch)
    snap.install("10", "0.1.11")
    rec, token_path = snap.store("10").connect("old", grants=["projects.read"])
    token = token_path.read_text().strip()
    snap.refresh("10", "12", "0.1.13")
    store, env = snap.store("12"), snap.env("12")
    started = time.time() - 1
    assert _health(store, env, started)[rec.id]["state"] == "needs_settings"
    assert store.verify(token) is not None                                                  # the client, with the new settings, reached the app
    h = _health(store, env, started)[rec.id]
    assert h["state"] == "connected" and h["last_seen_at"] >= started
    kept = next(r for r in store.list() if r.id == rec.id).settings
    assert kept["token_file"].startswith(str(snap.home / "current") + "/") and "inferred" not in kept
    # the next run, the next refresh: the settings it now has lead here, so it is not flagged; it is not "connected" until it is used
    snap.refresh("12", "13", "0.1.14")
    h = _health(snap.store("13"), snap.env("13"), time.time() + 1)[rec.id]
    assert h["state"] == "not_seen" and "not confirmed" in h["detail"]


@posix_only
def test_an_agent_connected_under_0_1_12_already_had_paths_through_current_and_is_not_flagged(tmp_path, monkeypatch):
    snap = Snap(tmp_path, monkeypatch)
    snap.install("12", "0.1.12")
    rec, _ = snap.store("12").connect("edge", grants=["projects.read"])                    # 0.1.12 handed out `current` but kept no paths
    snap.refresh("12", "13", "0.1.13")
    assert _health(snap.store("13"), snap.env("13"), time.time())[rec.id]["state"] == "not_seen"


@posix_only
def test_an_agent_connected_by_this_build_in_a_snap_keeps_working_across_refreshes(tmp_path, monkeypatch):
    snap = Snap(tmp_path, monkeypatch)
    snap.install("13", "0.1.13")
    made = L.connect_agent("new", grants=["projects.read"], client="generic", env=snap.env("13"))
    rec = next(r for r in snap.store("13").list() if r.id == made["agent"]["id"])
    assert rec.settings["token_file"] == made["token_file"] and rec.settings["token_file"].startswith(str(snap.home / "current") + "/")
    assert "settings" not in made["agent"]                                                  # paths are not part of what a screen lists
    snap.refresh("13", "14", "0.1.14")
    store, env = snap.store("14"), snap.env("14")
    started = time.time()
    assert _health(store, env, started)[rec.id]["state"] == "not_seen"
    assert store.verify(Path(made["token_file"]).read_text().strip()) is not None           # its unchanged settings reach the new revision
    assert _health(store, env, started)[rec.id]["state"] == "connected"


# ── evidence, not records: every build ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def default_env(tmp_path):
    return {"AGENTIC_OS_LOCAL_AGENTS_DIR": str(tmp_path / "agents"), "AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.sqlite")}


def test_connected_only_after_a_request_with_its_token_in_this_run_of_the_app(default_env):
    made = L.connect_agent("deb agent", grants=["projects.read"], env=default_env)
    store = L.LocalAgentStore.from_env(default_env)
    aid, token = made["agent"]["id"], Path(made["token_file"]).read_text().strip()
    started = time.time() - 1
    h = _health(store, default_env, started)[aid]
    assert h["state"] == "not_seen" and h["last_seen_at"] is None
    assert store.verify(token) is not None
    assert _health(store, default_env, started)[aid]["state"] == "connected"
    later = time.time() + 1                                                                 # the app restarted (or was updated) since
    assert _health(store, default_env, later)[aid]["state"] == "not_seen"
    # not running at all (the command line, with no gateway published): nobody is connected, and the screen says why
    h = _health(store, default_env, None)[aid]
    assert h["state"] == "not_seen" and "not running" in h["detail"]


def test_deb_dmg_windows_upgrade_an_agent_recorded_before_paths_were_kept_is_not_flagged(default_env):
    """Every build but the snap kept its agents' files at one place across upgrades, so a record without paths is checked against it."""
    store = L.LocalAgentStore.from_env(default_env)
    rec, token_path = store.connect("kept by the upgrade", grants=["projects.read"])         # as 0.1.11 wrote it: no paths
    raw = json.loads((store.dir / "agents.json").read_text())
    for a in raw["agents"]:
        a.pop("settings", None)
    (store.dir / "agents.json").write_text(json.dumps(raw))
    started = time.time() - 1
    assert _health(store, default_env, started)[rec.id]["state"] == "not_seen"
    store.verify(token_path.read_text().strip())
    assert _health(store, default_env, started)[rec.id]["state"] == "connected"


def test_the_first_request_of_a_run_is_recorded_even_within_a_minute_of_the_last(default_env, monkeypatch):
    store = L.LocalAgentStore.from_env(default_env)
    rec, token_path = store.connect("quick restart", grants=["projects.read"])
    store.verify(token_path.read_text().strip())
    before = next(r for r in store.list() if r.id == rec.id).last_used_at
    monkeypatch.setattr(L, "PROCESS_STARTED_AT", time.time() + 0.01)                        # the app restarted seconds later
    time.sleep(0.02)
    store.verify(token_path.read_text().strip())
    after = next(r for r in store.list() if r.id == rec.id).last_used_at
    assert after > before and after >= L.PROCESS_STARTED_AT


def test_a_removed_token_file_turns_health_to_reconnect_and_reconnect_keeps_the_agent(default_env):
    made = L.connect_agent("lost token", grants=["projects.read", "sources.read"], client="cursor", env=default_env)
    store = L.LocalAgentStore.from_env(default_env)
    aid, path = made["agent"]["id"], Path(made["token_file"])
    old = path.read_text().strip()
    assert store.verify(old) is not None
    started = time.time() - 1
    assert _health(store, default_env, started)[aid]["state"] == "connected"
    path.unlink()
    # its running client read the token as it started: it works until it restarts, and the screen says both (review finding 2)
    h = _health(store, default_env, started)[aid]
    assert h["state"] == "connected" and h["action"] == "reconnect" and "next time its client starts" in h["detail"]
    h = _health(store, default_env, time.time() + 1)[aid]                                  # the next run of the app
    assert h["state"] == "needs_reconnect" and h["action"] == "reconnect" and "token file is missing" in h["detail"]
    started = time.time() + 1

    out = L.reconnect_agent(aid, env=default_env)
    new = path.read_text().strip()
    time.sleep(1.1)
    assert out["reissued"] and out["token_file"] == str(path) and new != old and new not in json.dumps(out)
    assert store.verify(old) is None and store.verify(new, touch=False).id == aid           # same agent, a new token in the same file
    rec = next(r for r in store.list() if r.id == aid)
    assert rec.grants == ("projects.read", "sources.read") and rec.name == "lost token" and rec.client == "cursor"
    assert out["health"]["state"] == "not_seen" and out["setup"]
    # the earlier request of this run was made with the old token: it is no evidence for the new one (seen in the VM run)
    assert _health(store, default_env, started)[aid]["state"] == "not_seen"
    store.verify(new)
    assert _health(store, default_env, started)[aid]["state"] == "connected"
    with pytest.raises(L.LocalAgentError, match="token file is in place"):
        L.reconnect_agent(aid, env=default_env)                                             # a working client is never cut off
    with pytest.raises(L.LocalAgentError):
        L.reconnect_agent("agent-000000000000", env=default_env)


def test_a_helper_that_is_gone_means_new_settings(tmp_path, monkeypatch, default_env):
    h = tmp_path / "Volumes-copy" / "rails-mcp"
    h.parent.mkdir(parents=True)
    h.write_bytes(b"\x7fELF helper")
    monkeypatch.setattr(L, "helper_path", lambda env=None: h)
    made = L.connect_agent("moved app", grants=["projects.read"], env=default_env)
    store = L.LocalAgentStore.from_env(default_env)
    assert next(r for r in store.list() if r.id == made["agent"]["id"]).settings["command"] == str(h)
    moved = tmp_path / "Applications" / "rails-mcp"
    moved.parent.mkdir()
    h.rename(moved)
    monkeypatch.setattr(L, "helper_path", lambda env=None: moved)
    got = _health(store, default_env, time.time())[made["agent"]["id"]]
    assert got["state"] == "needs_settings" and "no longer there, so the client cannot start it" in got["detail"]
    assert json.loads(got["setup"][0]["text"])["mcpServers"]["rails"]["command"] == str(moved)


def test_the_store_build_checks_its_helper_and_its_use_but_has_no_token_file(tmp_path, monkeypatch, default_env):
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    from agentic_os.distribution import is_mac_app_store
    if not is_mac_app_store():
        pytest.skip("this checkout names the Store build differently")
    h = tmp_path / "rAIls Apps.app" / "Contents" / "MacOS" / "rails-mcp"
    h.parent.mkdir(parents=True)
    h.write_bytes(b"helper")
    monkeypatch.setattr(L, "helper_path", lambda env=None: h)
    made = L.connect_agent("store agent", grants=["projects.read"], env=default_env)
    store = L.LocalAgentStore.from_env(default_env)
    started = time.time() - 1
    assert _health(store, default_env, started)[made["agent"]["id"]]["state"] == "not_seen"
    store.verify(made["token"])
    assert _health(store, default_env, started)[made["agent"]["id"]]["state"] == "connected"
    h.unlink()
    got = _health(store, default_env, started)[made["agent"]["id"]]
    assert got["state"] == "connected"                                                      # it works now: the evidence wins
    got = _health(store, default_env, time.time() + 1)[made["agent"]["id"]]
    assert got["state"] == "needs_settings" and got["action"] == "connect_again" and "setup" not in got


def test_revoked_agents_say_so(default_env):
    store = L.LocalAgentStore.from_env(default_env)
    rec, _ = store.connect("gone", grants=["projects.read"])
    store.revoke(rec.id)
    assert _health(store, default_env, time.time())[rec.id]["state"] == "revoked"


# ── the routes and the command line the screens use ────────────────────────────────────────────────────────────────────────────

def test_the_agents_route_lists_health_and_reconnect_is_the_persons_action(tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO))
    from tests._desktop_world import BASE, DesktopWorld
    w = DesktopWorld(tmp_path, monkeypatch, env={"AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
                                                  "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db")})
    made = w.post("/api/local-agents", {"name": "route agent", "grants": ["projects.read"], "days": 30})
    assert made.status_code == 200, made.text
    aid, token_file = made.json()["agent"]["id"], Path(made.json()["token_file"])
    listed = {a["id"]: a for a in w.get("/api/local-agents").json()["agents"]}
    assert listed[aid]["health"]["state"] == "not_seen" and listed[aid]["active"] is True
    from fastapi.testclient import TestClient
    c = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    c.get("/api/agent-gateway/capabilities", headers={"Authorization": f"Bearer {token_file.read_text().strip()}"})
    assert {a["id"]: a for a in w.get("/api/local-agents").json()["agents"]}[aid]["health"]["state"] == "connected"
    assert w.post(f"/api/local-agents/{aid}/reconnect", {}).status_code == 409                # its token file is in place
    token_file.unlink()
    h = {a["id"]: a for a in w.get("/api/local-agents").json()["agents"]}[aid]["health"]
    assert h["state"] == "connected" and h["action"] == "reconnect"          # used in this run: it works until its client restarts
    r = w.post(f"/api/local-agents/{aid}/reconnect", {})
    assert r.status_code == 200 and r.json()["reissued"] and token_file.is_file()
    assert w.post("/api/local-agents/agent-000000000000/reconnect", {}).status_code == 404
    anon = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    assert anon.post(f"/api/local-agents/{aid}/reconnect", json={}).status_code in (401, 403)   # only the person at the app


def test_the_command_line_lists_health_and_reconnects(default_env):
    made = L.connect_agent("cli agent", grants=["projects.read"], env=default_env)
    out = io.StringIO()
    assert L.cli(["list"], env=default_env, out=out) == 0
    assert json.loads(out.getvalue())["agents"][0]["health"]["state"] == "not_seen"
    Path(made["token_file"]).unlink()
    out = io.StringIO()
    assert L.cli(["reconnect", made["agent"]["id"]], env=default_env, out=out) == 0
    assert json.loads(out.getvalue())["reissued"] and Path(made["token_file"]).is_file()


# ── found by the independent review ─────────────────────────────────────────────────────────────────────────────────────────────

@posix_only
def test_review_1_two_refreshes_without_opening_the_app_never_claim_the_old_settings_lead_here(tmp_path, monkeypatch):
    snap = Snap(tmp_path, monkeypatch)
    snap.install("10", "0.1.11")
    rec, _ = snap.store("10").connect("old", grants=["projects.read"])
    snap.refresh("10", "12", "0.1.12")                                                      # not opened: no start-up migration
    snap.refresh("12", "13", "0.1.13")
    snap.remove_revision("10")                                                              # snapd keeps two revisions
    store, env = snap.store("13"), snap.env("13")
    h = _health(store, env, time.time())[rec.id]
    assert h["state"] == "not_seen" and "can no longer be checked" in h["detail"] and "Its settings lead to this app" not in h["detail"]
    assert h["action"] == "copy_settings" and json.loads(h["setup"][0]["text"])["mcpServers"]["rails"]["env"]["RAILS_TOKEN_FILE"].startswith(
        str(snap.home / "current") + "/")
    assert next(r for r in store.list() if r.id == rec.id).settings is None                 # an unknown is not kept as if known
    assert L.migrate_agent_settings(store.dir, env) == 0                                   # nor by the start-up migration
    assert next(r for r in store.list() if r.id == rec.id).settings is None
    # once it is seen working, it has the paths handed out now
    store.verify(next(snap.home.glob(f"13/**/tokens/{rec.id}.token")).read_text().strip())
    assert _health(store, env, time.time() - 5)[rec.id]["state"] == "connected"
    assert next(r for r in store.list() if r.id == rec.id).settings["token_file"].startswith(str(snap.home / "current") + "/")


@posix_only
def test_review_1_an_agent_made_after_a_surviving_earlier_revision_was_given_current_paths(tmp_path, monkeypatch):
    snap = Snap(tmp_path, monkeypatch)
    snap.install("10", "0.1.11")
    snap.refresh("10", "12", "0.1.12")
    rec, _ = snap.store("12").connect("edge", grants=["projects.read"])                    # made under 0.1.12; revision 10 lacks it
    snap.refresh("12", "13", "0.1.13")
    snap.remove_revision("12")
    h = _health(snap.store("13"), snap.env("13"), time.time())[rec.id]
    assert h["state"] == "not_seen" and "Its settings lead to this app" in h["detail"] and "setup" not in h


def test_review_3_the_listing_copies_nothing_and_one_failing_check_does_not_hide_the_list(default_env, monkeypatch):
    made = L.connect_agent("a", grants=["projects.read"], env=default_env)
    store = L.LocalAgentStore.from_env(default_env)
    shutil.rmtree(store.dir / "bridge", ignore_errors=True)
    raw = json.loads((store.dir / "agents.json").read_text())
    raw["agents"][0]["settings"] = {"token_file": "/elsewhere/a.token", "agents_dir": "/elsewhere"}
    (store.dir / "agents.json").write_text(json.dumps(raw))
    h = _health(store, default_env, time.time())[made["agent"]["id"]]
    assert h["state"] == "needs_settings" and not (store.dir / "bridge").exists()             # settings offered, no file written
    L.connect_agent("b", grants=["projects.read"], env=default_env)
    real = L._health
    monkeypatch.setattr(L, "_health", lambda st, r, **k: (_ for _ in ()).throw(OSError("disk")) if r.name == "a" else real(st, r, **k))
    listed = {a["name"]: a["health"] for a in L.agents_listing(store, env=default_env, since=time.time())}
    assert "could not be checked (OSError)" in listed["a"]["detail"] and listed["b"]["state"] == "not_seen"


def test_review_4_the_command_line_listing_writes_nothing(default_env):
    store = L.LocalAgentStore.from_env(default_env)
    store.connect("legacy", grants=["projects.read"])
    before = (store.dir / "agents.json").read_bytes()
    assert L.cli(["list"], env=default_env, out=io.StringIO()) == 0
    assert (store.dir / "agents.json").read_bytes() == before                                # another process: the app keeps what it learns
