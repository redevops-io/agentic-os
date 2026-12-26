"""The operating-system inventory of a built AppImage or snap (packaging/sbom/linux_bundle_inventory.py), the AppImage finishing step that puts the
packages' licence notices inside it (finalize_appimage.py), and the mirror of their exact Ubuntu source packages (ubuntu_sources.py).

The inventory is made from the artifact: every file is attributed to the application's own .deb, an Ubuntu package (exact version, source package
and source version), a generated cache or a bundling tool, or it is unresolved and refused. Offline; synthetic ELF, .deb and dpkg fixtures.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

from .linux_bundle_fixtures import appimage_runtime, deb, dpkg_root, elf

ROOT = Path(__file__).resolve().parents[1]
SBOM = ROOT / "packaging" / "sbom"


def _load(name: str):
    if str(SBOM) not in sys.path:
        sys.path.insert(0, str(SBOM))
    spec = importlib.util.spec_from_file_location(name, SBOM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


L = _load("linux_bundle_inventory")
U = _load("ubuntu_sources")
F = _load("finalize_appimage")
TOOLS = L.load_tools()
COPYRIGHT_A = b"Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\nLicense: LGPL-2.1+\n"
COPYRIGHT_B = b"License: GPL-2+\n"


# ── ELF ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_elf_build_id_needed_and_soname_are_read_from_the_program_headers():
    data = elf(b"\xab" * 20, needed=("libc.so.6", "libz.so.1"), soname="libfoo.so.1")
    assert L.elf_info(data) == {"build_id": "ab" * 20, "soname": "libfoo.so.1", "needed": ["libc.so.6", "libz.so.1"]}


def test_a_build_id_moved_by_patchelf_is_still_found_in_the_note_section():
    data = elf(b"\xcd" * 20, note_in_section_only=True)
    assert L.elf_info(data)["build_id"] == "cd" * 20


def test_not_elf_and_truncated_elf_give_none():
    assert L.elf_info(b"#!/bin/sh\n") is None
    assert L.elf_info(b"\x7fELF" + b"\0" * 10) is None


# ── .deb and dpkg ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_read_deb_gives_package_version_source_and_file_identities(tmp_path):
    lib = elf(b"\x01" * 20)
    d = deb(tmp_path / "a.deb", "libfoo1", "1.2-3ubuntu1", {"usr/lib/x86_64-linux-gnu/libfoo.so.1.2": lib,
                                                              "usr/lib/x86_64-linux-gnu/libfoo.so.1": ("link", "libfoo.so.1.2")},
            source="foo (1.2-3ubuntu1build2)")
    r = L.read_deb(d)
    assert (r["package"], r["version"], r["architecture"], r["source"], r["source_version"]) == ("libfoo1", "1.2-3ubuntu1", "amd64", "foo", "1.2-3ubuntu1build2")
    assert r["files"]["usr/lib/x86_64-linux-gnu/libfoo.so.1.2"]["build_id"] == "01" * 20
    assert r["files"]["usr/lib/x86_64-linux-gnu/libfoo.so.1"] == {"type": "symlink", "target": "libfoo.so.1.2"}


def test_source_defaults_to_the_package_and_its_version():
    assert L.source_of({"Package": "zlib1g", "Version": "1:1.3"}) == ("zlib1g", "1:1.3")
    assert L.source_of({"Package": "libgtk-3-0t64", "Version": "3.24.41-4ubuntu1.3", "Source": "gtk+3.0"}) == ("gtk+3.0", "3.24.41-4ubuntu1.3")


# ── a snap: staged .deb files ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _app_deb(tmp_path, launcher: bytes):
    return deb(tmp_path / "app.deb", "agentic-r0prime", "0.1.12", {"usr/bin/agentic-r0prime": launcher,
                                                                    "usr/lib/Agentic Apps R0-prime/Licenses/LICENSE": b"AGPL\n",
                                                                    "usr/share/icons/hicolor/32x32/apps/agentic-r0prime.png": b"PNG-ICON"})


def _write_tree(root: Path, files: dict):
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, tuple):
            p.symlink_to(content[1])
        else:
            p.write_bytes(content)


def _snap_case(tmp_path, extra=None, copyright_b=COPYRIGHT_B):
    launcher = elf(b"\x0a" * 20)
    app = _app_deb(tmp_path, launcher)
    staged = tmp_path / "stage_packages"
    staged.mkdir()
    lib = elf(b"\x02" * 20)
    deb(staged / "libfoo1.deb", "libfoo1", "1.2-3", {"usr/lib/x86_64-linux-gnu/libfoo.so.1": lib, "usr/share/doc/libfoo1/copyright": COPYRIGHT_A}, source="foo")
    deb(staged / "tool.deb", "foo-tools", "1.2-3", {"usr/bin/footool": b"#!/usr/bin/python3\nprint(1)\n", "usr/share/doc/foo-tools": ("link", "libfoo1")}, source="foo")
    deb(staged / "libbar.deb", "libbar0", "0.9-1", {"usr/lib/x86_64-linux-gnu/libbar.so.0": elf(b"\x03" * 20), "usr/share/doc/libbar0/copyright": COPYRIGHT_B})
    root = tmp_path / "snap"
    files = {"usr/bin/agentic-r0prime": launcher, "usr/lib/Agentic Apps R0-prime/Licenses/LICENSE": b"AGPL\n",
             "usr/lib/x86_64-linux-gnu/libfoo.so.1": lib, "usr/share/doc/libfoo1/copyright": COPYRIGHT_A,
             "usr/bin/footool": b"#!/usr/bin/env python3\nprint(1)\n",                       # rewritten by snapcraft: matches by path only
             "usr/share/doc/foo-tools": ("link", "libfoo1"),
             "usr/lib/x86_64-linux-gnu/libbar.so.0": elf(b"\x03" * 20), "usr/share/doc/libbar0/copyright": copyright_b,
             "bin/agentic-apps-snap": b"#!/bin/sh\n", "meta/snap.yaml": b"name: railsapps\n", "snap/command-chain/desktop-launch": b"#!/bin/bash\n"}
    files.update(extra or {})
    _write_tree(root, files)
    idx = L.debs_index(sorted(staged.glob("*.deb")))
    body = L.classify(L.walk(root), "snap", "amd64", L.first_party_index(app), idx, TOOLS, root)
    return body


def test_snap_files_are_attributed_to_the_staged_packages_and_the_application(tmp_path):
    body = _snap_case(tmp_path)
    by = {f["path"]: f for f in body["files"]}
    assert by["usr/bin/agentic-r0prime"]["origin"] == "first-party"
    assert by["usr/lib/x86_64-linux-gnu/libfoo.so.1"] | {} == by["usr/lib/x86_64-linux-gnu/libfoo.so.1"]
    assert (by["usr/lib/x86_64-linux-gnu/libfoo.so.1"]["package"], by["usr/lib/x86_64-linux-gnu/libfoo.so.1"]["match"]) == ("libfoo1", "sha256")
    assert (by["usr/bin/footool"]["package"], by["usr/bin/footool"]["match"]) == ("foo-tools", "path")
    assert by["meta/snap.yaml"]["origin"] == by["snap/command-chain/desktop-launch"]["origin"] == "generated"
    assert by["bin/agentic-apps-snap"]["origin"] == "first-party"
    pk = {p["package"]: p for p in body["packages"]}
    assert pk["libfoo1"]["notice"]["path"] == "usr/share/doc/libfoo1/copyright"
    assert pk["foo-tools"]["notice"] is not None, "a doc directory that links to another package's is followed"
    assert (pk["foo-tools"]["source"], pk["foo-tools"]["source_version"]) == ("foo", "1.2-3")
    assert body["unresolved"] == []
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, **body}
    assert L.problems(inv, TOOLS) == []
    assert L.sources_of(inv) == [{"source": "foo", "version": "1.2-3", "binaries": ["foo-tools=1.2-3", "libfoo1=1.2-3"]},
                                 {"source": "libbar0", "version": "0.9-1", "binaries": ["libbar0=0.9-1"]}]


def test_a_file_no_staged_package_or_the_application_ships_is_unresolved_and_refused(tmp_path):
    body = _snap_case(tmp_path, extra={"usr/bin/docker": elf(b"\x77" * 20)})
    assert body["unresolved"] == ["usr/bin/docker"]
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, **body}
    assert any("usr/bin/docker: not attributed" in p for p in L.problems(inv, TOOLS))


def test_a_copyright_file_that_is_not_the_packages_own_is_no_notice(tmp_path):
    body = _snap_case(tmp_path, copyright_b=b"something else\n")
    pk = {p["package"]: p for p in body["packages"]}
    assert pk["libbar0"]["notice"] is None
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, **body}
    assert any("libbar0 0.9-1: no licence notice" in p for p in L.problems(inv, TOOLS))


def test_a_package_the_tools_file_does_not_allow_in_an_artifact_kind_is_refused(tmp_path):
    body = _snap_case(tmp_path)
    tools = json.loads(json.dumps(TOOLS))
    tools["not_shipped"] = [{"package": "libbar0", "kinds": ["snap"], "why": "test"}]
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, **body}
    assert any("libbar0 0.9-1: must not be shipped in the snap (test)" in p for p in L.problems(inv, tools))


def test_an_inventory_of_another_artifact_is_refused():
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "a" * 64}, "files": [], "packages": [], "tools": [], "unresolved": []}
    assert any("not of this artifact" in p for p in L.problems(inv, TOOLS, artifact_sha256="b" * 64))


# ── an AppImage: the build machine's package database, flattened layout, patchelf'd binaries ───────────────────────────────────────────

def _appimage_case(tmp_path):
    host_lib = elf(b"\x05" * 20, soname="libgio-2.0.so.0", payload=b"original-runpath")
    host = dpkg_root(tmp_path / "host", [
        {"package": "libglib2.0-0t64", "version": "2.80.0-6ubuntu3.4", "source": "glib2.0",
         "files": {"usr/lib/x86_64-linux-gnu/libgio-2.0.so.0.8000.0": host_lib,
                   "usr/lib/x86_64-linux-gnu/libgio-2.0.so.0": ("link", "libgio-2.0.so.0.8000.0"),
                   "usr/share/doc/libglib2.0-0t64/copyright": COPYRIGHT_A}},
        {"package": "libglib2.0-dev", "version": "2.80.0-6ubuntu3.4", "source": "glib2.0",
         "files": {"usr/lib/x86_64-linux-gnu/libgio-2.0.so": ("link", "libgio-2.0.so.0"), "usr/share/doc/libglib2.0-dev/copyright": COPYRIGHT_A}},
        {"package": "gsettings-desktop-schemas", "version": "46.1-0ubuntu1", "arch": "all",
         "files": {"usr/share/glib-2.0/schemas/org.gnome.desktop.interface.gschema.xml": b"<schemalist/>",
                   "usr/share/doc/gsettings-desktop-schemas/copyright": COPYRIGHT_B}},
    ])
    launcher = elf(b"\x0a" * 20, payload=b"rpath-a")
    app = _app_deb(tmp_path, launcher)
    appdir = tmp_path / "appdir"
    patched = elf(b"\x05" * 20, soname="libgio-2.0.so.0", payload=b"$ORIGIN-runpath")      # same build ID, other bytes
    _write_tree(appdir, {"AppRun": b"#! /usr/bin/env bash\n# autogenerated by linuxdeploy\n", "AppRun.wrapped": elf(b"\x0b" * 20),
                         "apprun-hooks/linuxdeploy-plugin-gtk.sh": b"#! /usr/bin/env bash\n",
                         "Agentic Apps R0-prime.png": b"PNG-ICON", ".DirIcon": ("link", "Agentic Apps R0-prime.png"),
                         "usr/bin/agentic-r0prime": elf(b"\x0a" * 20, payload=b"rpath-b"),
                         "usr/lib/libgio-2.0.so.0": patched, "usr/lib/libgio-2.0.so": patched,
                         "usr/share/glib-2.0/schemas/org.gnome.desktop.interface.gschema.xml": b"<schemalist/>",
                         "usr/share/glib-2.0/schemas/gschemas.compiled": b"GVariant",
                         "usr/share/doc/libglib2.0-0t64/copyright": COPYRIGHT_A})
    return host, app, appdir


def test_appimage_libraries_are_matched_to_the_build_machines_packages_by_build_id(tmp_path):
    host, app, appdir = _appimage_case(tmp_path)
    idx = L.host_index(host)
    body = L.classify(L.walk(appdir), "appimage", "amd64", L.first_party_index(app), idx, TOOLS, appdir)
    by = {f["path"]: f for f in body["files"]}
    assert (by["usr/lib/libgio-2.0.so.0"]["package"], by["usr/lib/libgio-2.0.so.0"]["match"]) == ("libglib2.0-0t64", "build-id")
    assert by["usr/lib/libgio-2.0.so"]["package"] == "libglib2.0-0t64", "a -dev symlink name is attributed to the package of the real file"
    assert by["usr/bin/agentic-r0prime"]["origin"] == "first-party" and by["usr/bin/agentic-r0prime"]["match"] == "build-id"
    assert by["Agentic Apps R0-prime.png"]["origin"] == "first-party"
    assert {by[p]["tool"] for p in ("AppRun", "AppRun.wrapped", "apprun-hooks/linuxdeploy-plugin-gtk.sh")} == \
        {"linuxdeploy-apprun", "appimagekit-apprun", "linuxdeploy-plugin-gtk"}
    assert by["usr/share/glib-2.0/schemas/gschemas.compiled"]["origin"] == "generated"
    pk = {p["package"]: p for p in body["packages"]}
    assert set(pk) == {"libglib2.0-0t64", "gsettings-desktop-schemas"}
    assert (pk["libglib2.0-0t64"]["source"], pk["libglib2.0-0t64"]["source_version"]) == ("glib2.0", "2.80.0-6ubuntu3.4")
    assert pk["libglib2.0-0t64"]["notice"] and pk["gsettings-desktop-schemas"]["notice"] is None
    assert body["unresolved"] == []


def test_an_appimage_library_with_other_bytes_and_another_build_id_is_unresolved(tmp_path):
    host, app, appdir = _appimage_case(tmp_path)
    (appdir / "usr/lib/libgio-2.0.so.0").write_bytes(elf(b"\x06" * 20))
    body = L.classify(L.walk(appdir), "appimage", "amd64", L.first_party_index(app), L.host_index(host), TOOLS, appdir)
    assert "usr/lib/libgio-2.0.so.0" in body["unresolved"]


def test_the_appimage_runtime_is_identified_by_the_commit_in_its_bytes(tmp_path):
    rt = appimage_runtime("fedfad5")
    img = tmp_path / "x.AppImage"
    img.write_bytes(rt + b"hsqs" + b"\0" * 100)
    facts = L.runtime_facts(img)
    assert (facts["offset"], facts["type2_runtime_commit"], facts["squashfuse_version"]) == (len(rt), "fedfad5", "0.5.2")
    assert facts["sha256"] == hashlib.sha256(rt).hexdigest()
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "appimage", "sha256": "0" * 64}, "files": [], "packages": [], "tools": [], "unresolved": [],
           "runtime": facts}
    probs = L.problems(inv, TOOLS)
    assert not any("type2-runtime commit" in p for p in probs)
    assert any("libfuse 3.15.0 (LGPL-2.1): no licence text" in p for p in probs)
    inv["runtime"] = dict(facts, type2_runtime_commit="0000000")
    assert any("type2-runtime commit 0000000) has no source entry" in p for p in L.problems(inv, TOOLS))


def test_an_appimage_without_squashfs_after_the_runtime_is_refused(tmp_path):
    img = tmp_path / "x.AppImage"
    img.write_bytes(appimage_runtime() + b"nope")
    with pytest.raises(L.Refused):
        L.runtime_facts(img)


# ── the tools file and the texts it ships ────────────────────────────────────────────────────────────────────────────────────────────

def test_every_tool_and_runtime_text_in_the_repository_is_the_one_the_tools_file_names():
    spec = TOOLS["kinds"]["appimage"]
    texts = [(t["text"], t["text_sha256"]) for t in spec["tools"]] + [(t["text"], t["text_sha256"]) for t in spec["runtime"]["texts"]]
    for name, sha in texts:
        assert hashlib.sha256((ROOT / TOOLS["texts_dir"] / name).read_bytes()).hexdigest() == sha, name
    for t in spec["tools"]:
        assert t["notice"] == f"{spec['notice_dir']}/{t['text']}"
    for commit, entry in spec["runtime"]["type2_runtime_commits"].items():
        assert re.fullmatch(r"[0-9a-f]{40}", commit)
        assert any(s["kind"] == "git-archive" and s["commit"] == commit for s in entry["sources"])
        assert all(re.fullmatch(r"[0-9a-f]{64}", s["sha256"]) for s in entry["sources"] if s["kind"] == "url")


def test_finalize_refuses_a_tool_text_that_is_not_the_named_one(tmp_path, monkeypatch):
    tools = json.loads(json.dumps(TOOLS))
    tools["kinds"]["appimage"]["tools"][0]["text_sha256"] = "0" * 64
    with pytest.raises(L.Refused):
        F.add_tool_texts(tmp_path, tools)
    n = F.add_tool_texts(tmp_path / "ok", TOOLS)
    assert n == len(TOOLS["kinds"]["appimage"]["tools"]) + len(TOOLS["kinds"]["appimage"]["runtime"]["texts"])


def test_finalize_copies_each_attributed_packages_own_copyright_file(tmp_path):
    host, app, appdir = _appimage_case(tmp_path)
    left = F.add_package_notices(appdir, L.host_index(host), "amd64", L.first_party_index(app), TOOLS, host)
    assert left == []
    assert (appdir / "usr/share/doc/gsettings-desktop-schemas/copyright").read_bytes() == COPYRIGHT_B


# ── the wiring ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_build_launcher_finalizes_the_appimage_before_the_manifest_records_its_hash():
    text = (ROOT / "packaging" / "build-launcher.sh").read_text()
    assert text.index("finalize_appimage.py") < text.index("build_manifest.py")
    assert "linux-appimage-inventory-$DARCH.json" in text


def test_native_packaging_mirrors_the_appimage_sources_from_both_inventories():
    wf = (ROOT / ".github" / "workflows" / "native-packaging.yml").read_text()
    assert "squashfs-tools" in wf and "packaging/dist/linux-bundle/*.json" in wf
    job = wf.split("  appimage-sources:", 1)[1].split("\n  acceptance-ubuntu:", 1)[0]
    assert "linux_bundle_inventory.py check" in job and "ubuntu_sources.py fetch" in job and "--online" in job
    assert "name: linux-appimage-sources" in job


def test_the_snap_build_inventories_the_snap_from_the_staged_debs_and_mirrors_their_sources():
    wf = (ROOT / ".github" / "workflows" / "snap-railsapps.yml").read_text()
    assert "--resolver debs --debs parts/app/stage_packages" in wf and "--kind snap" in wf
    job = wf.split("  snap-sources:", 1)[1].split("\n  publish:", 1)[0]
    assert "ubuntu_sources.py fetch" in job and "--online" in job and "name: snap-sources" in job
    assert "-usr/share/doc/docker.io" not in (ROOT / "snap" / "snapcraft.yaml").read_text(), "the docker.io copyright and NOTICE files stay in the snap"


# ── the source mirror ────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _fake_archive(files: dict, dsc_name="foo_1.2-3.dsc", dsc_extra=""):
    """files: {name: bytes}; the .dsc lists the other files' sha256 (+ dsc_extra lines)."""
    lines = [f" {hashlib.sha256(b).hexdigest()} {len(b)} {n}" for n, b in sorted(files.items())]
    dsc = ("Format: 3.0 (quilt)\nSource: foo\nChecksums-Sha256:\n" + "\n".join(lines) + "\n" + dsc_extra).encode()
    allf = dict(files, **{dsc_name: dsc})
    base = "https://launchpad.net/ubuntu/+archive/primary/+sourcefiles/foo/1.2-3/"

    def get_json(url):
        if "getPublishedSources" in url:
            return {"entries": [{"source_package_name": "foo", "source_package_version": "1.2-3", "self_link": "https://api.launchpad.net/pub/1"}]}
        return [{"url": base + n, "sha256": hashlib.sha256(b).hexdigest(), "size": len(b)} for n, b in allf.items()]

    def get(url):
        return allf[url.rsplit("/", 1)[-1]]
    return get, get_json


def test_fetch_writes_the_archives_files_checked_against_the_publishing_record_and_the_dsc(tmp_path):
    get, get_json = _fake_archive({"foo_1.2.orig.tar.xz": b"orig", "foo_1.2-3~bpo.debian.tar.xz": b"deb"})
    recs = U.fetch_ubuntu("foo", "1.2-3", tmp_path, get, get_json)
    names = {r["name"]: r["asset"] for r in recs}
    assert names["foo_1.2-3~bpo.debian.tar.xz"] == "foo_1.2-3_bpo.debian.tar.xz"
    assert (tmp_path / "foo_1.2.orig.tar.xz").read_bytes() == b"orig"


def test_fetch_refuses_bytes_that_are_not_the_published_ones(tmp_path):
    get, get_json = _fake_archive({"foo_1.2.orig.tar.xz": b"orig"})
    with pytest.raises(U.Refused):
        U.fetch_ubuntu("foo", "1.2-3", tmp_path, lambda url: b"tampered" if "orig" in url else get(url), get_json)


def test_fetch_refuses_a_dsc_that_lists_a_file_the_archive_does_not_have(tmp_path):
    get, get_json = _fake_archive({"foo_1.2.orig.tar.xz": b"orig"}, dsc_extra=f" {'0' * 64} 3 foo_1.2.orig-extra.tar.xz\n")
    with pytest.raises(U.Refused):
        U.fetch_ubuntu("foo", "1.2-3", tmp_path, get, get_json)


def test_a_version_the_archive_does_not_publish_is_refused(tmp_path):
    with pytest.raises(U.Refused):
        U.launchpad_files("foo", "9.9-9", lambda url: {"entries": []})


def test_verify_checks_every_file_and_that_each_inventorys_sources_are_in_the_index(tmp_path):
    get, get_json = _fake_archive({"foo_1.2.orig.tar.xz": b"orig"})
    inv = {"schema": L.SCHEMA, "artifact": {"name": "x.snap", "sha256": "1" * 64, "kind": "snap", "arch": "amd64"}, "unresolved": [],
           "packages": [{"package": "libfoo1", "version": "1.2-3", "architecture": "amd64", "source": "foo", "source_version": "1.2-3", "files": []}]}
    out = tmp_path / "out"
    index = U.fetch([inv], out, TOOLS, get, get_json)
    assert U.verify(index, out, [inv], online=True, get_json=get_json) == []
    (out / "foo_1.2.orig.tar.xz").write_bytes(b"changed")
    assert any("sha256 or size differs" in p for p in U.verify(index, out, [inv]))
    other = json.loads(json.dumps(inv))
    other["packages"][0]["source_version"] = "1.2-4"
    assert any("needs foo 1.2-4, which is not in the index" in p for p in U.verify(index, out, [other]))


def test_fetch_refuses_an_inventory_with_unattributed_files(tmp_path):
    inv = {"schema": L.SCHEMA, "artifact": {"name": "x.snap", "sha256": "1" * 64, "kind": "snap", "arch": "amd64"}, "unresolved": ["usr/bin/x"], "packages": []}
    with pytest.raises(U.Refused):
        U.fetch([inv], tmp_path, TOOLS, lambda u: b"", lambda u: {})


def test_downloads_only_from_the_archive_and_github():
    with pytest.raises(U.Refused):
        U._get("https://example.org/x.tar.gz")


# ── review fixes ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_staged_elf_file_with_other_bytes_is_never_attributed_by_path_alone(tmp_path):
    body = _snap_case(tmp_path, extra={"usr/lib/x86_64-linux-gnu/libbar.so.0": elf(b"\x99" * 20)})
    assert "usr/lib/x86_64-linux-gnu/libbar.so.0" in body["unresolved"]


def test_merged_usr_a_package_listing_lib_is_matched_through_usr_lib(tmp_path):
    root = tmp_path / "host"
    (root / "usr" / "lib").mkdir(parents=True)
    (root / "lib").symlink_to("usr/lib")
    lib = elf(b"\x31" * 20)
    dpkg_root(root, [{"package": "libold1", "version": "1.0-1", "files": {"lib/x86_64-linux-gnu/libold.so.1.0": lib,
                                                                         "lib/x86_64-linux-gnu/libold.so.1": ("link", "libold.so.1.0")}}])
    idx = L.host_index(root)
    c, how = idx.match({"path": "usr/lib/libold.so.1", "sha256": hashlib.sha256(lib).hexdigest(), "elf": True, "build_id": "31" * 20}, True, False)
    assert c is not None and c.pkg["package"] == "libold1" and how == "sha256"


def test_the_same_bytes_in_two_packages_are_recorded_as_such(tmp_path):
    launcher = elf(b"\x0a" * 20)
    app = _app_deb(tmp_path, launcher)
    staged = tmp_path / "st"
    staged.mkdir()
    deb(staged / "a.deb", "pkg-a", "1", {"usr/share/x/data.txt": b"same", "usr/share/doc/pkg-a/copyright": b"A"})
    deb(staged / "b.deb", "pkg-b", "1", {"usr/share/x/data.txt": b"same", "usr/share/doc/pkg-b/copyright": b"B"})
    root = tmp_path / "snap"
    _write_tree(root, {"usr/share/x/data.txt": b"same"})
    body = L.classify(L.walk(root), "snap", "amd64", L.first_party_index(app), L.debs_index(sorted(staged.glob("*.deb"))), TOOLS, root)
    rec = body["files"][0]
    assert rec["origin"] == "package" and rec["also_in"] == ["pkg-b=1"]


def test_the_repacked_runtime_has_its_digest_zeroed_and_nothing_else_changed():
    rt = bytearray(appimage_runtime())
    # give the synthetic runtime a .digest_md5 section: rebuild its section table with a name table
    import struct
    names = b"\0.shstrtab\0.digest_md5\0"
    digest = b"\x55" * 16
    body = bytes(rt[:64]) + b"\0" * 64
    names_off, digest_off = len(body), len(body) + len(names)
    body += names + digest
    body += b"\0" * (-len(body) % 8)
    shoff = len(body)
    sh = b"\0" * 64
    sh += struct.pack("<IIQQQQIIQQ", 1, 3, 0, 0, names_off, len(names), 0, 0, 1, 0)
    sh += struct.pack("<IIQQQQIIQQ", 11, 1, 0, 0, digest_off, 16, 0, 0, 1, 0)
    hdr = bytearray(body[:64])
    struct.pack_into("<Q", hdr, 0x28, shoff)
    struct.pack_into("<HHH", hdr, 0x3A, 64, 3, 1)
    full = bytes(hdr) + body[64:] + sh
    out = F.runtime_without_digest(full)
    assert len(out) == len(full) and out[digest_off:digest_off + 16] == b"\0" * 16
    assert out[:digest_off] == full[:digest_off] and out[digest_off + 16:] == full[digest_off + 16:]


def test_build_launcher_finalizes_only_this_versions_appimage():
    text = (ROOT / "packaging" / "build-launcher.sh").read_text()
    assert '*_"$VER"_*.AppImage' in text and '*_"$VER"_*.deb' in text


# -- the snap's own staged-packages record (snap/local/record-staged-packages.sh): versions float with noble-updates ---------------------

TSV_HEAD = "package\tversion\tarchitecture\tsource\tsource_version\n"


def test_the_staged_record_and_its_apache_text_are_attributed_and_the_record_is_read(tmp_path):
    tsv = L.STAGED_RECORD_MARKER + "\n" + TSV_HEAD + "foo-tools\t1.2-3\tamd64\tfoo\t1.2-3\nlibbar0\t0.9-1\tamd64\tlibbar0\t0.9-1\nlibfoo1\t1.2-3\tamd64\tfoo\t1.2-3\n"
    body = _snap_case(tmp_path, extra={"usr/share/doc/railsapps/staged-packages.tsv": tsv.encode(), "usr/share/doc/railsapps/Apache-2.0": b"Apache\n"})
    by = {f["path"]: f for f in body["files"]}
    assert by["usr/share/doc/railsapps/staged-packages.tsv"]["origin"] == "generated"
    assert by["usr/share/doc/railsapps/Apache-2.0"]["origin"] == "notice"
    rec = L.staged_record(tmp_path / "snap", TOOLS)
    assert rec["path"] == "usr/share/doc/railsapps/staged-packages.tsv" and len(rec["rows"]) == 3 and not rec["malformed"] and rec["reconciled"]
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, "resolver": "staged-debs", "staged_record": rec, **body}
    assert L.problems(inv, TOOLS) == []


def test_a_snap_whose_record_disagrees_with_its_staged_debs_or_has_none_is_refused(tmp_path):
    body = _snap_case(tmp_path)
    base = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, "resolver": "staged-debs", **body}
    assert any("carries no record of its staged packages" in p for p in L.problems(base, TOOLS))
    rows = [{"package": "foo-tools", "version": "1.2-3", "architecture": "amd64", "source": "foo", "source_version": "1.2-3"},
            {"package": "libfoo1", "version": "1.2-4", "architecture": "amd64", "source": "foo", "source_version": "1.2-4"}]
    probs = L.problems({**base, "staged_record": {"path": "x", "rows": rows, "malformed": False}}, TOOLS)
    assert any("libfoo1: the staged-packages record says 1.2-4" in p for p in probs)
    assert any("libbar0 0.9-1: ships files but is not in the snap's staged-packages record" in p for p in probs)
    # another resolver (the host's dpkg, or the archive for a snap built before the record existed): not required, but checked when present
    assert not any("staged-packages" in p for p in L.problems({**base, "resolver": "host-dpkg"}, TOOLS))
    probs = L.problems({**base, "resolver": "host-dpkg", "staged_record": {"path": "x", "rows": rows, "malformed": False}}, TOOLS)
    assert any("libfoo1: the staged-packages record says 1.2-4" in p for p in probs)


def test_a_malformed_or_linked_staged_record_is_refused(tmp_path):
    d = tmp_path / "usr/share/doc/railsapps"
    d.mkdir(parents=True)
    f = d / "staged-packages.tsv"
    for text in ("pkg\tversion\n", TSV_HEAD + "a\t1\tamd64\ta\t1\textra\n", TSV_HEAD + "a\t1\tamd64\ta\t1\na\t2\tamd64\ta\t2\n",
                 TSV_HEAD + "a\t1\tamd64\t\t1\n"):
        f.write_text(text)
        assert L.staged_record(tmp_path, TOOLS)["malformed"] is True, text
    f.write_text(TSV_HEAD + "a\t1:2.0-1\tamd64\ta-src\t2.0-1\n")
    assert L.staged_record(tmp_path, TOOLS) == {"path": "usr/share/doc/railsapps/staged-packages.tsv", "malformed": False, "reconciled": False,
                                                "rows": [{"package": "a", "version": "1:2.0-1", "architecture": "amd64", "source": "a-src", "source_version": "2.0-1"}]}
    f.unlink()
    f.symlink_to("/etc/passwd")
    assert L.staged_record(tmp_path, TOOLS) is None
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, "resolver": "staged-debs", "files": [], "packages": [],
           "unresolved": [], "tools": [], "staged_record": {"path": "x", "rows": [], "malformed": True}}
    assert any("not the staged-packages table" in p for p in L.problems(inv, TOOLS))


def _record_inv(tmp_path, tsv: str, resolver="staged-debs", extra=None):
    tmp_path.mkdir(parents=True)
    body = _snap_case(tmp_path, extra={"usr/share/doc/railsapps/staged-packages.tsv": tsv.encode(), **(extra or {})})
    return {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, "resolver": resolver,
            "staged_record": L.staged_record(tmp_path / "snap", TOOLS), **body}


SHIPPED_ROWS = "foo-tools\t1.2-3\tamd64\tfoo\t1.2-3\nlibbar0\t0.9-1\tamd64\tlibbar0\t0.9-1\nlibfoo1\t1.2-3\tamd64\tfoo\t1.2-3\n"


def test_a_reconciled_record_must_name_exactly_what_ships_and_a_fresh_build_must_carry_one(tmp_path):
    """packaging/sbom/prime_record.py rewrites the record after the gpu cleanup: from then on a row whose package ships nothing is refused,
    and so is a notice copy of such a package; a build inventoried from its own staged .debs must carry such a record."""
    marked = L.STAGED_RECORD_MARKER + "\n" + TSV_HEAD
    assert L.problems(_record_inv(tmp_path / "a", marked + SHIPPED_ROWS), TOOLS) == []
    gone = "libsensors5\t1:3.6.0-9build1\tamd64\tlm-sensors\t1:3.6.0-9build1\n"
    probs = L.problems(_record_inv(tmp_path / "b", marked + SHIPPED_ROWS + gone), TOOLS)
    assert probs == ["libsensors5 1:3.6.0-9build1: in the snap's staged-packages record, but the snap ships none of its files"]
    copy = {"usr/share/doc/railsapps/package-notices/libsensors5/copyright": COPYRIGHT_B}
    probs = L.problems(_record_inv(tmp_path / "c", marked + SHIPPED_ROWS, extra=copy), TOOLS)
    assert probs == ["usr/share/doc/railsapps/package-notices/libsensors5: a notice copy of a package the snap ships no file of"]
    probs = L.problems(_record_inv(tmp_path / "d", TSV_HEAD + SHIPPED_ROWS), TOOLS)
    assert len(probs) == 1 and "not reconciled with what the snap ships" in probs[0]
    # a snap built before the record was reconciled, inventoried from the archive (the historical backfills): the one-way rule only
    assert L.problems(_record_inv(tmp_path / "e", TSV_HEAD + SHIPPED_ROWS + gone, resolver="ubuntu-archive"), TOOLS) == []
    # still both ways: a package that ships files must be a row
    probs = L.problems(_record_inv(tmp_path / "f", marked + "".join(r + "\n" for r in SHIPPED_ROWS.splitlines() if not r.startswith("libbar0"))), TOOLS)
    assert probs == ["libbar0 0.9-1: ships files but is not in the snap's staged-packages record"]


def test_source_asset_names_carry_only_characters_github_keeps():
    assert U.asset_name("gtk+3.0_3.24.41-4ubuntu1.3.debian.tar.xz") == "gtk_3.0_3.24.41-4ubuntu1.3.debian.tar.xz"
    assert U.asset_name("docker.io-app_29.1.3-0ubuntu3~24.04.2.dsc") == "docker.io-app_29.1.3-0ubuntu3_24.04.2.dsc"


# ── the AppImage carries no libjbig (owner ruling 2026-12-25): the TIFF loader chain is removed ───────────────────────────────────────

LOADERS_CACHE = '''# GdkPixbuf Image Loader Modules file
#
"libpixbufloader-png.so"
"png" 5 "gdk-pixbuf" "PNG" "LGPL"
"image/png" ""

"libpixbufloader-tiff.so"
"tiff" 5 "gdk-pixbuf" "TIFF" "LGPL"
"image/tiff" ""

'''


def _tiff_tree(tmp_path, webkit_needs=()):
    root = tmp_path / "appdir"
    _write_tree(root, {
        "usr/lib/gdk-pixbuf-2.0/2.10.0/loaders/libpixbufloader-tiff.so": elf(b"\x20" * 20, needed=("libtiff.so.6",)),
        "usr/lib/gdk-pixbuf-2.0/2.10.0/loaders/libpixbufloader-png.so": elf(b"\x21" * 20, needed=("libpng16.so.16",)),
        "usr/lib/libpixbufloader-tiff.so": ("link", "gdk-pixbuf-2.0/2.10.0/loaders/libpixbufloader-tiff.so"),
        "usr/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache": LOADERS_CACHE.encode(),
        "usr/lib/libtiff.so.6": elf(b"\x22" * 20, needed=("libjbig.so.0", "libLerc.so.4", "libdeflate.so.0", "libjpeg.so.8")),
        "usr/lib/libjbig.so.0": elf(b"\x23" * 20), "usr/lib/libLerc.so.4": elf(b"\x24" * 20), "usr/lib/libdeflate.so.0": elf(b"\x25" * 20),
        "usr/lib/libjpeg.so.8": elf(b"\x26" * 20), "usr/lib/libpng16.so.16": elf(b"\x27" * 20),
        "usr/lib/libwebkit2gtk-4.1.so.0": elf(b"\x28" * 20, needed=("libjpeg.so.8",) + tuple(webkit_needs)),
    })
    return root


def test_the_tiff_loader_and_the_libraries_only_it_needed_are_removed(tmp_path):
    root = _tiff_tree(tmp_path)
    gone = F.remove_unneeded(root, TOOLS)
    for p in ("usr/lib/gdk-pixbuf-2.0/2.10.0/loaders/libpixbufloader-tiff.so", "usr/lib/libpixbufloader-tiff.so", "usr/lib/libtiff.so.6",
              "usr/lib/libjbig.so.0", "usr/lib/libLerc.so.4", "usr/lib/libdeflate.so.0"):
        assert p in gone and not (root / p).exists() and not (root / p).is_symlink()
    assert (root / "usr/lib/libjpeg.so.8").exists(), "a library others still need stays"
    cache = (root / "usr/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache").read_text()
    assert "tiff" not in cache and '"libpixbufloader-png.so"' in cache


def test_a_library_another_file_still_needs_is_kept_and_libjbig_is_then_refused_by_the_inventory(tmp_path):
    root = _tiff_tree(tmp_path, webkit_needs=("libjbig.so.0",))
    F.remove_unneeded(root, TOOLS)
    assert (root / "usr/lib/libjbig.so.0").exists() and not (root / "usr/lib/libtiff.so.6").exists()
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "appimage", "sha256": "0" * 64}, "files": [], "tools": [], "unresolved": [],
           "packages": [{"package": "libjbig0", "version": "2.1-6.1ubuntu2", "architecture": "amd64", "source": "jbigkit",
                         "source_version": "2.1-6.1ubuntu2", "notice": {"path": "usr/share/doc/libjbig0/copyright", "sha256": "0" * 64}, "files": []}]}
    assert any("libjbig0 2.1-6.1ubuntu2: must not be shipped in the appimage" in p for p in L.problems(inv, TOOLS))


def test_libjbig_is_listed_as_not_shipped_in_the_appimage_and_the_snap():
    entry = [d for d in TOOLS["not_shipped"] if d["package"] == "libjbig0"]
    assert entry and sorted(entry[0]["kinds"]) == ["appimage", "snap"]
    for kind in ("appimage", "snap"):
        assert "libpixbufloader-tiff.so" in TOOLS["kinds"][kind]["remove"]["loaders"]
        assert "libjbig.so.0" in TOOLS["kinds"][kind]["remove"]["then_unused"]


def test_an_unreadable_elf_stops_the_removal_and_unrelated_dangling_links_are_left_alone(tmp_path):
    root = _tiff_tree(tmp_path)
    (root / "usr/lib/unrelated.so").symlink_to("does-not-exist.so")
    F.remove_unneeded(root, TOOLS)
    assert (root / "usr/lib/unrelated.so").is_symlink(), "only links to what this step removed are removed"
    root2 = _tiff_tree(tmp_path / "2")
    (root2 / "usr/lib/broken.so").write_bytes(b"\x7fELF" + b"\0" * 8)
    with pytest.raises(L.Refused, match="cannot be read"):
        F.remove_unneeded(root2, TOOLS)


# ── the snap carries no libjbig either: the staged TIFF loader chain is removed in override-build (bundle_prune.py) ───────────────────

P = _load("bundle_prune")
TRI = "usr/lib/x86_64-linux-gnu"
LOADERS = f"{TRI}/gdk-pixbuf-2.0/2.10.0/loaders"


def _staged_tiff_chain(tmp_path, webkit_needs=()):
    """A part install directory as snapcraft unpacks the staged packages into it (the real file behind each SONAME link, the packages' docs),
    and the staged .deb files those came from."""
    pkgs = {
        "libgdk-pixbuf-2.0-0": {f"{LOADERS}/libpixbufloader-tiff.so": elf(b"\x30" * 20, needed=("libtiff.so.6",)),
                                f"{LOADERS}/libpixbufloader-bmp.so": elf(b"\x31" * 20),
                                "usr/share/doc/libgdk-pixbuf-2.0-0/copyright": COPYRIGHT_A},
        "libtiff6": {f"{TRI}/libtiff.so.6.0.1": elf(b"\x32" * 20, needed=("libjbig.so.0", "libLerc.so.4", "libdeflate.so.0", "libjpeg.so.8"),
                                                     soname="libtiff.so.6"),
                     f"{TRI}/libtiff.so.6": ("link", "libtiff.so.6.0.1"),
                     "usr/share/doc/libtiff6/copyright": COPYRIGHT_A, "usr/share/doc/libtiff6/changelog.Debian.gz": b"x"},
        "libjbig0": {f"{TRI}/libjbig.so.0": elf(b"\x33" * 20, soname="libjbig.so.0"),
                     "usr/share/doc/libjbig0/copyright": COPYRIGHT_B, "usr/share/doc/libjbig0/changelog.Debian.gz": b"x"},
        "liblerc4": {f"{TRI}/libLerc.so.4": elf(b"\x34" * 20, soname="libLerc.so.4"),
                     "usr/share/doc/liblerc4/copyright": COPYRIGHT_A, "usr/share/doc/liblerc4/NOTICE": b"n"},
        "libdeflate0": {f"{TRI}/libdeflate.so.0": elf(b"\x35" * 20, soname="libdeflate.so.0"),
                        "usr/share/doc/libdeflate0/copyright": COPYRIGHT_A},
        "libjpeg-turbo8": {f"{TRI}/libjpeg.so.8.2.2": elf(b"\x36" * 20, soname="libjpeg.so.8"), f"{TRI}/libjpeg.so.8": ("link", "libjpeg.so.8.2.2"),
                           "usr/share/doc/libjpeg-turbo8/copyright": COPYRIGHT_A},
        "libwebkit2gtk-4.1-0": {f"{TRI}/libwebkit2gtk-4.1.so.0": elf(b"\x37" * 20, needed=("libjpeg.so.8",) + tuple(webkit_needs)),
                                "usr/share/doc/libwebkit2gtk-4.1-0/copyright": COPYRIGHT_A},
    }
    root, debs = tmp_path / "install", tmp_path / "stage_packages"
    debs.mkdir(parents=True)
    for name, files in pkgs.items():
        deb(debs / f"{name}.deb", name, "1.0-1", files)
        _write_tree(root, files)
    _write_tree(root, {"usr/bin/agentic-r0prime": elf(b"\x38" * 20, needed=("libwebkit2gtk-4.1.so.0",))})
    return root, debs


def test_the_snap_loses_the_tiff_loader_and_the_packages_only_it_needed_whole(tmp_path):
    root, debs = _staged_tiff_chain(tmp_path)
    removed_pkgs, paths = P.prune_snap(root, debs, TOOLS)
    assert removed_pkgs == ["libdeflate0", "libjbig0", "liblerc4", "libtiff6"]
    for rel in (f"{LOADERS}/libpixbufloader-tiff.so", f"{TRI}/libtiff.so.6.0.1", f"{TRI}/libtiff.so.6", f"{TRI}/libjbig.so.0",
                "usr/share/doc/libjbig0/copyright", "usr/share/doc/liblerc4/NOTICE"):
        assert rel in paths and not os.path.lexists(root / rel), rel
    assert not (root / "usr/share/doc/libjbig0").exists() and not (root / "usr/share/doc/libtiff6").exists()
    assert not [p for p in root.rglob("*") if "jbig" in p.name], "no libjbig anywhere in the snap"
    assert (root / f"{LOADERS}/libpixbufloader-bmp.so").exists() and (root / "usr/share/doc/libgdk-pixbuf-2.0-0/copyright").exists(), \
        "a package that keeps files keeps its notice and stays in the record"
    assert (root / f"{TRI}/libjpeg.so.8").is_symlink() and (root / f"{TRI}/libjpeg.so.8.2.2").exists()


def test_a_library_the_snap_still_needs_stays_with_its_package(tmp_path):
    root, debs = _staged_tiff_chain(tmp_path, webkit_needs=("libdeflate.so.0",))
    removed_pkgs, _ = P.prune_snap(root, debs, TOOLS)
    assert removed_pkgs == ["libjbig0", "liblerc4", "libtiff6"]
    assert (root / f"{TRI}/libdeflate.so.0").exists() and (root / "usr/share/doc/libdeflate0/copyright").exists()


def test_the_build_refuses_a_snap_that_would_keep_libjbig(tmp_path):
    root, debs = _staged_tiff_chain(tmp_path, webkit_needs=("libjbig.so.0",))
    with pytest.raises(L.Refused, match="not to be shipped in the snap: libjbig0"):
        P.prune_snap(root, debs, TOOLS)
    assert (root / f"{TRI}/libjbig.so.0").exists(), "a library something still needs is never removed"


def test_the_prune_command_writes_the_packages_removed_whole(tmp_path):
    root, debs = _staged_tiff_chain(tmp_path)
    out = tmp_path / "build" / "removed-packages.txt"
    assert P.main(["snap", "--root", str(root), "--debs", str(debs), "--removed-packages", str(out)]) == 0
    assert out.read_text().splitlines() == ["libdeflate0", "libjbig0", "liblerc4", "libtiff6"]
    assert P.main(["snap", "--root", str(root), "--debs", str(tmp_path / "none"), "--removed-packages", str(out)]) == 2


def test_the_inventory_refuses_libjbig_in_a_snap_whether_it_ships_files_or_is_only_in_the_record():
    row = {"package": "libjbig0", "version": "2.1-6.1ubuntu2", "architecture": "amd64", "source": "jbigkit", "source_version": "2.1-6.1ubuntu2"}
    base = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, "files": [], "tools": [], "unresolved": [], "resolver": "staged-debs"}
    shipped = dict(base, packages=[dict(row, notice={"path": "usr/share/doc/libjbig0/copyright", "sha256": "0" * 64}, files=[f"{TRI}/libjbig.so.0"])],
                   staged_record={"path": "usr/share/doc/railsapps/staged-packages.tsv", "rows": [row], "malformed": False})
    assert any("libjbig0 2.1-6.1ubuntu2: must not be shipped in the snap" in p for p in L.problems(shipped, TOOLS))
    recorded = dict(base, packages=[], staged_record={"path": "usr/share/doc/railsapps/staged-packages.tsv", "rows": [row], "malformed": False})
    assert any("listed in the snap's staged-packages record, must not be shipped in the snap" in p for p in L.problems(recorded, TOOLS))
    assert not L.problems(dict(base, packages=[], staged_record={"path": "usr/share/doc/railsapps/staged-packages.tsv", "rows": [], "malformed": False,
                                                                 "reconciled": True}), TOOLS)


# ── every staged package carries its notice in the snap, though the gnome extension's gpu-2404 cleanup deletes documentation ─────────────

N = _load("package_notices")
TINFO_COPYRIGHT = b"Format: copyright-format/1.0\nFiles: *\nLicense: X11\n"
SENSORS_COPYRIGHT = b"License: LGPL-2.1+ and GPL-2+\n"


def _gap_case(tmp_path, tinfo_source="ncurses (6.4+20240113-1ubuntu2.2)"):
    """Staged: libsensors-config (its own copyright, which the cleanup deletes), libncurses6 (its doc directory links to libtinfo6's, which is
    not staged), libquux1 (a doc link to a package nobody has). Not staged: libtinfo6, available to the download."""
    staged, offer = tmp_path / "stage_packages", tmp_path / "archive"
    staged.mkdir()
    offer.mkdir()
    deb(staged / "libsensors-config.deb", "libsensors-config", "1:3.6.0-9build1",
        {"etc/sensors3.conf": b"chip\n", "usr/share/doc/libsensors-config/copyright": SENSORS_COPYRIGHT}, arch="all", source="lm-sensors")
    deb(staged / "libncurses6.deb", "libncurses6", "6.4+20240113-1ubuntu2.2",
        {f"{TRI}/libncurses.so.6.4": elf(b"\x41" * 20, soname="libncurses.so.6"), "usr/share/doc/libncurses6": ("link", "libtinfo6")}, source="ncurses")
    deb(staged / "libquux1.deb", "libquux1", "1.0-1", {f"{TRI}/libquux.so.1": elf(b"\x42" * 20), "usr/share/doc/libquux1": ("link", "quux-base")})
    deb(offer / "libtinfo6.deb", "libtinfo6", "6.4+20240113-1ubuntu2.2",
        {f"{TRI}/libtinfo.so.6.4": elf(b"\x43" * 20), "usr/share/doc/libtinfo6/copyright": TINFO_COPYRIGHT}, source=tinfo_source)
    asked = []

    def download(package, version, dest):
        asked.append(f"{package}={version}")
        src = offer / f"{package}.deb"
        if not src.exists():
            return None
        out = dest / f"{package}_{version}.deb"
        out.write_bytes(src.read_bytes())
        return out
    return staged, download, asked


def test_every_staged_package_gets_a_copy_of_its_own_or_its_linked_packages_notice(tmp_path):
    staged, download, asked = _gap_case(tmp_path)
    root, notice_debs = tmp_path / "install", tmp_path / "notice_debs"
    notice_debs.mkdir()
    written, missing = N.add_notices(root, staged, notice_debs, TOOLS, download=download)
    copies = root / TOOLS["kinds"]["snap"]["package_notice_dir"]
    assert (copies / "libsensors-config/copyright").read_bytes() == SENSORS_COPYRIGHT
    assert (copies / "libncurses6/copyright").read_bytes() == TINFO_COPYRIGHT
    assert written == ["libncurses6: of libtinfo6 6.4+20240113-1ubuntu2.2"] and "libtinfo6=6.4+20240113-1ubuntu2.2" in asked
    assert missing == ["libquux1 1.0-1: its documentation links to quux-base, whose .deb could not be had"]
    assert not (copies / "libquux1").exists()
    # a package removed whole gets no copy
    root2 = tmp_path / "install2"
    N.add_notices(root2, staged, notice_debs, TOOLS, removed={"libsensors-config"}, download=download)
    assert not (root2 / TOOLS["kinds"]["snap"]["package_notice_dir"] / "libsensors-config").exists()


def test_a_linked_package_of_another_source_gives_no_notice(tmp_path):
    staged, download, _ = _gap_case(tmp_path, tinfo_source="not-ncurses")
    root, notice_debs = tmp_path / "install", tmp_path / "notice_debs"
    notice_debs.mkdir()
    _, missing = N.add_notices(root, staged, notice_debs, TOOLS, download=download)
    assert any(m.startswith("libncurses6 ") and "built from not-ncurses" in m for m in missing)


def _gap_inventory(tmp_path, staged, notice_debs, files):
    tmp_path.mkdir(parents=True, exist_ok=True)
    app = _app_deb(tmp_path, elf(b"\x0a" * 20))
    root = tmp_path / "snap"
    _write_tree(root, files)
    idx = L.debs_index(sorted(staged.glob("*.deb")), sorted(notice_debs.glob("*.deb")))
    body = L.classify(L.walk(root), "snap", "amd64", L.first_party_index(app), idx, TOOLS, root)
    return {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, **body}


def test_the_inventory_takes_the_copy_after_the_cleanup_and_still_refuses_a_package_without_one(tmp_path):
    staged, download, _ = _gap_case(tmp_path)
    install, notice_debs = tmp_path / "install", tmp_path / "notice_debs"
    notice_debs.mkdir()
    N.add_notices(install, staged, notice_debs, TOOLS, download=download)
    rel = TOOLS["kinds"]["snap"]["package_notice_dir"]
    copies = {f"{rel}/{p}/copyright": (install / rel / p / "copyright").read_bytes() for p in ("libsensors-config", "libncurses6")}
    # what the snap holds after the gpu-2404 cleanup: the packages' files it does not list, no documentation, no dangling link
    files = {"etc/sensors3.conf": b"chip\n", f"{TRI}/libncurses.so.6.4": elf(b"\x41" * 20, soname="libncurses.so.6"),
             f"{TRI}/libquux.so.1": elf(b"\x42" * 20), **copies}
    inv = _gap_inventory(tmp_path, staged, notice_debs, files)
    pk = {p["package"]: p for p in inv["packages"]}
    assert pk["libsensors-config"]["notice"] == {"path": f"{rel}/libsensors-config/copyright", "sha256": hashlib.sha256(SENSORS_COPYRIGHT).hexdigest()}
    assert pk["libncurses6"]["notice"]["of_package"] == "libtinfo6" and pk["libncurses6"]["notice"]["path"] == f"{rel}/libncurses6/copyright"
    probs = L.problems(inv, TOOLS)
    assert probs == ["libquux1 1.0-1: no licence notice (usr/share/doc/libquux1/copyright) in the artifact"], probs
    # without the linked package's .deb the copy cannot be checked, so it is no notice
    inv2 = _gap_inventory(tmp_path / "2", staged, tmp_path / "empty", files)
    assert {p["package"]: p for p in inv2["packages"]}["libncurses6"]["notice"] is None


def test_a_copy_with_other_bytes_or_from_a_package_of_another_source_is_no_notice(tmp_path):
    staged, download, _ = _gap_case(tmp_path)
    notice_debs = tmp_path / "notice_debs"
    notice_debs.mkdir()
    rel = TOOLS["kinds"]["snap"]["package_notice_dir"]
    inv = _gap_inventory(tmp_path, staged, notice_debs, {"etc/sensors3.conf": b"chip\n", f"{rel}/libsensors-config/copyright": b"forged\n"})
    assert {p["package"]: p for p in inv["packages"]}["libsensors-config"]["notice"] is None
    other = tmp_path / "other_notice_debs"
    other.mkdir()
    deb(other / "libtinfo6.deb", "libtinfo6", "6.4+20240113-1ubuntu2.2", {"usr/share/doc/libtinfo6/copyright": TINFO_COPYRIGHT}, source="elsewhere")
    inv2 = _gap_inventory(tmp_path / "2", staged, other, {f"{TRI}/libncurses.so.6.4": elf(b"\x41" * 20, soname="libncurses.so.6"),
                                                          f"{rel}/libncurses6/copyright": TINFO_COPYRIGHT})
    assert {p["package"]: p for p in inv2["packages"]}["libncurses6"]["notice"] is None
    assert not [f for f in inv2["files"] if f.get("package") == "libtinfo6"], "a notice-only .deb attributes no file"


def test_a_wrong_file_at_the_packages_own_path_is_refused_even_next_to_a_right_copy(tmp_path):
    staged, _, _ = _gap_case(tmp_path)
    rel = TOOLS["kinds"]["snap"]["package_notice_dir"]
    inv = _gap_inventory(tmp_path, staged, tmp_path / "none", {"etc/sensors3.conf": b"chip\n", "usr/share/doc/libsensors-config/copyright": b"wrong\n",
                                                               f"{rel}/libsensors-config/copyright": SENSORS_COPYRIGHT})
    assert {p["package"]: p for p in inv["packages"]}["libsensors-config"]["notice"] is None


def test_a_leftover_notice_deb_of_another_source_version_is_passed_over(tmp_path):
    staged, download, asked = _gap_case(tmp_path)
    notice_debs = tmp_path / "notice_debs"
    notice_debs.mkdir()
    deb(notice_debs / "a-old-libtinfo6.deb", "libtinfo6", "6.4+20240113-1ubuntu2.1", {"usr/share/doc/libtinfo6/copyright": b"old\n"},
        source="ncurses (6.4+20240113-1ubuntu2.1)")
    root = tmp_path / "install"
    _, missing = N.add_notices(root, staged, notice_debs, TOOLS, download=download)
    rel = TOOLS["kinds"]["snap"]["package_notice_dir"]
    assert (root / rel / "libncurses6/copyright").read_bytes() == TINFO_COPYRIGHT and "libtinfo6=6.4+20240113-1ubuntu2.2" in asked
    inv = _gap_inventory(tmp_path / "inv", staged, notice_debs, {f"{TRI}/libncurses.so.6.4": elf(b"\x41" * 20, soname="libncurses.so.6"),
                                                                 f"{rel}/libncurses6/copyright": TINFO_COPYRIGHT})
    assert {p["package"]: p for p in inv["packages"]}["libncurses6"]["notice"]["of_package"] == "libtinfo6"


def test_the_notice_command_exits_3_for_missing_copies_and_2_for_any_failure(tmp_path, monkeypatch):
    staged, download, _ = _gap_case(tmp_path)
    monkeypatch.setattr(N, "apt_download", download)
    monkeypatch.setattr(N.add_notices, "__defaults__", (frozenset(), download))
    args = ["snap", "--root", str(tmp_path / "install"), "--debs", str(staged), "--notice-debs", str(tmp_path / "nd")]
    assert N.main(args) == 3, "libquux1 has no notice anywhere"
    (staged / "broken.deb").write_bytes(b"!<arch>\nnot a deb")
    assert N.main(args) == 2


# ── the record says what ships: the gnome extension's gpu cleanup runs after every part, so prime_record.py runs it on a copy first ──────────

R = _load("prime_record")
SENS = "usr/lib/x86_64-linux-gnu"
# the shape of canonical/gpu-snap bin/gpu-2404-cleanup (its list is read unquoted, so a glob in it expands), with a find any find has
FAKE_CLEANUP = r'''#!/bin/bash
set -euo pipefail
SELF="$( cd -- "$(dirname "$0")/.." ; pwd -P )"
rm -rf $(sed -e '/^#/d' -e '/^$/d' -e "s|^|${CRAFT_PRIME}/|" "${SELF}/lists/$1.${CRAFT_TARGET_ARCH}.list")
find "${CRAFT_PRIME}" -type l ! -exec test -e {} \; -delete
'''


def _primed(tmp_path):
    """A prime directory after the app part's prime (its record hard-linked from the install directory, a notice copy per row), the staged
    .debs, and a gpu/cleanup part source whose list removes all of libsensors5, leaving libsens-dev's only file a dangling link."""
    staged = tmp_path / "stage_packages"
    staged.mkdir(parents=True)
    pkgs = {"libfoo1": ({f"{SENS}/libfoo.so.1": elf(b"\x02" * 20), "usr/share/doc/libfoo1/copyright": COPYRIGHT_A}, "foo"),
            "libsensors5": ({f"{SENS}/libsensors.so.5.0.0": elf(b"\x40" * 20), f"{SENS}/libsensors.so.5": ("link", "libsensors.so.5.0.0"),
                             "usr/share/doc/libsensors5/copyright": COPYRIGHT_B}, "lm-sensors"),
            "libsens-dev": ({f"{SENS}/libsensors.so": ("link", "libsensors.so.5")}, "lm-sensors"),
            "libsensors-config": ({"etc/sensors3.conf": b"conf\n", "usr/share/doc/libsensors-config/copyright": COPYRIGHT_B}, "lm-sensors")}
    prime, install = tmp_path / "prime", tmp_path / "install"
    rows = []
    for name, (files, src) in pkgs.items():
        deb(staged / f"{name}.deb", name, "1.0-1", files, source=src)
        _write_tree(prime, files)
        _write_tree(prime, {f"usr/share/doc/railsapps/package-notices/{name}/copyright": COPYRIGHT_B})
        rows.append(f"{name}\t1.0-1\tamd64\t{src}\t1.0-1\n")
    rec = install / "usr/share/doc/railsapps/staged-packages.tsv"
    rec.parent.mkdir(parents=True)
    rec.write_text(TSV_HEAD + "".join(sorted(rows)))
    os.link(rec, prime / "usr/share/doc/railsapps/staged-packages.tsv")
    src = tmp_path / "parts/gnome/gpu/cleanup/src"
    (src / "bin").mkdir(parents=True)
    (src / "lists").mkdir()
    (src / "bin/gpu-2404-cleanup").write_text(FAKE_CLEANUP)
    (src / "lists/mesa-2404.amd64.list").write_text(f"# Content\n{SENS}/libsensors.so.5*\nusr/share/doc/libsensors5\n"
                                                    "usr/share/doc/libsensors-config/copyright\n")
    return prime, staged, src / "bin/gpu-2404-cleanup", rec


def test_the_record_loses_exactly_the_packages_the_gpu_cleanup_leaves_no_file_of(tmp_path):
    prime, staged, cleanup, install_rec = _primed(tmp_path)
    before = install_rec.read_bytes()
    gone = R.reconcile(prime, staged, cleanup, "mesa-2404", tmp_path / "work", TOOLS, env={"PATH": os.environ["PATH"], "CRAFT_TARGET_ARCH": "amd64"})
    assert gone == ["libsens-dev", "libsensors5"]
    rec = L.staged_record(prime, TOOLS)
    assert rec["reconciled"] and not rec["malformed"] and [r["package"] for r in rec["rows"]] == ["libfoo1", "libsensors-config"]
    notices = prime / "usr/share/doc/railsapps/package-notices"
    assert sorted(p.name for p in notices.iterdir()) == ["libfoo1", "libsensors-config"]
    # the real prime directory is the extension's to clean: nothing of it but the record and the two notice copies changed here
    assert (prime / f"{SENS}/libsensors.so.5.0.0").is_file() and (prime / "usr/share/doc/libsensors-config/copyright").is_file()
    assert install_rec.read_bytes() == before, "the install directory's record (a hard link of the primed one) is never edited in place"
    assert not (tmp_path / "work").exists()
    with pytest.raises(L.Refused, match="already reconciled"):
        R.reconcile(prime, staged, cleanup, "mesa-2404", tmp_path / "work", TOOLS, env={"CRAFT_TARGET_ARCH": "amd64"})


def test_the_record_command_refuses_without_the_cleanup_script_its_arch_or_a_staged_deb_for_a_row(tmp_path, monkeypatch, capsys):
    prime, staged, cleanup, _ = _primed(tmp_path)
    args = ["snap", "--prime", str(prime), "--debs", str(staged), "--provider", "mesa-2404", "--work", str(tmp_path / "work")]

    def refused(extra, words):
        assert R.main(args + extra) == 2
        err = capsys.readouterr().err
        assert words in err, err
        assert not (tmp_path / "work").exists(), "no copy of the prime directory is left behind"
    monkeypatch.delenv("CRAFT_TARGET_ARCH", raising=False)
    refused(["--cleanup", str(cleanup)], "CRAFT_TARGET_ARCH is not set")
    monkeypatch.setenv("CRAFT_TARGET_ARCH", "amd64")
    refused(["--cleanup", str(tmp_path / "parts/gnome/gpu/cleanup/src/bin/none")], "no gpu cleanup script at")
    (staged / "libfoo1.deb").unlink()
    refused(["--cleanup", str(cleanup)], "in the record but not a staged .deb: libfoo1")
    prime, staged, cleanup, _ = _primed(tmp_path / "again")
    args = ["snap", "--prime", str(prime), "--debs", str(staged), "--provider", "mesa-2404", "--work", str(tmp_path / "work")]
    cleanup.write_text("#!/bin/bash\nexit 1\n")
    refused(["--cleanup", str(cleanup)], "CalledProcessError")                 # a failing cleanup stops the build
    assert not L.staged_record(prime, TOOLS)["reconciled"]
    prime, staged, cleanup, _ = _primed(tmp_path / "ok")
    assert R.main(["snap", "--prime", str(prime), "--debs", str(staged), "--provider", "mesa-2404", "--work", str(tmp_path / "w3"),
                   "--cleanup", str(cleanup)]) == 0


def test_a_package_not_to_be_shipped_keeps_its_row_so_the_inventory_still_refuses_it(tmp_path):
    """libjbig0 is not to be shipped in the snap: even when the gpu cleanup leaves no file of it, its row is not taken out here, so the inventory's
    refusal of a not-shipped package named in the record still fires (nothing that refused before passes now)."""
    prime, staged, cleanup, _ = _primed(tmp_path)
    deb(staged / "libjbig0.deb", "libjbig0", "1.0-1", {f"{SENS}/libjbig.so.0": elf(b"\x33" * 20)}, source="jbigkit")
    rec = prime / "usr/share/doc/railsapps/staged-packages.tsv"
    text = rec.read_text()
    rec.unlink()
    rec.write_text(text + "libjbig0\t1.0-1\tamd64\tjbigkit\t1.0-1\n")              # staged, recorded, and its file already gone
    gone = R.reconcile(prime, staged, cleanup, "mesa-2404", tmp_path / "work", TOOLS, env={"PATH": os.environ["PATH"], "CRAFT_TARGET_ARCH": "amd64"})
    assert "libjbig0" not in gone and "libjbig0" in [r["package"] for r in L.staged_record(prime, TOOLS)["rows"]]
    inv = {"schema": L.SCHEMA, "artifact": {"kind": "snap", "sha256": "0" * 64}, "files": [], "tools": [], "unresolved": [], "packages": [],
           "resolver": "staged-debs", "staged_record": L.staged_record(prime, TOOLS)}
    assert any("libjbig0 1.0-1: listed in the snap's staged-packages record, must not be shipped" in p for p in L.problems(inv, TOOLS))


def test_a_record_row_that_is_not_a_package_name_is_refused_before_anything_is_removed(tmp_path):
    prime, staged, cleanup, _ = _primed(tmp_path)
    rec = prime / "usr/share/doc/railsapps/staged-packages.tsv"
    text = rec.read_text()
    rec.unlink()
    rec.write_text(text + ".\t1\tamd64\tx\t1\n")
    with pytest.raises(L.Refused, match="not a Debian package name"):
        R.reconcile(prime, staged, cleanup, "mesa-2404", tmp_path / "work", TOOLS, env={"CRAFT_TARGET_ARCH": "amd64"})
    assert (prime / "usr/share/doc/railsapps/package-notices/libsensors5").is_dir()
