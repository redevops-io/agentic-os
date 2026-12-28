"""The two components every Linux installer of desktop 0.1.12 listed in NOTICES_MISSING.json (native-packaging runs 51800091687 and
51958632399), which scripts/release/source_gate.py refuses:

  * libappindicator-sys 0.9.0: the crate package holds no licence file and its Cargo.toml names no repository, so the upstream files
    could not be fetched either. components.json now names the repository's LICENSE-MIT at the commit the package was published from
    (texts/MANIFEST.json: source and sha256), and records that MIT is the licence that applies.
  * WebKitGTK (system): not in the .deb (a package dependency), but bundled in the AppImage, which carries the Debian copyright file of
    each bundled Ubuntu package. The generator now prints that file, of the exact package version, read from the build machine's package
    database (--dpkg-root), and check_notices_vs_sbom.py compares it with the AppImage's inventory.

Offline. The real components.json and texts/ are used, so a change to either is tested here too.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
N = ROOT / "packaging" / "notices"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_lnm_{name}", N / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


gen = _load("generate_notices")
chk = _load("check_notices_vs_sbom")

LAI_TEXT = "libappindicator-rs-libappindicator-sys-v0.9.0-LICENSE-MIT.txt"
LAI_COMMIT = "eafd1e3682a1247f595410266091e9684021cb6f"
LAI_SHA256 = "eb227437252b2a7a9c1fc342c93ade1f3d7ce38cc6dd754f613db07d53ceff0b"   # LICENSE-MIT at that commit, 1109 bytes
WEBKIT_ROW = {   # the SBOM row generate_sbom.py writes on Linux (platform_notes)
    "bom-ref": "rdo:platform:webkit2gtk", "name": "WebKitGTK (system)", "type": "platform", "scope": "excluded",
    "properties": [{"name": "redevops:key", "value": "platform:webkit2gtk"}, {"name": "redevops:shipped_in", "value": "none"}]}
COPYRIGHT = (b"Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\nUpstream-Name: WebKitGTK\n\n"
             b"Files: *\nCopyright: test fixture\nLicense: test-fixture\n")
VERSION = "2.52.6-0ubuntu0.24.04.2"


def lai_row(version="0.9.0"):
    return {"type": "library", "name": "libappindicator-sys", "version": version, "purl": f"pkg:cargo/libappindicator-sys@{version}",
            "licenses": [{"expression": "Apache-2.0 OR MIT"}],
            "properties": [{"name": "redevops:key", "value": f"cargo:libappindicator-sys@{version}"}]}


def write_sbom(path: Path, rows) -> Path:
    path.write_text(json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.5", "components": rows}), encoding="utf-8")
    return path


def crate_without_licence(crates: Path, version="0.9.0") -> Path:
    """The files of the published package that matter here: no LICENSE, no repository in Cargo.toml."""
    d = crates / f"libappindicator-sys-{version}"
    d.mkdir(parents=True)
    (d / "Cargo.toml").write_text(f'[package]\nname = "libappindicator-sys"\nversion = "{version}"\nlicense = "Apache-2.0 OR MIT"\n')
    (d / ".cargo_vcs_info.json").write_text(json.dumps({"git": {"sha1": LAI_COMMIT}, "path_in_vcs": "sys"}))
    return d


def dpkg_root(tmp: Path, packages=(("libwebkit2gtk-4.1-0", VERSION), ("libjavascriptcoregtk-4.1-0", VERSION)), link_doc=False) -> Path:
    """A package database with the WebKitGTK runtime packages installed and their copyright files."""
    root = tmp / "dpkg-root"
    (root / "var/lib/dpkg").mkdir(parents=True)
    blocks = ["Package: libc6\nStatus: install ok installed\nArchitecture: amd64\nVersion: 2.39-0ubuntu8\nDescription: x\n continued"]
    for name, ver in packages:
        blocks.append(f"Package: {name}\nStatus: install ok installed\nArchitecture: amd64\nSource: webkit2gtk\nVersion: {ver}\n"
                      "Description: Web content engine library for GTK\n more text")
        doc = root / "usr/share/doc" / name
        if link_doc and name != "libwebkit2gtk-4.1-0":
            doc.parent.mkdir(parents=True, exist_ok=True)
            os.symlink("libwebkit2gtk-4.1-0", doc)          # Debian policy 12.5: a doc directory may link to one of the same source
        else:
            doc.mkdir(parents=True, exist_ok=True)
            (doc / "copyright").write_bytes(COPYRIGHT)
    blocks.append("Package: libwebkit2gtk-4.1-dev\nStatus: deinstall ok config-files\nArchitecture: amd64\nVersion: 1\n")
    (root / "var/lib/dpkg/status").write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
    return root


def run(tmp: Path, rows, crates=None, dpkg=None):
    out = tmp / "out"
    records, missing = gen.run(write_sbom(tmp / "sbom.json", rows), [], [crates] if crates else [], N / "texts", N / "components.json",
                               out, "t", [], platform="linux", dpkg_root=dpkg)
    return {r["name"]: r for r in records}, missing, out


# ------------------------------------------------------------------------------------------------ libappindicator-sys

def test_libappindicator_sys_text_is_the_upstream_licence_at_the_published_commit():
    man = json.loads((N / "texts" / "MANIFEST.json").read_text(encoding="utf-8"))["files"][LAI_TEXT]
    assert man["source"] == f"https://raw.githubusercontent.com/tauri-apps/libappindicator-rs/{LAI_COMMIT}/LICENSE-MIT"
    data = (N / "texts" / LAI_TEXT).read_bytes()
    assert hashlib.sha256(data).hexdigest() == man["sha256"] == LAI_SHA256 and len(data) == man["bytes"] == 1109
    assert data.startswith(b"MIT License\n\nCopyright (c) 2017-2021 qDot\nCopyright (c) 2021 Tauri Apps Contributors\n")
    entry = json.loads((N / "components.json").read_text(encoding="utf-8"))["entries"]["cargo:libappindicator-sys@0.9.0"]
    assert entry["texts"] == [LAI_TEXT] and entry["decision"] == "D-LIC-13"
    assert LAI_COMMIT in entry["note"] and entry["unverified"]
    assert entry["licence_applies"].startswith("MIT, one of the two licences the project offers (Apache-2.0 OR MIT)")


def test_libappindicator_sys_without_a_licence_file_in_its_package_gets_the_upstream_text(tmp_path):
    crates = tmp_path / "crates"
    crate_without_licence(crates)
    recs, missing, out = run(tmp_path, [lai_row()], crates)
    r = recs["libappindicator-sys"]
    assert missing == [] and r["status"] == "text-found"
    assert [f["label"] for f in r["files"]] == [f"texts/{LAI_TEXT}"] and r["files"][0]["sha256"] == LAI_SHA256
    assert json.loads((out / "NOTICES_MISSING.json").read_text()) == []
    text = (out / "THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
    assert "Licence that applies here: MIT, one of the two licences" in text
    assert (N / "texts" / LAI_TEXT).read_text(encoding="utf-8").rstrip("\n") in text
    assert "TEXT NOT FOUND:" not in text and "** TEXT NOT FOUND **" not in text


def test_another_libappindicator_sys_version_is_still_reported(tmp_path):
    """The text is tied to the commit 0.9.0 was published from: a new version must be looked at again, not inherit it."""
    crates = tmp_path / "crates"
    crate_without_licence(crates, "0.10.0")
    recs, missing, _ = run(tmp_path, [lai_row("0.10.0")], crates)
    assert [m["name"] for m in missing] == ["libappindicator-sys"]
    assert "crate package holds no LICENSE/COPYING/NOTICE file" in recs["libappindicator-sys"]["reasons"]


# --------------------------------------------------------------------------------------------------------- WebKitGTK

def test_webkitgtk_notice_is_the_debian_copyright_file_of_the_exact_package_version(tmp_path):
    recs, missing, out = run(tmp_path, [WEBKIT_ROW], dpkg=dpkg_root(tmp_path))
    r = recs["WebKitGTK (system)"]
    assert missing == [] and r["status"] == "text-found", r["reasons"]
    assert [(p["package"], p["version"], p["architecture"], p["source"], p["source_version"]) for p in r["system_packages"]] == [
        ("libwebkit2gtk-4.1-0", VERSION, "amd64", "webkit2gtk", VERSION), ("libjavascriptcoregtk-4.1-0", VERSION, "amd64", "webkit2gtk", VERSION)]
    assert {p["notice_sha256"] for p in r["system_packages"]} == {hashlib.sha256(COPYRIGHT).hexdigest()}
    text = (out / "THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
    assert f"File: usr/share/doc/libwebkit2gtk-4.1-0/copyright (Ubuntu package libwebkit2gtk-4.1-0 {VERSION} amd64, source webkit2gtk {VERSION})" in text
    assert text.count(COPYRIGHT.decode().rstrip("\n")) == 1          # the second package's identical file is not printed again
    assert "(identical to the text printed under" in text
    # the text still says what WebKitGTK is for each installer: a dependency of the .deb, bundled in the AppImage
    assert "The .deb does not contain it" in text and "Depends: libwebkit2gtk-4.1-0" in text and "The AppImage bundles" in text
    assert json.loads((out / "NOTICES_MISSING.json").read_text()) == []


def test_a_documentation_link_is_followed_as_the_appimage_copy_follows_it(tmp_path):
    recs, missing, _ = run(tmp_path, [WEBKIT_ROW], dpkg=dpkg_root(tmp_path, link_doc=True))
    assert missing == [] and len(recs["WebKitGTK (system)"]["system_packages"]) == 2


def test_webkitgtk_without_a_package_database_is_still_listed_as_missing(tmp_path):
    """No silent pass: a build that does not read the package database (or a machine without the package) keeps the item open."""
    recs, missing, _ = run(tmp_path, [WEBKIT_ROW])
    assert [m["name"] for m in missing] == ["WebKitGTK (system)"]
    assert any("no package database was given" in x for x in recs["WebKitGTK (system)"]["reasons"])
    recs, missing, _ = run(tmp_path, [WEBKIT_ROW], dpkg=dpkg_root(tmp_path / "b", packages=(("libwebkit2gtk-4.1-0", VERSION),)))
    assert [m["name"] for m in missing] == ["WebKitGTK (system)"]
    assert any("libjavascriptcoregtk-4.1-0 is not installed" in x for x in recs["WebKitGTK (system)"]["reasons"])


def test_a_removed_package_with_config_files_left_is_not_installed(tmp_path):
    installed = gen.dpkg_installed(dpkg_root(tmp_path))
    assert "libwebkit2gtk-4.1-dev" not in installed and installed["libc6"][0]["source"] == "libc6"


# ---------------------------------------------------------------------------- the closing check against the AppImage

def inventory(tmp: Path, version=VERSION, sha=None, packages=("libwebkit2gtk-4.1-0", "libjavascriptcoregtk-4.1-0")) -> Path:
    sha = sha or hashlib.sha256(COPYRIGHT).hexdigest()
    p = tmp / "linux-appimage-inventory-amd64.json"
    p.write_text(json.dumps({"packages": [
        {"package": n, "architecture": "amd64", "version": version, "source": "webkit2gtk", "source_version": version,
         "notice": {"path": f"usr/share/doc/{n}/copyright", "sha256": sha}} for n in packages]}), encoding="utf-8")
    return p


def test_closing_check_accepts_the_notice_the_appimage_carries_and_refuses_any_other(tmp_path):
    recs, _, out = run(tmp_path, [WEBKIT_ROW], dpkg=dpkg_root(tmp_path))
    report = out / "notices-report.json"
    sbom = tmp_path / "sbom.json"
    assert chk.check(sbom, report, None, [], [inventory(tmp_path)]) == []
    (tmp_path / "v").mkdir()
    errs = chk.check(sbom, report, None, [], [inventory(tmp_path / "v", version="2.50.0-0ubuntu1")])
    assert len(errs) == 2 and all("the AppImage bundles 2.50.0-0ubuntu1" in e for e in errs), errs
    (tmp_path / "s").mkdir()
    errs = chk.check(sbom, report, None, [], [inventory(tmp_path / "s", sha="0" * 64)])
    assert len(errs) == 2 and all("is not the one the AppImage carries" in e for e in errs), errs
    (tmp_path / "a").mkdir()
    errs = chk.check(sbom, report, None, [], [inventory(tmp_path / "a", packages=("libwebkit2gtk-4.1-0",))])
    assert errs == ["linux-appimage-inventory-amd64.json: WebKitGTK (system): Ubuntu package libjavascriptcoregtk-4.1-0 is not bundled "
                    "in the AppImage, but the notices say it is"]


def test_the_build_passes_the_package_database_and_the_inventory_on_linux():
    assert 'DPKG=(--dpkg-root /)' in (ROOT / "packaging" / "build-notices.sh").read_text()
    assert "--appimage-inventory" in (ROOT / "packaging" / "build-all.sh").read_text()
    wf = (ROOT / ".github" / "workflows" / "native-packaging.yml").read_text()
    assert "--appimage-inventory" in wf and "linux-appimage-inventory-*.json" in wf
