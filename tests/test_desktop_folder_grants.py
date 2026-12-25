"""Folders granted in the Mac App Store launcher, as the sidecar sees them (agentic_os/desktop_folder_grants.py), and what a grant changes in
folder registration (agentic_os/desktop_sources.py).

The launcher holds the sandbox access (a security-scoped bookmark it resolves and keeps accessing); the sidecar only learns WHICH folders are
granted, from one JSON line per change on its stdin, the pipe only the launcher holds. A grant makes a typed path (the folder or one inside it)
count as the user's pick, so Connect & scan needs no Sidekick proposal; the folder policy still decides, and in the App Sandbox it is also run
against the account's real home folder. Withdrawing a grant ends the registrations it admitted. Nothing here touches a real sandbox: that is
measured in docs/release/MAC_APP_STORE.md section 12.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_os import desktop_folder_grants as dfg

from tests.test_desktop_sources import PROJECT, World

REPO = Path(__file__).resolve().parents[1]


def record(*folders) -> bytes:
    return json.dumps({"folder_grants": list(folders)}).encode()


# ----------------------------------------------------------------------------------------------------------------------------------
# the record and the set
# ----------------------------------------------------------------------------------------------------------------------------------
def test_a_record_is_exactly_one_key_with_absolute_paths():
    assert dfg.parse_record(record("/Users/a/Downloads/c", "/Volumes/x/y")) == ["/Users/a/Downloads/c", "/Volumes/x/y"]
    assert dfg.parse_record(record()) == []
    assert dfg.parse_record(record("/a/b", "/a/b")) == ["/a/b"]                         # duplicates collapse
    for bad in (b"", b"null", b"[]", b"{}", b"not json", b"\xff\xfe", json.dumps({"folder_grants": "/a"}).encode(),
                json.dumps({"folder_grants": ["/a"], "extra": 1}).encode(), record("relative/path"), record(""), record("/"), record("//"),
                record("/a\nb"), record("/a\x00b"), record(7), record("/" + "x" * 5000), record(*[f"/f{i}" for i in range(dfg.MAX_FOLDERS + 1)]),
                b"{" + b" " * dfg.MAX_LINE + b"}"):
        assert dfg.parse_record(bad) is None, bad[:60]


def test_covering_is_the_folder_itself_or_inside_it_never_a_sibling_with_the_same_prefix(tmp_path):
    root = tmp_path / "contracts"
    (root / "2026").mkdir(parents=True)
    (tmp_path / "contracts-old").mkdir()
    g = dfg.FolderGrants()
    g.replace([str(root)])
    real = os.path.realpath(root)
    assert g.roots() == (real,)
    assert g.covering(real) == real
    assert g.covering(os.path.join(real, "2026")) == real
    assert g.covering(real.upper()) == real                                     # APFS default: case-insensitive
    assert g.covering(os.path.realpath(tmp_path / "contracts-old")) is None
    assert g.covering(os.path.dirname(real)) is None                            # a parent is never covered
    assert g.covering("") is None


def test_grants_are_resolved_to_real_paths(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    (tmp_path / "link").symlink_to(target)
    g = dfg.FolderGrants()
    assert g.replace([str(tmp_path / "link")]) == (os.path.realpath(target),)


def test_a_malformed_record_empties_the_set_fail_closed():
    g = dfg.FolderGrants(realpath=lambda p: p)
    assert dfg.feed(record("/a/b"), g) and g.roots() == ("/a/b",) and g.active
    assert not dfg.feed(b'{"folder_grants": ["relative"]}', g)
    assert g.roots() == ()


def test_records_arrive_in_any_chunking_and_an_oversized_line_is_skipped_and_empties_the_set():
    g = dfg.FolderGrants(realpath=lambda p: p)
    seen = []
    g.add_listener(lambda roots: seen.append(roots))
    stream = record("/a") + b"\n" + record("/a", "/b") + b"\r\n\n" + b"x" * (dfg.MAX_LINE + 10) + b"\n" + record("/c") + b"\n"
    chunks = [stream[i:i + 7] for i in range(0, len(stream), 7)]
    dfg.read_records(lambda n: chunks.pop(0) if chunks else b"", g, chunk=7)
    assert seen[0] == ("/a",) and seen[1] == ("/a", "/b") and () in seen[2:-1] and seen[-1] == ("/c",)
    assert g.roots() == ("/c",)


def test_a_read_error_is_end_of_file():
    def boom(n):
        raise OSError("broken pipe")
    g = dfg.FolderGrants()
    dfg.read_records(boom, g)                                                   # returns: the caller then shuts down
    assert g.roots() == () and not g.active


def test_a_listener_that_fails_does_not_stop_the_others_and_bound_listeners_are_weak():
    g = dfg.FolderGrants(realpath=lambda p: p)
    heard = []

    class Holder:
        def on(self, roots):
            heard.append(roots)

    def bad(roots):
        raise RuntimeError("x")
    h = Holder()
    g.add_listener(bad)
    g.add_listener(h.on)
    g.replace(["/a"])
    assert heard == [("/a",)]
    del h
    g.replace(["/b"])
    assert heard == [("/a",)]


# ----------------------------------------------------------------------------------------------------------------------------------
# the sidecar entry: the flag exists only together with the tether, and the tether still ends the process
# ----------------------------------------------------------------------------------------------------------------------------------
def _entry():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_sidecar_main_grants", REPO / "packaging" / "sidecar_main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("argv,action", [
    (["serve", "--exit-on-stdin-eof", "--folder-grants-on-stdin"], "serve"),
    (["serve", "--folder-grants-on-stdin", "--exit-on-stdin-eof"], "serve"),
    (["serve", "--folder-grants-on-stdin"], "error"),
    (["--folder-grants-on-stdin"], "error"),
    (["bootstrap", "--folder-grants-on-stdin"], "error"),
])
def test_the_grants_flag_needs_the_tether(argv, action):
    assert _entry().parse_args(argv)[0] == action


def test_the_tether_thread_reads_grant_records_then_shuts_down_at_end_of_file(monkeypatch):
    mod = _entry()
    g = dfg.FolderGrants(realpath=lambda p: p)
    monkeypatch.setattr(dfg, "GRANTS", g)
    r, wfd = os.pipe()
    raised = []
    monkeypatch.setattr(mod.signal, "raise_signal", lambda s: raised.append(s))
    real_read = os.read
    monkeypatch.setattr(mod.os, "read", lambda fd, n: real_read(r if fd == 0 else fd, n))
    os.write(wfd, record("/a/b") + b"\n")
    os.close(wfd)
    mod._watch_stdin(True)
    os.close(r)
    assert g.roots() == ("/a/b",) and len(raised) == 1


def test_the_launcher_passes_the_flag_only_where_the_app_reads_only_chosen_folders():
    """The Mac App Store flavour and, since release finding SNAP-B2, the strict snap (``folders_available``: the mas feature, or a Linux
    build running in a snap). Every other build passes no flag and writes no record."""
    rs = (REPO / "deploy" / "launcher" / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
    i = rs.index('"--folder-grants-on-stdin"')
    assert "if folders_available() {" in rs[max(0, i - 200):i]
    body = rs.split("fn folders_available() -> bool {")[1].split("\n}\n")[0]
    assert '#[cfg(feature = "mas")]\n    {\n        true\n    }' in body
    assert '#[cfg(all(target_os = "linux", not(feature = "mas")))]\n    {\n        portal_folders::available()\n    }' in body
    assert '#[cfg(not(any(feature = "mas", target_os = "linux")))]\n    {\n        false\n    }' in body
    portal = (REPO / "deploy" / "launcher" / "src-tauri" / "src" / "portal_folders.rs").read_text(encoding="utf-8")
    assert 'std::env::var_os("SNAP").is_some_and(|s| !s.is_empty())' in portal.split("pub fn available() -> bool {")[1].split("\n}")[0]


# ----------------------------------------------------------------------------------------------------------------------------------
# what a grant changes in registration
# ----------------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def gw(tmp_path, monkeypatch):
    g = dfg.FolderGrants()
    monkeypatch.setattr(dfg, "GRANTS", g)
    world = World(tmp_path, monkeypatch)
    world.grants = g
    return world


def test_without_a_grant_nothing_changes_a_typed_path_is_still_not_proposed(gw):
    d = gw.folder("contracts", files=("a.md",))
    r = gw.confirm(d)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "not_proposed"


def test_a_granted_folder_and_a_folder_inside_it_connect_without_a_proposal(gw):
    d = gw.folder("contracts", files=("a.md",))
    inner = d / "2026"
    inner.mkdir()
    (inner / "b.md").write_text("inner note")
    gw.grants.replace([str(d)])
    r = gw.confirm(d)
    assert r.status_code == 200, r.text
    assert r.json()[0]["stats"]["indexed"] >= 1
    r2 = gw.confirm(inner)
    assert r2.status_code == 200, r2.text
    reg = [x for x in gw.audit() if x["action"] == "register"]
    assert [x["granted_folder"] for x in reg] == [os.path.realpath(d)] * 2
    assert len(gw.mine(d)) == 1 and len(gw.mine(inner)) == 1


def test_a_folder_beside_or_above_a_grant_is_still_not_proposed(gw):
    shelf = gw.tmp / "shelf"
    shelf.mkdir()
    d, other = shelf / "contracts", shelf / "contracts-old"
    d.mkdir()
    other.mkdir()
    gw.grants.replace([str(d)])
    for loc in (other, shelf):
        r = gw.confirm(loc)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "not_proposed", loc


def test_a_grant_never_lifts_the_folder_policy(gw):
    ssh = gw.home / ".ssh"
    ssh.mkdir()
    gw.grants.replace([str(gw.home)])
    for loc, code in ((gw.home, "home_directory"), (ssh, "protected_location")):
        r = gw.confirm(loc)
        assert r.status_code == 403 and r.json()["detail"]["code"] == code, (loc, r.text)


def test_in_the_sandbox_the_accounts_real_home_is_protected_too(gw, tmp_path):
    """In the App Sandbox ``~`` is the container; a grant of the real ``~/.ssh`` (or of the real home) must still be refused."""
    real_home = tmp_path / "Users" / "alex"
    (real_home / ".ssh").mkdir(parents=True)
    (real_home / "Downloads" / "contracts").mkdir(parents=True)
    (real_home / "Downloads" / "contracts" / "a.md").write_text("note")
    gw.authority._account_home = str(real_home)
    gw.grants.replace([str(real_home)])
    assert gw.grants.active
    for loc, code in ((real_home, "home_directory"), (real_home / ".ssh", "protected_location")):
        r = gw.confirm(loc)
        assert r.status_code == 403 and r.json()["detail"]["code"] == code, (loc, r.text)
    r = gw.confirm(real_home / "Downloads" / "contracts")
    assert r.status_code == 200, r.text


def test_outside_the_sandbox_the_second_home_check_does_not_run(gw, tmp_path):
    other_home = tmp_path / "elsewhere"
    (other_home / ".ssh").mkdir(parents=True)
    gw.authority._account_home = str(other_home)
    assert not gw.grants.active
    d = gw.folder("docs", files=("a.md",))
    assert gw.pick(d).status_code == 200                                         # the default build: only HOME's list, as before


def test_withdrawing_a_grant_ends_the_registrations_it_admitted_and_records_why(gw):
    d = gw.folder("contracts", files=("a.md",))
    p = gw.folder("picked", files=("b.md",))
    gw.grants.replace([str(d)])
    assert gw.confirm(d).status_code == 200
    assert gw.pick(p).status_code == 200                                         # admitted by a proposal, not by the grant
    gw.grants.replace([])
    assert gw.mine(d) == [] and len(gw.mine(p)) == 1
    removes = [x for x in gw.audit() if x["action"] == "remove"]
    assert [x["reason"] for x in removes] == ["grant_withdrawn"] and removes[0]["real_path"] == os.path.realpath(d)
    r = gw.confirm(d)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "not_proposed"


def test_withdrawing_a_grant_also_ends_a_folder_added_through_the_browser_form_inside_it(gw):
    """Store build 4 functional tests (NEW-D3): a folder proposed and confirmed in the browser's Local files form, inside a granted folder,
    was readable only through that grant, but recorded none; withdrawing the grant left it registered and searchable by agents."""
    d = gw.folder("contracts", files=("a.md",))
    inner = d / "2026"
    inner.mkdir()
    (inner / "memo.md").write_text("the memo")
    gw.grants.replace([str(d)])
    assert gw.pick(inner).status_code == 200                                     # proposed in the browser, then confirmed
    assert [x["granted_folder"] for x in gw.audit() if x["action"] == "register"] == [os.path.realpath(d)]
    gw.grants.replace([])
    assert gw.mine(inner) == []
    assert [x["reason"] for x in gw.audit() if x["action"] == "remove"] == ["grant_withdrawn"]


def test_in_the_sandbox_a_folder_this_process_cannot_list_is_refused_as_unreadable_before_anything_is_scanned(gw, monkeypatch):
    """The sandbox lets stat() through for a folder that was not granted (or whose grant the launcher no longer holds) but not its
    listing: measured, a record naming a folder the launcher did not hold registered a source that scanned 0 files. Now it is refused."""
    from agentic_os import desktop_sources as ds
    d = gw.folder("contracts", files=("a.md",))
    gw.grants.replace([str(d)])
    real = os.path.realpath(d)
    monkeypatch.setattr(ds, "_listable", lambda p: p != real)
    r = gw.confirm(d)
    # a grant covers it, so it was allowed, but the app cannot read it now: the person is told to choose it again in Folders
    assert r.status_code == 403 and r.json()["detail"]["code"] == "grant_unreadable"
    assert "Folders" in r.json()["detail"]["message"] and "does not exist" not in r.json()["detail"]["message"]
    assert [x["reason"] for x in gw.audit()] == ["grant_unreadable"]


def test_in_the_sandbox_a_folder_no_grant_covers_is_said_to_be_not_allowed_yet_with_where_to_allow_it(gw, monkeypatch):
    """UIA-04: a folder that exists but was never allowed in the app's window used to be refused as "does not exist or cannot be
    read". In the Mac App Store build it is "not allowed yet", naming the app's window and its Folders view."""
    from agentic_os import desktop_sources as ds
    other = gw.folder("granted", files=("a.md",))
    d = gw.folder("contracts", files=("a.md",))
    gw.grants.replace([str(other)])
    real = os.path.realpath(d)
    monkeypatch.setattr(ds, "_listable", lambda p: p != real)
    monkeypatch.setenv("AGENTIC_OS_DISTRIBUTION", "mas")
    r = gw.confirm(d)
    body = r.json()["detail"]
    assert r.status_code == 403 and body["code"] == "not_granted"
    assert "rAIls Apps has not been allowed to read this folder yet" in body["message"]
    assert "the rAIls Apps window" in body["message"] and "Folders" in body["message"] and "Choose folder" in body["message"]
    assert [x["reason"] for x in gw.audit()] == ["not_granted"]
    monkeypatch.delenv("AGENTIC_OS_DISTRIBUTION")
    assert "rAIls Apps" not in ds._refusal("not_granted").detail["message"]          # the default build does not use the Store name


def test_outside_the_sandbox_access_is_verified_too_and_refused_in_the_operating_systems_words(gw, monkeypatch):
    """Changed on purpose (release finding SNAP-B2, owner decision 2026-12-23: verify actual access on every platform before reporting a
    folder registered). Outside the sandbox listability used to be not asked at all, and a folder the process could not read was registered
    with 0 files and called healthy. Now it is refused as ``not_readable``, with the OS's permissions as the remedy (no Folders view there)."""
    from agentic_os import desktop_sources as ds
    d = gw.folder("docs", files=("a.md",))
    real = os.path.realpath(d)
    monkeypatch.setattr(ds, "_listable", lambda p: p != real)
    gw.propose(d)
    r = gw.confirm(d)
    body = r.json()["detail"]
    assert r.status_code == 403 and body["code"] == "not_readable" and body["remedy"] == [{"kind": "permissions"}]
    assert "Folders" not in body["message"] and "does not exist" not in body["message"]
    monkeypatch.setattr(ds, "_listable", lambda p: True)
    assert gw.pick(d).status_code == 200


def test_an_explicit_operator_root_list_still_restricts_and_is_not_widened_by_a_grant(gw, monkeypatch, tmp_path):
    allowed = gw.folder("allowed", files=("a.md",))
    d = gw.folder("contracts")
    monkeypatch.setenv("PROJECTS_SOURCE_ROOTS", str(allowed))
    gw.grants.replace([str(d)])
    r = gw.confirm(d)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "outside_allowed_roots"


def test_the_entrys_tether_thread_applies_records_in_a_real_process_and_end_of_file_still_stops_it(tmp_path):
    """A separate interpreter runs the entry's own ``_watch_stdin(True)`` on its real fd 0: both records reach the process's one ``GRANTS`` (the
    listener prints only the count) and closing stdin raises SIGTERM, the tether's stop request."""
    code = (
        "import sys, os, threading, time\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from agentic_os import desktop_folder_grants as dfg\n"
        "dfg.GRANTS.add_listener(lambda roots: print('grants', len(roots), flush=True))\n"
        "import runpy\n"
        "mod = runpy.run_path(sys.argv[1], run_name='_entry')\n"
        "t = threading.Thread(target=mod['_watch_stdin'], args=(True,), daemon=True)\n"
        "import signal\n"
        "signal.signal(signal.SIGTERM, lambda *a: (print('stopped', flush=True), os._exit(0)))\n"
        "t.start(); t.join(10); time.sleep(5)\n"
    )
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C"}
    p = subprocess.Popen([sys.executable, "-I", "-c", code, str(REPO / "packaging" / "sidecar_main.py")], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=tmp_path)
    out, err = p.communicate(record(str(a), str(b)) + b"\n" + record(str(a)) + b"\n", timeout=30)
    assert out.decode().split() == ["grants", "2", "grants", "1", "stopped"], (out, err)
