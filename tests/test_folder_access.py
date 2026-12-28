"""A folder is reported as registered, or as healthy, only after THIS process has read it (agentic_os/folder_access.py), on every build.

Release finding SNAP-B2 (strict snap 0.1.12): a folder in the home folder or on removable media, which the confined app may not read, was
answered "Added ... 0 indexed", listed as healthy and "Registered", and while it was registered every document answer, including from a
readable folder, failed with "your documents or your access changed twice". These tests hold the shared rules:

* confirm lists the folder and reads a file in it as the sidecar's own process; a folder it cannot read is refused (``not_readable``) with
  what the person can do about it (the snap's file chooser, ``snap connect <snap>:removable-media``, or the OS's file permissions);
* a scan that is refused part of a folder says so (``degraded`` / ``error``), never ``healthy``;
* access lost after registration (the portal permission removed, ``snap disconnect``, permissions changed) is found at the next read: the
  folder is listed as an error with the reason, is not searched, does not hold up answers from readable folders, and comes back when the
  access does;
* the snap's portal grants: a folder the person chose through the desktop's file chooser is typed as they know it on disk and read where the
  document portal exposes it; the folder policy judges both places.
Permission checks need a non-root user (root reads a mode-000 folder); they are skipped as root.
"""
from __future__ import annotations

import errno
import json
import os
import sys
import types

import pytest

from agentic_os import desktop_folder_grants as dfg
from agentic_os import folder_access
from agentic_os.sources import (ConfirmedSourceIntent, LocalFilesConnector, ProposedSource, SourceConnectorRegistry, SourceKind)

from tests.test_desktop_sources import PROJECT, World

needs_non_root = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a mode-000 folder")


@pytest.fixture
def gw(tmp_path, monkeypatch):
    g = dfg.FolderGrants()
    monkeypatch.setattr(dfg, "GRANTS", g)
    for k in ("SNAP", "SNAP_NAME", "SNAP_INSTANCE_NAME", "APP_SANDBOX_CONTAINER_ID", "AGENTIC_OS_DISTRIBUTION"):
        monkeypatch.delenv(k, raising=False)
    world = World(tmp_path, monkeypatch)
    world.grants = g
    yield world
    for root, dirs, _files in os.walk(tmp_path):             # give pytest its tmp_path back
        for d in dirs:
            try:
                os.chmod(os.path.join(root, d), 0o700)
            except OSError:
                pass


def locked(path):
    os.chmod(path, 0)
    return path


def mine(w):
    """The session's own registrations in the listing (the sample provider lists fixtures too)."""
    return [s for s in w.listing() if s.get("session_only")]


# ----------------------------------------------------------------------------------------------------------------------------------
# verify and explain
# ----------------------------------------------------------------------------------------------------------------------------------
@needs_non_root
def test_verify_lists_the_folder_and_reads_a_file_in_it(tmp_path):
    ok = tmp_path / "ok"
    ok.mkdir()
    (ok / "a.md").write_text("x")
    assert folder_access.verify(str(ok)) is None
    empty = tmp_path / "empty"
    empty.mkdir()
    assert folder_access.verify(str(empty)) is None                       # nothing to read is not a refusal
    assert folder_access.verify(str(tmp_path / "missing")) == "missing"
    no_list = tmp_path / "no-list"
    no_list.mkdir()
    (no_list / "a.md").write_text("x")
    assert folder_access.verify(str(locked(no_list))) == "denied"
    files_locked = tmp_path / "files-locked"
    files_locked.mkdir()
    for n in ("a.md", "b.md"):
        (files_locked / n).write_text("x")
        os.chmod(files_locked / n, 0)
    assert folder_access.verify(str(files_locked)) == "denied"            # listed, but no file in it can be read
    (files_locked / "c.md").write_text("x")
    assert folder_access.verify(str(files_locked)) is None                # one readable file is enough: one locked file is the scan's to count
    os.chmod(no_list, 0o700)


def test_the_words_name_the_remedy_the_build_allows():
    snap = {"SNAP": "/snap/railsapps/x1", "SNAP_NAME": "railsapps"}
    usb = folder_access.explain("/media/user/QA-USB/docs", "denied", snap)
    assert usb["remedy"][0] == {"kind": "command", "command": "snap connect railsapps:removable-media"}
    assert "snap connect railsapps:removable-media" in usb["message"] and "Choose folder" in usb["message"]
    home = folder_access.explain("/home/user/Documents/qa-docs", "denied", snap)
    assert home["remedy"] == [{"kind": "choose_folder"}] and "confined snap" in home["message"] and "Choose folder" in home["message"]
    revoked = folder_access.explain("/run/user/1000/doc/1a2b3c4d/qa-docs", "denied", snap)
    assert "permission has been removed" in revoked["message"] and revoked["remedy"] == [{"kind": "choose_folder"}]
    # the document portal deletes the entry when the permission goes (measured): "missing" there is the same revocation
    assert folder_access.explain("/run/user/1000/doc/1a2b3c4d/qa-docs", "missing", snap) == revoked
    parallel = folder_access.explain("/media/user/x", "denied", {"SNAP": "/snap/railsapps_b/x1", "SNAP_NAME": "railsapps", "SNAP_INSTANCE_NAME": "railsapps_b"})
    assert parallel["remedy"][0]["command"] == "snap connect railsapps_b:removable-media"
    plain = folder_access.explain("/home/user/Documents/qa-docs", "denied", {}, platform="linux")
    assert plain["remedy"] == [{"kind": "permissions"}] and "snap" not in plain["message"] and "permissions" in plain["message"]
    assert "no longer exists" in folder_access.explain("/x", "missing", snap)["message"]


def refusing(monkeypatch, target, err):
    """os.scandir refuses ``target`` with ``err`` (what macOS privacy protection or Windows does), everything else is untouched."""
    real = os.scandir

    def scandir(p="."):
        if os.path.realpath(os.fspath(p)) == os.path.realpath(target):
            raise PermissionError(err, os.strerror(err), os.fspath(p))
        return real(p)
    monkeypatch.setattr(folder_access.os, "scandir", scandir)


def test_macos_privacy_protection_is_told_apart_from_file_permissions_and_names_system_settings(tmp_path, monkeypatch):
    """Release finding DMG-i1: on the DMG a folder macOS privacy protection (TCC) refuses was "Added: 0 indexed · 0 skipped" and Healthy.
    TCC refuses with EPERM, file permissions with EACCES; only the first is fixed in System Settings."""
    d = tmp_path / "Desktop"
    d.mkdir()
    refusing(monkeypatch, d, errno.EPERM)
    assert folder_access.verify(str(d), platform="darwin") == "privacy"
    assert folder_access.verify(str(d), platform="linux") == "denied"      # EPERM elsewhere is a plain refusal
    refusing(monkeypatch, d, errno.EACCES)
    assert folder_access.verify(str(d), platform="darwin") == "denied"
    tcc = folder_access.explain(str(d), "privacy", {}, platform="darwin")
    assert "System Settings › Privacy & Security › Files and Folders" in tcc["message"] and "Full Disk Access" in tcc["message"]
    assert tcc["remedy"] == [{"kind": "open_settings", "url": folder_access.MACOS_PRIVACY_SETTINGS}]
    assert "Change the folder's permissions" not in tcc["message"]
    win = folder_access.explain("C:\\Users\\user\\Documents\\qa-docs", "denied", {}, platform="win32")
    assert "Properties › Security" in win["message"] and "Windows" in win["message"] and win["remedy"] == [{"kind": "permissions"}]


def test_a_folder_macos_privacy_protection_refuses_is_refused_with_the_settings_to_change_not_registered(gw, monkeypatch):
    d = gw.folder("Documents", files=("contract.md",))
    assert gw.propose(d).status_code == 200
    monkeypatch.setattr(folder_access, "sys", types.SimpleNamespace(platform="darwin"))
    refusing(monkeypatch, d, errno.EPERM)
    r = gw.confirm(d)
    body = r.json()["detail"]
    assert r.status_code == 403 and body["code"] == "not_readable", r.text
    assert "Privacy & Security" in body["message"] and body["remedy"][0]["kind"] == "open_settings"
    assert mine(gw) == [] and [(x["action"], x["reason"]) for x in gw.audit()] == [("refuse", "not_readable")]


def test_a_check_held_up_by_the_macos_prompt_is_answered_in_time_with_what_is_happening_not_a_page_timeout(gw, monkeypatch):
    """DMG-i1: macOS's "would like to access files in your Documents folder" prompt holds the first read until the person answers; the page
    gave up after 15 s with "The runtime took too long to answer." Now confirm answers within VERIFY_WAIT, names the prompt and the
    setting, and registers nothing."""
    import threading
    from agentic_os import desktop_sources as ds
    d = gw.folder("Documents", files=("contract.md",))
    assert gw.propose(d).status_code == 200
    answered = threading.Event()
    monkeypatch.setattr(folder_access, "verify", lambda p, platform=None: (answered.wait(30), "privacy")[1])
    monkeypatch.setattr(folder_access, "sys", types.SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(ds, "VERIFY_WAIT", 0.3)
    try:
        r = gw.confirm(d)
        body = r.json()["detail"]
        assert r.status_code == 403 and body["code"] == "not_readable", r.text
        assert "macOS is asking" in body["message"] and "Allow" in body["message"] and body["remedy"][0]["kind"] == "open_settings"
        assert mine(gw) == []
    finally:
        answered.set()                                                     # the person answers Don't Allow: the next attempt says so
    r = gw.confirm(d)
    assert r.status_code == 403 and "Privacy & Security" in r.json()["detail"]["message"] and "macOS is asking" not in r.json()["detail"]["message"]
    slow = folder_access.explain("/mnt/share/x", folder_access.SLOW, {}, platform="linux")
    assert "did not answer in time" in slow["message"] and "macOS" not in slow["message"]


def test_a_folder_the_policy_refuses_is_never_opened_so_it_never_brings_up_an_operating_system_prompt(gw, monkeypatch):
    opened = []
    monkeypatch.setattr(folder_access, "verify", lambda p, platform=None: opened.append(p))
    d = gw.folder("not-proposed", files=("a.md",))
    r = gw.confirm(d)                                                      # never proposed: refused by the policy
    assert r.status_code in (403, 409) and r.json()["detail"]["code"] == "not_proposed", r.text
    assert opened == []


def _tcc_protected():
    """A folder this macOS account has but this process may not list because of privacy protection (no Full Disk Access), or None."""
    for rel in ("Library/Safari", "Library/Mail", "Library/Messages"):
        p = os.path.join(os.path.expanduser("~"), rel)
        try:
            with os.scandir(p):
                pass
        except PermissionError as e:
            if e.errno == errno.EPERM:
                return p
        except OSError:
            pass
    return None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS privacy protection")
def test_on_this_mac_a_folder_privacy_protection_refuses_is_found_by_verify():
    """The real thing, where the test runs without Full Disk Access: no mock between the check and macOS."""
    p = _tcc_protected()
    if p is None:
        pytest.skip("this process has Full Disk Access (or no protected folder exists)")
    assert folder_access.verify(p) == "privacy"
    assert "Privacy & Security" in folder_access.explain(p, folder_access.verify(p), {})["message"]


# ----------------------------------------------------------------------------------------------------------------------------------
# confirm: verified before it is called registered (every build)
# ----------------------------------------------------------------------------------------------------------------------------------
@needs_non_root
def test_a_folder_the_app_cannot_read_is_refused_not_registered_as_healthy_with_zero_files(gw):
    d = gw.folder("qa-docs", files=("contract.md",))
    assert gw.propose(d).status_code == 200
    locked(d)
    r = gw.confirm(d)
    body = r.json()["detail"]
    assert r.status_code == 403 and body["code"] == "not_readable", r.text
    assert "does not exist" not in body["message"] and "permissions" in body["message"] and body["remedy"] == [{"kind": "permissions"}]
    assert mine(gw) == []
    assert [(x["action"], x["reason"]) for x in gw.audit()] == [("refuse", "not_readable")]


@needs_non_root
def test_in_a_snap_a_home_folder_without_a_portal_grant_is_explained_and_a_typed_tilde_means_the_real_home(gw, monkeypatch):
    monkeypatch.setenv("SNAP", "/snap/railsapps/x1")
    monkeypatch.setenv("SNAP_NAME", "railsapps")
    real_home = gw.tmp / "real-home"
    docs = real_home / "Documents" / "qa-docs"
    docs.mkdir(parents=True)
    (docs / "contract.md").write_text("x")
    gw.authority._account_home = str(real_home)
    locked(docs)                                                           # what AppArmor does to a strict snap without the home interface
    gw.propose("~/Documents/qa-docs")
    r = gw.confirm("~/Documents/qa-docs")
    body = r.json()["detail"]
    assert r.status_code == 403 and body["code"] == "not_readable", r.text
    assert "confined snap" in body["message"] and "Choose folder" in body["message"] and body["remedy"] == [{"kind": "choose_folder"}]
    assert mine(gw) == []


@needs_non_root
def test_a_partly_readable_folder_is_registered_but_degraded_never_healthy(gw):
    d = gw.folder("mixed", files=("a.md",))
    (d / "private").mkdir()
    (d / "private" / "b.md").write_text("x")
    locked(d / "private")
    r = gw.pick(d)
    assert r.status_code == 200, r.text
    (src,) = gw.mine(d)
    assert src["health"]["state"] == "degraded" and "could not be read" in src["health"]["detail"]
    assert src["stats"]["unreadable"] == 1 and src["stats"]["skipped"] >= 1   # the "N skipped" the person sees counts it


@needs_non_root
def test_the_files_connector_never_calls_an_unlistable_folder_healthy(tmp_path):
    d = tmp_path / "locked"
    d.mkdir()
    (d / "a.md").write_text("x")
    locked(d)
    reg = SourceConnectorRegistry().register(LocalFilesConnector())
    (cs,) = reg.connect(ConfirmedSourceIntent(project_id="p", sources=(ProposedSource(kind=SourceKind.FILES, location=str(d)),), confirmed_by="you"))
    proj = cs.to_projection()
    assert proj["health"]["state"] == "error" and "cannot read" in proj["health"]["detail"]
    os.chmod(d, 0o700)


# ----------------------------------------------------------------------------------------------------------------------------------
# access lost after registration (revocation), found at the next read
# ----------------------------------------------------------------------------------------------------------------------------------
@needs_non_root
def test_access_lost_after_registration_is_listed_as_an_error_with_the_reason_and_comes_back_with_the_access(gw):
    a = gw.folder("readable", files=("a.md",))
    b = gw.folder("revoked", files=("b.md",))
    assert gw.pick(a).status_code == 200 and gw.pick(b).status_code == 200
    sess = gw.authority._registrations[0].session
    locked(b)
    listed = {s["location"]: s for s in mine(gw)}
    assert listed[os.path.realpath(b)]["health"]["state"] == "error"
    assert listed[os.path.realpath(b)]["access"]["state"] == "denied" and "permissions" in listed[os.path.realpath(b)]["access"]["message"]
    assert listed[os.path.realpath(a)]["health"]["state"] == "healthy"
    readers = gw.authority.live_projections_for(sess, PROJECT)              # what Sidekick and the gateway read: the readable folder only
    assert [p["location"] for p in readers] == [os.path.realpath(a)]
    assert [(x["action"], x["result"]) for x in gw.audit() if x["action"] == "access"] == [("access", "lost")]
    os.chmod(b, 0o700)
    listed = {s["location"]: s for s in mine(gw)}
    assert listed[os.path.realpath(b)]["health"]["state"] == "healthy" and "access" not in listed[os.path.realpath(b)]
    assert len(gw.authority.live_projections_for(sess, PROJECT)) == 2
    assert [x["result"] for x in gw.audit() if x["action"] == "access"] == ["lost", "restored"]


@needs_non_root
def test_one_unreadable_folder_does_not_hold_up_the_answer_from_a_readable_one_and_the_answer_says_why(tmp_path, monkeypatch):
    """SNAP-B2: while a folder the app could not read was registered, every document answer, including from a readable folder, was "your
    documents or your access changed twice". Now it is not searched, the readable folder answers, and the answer says which folder was not
    searched and why."""
    pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")
    from tests._desktop_world import DesktopWorld
    from tests.test_contract_facts_consumer import A1, MSA, ask, facts_of
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    a = w.folder("contracts", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1})
    b = w.folder("usb-docs", {"notes.md": "# notes\n\nNothing about fees here.\n"})
    assert w.register(a).status_code == 200 and w.register(b).status_code == 200
    q = "What Monthly Fee applies under the Master Services Agreement?"
    assert facts_of(ask(w, q))["monthly fee"]["value"] == "USD 16400"
    locked(b)
    try:
        reply = ask(w, q)
        blob = json.dumps(reply)
        assert "changed twice" not in blob and "snapshot_changed" not in blob
        # owner decision D6: the readable folder is still quoted, but the figure is withheld: usb-docs names no other contract's party,
        # so nothing shows it cannot hold an amendment (tests/test_d6_figure_coverage.py)
        assert facts_of(reply)["monthly fee"]["value"] is None and "not shown because usb-docs could not be read" in reply["text"]
        assert any(c.get("source", "").startswith("contracts") for c in reply["citations"])
        assert "Not searched: usb-docs" in reply["text"] and reply["unreadable_folders"][0]["name"] == "usb-docs"
    finally:
        os.chmod(b, 0o700)


@needs_non_root
def test_when_the_only_folder_is_unreadable_a_plain_question_is_told_why_never_that_no_folder_is_registered(tmp_path, monkeypatch):
    """Found on the snap: with the only registered folder's portal grant withdrawn, "What is the monthly fee in the pelican contract?"
    (no "my documents" in it) was answered "No folder is registered in this session", though one was, and listed as Error."""
    pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")
    from tests._desktop_world import DesktopWorld
    from tests.test_contract_facts_consumer import ask
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    a = w.folder("qa-docs", {"pelican-contract.md": "# Pelican contract\n\nThe pelican contract monthly fee is 4200 EUR.\n"})
    assert w.register(a).status_code == 200
    locked(a)
    try:
        reply = ask(w, "What is the monthly fee in the pelican contract?")
        assert "No folder is registered" not in reply["text"], reply["text"]
        assert "I could not look in the documents you registered." in reply["text"] and "Not searched: qa-docs" in reply["text"]
        assert reply["unreadable_folders"][0]["name"] == "qa-docs"
    finally:
        os.chmod(a, 0o700)


# ----------------------------------------------------------------------------------------------------------------------------------
# the snap's portal grants (the launcher's Folders view, the desktop's file chooser)
# ----------------------------------------------------------------------------------------------------------------------------------
def test_a_snap_record_names_the_portal_path_and_the_folder_on_disk():
    line = json.dumps({"folder_grants": ["/Users/a/c", {"path": "/run/user/1000/doc/ab12/qa-docs", "host": "/home/user/Documents/qa-docs"}]}).encode()
    assert dfg.parse_record(line) == ["/Users/a/c", ("/run/user/1000/doc/ab12/qa-docs", "/home/user/Documents/qa-docs")]
    for bad in ({"path": "/a"}, {"path": "/a", "host": "rel"}, {"path": "/a", "host": "/b", "x": 1}, {"path": "/", "host": "/b"}, ["/a", "/b"]):
        assert dfg.parse_record(json.dumps({"folder_grants": [bad]}).encode()) is None, bad
    g = dfg.FolderGrants(realpath=lambda p: p)
    g.replace([("/run/user/1000/doc/ab12/qa-docs", "/home/user/Documents/qa-docs")])
    assert g.translate("/home/user/Documents/qa-docs") == ("/run/user/1000/doc/ab12/qa-docs", "/home/user/Documents/qa-docs")
    assert g.translate("/home/user/Documents/qa-docs/2026/") == ("/run/user/1000/doc/ab12/qa-docs/2026", "/home/user/Documents/qa-docs/2026")
    assert g.translate("/home/user/Documents/qa-docs-old") is None                    # a sibling with the same prefix
    assert g.translate("/home/user/Documents/QA-DOCS") is None                       # Linux paths are case-sensitive
    assert g.translate("/home/user/Documents/qa-docs/../../.ssh") is None
    assert g.translate("relative") is None


def test_without_the_host_path_a_typed_folder_is_matched_to_a_chosen_one_by_name_and_stat_identity():
    """Ubuntu 24.04's document portal (version 4) cannot tell the snap where a chosen folder is on disk: the record then carries the portal
    path as its own host. The folder the person types is matched by its name and by the stat() identity the portal passes through (mode,
    owner, links, size, modification and change times; never the inode number). Measured in the Lima VM: the same values on both sides."""
    import types
    ident = dict(st_mode=0o40775, st_uid=1000, st_nlink=2, st_size=4096, st_mtime_ns=1798051210630602264, st_ctime_ns=1798051210630602264)
    table = {"/run/user/1000/doc/f75bf060/qa-docs": dict(ident, st_ino=9156832818121440965),
             "/home/user/Documents/qa-docs": dict(ident, st_ino=2637692),
             "/home/user/Other/qa-docs": dict(ident, st_ino=77, st_ctime_ns=1),                  # same name, another folder
             "/home/user/Documents/qa-docs/2026": dict(ident, st_ino=5, st_ctime_ns=2)}

    def fake_stat(p):
        if p not in table:
            raise FileNotFoundError(p)
        return types.SimpleNamespace(**table[p])
    g = dfg.FolderGrants(realpath=lambda p: p, stat=fake_stat)
    doc = "/run/user/1000/doc/f75bf060/qa-docs"
    g.replace([(doc, doc)])
    assert g.translate("/home/user/Documents/qa-docs") == (doc, "/home/user/Documents/qa-docs")
    assert g.translate("/home/user/Documents/qa-docs/2026") == (doc + "/2026", "/home/user/Documents/qa-docs/2026")
    assert g.translate("/home/user/Other/qa-docs") is None
    assert g.translate("/home/user/Documents/other") is None
    g.replace(["/Users/a/qa-docs"])                                                         # a Mac App Store grant is never matched this way
    assert g.translate("/home/user/Documents/qa-docs") is None


def portal(gw, monkeypatch, name="qa-docs"):
    """A snap with one portal grant: ``host`` is the folder on disk (unreadable to the snap), ``doc`` where the portal exposes it."""
    monkeypatch.setenv("SNAP", "/snap/railsapps/x1")
    monkeypatch.setenv("SNAP_NAME", "railsapps")
    real_home = gw.tmp / "real-home"
    host = real_home / "Documents" / name
    host.mkdir(parents=True)
    doc = gw.tmp / "run-user-doc" / "ab12" / name                         # stands for /run/user/<uid>/doc/<id>/<name>
    doc.mkdir(parents=True)
    (doc / "pelican-contract.md").write_text("# Pelican contract\n\nThe pelican contract monthly fee is 4200 EUR.\n")
    gw.authority._account_home = str(real_home)
    gw.grants.replace([(str(doc), str(host))])
    return host, doc


def test_in_a_snap_a_folder_chosen_through_the_portal_is_typed_as_on_disk_and_read_through_the_portal(gw, monkeypatch):
    host, doc = portal(gw, monkeypatch)
    for typed in (str(host), "~/Documents/qa-docs"):
        r = gw.confirm(typed)                                               # no proposal needed: the person chose it in the file chooser
        assert r.status_code == 200, r.text
    (src,) = mine(gw)
    assert src["location"] == str(host) and src["health"]["state"] == "healthy" and src["stats"]["indexed"] == 1
    reg = gw.authority._registrations[0]
    assert reg.real == os.path.realpath(doc) and reg.grant == os.path.realpath(doc)
    gw.grants.replace([])                                                   # removed in the launcher's Folders view
    assert mine(gw) == []
    assert [x["reason"] for x in gw.audit() if x["action"] == "remove"][-1] == "grant_withdrawn"


def test_the_portal_does_not_open_a_protected_place_the_policy_judges_the_folder_on_disk_too(gw, monkeypatch):
    monkeypatch.setenv("SNAP", "/snap/railsapps/x1")
    monkeypatch.setenv("SNAP_NAME", "railsapps")
    real_home = gw.tmp / "real-home"
    (real_home / ".ssh").mkdir(parents=True)
    doc = gw.tmp / "run-user-doc" / "cd34" / ".ssh"
    doc.mkdir(parents=True)
    (doc / "id_ed25519").write_text("x")
    gw.authority._account_home = str(real_home)
    gw.grants.replace([(str(doc), str(real_home / ".ssh"))])
    r = gw.confirm(str(real_home / ".ssh"))
    assert r.status_code == 403 and r.json()["detail"]["code"] == "protected_location", r.text


@needs_non_root
def test_a_portal_permission_removed_outside_the_app_is_detected_and_explained_never_healthy(gw, monkeypatch):
    host, doc = portal(gw, monkeypatch)
    assert gw.confirm(str(host)).status_code == 200
    locked(doc)                                                             # `flatpak permission-remove` / the document store forgets it
    (src,) = mine(gw)
    assert src["health"]["state"] == "error" and src["access"]["remedy"] == [{"kind": "choose_folder"}]
    assert "Choose folder" in src["access"]["message"]


# ----------------------------------------------------------------------------------------------------------------------------------
# independent review of the portal mapping: the policy judges the RESOLVED folder where it is on disk, however it was typed
# ----------------------------------------------------------------------------------------------------------------------------------
def _home_chosen(gw, monkeypatch, host_known=True):
    """The person chose their whole home folder in the file chooser (nothing stops them): the portal exposes it, ``.ssh`` included."""
    monkeypatch.setenv("SNAP", "/snap/railsapps/x1")
    monkeypatch.setenv("SNAP_NAME", "railsapps")
    real_home = gw.tmp / "real-home"
    (real_home / ".ssh").mkdir(parents=True)
    (real_home / "Documents" / "qa-docs").mkdir(parents=True)
    doc = gw.tmp / "run-user-doc" / "ab12" / "real-home"
    (doc / ".ssh").mkdir(parents=True)
    (doc / ".ssh" / "id_ed25519").write_text("x")
    (doc / "Documents" / "qa-docs").mkdir(parents=True)
    (doc / "Documents" / "qa-docs" / "a.md").write_text("x")
    gw.authority._account_home = str(real_home)
    gw.grants.replace([(str(doc), str(real_home) if host_known else str(doc))])
    return real_home, doc


def test_typing_the_portal_path_itself_is_judged_where_the_folder_is_on_disk(gw, monkeypatch):
    real_home, doc = _home_chosen(gw, monkeypatch)
    r = gw.confirm(str(doc / ".ssh"))                                      # the portal path, typed: under no home on its own
    assert r.status_code == 403 and r.json()["detail"]["code"] == "protected_location", r.text
    r = gw.confirm(str(doc))                                               # the whole home, through the portal
    assert r.status_code == 403 and r.json()["detail"]["code"] == "home_directory", r.text
    assert gw.confirm(str(doc / "Documents" / "qa-docs")).status_code == 200
    assert gw.confirm(str(real_home / "Documents" / "qa-docs")).status_code == 200


def test_a_symlink_into_the_portal_is_judged_by_the_folder_it_reaches(gw, monkeypatch):
    real_home, doc = _home_chosen(gw, monkeypatch)
    alias = gw.tmp / "innocent"
    alias.symlink_to(doc / ".ssh")
    gw.propose(str(alias))
    r = gw.confirm(str(alias))
    assert r.status_code == 403 and r.json()["detail"]["code"] == "protected_location", r.text
    inner = doc / "Documents" / "keys"                                     # a link inside the chosen folder, typed by its place on disk
    inner.symlink_to(doc / ".ssh")
    r = gw.confirm(str(real_home / "Documents" / "keys"))
    assert r.status_code == 403 and r.json()["detail"]["code"] == "protected_location", r.text


def test_where_the_portal_cannot_say_where_a_folder_is_on_disk_its_portal_path_is_refused_with_what_to_type(gw, monkeypatch):
    _real_home, doc = _home_chosen(gw, monkeypatch, host_known=False)      # document portal version 4: the launcher sends the portal path alone
    r = gw.confirm(str(doc / "Documents" / "qa-docs"))
    body = r.json()["detail"]
    assert r.status_code == 403 and body["code"] == "host_path_needed" and "path on your disk" in body["message"], r.text
    assert mine(gw) == []


@needs_non_root
def test_a_folder_that_stops_answering_does_not_hold_up_the_listing_and_is_said_to_be_not_answering(gw, monkeypatch):
    import threading
    import time as _time
    from agentic_os import desktop_sources as ds
    a = gw.folder("fine", files=("a.md",))
    b = gw.folder("hung-share", files=("b.md",))
    assert gw.pick(a).status_code == 200 and gw.pick(b).status_code == 200
    hung, calls = threading.Event(), []
    real_verify = ds._verify

    def verify(p):
        calls.append(p)
        if p == os.path.realpath(b):
            hung.wait(30)                                                  # a hung network or USB drive
            return None
        return real_verify(p)
    monkeypatch.setattr(ds, "_verify", verify)
    monkeypatch.setattr(ds, "RECHECK_WAIT", 0.3)
    try:
        t0 = _time.monotonic()
        listed = {s["location"]: s for s in mine(gw)}
        assert _time.monotonic() - t0 < 5
        assert listed[os.path.realpath(b)]["health"]["state"] == "error" and listed[os.path.realpath(b)]["access"]["reason"] == "slow"
        assert listed[os.path.realpath(a)]["health"]["state"] == "healthy"
        mine(gw)                                                           # asked again while the first check still hangs: no second check
        assert calls.count(os.path.realpath(b)) == 1
    finally:
        hung.set()


# ----------------------------------------------------------------------------------------------------------------------------------
# Windows real-build audit W-1: one folder the account may not read (icacls deny) and every document answer failed with "changed twice"
# ----------------------------------------------------------------------------------------------------------------------------------
def denying(monkeypatch, folder):
    """What an ACL deny does on Windows (and AppArmor in a snap), on any OS: listing the folder or opening anything in it is refused."""
    import builtins
    import io
    root = os.path.realpath(folder)

    def inside(p) -> bool:
        try:
            r = os.path.realpath(os.fspath(p))
        except (TypeError, ValueError):
            return False
        return r == root or r.startswith(root + os.sep)
    real_scandir, real_listdir, real_os_open, real_open = os.scandir, os.listdir, os.open, builtins.open

    def no(p):
        raise PermissionError(13, "Access is denied", os.fspath(p))
    monkeypatch.setattr(os, "scandir", lambda p=".": no(p) if inside(p) else real_scandir(p))
    monkeypatch.setattr(os, "listdir", lambda p=".": no(p) if inside(p) else real_listdir(p))
    monkeypatch.setattr(os, "open", lambda p, *a, **k: no(p) if inside(p) else real_os_open(p, *a, **k))
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: no(p) if isinstance(p, (str, bytes, os.PathLike)) and inside(p) else real_open(p, *a, **k))
    monkeypatch.setattr(io, "open", builtins.open)


def test_w1_a_folder_denied_after_registration_leaves_the_answer_from_the_readable_folder_and_names_the_denied_one(tmp_path, monkeypatch):
    pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")
    from tests._desktop_world import DesktopWorld
    from tests.test_contract_facts_consumer import A1, MSA, ask, facts_of
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    a = w.folder("Documents", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1})
    b = w.folder("QA-Denied", {"notes.md": "# notes\n\nNothing about fees here.\n"})
    assert w.register(a).status_code == 200 and w.register(b).status_code == 200
    q = "What Monthly Fee applies under the Master Services Agreement?"
    assert facts_of(ask(w, q))["monthly fee"]["value"] == "USD 16400"
    with monkeypatch.context() as m:
        denying(m, b)
        for _ in range(2):                                                   # asking again gives the same answer, never "ask again"
            reply = ask(w, q)
            blob = json.dumps(reply)
            assert "changed twice" not in blob and "snapshot_changed" not in blob, reply.get("text")
            # the readable folder is still quoted; the figure it may bear on is withheld, and why (owner decision D6)
            assert any(c.get("source", "").startswith("Documents") for c in reply["citations"])
            assert facts_of(reply)["monthly fee"]["value"] is None and "16400" not in blob
            assert "not shown because QA-Denied could not be read" in reply["text"]
            assert "Not searched: QA-Denied" in reply["text"] and reply["unreadable_folders"][0]["name"] == "QA-Denied"


def test_w1_a_folder_denied_before_registration_is_refused_and_the_other_folders_keep_answering(tmp_path, monkeypatch):
    pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")
    from tests._desktop_world import DesktopWorld
    from tests.test_contract_facts_consumer import A1, MSA, ask, facts_of
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    a = w.folder("Documents", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1})
    b = w.folder("QA-Denied", {"notes.md": "x\n"})
    assert w.register(a).status_code == 200
    with monkeypatch.context() as m:
        denying(m, b)
        r = w.register(b)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "not_readable", r.text
        reply = ask(w, "What Monthly Fee applies under the Master Services Agreement?")
        assert "changed twice" not in json.dumps(reply) and facts_of(reply)["monthly fee"]["value"] == "USD 16400"


@needs_non_root
def test_w1_a_folder_with_one_locked_subfolder_never_makes_the_answer_unstable(tmp_path, monkeypatch):
    """Partly readable (Degraded): the locked part is named as not read, and the readable folder is still quoted; the answer is never
    "changed twice, ask again". (The figures it may bear on are withheld: tests/test_d6_figure_coverage.py.)"""
    pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")
    from tests._desktop_world import DesktopWorld
    from tests.test_contract_facts_consumer import A1, MSA, ask
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    a = w.folder("Documents", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1})
    b = w.folder("Mixed", {"notes.md": "# notes\n\nNothing about fees here.\n"})
    (b / "private").mkdir()
    (b / "private" / "x.md").write_text("x\n")
    locked(b / "private")
    try:
        assert w.register(a).status_code == 200 and w.register(b).status_code == 200
        for _ in range(2):
            reply = ask(w, "What Monthly Fee applies under the Master Services Agreement?")
            blob = json.dumps(reply)
            assert "changed twice" not in blob and "snapshot_changed" not in blob, reply.get("text")
            part = reply.get("contract_facts_partial") or {}
            # the locked part is a part that was not read, as an unreadable file is (KN-5): named, with why; the folder read in full is
            # still quoted; the figures wait, because what was not read could amend them
            assert any(u.get("file") == "private/" and u.get("why") == "unreadable" for u in part.get("unread", [])), blob[:400]
            assert "Not read in Mixed" in reply["text"] and "private/" in reply["text"]
            assert [q.get("folder", "").split(" (")[0] for q in part.get("quoted", [])] == ["Documents"]
            assert any("Master_Services" in json.dumps(c) or "Amendment" in json.dumps(c) for c in reply.get("citations", [])), blob[:400]
    finally:
        os.chmod(b / "private", 0o700)
